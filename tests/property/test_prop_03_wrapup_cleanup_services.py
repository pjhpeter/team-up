"""Property-based tests for Subsystem 3: wrapup, clean-tmp, stop-test-services, test-account, test-evidence.

Covers historical bug commits:
  a28f0ef, f083ad1, a0c5a54, 9d824cf, bf482db, 9502c43, 629ef2e, 693a3ec,
  adf862d, 18a2098, eea89a3, 83e5d34, 9541f86, 362eb49, dc2f9b6, 0f9d986,
  ccc41ae, 17ca8fb, e371815, fd2691b, c30aef4, b9ce5f0, d1568d6, b5e27f2.
"""

from __future__ import annotations

import io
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

WR = L.load_script("wrapup.py", "wrapup")
CT = L.load_script("clean-tmp.py", "clean_tmp")
STS = L.load_script("stop-test-services.py", "stop_test_services")
TA = L.load_script("test-account.py", "test_account")
TE = L.load_script("test-evidence.py", "test_evidence")
FS = L.load_script("find-scheduler.py", "find_scheduler")


class TestWrapupProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["bf482db", "289ce7d", "a0c5a54", "d1568d6"],
        bug_ids=["B-WR-01"],
        subsystem="wrapup",
        summary="write_index_status repairs rows missing trailing pipe or backticks and resolve_task_id aligns bare issue IDs to canonical INDEX rows",
    )
    @pbt.forall(
        pbt.integers(1, 9999),
        pbt.sampled_from(["", "#", "issue-"]),
        pbt.booleans(),
        pbt.booleans(),
        pbt.sampled_from(["done", "delivered", "closed", "cancelled"]),
        examples=60,
    )
    def test_index_status_repair_and_bare_task_resolution(
        self,
        iid: int,
        bare_prefix: str,
        use_backticks: bool,
        drop_pipe: bool,
        final_status: str,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-wr-") as td:
            repo = Path(td)
            canon = f"group-proj-{iid}"
            sched = "delivery-scheduler-p1"
            t_cell = f"`{canon}`" if use_backticks else canon
            s_cell = f"`{sched}`" if use_backticks else sched
            row_line = f"| {t_cell} | 任务标题 | {s_cell} | in-progress" + ("" if drop_pipe else " |")
            idx_path = repo / ".hwf/tmp/INDEX.md"
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_path.write_text(
                "| 任务标识 | 简述 | 调度者 | 状态 |\n| --- | --- | --- | --- |\n" + row_line + "\n",
                encoding="utf-8",
            )
            issue_url = f"https://git.example.com/group/proj/-/issues/{iid}"
            # resolve_task_id maps bare N/#N/issue-N -> canonical INDEX task
            with patch("sys.stderr", new=io.StringIO()):
                resolved = WR.resolve_task_id(str(repo), f"{bare_prefix}{iid}", issue_url)
            self.assertEqual(resolved, canon)

            # write_index_status updates even without trailing pipe/backticks and repairs trailing pipe
            WR.write_index_status(str(repo), resolved, sched, final_status)
            lines = [ln for ln in idx_path.read_text(encoding="utf-8").splitlines() if canon in ln]
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].rstrip().endswith("|"))
            rows = FS.read_index(str(repo))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, final_status)
            self.assertFalse(rows[0].open)

    @pbt.bug_property(
        commits=["9502c43", "83e5d34"],
        bug_ids=["B-WR-02"],
        subsystem="wrapup",
        summary="pick_members collects registered unnamed idle agents and exited shell panes for the target issue while NEVER selecting working agents or sibling issues",
    )
    @pbt.forall(
        pbt.integers(10, 500),
        pbt.integers(501, 999),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_pick_members_reclaims_exited_and_unnamed_idle_without_touching_working_or_siblings(
        self,
        iid: int,
        sibling_iid: int,
        unnamed_is_working: bool,
        include_orphan_shell: bool,
    ) -> None:
        sched = {
            "name": "delivery-scheduler-w1-ps",
            "pane_id": "t-sched",
            "tab_id": "tab-sched",
            "workspace_id": "ws-1",
            "cwd": "/repo",
        }
        agents = [
            sched,
            {
                "name": f"i{iid}-dev",
                "pane_id": "t-dev-idle",
                "parent_id": "t-sched",
                "agent_status": "idle",
                "tab_id": "tab-mem",
                "workspace_id": "ws-1",
                "label": f"#{iid} dev",
            },
            {
                "name": "",
                "pane_id": "t-unnamed",
                "parent": "t-sched",
                "agent": "omp",
                "agent_status": "working" if unnamed_is_working else "idle",
                "tab_id": "tab-mem",
                "workspace_id": "ws-1",
                "label": f"code-review-#{iid}",
            },
            {
                "name": f"i{sibling_iid}-dev",
                "pane_id": "t-sibling",
                "parent": "t-sched",
                "agent_status": "idle",
                "tab_id": "tab-sib",
                "workspace_id": "ws-1",
                "label": f"dev-#{sibling_iid}",
            },
        ]
        panes = list(agents)
        if include_orphan_shell:
            panes.append(
                {
                    "name": "",
                    "pane_id": "t-exited-shell",
                    "parent": "t-sched",
                    "agent_status": "",
                    "alive": False,
                    "tab_id": "tab-mem",
                    "workspace_id": "ws-1",
                    "label": f"test-#{iid}",
                }
            )
        registry = {
            "t-dev-idle": {"scheduler": sched["name"], "issue": f"#{iid}", "profile": "dev", "tab_id": "tab-mem"},
            "t-unnamed": {"scheduler": sched["name"], "issue": f"#{iid}", "profile": "code-review", "tab_id": "tab-mem"},
            "t-sibling": {"scheduler": sched["name"], "issue": f"#{sibling_iid}", "profile": "dev", "tab_id": "tab-sib"},
        }
        if include_orphan_shell:
            registry["t-exited-shell"] = {
                "scheduler": sched["name"],
                "issue": f"#{iid}",
                "profile": "test",
                "tab_id": "tab-mem",
            }
        problems: List[str] = []
        with patch.object(WR, "_load_tab_labels", return_value={"tab-mem": f"#{iid} 成员", "tab-sib": f"#{sibling_iid} 成员"}):
            picked = WR.pick_members(sched["name"], str(iid), True, agents, registry, set(), panes, problems)
        picked_ids = {m["pane_id"] for m in picked}
        # Sibling issue pane MUST NEVER be picked
        self.assertNotIn("t-sibling", picked_ids)
        # Target idle dev IS picked
        self.assertIn("t-dev-idle", picked_ids)
        # Working unnamed pane MUST NOT be picked (must be reported as problem instead)
        if unnamed_is_working:
            self.assertNotIn("t-unnamed", picked_ids)
            self.assertTrue(len(problems) > 0)
        else:
            self.assertIn("t-unnamed", picked_ids)
        if include_orphan_shell:
            self.assertIn("t-exited-shell", picked_ids)

    @pbt.bug_property(
        commits=["dc2f9b6", "9541f86", "362eb49"],
        bug_ids=["B-WR-03"],
        subsystem="wrapup",
        summary="latest_note_watermark and unanswered_user_note ignore inbox /status replies and record/step-done notes so unanswered user questions are never masked",
    )
    @pbt.forall(
        pbt.lists(
            pbt.sampled_from(["user_q", "user_cmd", "agent_answer", "agent_record", "inbox_status", "system"]),
            min_size=1,
            max_size=15,
        ),
        examples=80,
    )
    def test_note_watermark_and_unanswered_user_note_model(self, events: List[str]) -> None:
        issue = WR.parse_issue("https://git.example.com/group/proj/-/issues/42")
        notes: List[Dict[str, Any]] = []
        expected_last_user_id = 0
        expected_last_uf_agent_id = 0
        expected_last_sub_agent_id = 0
        for idx, ev in enumerate(events, 1):
            nid = idx * 10
            if ev == "user_q":
                notes.append({"id": nid, "system": False, "author": {"username": "pengjh"}, "body": f"问题 {idx}"})
                expected_last_user_id = nid
            elif ev == "user_cmd":
                notes.append({"id": nid, "system": False, "author": {"username": "pengjh"}, "body": "/status"})
            elif ev == "agent_answer":
                notes.append({"id": nid, "system": False, "author": {"username": "pjhagent"}, "body": f"答复 {idx}\n<!-- hwf-kind:answer -->"})
                expected_last_uf_agent_id = nid
                expected_last_sub_agent_id = nid
            elif ev == "agent_record":
                notes.append({"id": nid, "system": False, "author": {"username": "pjhagent"}, "body": f"归档 {idx}\n<!-- hwf-kind:record -->"})
            elif ev == "inbox_status":
                notes.append({"id": nid, "system": False, "author": {"username": "pjhagent"}, "body": "目标 issue #42 会话状态：空闲\n现在：开发中"})
            elif ev == "system":
                notes.append({"id": nid, "system": True, "author": {"username": "pengjh"}, "body": "added label"})

        def fake_glab(host: str, method: str, path: str, *fields: str) -> Any:
            if path == "user":
                return {"username": "pjhagent"}
            if "/notes?" in path:
                return list(reversed(notes)) if "sort=desc" in path else list(notes)
            return {}

        with patch.object(WR, "glab_api", side_effect=fake_glab):
            wm = WR.latest_note_watermark(issue)
            unanswered = WR.unanswered_user_note(issue)

        assert wm is not None
        self.assertEqual(wm["latest_user_facing_agent_id"], expected_last_uf_agent_id)
        if expected_last_user_id > expected_last_sub_agent_id:
            self.assertIsNotNone(unanswered)
            self.assertEqual(unanswered["id"], expected_last_user_id)
        else:
            self.assertIsNone(unanswered)

    @pbt.bug_property(
        commits=["9d824cf", "693a3ec", "17ca8fb", "c30aef4"],
        bug_ids=["B-WR-04"],
        subsystem="wrapup",
        summary="migrate_top_fields recovers handwritten STATE fields, check_close_request rejects agent/missing close notes, and unsaved_reason distinguishes real edits vs staged history",
    )
    @pbt.forall(
        pbt.sampled_from(["开发中", "待上线", "测试中"]),
        pbt.sampled_from(["免打扰", "详尽"]),
        pbt.booleans(),
        pbt.booleans(),
        examples=50,
    )
    def test_state_migration_close_request_and_unsaved_reason(
        self,
        stage: str,
        notify: str,
        close_from_agent: bool,
        dirty_wt: bool,
    ) -> None:
        # migrate_top_fields recovers fields even without <!-- hwf:top -->
        handwritten = f"# Task\n- 当前阶段：{stage}\n- 通知模式：{notify}\n- 下一动作：收尾\n- 待用户事项：无\n"
        migrated = WR.migrate_top_fields(handwritten)
        self.assertEqual(migrated.get("当前阶段"), stage)
        self.assertEqual(migrated.get("通知模式"), notify)

        # check_close_request refuses notes authored by the bot itself
        issue = WR.parse_issue("https://git.example.com/group/proj/-/issues/42")
        link = f"{issue.url}#note_55"

        def fake_glab(host: str, method: str, path: str, *fields: str) -> Any:
            if path == "user":
                return {"username": "pjhagent"}
            if path.endswith("/notes/55"):
                return {
                    "id": 55,
                    "system": False,
                    "author": {"username": "pjhagent" if close_from_agent else "pengjh"},
                    "body": "请关闭这个 issue",
                }
            return {}

        with patch.object(WR, "glab_api", side_effect=fake_glab):
            if close_from_agent:
                with self.assertRaises(WR.WrapupError):
                    WR.check_close_request(issue, link)
            else:
                res = WR.check_close_request(issue, link)
                self.assertIn("pengjh", res)

        # unsaved_reason on real git repo (via fast template copy)
        if not hasattr(self, "_wr_tpl"):
            self._wr_tpl = L.TemplateGitRepo(branch="main")
            self.addCleanup(self._wr_tpl.cleanup)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-wt-") as td:
            repo = self._wr_tpl.copy_to(Path(td) / "repo")
            if dirty_wt:
                (repo / "README.md").write_text("modified unsaved\n", encoding="utf-8")
                self.assertIsNotNone(WR.unsaved_reason(str(repo)))
            else:
                self.assertIsNone(WR.unsaved_reason(str(repo)))


class TestCleanTmpProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["eea89a3", "9541f86", "362eb49", "b9ce5f0"],
        bug_ids=["B-CT-01"],
        subsystem="clean-tmp",
        summary="latest_mtime stops walking subtrees immediately at max_files cap and skips heavy dirs; _strip_known_cache_paths removes cache dirs without following symlinks",
    )
    @pbt.forall(
        pbt.integers(2, 12),
        pbt.integers(20, 45),
        pbt.sampled_from([".cache", ".vite", ".nuxt", "__pycache__", ".pytest_cache", "coverage"]),
        examples=50,
    )
    def test_latest_mtime_cap_and_symlink_safe_cache_stripping(
        self,
        cap: int,
        n_files: int,
        cache_dir_name: str,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-ct-") as td:
            root = Path(td)
            target = root / "wt"
            target.mkdir()
            # Create nested dirs with more files than cap
            for i in range(n_files):
                sub = target / f"d{i // 5}"
                sub.mkdir(exist_ok=True)
                (sub / f"f{i}.txt").write_text("x", encoding="utf-8")
            # Also put a file inside node_modules (must be skipped)
            nm = target / "node_modules" / "pkg"
            nm.mkdir(parents=True)
            (nm / "index.js").write_text("x", encoding="utf-8")

            visited = [0]
            real_walk = os.walk

            def counting_walk(*args: Any, **kwargs: Any) -> Any:
                for dirpath, dirnames, filenames in real_walk(*args, **kwargs):
                    visited[0] += 1
                    yield dirpath, dirnames, filenames

            with patch("os.walk", side_effect=counting_walk):
                mt = CT.latest_mtime(target, max_files=cap)
            self.assertGreater(mt, 0.0)
            # Because latest_mtime breaks once scanned >= max_files (commit b9ce5f0),
            # it MUST NOT walk all subdirectories when cap is tiny!
            self.assertLessEqual(visited[0], cap + 2)

            # Symlink-safe cache stripping (commit b9ce5f0)
            outside = root / "outside-secret"
            outside.mkdir()
            secret = outside / "precious.txt"
            secret.write_text("keep-me", encoding="utf-8")
            sym = target / cache_dir_name
            if sym.exists():
                import shutil
                shutil.rmtree(sym)
            sym.symlink_to(outside)
            self.assertTrue(CT._is_known_cache_relpath(f"{cache_dir_name}/"))
            with patch.object(CT._WR, "unsaved_reason", return_value=None):
                ok = CT._strip_known_cache_paths(str(target), [f"{cache_dir_name}/"])
            self.assertTrue(ok)
            self.assertFalse(sym.exists() or sym.is_symlink())
            # Outside symlink target MUST STILL EXIST untouched!
            self.assertTrue(secret.is_file())
            self.assertEqual(secret.read_text(encoding="utf-8"), "keep-me")

    @pbt.bug_property(
        commits=["b9ce5f0"],
        bug_ids=["B-CT-02"],
        subsystem="clean-tmp",
        summary="inspect_orphan_temp_dirs only reclaims expired idle .node-modules-* non-git dirs and never touches active panes, git dirs, or fresh dirs",
    )
    @pbt.forall(
        pbt.integers(1, 30),
        pbt.booleans(),
        pbt.booleans(),
        examples=50,
    )
    def test_orphan_node_modules_reclaim_safety_guards(
        self,
        age_days: int,
        has_git_marker: bool,
        used_by_pane: bool,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-orph-") as td:
            wt_root = Path(td) / "worktrees"
            repo_dir = wt_root / "proj"
            orphan = repo_dir / ".node-modules-old-123"
            orphan.mkdir(parents=True)
            if has_git_marker:
                (orphan / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
            now = 2_000_000_000.0
            mtime = now - age_days * 86400.0
            os.utime(orphan, (mtime, mtime))
            panes = [{"cwd": str(orphan)}] if used_by_pane else []
            with patch.object(CT._WR, "worktree_root", return_value=wt_root):
                eligible, skipped = CT.inspect_orphan_temp_dirs(days=10, now=now, panes=panes)
            should_reclaim = (not has_git_marker) and (not used_by_pane) and (age_days > 10)
            self.assertEqual(orphan in eligible, should_reclaim)


class TestStopTestServicesProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["ccc41ae", "a28f0ef", "0f9d986"],
        bug_ids=["B-STS-01"],
        subsystem="stop-test-services",
        summary="is_agent_process protects all coding agents (incl. agy/droid & wrapped launchers) and ancestors() protects entire caller chain safely even with PID cycles",
    )
    @pbt.forall(
        pbt.sampled_from(["agy", "antigravity", "antigravity-cli", "droid", "claude", "codex", "omp", "herdr"]),
        pbt.sampled_from(["", "env FOO=1 ", "node --max-old-space-size=4096 ", "/usr/bin/env -S bun "]),
        pbt.lists(pbt.integers(10, 500), min_size=2, max_size=8, unique_by=lambda x: x),
        pbt.booleans(),
        examples=80,
    )
    def test_agent_whitelist_and_cycle_safe_ancestor_protection(
        self,
        agent_bin: str,
        launcher_prefix: str,
        pids: List[int],
        inject_cycle: bool,
    ) -> None:
        # 1. Agent process (bare or launcher-wrapped) MUST ALWAYS be protected
        cmd = f"{launcher_prefix}/opt/bin/{agent_bin} --serve"
        proc_name = launcher_prefix.split()[0].rsplit("/", 1)[-1] if launcher_prefix.strip() else agent_bin
        table: Dict[int, Tuple[int, str, str]] = {
            pids[0]: (1, proc_name, cmd),
            pids[1]: (1, "vite", "node /repo/node_modules/.bin/vite --port 5173"),
        }
        self.assertTrue(STS.is_agent_process(pids[0], table))
        self.assertFalse(STS.is_agent_process(pids[1], table))

        # 2. Ancestors chain always includes start_pid and every parent up to root, and terminates on cycles
        chain_table: Dict[int, Tuple[int, str, str]] = {}
        for i, pid in enumerate(pids):
            ppid = pids[i + 1] if i + 1 < len(pids) else (pids[0] if inject_cycle else 1)
            chain_table[pid] = (ppid, "sh", "sh")
        anc = STS.ancestors(pids[0], chain_table)
        self.assertEqual(anc, set(pids))


class TestTestAccountProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["f083ad1", "adf862d", "18a2098", "9541f86", "0f9d986"],
        bug_ids=["B-TA-01"],
        subsystem="test-account",
        summary="Account claims are mutually exclusive across concurrent schedulers, normalize quotes/backticks/issue URLs, and single-account release preserves sibling accounts while blocking foreign tasks",
    )
    @pbt.forall(
        pbt.integers(2, 5),
        pbt.integers(1, 4),
        pbt.sampled_from(["", "`", '"', "'"]),
        pbt.sampled_from(["494", "#494", "https://git.example.com/g/p/-/issues/494"]),
        examples=50,
    )
    def test_account_claim_concurrency_normalization_and_selective_release(
        self,
        n_tasks: int,
        n_accounts: int,
        quote_ch: str,
        issue_form: str,
    ) -> None:
        # normalize_issue unifies all forms to pure digits
        self.assertEqual(TA.normalize_issue(issue_form), "494")
        raw_acc = f"{quote_ch}qa{n_accounts}@example.com{quote_ch}"
        self.assertEqual(TA.normalize_account(raw_acc), f"qa{n_accounts}@example.com")

        with tempfile.TemporaryDirectory(prefix="hwf-pbt-ta-") as td:
            claims_file = Path(td) / "test-accounts.json"
            repo = Path(td) / "repo"
            repo.mkdir()
            accounts = [f"user{i}@example.com" for i in range(n_accounts)]
            with patch.object(TA, "CLAIMS_PATH", claims_file), patch("sys.stderr", new=io.StringIO()):
                def _claim(i: int) -> Any:
                    return TA.claim(str(repo), f"proj-{i}", str(i), accounts)

                outcomes = pbt.run_concurrent_tasks([lambda i=i: _claim(i) for i in range(n_tasks)])
                for _, exc in outcomes:
                    self.assertIsNone(exc)
                got = [res for res, _ in outcomes if res is not None]
                # Mutual exclusion: no account claimed by two tasks!
                self.assertEqual(len(got), len(set(got)))
                self.assertEqual(len(got), min(n_tasks, n_accounts))

                # Selective release: task 0 claims a second account if available, releases only 1, and cannot release another task's account
                if n_accounts >= 2:
                    # Reset to deterministic 2-account state
                    claims_file.unlink(missing_ok=True)
                    a1 = TA.claim(str(repo), "proj-1", "#101", [f"`{accounts[0]}`"])
                    a2 = TA.claim(str(repo), "proj-1", "https://git.example.com/g/p/-/issues/101", [accounts[1]])
                    self.assertEqual((a1, a2), (accounts[0], accounts[1]))
                    # Foreign task CANNOT release proj-1's account
                    with self.assertRaises(RuntimeError):
                        TA.release("proj-999", "999", [accounts[0]])
                    # Releasing only a1 keeps a2 held by proj-1
                    freed = TA.release("proj-1", "101", [accounts[0]])
                    self.assertEqual(freed, [accounts[0]])
                    rem = json.loads(claims_file.read_text(encoding="utf-8"))
                    self.assertNotIn(accounts[0], rem)
                    self.assertIn(accounts[1], rem)

    @pbt.found_bug(
        commits=["f083ad1", "adf862d"],
        bug_id="FOUND-BUG-03",
        description="test-account.claims_locked() crashes with AttributeError (instead of raising controlled RuntimeError) when test-accounts.json contains valid non-dict JSON such as [], null, or 123.",
    )
    @pbt.bug_property(
        commits=["f083ad1", "adf862d"],
        bug_ids=["B-TA-02"],
        subsystem="test-account",
        summary="Corrupted test-accounts.json must fail closed with RuntimeError (never raw AttributeError/TypeError)",
    )
    @pbt.forall(pbt.corrupted_json_bytes(), examples=50)
    def test_corrupt_test_accounts_file_fails_closed_cleanly(self, payload: bytes) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-tacorrupt-") as td:
            claims_file = Path(td) / "test-accounts.json"
            claims_file.write_bytes(payload)
            with patch.object(TA, "CLAIMS_PATH", claims_file), patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(RuntimeError):
                    with TA.claims_locked():
                        pass


class TestTestEvidenceProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["629ef2e", "adf862d"],
        bug_ids=["B-TE-01"],
        subsystem="test-evidence",
        summary="Incremental manifest + dirty.tar snapshot and --restore roundtrip faithfully preserves tracked edits, untracked files, deletions, and symlinks",
    )
    @pbt.forall(
        pbt.identifier(min_size=2, max_size=10),
        pbt.unicode_text(min_size=1, max_size=40).filter(lambda s: "\x00" not in s),
        pbt.booleans(),
        pbt.booleans(),
        examples=50,
    )
    def test_incremental_snapshot_and_restore_roundtrip(
        self,
        untracked_name: str,
        content: str,
        delete_readme: bool,
        add_symlink: bool,
    ) -> None:
        if not hasattr(self, "_te_tpl"):
            self._te_tpl = L.TemplateGitRepo(branch="main")
            self.addCleanup(self._te_tpl.cleanup)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-te-") as td:
            root = Path(td)
            repo = self._te_tpl.copy_to(root / "repo")
            # Apply random working-tree mutations
            if delete_readme:
                (repo / "README.md").unlink()
            else:
                (repo / "README.md").write_text(content, encoding="utf-8")
            uf = repo / f"{untracked_name}.txt"
            uf.write_text(content, encoding="utf-8")
            if add_symlink:
                (repo / "link_to_uf").symlink_to(uf.name)

            manifest = TE.scan_manifest(repo)
            head = TE.git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
            dirty = TE.dirty_files(repo, manifest)
            ev_dir = root / "evidence"
            ev_dir.mkdir()
            TE.write_dirty_tar(repo, ev_dir / "dirty.tar", dirty)
            (ev_dir / "source.json").write_text(json.dumps(manifest), encoding="utf-8")
            (ev_dir / "run.json").write_text(
                json.dumps({"repo": str(repo), "head": head, "source_sha256": TE.manifest_digest(manifest)}),
                encoding="utf-8",
            )

            restored = root / "restored"
            TE.restore_snapshot(ev_dir, restored, repo_override=repo)
            # Every mutation MUST match identically in restored tree
            if delete_readme:
                self.assertFalse((restored / "README.md").exists())
            else:
                self.assertEqual((restored / "README.md").read_text(encoding="utf-8"), content)
            self.assertEqual((restored / f"{untracked_name}.txt").read_text(encoding="utf-8"), content)
            if add_symlink:
                self.assertTrue((restored / "link_to_uf").is_symlink())
                self.assertEqual(os.readlink(restored / "link_to_uf"), uf.name)


if __name__ == "__main__":
    unittest.main()
