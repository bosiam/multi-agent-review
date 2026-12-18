import sys
import tempfile
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def make_verdict(
    verdict: str = "APPROVE",
    blocking_issues: list | None = None,
    suggestions: list | None = None,
    audit: list | None = None,
) -> dict:
    payload = {
        "verdict": verdict,
        "summary": f"审稿结论：{verdict}",
        "blocking_issues": blocking_issues or [],
        "non_blocking_suggestions": suggestions or [],
    }
    if audit is not None:
        payload["primary_findings_audit"] = audit
    return payload


class TestStateModule(unittest.TestCase):
    def test_profile_defaults(self):
        import state

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "doc.md"
            target.write_text("# Doc\n", encoding="utf-8")

            st_spec = state.init_state(target, reviews_dir=Path(tmp) / "r1", profile="spec")
            self.assertEqual(st_spec["mode"], "iterative")
            self.assertEqual(st_spec["options"]["readonly_tools"], "")
            self.assertEqual(st_spec["options"]["max_turns"], 1)
            self.assertFalse(st_spec["require_confirm_before_revise"])

            st_diff = state.init_state(target, reviews_dir=Path(tmp) / "r2", profile="diff")
            self.assertEqual(st_diff["mode"], "advisory")
            self.assertEqual(st_diff["options"]["readonly_tools"], "Read,Grep,Glob")
            self.assertEqual(st_diff["options"]["max_turns"], 5)
            self.assertFalse(st_diff["require_confirm_before_revise"])

            st_resume = state.init_state(target, reviews_dir=Path(tmp) / "r3", profile="resume")
            self.assertEqual(st_resume["mode"], "iterative")
            self.assertTrue(st_resume["require_confirm_before_revise"])
            self.assertFalse(st_resume["pending_confirmation"])

    def test_validate_verdict_and_primary_findings_audit(self):
        import state

        self.assertEqual(state.validate_verdict(make_verdict("APPROVE")), [])
        self.assertTrue(len(state.validate_verdict(make_verdict("APPROVE"), require_audit=True)) >= 1)
        self.assertEqual(
            state.validate_verdict(
                make_verdict(
                    "CHANGES_REQUESTED",
                    audit=[{"primary_issue_id": "P-1", "stance": "AGREE", "rationale": "确认缺陷"}],
                ),
                require_audit=True,
            ),
            [],
        )

    def test_evaluate_gate_advisory_and_iterative(self):
        import state

        st_adv = {"mode": "advisory", "round": 1, "max_rounds": 3}
        self.assertEqual(
            state.evaluate_gate(st_adv, make_verdict("CHANGES_REQUESTED"), make_verdict("CHANGES_REQUESTED", audit=[])),
            ("ADVISORY_DONE", "ADVISORY_DONE"),
        )

        st_iter = {"mode": "iterative", "round": 1, "max_rounds": 3}
        self.assertEqual(
            state.evaluate_gate(st_iter, make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ("APPROVED", "FINALIZE"),
        )
        self.assertEqual(
            state.evaluate_gate(st_iter, make_verdict("CHANGES_REQUESTED"), make_verdict("APPROVE", audit=[])),
            ("IN_PROGRESS", "REVISE"),
        )
        self.assertEqual(
            state.evaluate_gate(st_iter, make_verdict("NEEDS_HUMAN_CLARIFICATION"), make_verdict("APPROVE", audit=[])),
            ("ESCALATED_TO_HUMAN", "ESCALATE"),
        )

        st_r3 = {"mode": "iterative", "round": 3, "max_rounds": 3}
        self.assertEqual(
            state.evaluate_gate(st_r3, make_verdict("CHANGES_REQUESTED"), make_verdict("APPROVE", audit=[])),
            ("ESCALATED_TO_HUMAN", "ESCALATE"),
        )

    def test_validate_readonly_tools_allowlist(self):
        import state

        self.assertEqual(state.validate_readonly_tools(""), "")
        self.assertEqual(state.validate_readonly_tools("Read,Grep,Glob"), "Read,Grep,Glob")
        with self.assertRaises(ValueError):
            state.validate_readonly_tools("Read,Bash,Write")


class TestCliAdapters(unittest.TestCase):
    def test_doubao_new_session_timeout_no_retry_and_resume_error_codes(self):
        import subprocess
        import cli_adapters

        attempts = {"n": 0}

        def timeout_runner(cmd, **kwargs):
            attempts["n"] += 1
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=360)

        with self.assertRaises(cli_adapters.CliAdapterError) as ctx:
            cli_adapters.invoke_agent(
                "doubao",
                "review",
                workdir="/tmp/w",
                session_id=None,
                is_resume=False,
                schema_json="{}",
                require_audit=False,
                runner=timeout_runner,
            )
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertEqual(attempts["n"], 1)

        # Resume + timeout -> TIMEOUT (never SESSION_NOT_FOUND, never opens new session)
        attempts["n"] = 0
        with self.assertRaises(cli_adapters.CliAdapterError) as ctx_rt:
            cli_adapters.invoke_agent(
                "doubao",
                "review",
                workdir="/tmp/w",
                session_id="db-1",
                is_resume=True,
                schema_json="{}",
                require_audit=False,
                runner=timeout_runner,
            )
        self.assertEqual(ctx_rt.exception.code, "TIMEOUT")

        # Resume + 429 rate limit -> RATE_LIMIT
        def rate_limit_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 429 rate limit exceeded")

        with self.assertRaises(cli_adapters.CliAdapterError) as ctx_rl:
            cli_adapters.invoke_agent(
                "doubao",
                "review",
                workdir="/tmp/w",
                session_id="db-1",
                is_resume=True,
                schema_json="{}",
                require_audit=False,
                runner=rate_limit_runner,
            )
        self.assertEqual(ctx_rl.exception.code, "RATE_LIMIT")
        self.assertEqual(ctx_rl.exception.exit_code, 1)

        # Resume + missing session -> SESSION_NOT_FOUND
        def missing_sess_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: session not found")

        with self.assertRaises(cli_adapters.CliAdapterError) as ctx_ms:
            cli_adapters.invoke_agent(
                "codebuddy",
                "review",
                workdir="/tmp/w",
                session_id="cb-gone",
                is_resume=True,
                schema_json="{}",
                require_audit=True,
                runner=missing_sess_runner,
            )
        self.assertEqual(ctx_ms.exception.code, "SESSION_NOT_FOUND")

    def test_doubao_list_fallback_filters_cwd(self):
        import json
        import subprocess
        import cli_adapters

        def fake_runner(cmd, **kwargs):
            if "--list" in cmd:
                out = json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": {
                        "type": "session_list",
                        "sessions": [
                            {"session_id": "pinned-no-cwd", "updated_at": "2026-12-18T10:00:00+08:00"},
                            {"session_id": "wrong-cwd", "cwd": "/tmp/other", "updated_at": "2026-12-18T15:00:00+08:00"},
                            {"session_id": "older-match", "cwd": "/tmp/w", "updated_at": "2026-12-18T14:00:00+08:00"},
                            {"session_id": "latest-match", "cwd": "/tmp/w", "updated_at": "2026-12-18T14:30:00+08:00"},
                        ],
                    },
                })
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            out = json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": json.dumps(make_verdict("APPROVE")),
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        sid, verdict = cli_adapters.invoke_agent(
            "doubao",
            "review",
            workdir="/tmp/w",
            session_id=None,
            is_resume=False,
            schema_json="{}",
            require_audit=False,
            runner=fake_runner,
        )
        self.assertEqual(sid, "latest-match")
        self.assertEqual(verdict["verdict"], "APPROVE")

    def test_adapter_registry_dynamic_plugin_and_capabilities(self):
        import cli_adapters

        self.assertFalse(cli_adapters.get_adapter("doubao").supports_readonly_tools)
        self.assertTrue(cli_adapters.get_adapter("codebuddy").supports_readonly_tools)

        class DummyAdapter(cli_adapters.AgentAdapter):
            name = "dummy-test"
            supports_readonly_tools = True

            def invoke_raw(self, prompt, *, workdir, session_id, is_resume, schema_json, options, use_wsl, runner):
                import json
                return (session_id or "dummy-sid-1"), json.dumps(make_verdict("APPROVE"))

        cli_adapters.register_adapter(DummyAdapter())
        try:
            self.assertIn("dummy-test", cli_adapters.list_adapters())
            sid, verdict = cli_adapters.invoke_agent(
                "dummy-test",
                "hello",
                workdir="/tmp/w",
                session_id=None,
                is_resume=False,
                schema_json="{}",
                require_audit=False,
            )
            self.assertEqual(sid, "dummy-sid-1")
            self.assertEqual(verdict["verdict"], "APPROVE")
        finally:
            cli_adapters.ADAPTER_REGISTRY.pop("dummy-test", None)

    def test_to_wsl_path_supports_drive_and_wsl_unc_paths(self):
        import cli_adapters

        self.assertEqual(cli_adapters._to_wsl_path(r"C:\work\proj"), "/mnt/c/work/proj")
        self.assertEqual(
            cli_adapters._to_wsl_path(r"\\wsl.localhost\Ubuntu-24.04\home\dev\repo"),
            "/home/dev/repo",
        )
        self.assertEqual(
            cli_adapters._to_wsl_path(r"\\wsl$\Ubuntu\tmp\demo"),
            "/tmp/demo",
        )
        self.assertEqual(cli_adapters._to_wsl_path("/home/dev/repo"), "/home/dev/repo")


class TestReviewRunnerE2E(unittest.TestCase):
    def _make_fake_runner(self, plan: list[tuple[dict, dict]], *, mutate_file: Path | None = None):
        import json
        import subprocess

        trace = {"cmds": [], "prompts": [], "primary_calls": 0, "secondary_calls": 0}

        def fake_runner(cmd, **kwargs):
            trace["cmds"].append(cmd)
            trace["prompts"].append(kwargs.get("input", ""))
            if mutate_file is not None:
                mutate_file.write_text("MUTATED BY ROGUE AGENT!\n", encoding="utf-8")

            if cmd[0] == "doubao":
                # Identify whether doubao is primary or secondary based on total calls
                total = trace["primary_calls"] + trace["secondary_calls"]
                round_idx = total // 2
                slot = total % 2
                if slot == 0:
                    trace["primary_calls"] += 1
                    verdict = plan[round_idx][0]
                else:
                    trace["secondary_calls"] += 1
                    verdict = plan[round_idx][1]
                out = json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": "db-sid-fixed",
                    "result": json.dumps(verdict),
                })
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            if cmd[0] == "codebuddy":
                total = trace["primary_calls"] + trace["secondary_calls"]
                round_idx = total // 2
                slot = total % 2
                if slot == 0:
                    trace["primary_calls"] += 1
                    verdict = plan[round_idx][0]
                else:
                    trace["secondary_calls"] += 1
                    verdict = plan[round_idx][1]
                sid = cmd[cmd.index("--session-id") + 1] if "--session-id" in cmd else cmd[cmd.index("-r") + 1]
                events = [{
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": sid,
                    "result": json.dumps(verdict),
                }]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(events), stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        return fake_runner, trace

    def test_advisory_mode_single_round_and_blocks_rerun(self):
        import review_runner
        import state as st_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pr.diff"
            target.write_text("diff --git a/a.py b/a.py\n+x = 1\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target, profile="diff")
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            fake_runner, trace = self._make_fake_runner([
                (make_verdict("CHANGES_REQUESTED"), make_verdict("CHANGES_REQUESTED", audit=[])),
            ])
            res = review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(res["status"], "ADVISORY_DONE")
            self.assertEqual(res["next_action"], "ADVISORY_DONE")
            loaded = st_mod.load_state(state_path)
            self.assertEqual(len(loaded["history"]), 1)

            calls_before = len(trace["cmds"])
            with self.assertRaises(RuntimeError):
                review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(len(trace["cmds"]), calls_before)

    def test_git_diff_capture_and_reviews_dir_consistency_and_dangerous_flags(self):
        import subprocess
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            git_state = {"diff": "", "status": ""}
            git_cmds = []

            def fake_git(cmd, **kwargs):
                git_cmds.append(cmd)
                if "status" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=git_state["status"], stderr="")
                if "--stat" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=" app.py | 2 +-\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout=git_state["diff"], stderr="")

            # Empty diff rejected (no review-state.json created)
            with self.assertRaises(RuntimeError):
                review_runner.cmd_init(git_diff_args="--staged", repo_dir=repo, git_runner=fake_git)
            self.assertFalse((repo / ".reviews" / "review-state.json").exists())

            # Dangerous flags rejected (T4) without invoking git
            cmds_before = len(git_cmds)
            for bad_args in ("--ext-diff", "--output=/tmp/evil.txt", "-c core.pager=calc", "--no-index a b"):
                with self.assertRaises(ValueError):
                    review_runner.validate_git_diff_args(bad_args)
            self.assertEqual(len(git_cmds), cmds_before)

            # Real staged change succeeds and keeps reviews_dir flat (no .reviews/reviews/)
            git_state["diff"] = "diff --git a/app.py b/app.py\n-x = 1\n+x = 2\n"
            st = review_runner.cmd_init(git_diff_args="--staged", repo_dir=repo, git_runner=fake_git)
            self.assertEqual(st["profile"], "diff")
            self.assertEqual(Path(st["reviews_dir"]).resolve(), (repo / ".reviews").resolve())
            self.assertEqual(Path(st["target_path"]).resolve(), (repo / ".reviews" / "target.diff").resolve())
            self.assertTrue((repo / ".reviews" / "target.diff").exists())
            # Verify safe git flags were prepended on the git diff command
            diff_cmd = [c for c in git_cmds if "diff" in c][-1]
            self.assertIn("--no-ext-diff", diff_cmd)
            self.assertIn("--no-textconv", diff_cmd)

            fake_runner, _ = self._make_fake_runner([
                (make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ])
            res = review_runner.run_round(
                Path(st["reviews_dir"]) / "review-state.json",
                use_wsl=False,
                runner=fake_runner,
                git_runner=fake_git,
            )
            self.assertEqual(Path(res["primary_review_path"]).parent.resolve(), (repo / ".reviews").resolve())
            self.assertFalse((repo / ".reviews" / "reviews").exists())

    def test_swapped_primary_and_secondary_agents(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(
                target_path=target,
                primary_agent="codebuddy",
                secondary_agent="doubao",
            )
            fake_runner, trace = self._make_fake_runner([
                (make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ])
            res = review_runner.run_round(Path(st["reviews_dir"]) / "review-state.json", use_wsl=False, runner=fake_runner)
            self.assertEqual(trace["cmds"][0][0], "codebuddy")
            self.assertEqual(trace["cmds"][1][0], "doubao")
            self.assertTrue(res["primary_review_path"].endswith("round-1-primary-codebuddy.md"))
            self.assertTrue(res["secondary_review_path"].endswith("round-1-secondary-doubao.md"))
            self.assertTrue(res["sessions"]["primary_session_id"].startswith("review-"))

    def test_multi_context_and_custom_rubric_injection(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "resume.md"
            target.write_text("# My Resume\n", encoding="utf-8")
            rubric = Path(tmp) / "custom-rubric.md"
            rubric.write_text("CUSTOM_RUBRIC_MARKER_777\n", encoding="utf-8")
            ctx1 = Path(tmp) / "web-a.md"
            ctx1.write_text("WEB_A_INSIGHT_111\n", encoding="utf-8")
            ctx2 = Path(tmp) / "web-b.md"
            ctx2.write_text("WEB_B_INSIGHT_222\n", encoding="utf-8")

            st = review_runner.cmd_init(
                target_path=target,
                profile="resume",
                rubric_path=rubric,
                context_paths=[ctx1, ctx2],
            )
            fake_runner, trace = self._make_fake_runner([
                (make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ])
            review_runner.run_round(Path(st["reviews_dir"]) / "review-state.json", use_wsl=False, runner=fake_runner)
            for p in trace["prompts"]:
                self.assertIn("CUSTOM_RUBRIC_MARKER_777", p)
                self.assertIn("WEB_A_INSIGHT_111", p)
                self.assertIn("WEB_B_INSIGHT_222", p)
                self.assertIn("web-a.md", p)
                self.assertIn("web-b.md", p)

    def test_secondary_failure_recovery_skips_primary(self):
        import hashlib
        import json
        import subprocess
        import review_runner
        import state as st_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target)
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            calls = []

            def fail_secondary_once(cmd, **kwargs):
                calls.append(cmd[0])
                if cmd[0] == "doubao":
                    out = json.dumps({
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "session_id": "db-kept-1",
                        "result": json.dumps(make_verdict("APPROVE")),
                    })
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                if len([c for c in calls if c == "codebuddy"]) <= 2:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=360)
                sid = cmd[cmd.index("--session-id") + 1] if "--session-id" in cmd else cmd[cmd.index("-r") + 1]
                events = [{
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": sid,
                    "result": json.dumps(make_verdict("APPROVE", audit=[])),
                }]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(events), stderr="")

            with self.assertRaises(Exception):
                review_runner.run_round(state_path, use_wsl=False, runner=fail_secondary_once)

            aborted = st_mod.load_state(state_path)
            self.assertEqual(aborted["status"], "ABORTED_CLI_ERROR")
            self.assertEqual(aborted["failed_step"], "secondary")
            primary_report = Path(aborted["current_round_primary_report"])
            self.assertTrue(primary_report.exists())
            sha_before = hashlib.sha256(primary_report.read_bytes()).hexdigest()

            calls_before_recovery = list(calls)
            res = review_runner.run_round(state_path, use_wsl=False, runner=fail_secondary_once)
            self.assertEqual(res["status"], "APPROVED")
            # Recovery must NOT re-invoke doubao (primary), only codebuddy (secondary)
            new_calls = calls[len(calls_before_recovery):]
            self.assertEqual(new_calls, ["codebuddy"])
            self.assertEqual(hashlib.sha256(primary_report.read_bytes()).hexdigest(), sha_before)

    def test_resume_confirmation_gate(self):
        import review_runner
        import state as st_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "resume.md"
            target.write_text("# Resume\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target, profile="resume")
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            fake_runner, trace = self._make_fake_runner([
                (make_verdict("CHANGES_REQUESTED"), make_verdict("CHANGES_REQUESTED", audit=[])),
                (make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ])
            r1 = review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(r1["next_action"], "REVISE")
            self.assertTrue(st_mod.load_state(state_path)["pending_confirmation"])

            # Without --confirm-revision must fail and NOT invoke CLIs
            calls_before = len(trace["cmds"])
            with self.assertRaises(RuntimeError):
                review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(len(trace["cmds"]), calls_before)

            # With confirm_revision=True succeeds
            r2 = review_runner.run_round(state_path, confirm_revision=True, use_wsl=False, runner=fake_runner)
            self.assertEqual(r2["status"], "APPROVED")

    def test_init_refuses_overwrite_without_force(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target)
            state_path = Path(st["reviews_dir"]) / "review-state.json"
            original_bytes = state_path.read_bytes()

            with self.assertRaises(FileExistsError):
                review_runner.cmd_init(target_path=target)
            self.assertEqual(state_path.read_bytes(), original_bytes)

            st2 = review_runner.cmd_init(target_path=target, force=True, max_rounds=2)
            self.assertEqual(st2["max_rounds"], 2)

    def test_iterative_converges_and_round_3_hard_stop(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target, profile="spec")
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            ch_p = make_verdict("CHANGES_REQUESTED")
            ch_s = make_verdict("CHANGES_REQUESTED", audit=[])
            fake_runner, _ = self._make_fake_runner([(ch_p, ch_s), (ch_p, ch_s), (ch_p, ch_s)])

            self.assertEqual(review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)["next_action"], "REVISE")
            self.assertEqual(review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)["next_action"], "REVISE")
            r3 = review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(r3["status"], "ESCALATED_TO_HUMAN")
            self.assertTrue((Path(st["reviews_dir"]) / "escalation-summary.md").exists())
            with self.assertRaises(RuntimeError):
                review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)

    def test_target_and_repo_integrity_check_escalates_on_mutation(self):
        import review_runner
        import state as st_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Clean Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target)
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            rogue_runner, trace = self._make_fake_runner(
                [(make_verdict("APPROVE"), make_verdict("APPROVE", audit=[]))],
                mutate_file=target,
            )
            with self.assertRaises(RuntimeError):
                review_runner.run_round(state_path, use_wsl=False, runner=rogue_runner)

            loaded = st_mod.load_state(state_path)
            self.assertEqual(loaded["status"], "ESCALATED_TO_HUMAN")
            self.assertEqual(loaded["failed_step"], "integrity")
            self.assertTrue((Path(st["reviews_dir"]) / "escalation-summary.md").exists())

            # Subsequent run-round MUST be rejected without invoking any CLI
            calls_before = len(trace["cmds"])
            with self.assertRaises(RuntimeError):
                review_runner.run_round(state_path, use_wsl=False, runner=rogue_runner)
            self.assertEqual(len(trace["cmds"]), calls_before)

    def test_readonly_tools_override_rejects_write_tools(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target)
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            fake_runner, trace = self._make_fake_runner([])
            with self.assertRaises(ValueError):
                review_runner.run_round(
                    state_path,
                    readonly_tools="Read,Bash,Write",
                    use_wsl=False,
                    runner=fake_runner,
                )
            self.assertEqual(len(trace["cmds"]), 0)

    def test_git_diff_appends_default_noise_excludes(self):
        import subprocess
        import review_runner

        seen_cmds = []

        def fake_git(cmd, **kwargs):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="diff --git a/a.py b/a.py\n+1\n", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            review_runner.capture_git_diff(repo, "--staged", git_runner=fake_git)
            self.assertIn("--", seen_cmds[0])
            self.assertIn(":(exclude)package-lock.json", seen_cmds[0])
            self.assertIn(":(exclude)uv.lock", seen_cmds[0])

            # When user already passed `-- src/`, excludes append after without duplicating `--`
            review_runner.capture_git_diff(repo, "HEAD~1..HEAD -- src/", git_runner=fake_git)
            self.assertEqual(seen_cmds[1].count("--"), 1)
            self.assertIn("src/", seen_cmds[1])
            self.assertIn(":(exclude)*.min.js", seen_cmds[1])

    def test_oversized_diff_fails_fast_with_top_files_and_never_truncates(self):
        import subprocess
        import review_runner

        big_diff = (
            "diff --git a/src/huge.py b/src/huge.py\n"
            + ("+line_of_code = 1234567890\n" * 40)
            + "diff --git a/src/small.py b/src/small.py\n"
            + "+x = 1\n"
        )

        def fake_git(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=big_diff, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            with self.assertRaises(ValueError) as ctx:
                review_runner.cmd_init(
                    git_diff_args="--staged",
                    repo_dir=repo,
                    max_target_chars=200,
                    git_runner=fake_git,
                )
            msg = str(ctx.exception)
            self.assertIn("src/huge.py", msg)
            self.assertFalse((repo / ".reviews" / "review-state.json").exists())

    def test_oversized_target_in_run_round_fails_fast_without_calling_cli(self):
        import review_runner

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Small\n", encoding="utf-8")
            st = review_runner.cmd_init(target_path=target, max_target_chars=100)
            state_path = Path(st["reviews_dir"]) / "review-state.json"

            # Grow file past budget before run_round
            target.write_text("x" * 500, encoding="utf-8")
            fake_runner, trace = self._make_fake_runner([])
            with self.assertRaises(ValueError):
                review_runner.run_round(state_path, use_wsl=False, runner=fake_runner)
            self.assertEqual(len(trace["cmds"]), 0)

    def test_git_diff_init_warns_on_untracked_files(self):
        import io
        import subprocess
        from contextlib import redirect_stderr
        import review_runner

        def fake_git(cmd, **kwargs):
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="?? src/new_module.py\n?? src/helper.py\n", stderr=""
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout="diff --git a/src/app.py b/src/app.py\n+x = 1\n", stderr=""
            )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                review_runner.cmd_init(git_diff_args="--staged", repo_dir=repo, git_runner=fake_git)
            stderr_out = err_buf.getvalue()
            self.assertIn("untracked", stderr_out.lower())
            self.assertIn("git add -N", stderr_out)
            self.assertIn("src/new_module.py", stderr_out)

    def test_init_force_inherits_sessions_by_agent_and_fresh_sessions_clears(self):
        import review_runner
        import state as st_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.md"
            target.write_text("# Spec v1\n", encoding="utf-8")
            st1 = review_runner.cmd_init(
                target_path=target,
                primary_agent="doubao",
                secondary_agent="codebuddy",
                primary_session_id="db-old-111",
                secondary_session_id="cb-old-222",
            )
            self.assertEqual(st1["sessions"]["primary_session_id"], "db-old-111")
            self.assertEqual(st1["sessions"]["secondary_session_id"], "cb-old-222")

            # Re-init with --force and SWAPPED agents: each agent inherits its OWN old SID
            st2 = review_runner.cmd_init(
                target_path=target,
                primary_agent="codebuddy",
                secondary_agent="doubao",
                force=True,
            )
            self.assertEqual(st2["round"], 1)
            self.assertEqual(st2["status"], "IN_PROGRESS")
            self.assertEqual(st2["sessions"]["primary_session_id"], "cb-old-222")
            self.assertEqual(st2["sessions"]["secondary_session_id"], "db-old-111")

            # Re-init with --force --fresh-sessions clears inherited sessions
            st3 = review_runner.cmd_init(
                target_path=target,
                primary_agent="doubao",
                secondary_agent="codebuddy",
                force=True,
                fresh_sessions=True,
            )
            self.assertIsNone(st3["sessions"]["primary_session_id"])
            self.assertIsNone(st3["sessions"]["secondary_session_id"])

    def test_workspace_review_mode_allows_large_diff_and_passes_compact_overview(self):
        import subprocess
        import review_runner

        big_diff = (
            "diff --git a/src/graph.py b/src/graph.py\n"
            + ("-old_line = 1234567890\n" * 60)
        )

        def fake_git(cmd, **kwargs):
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=" M src/graph.py\n?? src/nodes/intake.py\n", stderr=""
                )
            if "--stat" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=" src/graph.py | 60 ----\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=big_diff, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            # Even with max_target_chars=200 (< len(big_diff)), workspace_review=True succeeds!
            st = review_runner.cmd_init(
                git_diff_args="--staged",
                repo_dir=repo,
                max_target_chars=200,
                workspace_review=True,
                git_runner=fake_git,
            )
            self.assertTrue(st["workspace_review"])
            self.assertEqual(st["options"]["readonly_tools"], "Read,Grep,Glob")
            self.assertEqual(st["options"]["max_turns"], 15)

            fake_runner, trace = self._make_fake_runner([
                (make_verdict("APPROVE"), make_verdict("APPROVE", audit=[])),
            ])
            res = review_runner.run_round(
                Path(st["reviews_dir"]) / "review-state.json",
                use_wsl=False,
                runner=fake_runner,
                git_runner=fake_git,
            )
            self.assertEqual(res["status"], "ADVISORY_DONE")
            # Prompts should contain compact overview (git status + untracked + diff stat + target.diff path), NOT full big_diff
            for prompt in trace["prompts"]:
                self.assertIn("src/nodes/intake.py", prompt)
                self.assertIn("target.diff", prompt)
                self.assertNotIn("-old_line = 1234567890\n" * 10, prompt)

    def test_codebuddy_wsl_cmd_changes_into_workdir(self):
        import cli_adapters

        cmd = cli_adapters.CodeBuddyAdapter.build_cmd(
            "sid-1",
            is_resume=False,
            schema_json="{}",
            readonly_tools="Read,Grep,Glob",
            max_turns=15,
            use_wsl=True,
            workdir=r"\\wsl.localhost\Ubuntu-24.04\home\dev\repo",
        )
        self.assertEqual(cmd[:3], ["wsl", "-e", "bash"])
        self.assertIn("cd /home/dev/repo && codebuddy", cmd[4])


class TestSkillContract(unittest.TestCase):
    def test_skill_md_explicit_only_portable_and_no_personal_paths(self):
        skill_md = SKILL_ROOT / "SKILL.md"
        self.assertTrue(skill_md.exists(), "SKILL.md must exist")
        content = skill_md.read_text(encoding="utf-8")
        self.assertTrue(content.startswith("---\n"), "SKILL.md must start with YAML frontmatter")
        parts = content.split("---", 2)
        self.assertGreaterEqual(len(parts), 3)
        frontmatter = parts[1]
        self.assertIn("name: multi-agent-review", frontmatter)
        self.assertIn("仅在用户显式", frontmatter)
        self.assertIn("NEVER auto-trigger", frontmatter)
        self.assertIn("EXPLICIT-INVOCATION-ONLY", parts[2])
        # Host-neutral & relative script path check
        self.assertIn("scripts/review_runner.py", parts[2])
        self.assertNotIn("C:\\Users\\", content)
        self.assertNotIn("/home/", content)

        # Scan all non-test files in skill directory for personal paths or usernames
        forbidden_tokens = ("iforgot985", "C:\\Users\\", "/home/iforgot985")
        for path in SKILL_ROOT.rglob("*"):
            if not path.is_file() or "tests" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for tok in forbidden_tokens:
                self.assertNotIn(tok, text, f"Personal token {tok!r} leaked in {path}")


if __name__ == "__main__":
    unittest.main()
