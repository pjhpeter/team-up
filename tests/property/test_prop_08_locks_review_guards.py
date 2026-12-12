"""Property-based tests for active_locks, dev-review-loop, agy-scheduler-guard, and omp-extensions guards.

Covers historical bug commits:
- active_locks: 303c948, 2ce4a8c, c30aef4
- dev-review-loop: 3f3e86b, 303c948, 969ac66, 140c170, c131735, c30aef4, b1a0e60, a7d354b
- agy-scheduler-guard & omp-extensions: 4c931d9, e27ddab, adf862d, 9541f86, 7c2a86f, 92329a9, 3803250, d6a3e83, 5ffea7b
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

TESTS_PROP_DIR = Path(__file__).resolve().parent
if str(TESTS_PROP_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_PROP_DIR))

import pbt
import _loader as L

AL = L.load_script("active_locks.py", "prop_active_locks")
DRL = L.load_script("dev-review-loop.py", "prop_dev_review_loop")
ASG = L.load_script("agy-scheduler-guard.py", "prop_agy_scheduler_guard")
TR = L.load_script("task-record.py", "prop_task_record_for_guard")


def _build_agy_screen(
    body_lines: List[str],
    tray_lines: List[str],
    footer_text: str = "accept-edits · ? for shortcuts · 12% context",
) -> str:
    parts: List[str] = []
    parts.extend(body_lines)
    parts.append("─" * 50)
    parts.append("> ")
    parts.append("─" * 50)
    parts.extend(tray_lines)
    parts.append(footer_text)
    return "\n".join(parts)


class TestActiveLocksProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["303c948", "2ce4a8c", "3803250"],
        bug_ids=["B-AL-01"],
        subsystem="active_locks",
        summary="ActiveWorkGuard isolates live locks per scheduler/pane/task, enforces exit cooldown window, ignores echo/rg in ps fallback, and unites all 4 blocking layers",
    )
    @pbt.forall(
        pbt.integers(1, 50),
        pbt.integers(51, 99),
        pbt.sampled_from(["dev-review-loop", "member-wait", "wait-pipeline"]),
        pbt.floats(0.5, 45.0),
        pbt.booleans(),
        examples=70,
    )
    def test_active_lock_lifecycle_cooldown_and_ps_fallback(
        self,
        sched_a_num: int,
        sched_b_num: int,
        kind: str,
        elapsed_after_exit: float,
        fake_grep_in_ps: bool,
    ) -> None:
        sched_a = f"delivery-scheduler-{sched_a_num}"
        sched_b = f"delivery-scheduler-{sched_b_num}"
        pane_a = f"pane-a-{sched_a_num}"
        pane_b = f"pane-b-{sched_b_num}"
        task_a = f"proj-{sched_a_num}"

        with L.isolated_state_env() as state_dir:
            # 1. While inside ActiveWorkGuard: sched_a is blocked, sched_b is NOT.
            with AL.ActiveWorkGuard(
                kind=kind,
                scheduler=sched_a,
                pane_id=pane_a,
                task=task_a,
                write_cooldown=True,
                install_signal_handlers=False,
            ) as guard:
                self.assertIsNotNone(guard.path)
                self.assertTrue(guard.path.is_file())
                reason_a = AL.has_live_active_lock(sched_a, pane_a, state_root=state_dir)
                reason_b = AL.has_live_active_lock(sched_b, pane_b, state_root=state_dir)
                self.assertIsNotNone(reason_a)
                self.assertIn(kind, reason_a or "")
                self.assertIsNone(reason_b)

            # 2. After exit: lock file deleted; cooldown active iff age < WAKEUP_COOLDOWN_S (20s).
            self.assertFalse(guard.path.exists())
            now_after = time.time() + elapsed_after_exit
            cd_reason = AL.has_live_active_lock(
                sched_a, pane_a, now=now_after, cooldown_s=20.0, state_root=state_dir
            )
            if elapsed_after_exit < 19.5:
                self.assertIsNotNone(cd_reason)
                self.assertIn("recent", cd_reason or "")
            elif elapsed_after_exit > 20.5:
                self.assertIsNone(cd_reason)
            # Unrelated scheduler never sees sched_a's cooldown.
            self.assertIsNone(
                AL.has_live_active_lock(sched_b, pane_b, now=now_after, cooldown_s=20.0, state_root=state_dir)
            )

            # 3. Concurrent lock files from multiple threads never interfere with each other.
            results = pbt.run_concurrent_tasks(
                [
                    lambda i=i: AL.ActiveWorkGuard(
                        kind="member-wait",
                        scheduler=f"delivery-scheduler-c{i}",
                        pane_id=f"pc-{i}",
                        task=f"t-{i}",
                        write_cooldown=False,
                    ).__enter__().cleanup()
                    for i in range(4)
                ]
            )
            self.assertEqual(len(results), 4)

            # 4. ps fallback distinguishes real python script runner from grep/echo text noise!
            fake_pid = os.getpid() + 7777
            if fake_grep_in_ps:
                ps_text = f"{fake_pid} rg member-wait.py i{sched_a_num}-dev\n{fake_pid + 1} echo wait-pipeline.py --task {task_a}\n"
                self.assertIsNone(
                    AL.find_live_waiter_process({f"i{sched_a_num}-dev"}, set(), task=task_a, ps_output=ps_text)
                )
            else:
                ps_text = f"{fake_pid} python3 /Users/u/.hwf/scripts/wait-pipeline.py --task {task_a} --project p\n"
                hit = AL.find_live_waiter_process(set(), set(), task=task_a, ps_output=ps_text)
                self.assertIsNotNone(hit)
                self.assertIn("wait-pipeline.py", hit or "")
                # describe_background_work maps to stable Chinese status without PID/timestamp
                desc = AL.describe_background_work(hit or "")
                self.assertEqual(desc, "正在后台等待流水线")
                self.assertNotIn(str(fake_pid), desc)

    @pbt.bug_property(
        commits=["2ce4a8c", "c30aef4"],
        bug_ids=["B-AL-02"],
        subsystem="active_locks",
        summary="detect_agy_background_task inspects ONLY the tray between > prompt closing rule and footer, never false-triggering on quoted conversation body text",
    )
    @pbt.forall(
        pbt.lists(pbt.identifier(min_size=3, max_size=14), min_size=1, max_size=4),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        examples=80,
    )
    def test_agy_background_tray_strict_boundary_no_body_false_positives(
        self,
        cmd_tokens: List[str],
        quoted_in_body: bool,
        real_in_tray: bool,
        with_ansi: bool,
    ) -> None:
        cmd = " ".join(["python3", "run.py"] + cmd_tokens)
        raw_task_line = f"  ● [01:23:45] {cmd} running"
        if with_ansi:
            raw_task_line = f"\x1b[33m  ● [01:23:45] \x1b[0m{cmd} \x1b[32mrunning\x1b[0m"

        body = ["Assistant: checking logs..."]
        if quoted_in_body:
            # Conversation body quotes the exact tray format above the prompt box!
            body.append(raw_task_line)
            body.append("That was a quoted example above.")
        tray = [raw_task_line] if real_in_tray else []
        screen = _build_agy_screen(body, tray)

        got = AL.detect_agy_background_task(screen)
        if real_in_tray:
            self.assertIsNotNone(got)
            self.assertLessEqual(len(got or ""), 80)
            self.assertTrue((got or "").startswith("python3 run.py"))
        else:
            # Quoted text in conversation body MUST NOT trigger!
            self.assertIsNone(got)

    @pbt.found_bug(
        commits=["303c948", "2ce4a8c"],
        bug_id="FOUND-BUG-06",
        description="scripts/active_locks.py:243 calls int(meta.get('pid') or 0) without catching (TypeError, ValueError), crashing has_live_active_lock() on corrupt JSON like {'pid': 'bad'} or {'pid': []}",
    )
    @pbt.bug_property(
        commits=["303c948", "2ce4a8c"],
        bug_ids=["B-AL-03"],
        subsystem="active_locks",
        summary="has_live_active_lock must ignore any corrupted lock JSON (including non-integer pid like {'pid': 'bad'}) without raising",
    )
    @pbt.forall(
        pbt.sampled_from([
            b'{"pid": "not-an-int", "scheduler": "delivery-scheduler-1"}',
            b'{"pid": [1, 2], "scheduler": "delivery-scheduler-1"}',
            b'{"pid": {"x": 1}}',
            b"[]",
            b"null",
            b"{broken",
        ]),
        examples=50,
    )
    def test_corrupt_active_lock_json_never_crashes(self, payload: bytes) -> None:
        with L.isolated_state_env() as state_dir:
            loop_dir = AL.active_loops_dir(state_dir)
            loop_dir.mkdir(parents=True, exist_ok=True)
            (loop_dir / "corrupt.json").write_bytes(payload)
            res = AL.has_live_active_lock("delivery-scheduler-1", "pane-1", state_root=state_dir)
            self.assertIsNone(res)


class TestDevReviewLoopProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["3f3e86b", "969ac66", "140c170", "c131735", "c30aef4"],
        bug_ids=["B-DRL-01"],
        subsystem="dev-review-loop",
        summary="parse_review_result NEVER swallows escalation signals even on pass, ignores negated escalation phrases, and filter_dirty_status_lines strips only .hwf/.DS_Store noise",
    )
    @pbt.forall(
        pbt.sampled_from(["pass", "needs_fix", "clarify", "unclear"]),
        pbt.sampled_from(["none", "arch_field", "decision_field", "negated_arch"]),
        pbt.lists(pbt.identifier(min_size=3, max_size=10), min_size=0, max_size=5),
        examples=80,
    )
    def test_review_and_dev_escalation_parsers_and_dirty_filter(
        self,
        verdict_kind: str,
        esc_kind: str,
        real_files: List[str],
    ) -> None:
        verdict_lines = {
            "pass": "常规评审通过",
            "needs_fix": "常规评审需修改",
            "clarify": "待澄清",
            "unclear": "正在分析代码中，稍候...",
        }
        esc_lines = {
            "none": "",
            "arch_field": "是否需要升级架构师：是，跨模块事务语义存在分歧",
            "decision_field": "是否碰到关键决定：是，需确认是否破坏旧 API 兼容",
            "negated_arch": "无需升级架构师，按既有规范微调即可",
        }
        body = "\n".join(x for x in ["## 代码评审", verdict_lines[verdict_kind], esc_lines[esc_kind]] if x)
        parsed = DRL.parse_review_result(body)
        self.assertEqual(parsed["verdict"], verdict_kind)

        expect_escalate = (verdict_kind == "clarify") or (esc_kind in ("arch_field", "decision_field"))
        self.assertEqual(parsed["escalate"], expect_escalate)

        # Dev escalation parser: explicit triggers, negated ignored
        esc_ok, detail = DRL.parse_dev_escalation("实现说明\n需要升级架构师：无法兼顾两条契约")
        self.assertTrue(esc_ok)
        self.assertTrue(bool(detail))
        esc_no, _ = DRL.parse_dev_escalation("无需升级架构师，本次直接修复")
        self.assertFalse(esc_no)

        # filter_dirty_status_lines drops .hwf & .hwf/ (including ./.hwf and quoted) without stripping leading dots from other dotfiles!
        porcelain = [
            "?? .hwf/tmp/t1/STATE.md",
            '?? ".hwf/tmp/t1/中文.md"',
            "?? ./.hwf/tmp/INDEX.md",
            "?? .hwf",
        ]
        for fname in real_files:
            porcelain.append(f" M src/{fname}.py")
        dirty = DRL.filter_dirty_status_lines("\n".join(porcelain))
        self.assertEqual(len(dirty), len(real_files))
        for line in dirty:
            self.assertNotIn(".hwf", line)

    @pbt.bug_property(
        commits=["140c170", "c131735", "c30aef4", "303c948"],
        bug_ids=["B-DRL-02"],
        subsystem="dev-review-loop",
        summary="Review budget circuit-breaker state machine: keyed by realpath(worktree) resisting --stage-tag bypass, pass resets consecutive rejects, unclear preserves budget, and rulings are single-use & anti-replay",
    )
    @pbt.forall(
        pbt.action_sequences(
            pbt.sampled_from(["needs_fix", "pass", "unclear", "escalate", "arch_ruling_fix", "user_ruling_pass", "replay_last_ruling"]),
            min_size=3,
            max_size=12,
        ),
        examples=60,
    )
    def test_review_budget_state_machine_and_anti_bypass_invariants(
        self,
        actions: List[str],
    ) -> None:
        with L.isolated_state_env() as state_dir, tempfile.TemporaryDirectory(prefix="hwf-pbt-drl-") as td:
            repo = Path(td) / "repo"
            wt = Path(td) / "wt-1"
            repo.mkdir()
            wt.mkdir()
            task = "proj-601"
            run_dir = repo / ".hwf" / "tmp" / task / "loop-1"
            run_dir.mkdir(parents=True)
            report = run_dir / "review.md"
            report.write_text("review", encoding="utf-8")

            # Seed role-ledger with a real arch record for this task so valid arch rulings pass ledger verification.
            ledger = state_dir / "role-ledger.jsonl"
            ledger.write_text(
                json.dumps({"task": task, "profile": "arch", "pane_id": "p-arch", "session": "s-arch"}) + "\n",
                encoding="utf-8",
            )

            # Reference model state:
            consecutive = 0
            pending_esc = False
            consumed_shas: set = set()
            consumed_urls: set = set()
            last_arch_file: Optional[Path] = None
            last_user_url: Optional[str] = None
            ruling_counter = 0

            # Conflicting rulings ALWAYS rejected immediately.
            conflict = DRL.evaluate_review_budget(
                str(repo), task, str(wt), 2, arch_ruling_file="/tmp/a.md", user_ruling_url="https://git.x/p/-/issues/1#note_1"
            )
            self.assertFalse(conflict["allowed"])
            self.assertEqual(conflict["reason"], "conflicting_ruling_options")

            for step_idx, act in enumerate(actions):
                # Rotate stage_tag every step to prove stage_tag changes NEVER bypass budget!
                stage_tag = f"stage-{step_idx}"
                ev_plain = DRL.evaluate_review_budget(str(repo), task, str(wt), 2)
                expect_allowed_plain = (not pending_esc) and (consecutive < DRL.HARD_BASE_REVIEW_BUDGET)
                self.assertEqual(ev_plain["allowed"], expect_allowed_plain, f"step={step_idx} act={act}")
                if not expect_allowed_plain:
                    expected_reason = "arch_escalation_ruling_required" if pending_esc else "review_budget_exhausted"
                    self.assertEqual(ev_plain["reason"], expected_reason)

                if act == "needs_fix":
                    if expect_allowed_plain:
                        _, got_cons = DRL.record_review_budget_round(
                            str(repo), task, str(wt),
                            stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                            verdict="needs_fix", escalate=False, escalation_reason="", review_report=report,
                        )
                        consecutive += 1
                        self.assertEqual(got_cons, consecutive)
                elif act == "pass":
                    if expect_allowed_plain:
                        _, got_cons = DRL.record_review_budget_round(
                            str(repo), task, str(wt),
                            stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                            verdict="pass", escalate=False, escalation_reason="", review_report=report,
                        )
                        consecutive = 0
                        self.assertEqual(got_cons, 0)
                elif act == "unclear":
                    if expect_allowed_plain:
                        _, got_cons = DRL.record_review_budget_round(
                            str(repo), task, str(wt),
                            stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                            verdict="unclear", escalate=False, escalation_reason="", review_report=report,
                        )
                        # unclear NEVER increments consecutive_rejects!
                        self.assertEqual(got_cons, consecutive)
                elif act == "escalate":
                    if expect_allowed_plain:
                        DRL.record_review_budget_round(
                            str(repo), task, str(wt),
                            stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                            verdict="pass", escalate=True, escalation_reason="需升级架构师", review_report=report,
                        )
                        pending_esc = True
                elif act == "arch_ruling_fix":
                    ruling_counter += 1
                    rf = run_dir / f"arch-ruling-{ruling_counter}.md"
                    content = f"# 架构师裁定 #{ruling_counter}\n结论：按方案 {ruling_counter} 执行，已核对边界条件与回归风险。\n"
                    rf.write_text(content, encoding="utf-8")
                    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    ev_arch = DRL.evaluate_review_budget(str(repo), task, str(wt), 2, arch_ruling_file=str(rf))
                    self.assertTrue(ev_arch["allowed"])
                    self.assertEqual(ev_arch["effective_max_rounds"], 1)
                    _, got_cons = DRL.record_review_budget_round(
                        str(repo), task, str(wt),
                        stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                        verdict="needs_fix", escalate=False, escalation_reason="", review_report=report,
                        arch_ruling_path=rf, arch_ruling_sha256=sha,
                    )
                    consumed_shas.add(sha)
                    last_arch_file = rf
                    pending_esc = False
                    consecutive = 1
                    self.assertEqual(got_cons, 1)
                elif act == "user_ruling_pass":
                    ruling_counter += 1
                    uurl = f"https://git.lookai.cc/frontend/web-v1/-/issues/601#note_{1000 + ruling_counter}"
                    ev_u = DRL.evaluate_review_budget(str(repo), task, str(wt), 2, user_ruling_url=uurl)
                    self.assertTrue(ev_u["allowed"])
                    _, got_cons = DRL.record_review_budget_round(
                        str(repo), task, str(wt),
                        stage_tag=stage_tag, run_dir=run_dir, head_sha=f"sha{step_idx}",
                        verdict="pass", escalate=False, escalation_reason="", review_report=report,
                        user_ruling_url=uurl,
                    )
                    consumed_urls.add(uurl)
                    last_user_url = uurl
                    pending_esc = False
                    consecutive = 0
                    self.assertEqual(got_cons, 0)
                elif act == "replay_last_ruling":
                    if last_arch_file is not None:
                        ev_rep = DRL.evaluate_review_budget(str(repo), task, str(wt), 2, arch_ruling_file=str(last_arch_file))
                        self.assertFalse(ev_rep["allowed"])
                        self.assertEqual(ev_rep["reason"], "arch_ruling_already_consumed")
                    if last_user_url is not None:
                        ev_urep = DRL.evaluate_review_budget(str(repo), task, str(wt), 2, user_ruling_url=last_user_url)
                        self.assertFalse(ev_urep["allowed"])
                        self.assertEqual(ev_urep["reason"], "user_ruling_already_consumed")

    @pbt.bug_property(
        commits=["b1a0e60", "c131735", "a7d354b"],
        bug_ids=["B-DRL-03"],
        subsystem="dev-review-loop",
        summary="_resolve_release_context resolves shared subtask to release-<parent> unless step has deploy_develop=true, in which case it overrides to standard",
    )
    @pbt.forall(
        pbt.integers(100, 499),
        pbt.integers(500, 999),
        pbt.booleans(),
        pbt.sampled_from(["auto", "shared", "standard"]),
        examples=60,
    )
    def test_release_context_resolution_shared_vs_deploy_develop(
        self,
        parent_iid: int,
        child_iid: int,
        deploy_develop: bool,
        explicit_mode: str,
    ) -> None:
        with L.isolated_state_env() as state_dir, tempfile.TemporaryDirectory(prefix="hwf-pbt-rc-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            parent_task = f"frontend-web-v1-{parent_iid}"
            child_task = f"frontend-web-v1-{child_iid}"
            pf = repo / ".hwf" / "tmp" / parent_task / "progress.json"
            pf.parent.mkdir(parents=True)
            pf.write_text(
                json.dumps({
                    "parent": parent_iid,
                    "release_mode": "shared",
                    "steps": [{"id": "s1", "child": child_iid, "deploy_develop": deploy_develop}],
                }),
                encoding="utf-8",
            )
            (state_dir / "gitlab-inbox.json").write_text(
                json.dumps({
                    "origins": {
                        f"https://git.x/frontend/web-v1/-/issues/{child_iid}": {
                            "is_subtask": True,
                            "release_mode": "shared",
                            "repo": str(repo),
                            "project": "frontend/web-v1",
                            "iid": child_iid,
                            "parent_iid": parent_iid,
                            "parent_task": parent_task,
                        }
                    }
                }),
                encoding="utf-8",
            )
            cfg = DRL.LoopConfig(
                repo=str(repo),
                worktree=str(repo),
                task=child_task,
                base=f"release-{parent_iid}",
                dev_member="i1-dev",
                release_mode=explicit_mode,
            )
            mode, target = DRL._resolve_release_context(cfg)
            if explicit_mode == "shared":
                self.assertEqual(mode, "shared")
                self.assertEqual(target, f"release-{parent_iid}")
            elif explicit_mode == "standard":
                self.assertEqual((mode, target), ("standard", ""))
            else:
                if deploy_develop:
                    self.assertEqual((mode, target), ("standard", ""))
                else:
                    self.assertEqual((mode, target), ("shared", f"release-{parent_iid}"))


class TestSchedulerGuardsProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["92329a9", "3803250", "d6a3e83", "4c931d9", "e27ddab", "adf862d", "9541f86", "7c2a86f"],
        bug_ids=["B-GD-01"],
        subsystem="agy-scheduler-guard",
        summary="agy pre_tool_violation blocks all business-code edits (including uppercase Path), manual INDEX edits, raw glab notes, bare waits, >2500-char dispatches, ask_question & subagent tools; allows .hwf/tmp/ (except INDEX.md), /tmp/, ~/.agents/memory/, and task-record.py",
    )
    @pbt.forall(
        pbt.sampled_from(["path", "Path", "file_path", "TargetFile", "AbsolutePath"]),
        pbt.identifier(min_size=3, max_size=12),
        pbt.sampled_from(["write_file", "edit_file", "replace_file_content", "write", "edit"]),
        pbt.integers(2501, 3200),
        examples=80,
    )
    def test_agy_pre_tool_violation_blocks_business_code_and_allows_safe_paths(
        self,
        path_key: str,
        fname: str,
        edit_tool: str,
        long_len: int,
    ) -> None:
        # 1. Business code path MUST be blocked regardless of parameter casing!
        self.assertIsNotNone(ASG.pre_tool_violation(edit_tool, {path_key: f"/repo/src/{fname}.py"}))
        # 2. Manual INDEX.md edit MUST be blocked!
        self.assertIsNotNone(ASG.pre_tool_violation(edit_tool, {path_key: "/repo/.hwf/tmp/INDEX.md"}))
        # 3. Allowed scheduler scratch/memory paths MUST pass!
        self.assertIsNone(ASG.pre_tool_violation(edit_tool, {path_key: f"/repo/.hwf/tmp/proj-1/{fname}.md"}))
        self.assertIsNone(ASG.pre_tool_violation(edit_tool, {path_key: f"/tmp/{fname}.md"}))
        self.assertIsNone(ASG.pre_tool_violation(edit_tool, {path_key: f"~/.agents/memory/proj/{fname}.md"}))

        # 4. Forbidden ask & subagent tools ALWAYS blocked
        self.assertIsNotNone(ASG.pre_tool_violation("ask_question", {"questions": []}))
        self.assertIsNotNone(ASG.pre_tool_violation("invoke_subagent", {"prompt": "hi"}))
        self.assertIsNotNone(ASG.pre_tool_violation("run_workflow", {"Script": "x"}))

        # 5. Shell guard rules
        self.assertIsNotNone(ASG.pre_tool_violation("run_command", {"CommandLine": "glab issue note 123 -m hi"}))
        self.assertIsNotNone(ASG.pre_tool_violation("run_command", {"CommandLine": "glab api projects/1/issues/2/notes -X POST -f body=hi"}))
        self.assertIsNotNone(ASG.pre_tool_violation("run_command", {"CommandLine": f"hc wait i1-{fname}"}))
        self.assertIsNotNone(ASG.pre_tool_violation("run_command", {"CommandLine": f"hc send i1-{fname} --wait hi"}))
        long_cmd = f"hc send i1-{fname} " + ("x" * long_len)
        self.assertIsNotNone(ASG.pre_tool_violation("run_command", {"CommandLine": long_cmd}))
        # Allowed commands
        self.assertIsNone(ASG.pre_tool_violation("run_command", {"CommandLine": "python3 ~/.hwf/scripts/task-record.py note --repo /r --task t --issue u --kind todo --body-file /tmp/a.md"}))
        self.assertIsNone(ASG.pre_tool_violation("run_command", {"CommandLine": "python3 ~/.hwf/scripts/wrapup.py --repo /r --task t"}))
        self.assertIsNone(ASG.pre_tool_violation("run_command", {"CommandLine": f"hc send i1-{fname} short prompt"}))

    @pbt.bug_property(
        commits=["4c931d9", "e27ddab", "adf862d", "9541f86", "7c2a86f", "92329a9", "3803250", "5ffea7b"],
        bug_ids=["B-GD-02"],
        subsystem="omp-extensions",
        summary="agy find_unwatched_members AND Node omp-extensions record/watch guards uphold exact scheduler ownership isolation, dev-review-loop wildcard coverage, and silent-stall detection",
    )
    @pbt.forall(
        pbt.booleans(),
        pbt.lists(
            pbt.tuples(
                pbt.sampled_from(["delivery-scheduler-1", "delivery-scheduler-2"]),
                pbt.sampled_from(["working", "blocked", "idle", "done"]),
            ),
            min_size=1,
            max_size=6,
        ),
        examples=60,
    )
    def test_agy_unwatched_members_ownership_and_idle_filter(
        self,
        fully_idle: bool,
        member_specs: List[Tuple[str, str]],
    ) -> None:
        self_pane = "pane-self"
        self_sched = "delivery-scheduler-1"
        agents: List[Dict[str, Any]] = [
            {"pane_id": self_pane, "name": self_sched, "agent_status": "working"},
        ]
        registry: Dict[str, Dict[str, Any]] = {}
        expected_names: List[str] = []
        for idx, (owner, st) in enumerate(member_specs):
            pid = f"p-m-{idx}"
            name = f"i{100 + idx}-dev"
            agents.append({"pane_id": pid, "name": name, "agent_status": st})
            registry[pid] = {"scheduler": owner, "profile": "dev"}
            if fully_idle and owner == self_sched and st in ("working", "blocked"):
                expected_names.append(name)

        got = ASG.find_unwatched_members(fully_idle, agents, self_pane, registry, self_sched)
        self.assertEqual([x["name"] for x in got], expected_names)

    @pbt.bug_property(
        commits=["4c931d9", "e27ddab", "adf862d", "9541f86", "7c2a86f", "3803250", "5ffea7b"],
        bug_ids=["B-GD-03"],
        subsystem="omp-extensions",
        summary="Node omp-extensions hwf-scheduler-record-guard.ts and hwf-scheduler-watch-guard.ts hold universal blocking, wildcard coverage, and real INDEX/STATE silent-stall invariants",
    )
    def test_omp_extensions_node_property_batch(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        # Generate 50 deterministic randomized cases and evaluate them in a single Node invocation.
        cases: List[Dict[str, Any]] = []
        import random

        rng = random.Random(pbt._resolve_seed("omp_extensions_node_batch", None))
        for i in range(50):
            fname = f"mod_{i}_{rng.randint(10, 999)}"
            path_key = rng.choice(["path", "Path", "file_path"])
            has_todo = rng.choice([True, False])
            has_bg = rng.choice([True, False])
            in_wait_stage = rng.choice([True, False])
            cases.append({
                "fname": fname,
                "pathKey": path_key,
                "hasTodo": has_todo,
                "hasBg": has_bg,
                "inWaitStage": in_wait_stage,
                "task": f"proj-{100 + i}",
                "promptLen": rng.randint(2505, 3100),
            })

        with tempfile.TemporaryDirectory(prefix="hwf-pbt-omp-") as td:
            rec_mjs = Path(td) / "record.mjs"
            watch_mjs = Path(td) / "watch.mjs"
            rec_mjs.write_text((L.REPO_ROOT / "omp-extensions/hwf-scheduler-record-guard.ts").read_text(encoding="utf-8"), encoding="utf-8")
            watch_mjs.write_text((L.REPO_ROOT / "omp-extensions/hwf-scheduler-watch-guard.ts").read_text(encoding="utf-8"), encoding="utf-8")

            harness = f"""
import {{ violation }} from {json.dumps(rec_mjs.as_uri())};
import {{ analyzeSession, findUnwatched, findSilentStall }} from {json.dumps(watch_mjs.as_uri())};

const cases = {json.dumps(cases)};
for (const c of cases) {{
  // 1. Record guard: uppercase Path & normal paths
  const blockCode = violation("write", {{ [c.pathKey]: `/repo/src/${{c.fname}}.ts` }});
  if (!blockCode) throw new Error(`expected block on business code ${{c.fname}}`);
  const blockIdx = violation("edit", {{ [c.pathKey]: `/repo/.hwf/tmp/INDEX.md` }});
  if (!blockIdx) throw new Error("expected block on INDEX.md");
  const allowTmp = violation("write", {{ [c.pathKey]: `/repo/.hwf/tmp/${{c.task}}/draft.md` }});
  if (allowTmp) throw new Error(`unexpected block on .hwf/tmp: ${{allowTmp}}`);
  const blockLong = violation("bash", {{ command: `hc send i1-dev ${{"a".repeat(c.promptLen)}}` }});
  if (!blockLong) throw new Error("expected block on oversized prompt");
  const blockWait = violation("bash", {{ command: "hc wait i1-dev" }});
  if (!blockWait) throw new Error("expected block on bare hc wait");

  // 2. Watch guard: dev-review-loop wildcard coverage
  const jLoop = [
    JSON.stringify({{ type: "message", message: {{ role: "assistant", content: [{{ type: "toolCall", id: "t1", arguments: {{ command: "hc send i1-dev hi" }} }}, {{ type: "toolCall", id: "t2", arguments: {{ command: "python3 ~/.hwf/scripts/dev-review-loop.py --task x" }} }}] }} }}),
    JSON.stringify({{ type: "message", message: {{ role: "toolResult", toolCallId: "t2", content: "Backgrounded as job bg_1" }} }}),
  ].join("\\n");
  const pLoop = analyzeSession(jLoop);
  const unwLoop = findUnwatched(pLoop, [{{ pane_id: "p1", name: "i1-dev", agent_status: "working" }}], "pself", {{ p1: {{ scheduler: "delivery-scheduler-1" }} }}, "delivery-scheduler-1");
  if (unwLoop.length !== 0) throw new Error("dev-review-loop should provide wildcard watch coverage");

  // 3. Silent stall with real task-record.py INDEX.md & <!-- hwf:top --> STATE.md
  const indexMd = `| 任务标识 | 简述 | 调度者 | 状态 |\\n| --- | --- | --- | --- |\\n| \`${{c.task}}\` | demo | \`delivery-scheduler-1\` | in-progress |\\n`;
  const stage = c.inWaitStage ? "待上线" : "代码实现中";
  const todo = c.hasTodo ? "请确认方案" : "无";
  const stateMd = `<!-- hwf:top task=${{c.task}} -->\\n- 当前阶段：${{stage}}\\n- 下一动作：继续推进\\n- 待用户事项：${{todo}}\\n<!-- /hwf:top -->\\n`;
  const parsed = {{ prompted: new Set(), watched: new Set(), activeBgJobs: c.hasBg ? new Set(["bg_9"]) : new Set() }};
  const stall = findSilentStall(parsed, [], "pself", {{}}, "delivery-scheduler-1", "/repo", (fp) => fp.endsWith("INDEX.md") ? indexMd : stateMd);
  const expectStall = !c.hasBg && !c.hasTodo && !c.inWaitStage;
  if (Boolean(stall) !== expectStall) {{
    throw new Error(`silent stall mismatch for ${{JSON.stringify(c)}}: got ${{JSON.stringify(stall)}}`);
  }}
}}
console.log("OK:" + cases.length);
"""
            res = subprocess.run([node, "--input-type=module", "-e", harness], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"Node omp-extensions batch failed:\nstdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("OK:50", res.stdout)

    @pbt.found_bug(
        commits=["92329a9", "3803250", "4c931d9"],
        bug_id="FOUND-BUG-07",
        description="scripts/agy-scheduler-guard.py has TWO real production contract bugs against task-record.py: (1) parse_index_last_rows():236 calls .strip('|') before .split('|') then checks len(cells)<5, dropping ALL 4-column task-record.py INDEX.md rows; (2) TOP_OPEN:92 looks for '<!-- hwf-state-top -->' instead of real '<!-- hwf:top ... -->', so find_silent_stall() NEVER fires on real repos!",
    )
    @pbt.bug_property(
        commits=["92329a9", "3803250", "4c931d9"],
        bug_ids=["B-GD-04"],
        subsystem="agy-scheduler-guard",
        summary="Cross-module contract: agy-scheduler-guard.find_silent_stall MUST detect silent stall on real task-record.py INDEX.md (4 columns) and STATE.md (<!-- hwf:top ... -->)",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.integers(1, 20),
        examples=50,
    )
    def test_agy_silent_stall_parses_real_task_record_index_and_state(
        self,
        iid: int,
        sched_num: int,
    ) -> None:
        sched = f"delivery-scheduler-{sched_num}"
        task = f"frontend-web-v1-{iid}"
        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-agy-stall-") as td:
            repo = Path(td)
            with patch.object(TR, "scheduler_of", return_value=(sched, "p-self")), patch.object(
                TR, "_sync_stage_after_state_set", return_value=None
            ):
                TR.index_add(str(repo), task, f"https://git.x/frontend/web-v1/-/issues/{iid}", "in-progress", False, sched)
                TR.state_set(str(repo), task, "当前阶段", "代码开发中")
                TR.state_set(str(repo), task, "下一动作", "派 dev 实现")
                TR.state_set(str(repo), task, "待用户事项", "无")
            # Confirm real artifacts were written by task-record.py before invoking guard
            self.assertTrue((repo / ".hwf/tmp/INDEX.md").is_file())
            self.assertTrue((repo / ".hwf/tmp" / task / "STATE.md").is_file())
            stall = ASG.find_silent_stall(
                fully_idle=True,
                agents=[{"pane_id": "p-self", "name": sched, "agent_status": "idle"}],
                self_pane="p-self",
                registry={},
                self_scheduler=sched,
                repo_dir=str(repo),
            )
            # Active in-progress task, todo=无, 0 busy members, fully_idle=True => MUST catch silent stall!
            self.assertIsNotNone(stall)
            self.assertEqual((stall or {}).get("task"), task)


if __name__ == "__main__":
    unittest.main()
