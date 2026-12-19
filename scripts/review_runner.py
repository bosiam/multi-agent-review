"""Generic deterministic CLI orchestrator for multi-agent cross-review (spec / diff / resume)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
PROFILES_DIR = SKILL_ROOT / "profiles"
REFERENCES_DIR = SKILL_ROOT / "references"
SCHEMA_PATH = REFERENCES_DIR / "verdict-schema.json"
TEMPLATES_PATH = REFERENCES_DIR / "prompt-templates.md"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_adapters import CliAdapterError, _to_wsl_path, _wrap_wsl, get_adapter, invoke_agent, list_adapters
from state import (
    DEFAULT_MAX_TARGET_CHARS,
    DEFAULT_TIMEOUT_SEC,
    MAX_ROUNDS,
    TERMINAL_STATUSES,
    VALID_MODES,
    VALID_PROFILES,
    atomic_write_text,
    evaluate_gate,
    init_state,
    load_state,
    render_escalation_summary,
    render_integrity_escalation_summary,
    render_review_markdown,
    save_state,
    validate_readonly_tools,
)

TEMPLATE_SPLIT_RE = re.compile(r"<!--\s*TEMPLATE:\s*([a-zA-Z0-9_]+)\s*-->")
DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)
HTTP_SESSION_ID_RE = re.compile(r"^http-[0-9a-f]{12}$")
SECRET_CMD_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+|(?:--?)?(?:api[_-]?key|token|secret)(?:\s*[=:]\s*|\s+)\S+)",
    re.IGNORECASE,
)
DEFAULT_OPENAI_BASE_URL = "http://127.0.0.1:4317/v1"
DANGEROUS_GIT_EXACT = frozenset({"--output", "--ext-diff", "--textconv", "--no-index", "-c", "--config-env"})
DANGEROUS_GIT_PREFIXES = ("--output=", "--config-env=")
DEFAULT_DIFF_EXCLUDES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
)


def load_templates(path: Path = TEMPLATES_PATH) -> dict[str, str]:
    raw = path.read_text(encoding="utf-8")
    parts = TEMPLATE_SPLIT_RE.split(raw)
    templates: dict[str, str] = {}
    for idx in range(1, len(parts), 2):
        name = parts[idx].strip()
        body = parts[idx + 1].strip() if idx + 1 < len(parts) else ""
        templates[name] = body
    return templates


def render_template(template: str, variables: dict[str, str]) -> str:
    rendered = template
    for key, value in variables.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


def validate_git_diff_args(git_diff_args: str) -> list[str]:
    tokens = shlex.split(git_diff_args)
    for tok in tokens:
        if tok in DANGEROUS_GIT_EXACT or any(tok.startswith(p) for p in DANGEROUS_GIT_PREFIXES):
            raise ValueError(f"Disallowed git diff flag detected: {tok!r}")
    return tokens


def _run_git(
    repo_dir: Path,
    git_args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> subprocess.CompletedProcess:
    if runner is subprocess.run and platform.system() == "Windows" and shutil.which("git") is None:
        cmd = _wrap_wsl(["git", "-C", _to_wsl_path(str(repo_dir)), *git_args])
    else:
        cmd = ["git", "-C", str(repo_dir), *git_args]
    return runner(cmd, text=True, capture_output=True, encoding="utf-8", errors="replace")


def capture_git_diff(
    repo_dir: Path,
    git_diff_args: str,
    *,
    exclude_noise: bool = True,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    tokens = validate_git_diff_args(git_diff_args)
    git_args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", *tokens]
    if exclude_noise:
        excludes = [f":(exclude){pat}" for pat in DEFAULT_DIFF_EXCLUDES]
        if "--" in tokens:
            git_args.extend(excludes)
        else:
            git_args.extend(["--", ".", *excludes])
    proc = _run_git(repo_dir, git_args, runner=git_runner)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    if not (proc.stdout or "").strip():
        raise RuntimeError("git diff produced empty output; nothing to review.")
    return proc.stdout


def _summarize_top_diff_files(diff_text: str, top_n: int = 5) -> list[tuple[str, int, int]]:
    matches = list(DIFF_HEADER_RE.finditer(diff_text))
    if not matches:
        return []
    stats: list[tuple[str, int, int]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(diff_text)
        chunk = diff_text[start:end]
        file_name = match.group(2)
        stats.append((file_name, len(chunk), chunk.count("\n")))
    stats.sort(key=lambda item: item[1], reverse=True)
    return stats[:top_n]


def _warn_untracked_files(
    repo_dir: Path,
    reviews_dir: Path,
    *,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    exclude_spec: list[str] = []
    try:
        rel_reviews = reviews_dir.resolve().relative_to(repo_dir.resolve()).as_posix()
        exclude_spec = ["--", ".", f":(exclude){rel_reviews}"]
    except ValueError:
        exclude_spec = []

    proc = _run_git(repo_dir, ["status", "--porcelain", *exclude_spec], runner=git_runner)
    if proc.returncode != 0:
        return
    untracked = [
        line[3:].strip()
        for line in (proc.stdout or "").splitlines()
        if line.startswith("?? ")
    ]
    if untracked:
        preview = ", ".join(untracked[:5])
        more = f" (+{len(untracked) - 5} more)" if len(untracked) > 5 else ""
        print(
            f"[warning] Detected {len(untracked)} untracked path(s) excluded from git diff: {preview}{more}. "
            "Run `git add -N <paths>` (or stage them) before init if these new files should be reviewed.",
            file=sys.stderr,
        )


def enforce_target_size_budget(content: str, max_chars: int = DEFAULT_MAX_TARGET_CHARS, *, is_diff: bool = False) -> None:
    if max_chars <= 0 or len(content) <= max_chars:
        return
    line_count = content.count("\n") + 1
    msg_lines = [
        f"Target content exceeds size budget ({len(content)} chars / {line_count} lines > limit {max_chars} chars). "
        "Refusing to silently truncate."
    ]
    if is_diff:
        top_files = _summarize_top_diff_files(content, top_n=5)
        if top_files:
            msg_lines.append("Top largest files in diff:")
            for fname, chars, lines in top_files:
                msg_lines.append(f"  - {fname}: {chars} chars ({lines} lines)")
        msg_lines.append(
            "Split by subdirectory (e.g. --git-diff '<range> -- src/module/'), "
            "pass --workspace-review for agent-driven repo exploration, or pass a higher --max-target-chars."
        )
    else:
        msg_lines.append("Split the document or pass a higher --max-target-chars.")
    raise ValueError("\n".join(msg_lines))


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_integrity(
    target_path: Path,
    repo_dir: Path | None,
    reviews_dir: Path,
    *,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, str]:
    snap = {"target_sha256": _file_sha256(target_path)}
    if repo_dir is not None:
        exclude_spec: list[str] = []
        try:
            rel_reviews = reviews_dir.resolve().relative_to(repo_dir.resolve()).as_posix()
            exclude_spec = ["--", ".", f":(exclude){rel_reviews}"]
        except ValueError:
            exclude_spec = []

        st_proc = _run_git(repo_dir, ["status", "--porcelain", *exclude_spec], runner=git_runner)
        diff_proc = _run_git(repo_dir, ["diff", "--no-ext-diff", "--no-textconv", "--stat"], runner=git_runner)
        snap["git_status"] = st_proc.stdout or ""
        snap["git_diff_stat"] = diff_proc.stdout or ""
    return snap


def _build_context_section(context_paths: list[str]) -> str:
    if not context_paths:
        return ""
    blocks = ["### 参考上下文（Context）"]
    for raw_p in context_paths:
        p = Path(raw_p)
        content = p.read_text(encoding="utf-8")
        blocks.append(f"#### 来源文件：`{p.name}`\n```markdown\n{content.strip()}\n```")
    return "\n\n".join(blocks)


def _load_rubric(profile: str, rubric_path: str | None) -> str:
    if rubric_path:
        return Path(rubric_path).read_text(encoding="utf-8").strip()
    builtin = PROFILES_DIR / f"{profile}.md"
    if not builtin.exists():
        raise FileNotFoundError(f"Built-in profile rubric not found: {builtin}")
    return builtin.read_text(encoding="utf-8").strip()


def _build_workspace_diff_overview(
    repo_dir: Path,
    target_path: Path,
    reviews_dir: Path,
    *,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    exclude_spec: list[str] = []
    try:
        rel_reviews = reviews_dir.resolve().relative_to(repo_dir.resolve()).as_posix()
        exclude_spec = ["--", ".", f":(exclude){rel_reviews}"]
    except ValueError:
        exclude_spec = []

    st_proc = _run_git(repo_dir, ["status", "--porcelain", *exclude_spec], runner=git_runner)
    stat_proc = _run_git(repo_dir, ["diff", "--no-ext-diff", "--no-textconv", "--stat"], runner=git_runner)
    status_text = (st_proc.stdout or "").strip() or "(clean)"
    stat_text = (stat_proc.stdout or "").strip() or "(no tracked diff stat)"
    return "\n".join([
        "### 工作区目录引用模式（Workspace Review Mode）",
        f"- **项目根目录**: `{repo_dir}`",
        f"- **完整 Diff 快照文件**: `{target_path}`（可用只读 Read 工具按需分段查阅）",
        "- **要求**：请使用只读工具（`Read` / `Grep` / `Glob`）主动查阅下方变更文件与未跟踪新文件，核对跨文件引用、导出兼容与边界测试，并在 `summary` 中列出实际核查过的文件范围。",
        "",
        "#### `git status --porcelain`（含未跟踪新文件 `??`）",
        "```text",
        status_text,
        "```",
        "",
        "#### `git diff --stat`",
        "```text",
        stat_text,
        "```",
    ])


def normalize_openai_base_url(raw_url: str) -> str:
    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid base_url {raw_url!r}: only http:// and https:// URLs are allowed.")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not contain embedded userinfo credentials.")
    cleaned = url.rstrip("/")
    if cleaned.endswith("/chat/completions"):
        cleaned = cleaned[: -len("/chat/completions")].rstrip("/")
    return cleaned


def validate_acp_cmd(raw_cmd: str) -> str:
    cmd = raw_cmd.strip()
    if not cmd:
        raise ValueError("acp adapter requires a non-empty acp_cmd.")
    tokens = shlex.split(cmd)
    if not tokens:
        raise ValueError("acp_cmd must contain at least one executable token.")
    if SECRET_CMD_RE.search(cmd):
        raise ValueError("acp_cmd appears to contain an inline secret/token; pass credentials via environment variables.")
    return cmd


def validate_preset_session_id(agent_name: str, session_id: str | None) -> str | None:
    if session_id is None:
        return None
    if agent_name == "openai-compat":
        if not HTTP_SESSION_ID_RE.match(session_id):
            raise ValueError(
                f"Invalid openai-compat session_id {session_id!r}: must match ^http-[0-9a-f]{{12}}$."
            )
    elif agent_name == "acp":
        if "/" in session_id or "\\" in session_id or ".." in session_id or not session_id.strip():
            raise ValueError(f"Invalid acp session_id {session_id!r}.")
    return session_id


def _build_role_agent_config(
    role: str,
    agent_name: str,
    *,
    base_url: str | None,
    model: str | None,
    api_key_env: str | None,
    acp_cmd: str | None,
    workspace_review: bool,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {"base_url": None, "model": None, "api_key_env": None, "acp_cmd": None}
    if agent_name == "openai-compat":
        if workspace_review:
            raise ValueError(
                f"{role} agent 'openai-compat' has no local filesystem access and cannot be used with --workspace-review."
            )
        if not model or not model.strip():
            raise ValueError(f"{role} agent 'openai-compat' requires --{role}-model.")
        cfg["base_url"] = normalize_openai_base_url(base_url or DEFAULT_OPENAI_BASE_URL)
        cfg["model"] = model.strip()
        if api_key_env:
            cfg["api_key_env"] = api_key_env.strip()
            if not os.environ.get(cfg["api_key_env"]):
                print(
                    f"[warning] Environment variable '{cfg['api_key_env']}' is not currently set.",
                    file=sys.stderr,
                )
    elif agent_name == "acp":
        if not acp_cmd or not acp_cmd.strip():
            raise ValueError(f"{role} agent 'acp' requires --{role}-acp-cmd.")
        cfg["acp_cmd"] = validate_acp_cmd(acp_cmd)
    return cfg


def _session_inherit_key(agent_name: str, cfg: dict[str, Any] | None) -> tuple[str, ...]:
    c = cfg or {}
    if agent_name == "openai-compat":
        raw_url = c.get("base_url") or DEFAULT_OPENAI_BASE_URL
        try:
            norm_url = normalize_openai_base_url(str(raw_url))
        except ValueError:
            norm_url = str(raw_url).rstrip("/")
        return ("openai-compat", norm_url, str(c.get("model") or ""))
    if agent_name == "acp":
        return ("acp", str(c.get("acp_cmd") or ""))
    return (agent_name,)


def _inherit_sessions_by_agent(
    state_path: Path,
    primary_agent: str,
    secondary_agent: str,
    primary_cfg: dict[str, Any],
    secondary_cfg: dict[str, Any],
    primary_session_id: str | None,
    secondary_session_id: str | None,
) -> tuple[str | None, str | None]:
    if not state_path.exists():
        return primary_session_id, secondary_session_id
    try:
        old = load_state(state_path)
    except Exception:
        return primary_session_id, secondary_session_id
    old_agents = old.get("agents") or {}
    old_sessions = old.get("sessions") or {}
    old_cfgs = old.get("agent_configs") or {}
    key_sid_map: dict[tuple[str, ...], str] = {}
    if old_agents.get("primary") and old_sessions.get("primary_session_id"):
        k = _session_inherit_key(str(old_agents["primary"]), old_cfgs.get("primary"))
        key_sid_map[k] = str(old_sessions["primary_session_id"])
    if old_agents.get("secondary") and old_sessions.get("secondary_session_id"):
        k = _session_inherit_key(str(old_agents["secondary"]), old_cfgs.get("secondary"))
        key_sid_map[k] = str(old_sessions["secondary_session_id"])
    return (
        primary_session_id or key_sid_map.get(_session_inherit_key(primary_agent, primary_cfg)),
        secondary_session_id or key_sid_map.get(_session_inherit_key(secondary_agent, secondary_cfg)),
    )


def cmd_init(
    *,
    target_path: Path | None = None,
    git_diff_args: str | None = None,
    repo_dir: Path | None = None,
    reviews_dir: Path | None = None,
    profile: str | None = None,
    mode: str | None = None,
    context_paths: list[Path] | None = None,
    rubric_path: Path | None = None,
    primary_agent: str = "doubao",
    secondary_agent: str = "codebuddy",
    primary_base_url: str | None = None,
    secondary_base_url: str | None = None,
    primary_model: str | None = None,
    secondary_model: str | None = None,
    primary_api_key_env: str | None = None,
    secondary_api_key_env: str | None = None,
    primary_acp_cmd: str | None = None,
    secondary_acp_cmd: str | None = None,
    primary_session_id: str | None = None,
    secondary_session_id: str | None = None,
    max_rounds: int = MAX_ROUNDS,
    effort: str = "medium",
    timeout: int = DEFAULT_TIMEOUT_SEC,
    readonly_tools: str | None = None,
    max_turns: int | None = None,
    max_target_chars: int = DEFAULT_MAX_TARGET_CHARS,
    workspace_review: bool = False,
    fresh_sessions: bool = False,
    force: bool = False,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    if bool(target_path) == bool(git_diff_args):
        raise ValueError("Specify exactly one of target_path or git_diff_args.")

    # Validate adapters exist via registry
    p_adapter = get_adapter(primary_agent)
    s_adapter = get_adapter(secondary_agent)

    # Validate role-specific agent configs & preset session IDs before touching disk
    p_cfg = _build_role_agent_config(
        "primary",
        primary_agent,
        base_url=primary_base_url,
        model=primary_model,
        api_key_env=primary_api_key_env,
        acp_cmd=primary_acp_cmd,
        workspace_review=workspace_review,
    )
    s_cfg = _build_role_agent_config(
        "secondary",
        secondary_agent,
        base_url=secondary_base_url,
        model=secondary_model,
        api_key_env=secondary_api_key_env,
        acp_cmd=secondary_acp_cmd,
        workspace_review=workspace_review,
    )
    primary_session_id = validate_preset_session_id(primary_agent, primary_session_id)
    secondary_session_id = validate_preset_session_id(secondary_agent, secondary_session_id)

    resolved_repo: Path | None = repo_dir.resolve() if repo_dir else None
    if git_diff_args is not None:
        resolved_repo = (repo_dir or Path.cwd()).resolve()
        resolved_profile = profile or "diff"
        resolved_reviews_dir = (reviews_dir or (resolved_repo / ".reviews")).resolve()
        state_path = resolved_reviews_dir / "review-state.json"
        if state_path.exists() and not force:
            raise FileExistsError(
                f"State file already exists: {state_path}. Pass --force or a new --reviews-dir."
            )
        if state_path.exists() and force and not fresh_sessions:
            primary_session_id, secondary_session_id = _inherit_sessions_by_agent(
                state_path, primary_agent, secondary_agent, p_cfg, s_cfg, primary_session_id, secondary_session_id
            )
        diff_content = capture_git_diff(resolved_repo, git_diff_args, git_runner=git_runner)
        if not workspace_review:
            enforce_target_size_budget(diff_content, max_target_chars, is_diff=True)
        resolved_target = resolved_reviews_dir / "target.diff"
        atomic_write_text(resolved_target, diff_content)
        _warn_untracked_files(resolved_repo, resolved_reviews_dir, git_runner=git_runner)
    else:
        assert target_path is not None
        resolved_target = target_path.resolve()
        if not resolved_target.exists():
            raise FileNotFoundError(f"Target file not found: {resolved_target}")
        resolved_profile = profile or "spec"
        resolved_reviews_dir = (reviews_dir or (resolved_target.parent / "reviews")).resolve()
        state_path = resolved_reviews_dir / "review-state.json"
        if state_path.exists() and not force:
            raise FileExistsError(
                f"State file already exists: {state_path}. Pass --force or a new --reviews-dir."
            )
        if state_path.exists() and force and not fresh_sessions:
            primary_session_id, secondary_session_id = _inherit_sessions_by_agent(
                state_path, primary_agent, secondary_agent, p_cfg, s_cfg, primary_session_id, secondary_session_id
            )
        if not workspace_review:
            enforce_target_size_budget(
                resolved_target.read_text(encoding="utf-8"),
                max_target_chars,
                is_diff=(resolved_profile == "diff"),
            )

    resolved_contexts: list[Path] = []
    for cp in context_paths or []:
        rcp = cp.resolve()
        if not rcp.exists():
            raise FileNotFoundError(f"Context file not found: {rcp}")
        resolved_contexts.append(rcp)

    resolved_rubric: Path | None = None
    if rubric_path is not None:
        resolved_rubric = rubric_path.resolve()
        if not resolved_rubric.exists():
            raise FileNotFoundError(f"Rubric file not found: {resolved_rubric}")

    st = init_state(
        resolved_target,
        reviews_dir=resolved_reviews_dir,
        profile=resolved_profile,
        mode=mode,
        repo_dir=resolved_repo,
        git_diff_args=git_diff_args,
        context_paths=resolved_contexts,
        rubric_path=resolved_rubric,
        primary_agent=primary_agent,
        secondary_agent=secondary_agent,
        primary_readonly_enforced=p_adapter.supports_readonly_tools,
        secondary_readonly_enforced=s_adapter.supports_readonly_tools,
        primary_supports_local_fs=p_adapter.supports_local_fs,
        secondary_supports_local_fs=s_adapter.supports_local_fs,
        primary_agent_config=p_cfg,
        secondary_agent_config=s_cfg,
        primary_session_id=primary_session_id,
        secondary_session_id=secondary_session_id,
        max_rounds=max_rounds,
        effort=effort,
        timeout=timeout,
        readonly_tools=readonly_tools,
        max_turns=max_turns,
        max_target_chars=max_target_chars,
        workspace_review=workspace_review,
    )
    save_state(state_path, st)

    if not p_adapter.supports_readonly_tools:
        print(
            f"[notice] Primary adapter '{primary_agent}' does not natively enforce CLI readonly_tools; "
            "integrity check will guard target/workspace.",
            file=sys.stderr,
        )
    if not s_adapter.supports_readonly_tools:
        print(
            f"[notice] Secondary adapter '{secondary_agent}' does not natively enforce CLI readonly_tools; "
            "integrity check will guard target/workspace.",
            file=sys.stderr,
        )
    return st


def run_round(
    state_path: Path,
    *,
    changelog_text: str = "",
    confirm_revision: bool = False,
    primary_session_id: str | None = None,
    secondary_session_id: str | None = None,
    timeout_sec: int | None = None,
    effort: str | None = None,
    readonly_tools: str | None = None,
    max_turns: int | None = None,
    use_wsl: bool | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    git_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    st_path = state_path.resolve()
    if not st_path.exists():
        raise FileNotFoundError(f"State file not found (run 'init' first): {st_path}")

    st = load_state(st_path)
    if st["status"] in TERMINAL_STATUSES:
        raise RuntimeError(
            f"Review already in terminal state '{st['status']}' (round {st['round']}/{st['max_rounds']}). "
            "Refusing to run another round."
        )
    if int(st["round"]) > int(st["max_rounds"]):
        raise RuntimeError(
            f"Current round {st['round']} exceeds max_rounds {st['max_rounds']}. Refusing to continue."
        )

    # Validate readonly_tools override upfront before any side effects
    effective_options = dict(st["options"])
    if readonly_tools is not None:
        effective_options["readonly_tools"] = validate_readonly_tools(readonly_tools)
    else:
        effective_options["readonly_tools"] = validate_readonly_tools(str(effective_options.get("readonly_tools", "")))
    if timeout_sec is not None:
        effective_options["timeout"] = int(timeout_sec)
    if effort is not None:
        effective_options["effort"] = effort
    if max_turns is not None:
        effective_options["max_turns"] = int(max_turns)

    # Human confirmation gate (e.g., resume profile)
    if st.get("pending_confirmation"):
        if not confirm_revision:
            raise RuntimeError(
                "Revision requires explicit human confirmation (pending_confirmation=true). "
                "Re-run with --confirm-revision after user approval."
            )
        st["pending_confirmation"] = False

    if primary_session_id:
        st["sessions"]["primary_session_id"] = primary_session_id
    if secondary_session_id:
        st["sessions"]["secondary_session_id"] = secondary_session_id
    if st["status"] == "ABORTED_CLI_ERROR":
        st["status"] = "IN_PROGRESS"
    save_state(st_path, st)

    effective_wsl = (platform.system() == "Windows") if use_wsl is None else use_wsl
    current_round = int(st["round"])
    max_rounds = int(st["max_rounds"])
    reviews_dir = Path(st["reviews_dir"])
    reviews_dir.mkdir(parents=True, exist_ok=True)
    target_path = Path(st["target_path"])
    repo_dir = Path(st["repo_dir"]) if st.get("repo_dir") else None
    failed_step = st.get("failed_step")

    # Step 2: Refresh git diff on round >= 2 (unless resuming directly at secondary)
    if st.get("git_diff_args") and current_round >= 2 and failed_step != "secondary":
        assert repo_dir is not None
        try:
            refreshed = capture_git_diff(repo_dir, st["git_diff_args"], git_runner=git_runner)
            atomic_write_text(target_path, refreshed)
        except Exception:
            st["status"] = "ABORTED_CLI_ERROR"
            st["failed_step"] = "refresh"
            save_state(st_path, st)
            raise

    if st.get("workspace_review") and repo_dir is not None and st.get("git_diff_args"):
        base_target_content = _build_workspace_diff_overview(
            repo_dir, target_path, reviews_dir, git_runner=git_runner
        )
    else:
        base_target_content = target_path.read_text(encoding="utf-8")
        if not st.get("workspace_review"):
            max_chars = int(effective_options.get("max_target_chars", DEFAULT_MAX_TARGET_CHARS))
            enforce_target_size_budget(base_target_content, max_chars, is_diff=(st["profile"] == "diff"))
    schema_json = json.dumps(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")), ensure_ascii=False)
    templates = load_templates()
    rubric_content = _load_rubric(st["profile"], st.get("rubric_path"))
    context_section = _build_context_section(st.get("context_paths", []))
    workdir = str(repo_dir if repo_dir else target_path.parent)

    p_agent = st["agents"]["primary"]
    s_agent = st["agents"]["secondary"]
    p_adapter = get_adapter(p_agent)
    s_adapter = get_adapter(s_agent)
    agent_cfgs = st.get("agent_configs") or {}

    def _target_for_role(adapter_obj: Any) -> str:
        if st.get("workspace_review") and repo_dir is not None and st.get("git_diff_args"):
            return base_target_content
        if repo_dir is not None:
            if not getattr(adapter_obj, "supports_local_fs", True):
                return (
                    "> 注意：当前审稿模型无本地文件系统访问权限，请仅基于下方提供的全文内容评审，严禁编造未展示的文件内容。\n\n"
                    + base_target_content
                )
            if effective_options.get("readonly_tools"):
                return (
                    f"> 关联代码仓库根目录：`{repo_dir}`（请使用只读工具核对真实代码契约、调用方与测试）\n\n"
                    + base_target_content
                )
        return base_target_content

    common_vars = {
        "ROUND": str(current_round),
        "MAX_ROUNDS": str(max_rounds),
        "PROFILE": st["profile"],
        "RUBRIC_CONTENT": rubric_content,
        "CONTEXT_SECTION": context_section,
        "TARGET_LABEL": target_path.name,
        "SCHEMA_JSON": schema_json,
        "CHANGELOG_CONTENT": changelog_text.strip() or "(未提供修订说明)",
    }

    def _check_integrity_or_escalate(before: dict[str, str], role: str, agent_name: str) -> None:
        after = _snapshot_integrity(target_path, repo_dir, reviews_dir, git_runner=git_runner)
        if after != before:
            detail = (
                f"Integrity mismatch before/after {role} ({agent_name}):\n"
                f"- before: `{json.dumps(before, ensure_ascii=False)}`\n"
                f"- after:  `{json.dumps(after, ensure_ascii=False)}`"
            )
            st["status"] = "ESCALATED_TO_HUMAN"
            st["failed_step"] = "integrity"
            esc_path = reviews_dir / "escalation-summary.md"
            atomic_write_text(esc_path, render_integrity_escalation_summary(st, role, agent_name, detail))
            save_state(st_path, st)
            raise RuntimeError(f"Read-only integrity violation detected during {role} ({agent_name}). Escalated to human.")

    # Step 3: Primary stage (skip if resuming from secondary failure with existing primary report)
    existing_p_report = st.get("current_round_primary_report")
    skip_primary = (
        failed_step == "secondary"
        and bool(existing_p_report)
        and Path(existing_p_report).exists()
    )

    p_verdict: dict[str, Any] | None = None
    if skip_primary:
        p_md_path = Path(existing_p_report)
        p_md = p_md_path.read_text(encoding="utf-8")
        p_verdict = st.get("current_round_primary_verdict")
    else:
        p_sid_existing = validate_preset_session_id(p_agent, st["sessions"].get("primary_session_id"))
        p_is_resume = current_round > 1 or bool(p_sid_existing)
        p_tpl_key = "primary_resume" if current_round > 1 else "primary_round_1"
        p_prompt = render_template(
            templates[p_tpl_key],
            {**common_vars, "AGENT_NAME": p_agent, "TARGET_CONTENT": _target_for_role(p_adapter)},
        )
        p_options = {
            **effective_options,
            "reviews_dir": str(reviews_dir),
            "agent_config": dict(agent_cfgs.get("primary") or {}),
        }

        before_snap = _snapshot_integrity(target_path, repo_dir, reviews_dir, git_runner=git_runner)
        try:
            p_sid, p_verdict = invoke_agent(
                p_agent,
                p_prompt,
                workdir=workdir,
                session_id=p_sid_existing,
                is_resume=p_is_resume,
                schema_json=schema_json,
                require_audit=False,
                options=p_options,
                use_wsl=effective_wsl,
                runner=runner,
            )
        except CliAdapterError:
            st["status"] = "ABORTED_CLI_ERROR"
            st["failed_step"] = "primary"
            save_state(st_path, st)
            raise

        _check_integrity_or_escalate(before_snap, "primary", p_agent)
        st["sessions"]["primary_session_id"] = p_sid
        p_md = render_review_markdown("primary", p_agent, current_round, p_verdict)
        p_md_path = reviews_dir / f"round-{current_round}-primary-{p_agent}.md"
        atomic_write_text(p_md_path, p_md)
        st["current_round_primary_report"] = str(p_md_path)
        st["current_round_primary_verdict"] = p_verdict
        st["failed_step"] = None
        save_state(st_path, st)

    # Step 4: Secondary stage
    s_sid_existing = validate_preset_session_id(s_agent, st["sessions"].get("secondary_session_id"))
    s_is_resume = current_round > 1 or bool(s_sid_existing)
    s_tpl_key = "secondary_resume" if current_round > 1 else "secondary_round_1"
    s_prompt = render_template(
        templates[s_tpl_key],
        {
            **common_vars,
            "AGENT_NAME": s_agent,
            "PRIMARY_AGENT": p_agent,
            "PRIMARY_REVIEW_MD": p_md,
            "TARGET_CONTENT": _target_for_role(s_adapter),
        },
    )
    s_options = {
        **effective_options,
        "reviews_dir": str(reviews_dir),
        "agent_config": dict(agent_cfgs.get("secondary") or {}),
    }

    before_snap_s = _snapshot_integrity(target_path, repo_dir, reviews_dir, git_runner=git_runner)
    try:
        s_sid, s_verdict = invoke_agent(
            s_agent,
            s_prompt,
            workdir=workdir,
            session_id=s_sid_existing,
            is_resume=s_is_resume,
            schema_json=schema_json,
            require_audit=True,
            options=s_options,
            use_wsl=effective_wsl,
            runner=runner,
        )
    except CliAdapterError:
        st["status"] = "ABORTED_CLI_ERROR"
        st["failed_step"] = "secondary"
        save_state(st_path, st)
        raise

    _check_integrity_or_escalate(before_snap_s, "secondary", s_agent)
    st["sessions"]["secondary_session_id"] = s_sid
    s_md = render_review_markdown("secondary", s_agent, current_round, s_verdict, primary_agent=p_agent)
    s_md_path = reviews_dir / f"round-{current_round}-secondary-{s_agent}.md"
    atomic_write_text(s_md_path, s_md)

    # Step 5: Gate evaluation & state transition
    assert p_verdict is not None
    new_status, next_action = evaluate_gate(st, p_verdict, s_verdict)
    st["status"] = new_status
    st["failed_step"] = None
    st["current_round_primary_report"] = None
    st.pop("current_round_primary_verdict", None)

    st["history"].append({
        "round": current_round,
        "primary_agent": p_agent,
        "primary_verdict": p_verdict["verdict"],
        "primary_blocking_count": len(p_verdict.get("blocking_issues", [])),
        "primary_report": str(p_md_path),
        "secondary_agent": s_agent,
        "secondary_verdict": s_verdict["verdict"],
        "secondary_blocking_count": len(s_verdict.get("blocking_issues", [])),
        "secondary_report": str(s_md_path),
        "gate_action": next_action,
        "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    })

    escalation_path: Path | None = None
    if next_action == "REVISE":
        st["round"] = current_round + 1
        if st.get("require_confirm_before_revise"):
            st["pending_confirmation"] = True
    elif next_action == "ESCALATE":
        escalation_path = reviews_dir / "escalation-summary.md"
        atomic_write_text(escalation_path, render_escalation_summary(st, p_verdict, s_verdict))

    save_state(st_path, st)

    return {
        "round_completed": current_round,
        "status": new_status,
        "next_action": next_action,
        "pending_confirmation": bool(st.get("pending_confirmation", False)),
        "primary_agent": p_agent,
        "primary_verdict": p_verdict["verdict"],
        "secondary_agent": s_agent,
        "secondary_verdict": s_verdict["verdict"],
        "primary_review_path": str(p_md_path),
        "secondary_review_path": str(s_md_path),
        "escalation_summary_path": str(escalation_path) if escalation_path else None,
        "sessions": dict(st["sessions"]),
    }


def _build_parser() -> argparse.ArgumentParser:
    adapters = list_adapters()
    parser = argparse.ArgumentParser(
        description="Generic multi-agent cross-review orchestrator (spec / diff / resume)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize reviews/review-state.json for a target file or git diff.")
    src_group = p_init.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--target", default=None, help="Path to target file (spec.md / resume.md / pr.diff)")
    src_group.add_argument("--git-diff", default=None, help="Git diff arguments, e.g. '--staged' or 'HEAD~1..HEAD'")
    p_init.add_argument("--repo", default=None, help="Git repository directory (default: cwd, used with --git-diff)")
    p_init.add_argument("--reviews-dir", default=None, help="Custom reviews output directory")
    p_init.add_argument("--profile", choices=list(VALID_PROFILES), default=None, help="Review profile (spec|diff|resume)")
    p_init.add_argument("--mode", choices=list(VALID_MODES), default=None, help="Governance mode (advisory|iterative)")
    p_init.add_argument("--context", action="append", default=[], help="Reference context file (repeatable)")
    p_init.add_argument("--rubric", default=None, help="Custom rubric file overriding built-in profile rubric")
    p_init.add_argument("--primary", choices=adapters, default="doubao", help="Primary reviewer adapter")
    p_init.add_argument("--secondary", choices=adapters, default="codebuddy", help="Secondary cross-reviewer adapter")
    p_init.add_argument("--primary-base-url", default=None, help="OpenAI-compatible base URL for primary")
    p_init.add_argument("--secondary-base-url", default=None, help="OpenAI-compatible base URL for secondary")
    p_init.add_argument("--primary-model", default=None, help="Model name for primary openai-compat adapter")
    p_init.add_argument("--secondary-model", default=None, help="Model name for secondary openai-compat adapter")
    p_init.add_argument("--primary-api-key-env", default=None, help="Env var name holding API key for primary")
    p_init.add_argument("--secondary-api-key-env", default=None, help="Env var name holding API key for secondary")
    p_init.add_argument("--primary-acp-cmd", default=None, help="ACP server command for primary acp adapter")
    p_init.add_argument("--secondary-acp-cmd", default=None, help="ACP server command for secondary acp adapter")
    p_init.add_argument("--max-rounds", type=int, default=MAX_ROUNDS, help="Max rounds for iterative mode (default: 3)")
    p_init.add_argument("--max-target-chars", type=int, default=DEFAULT_MAX_TARGET_CHARS, help="Fail-fast target char budget (default: 60000; 0 disables)")
    p_init.add_argument("--workspace-review", action="store_true", help="Pass repo directory + compact diff overview for agent-driven exploration of large refactors")
    p_init.add_argument("--primary-session-id", default=None, help="Preset primary session ID to resume")
    p_init.add_argument("--secondary-session-id", default=None, help="Preset secondary session ID to resume")
    p_init.add_argument("--fresh-sessions", action="store_true", help="Do not inherit previous session IDs when using --force")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing review-state.json (inherits sessions by agent unless --fresh-sessions)")

    p_run = sub.add_parser("run-round", help="Execute one primary -> secondary cross-review round.")
    st_group = p_run.add_mutually_exclusive_group(required=True)
    st_group.add_argument("--state", default=None, help="Path to review-state.json")
    st_group.add_argument("--target", default=None, help="Target file alias (resolves to <target-dir>/reviews/review-state.json)")
    p_run.add_argument("--changelog", default="", help="Optional markdown file with revision notes for round >= 2")
    p_run.add_argument("--confirm-revision", action="store_true", help="Explicitly confirm human-approved revision")
    p_run.add_argument("--primary-session-id", default=None, help="Override/bind primary session ID")
    p_run.add_argument("--secondary-session-id", default=None, help="Override/bind secondary session ID")
    p_run.add_argument("--timeout", type=int, default=None, help="Per-CLI timeout in seconds (default: 360)")
    p_run.add_argument("--effort", default=None, help="Reasoning effort level")
    p_run.add_argument("--readonly-tools", default=None, help="Read-only tool allowlist (e.g. '' or 'Read,Grep,Glob')")
    p_run.add_argument("--max-turns", type=int, default=None, help="Max agentic turns for supporting adapters")
    wsl_group = p_run.add_mutually_exclusive_group()
    wsl_group.add_argument("--wsl", dest="use_wsl", action="store_true", default=None, help="Force WSL wrapper")
    wsl_group.add_argument("--no-wsl", dest="use_wsl", action="store_false", help="Run CLIs directly without WSL")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = cmd_init(
                target_path=Path(args.target) if args.target else None,
                git_diff_args=args.git_diff,
                repo_dir=Path(args.repo) if args.repo else None,
                reviews_dir=Path(args.reviews_dir) if args.reviews_dir else None,
                profile=args.profile,
                mode=args.mode,
                context_paths=[Path(c) for c in args.context],
                rubric_path=Path(args.rubric) if args.rubric else None,
                primary_agent=args.primary,
                secondary_agent=args.secondary,
                primary_base_url=args.primary_base_url,
                secondary_base_url=args.secondary_base_url,
                primary_model=args.primary_model,
                secondary_model=args.secondary_model,
                primary_api_key_env=args.primary_api_key_env,
                secondary_api_key_env=args.secondary_api_key_env,
                primary_acp_cmd=args.primary_acp_cmd,
                secondary_acp_cmd=args.secondary_acp_cmd,
                primary_session_id=args.primary_session_id,
                secondary_session_id=args.secondary_session_id,
                max_rounds=args.max_rounds,
                max_target_chars=args.max_target_chars,
                workspace_review=args.workspace_review,
                fresh_sessions=args.fresh_sessions,
                force=args.force,
            )
        elif args.command == "run-round":
            st_path = Path(args.state) if args.state else (Path(args.target).resolve().parent / "reviews" / "review-state.json")
            changelog_text = Path(args.changelog).read_text(encoding="utf-8") if args.changelog else ""
            result = run_round(
                st_path,
                changelog_text=changelog_text,
                confirm_revision=args.confirm_revision,
                primary_session_id=args.primary_session_id,
                secondary_session_id=args.secondary_session_id,
                timeout_sec=args.timeout,
                effort=args.effort,
                readonly_tools=args.readonly_tools,
                max_turns=args.max_turns,
                use_wsl=args.use_wsl,
            )
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
