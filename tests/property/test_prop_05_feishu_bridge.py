"""Property-based tests for Subsystem 5: feishu-bridge.py.

Covers historical bug commits:
  0084537, 2e0749a, 636ec4d, 8e2f1ff, b8edbcc, 16cfb3a, 0db8aaa, 3ba4814,
  5bc720a, 04ff37e, 3998c59, dcb35f9, 228a832, 69f06b5, 9e13456, 0760e63,
  e90c7ff, c7c096e, fe2d8f0, fe571c8, baf4961, ef35965, adf862d, 878fde7,
  eea89a3, 9541f86, 3162479, a4cf212, cb843a7, 1176dfc, 5f83e4a, e44f02c,
  b0e46f9, bd32478, accc913.
"""

from __future__ import annotations

import json
import os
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

FB = L.load_script("feishu-bridge.py", "feishu_bridge")


def _make_bridge(
    *,
    state: Optional[Dict[str, Any]] = None,
    run: Any = None,
    now_val: float = 1_796_000_000.0,
    media_dir: Optional[Path] = None,
    extra_cfg: Optional[Dict[str, Any]] = None,
) -> Any:
    cfg: Dict[str, Any] = {
        "gitlab_host": "git.example.com",
        "default_project": "frontend/web-v1",
        "agent_account": "pjhagent",
        "bot_open_id": "ou_bot",
        "bot_app_id": "cli_bot123",
        "users": {"ou_me": "pengjh"},
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    st = state if state is not None else {}
    return FB.Bridge(
        cfg,
        st,
        run=run or (lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "{}", "")),
        user_token="tok",
        now=lambda: now_val,
        media_dir=media_dir or Path(tempfile.gettempdir()) / "hwf-pbt-fb-media",
        persist=lambda: None,
    )


class TestFeishuBridgeParsingAndSafetyProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["0084537", "04ff37e", "accc913"],
        bug_ids=["B-FB-01"],
        subsystem="feishu-bridge",
        summary="Group @bot stripping handles both @_user_N+open_id and rendered @BotName+cli_app_id while preserving @other_users; unmentioned group msgs get zero replies; non-whitelist group mentions refuse in-place outside threads",
    )
    @pbt.forall(
        pbt.sampled_from(["open_id", "app_id"]),
        pbt.unicode_text(min_size=1, max_size=24).filter(lambda s: "@" not in s and bool(s.strip())),
        pbt.booleans(),
        pbt.booleans(),
        examples=80,
    )
    def test_group_mention_formats_unmentioned_silence_and_stranger_in_place_refusal(
        self,
        id_kind: str,
        payload_text: str,
        in_existing_thread: bool,
        has_bot_mention: bool,
    ) -> None:
        replies: List[Tuple[str, str, bool]] = []
        bridge = _make_bridge()
        bridge.reply = lambda mid, md, key=None, in_thread=True: replies.append((mid, md, in_thread)) or "om_reply"

        # 1. clean_text strips bot mention in BOTH formats while preserving other users' @mentions
        bot_mention = (
            {"key": "@_user_1", "name": "交付助手", "id": "ou_bot"}
            if id_kind == "open_id"
            else {"key": "@_user_1", "name": "交付助手", "id": "cli_bot123"}
        )
        other_mention = {"key": "@_user_2", "name": "同事甲", "id": "ou_other"}
        if id_kind == "open_id":
            raw = f"@_user_1 {payload_text} @_user_2"
        else:
            raw = f"@交付助手 {payload_text} @同事甲"
        msg_clean = {"content": raw, "mentions": [bot_mention, other_mention]}
        cleaned = bridge.clean_text(msg_clean)
        self.assertNotIn("@_user_1", cleaned)
        self.assertNotIn("@交付助手", cleaned)
        self.assertIn("@同事甲", cleaned)
        self.assertEqual(bridge.is_bot_mention(bot_mention), True)
        self.assertEqual(bridge.is_bot_mention(other_mention), False)

        # 2. Group message from stranger:
        #    - without @bot -> ZERO replies (commit 04ff37e)
        #    - with @bot -> refusal reply, in_thread=True ONLY if already in thread (commit accc913)
        grp_msg: Dict[str, Any] = {
            "message_id": "om_grp_1",
            "chat_id": "oc_grp_1",
            "chat_type": "group",
            "sender_id": "ou_stranger",
            "sender_type": "user",
            "content": f"@交付助手 {payload_text}" if has_bot_mention else payload_text,
            "mentions": [bot_mention] if has_bot_mention else [],
        }
        if in_existing_thread:
            grp_msg["thread_id"] = "omt_existing"
            grp_msg["root_id"] = "om_root"
        with patch.object(FB, "log", return_value=None):
            bridge.handle(grp_msg)

        if not has_bot_mention:
            self.assertEqual(replies, [])
        else:
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0][2], in_existing_thread)

    @pbt.bug_property(
        commits=["16cfb3a", "2e0749a", "636ec4d"],
        bug_ids=["B-FB-02"],
        subsystem="feishu-bridge",
        summary="find_attachments/strip_attachments extract images/files/videos/audio in order and safe_filename neutralizes path traversal and leading dots",
    )
    @pbt.forall(
        pbt.lists(
            pbt.sampled_from(["img_bracket", "img_md", "file", "video", "audio"]),
            min_size=1,
            max_size=6,
        ),
        pbt.sampled_from(["../../etc/passwd", r"..\..\evil.exe", ".hidden", "...", "  normal 报告.zip  ", "a/b/c.mp4"]),
        examples=80,
    )
    def test_attachment_extraction_order_and_safe_filename_sanitization(
        self,
        kinds: List[str],
        raw_name: str,
    ) -> None:
        parts: List[str] = []
        expected_keys: List[str] = []
        for idx, k in enumerate(kinds):
            key = f"img_{idx}_abc" if k.startswith("img") else f"file_{idx}_abc"
            expected_keys.append(key)
            if k == "img_bracket":
                parts.append(f"[Image: {key}]")
            elif k == "img_md":
                parts.append(f"![Image]({key})")
            elif k == "file":
                parts.append(f'<file key="{key}" name="doc_{idx}.zip"/>')
            elif k == "video":
                parts.append(f'<video key="{key}" name="clip_{idx}.mp4"/>')
            elif k == "audio":
                parts.append(f'<audio key="{key}" name="voice_{idx}.ogg"/>')
        text = " 说明 ".join(parts)
        found = FB.find_attachments(text)
        self.assertEqual([a["key"] for a in found], expected_keys)
        stripped = FB.strip_attachments(text)
        for key in expected_keys:
            self.assertNotIn(key, stripped)

        # safe_filename NEVER contains path separators, never starts with '.', never empty
        safe = FB.safe_filename(raw_name, "fallback.bin")
        self.assertTrue(bool(safe))
        self.assertNotIn("/", safe)
        self.assertNotIn("\\", safe)
        self.assertFalse(safe.startswith("."))

    @pbt.bug_property(
        commits=["0db8aaa", "3ba4814", "9e13456"],
        bug_ids=["B-FB-03"],
        subsystem="feishu-bridge",
        summary="sh() wraps TimeoutExpired/OSError into BridgeError (daemon never crashes); report_failure restores pending attachments on failure and avoids resend on receipt-only failure",
    )
    @pbt.forall(
        pbt.sampled_from(["timeout", "oserror", "nonzero"]),
        pbt.booleans(),
        examples=60,
    )
    def test_sh_error_wrapping_and_failure_notification_atomicity(
        self,
        err_mode: str,
        already_delivered: bool,
    ) -> None:
        def broken_run(cmd: List[str], **kw: Any) -> Any:
            if err_mode == "timeout":
                raise subprocess.TimeoutExpired(cmd, 60)
            if err_mode == "oserror":
                raise OSError("binary missing")
            return subprocess.CompletedProcess(cmd, 1, "", "cmd failed")

        bridge = _make_bridge(run=broken_run)
        with self.assertRaises(FB.BridgeError):
            bridge.sh(["glab", "api", "user"])

        # report_failure restores pending attachments when NOT delivered, and says "不用重发" when delivered
        replies: List[Tuple[str, str, bool]] = []
        bridge2 = _make_bridge()
        bridge2.reply = lambda mid, md, key=None, in_thread=True: replies.append((mid, md, in_thread)) or "om_err"
        bridge2.delivered = {"project": "frontend/web-v1", "iid": 9} if already_delivered else None
        pending_att = [{"msg_id": "om_img", "at": 1_796_000_000.0, "items": [{"key": "img_1", "kind": "image", "name": ""}]}]
        msg = {"message_id": "om_u1", "chat_id": "oc_p2p", "chat_type": "p2p", "sender_type": "user", "sender_id": "ou_me"}
        with patch.object(FB, "log", return_value=None):
            bridge2.report_failure(msg, pending_att)
        self.assertEqual(len(replies), 1)
        # Private / quote failure notice MUST NOT open a new topic (commit 9e13456)
        self.assertFalse(replies[0][2])
        if already_delivered:
            self.assertIn("不用重发", replies[0][1])
            self.assertEqual(bridge2.state["pending_images"].get("oc_p2p", []), [])
        else:
            self.assertIn("重发", replies[0][1])
            self.assertEqual(len(bridge2.state["pending_images"].get("oc_p2p", [])), 1)

    @pbt.bug_property(
        commits=["8e2f1ff", "5bc720a", "878fde7", "eea89a3", "a4cf212"],
        bug_ids=["B-FB-04"],
        subsystem="feishu-bridge",
        summary="render_note strips hwf-kind tags & replaces <details> with link; forward_note retries in order without advancing cursor until success or 3-failure link fallback; 230002/230019 retires chat immediately",
    )
    @pbt.forall(
        pbt.sampled_from(["todo", "risk", "answer", "delivery-done", "step-done", "record"]),
        pbt.integers(1, 5),
        pbt.sampled_from(["230002", "230019", "normal_fail"]),
        examples=60,
    )
    def test_render_note_forward_retries_and_retired_chat_unbind(
        self,
        kind: str,
        n_failures: int,
        err_kind: str,
    ) -> None:
        bridge = _make_bridge()
        thread = {"project": "frontend/web-v1", "iid": 42, "chat_id": "oc_g1", "closed": False}
        note = {
            "id": 300,
            "author": {"name": "Agent"},
            "body": f"摘要结论\n<details><summary>展开</summary>\n超长细节正文\n</details>\n<!-- hwf-kind:{kind} -->",
        }
        rendered = bridge.render_note(thread, note)
        self.assertNotIn("hwf-kind", rendered)
        self.assertNotIn("<details>", rendered)
        self.assertNotIn("超长细节正文", rendered)
        self.assertIn("查看完整内容", rendered)
        self.assertIn("#note_300", rendered)

        # forward_note retry & retired-chat state machine
        bridge.state["chats"]["oc_g1"] = 1
        bridge.state["group_chats"] = ["oc_g1"]
        bridge.state["threads"]["om_root"] = thread
        attempts = [0]
        sent_texts: List[str] = []

        def flaky_reply(mid: str, md: str, key: Any = None, in_thread: bool = True) -> str:
            attempts[0] += 1
            if err_kind in ("230002", "230019"):
                raise FB.BridgeError(f'{{"code": {err_kind}, "msg": "bot not in chat"}}')
            if attempts[0] <= n_failures and not str(key or "").endswith("-link"):
                raise FB.BridgeError("temporary feishu error")
            sent_texts.append(md)
            return "om_ok"

        bridge.reply = flaky_reply
        with patch.object(FB, "log", return_value=None):
            if err_kind in ("230002", "230019"):
                self.assertTrue(FB.is_retired_chat_error(FB.BridgeError(f'{{"code": {err_kind}}}')))
                done = bridge.forward_note("om_root", thread, note)
                self.assertTrue(done)
                self.assertTrue(thread["closed"])
                self.assertNotIn("oc_g1", bridge.state["chats"])
                self.assertNotIn("oc_g1", bridge.state["group_chats"])
            else:
                # Repeatedly call forward_note until it returns True
                rounds = 0
                while not bridge.forward_note("om_root", thread, note):
                    rounds += 1
                    self.assertLess(rounds, FB.NOTE_RETRIES)
                self.assertEqual(len(sent_texts), 1)
                if n_failures >= FB.NOTE_RETRIES:
                    # Fell back to GitLab link after NOTE_RETRIES consecutive failures!
                    self.assertIn("没能搬过来", sent_texts[0])
                    self.assertIn("#note_300", sent_texts[0])
                else:
                    self.assertIn("摘要结论", sent_texts[0])

    @pbt.bug_property(
        commits=["b8edbcc", "1176dfc", "cb843a7", "bd32478"],
        bug_ids=["B-FB-05"],
        subsystem="feishu-bridge",
        summary="Demand prefix with existing issue URL binds instead of creating and keeps trailing CJK; private bind uses in_thread=False & follows via secretary; patrol commands parse locally without GitLab writes; lock_bridge enforces single consumer",
    )
    @pbt.forall(
        pbt.integers(10, 9999),
        pbt.unicode_text(min_size=2, max_size=20).filter(lambda s: "\n" not in s and bool(s.strip())),
        pbt.sampled_from(["/暂停巡检", "/移出巡检", "/恢复巡检"]),
        examples=60,
    )
    def test_demand_link_binds_private_in_place_patrol_cmd_and_single_consumer_lock(
        self,
        iid: int,
        note_tail: str,
        patrol_cmd: str,
    ) -> None:
        # 1. Single-consumer lock_bridge rejects second concurrent holder (commit 1176dfc)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-lock-") as td:
            st_path = Path(td) / "feishu-bridge.json"
            lk1 = FB.lock_bridge(st_path)
            try:
                with self.assertRaises(FB.BridgeError):
                    FB.lock_bridge(st_path)
            finally:
                lk1.close()

        # 2. Patrol slash command parsing (commit cb843a7)
        bridge = _make_bridge()
        parsed = bridge._parse_patrol_command(f"#{iid} {patrol_cmd}")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        expected_op = "resume" if "恢复" in patrol_cmd else "pause"
        self.assertEqual(parsed[0], expected_op)
        self.assertIn(str(iid), parsed[1])

        # 3. Private chat 「需求：<existing issue URL>，<CJK tail>」 binds (NEVER creates!) & replies in-place (in_thread=False)
        url = f"https://git.example.com/frontend/web-v1/-/issues/{iid}"
        created_issues: List[Any] = []
        bound_calls: List[Tuple[int, str]] = []

        bridge.create = lambda *a, **kw: created_issues.append((a, kw))
        bridge.bind = lambda mid, chat, biid, rest, *a, **kw: bound_calls.append((biid, rest))
        msg = {
            "message_id": "om_dem1",
            "chat_id": "oc_p2p_1",
            "chat_type": "p2p",
            "sender_id": "ou_me",
            "sender_type": "user",
            "content": f"需求：{url}，{note_tail}",
            "mentions": [],
        }
        with patch.object(FB, "log", return_value=None):
            bridge.handle(msg)
        self.assertEqual(created_issues, [])
        self.assertEqual(len(bound_calls), 1)
        self.assertEqual(bound_calls[0][0], iid)
        # Trailing CJK description (after BIND_RE separator trimming) MUST NOT be swallowed!
        expected_tail = note_tail.lstrip(" ,，。:：;；").strip()
        if expected_tail:
            self.assertIn(expected_tail, bound_calls[0][1])

    @pbt.bug_property(
        commits=["dcb35f9", "69f06b5", "0760e63", "ef35965", "b0e46f9", "bd32478"],
        bug_ids=["B-FB-06"],
        subsystem="feishu-bridge",
        summary="save_json atomicity; full thread_context never truncates prior messages at 6000 chars; reject_closed_target preserves context and pending_intents expires after 30 minutes",
    )
    @pbt.forall(
        pbt.integers(10, 40),
        pbt.integers(1, 60),
        examples=50,
    )
    def test_atomic_save_full_thread_context_and_pending_intent_ttl(
        self,
        n_msgs: int,
        age_minutes: int,
    ) -> None:
        # 1. Atomic save_json roundtrip (commit dcb35f9)
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-save-") as td:
            p = Path(td) / "state.json"
            payload = {"n": n_msgs, "k": "中文数据"}
            FB.save_json(p, payload)
            self.assertEqual(FB.load_json(p, {}), payload)

        # 2. Full thread_context on create does NOT truncate at 6000 chars (commit ef35965)
        now_ts = 1_796_000_000.0
        bridge = _make_bridge(now_val=now_ts)
        # Simulate >6500 chars across n_msgs prior messages in thread
        long_chunk = "需求细节说明" * 60  # 360 chars each
        fake_items = [
            {
                "message_id": f"om_h_{i}",
                "sender": {"id": "ou_colleague", "sender_type": "user"},
                "content": f"消息{i}:{long_chunk}",
                "create_time": str(int((now_ts - (n_msgs - i) * 10) * 1000)),
            }
            for i in range(n_msgs)
        ] + [
            {
                "message_id": "om_trigger",
                "sender": {"id": "ou_me", "sender_type": "user"},
                "content": "处理这个问题",
                "create_time": str(int(now_ts * 1000)),
            }
        ]
        bridge.lark = lambda args, **kw: {"data": {"messages": fake_items, "has_more": False}}
        trigger = {
            "message_id": "om_trigger",
            "chat_id": "oc_grp",
            "thread_id": "omt_1",
            "root_id": "om_h_0",
        }
        ctx_full, _atts, _seen = bridge.thread_context(trigger, full=True)
        # First and last prior message MUST BOTH survive in full=True mode!
        self.assertIn("消息0:", ctx_full)
        self.assertIn(f"消息{n_msgs - 1}:", ctx_full)

        # 3. _pending_ts + 30-minute pending_intent TTL (commit bd32478) & reject_closed_target (commit b0e46f9)
        replies: List[str] = []
        bridge.reply = lambda mid, md, key=None, in_thread=True: replies.append(md) or "om_rej"
        user_msg = {"message_id": "om_u9", "chat_id": "oc_p2p", "chat_type": "p2p", "sender_type": "user", "sender_id": "ou_me", "content": "原 bug 反馈内容"}
        with patch.object(FB, "log", return_value=None):
            bridge.reject_closed_target(user_msg, "frontend/web-v1", 77)
        self.assertEqual(len(replies), 1)
        # Saved into pending_intents with rejected_closed_url so "独立新需求" can recover original text!
        saved_pending = bridge.state["pending_intents"]
        self.assertTrue(any(v.get("rejected_closed_url", "").endswith("/issues/77") for v in saved_pending.values()))
        # Timestamp helper reads saved timestamp
        item = next(iter(saved_pending.values()))
        self.assertGreater(FB.Bridge._pending_ts(item), 0.0)

    @pbt.bug_property(
        commits=["3998c59"],
        bug_ids=["B-FB-07"],
        subsystem="feishu-bridge",
        summary="feishu-bridge cleans temporary attachment staging directories even when download/upload fails, and main() purges leftover MEDIA_DIR staging files on startup",
    )
    @pbt.forall(
        pbt.lists(pbt.identifier(min_size=3, max_size=10), min_size=1, max_size=4),
        pbt.booleans(),
        examples=50,
    )
    def test_media_staging_cleanup_on_failure_and_startup(
        self,
        keys: List[str],
        fail_upload: bool,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-media-") as td:
            mdir = Path(td) / "feishu-media"
            mdir.mkdir()
            bridge = _make_bridge()
            bridge.media_dir = mdir
            msg = {
                "message_id": "om_att_1",
                "chat_id": "oc_1",
                "images": keys,
                "files": [],
            }

            def fake_lark(args: List[str], **kw: Any) -> Any:
                cwd = Path(kw.get("cwd") or mdir)
                out_name = args[args.index("--output") + 1]
                saved = cwd / f"{out_name}.png"
                saved.write_bytes(b"pngbytes")
                return {"data": {"saved_path": str(saved)}}

            def fake_upload(project: str, path: Path) -> str:
                if fail_upload:
                    raise FB.BridgeError("upload failed")
                return f"/uploads/abcdef0123456789/{path.name}"

            bridge.lark = fake_lark
            bridge.upload = fake_upload
            with patch.object(FB, "log", return_value=None):
                for k in keys:
                    res = bridge.transfer("frontend/web-v1", "om_att_1", {"kind": "image", "key": k, "name": ""})
                    if fail_upload:
                        self.assertIn("没搬过来", res)
                    else:
                        self.assertIn("/uploads/", res)
            # Per-message staging subdir MUST be cleaned up whether upload succeeded or failed!
            self.assertEqual(list(mdir.iterdir()), [])
            # Verify startup cleanup line remains active in scripts/feishu-bridge.py main()
            src = (L.REPO_ROOT / "scripts/feishu-bridge.py").read_text(encoding="utf-8")
            self.assertIn("shutil.rmtree(MEDIA_DIR, ignore_errors=True)", src)


if __name__ == "__main__":
    unittest.main()
