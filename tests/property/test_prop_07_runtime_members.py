"""Property-based tests for Subsystem 7: runtime & member lifecycle scripts.

Covers herdr_runtime, member-start, member-wait, member-settle, member-release,
reset-session, start-scheduler.

Historical bug commits covered:
  b3a906f, 5bc720a, b98b40d, 5532305, 2478d14, 1a693c0, e27ddab, adf862d,
  0a04ffe, eea89a3, c2a8bb7, b18b4a1, 83e5d34, 9541f86, 1d811de, 92329a9,
  3803250, 0f9d986, 71ecc27, 303c948, 140c170, 6fd9814, e371815, 2ce4a8c,
  d6a3e83, 30f2051, 1963efb, fc043d4, c30aef4, 9511a41, fa4a591.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _loader as L
import pbt

HR = L.load_script("herdr_runtime.py", "herdr_runtime")
MS = L.load_script("member-start.py", "member_start")
MW = L.load_script("member-wait.py", "member_wait")
MSE = L.load_script("member-settle.py", "member_settle")
MR = L.load_script("member-release.py", "member_release")
RS = L.load_script("reset-session.py", "reset_session")
SS = L.load_script("start-scheduler.py", "start_scheduler")


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(data)) + data


class TestHerdrRuntimeProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["1963efb", "d6a3e83"],
        bug_ids=["B-HR-01"],
        subsystem="herdr_runtime",
        summary="wait_until_ready grants blocked_grace_s for transient OAuth blocked states, resets grace when leaving blocked, and raises when continuous blocked exceeds grace or deadline",
    )
    @pbt.forall(
        pbt.lists(
            pbt.sampled_from(["starting", "blocked", "working", "idle"]),
            min_size=2,
            max_size=14,
        ),
        pbt.integers(1, 5),
        examples=80,
    )
    def test_wait_until_ready_blocked_grace_state_machine(
        self,
        seq: List[str],
        grace_ticks: int,
    ) -> None:
        # Reference model: each poll tick advances clock by 1.0s; poll_s=0 (mocked sleep)
        now = [0.0]
        idx = [0]
        seq_local = list(seq)

        def fake_get(target: str, **kw: Any) -> Dict[str, Any]:
            i = min(idx[0], len(seq_local) - 1)
            idx[0] += 1
            return {"pane_id": target, "alive": True, "agent_status": seq_local[i]}

        def fake_sleep(dt: float) -> None:
            now[0] += 1.0

        # Simulate expected outcome from the exact specification of blocked_grace_s
        timeout_s = float(len(seq_local) + 2)
        grace_s = float(grace_ticks)
        sim_now = 0.0
        blocked_since: Optional[float] = None
        expect_ok = False
        for step_i in range(len(seq_local) + 5):
            st = seq_local[min(step_i, len(seq_local) - 1)]
            if st in ("idle", "done"):
                expect_ok = True
                break
            if st == "blocked":
                if blocked_since is None:
                    blocked_since = sim_now
                elif sim_now - blocked_since >= grace_s:
                    expect_ok = False
                    break
            else:
                blocked_since = None
            if sim_now >= timeout_s:
                expect_ok = False
                break
            sim_now += 1.0

        with patch.object(HR, "get_terminal", side_effect=fake_get), patch.object(
            HR, "read_screen", return_value="Signing in..."
        ), patch("time.monotonic", side_effect=lambda: now[0]), patch("time.sleep", side_effect=fake_sleep):
            if expect_ok:
                info = HR.wait_until_ready("t1", timeout_s=timeout_s, poll_s=1.0, blocked_grace_s=grace_s)
                self.assertIn(info["agent_status"], ("idle", "done"))
            else:
                with self.assertRaises(HR.HerdrRuntimeError):
                    HR.wait_until_ready("t1", timeout_s=timeout_s, poll_s=1.0, blocked_grace_s=grace_s)

    @pbt.bug_property(
        commits=["fc043d4", "d6a3e83"],
        bug_ids=["B-HR-02"],
        subsystem="herdr_runtime",
        summary="start_terminal declares terminal_env through terminal.run RPC, respects no_parent precedence, and maps RPC errors cleanly",
    )
    @pbt.forall(
        pbt.dicts(pbt.identifier(min_size=2, max_size=10), pbt.identifier(min_size=1, max_size=8), min_size=0, max_size=4),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_start_terminal_rpc_env_and_parent_precedence(
        self,
        term_env: Dict[str, str],
        has_parent: bool,
        no_parent: bool,
    ) -> None:
        captured: List[Tuple[str, Dict[str, Any]]] = []

        def fake_rpc(method: str, params: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
            captured.append((method, dict(params)))
            return {"terminal": {"id": "term-9", "name": "demo", "alive": True}}

        with patch.object(HR, "hc_rpc", side_effect=fake_rpc):
            HR.start_terminal(
                argv=["agy", "--effort", "medium"],
                cwd="/tmp/repo",
                name="demo",
                parent="p-sched" if has_parent else None,
                no_parent=no_parent,
                terminal_env=term_env if term_env else None,
            )
        self.assertEqual(len(captured), 1)
        method, params = captured[0]
        self.assertEqual(method, "terminal.run")
        if term_env:
            self.assertEqual(params.get("env"), term_env)
        else:
            self.assertNotIn("env", params)
        # no_parent MUST win over parent!
        if no_parent or not has_parent:
            self.assertNotIn("parent", params)
        else:
            self.assertEqual(params.get("parent"), "p-sched")


class TestMemberStartAndSchedulerLaunchProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["b98b40d", "5532305", "2478d14", "eea89a3", "0a04ffe", "83e5d34", "1d811de", "fa4a591"],
        bug_ids=["B-MS-01"],
        subsystem="member-start",
        summary="Role matching never confuses prefix roles (dev vs dev-fe); idle reuse rejects other issues and legacy delivery-* names; agy launch args always inject trustedWorkspaces & queuedMessages=send-immediately",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.integers(1000, 1999),
        pbt.sampled_from(["dev", "dev-fe", "dev-be", "arch", "arch-lite", "code-review", "test"]),
        examples=60,
    )
    def test_role_exact_matching_same_issue_reuse_and_agy_settings_injection(
        self,
        iid_a: int,
        iid_b: int,
        profile: str,
    ) -> None:
        # 1. Exact role matching: dev MUST NOT match dev-fe/dev-be, arch MUST NOT match arch-lite!
        agent_exact = {"name": f"i{iid_a}-{profile}", "labels": {"hwf.role": profile}}
        self.assertTrue(MS.is_role(agent_exact, profile))
        if profile == "dev":
            self.assertFalse(MS.is_role({"name": f"i{iid_a}-dev-fe"}, "dev"))
            self.assertFalse(MS.is_role({"name": f"i{iid_a}-dev-be"}, "dev"))
        if profile == "arch":
            self.assertFalse(MS.is_role({"name": f"i{iid_a}-arch-lite"}, "arch"))

        # 2. Same-issue isolation: members of iid_b or legacy delivery-* are NEVER eligible for iid_a!
        m_same = {"name": f"i{iid_a}-{profile}", "pane_id": "p1", "agent_status": "idle", "cwd": "/repo/a"}
        m_other = {"name": f"i{iid_b}-{profile}", "pane_id": "p2", "agent_status": "idle", "cwd": "/repo/a"}
        m_legacy = {"name": f"delivery-{profile}-w1", "pane_id": "p3", "agent_status": "idle", "cwd": "/repo/a"}
        elig = MS.eligible_idle([m_other, m_legacy, m_same], exclude=[], tag=f"i{iid_a}", cwd="/repo/a")
        self.assertEqual([m["pane_id"] for m in elig], ["p1"])

        # 3. agy prepare_launch_args injects --settings with trustedWorkspaces AND queuedMessages=send-immediately (commits 1d811de, fa4a591)
        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-agy-") as td:
            wt = Path(td) / "wt"
            wt.mkdir()
            args = MS.prepare_launch_args("agy", ["--model", "gemini-4-neon-xhigh"], str(wt), repo=Path(td))
            self.assertIn("--settings", args)
            raw_settings = args[args.index("--settings") + 1]
            data = json.loads(raw_settings)
            self.assertEqual(data.get("queuedMessages"), "send-immediately")
            trusted = data.get("trustedWorkspaces") or []
            self.assertTrue(any(os.path.realpath(str(wt)) == os.path.realpath(p) for p in trusted))

        # 4. pane_label preserves issue number so exited shells remain identifiable (commit 83e5d34)
        lbl = MS.pane_label(profile, ["--model", "m1"], "task-1", issue=f"#{iid_a}")
        self.assertIn(str(iid_a), lbl)
        self.assertTrue(lbl.startswith(f"{profile}-"))

    @pbt.bug_property(
        commits=["e371815", "fc043d4"],
        bug_ids=["B-SS-01"],
        subsystem="start-scheduler",
        summary="start-scheduler claims newly started pane immediately and rolls back the claim if readiness/prompt fails",
    )
    @pbt.forall(pbt.booleans(), examples=50)
    def test_start_scheduler_claim_and_rollback_on_failure(self, fail_ready: bool) -> None:
        with L.isolated_state_env() as state_dir, tempfile.TemporaryDirectory(prefix="hwf-pbt-ss-") as td:
            repo = Path(td)
            fake_term = {"id": "term-new", "address": "term-new", "pane_id": "term-new", "name": "delivery-scheduler-1"}
            claims_file = state_dir / "scheduler-claims.json"
            with patch.object(SS, "resolve_scheduler_launch", return_value=("agy", ["agy"])), patch.object(
                SS.HR, "list_agents", return_value=[]
            ), patch.object(
                SS.HR, "find_space_for_scheduler", return_value="space-1"
            ), patch.object(
                SS.HR, "start_terminal", return_value=fake_term
            ), patch.object(
                SS.HR, "rename_tab", return_value=None
            ), patch.object(
                SS.HR,
                "wait_until_ready",
                side_effect=HR.HerdrRuntimeError("boot failed") if fail_ready else (lambda *a, **kw: fake_term),
            ), patch.object(
                SS.HR, "close_terminal", return_value=None
            ), patch.object(
                SS.HR, "send_text", return_value=None
            ):
                if fail_ready:
                    with self.assertRaises(HR.HerdrRuntimeError):
                        SS.start(str(repo), "", "", "hello")
                    # Claim MUST be rolled back on launch failure!
                    data = json.loads(claims_file.read_text(encoding="utf-8")) if claims_file.exists() else {}
                    self.assertNotIn("term-new", data)
                else:
                    name = SS.start(str(repo), "", "", "hello")
                    self.assertTrue(name.startswith("delivery-scheduler-"))
                    data = json.loads(claims_file.read_text(encoding="utf-8"))
                    self.assertIn("term-new", data)


class TestMemberSettleWaitReleaseResetProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["b3a906f", "5bc720a", "1a693c0", "1d811de", "3803250", "0f9d986", "303c948", "140c170", "6fd9814"],
        bug_ids=["B-MSE-01"],
        subsystem="member-settle",
        summary="member-settle skips Stop Hook [记忆检查] tail across JSONL & agy WAL SQLite, takes max(.db, -wal) mtime, recognizes Codex scrollback, and backfills empty role-ledger sessions without clobbering",
    )
    @pbt.forall(
        pbt.unicode_text(min_size=4, max_size=30).filter(lambda s: "\n" not in s and "[记忆检查]" not in s and bool(s.strip())),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_settle_skips_memory_check_reads_wal_and_backfills_ledger(
        self,
        main_report: str,
        append_memory_check: bool,
        existing_session_set: bool,
    ) -> None:
        # 1. JSONL + memory-check skip (commit 0f9d986)
        msgs = [
            ("user", "请完成代码评审"),
            ("assistant", f"## 评审结论\n{main_report}"),
        ]
        if append_memory_check:
            msgs.append(("user", "[记忆检查] 本轮是否踩坑需要记入共用记忆库？"))
            msgs.append(("assistant", "无需新增记忆。"))
        picked = MSE._pick_main_assistant_reply(msgs)
        self.assertEqual(picked, f"## 评审结论\n{main_report}")

        # 2. agy SQLite WAL mode + protobuf step_type=14/15 extraction (commits 1d811de, 3803250, 0f9d986, 6fd9814)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-wal-") as td:
            db_path = Path(td) / "conv.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
            p_main = _pb_bytes(20, _pb_bytes(1, f"## 架构结论\n{main_report}".encode("utf-8")))
            conn.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (1, 15, ?)", (p_main,))
            if append_memory_check:
                p_mem_u = _pb_bytes(1, "[记忆检查] 核对记忆".encode("utf-8"))
                p_mem_a = _pb_bytes(20, _pb_bytes(1, "无需记录记忆".encode("utf-8")))
                conn.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (2, 14, ?)", (p_mem_u,))
                conn.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (3, 15, ?)", (p_mem_a,))
            conn.commit()
            try:
                got = MSE.last_agy_reply(str(db_path))
                self.assertEqual(got, f"## 架构结论\n{main_report}")
            finally:
                conn.close()

        # 3. Codex scrollback indicator detection (commit 140c170)
        self.assertTrue(MSE.screen_is_scrolled_back("some output\n  ↓ Back to bottom · esc  \n"))
        self.assertTrue(MSE.screen_is_scrolled_back("some output\n  New activity · enter/esc latest  \n"))
        self.assertFalse(MSE.screen_is_scrolled_back("normal bottom screen\n> "))

        # 4. backfill_role_ledger_session fills empty session only, never overwrites existing session (commit 303c948)
        with L.isolated_state_env() as state_dir:
            ledger = state_dir / "role-ledger.jsonl"
            orig_sess = "sess-existing" if existing_session_set else ""
            ledger.write_text(
                json.dumps({"pane_id": "p-dev-1", "profile": "dev", "session": orig_sess}) + "\n",
                encoding="utf-8",
            )
            MSE.backfill_role_ledger_session("p-dev-1", "sess-new-999")
            row = json.loads(ledger.read_text(encoding="utf-8").strip())
            self.assertEqual(row["session"], orig_sess if existing_session_set else "sess-new-999")

    @pbt.bug_property(
        commits=["e27ddab", "adf862d", "c30aef4", "303c948"],
        bug_ids=["B-MW-01"],
        subsystem="member-wait",
        summary="member-wait dwell timer accumulates across identical screen digests, resets on screen change, and holds waiting when agy background tray command is still running",
    )
    @pbt.forall(
        pbt.lists(pbt.sampled_from(["d1", "d2", "d3"]), min_size=2, max_size=12),
        pbt.integers(10, 120),
        examples=60,
    )
    def test_member_wait_dwell_timer_monotonicity_and_reset(
        self,
        digests: List[str],
        dt: int,
    ) -> None:
        with L.isolated_state_env() as state_dir, patch.object(MW, "STATE_DIR", state_dir / "member-wait"):
            now = 1_796_000_000.0
            prev_digest: Optional[str] = None
            since = now
            for d in digests:
                got_since, rec = MW.remember("pane-wait-1", d, now)
                elapsed = now - got_since
                self.assertEqual(rec.get("digest"), d)
                if d == prev_digest:
                    self.assertAlmostEqual(elapsed, now - since, places=3)
                else:
                    self.assertAlmostEqual(elapsed, 0.0, places=3)
                    since = now
                    prev_digest = d
                now += float(dt)

    @pbt.found_bug(
        commits=["e27ddab", "adf862d"],
        bug_id="FOUND-BUG-05",
        description="scripts/member-wait.py:122-126 catches ValueError on json.loads() but does not check isinstance(saved, dict), crashing with AttributeError when state file contains valid non-dict JSON like [] or null",
    )
    @pbt.bug_property(
        commits=["e27ddab", "adf862d"],
        bug_ids=["B-MW-02"],
        subsystem="member-wait",
        summary="member-wait remember() must recover cleanly from any corrupted JSON state file (including valid non-dict JSON like []/null/123)",
    )
    @pbt.forall(pbt.corrupted_json_bytes(), examples=60)
    def test_member_wait_corrupt_state_file_recovers_cleanly(self, raw_bytes: bytes) -> None:
        with L.isolated_state_env() as state_dir, patch.object(MW, "STATE_DIR", state_dir / "member-wait"):
            sf = MW.state_file("pane-corrupt-1")
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_bytes(raw_bytes)
            got_since, rec = MW.remember("pane-corrupt-1", "dig-ok", 1_796_000_123.0)
            self.assertAlmostEqual(got_since, 1_796_000_123.0, places=3)
            self.assertEqual(rec.get("digest"), "dig-ok")

    @pbt.bug_property(
        commits=["6fd9814", "303c948", "2ce4a8c", "71ecc27"],
        bug_ids=["B-RS-01"],
        subsystem="reset-session",
        summary="reset-session ALWAYS uses /clear for agy even when UUID agent_session is reported, and blocks reset whenever active_locks reports active work",
    )
    @pbt.forall(
        pbt.booleans(),
        pbt.booleans(),
        examples=50,
    )
    def test_reset_session_agy_clear_and_active_lock_guard(
        self,
        has_uuid_session: bool,
        has_active_lock: bool,
    ) -> None:
        sent_cmds: List[str] = []
        info = {
            "pane_id": "t-agy-1",
            "name": "delivery-scheduler-1",
            "agent": "agy",
            "agent_status": "idle",
            "agent_session": {"kind": "id", "value": "uuid-1234"} if has_uuid_session else None,
        }
        with patch.object(RS, "agent", return_value=info), patch.object(
            RS, "screen_text", return_value="> "
        ), patch.object(
            RS.AL, "blocking_reason", return_value="active dev-review-loop" if has_active_lock else None
        ), patch.object(
            RS, "_reset_agy", side_effect=lambda tgt, old_session=None: sent_cmds.append("/clear") or "new-session"
        ):
            if has_active_lock:
                with self.assertRaises(RuntimeError):
                    RS.reset("t-agy-1")
                self.assertEqual(sent_cmds, [])
            else:
                res = RS.reset("t-agy-1")
                self.assertEqual(sent_cmds, ["/clear"])
                self.assertEqual(res, "new-session")

    @pbt.bug_property(
        commits=["eea89a3", "83e5d34", "71ecc27", "303c948"],
        bug_ids=["B-MR-01"],
        subsystem="member-release",
        summary="member-release verifies scheduler ownership, exact issue/role naming, idle readiness, and never closes self or foreign/busy members; agy without session raises actionable --name guidance",
    )
    @pbt.forall(
        pbt.integers(1, 900),
        pbt.sampled_from(["dev", "review", "arch", "test", "pm"]),
        pbt.sampled_from(["idle", "done", "working", "blocked"]),
        pbt.booleans(),
        pbt.booleans(),
        examples=60,
    )
    def test_member_release_ownership_idle_and_agy_session_safety(
        self,
        iid: int,
        profile: str,
        status: str,
        same_owner: bool,
        is_agy_no_session: bool,
    ) -> None:
        MR = L.load_script("member-release.py", "prop_member_release")
        owner = "delivery-scheduler-1"
        other_owner = "delivery-scheduler-2"
        pane = f"pane-{iid}-{profile}"
        info = {
            "pane_id": pane,
            "name": f"i{iid}-{profile}",
            "agent": "agy" if is_agy_no_session else "codex",
            "agent_status": status,
            "interactive_ready": True,
            "state": "running",
            "agent_session": {} if is_agy_no_session else {"value": "sess-ok"},
            "labels": {"hwf.role": profile, "hwf.scheduler": owner if same_owner else other_owner},
        }
        registry = {
            pane: {"profile": profile, "scheduler": owner if same_owner else other_owner},
        }
        with patch.object(MR._WR, "get_terminal", return_value=info), patch.object(
            MR.HR, "discover_session", return_value=None
        ):
            # Case 1: explicit --session verification
            if not same_owner:
                with self.assertRaises(ValueError):
                    MR._verified_member_for_issue(owner, iid, pane, registry, expected_session="sess-ok")
            elif is_agy_no_session:
                with self.assertRaises(ValueError) as ctx:
                    MR._verified_member_for_issue(owner, iid, pane, registry, expected_session="sess-ok")
                self.assertIn("--name", str(ctx.exception))
            elif status not in ("idle", "done"):
                with self.assertRaises(ValueError):
                    MR._verified_member_for_issue(owner, iid, pane, registry, expected_session="sess-ok")
            else:
                got = MR._verified_member_for_issue(owner, iid, pane, registry, expected_session="sess-ok")
                self.assertEqual(got["pane_id"], pane)

            # Case 2: --name mode (expected_session=None) allows agy without session iff same_owner & idle/done
            if same_owner and status in ("idle", "done"):
                got2 = MR._verified_member_for_issue(owner, iid, pane, registry, expected_session=None)
                self.assertEqual(got2["pane_id"], pane)
            else:
                with self.assertRaises(ValueError):
                    MR._verified_member_for_issue(owner, iid, pane, registry, expected_session=None)


if __name__ == "__main__":
    unittest.main()
