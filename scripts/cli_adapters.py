"""Pluggable CLI adapter registry for read-only, session-resuming multi-agent review."""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from state import DEFAULT_TIMEOUT_SEC, atomic_write_text, validate_verdict

HTTP_SESSION_ID_RE = re.compile(r"^http-[0-9a-f]{12}$")

FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
FORMAT_RETRY_PROMPT = (
    "你上一条回复不符合要求的 JSON 裁决 Schema。"
    "请仅输出单个符合 Schema 的合法 JSON 对象（自然语言字段用中文，键名和枚举值保持英文），不要输出额外说明文字。"
)


class CliAdapterError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int | None = None,
        stderr_excerpt: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.stderr_excerpt = stderr_excerpt


def _to_wsl_path(path_str: str) -> str:
    unc_match = re.match(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/][^\\/]+[\\/](.*)$", path_str, re.IGNORECASE)
    if unc_match:
        return "/" + unc_match.group(1).replace("\\", "/")
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", path_str)
    if not match:
        return path_str.replace("\\", "/")
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def _wrap_wsl(cmd: list[str], *, cwd: str | None = None) -> list[str]:
    joined = " ".join(shlex.quote(arg) for arg in cmd)
    if cwd:
        joined = f"cd {shlex.quote(_to_wsl_path(cwd))} && {joined}"
    return ["wsl", "-e", "bash", "-lc", joined]


def _classify_cli_failure(returncode: int, stdout: str, stderr: str, is_resume: bool) -> str:
    combined = f"{stderr}\n{stdout}".lower()
    if any(k in combined for k in ("429", "rate limit", "too many requests", "限流")):
        return "RATE_LIMIT"
    if any(k in combined for k in ("401", "403", "unauthorized", "unauthenticated", "未登录", "login required", "auth")):
        return "AUTH"
    if is_resume and (
        ("session" in combined or "conversation" in combined or "会话" in combined)
        and any(k in combined for k in ("not found", "missing", "does not exist", "不存在"))
    ):
        return "SESSION_NOT_FOUND"
    return "CLI_FAILED"


def _run_subprocess(
    cmd: list[str],
    prompt: str | None,
    timeout_sec: int,
    is_resume: bool,
    runner: Callable[..., subprocess.CompletedProcess],
    allow_timeout_retry: bool = True,
    cwd: str | None = None,
) -> subprocess.CompletedProcess:
    max_attempts = 2 if allow_timeout_retry else 1
    last_timeout: subprocess.TimeoutExpired | None = None
    run_kwargs: dict[str, Any] = {
        "input": prompt,
        "text": True,
        "capture_output": True,
        "timeout": timeout_sec,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if cwd is not None:
        run_kwargs["cwd"] = cwd
    for attempt in range(max_attempts):
        try:
            proc = runner(cmd, **run_kwargs)
        except subprocess.TimeoutExpired as exc:
            last_timeout = exc
            if attempt + 1 < max_attempts:
                continue
            hint = (
                " (refused to retry new session creation to avoid duplicate sessions)"
                if not allow_timeout_retry
                else ""
            )
            raise CliAdapterError(
                "TIMEOUT",
                f"CLI timed out after {max_attempts} attempt(s) ({timeout_sec}s each){hint}",
            ) from last_timeout

        if proc.returncode != 0:
            err_text = proc.stderr or ""
            out_text = proc.stdout or ""
            code = _classify_cli_failure(proc.returncode, out_text, err_text, is_resume)
            excerpt = (err_text or out_text).strip()[:400]
            raise CliAdapterError(
                code,
                f"CLI failed [{code}] (exit={proc.returncode}): {excerpt}",
                exit_code=proc.returncode,
                stderr_excerpt=excerpt,
            )
        return proc

    raise CliAdapterError("TIMEOUT", f"CLI timed out ({timeout_sec}s)") from last_timeout


def extract_verdict_json(text: str) -> dict[str, Any]:
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    match = FENCE_RE.search(stripped)
    if match:
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(stripped[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    raise CliAdapterError("OUTPUT_INVALID", f"Could not extract valid JSON object from reply: {stripped[:200]}")


class AgentAdapter(ABC):
    name: str = ""
    readonly_enforcement: str = "none"  # "cli" | "protocol" | "none"
    supports_readonly_tools: bool = False
    supports_local_fs: bool = True

    @abstractmethod
    def invoke_raw(
        self,
        prompt: str,
        *,
        workdir: str,
        session_id: str | None,
        is_resume: bool,
        schema_json: str,
        options: dict[str, Any],
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> tuple[str, str]:
        """Execute one turn and return (session_id, reply_text)."""


class DoubaoAdapter(AgentAdapter):
    name = "doubao"
    readonly_enforcement = "none"
    supports_readonly_tools = False
    supports_local_fs = True

    @staticmethod
    def build_cmd(workdir: str, session_id: str | None, effort: str, use_wsl: bool) -> list[str]:
        effective_workdir = _to_wsl_path(workdir) if use_wsl else workdir
        cmd = ["doubao", "-C", effective_workdir]
        if session_id:
            cmd.extend(["--resume", session_id])
        cmd.extend(["-p", "-", "--output-format", "json", "--effort", effort])
        return _wrap_wsl(cmd) if use_wsl else cmd

    @staticmethod
    def parse_raw_output(raw_stdout: str) -> tuple[str | None, str]:
        result_obj: dict[str, Any] | None = None
        for line in raw_stdout.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "result":
                result_obj = obj

        if result_obj is None:
            raise CliAdapterError("CLI_FAILED", "No JSON result object found in doubao output")
        if result_obj.get("is_error"):
            raise CliAdapterError("CLI_FAILED", f"doubao returned error: {result_obj}")

        raw_result = result_obj.get("result")
        session_id = result_obj.get("session_id")
        if not session_id and isinstance(raw_result, dict):
            session_id = raw_result.get("session_id")
        if isinstance(raw_result, dict) and raw_result.get("type") == "text" and isinstance(raw_result.get("content"), str):
            result_text = raw_result["content"]
        elif isinstance(raw_result, dict):
            result_text = json.dumps(raw_result, ensure_ascii=False)
        else:
            result_text = str(raw_result or "")
        return session_id, result_text

    @staticmethod
    def _fetch_latest_session_id(
        workdir: str,
        timeout_sec: int,
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> str:
        cmd = ["doubao", "--list", "--limit", "20", "--json"]
        if use_wsl:
            cmd = _wrap_wsl(cmd)
        proc = _run_subprocess(cmd, None, timeout_sec, False, runner, allow_timeout_retry=True)
        _, result_text = DoubaoAdapter.parse_raw_output(proc.stdout)
        data = json.loads(result_text)
        sessions = data.get("sessions", []) if isinstance(data, dict) else []
        target_cwd = (_to_wsl_path(workdir) if use_wsl else workdir).rstrip("/")

        matched = [
            s
            for s in sessions
            if isinstance(s, dict)
            and s.get("session_id")
            and isinstance(s.get("cwd"), str)
            and s["cwd"].rstrip("/") == target_cwd
        ]
        if not matched:
            raise CliAdapterError(
                "CLI_FAILED",
                f"Fallback doubao --list found no CLI session matching cwd={target_cwd!r}",
            )
        matched.sort(key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        return str(matched[0]["session_id"])

    def invoke_raw(
        self,
        prompt: str,
        *,
        workdir: str,
        session_id: str | None,
        is_resume: bool,
        schema_json: str,
        options: dict[str, Any],
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> tuple[str, str]:
        timeout_sec = int(options.get("timeout", DEFAULT_TIMEOUT_SEC))
        effort = str(options.get("effort", "medium"))
        cmd = self.build_cmd(workdir, session_id if is_resume else None, effort=effort, use_wsl=use_wsl)
        # Never retry timeout on non-idempotent new-session creation
        proc = _run_subprocess(
            cmd,
            prompt,
            timeout_sec,
            is_resume,
            runner,
            allow_timeout_retry=is_resume,
        )
        parsed_sid, text = self.parse_raw_output(proc.stdout)
        final_sid = parsed_sid or session_id
        if not final_sid:
            final_sid = self._fetch_latest_session_id(workdir, timeout_sec, use_wsl, runner)
        return final_sid, text


class CodeBuddyAdapter(AgentAdapter):
    name = "codebuddy"
    readonly_enforcement = "cli"
    supports_readonly_tools = True
    supports_local_fs = True

    @staticmethod
    def build_cmd(
        session_id: str,
        is_resume: bool,
        schema_json: str,
        readonly_tools: str,
        max_turns: int,
        use_wsl: bool,
        workdir: str | None = None,
    ) -> list[str]:
        cmd = ["codebuddy", "-p"]
        if is_resume:
            cmd.extend(["-r", session_id])
        else:
            cmd.extend(["--session-id", session_id])
        cmd.extend([
            "--output-format",
            "json",
            "--tools",
            readonly_tools,
            "--max-turns",
            str(max_turns),
            "--json-schema",
            schema_json,
        ])
        return _wrap_wsl(cmd, cwd=workdir) if use_wsl else cmd

    @staticmethod
    def parse_raw_output(raw_stdout: str) -> tuple[str, str]:
        try:
            events = json.loads(raw_stdout)
        except json.JSONDecodeError as exc:
            raise CliAdapterError("CLI_FAILED", f"Failed to parse codebuddy JSON output: {exc}") from exc

        if isinstance(events, dict) and events.get("type") == "result":
            res = events
        elif isinstance(events, list):
            res = next(
                (e for e in reversed(events) if isinstance(e, dict) and e.get("type") == "result"),
                None,
            )
        else:
            res = None

        if res is None:
            raise CliAdapterError("CLI_FAILED", "No result event found in codebuddy output")
        if res.get("is_error"):
            raise CliAdapterError("CLI_FAILED", f"codebuddy returned error: {res}")

        session_id = res.get("session_id")
        if not session_id:
            raise CliAdapterError("CLI_FAILED", "codebuddy result missing session_id")

        raw_result = res.get("result")
        result_text = json.dumps(raw_result, ensure_ascii=False) if isinstance(raw_result, dict) else str(raw_result or "")
        return str(session_id), result_text

    def invoke_raw(
        self,
        prompt: str,
        *,
        workdir: str,
        session_id: str | None,
        is_resume: bool,
        schema_json: str,
        options: dict[str, Any],
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> tuple[str, str]:
        timeout_sec = int(options.get("timeout", DEFAULT_TIMEOUT_SEC))
        readonly_tools = str(options.get("readonly_tools", ""))
        max_turns = int(options.get("max_turns", 1))
        target_sid = session_id or f"review-{uuid.uuid4().hex[:12]}"
        cmd = self.build_cmd(
            target_sid,
            is_resume=is_resume,
            schema_json=schema_json,
            readonly_tools=readonly_tools,
            max_turns=max_turns,
            use_wsl=use_wsl,
            workdir=workdir,
        )
        from pathlib import Path
        native_cwd = workdir if (not use_wsl and workdir and Path(workdir).is_dir()) else None
        proc = _run_subprocess(cmd, prompt, timeout_sec, is_resume, runner, allow_timeout_retry=True, cwd=native_cwd)
        return self.parse_raw_output(proc.stdout)


ADAPTER_REGISTRY: dict[str, AgentAdapter] = {}


def register_adapter(adapter: AgentAdapter) -> None:
    if not adapter.name:
        raise ValueError("Adapter must define a non-empty 'name'")
    ADAPTER_REGISTRY[adapter.name] = adapter


def list_adapters() -> list[str]:
    return sorted(ADAPTER_REGISTRY.keys())


def get_adapter(name: str) -> AgentAdapter:
    if name not in ADAPTER_REGISTRY:
        available = ", ".join(list_adapters())
        raise ValueError(f"Unknown agent adapter {name!r}. Available adapters: [{available}]")
    return ADAPTER_REGISTRY[name]


class OpenAICompatAdapter(AgentAdapter):
    name = "openai-compat"
    readonly_enforcement = "none"
    supports_readonly_tools = False
    supports_local_fs = False

    @staticmethod
    def _resolve_session_file(reviews_dir: str, session_id: str) -> Path:
        if not HTTP_SESSION_ID_RE.match(session_id):
            raise CliAdapterError(
                "CLI_FAILED",
                f"Invalid openai-compat session_id {session_id!r}: must match ^http-[0-9a-f]{{12}}$",
            )
        sessions_dir = (Path(reviews_dir) / "sessions").resolve()
        session_file = (sessions_dir / f"{session_id}.json").resolve()
        if not session_file.is_relative_to(sessions_dir):
            raise CliAdapterError("CLI_FAILED", f"Session path escapes sessions directory: {session_id!r}")
        return session_file

    def invoke_raw(
        self,
        prompt: str,
        *,
        workdir: str,
        session_id: str | None,
        is_resume: bool,
        schema_json: str,
        options: dict[str, Any],
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> tuple[str, str]:
        cfg = options.get("agent_config") or {}
        base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
        model = str(cfg.get("model") or "").strip()
        api_key_env = cfg.get("api_key_env")
        reviews_dir = options.get("reviews_dir") or workdir
        timeout_sec = int(options.get("timeout", DEFAULT_TIMEOUT_SEC))
        http_opener = options.get("http_opener", urllib.request.urlopen)

        if not base_url or not model:
            raise CliAdapterError(
                "CLI_FAILED",
                "openai-compat requires non-empty agent_config.base_url and agent_config.model",
            )

        active_sid = session_id or f"http-{uuid.uuid4().hex[:12]}"
        session_file = self._resolve_session_file(str(reviews_dir), active_sid)

        history: list[dict[str, str]] = []
        if is_resume:
            if not session_file.exists():
                raise CliAdapterError(
                    "SESSION_NOT_FOUND",
                    f"openai-compat session history file not found: {session_file}",
                )
            try:
                loaded = json.loads(session_file.read_text(encoding="utf-8"))
                if not isinstance(loaded, list):
                    raise ValueError("Session history must be a JSON list")
                history = loaded
            except Exception as exc:
                raise CliAdapterError(
                    "SESSION_NOT_FOUND",
                    f"Corrupted openai-compat session history ({session_file}): {exc}",
                ) from exc

        messages = [*history, {"role": "user", "content": prompt}]
        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key_env:
            token = os.environ.get(str(api_key_env), "")
            if token:
                headers["Authorization"] = f"Bearer {token}"

        body_bytes = json.dumps(
            {"model": model, "messages": messages, "temperature": 0.2},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")

        max_attempts = 2 if is_resume else 1
        raw_body = ""
        for attempt in range(max_attempts):
            try:
                with http_opener(req, timeout=timeout_sec) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                break
            except urllib.error.HTTPError as exc:
                excerpt = ""
                try:
                    excerpt = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    excerpt = str(exc)
                if exc.code in (401, 403):
                    raise CliAdapterError("AUTH", f"HTTP {exc.code}: {excerpt}", exit_code=exc.code, stderr_excerpt=excerpt) from exc
                if exc.code == 429:
                    raise CliAdapterError("RATE_LIMIT", f"HTTP 429: {excerpt}", exit_code=429, stderr_excerpt=excerpt) from exc
                raise CliAdapterError("CLI_FAILED", f"HTTP {exc.code}: {excerpt}", exit_code=exc.code, stderr_excerpt=excerpt) from exc
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    if attempt + 1 < max_attempts:
                        continue
                    raise CliAdapterError("TIMEOUT", f"HTTP request timed out ({timeout_sec}s): {exc.reason}") from exc
                raise CliAdapterError("CLI_FAILED", f"HTTP connection error: {exc.reason}") from exc
            except TimeoutError as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise CliAdapterError("TIMEOUT", f"HTTP request timed out ({timeout_sec}s): {exc}") from exc

        try:
            parsed = json.loads(raw_body)
            reply_text = str(parsed["choices"][0]["message"]["content"])
        except Exception as exc:
            raise CliAdapterError("CLI_FAILED", f"Unexpected OpenAI-compatible response payload: {raw_body[:200]}") from exc

        updated_history = [*messages, {"role": "assistant", "content": reply_text}]
        atomic_write_text(session_file, json.dumps(updated_history, ensure_ascii=False, indent=2) + "\n")
        return active_sid, reply_text


class AcpAdapter(AgentAdapter):
    name = "acp"
    readonly_enforcement = "protocol"
    supports_readonly_tools = False
    supports_local_fs = True

    _WRITE_EXEC_RE = re.compile(r"\b(write|edit|bash|exec|execute|shell|delete|remove|run|terminal)\b", re.IGNORECASE)

    @classmethod
    def _decide_permission(cls, params: dict[str, Any], readonly_tools: str, allow_tools: bool) -> dict[str, Any]:
        if not allow_tools or not readonly_tools.strip():
            return {"outcome": {"outcome": "cancelled"}}

        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        kind = str(tool_call.get("kind") or "").strip().lower()
        title = str(tool_call.get("title") or tool_call.get("name") or "").strip()

        if kind not in ("read", "search"):
            return {"outcome": {"outcome": "cancelled"}}
        if title and cls._WRITE_EXEC_RE.search(title):
            return {"outcome": {"outcome": "cancelled"}}

        options = params.get("options") if isinstance(params.get("options"), list) else []
        allow_once_id = None
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("kind") or "").lower() == "allow_once" and opt.get("optionId"):
                allow_once_id = str(opt["optionId"])
                break

        if not allow_once_id:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": allow_once_id}}

    @staticmethod
    def _extract_update_text(params: dict[str, Any]) -> str:
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        if not isinstance(update, dict):
            return ""
        # Skip reasoning/thought chunks so chain-of-thought never pollutes reply_text
        session_update_kind = str(update.get("sessionUpdate") or "").strip().lower()
        if session_update_kind and session_update_kind != "agent_message_chunk":
            return ""
        # Handle AgentMessageChunk: update.content.text or list of content blocks or update.delta
        content = update.get("content")
        if isinstance(content, dict) and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content, list):
            parts = [
                str(b["text"])
                for b in content
                if isinstance(b, dict) and isinstance(b.get("text"), str)
            ]
            if parts:
                return "".join(parts)
        if isinstance(update.get("delta"), str):
            return update["delta"]
        if isinstance(update.get("text"), str):
            return update["text"]
        return ""

    def invoke_raw(
        self,
        prompt: str,
        *,
        workdir: str,
        session_id: str | None,
        is_resume: bool,
        schema_json: str,
        options: dict[str, Any],
        use_wsl: bool,
        runner: Callable[..., subprocess.CompletedProcess],
    ) -> tuple[str, str]:
        cfg = options.get("agent_config") or {}
        acp_cmd_raw = str(cfg.get("acp_cmd") or "").strip()
        if not acp_cmd_raw:
            raise CliAdapterError("CLI_FAILED", "acp adapter requires non-empty agent_config.acp_cmd")

        tokens = shlex.split(acp_cmd_raw)
        if not tokens:
            raise CliAdapterError("CLI_FAILED", "acp_cmd is empty after parsing")

        timeout_sec = int(options.get("timeout", DEFAULT_TIMEOUT_SEC))
        readonly_tools = str(options.get("readonly_tools", ""))
        popen_factory = options.get("popen_factory", subprocess.Popen)
        effective_workdir = _to_wsl_path(workdir) if use_wsl else workdir

        cmd = _wrap_wsl(tokens, cwd=workdir) if use_wsl else tokens
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if not use_wsl and workdir and Path(workdir).is_dir():
            popen_kwargs["cwd"] = workdir

        proc = popen_factory(cmd, **popen_kwargs)
        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_tail: list[str] = []
        stderr_size = {"n": 0}

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    stdout_q.put(line)
            finally:
                stdout_q.put(None)

        def _drain_stderr() -> None:
            try:
                assert proc.stderr is not None
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    stderr_tail.append(line)
                    stderr_size["n"] += len(line)
                    while stderr_size["n"] > 4096 and stderr_tail:
                        removed = stderr_tail.pop(0)
                        stderr_size["n"] -= len(removed)
            except Exception:
                pass

        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_out.start()
        t_err.start()

        def _send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def _stderr_excerpt() -> str:
            return "".join(stderr_tail).strip()[-400:]

        active_sid = session_id or ""
        deadline = time.monotonic() + timeout_sec
        chunks: list[str] = []

        def _wait_response(target_id: int, *, collect_updates: bool) -> dict[str, Any]:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"ACP timed out waiting for response id={target_id}")
                try:
                    line = stdout_q.get(timeout=remaining)
                except queue.Empty as exc:
                    raise TimeoutError(f"ACP timed out waiting for response id={target_id}") from exc

                if line is None:
                    raise CliAdapterError(
                        "CLI_FAILED",
                        f"ACP subprocess closed stdout before response id={target_id}: {_stderr_excerpt()}",
                        stderr_excerpt=_stderr_excerpt(),
                    )
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    msg = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                method = msg.get("method")
                if method == "session/update":
                    if collect_updates:
                        text_part = self._extract_update_text(msg.get("params") or {})
                        if text_part:
                            chunks.append(text_part)
                    continue

                if method == "session/request_permission" and "id" in msg:
                    decision = self._decide_permission(
                        msg.get("params") or {},
                        readonly_tools=readonly_tools,
                        allow_tools=collect_updates,
                    )
                    _send({"jsonrpc": "2.0", "id": msg["id"], "result": decision})
                    continue

                if msg.get("id") == target_id:
                    if "error" in msg and msg["error"] is not None:
                        err_str = json.dumps(msg["error"], ensure_ascii=False)
                        code = _classify_cli_failure(1, err_str, _stderr_excerpt(), is_resume)
                        raise CliAdapterError(
                            code,
                            f"ACP JSON-RPC error on id={target_id}: {err_str}",
                            stderr_excerpt=_stderr_excerpt(),
                        )
                    return msg.get("result") if isinstance(msg.get("result"), dict) else {}

        timed_out = False
        try:
            # Stage 1: initialize
            _send({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "multi-agent-review", "version": "0.1.0"},
                },
            })
            _wait_response(1, collect_updates=False)

            # Stage 2: session/new or session/load (discard all replay updates!)
            if is_resume:
                _send({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/load",
                    "params": {"sessionId": session_id, "cwd": effective_workdir, "mcpServers": []},
                })
                sess_res = _wait_response(2, collect_updates=False)
                active_sid = str(sess_res.get("sessionId") or session_id or "")
            else:
                _send({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": effective_workdir, "mcpServers": []},
                })
                sess_res = _wait_response(2, collect_updates=False)
                active_sid = str(sess_res.get("sessionId") or "")
                if not active_sid:
                    raise CliAdapterError("CLI_FAILED", f"ACP session/new returned no sessionId: {sess_res}")

            # Stage 3: session/prompt (now collect updates!)
            chunks.clear()
            _send({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": active_sid,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            })
            prompt_res = _wait_response(3, collect_updates=True)
            reply_text = "".join(chunks)
            if not reply_text and isinstance(prompt_res.get("text"), str):
                reply_text = prompt_res["text"]
            return active_sid, reply_text
        except TimeoutError as exc:
            timed_out = True
            if active_sid:
                try:
                    _send({
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": active_sid},
                    })
                except Exception:
                    pass
            raise CliAdapterError(
                "TIMEOUT",
                f"ACP timed out after {timeout_sec}s: {exc}",
                stderr_excerpt=_stderr_excerpt(),
            ) from exc
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5 if not timed_out else 2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


register_adapter(DoubaoAdapter())
register_adapter(CodeBuddyAdapter())
register_adapter(OpenAICompatAdapter())
register_adapter(AcpAdapter())


def invoke_agent(
    agent_name: str,
    prompt: str,
    *,
    workdir: str,
    session_id: str | None,
    is_resume: bool,
    schema_json: str,
    require_audit: bool,
    options: dict[str, Any] | None = None,
    use_wsl: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[str, dict[str, Any]]:
    if is_resume and not session_id:
        raise CliAdapterError("SESSION_NOT_FOUND", f"Cannot resume {agent_name} without session_id")

    adapter = get_adapter(agent_name)
    effective_options = dict(options or {})

    active_sid, reply_text = adapter.invoke_raw(
        prompt,
        workdir=workdir,
        session_id=session_id,
        is_resume=is_resume,
        schema_json=schema_json,
        options=effective_options,
        use_wsl=use_wsl,
        runner=runner,
    )

    for attempt in range(2):
        try:
            verdict = extract_verdict_json(reply_text)
            errors = validate_verdict(verdict, require_audit=require_audit)
            if not errors:
                return active_sid, verdict
            parse_err = "; ".join(errors)
        except CliAdapterError as exc:
            if exc.code != "OUTPUT_INVALID":
                raise
            parse_err = str(exc)

        if attempt == 0:
            active_sid, reply_text = adapter.invoke_raw(
                FORMAT_RETRY_PROMPT,
                workdir=workdir,
                session_id=active_sid,
                is_resume=True,
                schema_json=schema_json,
                options=effective_options,
                use_wsl=use_wsl,
                runner=runner,
            )
            continue
        raise CliAdapterError(
            "OUTPUT_INVALID",
            f"{agent_name} failed schema validation after format retry: {parse_err}",
        )

    raise CliAdapterError("OUTPUT_INVALID", f"{agent_name} failed to produce valid verdict JSON")
