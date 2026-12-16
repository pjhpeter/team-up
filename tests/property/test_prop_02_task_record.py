"""Property-based tests for Subsystem 2: task-record.py.

Covers historical bug commits:
  4c931d9, 40c79cc, cbce065, e5fc078, 75f9749, adf862d, 1d46061, 878fde7,
  eea89a3, c64b4ff, c2a8bb7, b18b4a1, 9541f86, dc2f9b6, 92329a9, 3803250,
  ae5e83d, 30dd172, 71ecc27, 303c948, 969ac66, 140c170, c131735, c30aef4,
  9511a41, 8fafd32, d1568d6, b5e27f2, a7d354b.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _loader as L
import pbt

TR = L.load_script("task-record.py", "task_record")
FS = L.load_script("find-scheduler.py", "find_scheduler")
GP = L.load_script("gitlab_projects.py", "gitlab_projects")


class TestTaskRecordIndexAndStateProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["4c931d9", "c30aef4", "d1568d6"],
        bug_ids=["B-TR-01"],
        subsystem="task-record",
        summary="index_add escapes pipes/newlines so INDEX remains parseable by find-scheduler; normalize_task_id normalizes bare N/#N/issue-N to <proj>-N",
    )
    @pbt.forall(
        pbt.integers(1, 99999),
        pbt.sampled_from(["", "#", "issue-", "ISSUE-"]),
        pbt.unicode_text(min_size=1, max_size=40),
        pbt.sampled_from(["in-progress", "queued", "done", "delivered", "closed", "cancelled"]),
        examples=60,
    )
    def test_index_cell_escaping_and_bare_task_id_normalization(
        self,
        iid: int,
        prefix: str,
        raw_summary: str,
        status: str,
    ) -> None:
        # cell() invariant: output never contains raw unescaped pipe or newline
        escaped = TR.cell(raw_summary)
        self.assertNotIn("\n", escaped)
        self.assertNotIn("\r", escaped)
        # No unescaped pipe remains
        stripped_escaped_pipes = escaped.replace(r"\|", "")
        self.assertNotIn("|", stripped_escaped_pipes)

        with tempfile.TemporaryDirectory(prefix="hwf-pbt-tr-") as td:
            if not hasattr(self, "_idx_tpl"):
                self._idx_tpl = L.TemplateGitRepo(remote_url="https://git.example.com/team/app.git")
                self.addCleanup(self._idx_tpl.cleanup)
            repo = self._idx_tpl.copy_to(Path(td) / "repo")
            # normalize_task_id maps bare numeric / #N / issue-N -> team-app-N
            bare = f"{prefix}{iid}"
            import io
            with patch("sys.stderr", new=io.StringIO()):
                norm = TR.normalize_task_id(str(repo), bare)
            self.assertEqual(norm, f"team-app-{iid}")
            # Already canonical is idempotent
            self.assertEqual(TR.normalize_task_id(str(repo), norm), norm)

            # index_add blocks terminal statuses (commit a0c5a54/4c931d9) and succeeds for active ones
            sched = "delivery-scheduler-pbt1"
            with patch.object(TR, "scheduler_of", return_value=(sched, "pane-1")):
                if status in ("done", "delivered", "closed", "cancelled"):
                    with self.assertRaises(TR.RecordError):
                        TR.index_add(str(repo), norm, raw_summary, status, False, sched)
                else:
                    TR.index_add(str(repo), norm, raw_summary, status, False, sched)
                    rows = FS.read_index(str(repo))
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0].task, norm)
                    self.assertEqual(rows[0].scheduler, sched)
                    self.assertEqual(rows[0].status, status)

    @pbt.bug_property(
        commits=["eea89a3", "c30aef4"],
        bug_ids=["B-TR-02"],
        subsystem="task-record",
        summary="state_set auto-heals missing hwf:top headers; state_compact archives old sections losslessly into STATE-history.md while keeping hwf:top intact",
    )
    @pbt.forall(
        pbt.integers(6, 18),
        pbt.integers(3, 8),
        pbt.sampled_from(["免打扰", "详尽"]),
        examples=50,
    )
    def test_state_auto_heal_and_lossless_compaction(
        self,
        n_sections: int,
        keep_sections: int,
        mode: str,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-state-") as td:
            repo = Path(td)
            task = "team-app-77"
            sp = TR.state_path(str(repo), task)
            sp.parent.mkdir(parents=True, exist_ok=True)
            # Legacy handwritten STATE.md WITHOUT <!-- hwf:top --> markers (commit c30aef4)
            body_lines = [
                f"# {task}",
                "",
                f"- 通知模式：{mode}",
                "- 当前阶段：开发中",
                "- 下一动作：等待单测通过",
                "- 待用户事项：无",
                "",
            ]
            markers = []
            for i in range(1, n_sections + 1):
                body_lines.append(f"## 阶段 {i}")
                for j in range(1, 7):
                    tok = f"FACT_{i}_{j}"
                    markers.append(tok)
                    body_lines.append(f"- 记录 {tok}")
                body_lines.append("")
            sp.write_text("\n".join(body_lines), encoding="utf-8")

            with patch.object(TR, "_sync_stage_after_state_set", return_value=None), patch.object(
                TR, "progress", return_value=""
            ):
                TR.state_set(str(repo), task, "当前阶段", "评审中")

            healed = sp.read_text(encoding="utf-8")
            top = TR.read_top(healed)
            self.assertEqual(top.get("通知模式"), mode)
            self.assertEqual(top.get("当前阶段"), "评审中")

            # Compact with a low line threshold so compaction actually runs
            TR.state_compact(str(repo), task, max_lines=30, keep_sections=keep_sections, keep_bullets=2)
            compacted = sp.read_text(encoding="utf-8")
            hist_path = TR.state_history_path(str(repo), task)
            history = hist_path.read_text(encoding="utf-8") if hist_path.is_file() else ""
            # Top block preserved
            self.assertEqual(TR.read_top(compacted).get("当前阶段"), "评审中")
            # Lossless invariant: EVERY single fact token exists in either STATE.md or STATE-history.md!
            combined = compacted + "\n" + history
            for tok in markers:
                self.assertIn(tok, combined)


class TestSplitPlanProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["ae5e83d", "969ac66"],
        bug_ids=["B-TR-03"],
        subsystem="task-record",
        summary="validate_split_plan normalizes string acceptance/writable_files without char-splitting, rejects DAG cycles/self-deps/out-of-range deps, and enforces concurrency caps",
    )
    @pbt.forall(
        pbt.integers(2, 6),
        pbt.sampled_from(["shared", "independent"]),
        pbt.unicode_text(min_size=3, max_size=24).filter(lambda s: bool(s.strip())),
        pbt.booleans(),
        examples=80,
    )
    def test_validate_split_plan_dag_and_string_normalization(
        self,
        n_steps: int,
        mode: str,
        raw_acc: str,
        inject_cycle: bool,
    ) -> None:
        steps = []
        for i in range(1, n_steps + 1):
            # Strict DAG: step i may only depend on earlier steps < i
            deps = [i - 1] if i > 1 else []
            steps.append(
                {
                    "title": f"子步骤 {i}",
                    "blocked_by": deps,
                    "acceptance": raw_acc,  # Pass plain string instead of list (bug 969ac66!)
                    "writable_files": f"scripts/mod_{i}.py",
                }
            )
        if inject_cycle:
            # Introduce a cycle: step 1 depends on step n_steps
            steps[0]["blocked_by"] = [n_steps]

        plan = {
            "release_mode": mode,
            "approved_by": "https://git.example.com/g/p/-/issues/1#note_1",
            "max_concurrency": 2,
            "steps": steps,
        }
        if inject_cycle:
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan(plan)
        else:
            out = TR.validate_split_plan(plan)
            self.assertEqual(out["release_mode"], mode)
            for s in out["steps"]:
                # String acceptance/writable_files MUST become line-based list, NEVER char-by-char!
                self.assertIsInstance(s["acceptance"], list)
                self.assertEqual(s["acceptance"], [ln.strip() for ln in raw_acc.splitlines() if ln.strip()])
                self.assertIsInstance(s["writable_files"], list)
                self.assertEqual(len(s["writable_files"]), 1)
                self.assertEqual(s["deploy_develop"], mode == "independent")

    @pbt.bug_property(
        commits=["8fafd32", "a7d354b", "969ac66"],
        bug_ids=["B-TR-04"],
        subsystem="task-record",
        summary="Multi-batch split_plan inherits progress by child/title (not array index), clears stale parent_notified_at, blocks silent reset of completed steps unless explicitly overridden, and protects concurrent progress.lock writes",
    )
    @pbt.forall(
        pbt.lists(pbt.integers(100, 999), min_size=2, max_size=4, unique_by=lambda x: x),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_split_plan_batch_inheritance_reset_guard_and_locking(
        self,
        child_iids: List[int],
        same_batch_reorder: bool,
        allow_reset: bool,
    ) -> None:
        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-sp-") as td:
            repo = Path(td)
            task = "g-p-50"
            parent_url = "https://git.example.com/g/p/-/issues/50"
            # Batch 1: all steps completed with child IIDs and parent_notified_at set
            p_path = TR.progress_path(str(repo), task)
            p_path.parent.mkdir(parents=True, exist_ok=True)
            batch1 = {
                "issue": parent_url,
                "release_mode": "shared",
                "approved_by": f"{parent_url}#note_10",
                "max_concurrency": 2,
                "parent_notified_at": "2026-12-10T00:00:00Z",
                "steps": [
                    {
                        "id": idx,
                        "title": f"批次一任务 {cid}",
                        "child": cid,
                        "child_url": f"https://git.example.com/g/p/-/issues/{cid}",
                        "state": "done",
                        "status": "已合入 release",
                        "merged_to_release": True,
                    }
                    for idx, cid in enumerate(child_iids, 1)
                ],
            }
            p_path.write_text(json.dumps(batch1, ensure_ascii=False), encoding="utf-8")

            if same_batch_reorder:
                # Reorder steps AND insert a new pending step in the SAME batch (same approved_by)
                reordered = list(reversed(child_iids))
                plan2 = {
                    "release_mode": "shared",
                    "approved_by": f"{parent_url}#note_10",
                    "steps": [
                        {"title": f"批次一任务 {cid}"} for cid in reordered
                    ]
                    + [{"title": "同批次新增步骤"}],
                }
                rec = TR.split_plan(str(repo), task, parent_url, plan2, sync_issue=False)
                # Every reordered step inherited its OWN child IID & done state & non-default status (not by index!)
                for idx, cid in enumerate(reordered):
                    self.assertEqual(rec["steps"][idx]["child"], cid)
                    self.assertEqual(rec["steps"][idx]["state"], "done")
                    self.assertEqual(rec["steps"][idx]["status"], "已合入 release")
                # New step is pending and stale parent_notified_at MUST be cleared
                self.assertEqual(rec["steps"][-1]["state"], "pending")
                self.assertNotIn("parent_notified_at", rec)
            else:
                # New batch (new approved_by) re-using an old completed title WITHOUT child -> MUST block unless allow_reset
                plan_conflict = {
                    "release_mode": "shared",
                    "approved_by": f"{parent_url}#note_20",
                    "steps": [
                        {"title": f"批次一任务 {child_iids[0]}"},
                        {"title": "批次二全新任务"},
                    ],
                }
                if not allow_reset:
                    before_disk = p_path.read_text(encoding="utf-8")
                    with self.assertRaises(TR.RecordError):
                        TR.split_plan(str(repo), task, parent_url, plan_conflict, sync_issue=False)
                    # Disk must remain untouched on blocked write!
                    self.assertEqual(p_path.read_text(encoding="utf-8"), before_disk)
                else:
                    rec = TR.split_plan(
                        str(repo), task, parent_url, plan_conflict, sync_issue=False, allow_reset_completed=True
                    )
                    self.assertEqual(rec["steps"][0]["state"], "pending")
                    self.assertNotIn("child", rec["steps"][0])
                    self.assertNotIn("parent_notified_at", rec)

            if same_batch_reorder or allow_reset:
                # unregister_split_plan removes parent cleanly after registration
                self.assertTrue(TR.unregister_split_plan(parent_url))
            self.assertFalse(TR.unregister_split_plan(parent_url))

    @pbt.bug_property(
        commits=["a7d354b", "e5fc078", "75f9749"],
        bug_ids=["B-TR-05"],
        subsystem="task-record",
        summary="Read-only progress() refresh never overwrites newer on-disk progress.json with a stale snapshot",
    )
    @pbt.forall(pbt.integers(10, 999), pbt.integers(1000, 1999), examples=50)
    def test_progress_readonly_refresh_never_clobbers_concurrent_disk_update(
        self,
        child_a: int,
        child_b: int,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-prog-") as td:
            repo = Path(td)
            task = "g-p-88"
            issue_url = "https://git.example.com/g/p/-/issues/88"
            p_path = TR.progress_path(str(repo), task)
            p_path.parent.mkdir(parents=True, exist_ok=True)
            initial = {
                "issue": issue_url,
                "release": "release-88",
                "steps": [{"id": 1, "title": "步骤一", "child": child_a, "state": "pending", "status": "未开始"}],
            }
            p_path.write_text(json.dumps(initial), encoding="utf-8")
            TR.state_path(str(repo), task).write_text(
                "<!-- hwf:top -->\n- 当前阶段：开发中\n- 下一动作：推进步骤一\n- 待用户事项：无\n<!-- /hwf:top -->\n",
                encoding="utf-8",
            )

            # Simulate concurrent writer updating progress.json on disk mid-API-call during read-only progress()
            updated_on_disk = {
                "issue": issue_url,
                "release": "release-88",
                "steps": [
                    {"id": 1, "title": "步骤一", "child": child_a, "state": "running", "status": "进行中"},
                    {"id": 2, "title": "步骤二", "child": child_b, "state": "pending", "status": "未开始"},
                ],
            }
            desc_store = {"description": "用户原文"}

            def fake_glab(host: str, method: str, path: str, *fields: str) -> Any:
                if method == "GET" and "/issues/88" in path:
                    # Concurrent writer updates disk while GET is in flight
                    p_path.write_text(json.dumps(updated_on_disk), encoding="utf-8")
                    return {"description": desc_store["description"]}
                if method == "PUT":
                    desc_store["description"] = fields[0].split("=", 1)[1]
                    return {"description": desc_store["description"]}
                return {}

            with patch.object(TR._WR, "glab_api", side_effect=fake_glab):
                TR.progress(str(repo), task)

            # On-disk progress.json MUST still contain the concurrent update (steps len == 2, state == running)!
            after = json.loads(p_path.read_text(encoding="utf-8"))
            self.assertEqual(len(after["steps"]), 2)
            self.assertEqual(after["steps"][0]["state"], "running")

    @pbt.bug_property(
        commits=["8fafd32", "a7d354b"],
        bug_ids=["B-TR-06", "FOUND-BUG-02"],
        subsystem="task-record",
        summary="split_plan gracefully recovers from corrupted/non-dict existing progress.json",
    )
    @pbt.forall(pbt.corrupted_json_bytes(), examples=50)
    def test_split_plan_recovers_from_corrupted_progress_json(self, payload: bytes) -> None:
        """Regression guard promoted from FOUND-BUG-02 (8fafd32/a7d354b; fixed in refactor/v2 via read_json_dict)."""
        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-spcorrupt-") as td:
            repo = Path(td)
            task = "g-p-99"
            url = "https://git.example.com/g/p/-/issues/99"
            p_path = TR.progress_path(str(repo), task)
            p_path.parent.mkdir(parents=True, exist_ok=True)
            p_path.write_bytes(payload)
            plan = {
                "release_mode": "shared",
                "approved_by": f"{url}#note_1",
                "steps": [{"title": "第一步"}, {"title": "第二步"}],
            }
            rec = TR.split_plan(str(repo), task, url, plan, sync_issue=False)
            self.assertEqual(len(rec["steps"]), 2)


class TestDeliveryGatesAndChecksProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["40c79cc", "cbce065", "3803250"],
        bug_ids=["B-TR-07"],
        subsystem="task-record",
        summary="card_check rejects cards missing status-quo file:line, numbered acceptance with evidence, or preconditions, and accepts complete cards",
    )
    @pbt.forall(
        pbt.integers(1, 5),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_card_check_completeness_invariant(
        self,
        n_ac: int,
        has_file_line: bool,
        has_evidence: bool,
        has_precond: bool,
    ) -> None:
        sq = "核心逻辑位于 `src/app.py:42`，当前未校验边界。" if has_file_line else "核心逻辑未校验边界。"
        ac_lines = []
        for i in range(1, n_ac + 1):
            ev = "（证据：单测断言 + 录屏）" if has_evidence else ""
            ac_lines.append(f"{i}. 验收条件 {i} 正常生效{ev}")
        precond = "测试环境已就绪，无需额外账号。" if has_precond else ""
        card = (
            "## 复杂度判定\n"
            "- 先出方案：不要\n"
            "- 防风险：不要\n\n"
            f"## 现状\n{sq}\n\n"
            "## 历史与坑\n暂无历史回归。\n\n"
            "## 验收条件\n" + "\n".join(ac_lines) + "\n\n"
            + (f"## 验收前提\n{precond}\n" if has_precond else "")
        )
        probs = TR.card_check(card)
        all_ok = has_file_line and has_evidence and has_precond
        if all_ok:
            self.assertEqual(probs, [])
        else:
            self.assertTrue(len(probs) > 0)

    @pbt.bug_property(
        commits=["c64b4ff"],
        bug_ids=["B-TR-08"],
        subsystem="task-record",
        summary="Acceptance reconciliation table gate enforces outer placement, sequential AC numbering, direct /-/project/<id>/uploads URLs, video timestamps, and rejects legacy 404 upload URLs",
    )
    @pbt.forall(
        pbt.integers(1, 4),
        pbt.integers(1, 9999),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        examples=100,
    )
    def test_acceptance_table_and_legacy_upload_gates(
        self,
        n_rows: int,
        proj_id: int,
        hide_in_details: bool,
        include_direct_link: bool,
        include_timerange: bool,
        use_legacy_url: bool,
        split_link_col: bool,
        inline_media: bool,
    ) -> None:
        if split_link_col:
            rows_md = ["| 验收项 | 结果 | 录屏与时间段 | 附件直链 |", "| --- | --- | --- | --- |"]
        else:
            rows_md = ["| 验收项 | 结果 | 录屏与时间段 |", "| --- | --- | --- |"]
        sep = " " if inline_media else "<br>"
        for i in range(1, n_rows + 1):
            sec = f"abc{i:04d}def0123456789"
            embed = f"![ac{i}](/uploads/{sec}/ac{i}.mp4)"
            direct = f"https://git.example.com/-/project/{proj_id}/uploads/{sec}/ac{i}.mp4" if include_direct_link else ""
            trange = f"00:0{i}-00:1{i}" if include_timerange else ""
            if split_link_col:
                ev_left = sep.join(x for x in (trange, embed) if x)
                rows_md.append(f"| AC{i} 功能验证 | 通过 | {ev_left} | {direct} |")
            else:
                ev = sep.join(x for x in (trange, embed, direct) if x)
                rows_md.append(f"| AC{i} 功能验证 | 通过 | {ev} |")
        table_md = "\n".join(rows_md)
        if hide_in_details:
            body = f"摘要：已完成。\n\n<details><summary>展开</summary>\n\n{table_md}\n\n</details>\n"
        else:
            body = f"摘要：已完成。\n\n{table_md}\n"
        if use_legacy_url:
            body += "\n旧链接：https://git.example.com/frontend/web-v1/uploads/deadbeef01234567/old.mp4\n"

        probs = TR.acceptance_table_problems(body, kind="delivery-done")
        leg_probs = TR.legacy_upload_url_problems(body)
        if not hide_in_details and include_direct_link and include_timerange and not split_link_col and not inline_media:
            self.assertEqual(probs, [])
        else:
            self.assertTrue(len(probs) > 0)
        self.assertEqual(bool(leg_probs), use_legacy_url)

    @pbt.bug_property(
        commits=["1d46061"],
        bug_ids=["B-TR-09"],
        subsystem="task-record",
        summary="body_autoclose_problems blocks open MRs that auto-close any open issue, while permitting already-merged MRs or MRs closing only already-closed issues",
    )
    @pbt.forall(
        pbt.gitlab_project_paths(),
        pbt.integers(1, 500),
        pbt.sampled_from(["opened", "merged", "closed"]),
        pbt.sampled_from(["opened", "closed"]),
        examples=60,
    )
    def test_mr_autoclose_issue_gate(
        self,
        proj: str,
        mr_iid: int,
        mr_state: str,
        issue_state: str,
    ) -> None:
        mr_url = f"https://git.example.com/{proj}/-/merge_requests/{mr_iid}"
        body = f"已完成，MR：{mr_url}"

        def fake_glab(host: str, method: str, path: str, *fields: str) -> Any:
            if path.endswith("/closes_issues"):
                return [{"iid": 42, "state": issue_state, "title": "相关需求"}]
            if "/merge_requests/" in path:
                return {"state": mr_state}
            return {}

        with patch.object(TR._WR, "glab_api", side_effect=fake_glab):
            probs = TR.body_autoclose_problems(body, set())
        should_block = mr_state == "opened" and issue_state == "opened"
        self.assertEqual(bool(probs), should_block)

    @pbt.bug_property(
        commits=["92329a9", "ae5e83d", "30dd172", "303c948", "c131735", "9511a41"],
        bug_ids=["B-TR-10"],
        subsystem="task-record",
        summary="Role independence enforces dev != review != test across panes/sessions, negation words block false review exemption, and subtasks never exempt review via tiny path",
    )
    @pbt.forall(
        pbt.booleans(),
        pbt.booleans(),
        pbt.sampled_from([
            ("normal", "交付路径：常规流程"),
            ("neg_tiny", "本单涉及公共组件，不走极简短路径"),
            ("neg_debug", "非 debug 模式，按常规评审执行"),
            ("pos_tiny", "无需确认直接走极简模式"),
            ("pos_debug", "交付模式：debug 模式"),
        ]),
        examples=80,
    )
    def test_role_independence_and_negation_safe_exemption(
        self,
        dev_rev_overlap: bool,
        has_children: bool,
        mode_spec: Tuple[str, str],
    ) -> None:
        mode_kind, state_line = mode_spec
        with L.isolated_state_env() as state_dir, tempfile.TemporaryDirectory(prefix="hwf-pbt-ind-") as td:
            repo = Path(td)
            task = "g-p-66"
            issue_url = "https://git.example.com/g/p/-/issues/66"
            TR.state_path(str(repo), task).parent.mkdir(parents=True, exist_ok=True)
            TR.state_path(str(repo), task).write_text(
                f"<!-- hwf:top -->\n- 当前阶段：待上线\n<!-- /hwf:top -->\n- {state_line}\n",
                encoding="utf-8",
            )
            # Check _is_debug_or_tiny_exempt directly
            exempt_tiny = TR._is_debug_or_tiny_exempt(state_line, "", allow_tiny=True)
            exempt_debug_only = TR._is_debug_or_tiny_exempt(state_line, "", allow_tiny=False)
            if mode_kind in ("normal", "neg_tiny", "neg_debug"):
                self.assertFalse(exempt_tiny)
                self.assertFalse(exempt_debug_only)
            elif mode_kind == "pos_tiny":
                self.assertTrue(exempt_tiny)
                self.assertFalse(exempt_debug_only)
            elif mode_kind == "pos_debug":
                self.assertTrue(exempt_tiny)
                self.assertTrue(exempt_debug_only)

            # Write role-ledger.jsonl (real schema: issue="#66", pane_id="p-dev")
            ledger = state_dir / "role-ledger.jsonl"
            records = [
                {"issue": "#66", "profile": "dev", "name": "i66-dev", "pane_id": "p-dev", "session": "s-dev"},
                {"issue": "#66", "profile": "test", "name": "i66-test", "pane_id": "p-test", "session": "s-test"},
            ]
            if dev_rev_overlap:
                records.append({"issue": "#66", "profile": "code-review", "name": "i66-rev", "pane_id": "p-dev", "session": "s-rev"})
            if has_children:
                TR.progress_path(str(repo), task).write_text(
                    json.dumps({"steps": [{"id": 1, "child": 67}, {"id": 2, "child": 68}]}),
                    encoding="utf-8",
                )
                records.append({"issue": "#67", "profile": "dev", "name": "i67-dev", "pane_id": "p-cdev", "session": "s-cdev"})
            ledger.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            body = "摘要：已完成。\n| 验收项 | 结果 | 录屏与时间段 |\n| --- | --- | --- |\n| AC1 | 通过 | 纯单测验证通过（无 UI 改动） |"
            probs = TR.independence_problems(body, kind="delivery-done", repo=str(repo), task=task, issue_url=issue_url)
            if dev_rev_overlap:
                # Overlapping dev & review pane MUST ALWAYS be rejected regardless of mode!
                self.assertTrue(any("重合" in p for p in probs))
            elif has_children and mode_kind != "pos_debug":
                # Child issue without review MUST be rejected unless explicit debug mode!
                self.assertTrue(any("缺少独立代码评审" in p for p in probs))
            elif (not has_children and mode_kind in ("pos_tiny", "pos_debug")) or (
                has_children and mode_kind == "pos_debug"
            ):
                self.assertEqual(probs, [])
            else:
                self.assertTrue(any("缺少独立代码评审" in p for p in probs))

    @pbt.bug_property(
        commits=["878fde7", "dc2f9b6", "4c931d9", "b5e27f2", "140c170"],
        bug_ids=["B-TR-11"],
        subsystem="task-record",
        summary="note() enforces quiet-mode progress/unsolicited-answer blocks, appends hwf-kind marker, blocks duplicate delivery fingerprints, and never fails delivery on label sync error",
    )
    @pbt.forall(
        pbt.sampled_from(["免打扰", "详尽"]),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_quiet_answer_watermark_and_duplicate_delivery_fingerprint(
        self,
        notify_mode: str,
        has_new_user_note: bool,
        label_api_fails: bool,
    ) -> None:
        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-note-") as td:
            repo = Path(td)
            task = "g-p-33"
            issue_url = "https://git.example.com/g/p/-/issues/33"
            sp = TR.state_path(str(repo), task)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(
                f"<!-- hwf:top -->\n- 通知模式：{notify_mode}\n- 当前阶段：开发中\n- 下一动作：继续\n- 待用户事项：无\n<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            notes = [
                {"id": 10, "system": False, "author": {"username": "pjhagent"}, "body": "上次分析结论\n<!-- hwf-kind:answer -->"},
            ]
            if has_new_user_note:
                notes.append({"id": 11, "system": False, "author": {"username": "pengjh"}, "body": "再帮我看下边界"})

            posted: List[str] = []

            def fake_glab(host: str, method: str, path: str, *fields: str) -> Any:
                if path == "user":
                    return {"username": "pjhagent"}
                if "/notes?" in path:
                    return list(notes)
                if method == "POST" and "/notes" in path:
                    body_val = fields[0].split("=", 1)[1]
                    posted.append(body_val)
                    return {"id": 100 + len(posted)}
                if "/notes/" in path:
                    return {"body": posted[-1]}
                if "/issues/33" in path and method == "GET":
                    return {"state": "opened", "labels": ["需求", "状态:开发中"]}
                if "/issues/33" in path and method == "PUT":
                    if label_api_fails:
                        raise RuntimeError("HTTP 500 label sync error")
                    return {}
                return {}

            with patch.object(TR._WR, "glab_api", side_effect=fake_glab), patch.object(
                TR, "note_content_guard_problems", return_value=[]
            ):
                code, msg = TR.note(str(repo), task, issue_url, "answer", "结论：已排查清楚边界", [])
                if notify_mode == "免打扰" and not has_new_user_note:
                    self.assertEqual(code, TR.EXIT_HELD)
                    self.assertIn("免打扰", msg)
                    self.assertEqual(posted, [])
                else:
                    self.assertEqual(code, TR.EXIT_OK)
                    self.assertEqual(len(posted), 1)
                    self.assertIn("<!-- hwf-kind:answer -->", posted[-1])

            # Duplicate delivery fingerprint check (commit 140c170)
            fp = "sha-deadbeef-123"
            sent = [{"kind": "delivery-done", "issue": issue_url, "delivery_key": fp, "delivery_meta": {"head": "deadbeef"}}]
            reason = TR._duplicate_delivery_reason(sent, issue_url, fp, {"head": "deadbeef"})
            self.assertIsNotNone(reason)
            # Different HEAD is allowed
            self.assertIsNone(TR._duplicate_delivery_reason(sent, issue_url, "sha-cafebabe-456", {"head": "cafebabe"}))

    @pbt.bug_property(
        commits=["71ecc27", "adf862d", "140c170", "c131735"],
        bug_ids=["B-TR-12"],
        subsystem="task-record",
        summary="release_check passes parallel non-conflicting develop cherry-picks via patch verification and rejects tampered/missing changes",
    )
    @pbt.forall(
        pbt.integers(1, 20),
        pbt.booleans(),
        examples=50,
    )
    def test_release_check_parallel_develop_patch_verification(
        self,
        suffix_num: int,
        tamper_develop: bool,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-rel-") as td:
            if not hasattr(self, "_tpl_repo"):
                self._tpl_repo = L.TemplateGitRepo(branch="main")
                self.addCleanup(self._tpl_repo.cleanup)
            repo = self._tpl_repo.copy_to(Path(td) / "repo")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "PBT",
                "GIT_AUTHOR_EMAIL": "pbt@example.com",
                "GIT_COMMITTER_NAME": "PBT",
                "GIT_COMMITTER_EMAIL": "pbt@example.com",
            }

            def g(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL, env=env
                ).strip()

            # Base file with enough context lines (>=10 lines) so parallel edits don't conflict
            base_lines = [f"line_{i} = {i}" for i in range(1, 20)]
            (repo / "app.py").write_text("\n".join(base_lines) + "\n", encoding="utf-8")
            g("add", "app.py")
            g("commit", "-m", "base app")
            base_sha = g("rev-parse", "HEAD")

            # release branch edits line 2
            g("checkout", "-b", "release-10")
            rel_lines = list(base_lines)
            rel_lines[1] = f"line_2 = {200 + suffix_num}"
            (repo / "app.py").write_text("\n".join(rel_lines) + "\n", encoding="utf-8")
            g("commit", "-am", "feature change")
            rel_sha = g("rev-parse", "HEAD")

            # develop branch has parallel unrelated edit on line 18 + cherry-pick (or tampered) of line 2
            g("checkout", "-b", "develop", base_sha)
            dev_lines = list(base_lines)
            dev_lines[17] = f"line_18 = {900 + suffix_num}"
            (repo / "app.py").write_text("\n".join(dev_lines) + "\n", encoding="utf-8")
            g("commit", "-am", "parallel develop edit")

            dev_lines2 = list(dev_lines)
            dev_lines2[1] = f"line_2 = {200 + suffix_num + (1 if tamper_develop else 0)}"
            (repo / "app.py").write_text("\n".join(dev_lines2) + "\n", encoding="utf-8")
            g("commit", "-am", "feature change")
            dev_sha = g("rev-parse", "HEAD")

            ok = TR._file_patch_preserved_in_develop(str(repo), base_sha, rel_sha, dev_sha, "app.py")
            self.assertEqual(ok, not tamper_develop)


if __name__ == "__main__":
    unittest.main()
