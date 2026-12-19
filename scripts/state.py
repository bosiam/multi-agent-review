"""State management, profile defaults, verdict validation, gate evaluation, and report rendering."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ROUNDS = 3
DEFAULT_TIMEOUT_SEC = 360
DEFAULT_MAX_TARGET_CHARS = 60_000
VALID_PROFILES = ("spec", "diff", "resume")
VALID_MODES = ("advisory", "iterative")
VALID_VERDICTS = ("APPROVE", "CHANGES_REQUESTED", "NEEDS_HUMAN_CLARIFICATION")
VALID_SEVERITIES = ("critical", "major")
VALID_STANCES = ("AGREE", "DISAGREE", "PARTIAL")
TERMINAL_STATUSES = ("ADVISORY_DONE", "APPROVED", "ESCALATED_TO_HUMAN")
VALID_FAILED_STEPS = (None, "refresh", "primary", "secondary", "integrity")
READONLY_TOOL_ALLOWLIST = frozenset({"Read", "Grep", "Glob"})

PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "spec": {
        "mode": "iterative",
        "require_confirm_before_revise": False,
        "readonly_tools": "",
        "max_turns": 1,
    },
    "diff": {
        "mode": "advisory",
        "require_confirm_before_revise": False,
        "readonly_tools": "Read,Grep,Glob",
        "max_turns": 5,
    },
    "resume": {
        "mode": "iterative",
        "require_confirm_before_revise": True,
        "readonly_tools": "",
        "max_turns": 1,
    },
}


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def validate_readonly_tools(tools: str) -> str:
    stripped = tools.strip()
    if not stripped:
        return ""
    tokens = [part.strip() for part in stripped.split(",") if part.strip()]
    disallowed = [t for t in tokens if t not in READONLY_TOOL_ALLOWLIST]
    if disallowed:
        allowed = ", ".join(sorted(READONLY_TOOL_ALLOWLIST))
        raise ValueError(
            f"Disallowed non-readonly tool(s): {disallowed}. Allowed readonly tools: [{allowed}] or empty string."
        )
    return ",".join(tokens)


def init_state(
    target_path: Path,
    *,
    reviews_dir: Path,
    profile: str = "spec",
    mode: str | None = None,
    repo_dir: Path | None = None,
    git_diff_args: str | None = None,
    context_paths: list[Path] | None = None,
    rubric_path: Path | None = None,
    primary_agent: str = "doubao",
    secondary_agent: str = "codebuddy",
    primary_readonly_enforced: bool = False,
    secondary_readonly_enforced: bool = True,
    primary_supports_local_fs: bool = True,
    secondary_supports_local_fs: bool = True,
    primary_agent_config: dict[str, Any] | None = None,
    secondary_agent_config: dict[str, Any] | None = None,
    primary_session_id: str | None = None,
    secondary_session_id: str | None = None,
    max_rounds: int = MAX_ROUNDS,
    effort: str = "medium",
    timeout: int = DEFAULT_TIMEOUT_SEC,
    readonly_tools: str | None = None,
    max_turns: int | None = None,
    max_target_chars: int = DEFAULT_MAX_TARGET_CHARS,
    workspace_review: bool = False,
) -> dict[str, Any]:
    if profile not in VALID_PROFILES:
        raise ValueError(f"Invalid profile: {profile!r}. Must be one of {VALID_PROFILES}")
    if max_rounds < 1:
        raise ValueError("max_rounds must be >= 1")

    defaults = PROFILE_DEFAULTS[profile]
    resolved_mode = mode or defaults["mode"]
    if resolved_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode: {resolved_mode!r}. Must be one of {VALID_MODES}")

    any_local_fs = primary_supports_local_fs or secondary_supports_local_fs
    use_repo_tools = any_local_fs and (workspace_review or (repo_dir is not None and profile in ("spec", "diff")))
    if not any_local_fs:
        default_tools = ""
        default_turns = 1
    else:
        default_tools = "Read,Grep,Glob" if use_repo_tools else defaults["readonly_tools"]
        default_turns = 15 if workspace_review else (10 if (repo_dir is not None and profile == "spec") else defaults["max_turns"])

    resolved_tools = validate_readonly_tools(
        default_tools if readonly_tools is None else readonly_tools
    )
    resolved_max_turns = default_turns if max_turns is None else max_turns

    def _norm_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
        base = {"base_url": None, "model": None, "api_key_env": None, "acp_cmd": None}
        if cfg:
            for k in base:
                if k in cfg:
                    base[k] = cfg[k]
        return base

    return {
        "target_path": str(target_path),
        "reviews_dir": str(reviews_dir),
        "repo_dir": str(repo_dir) if repo_dir else None,
        "git_diff_args": git_diff_args,
        "workspace_review": bool(workspace_review),
        "profile": profile,
        "mode": resolved_mode,
        "require_confirm_before_revise": bool(defaults["require_confirm_before_revise"]),
        "pending_confirmation": False,
        "context_paths": [str(p) for p in (context_paths or [])],
        "rubric_path": str(rubric_path) if rubric_path else None,
        "options": {
            "readonly_tools": resolved_tools,
            "max_turns": int(resolved_max_turns),
            "effort": effort,
            "timeout": int(timeout),
            "max_target_chars": int(max_target_chars),
        },
        "agents": {
            "primary": primary_agent,
            "primary_readonly_enforced": bool(primary_readonly_enforced),
            "secondary": secondary_agent,
            "secondary_readonly_enforced": bool(secondary_readonly_enforced),
        },
        "agent_configs": {
            "primary": _norm_cfg(primary_agent_config),
            "secondary": _norm_cfg(secondary_agent_config),
        },
        "sessions": {
            "primary_session_id": primary_session_id,
            "secondary_session_id": secondary_session_id,
        },
        "status": "IN_PROGRESS",
        "failed_step": None,
        "current_round_primary_report": None,
        "round": 1,
        "max_rounds": max_rounds,
        "history": [],
    }


def load_state(state_path: Path) -> dict[str, Any]:
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(
        state_path,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def validate_verdict(payload: Any, require_audit: bool = False) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["Verdict payload must be a JSON object"]

    verdict = payload.get("verdict")
    if verdict not in VALID_VERDICTS:
        errors.append(f"Invalid or missing 'verdict': {verdict!r}")

    if not isinstance(payload.get("summary"), str) or not payload["summary"].strip():
        errors.append("Missing or non-string 'summary'")

    blocking = payload.get("blocking_issues")
    if not isinstance(blocking, list):
        errors.append("Missing or non-list 'blocking_issues'")
    else:
        for idx, item in enumerate(blocking):
            if not isinstance(item, dict):
                errors.append(f"blocking_issues[{idx}] must be an object")
                continue
            for field in ("id", "section", "issue", "suggested_fix"):
                if not isinstance(item.get(field), str) or not item[field].strip():
                    errors.append(f"blocking_issues[{idx}].{field} must be a non-empty string")
            if item.get("severity") not in VALID_SEVERITIES:
                errors.append(
                    f"blocking_issues[{idx}].severity must be one of {VALID_SEVERITIES}"
                )

    suggestions = payload.get("non_blocking_suggestions")
    if not isinstance(suggestions, list) or not all(isinstance(s, str) for s in suggestions):
        errors.append("Missing or invalid 'non_blocking_suggestions' (must be list of strings)")

    if require_audit:
        audit = payload.get("primary_findings_audit")
        if not isinstance(audit, list):
            errors.append("Secondary verdict requires list 'primary_findings_audit'")
        else:
            for idx, entry in enumerate(audit):
                if not isinstance(entry, dict):
                    errors.append(f"primary_findings_audit[{idx}] must be an object")
                    continue
                if not isinstance(entry.get("primary_issue_id"), str) or not entry["primary_issue_id"].strip():
                    errors.append(f"primary_findings_audit[{idx}].primary_issue_id must be a non-empty string")
                if entry.get("stance") not in VALID_STANCES:
                    errors.append(
                        f"primary_findings_audit[{idx}].stance must be one of {VALID_STANCES}"
                    )
                if not isinstance(entry.get("rationale"), str) or not entry["rationale"].strip():
                    errors.append(f"primary_findings_audit[{idx}].rationale must be a non-empty string")

    return errors


def evaluate_gate(
    state: dict[str, Any],
    primary_verdict: dict[str, Any],
    secondary_verdict: dict[str, Any],
) -> tuple[str, str]:
    if state.get("mode") == "advisory":
        return ("ADVISORY_DONE", "ADVISORY_DONE")

    p_v = primary_verdict["verdict"]
    s_v = secondary_verdict["verdict"]

    if p_v == "APPROVE" and s_v == "APPROVE":
        return ("APPROVED", "FINALIZE")

    if p_v == "NEEDS_HUMAN_CLARIFICATION" or s_v == "NEEDS_HUMAN_CLARIFICATION":
        return ("ESCALATED_TO_HUMAN", "ESCALATE")

    if int(state["round"]) >= int(state["max_rounds"]):
        return ("ESCALATED_TO_HUMAN", "ESCALATE")

    return ("IN_PROGRESS", "REVISE")


def render_review_markdown(
    role: str,
    agent_name: str,
    round_num: int,
    verdict: dict[str, Any],
    primary_agent: str | None = None,
) -> str:
    role_label = "主审" if role == "primary" else "交叉复审"
    lines = [
        f"# 第 {round_num} 轮审稿报告 — {role_label}（{agent_name}）",
        "",
        f"- **裁决结果（Verdict）**: `{verdict['verdict']}`",
        f"- **阻断项数量**: {len(verdict.get('blocking_issues', []))}",
        "",
        "## 总结",
        "",
        verdict["summary"].strip(),
        "",
        "## 阻断项（Blocking Issues）",
        "",
    ]

    blocking = verdict.get("blocking_issues", [])
    if not blocking:
        lines.append("_无。_")
    else:
        for item in blocking:
            lines.append(
                f"- **[{item['id']}] ({item['severity']}, {item['section']})**: {item['issue']}\n"
                f"  - **修改建议**: {item['suggested_fix']}"
            )

    if "primary_findings_audit" in verdict:
        audit_target = primary_agent or "主审"
        lines.extend(["", f"## 对主审（{audit_target}）意见的复核", ""])
        audits = verdict.get("primary_findings_audit", [])
        if not audits:
            lines.append("_无需要复核的主审阻断项。_")
        else:
            for entry in audits:
                lines.append(
                    f"- **{entry['primary_issue_id']}** -> `{entry['stance']}`: {entry['rationale']}"
                )

    lines.extend(["", "## 非阻断建议（Non-Blocking Suggestions）", ""])
    suggestions = verdict.get("non_blocking_suggestions", [])
    if not suggestions:
        lines.append("_无。_")
    else:
        for s in suggestions:
            lines.append(f"- {s}")

    lines.append("")
    return "\n".join(lines)


def render_escalation_summary(
    state: dict[str, Any],
    primary_verdict: dict[str, Any],
    secondary_verdict: dict[str, Any],
) -> str:
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    p_agent = state["agents"]["primary"]
    s_agent = state["agents"]["secondary"]
    lines = [
        "# 审稿转人工裁决摘要",
        "",
        "- **状态**: `ESCALATED_TO_HUMAN`",
        f"- **Profile / Mode**: `{state['profile']}` / `{state['mode']}`",
        f"- **待审对象**: `{state['target_path']}`",
        f"- **中止轮次**: 第 {state['round']} / {state['max_rounds']} 轮",
        f"- **生成时间**: {ts}",
        f"- **主审（{p_agent}）裁决**: `{primary_verdict['verdict']}`（会话 ID: `{state['sessions'].get('primary_session_id')}`）",
        f"- **交叉复审（{s_agent}）裁决**: `{secondary_verdict['verdict']}`（会话 ID: `{state['sessions'].get('secondary_session_id')}`）",
        "",
        f"## 未解决的主审（{p_agent}）阻断项",
        "",
    ]

    p_issues = primary_verdict.get("blocking_issues", [])
    if not p_issues:
        lines.append("_无。_")
    else:
        for item in p_issues:
            lines.append(
                f"- **[{item['id']}] ({item['severity']}, {item['section']})**: {item['issue']} — 建议: {item['suggested_fix']}"
            )

    lines.extend(["", f"## 未解决的交叉复审（{s_agent}）阻断项", ""])
    s_issues = secondary_verdict.get("blocking_issues", [])
    if not s_issues:
        lines.append("_无。_")
    else:
        for item in s_issues:
            lines.append(
                f"- **[{item['id']}] ({item['severity']}, {item['section']})**: {item['issue']} — 建议: {item['suggested_fix']}"
            )

    lines.extend(["", f"## 交叉复审（{s_agent}）对主审意见的复核", ""])
    audits = secondary_verdict.get("primary_findings_audit", [])
    if not audits:
        lines.append("_无。_")
    else:
        for entry in audits:
            lines.append(
                f"- **{entry['primary_issue_id']}** -> `{entry['stance']}`: {entry['rationale']}"
            )

    lines.extend([
        "",
        "## 待人工决策",
        "",
        "请基于以上未收敛分歧进行拍板，决定手动修订或直接定稿。",
        "",
    ])
    return "\n".join(lines)


def render_integrity_escalation_summary(
    state: dict[str, Any],
    role: str,
    agent_name: str,
    detail: str,
) -> str:
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    lines = [
        "# 审稿完整性违规告警（转人工介入）",
        "",
        "- **状态**: `ESCALATED_TO_HUMAN`",
        "- **失败阶段**: `integrity`",
        f"- **触发角色 / Agent**: `{role}` / `{agent_name}`",
        f"- **待审对象**: `{state['target_path']}`",
        f"- **轮次**: 第 {state['round']} / {state['max_rounds']} 轮",
        f"- **生成时间**: {ts}",
        "",
        "## 检测到未授权变更",
        "",
        detail,
        "",
        "## 后续处理建议",
        "",
        "审稿流程已强行终止并锁定终态（禁止自动续跑）。请人工检查工作区与目标文件，确认或还原变更后，再使用 `init --force` 或新的 `--reviews-dir` 重新发起审稿。",
        "",
    ]
    return "\n".join(lines)
