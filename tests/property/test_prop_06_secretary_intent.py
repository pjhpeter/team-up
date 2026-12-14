"""Property-based tests for Subsystem 6: secretary.py & task_intent.py.

Covers historical bug commits:
  228a832, bd3b19d, 9d824cf, 4ec8531, 3611c01, 69f06b5, 9e13456, 0760e63,
  e90c7ff, 673b36f, c7c096e, fe2d8f0, fe571c8, df6af25, a2495f7, a2da669,
  22cca00, ef35965, 878fde7, c2a8bb7, b18b4a1, 3162479, 502d77b, 362eb49,
  7c2a86f, ae5e83d, da961b6, a4cf212, cb843a7, 1176dfc, 5f83e4a, e44f02c,
  bb1494f, b0e46f9, 2ce4a8c, bd32478.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _loader as L
import pbt

FB = L.load_script("feishu-bridge.py", "feishu_bridge")
SEC = L.load_script("secretary.py", "secretary")
TI = L.load_script("task_intent.py", "task_intent")


def _make_secretary(
    home: Path,
    *,
    state: Optional[Dict[str, Any]] = None,
    now_val: float = 1_796_000_000.0,
) -> Tuple[Any, Any]:
    cfg: Dict[str, Any] = {
        "gitlab_host": "git.example.com",
        "default_project": "frontend/web-v1",
        "agent_account": "pjhagent",
        "bot_open_id": "ou_bot",
        "users": {"ou_me": "pengjh"},
    }
    st = state if state is not None else {}
    bridge = FB.Bridge(
        cfg,
        st,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "{}", ""),
        user_token="tok",
        now=lambda: now_val,
        media_dir=home / "media",
        persist=lambda: None,
    )
    sec = SEC.Secretary(bridge, home=home)
    return bridge, sec


class TestTaskIntentValidationProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["673b36f", "c7c096e", "fe2d8f0", "fe571c8", "df6af25", "a2da669", "22cca00", "ef35965", "cb843a7", "b0e46f9", "bd32478"],
        bug_ids=["B-TI-01"],
        subsystem="task_intent",
        summary="validate_intent rejects ungrounded issue IDs, missing evidence, non-analyze patrol ops, ambiguous cross-project bare IDs, and partial invalid batches",
    )
    @pbt.forall(
        pbt.integers(10, 500),
        pbt.integers(501, 999),
        pbt.sampled_from(["analyze", "deliver", "debug"]),
        pbt.sampled_from(["relay", "pause_patrol", "resume_patrol"]),
        pbt.booleans(),
        examples=100,
    )
    def test_validate_intent_soundness_and_patrol_mode_enforcement(
        self,
        known_iid: int,
        unknown_iid: int,
        mode: str,
        action: str,
        is_ambiguous: bool,
    ) -> None:
        candidates = [{"iid": known_iid, "title": "登录弹窗修复", "project": "frontend/web-v1"}]
        text = f"帮我把 #{known_iid} 停一下"
        decision = {
            "action": action,
            "issue": known_iid,
            "mode": mode,
            "reply": "",
            "reference": "explicit",
            "evidence": f"#{known_iid}",
        }
        res = TI.validate_intent(
            decision,
            text,
            candidates,
            linked_issue=None,
            recent=[],
            ambiguous_issues={known_iid} if is_ambiguous else set(),
        )
        # Patrol ops MUST reject mode != analyze (commit cb843a7); ambiguous bare ref MUST be rejected!
        should_accept = (not is_ambiguous) and (action == "relay" or mode == "analyze")
        self.assertEqual(res is not None, should_accept)

        # Ungrounded issue ID (not in candidates or linked_issue) MUST ALWAYS be rejected!
        bad_target = dict(decision, issue=unknown_iid, evidence=f"#{unknown_iid}")
        self.assertIsNone(
            TI.validate_intent(bad_target, f"处理 #{unknown_iid}", candidates, linked_issue=None, recent=[])
        )

        # Evidence not present in user text MUST ALWAYS be rejected!
        bad_ev = dict(decision, evidence="编造的证据")
        self.assertIsNone(TI.validate_intent(bad_ev, text, candidates, linked_issue=None, recent=[]))

        # Batch with even ONE invalid item MUST be rejected atomically (no silent drop, commit fe571c8)
        batch = {
            "action": "batch",
            "actions": [
                {**decision, "action": "relay", "mode": "analyze", "text": text},
                {**decision, "action": "relay", "mode": "analyze", "issue": unknown_iid, "text": text},
            ],
        }
        self.assertIsNone(TI.validate_intent(batch, text, candidates, linked_issue=None, recent=[]))

    @pbt.bug_property(
        commits=["c7c096e", "c2a8bb7", "bd32478"],
        bug_ids=["B-TI-02"],
        subsystem="task_intent",
        summary="build_verified_relay_intent never mistakes bare quantities (e.g. '484个样本') for issue numbers while accepting #N, URLs, and group/repo#N",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.sampled_from(["个", "条", "次", "秒", "分钟", "小时", "天", "px", "ms", "mb", "%"]),
        pbt.booleans(),
        examples=80,
    )
    def test_quantity_not_mistaken_for_issue_number(
        self,
        num: int,
        unit: str,
        with_hash: bool,
    ) -> None:
        candidates = [{"iid": num, "title": "测试任务", "project": "frontend/web-v1"}]
        if with_hash:
            sep = " " if unit.isascii() else ""
            text = f"这里有 #{num}{sep}{unit} 样本要查一下"
        else:
            text = f"这里有 {num}{unit} 样本要查一下"
        res = TI.build_verified_relay_intent(text, num, "analyze", candidates, linked_issue=None, recent=[])
        if with_hash:
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["issue"], num)
        else:
            # Bare quantity without '#' MUST NOT be treated as explicit issue ref!
            self.assertIsNone(res)

    @pbt.bug_property(
        commits=["bd32478", "cb843a7"],
        bug_ids=["B-TI-03"],
        subsystem="task_intent",
        summary="Awaiting reference accepts single awaiting issue only and rejects ambiguous multi-awaiting issues",
    )
    @pbt.forall(
        pbt.integers(10, 400),
        pbt.integers(401, 800),
        pbt.sampled_from(["同意", "允许", "好的"]),
        pbt.booleans(),
        examples=60,
    )
    def test_single_awaiting_issue_reference_disambiguation(
        self,
        iid_a: int,
        iid_b: int,
        reply_word: str,
        multiple_awaiting: bool,
    ) -> None:
        candidates = [
            {"iid": iid_a, "title": "任务A", "project": "frontend/web-v1"},
            {"iid": iid_b, "title": "任务B", "project": "frontend/web-v1"},
        ]
        decision = {
            "action": "relay",
            "issue": iid_a,
            "mode": "analyze",
            "reply": "",
            "reference": "awaiting",
            "evidence": reply_word,
        }
        awaiting = {iid_a, iid_b} if multiple_awaiting else {iid_a}
        got = TI.validate_intent(decision, reply_word, candidates, linked_issue=None, recent=[], awaiting_issues=awaiting)
        self.assertEqual(got is not None, not multiple_awaiting)


class TestSecretaryCoreProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["4ec8531", "3611c01", "878fde7", "69f06b5"],
        bug_ids=["B-SEC-01"],
        subsystem="secretary",
        summary="strip_kind_tag removes hidden markers; quiet mode forwards todo/risk/answer/delivery-done & substantive '已收到...' replies while filtering step-done/record/command acks; canon merges issues & work_items",
    )
    @pbt.forall(
        pbt.gitlab_issue_urls(include_work_items=True, include_anchors=True),
        pbt.sampled_from(["todo", "risk", "answer", "delivery-done", "step-done", "record", "stage"]),
        pbt.booleans(),
        examples=80,
    )
    def test_canon_merge_kind_tag_stripping_and_dnd_forwarding_rules(
        self,
        url_case: Dict[str, Any],
        kind: str,
        verbose: bool,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-sec-") as td:
            home = Path(td)
            _, sec = _make_secretary(home)

            # 1. canon unifies issues/work_items & strips anchors (commit 4ec8531)
            url_with_dash = f"https://{url_case['host']}/{url_case['project']}/-/{url_case['form']}/{url_case['iid']}{url_case['anchor']}"
            self.assertEqual(SEC.canon(url_with_dash), url_case["canonical"])

            # 2. strip_kind_tag extracts kind & removes HTML comment cleanly (commit 878fde7)
            raw_body = f"结论正文\n<!-- hwf-kind:{kind} -->"
            clean, extracted = SEC.strip_kind_tag(raw_body)
            self.assertEqual(extracted, kind)
            self.assertEqual(clean, "结论正文")

            # 3. should_forward respects quiet vs verbose mode AND never drops substantive "已收到..." replies (commits 3611c01, 878fde7)
            note = {"id": 100, "system": False, "author": {"username": "pjhagent"}, "body": raw_body}
            fwd = sec.should_forward(note, verbose=verbose)
            user_visible = kind in ("todo", "risk", "answer", "delivery-done")
            self.assertEqual(fwd, True if verbose else user_visible)

            # Substantive reply starting with 已收到 MUST be forwarded!
            substantive = {
                "id": 101,
                "system": False,
                "author": {"username": "pjhagent"},
                "body": "已收到你的说明，我核对了接口，方案如下：...",
            }
            self.assertTrue(sec.should_forward(substantive, verbose=False))

            # Exact inbox receipt MUST be filtered in quiet mode!
            receipt = {
                "id": 102,
                "system": False,
                "author": {"username": "pjhagent"},
                "body": "已收到，已转交目标 issue #42 的消息，等待调度者回复。",
            }
            self.assertFalse(sec.should_forward(receipt, verbose=False))

    @pbt.bug_property(
        commits=["a2495f7", "9d824cf", "a4cf212", "e44f02c"],
        bug_ids=["B-SEC-02"],
        subsystem="secretary",
        summary="Secretary.track() NEVER overwrites existing last_note watermark; missing last_note recovers without KeyError; failed sends stay in held and retry next flush",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.integers(100, 5000),
        pbt.integers(1, 5),
        examples=60,
    )
    def test_track_preserves_watermark_and_held_retries_on_send_failure(
        self,
        iid: int,
        initial_note_id: int,
        extra_notes: int,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-trk-") as td:
            home = Path(td)
            _, sec = _make_secretary(home)
            url = f"https://git.example.com/frontend/web-v1/-/issues/{iid}"
            issue_meta = {"project": "frontend/web-v1", "iid": iid, "title": "测试任务"}
            rec1 = sec.track(url, issue_meta, last_note=initial_note_id)
            self.assertEqual(rec1["last_note"], initial_note_id)

            # Calling track() again WITHOUT last_note or with raw issue dict MUST NOT clobber last_note!
            rec2 = sec.track(url, {"project": "frontend/web-v1", "iid": iid, "title": "新标题"})
            self.assertEqual(rec2["last_note"], initial_note_id)

            # Missing last_note (legacy/corrupted record) MUST NOT raise KeyError in fresh_entries!
            sec.state["issues"][url] = {"project": "frontend/web-v1", "iid": iid, "title": "缺水位"}
            notes = [
                {"id": initial_note_id + i, "system": False, "author": {"username": "pjhagent"}, "body": f"答复 {i}\n<!-- hwf-kind:answer -->"}
                for i in range(1, extra_notes + 1)
            ]
            # Must not raise KeyError('last_note')
            entries = sec.fresh_entries(url, sec.state["issues"][url], notes, forward=True)
            self.assertIsInstance(entries, list)
            self.assertIn("last_note", sec.state["issues"][url])

            # Failed send retains entries in held and delivers on subsequent flush without data loss
            fail_once = [True]
            sent_msgs: List[str] = []

            def flaky_say(md: str, key: Any = None) -> str:
                if fail_once[0]:
                    fail_once[0] = False
                    raise FB.BridgeError("feishu send timeout")
                sent_msgs.append(md)
                return "om_sent"

            sec.say = flaky_say
            pending = [{"id": initial_note_id + 1, "who": "Agent", "body": "重要结果"}]
            with patch.object(sec, "_log", return_value=None):
                with self.assertRaises(FB.BridgeError):
                    sec.flush(url, issue_meta, pending)
                # First flush failed -> MUST be retained in held!
                self.assertEqual(len(sec.state["held"].get(url, [])), 1)
                self.assertEqual(sent_msgs, [])
                # Second flush with held entries succeeds -> held drained & delivered!
                sec.flush(url, issue_meta, list(sec.state["held"][url]))
                self.assertNotIn(url, sec.state["held"])
                self.assertEqual(len(sent_msgs), 1)

    @pbt.bug_property(
        commits=["cb843a7", "da961b6", "b0e46f9", "502d77b", "bd32478"],
        bug_ids=["B-SEC-03"],
        subsystem="secretary",
        summary="Patrol pause/resume & quiet hours (23:00-09:00) invariants; auto-resume triggers on substantive text only (never /status or /免打扰); _is_candidate_closed trusts closed_origins over stale opened cache",
    )
    @pbt.forall(
        pbt.integers(0, 23),
        pbt.integers(10, 999),
        pbt.sampled_from(["/status", "/免打扰", "/详尽", "帮我看下这个问题", "继续推进"]),
        examples=80,
    )
    def test_quiet_hours_patrol_pause_and_closed_origin_cache_override(
        self,
        hour: int,
        iid: int,
        user_text: str,
    ) -> None:
        # 1. Quiet hours strictly 23:00 <= local hour or local hour < 09:00 (commit da961b6)
        dt = datetime(2026, 12, 10, hour, 30, 0)
        self.assertEqual(SEC.Secretary.is_patrol_quiet_hours(dt.timestamp()), (hour >= 23 or hour < 9))

        with tempfile.TemporaryDirectory(prefix="hwf-pbt-pat-") as td:
            home = Path(td)
            _, sec = _make_secretary(home)
            url = f"https://git.example.com/frontend/web-v1/-/issues/{iid}"

            # 2. Pause / auto-resume patrol semantics (commit cb843a7)
            with patch.object(sec, "_log", return_value=None):
                sec.pause_patrol(url)
                self.assertTrue(sec.is_patrol_paused(url))
                is_cmd = user_text in ("/status", "/免打扰", "/详尽")
                self.assertEqual(SEC.Secretary.should_auto_resume_text(user_text), not is_cmd)
                resumed = sec.auto_resume_patrol(url, user_text)
                self.assertEqual(resumed, not is_cmd)
                self.assertEqual(sec.is_patrol_paused(url), is_cmd)

            # 3. _is_candidate_closed prioritizes closed_origins over stale state="opened" cache (commit b0e46f9)
            stale_item = {"url": url, "iid": iid, "state": "opened", "title": "旧单"}
            self.assertTrue(sec._is_candidate_closed(stale_item, closed_urls={url}, active_urls=set()))
            self.assertFalse(sec._is_candidate_closed(stale_item, closed_urls=set(), active_urls={url}))

    @pbt.bug_property(
        commits=["bb1494f", "2ce4a8c", "7c2a86f"],
        bug_ids=["B-SEC-04"],
        subsystem="secretary",
        summary="Idle stall detector exempts waiting state, active background work (active_locks/agy tray), and parent tasks waiting on active subtasks, and re-enables alerts once subtasks finish or escalate",
    )
    @pbt.forall(
        pbt.integers(2, 5),
        pbt.integers(0, 5),
        pbt.booleans(),
        pbt.booleans(),
        pbt.sampled_from(["in-progress", "进行中", "开发中"]),
        examples=60,
    )
    def test_parent_subtask_wait_and_background_work_stall_exemption(
        self,
        total_steps: int,
        done_raw: int,
        has_escalation: bool,
        has_bg_work: bool,
        index_status: str,
    ) -> None:
        done_steps = min(done_raw, total_steps)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-stall-") as td:
            home = Path(td)
            repo = home / "repo"
            task = "frontend-web-v1-500"
            url = "https://git.example.com/frontend/web-v1/-/issues/500"
            prog_path = repo / ".hwf/tmp" / task / "progress.json"
            prog_path.parent.mkdir(parents=True, exist_ok=True)
            steps = [
                {
                    "id": i,
                    "title": f"子步 {i}",
                    "child": 600 + i,
                    "state": "done" if i <= done_steps else "running",
                }
                for i in range(1, total_steps + 1)
            ]
            prog_path.write_text(
                json.dumps(
                    {
                        "issue": url,
                        "release_mode": "shared",
                        "approved_by": f"{url}#note_1",
                        "steps": steps,
                    }
                ),
                encoding="utf-8",
            )
            state_dir = home / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "split-plans.json").write_text(
                json.dumps({url: {"repo": str(repo), "task": task, "progress_file": str(prog_path)}}),
                encoding="utf-8",
            )
            inbox_state = {
                "origins": {url: {"repo": str(repo), "project": "frontend/web-v1", "iid": 500, "mode": "delivery"}},
                "split_step_failures": (
                    {f"{url}#1": {"escalated_at": 1_795_999_000.0}} if has_escalation else {}
                ),
            }
            (state_dir / "gitlab-inbox.json").write_text(json.dumps(inbox_state), encoding="utf-8")

            _, sec = _make_secretary(home, now_val=1_796_000_000.0)
            issue = {"project": "frontend/web-v1", "iid": 500, "repo": str(repo), "mode": "delivery"}
            owner = {"task": task, "pane": "p-parent", "scheduler": "delivery-scheduler-1", "status": index_status}

            wait_info = sec._parent_subtask_wait(url, issue, owner)
            # Parent is exempt ONLY when unfinished subtasks remain AND no escalated orchestration failure!
            expect_waiting_children = (done_steps < total_steps) and (not has_escalation)
            self.assertEqual(bool(wait_info and wait_info.get("waiting")), expect_waiting_children)

            # Background work (commit 2ce4a8c) and waiting parent subtasks (commit 8fafd32) exempt from idle stall!
            stale_now = 1_796_000_000.0 + 3600.0
            issue["last_activity"] = 1_796_000_000.0
            stalled, _ = sec._eval_idle_stall(
                issue,
                owner,
                status="idle",
                busy=[],
                now=stale_now,
                url=url,
                background_work="正在后台等待流水线" if has_bg_work else None,
            )
            if has_bg_work or expect_waiting_children:
                self.assertFalse(stalled)
            else:
                self.assertTrue(stalled)

    @pbt.bug_property(
        commits=["bd3b19d", "228a832"],
        bug_ids=["B-SEC-05"],
        subsystem="secretary",
        summary="Secretary replies in-place (in_thread=False) in private main window, stays in thread iff thread_id is present, and always provides Bridge.help_text so usage answers reference bot commands instead of manual GitLab issue creation",
    )
    @pbt.forall(
        pbt.booleans(),
        pbt.sampled_from(["进度", "怎么发起任务？", "怎么关联 issue？"]),
        examples=50,
    )
    def test_private_in_place_reply_and_bot_usage_help_context(
        self,
        has_thread_id: bool,
        user_text: str,
    ) -> None:
        # 1. Bridge.help_text & ## 机器人用法 context injection contract (commit bd3b19d)
        self.assertTrue(bool(getattr(FB.Bridge, "help_text", "").strip()))
        self.assertIn("需求", FB.HELP_TEXT)
        fb_src = (L.REPO_ROOT / "scripts/feishu-bridge.py").read_text(encoding="utf-8")
        self.assertIn("## 机器人用法", fb_src)

        # 2. Private chat main window => in_thread=False; threaded message => in_thread=True (commit 228a832)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-sec-th-") as td:
            bridge, sec = _make_secretary(Path(td))
            bridge.help_text = FB.Bridge.help_text
            url = "https://git.lookai.cc/frontend/web-v1/-/issues/420"
            sec.state["issues"][url] = {"project": "frontend/web-v1", "iid": 420, "title": "测试单"}
            replied_flags: List[bool] = []
            bridge.reply = lambda mid, md, key=None, in_thread=True: replied_flags.append(bool(in_thread)) or "om_r"
            bridge.note_as_user = lambda proj, iid, body: 9001
            bridge.attachments_markdown = lambda msg, proj, **kw: ""
            msg: Dict[str, Any] = {
                "message_id": "om_u1",
                "chat_id": "oc_p2p",
                "chat_type": "p2p",
                "sender_id": "ou_me",
                "sender_type": "user",
            }
            if has_thread_id:
                msg["thread_id"] = "omt_existing"
            sec.relay(url, msg, user_text)
            self.assertEqual(replied_flags, [has_thread_id])


if __name__ == "__main__":
    unittest.main()
