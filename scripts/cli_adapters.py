"""Pluggable CLI adapter registry for read-only, session-resuming multi-agent review."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import uuid
from abc import ABC, abstractmethod
from typing import Any, Callable

from state import DEFAULT_TIMEOUT_SEC, validate_verdict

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
    supports_readonly_tools: bool = False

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
    supports_readonly_tools = False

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
    supports_readonly_tools = True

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


register_adapter(DoubaoAdapter())
register_adapter(CodeBuddyAdapter())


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
