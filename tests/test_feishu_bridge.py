"""聚焦验证飞书桥：建单/关联/话题回复同步到 GitLab，GitLab 新评论回帖到飞书，防刷屏与白名单。"""

from __future__ import annotations

import atexit
import importlib.util
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, unquote

SPEC = importlib.util.spec_from_file_location(
    "feishu_bridge", Path(__file__).resolve().parents[1] / "scripts/feishu-bridge.py")
assert SPEC is not None and SPEC.loader is not None
FB = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = FB
SPEC.loader.exec_module(FB)

# 模块级沙箱兜底：避免任何测试意外落盘到真实 ~/.hwf/state/feishu-bridge.json。
_FB_SANDBOX_DIR = Path(tempfile.mkdtemp(prefix="hwf-feishu-sandbox-"))
atexit.register(shutil.rmtree, _FB_SANDBOX_DIR, True)
FB.HWF_HOME = _FB_SANDBOX_DIR
FB.STATE_PATH = _FB_SANDBOX_DIR / "state" / "feishu-bridge.json"
FB.MEDIA_DIR = _FB_SANDBOX_DIR / "state" / "feishu-media"

ME = "ou_me"
BOT = "ou_bot"


class World:
    """假 GitLab + 假 lark-cli，记录所有写操作。"""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {7: {"iid": 7, "title": "旧单", "state": "opened", "notes": [
            {"id": 70, "body": "很早的评论", "system": False, "author": {"name": "某人"}}]}}
        self.next_note = 100
        self.replies: list[dict] = []   # 飞书回帖
        self.reads: list[str] = []
        self.note_errors: dict[int, str] = {}
        self.writes: list[tuple] = []   # GitLab 写操作 (method, path, fields, as_user)
        self.history: dict[str, list] = {}  # chat_id → 聊天记录（补漏用）
        self.unreadable_chats: set[str] = set()
        self.retired_chats: set[str] = set()
        self.transient_net_chats: set[str] = set()
        self.chat_list_calls: list[str] = []
        self.messages: dict[str, str] = {}  # message_id → 渲染后的 content（给 mget 用）
        self.raw_messages: dict[str, dict] = {}  # 原生消息接口保留引用关系，mget 可以不返回它
        self.message_senders: dict[str, dict] = {}  # message_id → mget 返回的 sender（不设则不返回）
        self.unreadable_messages: set[str] = set()
        self.deleted_messages: set[str] = set()
        self.broken_images: set[str] = set()
        self.downloads: list[tuple] = []
        self.thread_of: dict[str, str] = {}  # 被机器人在话题里回复过的消息 → thread_id
        self.reply_failures = 0  # 接下来几次飞书回帖返回失败
        self.threads: dict[str, list] = {}  # thread_id → 话题消息（历史格式）
        self.unreadable_threads: set[str] = set()
        self.sent: list[dict] = []  # 机器人主动发的顶层消息（秘书）
        self.hc_sends: list[tuple[str, str]] = []  # hc send 记录 (pane, text)
        self.hc_send_fail = False
        self.mget_calls: list[list[str]] = []
        self.delete_note_failures = 0
        self.projects: dict[str, dict] = {"frontend/web-v1": {"path_with_namespace": "frontend/web-v1", "archived": False}}
        self.extra_issues: dict[tuple[str, int], dict] = {}

    def __call__(self, cmd, input=None, env=None, cwd=None, **_):
        if cmd[:2] == ["hc", "send"]:
            if self.hc_send_fail:
                return subprocess.CompletedProcess(cmd, 1, "", "pane unavailable")
            self.hc_sends.append((cmd[-2], cmd[-1]))
            return ok({"sent": True})
        if cmd[:2] == ["hc", "get"]:
            return ok({"address": cmd[-1], "name": None, "state": "live", "status": {"state": "idle"}, "labels": {}})
        if cmd[:2] == ["hc", "read"]:
            return ok({"complete": True, "how": "screen", "text": ""})
        if cmd[:2] == ["hc", "keys"]:
            return ok({"ok": True})
        if cmd[0] == "lark-cli":
            return self.lark(cmd, input, cwd)
        if cmd[0] in ("omp", "pi"):
            material = json.loads(cmd[-1])
            trace = material.get("tool_trace") or []
            if trace:
                last_res = trace[-1].get("result") or {}
                return ok({"type": "turn_end", "message": {"content": [
                    {"type": "text", "text": json.dumps({"reply": last_res.get("detail") or "已处理。"}, ensure_ascii=False)}]}})
            linked = material.get("linked_issue")
            if linked is None:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            iid = linked["iid"] if isinstance(linked, dict) else linked
            proj = linked.get("project") if isinstance(linked, dict) else None
            call = {"name": "relay_to_task", "args": {
                "iid": iid, **({"project": proj} if proj else {}),
                "message": material["current_message"], "mode": "analyze",
            }}
            return ok({"type": "turn_end", "message": {"content": [
                {"type": "text", "text": json.dumps({"tool_calls": [call]}, ensure_ascii=False)}]}})
        method, path = cmd[cmd.index("-X") + 1], unquote(cmd[cmd.index("-X") + 2])
        fields = dict(cmd[i + 1].split("=", 1) for i, c in enumerate(cmd) if c == "-f")
        as_user = bool(env and env.get("GITLAB_TOKEN") == "tok")
        base = path.split("?")[0]
        if method != "GET":
            self.writes.append((method, base, fields, as_user))
        else:
            self.reads.append(path)
        if base == "user":
            return ok({"username": "pengjh" if as_user else "pjhagent"})
        if base == "users":
            return ok([{"id": 42, "username": "pjhagent"}])
        if base == "projects/frontend/web-v1/issues" and method == "POST":
            iid = max(self.issues) + 1
            self.issues[iid] = {"iid": iid, "title": fields["title"], "state": "opened", "notes": []}
            return ok({"iid": iid})
        if base.startswith("projects/") and base.endswith("/issues") and method == "GET":
            proj = base[len("projects/"):-len("/issues")]
            query = parse_qs(path.partition("?")[2])
            rows = []
            for iid in map(int, query.get("iids[]", [])):
                issue = self.extra_issues.get((proj, iid))
                if issue is None and proj == "frontend/web-v1":
                    issue = self.issues.get(iid)
                if issue is not None:
                    rows.append(self.issue_metadata(issue))
            return ok(rows)
        if base.startswith("projects/"):
            rest = base[len("projects/"):]
            if "/issues/" in rest:
                proj, tail = rest.split("/issues/", 1)
                tail_parts = tail.split("/")
                iid = int(tail_parts[0])
                issue = self.extra_issues.get((proj, iid))
                if issue is None and proj == "frontend/web-v1":
                    issue = self.issues.get(iid)
                if issue is None:
                    return subprocess.CompletedProcess([], 1, "", "404 Not Found")
                if tail.endswith("/notes") and method == "POST":
                    self.next_note += 1
                    note = {"id": self.next_note, "body": fields["body"], "system": False,
                            "author": {"name": "彭嘉辉"}}
                    issue["notes"].append(note)
                    return ok(note)
                if len(tail_parts) == 3 and tail_parts[1] == "notes" and method == "DELETE":
                    if self.delete_note_failures:
                        self.delete_note_failures -= 1
                        return subprocess.CompletedProcess(cmd, 1, "", "500 Internal Server Error")
                    nid = int(tail_parts[2])
                    before = len(issue["notes"])
                    issue["notes"] = [n for n in issue["notes"] if n["id"] != nid]
                    if len(issue["notes"]) == before:
                        return subprocess.CompletedProcess(cmd, 1, "", "404 Not Found")
                    return ok({})
                if len(tail_parts) == 1 and method == "PUT":
                    if fields.get("state_event") == "close":
                        issue["state"] = "closed"
                    elif fields.get("state_event") == "reopen":
                        issue["state"] = "opened"
                    if rm := fields.get("remove_labels"):
                        rm_set = {x.strip() for x in rm.split(",") if x.strip()}
                        issue["labels"] = [l for l in issue.get("labels", []) if l not in rm_set]
                    return ok(self.issue_metadata(issue))
                if tail.endswith("/notes"):
                    if iid in self.note_errors:
                        return subprocess.CompletedProcess(cmd, 1, "", self.note_errors[iid])
                    notes = sorted(issue["notes"], key=lambda n: n["id"], reverse="sort=desc" in path)
                    query = parse_qs(path.partition("?")[2])
                    size = int(query.get("per_page", [len(notes) or 1])[0])
                    start = (int(query.get("page", [1])[0]) - 1) * size
                    return ok(notes[start:start + size])
                return ok(self.issue_metadata(issue))
            if "/issues" not in rest and method == "GET":
                info = self.projects.get(rest)
                if info is None:
                    return subprocess.CompletedProcess([], 1, "", "404 Not Found")
                return ok(info)
        raise AssertionError(f"unexpected {method} {path}")

    @staticmethod
    def issue_metadata(issue):
        row = {key: value for key, value in issue.items() if key != "notes"}
        row.setdefault("user_notes_count", sum(not note.get("system") for note in issue.get("notes", [])))
        return row

    def lark(self, cmd, stdin, cwd=None):
        if cmd[1:3] == ["api", "GET"]:
            mid = cmd[3].rsplit("/", 1)[-1]
            if mid in self.unreadable_messages:
                return ok({"ok": False, "error": {"message": "access denied"}})
            item = dict(self.raw_messages.get(mid, {"message_id": mid}))
            if mid in self.deleted_messages:
                item["deleted"] = True
            return ok({"ok": True, "data": {"items": [item]}})
        if cmd[1:3] == ["im", "+messages-mget"]:
            raw_ids = cmd[cmd.index("--message-ids") + 1]
            mids = [m for m in raw_ids.split(",") if m]
            self.mget_calls.append(mids)
            if any(m in self.unreadable_messages for m in mids):
                return ok({"ok": False, "error": {"message": "access denied"}})
            items = []
            for mid in mids:
                item = {"message_id": mid, "content": self.messages.get(mid, ""), "thread_id": self.thread_of.get(mid, "")}
                if mid in self.deleted_messages:
                    item["deleted"] = True
                if mid in self.message_senders:
                    item["sender"] = self.message_senders[mid]
                items.append(item)
            return ok({"ok": True, "data": {"messages": items}})
        if cmd[1:3] == ["im", "+messages-resources-download"]:
            mid, key = cmd[cmd.index("--message-id") + 1], cmd[cmd.index("--file-key") + 1]
            if mid in self.deleted_messages:
                return ok({"ok": False, "error": {"code": 400, "message": 'HTTP 400: {"code":234003,"msg":"File not in msg."}'}})
            if key in self.broken_images:
                return ok({"ok": False, "error": {"message": "resource gone"}})
            name = cmd[cmd.index('--output') + 1]
            kind = cmd[cmd.index("--type") + 1]
            out = Path(cwd) / (f"{name}.jpg" if kind == "image" else name)  # 图片由 lark-cli 补扩展名
            out.write_bytes(b"data")
            self.downloads.append((mid, key) if kind == "image" else (mid, key, kind, name))
            return ok({"ok": True, "data": {"saved_path": str(out)}})
        if cmd[1:3] == ["im", "+messages-reply"]:
            to = cmd[cmd.index("--message-id") + 1]
            if to in self.deleted_messages:
                return ok({"ok": False, "error": {"code": 230011, "message": "The message was withdrawn."}})
            if self.reply_failures:
                self.reply_failures -= 1
                return ok({"ok": False, "error": {"message": "temporary failure"}})
            if "--reply-in-thread" in cmd:
                self.thread_of.setdefault(to, f"omt_{to}")
            self.replies.append({"to": to, "text": stdin, "in_thread": "--reply-in-thread" in cmd,
                                 "key": cmd[cmd.index("--idempotency-key") + 1] if "--idempotency-key" in cmd else None})
            return ok({"ok": True, "data": {"message_id": f"om_r{len(self.replies)}"}})
        if cmd[1:3] == ["im", "+messages-send"]:
            self.sent.append({"chat": cmd[cmd.index("--chat-id") + 1], "text": stdin,
                              "key": cmd[cmd.index("--idempotency-key") + 1]})
            return ok({"ok": True, "data": {"message_id": f"om_s{len(self.sent)}"}})
        if cmd[1:3] == ["im", "+chat-messages-list"]:
            chat = cmd[cmd.index("--chat-id") + 1]
            self.chat_list_calls.append(chat)
            if chat in self.transient_net_chats:
                return ok({"ok": False, "error": {"message": "dial tcp: lookup open.feishu.cn: no such host"}})
            if chat in self.retired_chats:
                return ok({"ok": False, "error": {"code": 230002, "message": "Bot/User can NOT be out of the chat."}})
            if chat in self.unreadable_chats:
                return ok({"ok": False, "error": {"code": 230027, "message": "access denied"}})
            return ok({"ok": True, "data": {"messages": self.history.get(chat, [])}})
        if cmd[1:3] == ["im", "+threads-messages-list"]:
            thread = cmd[cmd.index("--thread") + 1]
            if thread in self.unreadable_threads:
                return ok({"ok": False, "error": {"message": "access denied"}})
            return ok({"ok": True, "data": {"messages": self.threads.get(thread, [])}})
        raise AssertionError(f"unexpected lark {cmd}")

    def gitlab_comment(self, iid: int, body: str, name: str = "交付调度者", system: bool = False) -> None:
        self.next_note += 1
        self.issues[iid]["notes"].append({"id": self.next_note, "body": body, "system": system,
                                          "author": {"name": name}})


def ok(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data, ensure_ascii=False), "")


def msg(mid: str, text: str, root: str = "", sender: str = ME, sender_type: str = "user", mentions=None,
        chat: str = "oc_1", chat_type: str = "p2p", thread: str = "", reply_to: str = ""):
    return FB.normalize_event({"message_id": mid, "chat_id": chat, "chat_type": chat_type, "sender_id": sender,
                               "sender_type": sender_type, "content": text, "root_id": root,
                               "create_time": "1793604428990", "mentions": mentions or [],
                               "thread_id": thread, "reply_to": reply_to})


class BridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.w = World()
        self.state: dict = {}
        cfg = {"gitlab_host": "git.example.com", "default_project": "frontend/web-v1",
               "users": {ME: "pengjh"}, "bot_open_id": BOT, "bot_app_id": "cli_abc"}
        self.uploads: list[tuple] = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.b = FB.Bridge(cfg, self.state, run=self.w, user_token="tok", now=lambda: 1_000_000.0,
                           upload=self.fake_upload, media_dir=Path(tempfile.mkdtemp(prefix="fb-media-")))
        self.b.sleep = lambda _: None
        self.b._secretary = FB.secretary_module().Secretary(self.b, home=Path(self.tmp.name))

    def fake_upload(self, project: str, path: Path) -> str:
        self.assertTrue(path.exists())
        self.uploads.append((project, path.name))
        return f"![{path.name}](/uploads/x/{path.name})"

    def test_folded_full_text_becomes_link_in_feishu(self) -> None:
        body = "能做，选 A。\n\n<details><summary>完整内容</summary>\n\n很长的全文\n\n</details>\n\n<!-- hwf-kind:todo -->\n"
        text = self.b.render_note({"project": "frontend/web-v1", "iid": 7},
                                  {"id": 9, "body": body, "author": {"name": "agent"}})
        self.assertIn("能做，选 A。", text)
        self.assertNotIn("很长的全文", text)
        self.assertNotIn("<details>", text)
        self.assertNotIn("hwf-kind", text)
        self.assertIn("[查看完整内容](", text)
        self.assertIn("#note_9", text)

    def test_create_issue_as_user_assigned_to_agent_and_reply_link(self) -> None:
        self.b.handle(msg("om_1", "需求：画布最近列表缺旧画布\n详细描述"))
        method, path, fields, as_user = self.w.writes[0]
        self.assertEqual((method, path, as_user), ("POST", "projects/frontend/web-v1/issues", True))
        self.assertEqual(fields["title"], "画布最近列表缺旧画布")
        self.assertEqual(fields["labels"], "herdr-auto")
        self.assertEqual(fields["assignee_id"], "42")
        self.assertIn("来自飞书", fields["description"])
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertEqual(self.state["threads"], {})
        self.assertEqual(self.b.secretary.state["followed"][url8]["iid"], 8)
        self.assertEqual(self.b.secretary.state["msgs"]["om_1"], url8)
        self.assertEqual(self.w.replies[0]["to"], "om_1")
        self.assertFalse(self.w.replies[0]["in_thread"])
        self.assertIn(f"[frontend/web-v1#8]({url8})", self.w.replies[0]["text"])

    def test_image_before_requirement_creates_issue_with_attachment(self) -> None:
        # 实时事件和历史补漏使用不同图片标记，两者都不能挡住后面的需求。
        for index, marker in enumerate(("[Image: img_first]", "![Image](img_first)")):
            with self.subTest(marker=marker):
                mid = f"om_image_first_{index}"
                self.b.handle(msg(mid, f"{marker}\n需求：排查为什么会出现这个页面？"))
                creates = [w for w in self.w.writes if w[1].endswith("/issues")]
                self.assertEqual(len(creates), index + 1)
                fields = creates[-1][2]
                self.assertEqual(fields["title"], "排查为什么会出现这个页面？")
                self.assertIn("![img_first.jpg](/uploads/x/img_first.jpg)", fields["description"])
                self.assertEqual(self.w.downloads[-1], (mid, "img_first"))
                self.assertIn(f"#{8 + index}", self.w.replies[-1]["text"])

    def test_file_before_issue_command_binds_without_creating(self) -> None:
        for index, command in enumerate(("#7", "需求：https://git.example.com/frontend/web-v1/-/issues/7")):
            with self.subTest(command=command):
                self.b.handle(msg(f"om_bind_file_{index}",
                                  f'<file key="file_log" name="日志.zip"/>\n{command} 排查附件'))
                self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
                self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")
                self.assertEqual(self.w.writes[-1][2]["body"],
                                 "@pjhagent 排查附件\n\n![日志.zip](/uploads/x/日志.zip)\n\n_（来自飞书）_")

    def test_requirement_with_only_attachment_keeps_creating(self) -> None:
        self.b.handle(msg("om_attachment_only", "需求：[Image: img_only]"))
        creates = [w for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][2]["title"], "（见附件）")
        self.assertIn("![img_only.jpg](/uploads/x/img_only.jpg)", creates[0][2]["description"])

    def test_attachment_does_not_turn_prose_or_empty_requirement_into_command(self) -> None:
        # 普通私聊先分类，模型不可用时明确没有新建或开工；空命令仍回用法。
        cases = (("[Image: img_prose]\n这里写着需求：不是发起命令", "尚未新建或启动"), ("需求：", FB.HELP_TEXT))
        for index, (text, expected) in enumerate(cases):
            with self.subTest(text=text):
                self.b.handle(msg(f"om_not_command_{index}", text, chat=f"oc_not_command_{index}"))
                self.assertEqual(self.w.writes, [])
                self.assertEqual(self.w.downloads, [])
                self.assertIn(expected, self.w.replies[-1]["text"])

    def test_thread_reply_becomes_user_comment_and_command_stays_bare(self) -> None:
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_1", "/需求 修个按钮", chat="oc_group", chat_type="group", mentions=bot))
        self.assertTrue(self.w.replies[-1]["in_thread"])
        self.b.handle(msg("om_2", "按钮在右上角", root="om_1", chat="oc_group", chat_type="group", mentions=bot))
        self.b.handle(msg("om_3", "/go", root="om_1", chat="oc_group", chat_type="group", mentions=bot))
        notes = [w for w in self.w.writes if w[1].endswith("/notes")]
        self.assertEqual([n[2]["body"] for n in notes], ["按钮在右上角\n\n_（来自飞书）_", "/go"])
        self.assertTrue(all(n[3] for n in notes))

    def test_bind_existing_issue_mentions_agent_and_skips_old_notes(self) -> None:
        url7 = "https://git.example.com/frontend/web-v1/-/issues/7"
        self.b.handle(msg("om_1", "#7 帮忙看下进度"))
        self.assertEqual(self.state["threads"], {})
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.assertEqual(self.b.secretary.state["followed"][url7]["iid"], 7)
        self.assertGreaterEqual(self.b.secretary.state["issues"][url7]["last_note"], 70)
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent 帮忙看下进度\n\n_（来自飞书）_")
        self.b.handle(msg("om_2", "/status", root="om_1"))
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent /status")
        self.b.secretary.poll()
        self.b.poll_gitlab()
        self.assertFalse(any("很早的评论" in r["text"] for r in self.w.replies))
        self.assertFalse(any("很早的评论" in m["text"] for m in self.w.sent))

    def test_demand_prefix_with_existing_link_binds_instead_of_creating(self) -> None:
        url7 = "https://git.example.com/frontend/web-v1/-/issues/7"
        self.b.handle(msg("om_1", "需求：https://git.example.com/frontend/web-v1/-/work_items/7，处理这个 issue，只做前端"))
        self.assertFalse(any(w[1] == "projects/frontend/web-v1/issues" for w in self.w.writes))
        self.assertEqual(self.state["threads"], {})
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.assertEqual(self.b.secretary.state["followed"][url7]["iid"], 7)
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent 处理这个 issue，只做前端\n\n_（来自飞书）_")

    def test_gitlab_comments_flow_back_once_without_echo(self) -> None:
        self.b.handle(msg("om_1", "需求：做个东西"))
        self.b.handle(msg("om_2", "补充一句", root="om_1"))  # 桥自己发的评论
        self.w.gitlab_comment(8, "已收到，已转给调度者")
        self.w.gitlab_comment(8, "added label", system=True)
        before = len(self.w.sent)
        replies_before = len(self.w.replies)
        self.b.poll_gitlab()
        self.b.secretary.poll()
        self.b.poll_gitlab()  # 两个轮询入口共用进度，不再各发一次
        new = self.w.sent[before:]
        self.assertEqual(len(new), 1)
        self.assertIn("已收到，已转给调度者", new[0]["text"])
        self.assertEqual(new[0]["chat"], "oc_1")
        self.assertEqual(len(self.w.replies), replies_before)

    def test_failed_forward_is_retried_next_round_in_order(self) -> None:
        self.b.handle(msg("om_1", "需求：做个东西", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.w.gitlab_comment(8, "第一条")
        self.w.gitlab_comment(8, "第二条")
        before = len(self.w.replies)
        self.w.reply_failures = 1
        self.b.poll_gitlab()
        self.assertEqual(len(self.w.replies), before)  # 第一条发失败，第二条也不越过它
        self.b.poll_gitlab()
        self.b.poll_gitlab()
        texts = [r["text"] for r in self.w.replies[before:]]
        self.assertEqual(len(texts), 2)
        self.assertIn("第一条", texts[0])
        self.assertIn("第二条", texts[1])

    def test_stuck_or_missing_command_is_a_bridge_error_and_next_round_recovers(self) -> None:
        # 群聊话题走 poll_gitlab，私聊走 secretary.poll；两者遇超时/命令缺失都只抛 BridgeError 并在下轮恢复
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_1", "需求：私聊做个东西"))
        self.b.handle(msg("om_g", "需求：群里做个东西", chat="oc_group", chat_type="group", mentions=bot))
        self.w.gitlab_comment(8, "私聊卡住时写的评论")
        self.w.gitlab_comment(9, "群聊卡住时写的评论")
        sent_before = len(self.w.sent)
        reply_before = len(self.w.replies)
        real_run = self.b.run
        for failure in (subprocess.TimeoutExpired(["glab"], FB.CMD_TIMEOUT_S), FileNotFoundError("glab")):
            def broken(*_a, _e=failure, **_k):
                raise _e
            self.b.run = broken
            with self.assertRaises(FB.BridgeError):  # 主循环只接 BridgeError 这类错误，不能让桥退出
                self.b.poll_gitlab()
            with self.assertRaises(FB.BridgeError):
                self.b.secretary.poll()
        self.b.run = real_run
        self.b.poll_gitlab()
        self.b.secretary.poll()
        self.assertTrue(any("群聊卡住时写的评论" in r["text"] for r in self.w.replies[reply_before:]))
        self.assertTrue(any("私聊卡住时写的评论" in m["text"] for m in self.w.sent[sent_before:]))

    def break_gitlab_writes(self):
        """GitLab 写请求一律卡住；返回恢复函数。"""
        real_run = self.b.run

        def broken(cmd, **kwargs):
            if cmd[0] == "glab" and "POST" in cmd:
                raise subprocess.TimeoutExpired(cmd, FB.CMD_TIMEOUT_S)
            return real_run(cmd, **kwargs)
        self.b.run = broken
        return lambda: setattr(self.b, "run", real_run)

    def test_failed_create_asks_user_to_resend_and_keeps_pending_attachment(self) -> None:
        self.b.handle(msg("om_img", "[Image: img_v3_abc-1]"))
        before = len(self.w.replies)
        restore = self.break_gitlab_writes()
        self.b.handle(msg("om_req", "需求：做个东西"))
        self.assertEqual(self.w.replies[before:], [{"to": "om_req", "text": FB.FAILED_TEXT, "in_thread": False,
                                                    "key": "failed-om_req"}])
        self.assertEqual(self.b.secretary.state["followed"], {})
        restore()
        self.b.handle(msg("om_req2", "需求：做个东西"))  # 重发是新消息；之前单独发的图还在
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertEqual(self.b.secretary.state["followed"][url8]["iid"], 8)
        self.assertEqual(self.uploads[-1][1], "img_v3_abc-1.jpg")

    def test_failed_reply_after_issue_created_says_no_need_to_resend(self) -> None:
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.w.reply_failures = 1  # 单已建好，只是「已建」这条回帖没发出去
        self.b.handle(msg("om_1", "需求：做个东西"))
        self.assertEqual(sum(1 for w in self.w.writes if w[1].endswith("/issues")), 1)
        self.assertEqual(len(self.w.replies), 1)
        self.assertFalse(self.w.replies[0]["in_thread"])
        self.assertIn(f"[frontend/web-v1#8]({url8})", self.w.replies[0]["text"])
        self.assertIn("不用重发", self.w.replies[0]["text"])
        self.assertNotIn(FB.FAILED_TEXT, self.w.replies[0]["text"])

    def test_failed_bind_note_does_not_link_and_asks_to_resend(self) -> None:
        url7 = "https://git.example.com/frontend/web-v1/-/issues/7"
        restore = self.break_gitlab_writes()
        self.b.handle(msg("om_1", "#7 帮忙看下"))
        self.assertNotIn(url7, self.b.secretary.state["followed"])
        self.assertEqual(self.w.replies[-1]["text"], FB.FAILED_TEXT)
        restore()
        self.b.handle(msg("om_2", "#7 帮忙看下"))
        self.assertEqual(self.b.secretary.state["followed"][url7]["iid"], 7)
        self.assertEqual(self.w.writes[-1][0:2], ("POST", "projects/frontend/web-v1/issues/7/notes"))

    def test_failed_thread_reply_asks_to_resend_inside_the_thread(self) -> None:
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_1", "需求：做个东西", chat="oc_group", chat_type="group", mentions=bot))
        restore = self.break_gitlab_writes()
        self.b.handle(msg("om_2", "补充一句", root="om_1", chat="oc_group", chat_type="group", mentions=bot))
        restore()
        self.assertEqual(self.w.replies[-1], {"to": "om_2", "text": FB.FAILED_TEXT, "in_thread": True,
                                              "key": "failed-om_2"})

    def test_failure_notice_failing_too_does_not_raise(self) -> None:
        self.w.reply_failures = 2  # 飞书也发不出去
        self.b.handle(msg("om_1", "需求：做个东西"))
        self.assertEqual(self.w.replies, [])
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertEqual(self.b.secretary.state["followed"][url8]["iid"], 8)

    def test_stranger_gets_no_resend_prompt(self) -> None:
        self.w.reply_failures = 1
        self.b.handle(msg("om_1", "需求：做个东西", sender="ou_stranger"))
        self.assertEqual(self.w.replies, [])

    def test_one_failed_message_does_not_stop_catch_up(self) -> None:
        self.state["chats"]["oc_1"] = 1
        self.w.history["oc_1"] = [
            {"message_id": "om_a", "sender": {"id": ME, "sender_type": "user"}, "content": "需求：第一条", "create_time": "1"},
            {"message_id": "om_b", "sender": {"id": ME, "sender_type": "user"}, "content": "需求：第二条", "create_time": "2"}]
        real_run = self.b.run
        calls = {"n": 0}

        def first_post_stuck(cmd, **kwargs):
            if cmd[0] == "glab" and "POST" in cmd:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise subprocess.TimeoutExpired(cmd, FB.CMD_TIMEOUT_S)
            return real_run(cmd, **kwargs)
        self.b.run = first_post_stuck
        self.b.catch_up()
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertEqual(self.b.secretary.state["followed"][url8]["origin_mid"], "om_b")
        self.assertEqual(sum(1 for w in self.w.writes if w[1].endswith("/issues")), 1)

    def test_note_that_keeps_failing_becomes_link_and_does_not_block(self) -> None:
        self.b.handle(msg("om_1", "需求：做个东西", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.w.gitlab_comment(8, "飞书不收的内容")
        self.w.gitlab_comment(8, "后面的评论")
        before = len(self.w.replies)
        self.w.reply_failures = FB.NOTE_RETRIES
        for _ in range(FB.NOTE_RETRIES + 1):
            self.b.poll_gitlab()
        texts = [r["text"] for r in self.w.replies[before:]]
        self.assertEqual(len(texts), 2)
        self.assertIn("没能搬过来", texts[0])
        self.assertIn("后面的评论", texts[1])

    def test_long_comment_is_truncated_with_link(self) -> None:
        self.b.handle(msg("om_1", "需求：长内容", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.w.gitlab_comment(8, "字" * 5000)
        self.b.poll_gitlab()
        text = self.w.replies[-1]["text"]
        self.assertLess(len(text), 2700)
        self.assertIn("全文见", text)

    def test_closed_issue_notifies_once_and_rejects_replies(self) -> None:
        self.b.handle(msg("om_1", "需求：会被关掉", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.w.issues[8]["state"] = "closed"
        self.b.poll_gitlab()
        self.b.poll_gitlab()
        self.assertEqual(sum("frontend/web-v1#8 已关闭。" in r["text"] for r in self.w.replies), 1)
        self.b.handle(msg("om_2", "还有个问题", root="om_1", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.assertIn("已关闭", self.w.replies[-1]["text"])
        self.assertFalse([w for w in self.w.writes if w[1].endswith("/notes")])

    def test_bot_and_duplicate_messages_are_ignored(self) -> None:
        self.b.handle(msg("om_1", "需求：一次", sender=BOT, sender_type="bot"))
        self.b.handle(msg("om_2", "需求：一次"))
        self.b.handle(msg("om_2", "需求：一次"))  # 补漏重复拿到
        creates = [w for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)

    def test_stranger_is_refused_and_nothing_written(self) -> None:
        self.b.handle(msg("om_1", "需求：我也要", sender="ou_other"))
        self.assertEqual(self.w.writes, [])
        self.assertIn(self.w.replies[0]["text"], FB.DENY_TEXTS)

    def test_stranger_replies_are_random_from_ten(self) -> None:
        self.assertEqual(len(set(FB.DENY_TEXTS)), 10)
        for i in range(60):
            self.b.handle(msg(f"om_s{i}", "在吗", sender="ou_other"))
        texts = {r["text"] for r in self.w.replies}
        self.assertTrue(texts <= set(FB.DENY_TEXTS))
        self.assertGreater(len(texts), 1)  # 不是固定一句
        self.assertEqual(self.w.writes, [])

    def test_stranger_in_group_main_chat_is_refused_without_opening_topic(self) -> None:
        # 群主聊天区里同事 @ 机器人：拒绝话术普通回复，不能凭空开出话题；本来就在话题里才留在话题内回
        bot = [{"id": BOT}]
        self.b.handle(msg("om_1", "在吗", sender="ou_other", chat="oc_g", chat_type="group", mentions=bot))
        self.assertIn(self.w.replies[-1]["text"], FB.DENY_TEXTS)
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.b.handle(msg("om_2", "在吗", sender="ou_other", chat="oc_g", chat_type="group", mentions=bot,
                          thread="omt_x", root="om_root"))
        self.assertIn(self.w.replies[-1]["text"], FB.DENY_TEXTS)
        self.assertTrue(self.w.replies[-1]["in_thread"])

    def test_group_model_unavailable_reports_each_unprocessed_message(self) -> None:
        bot = [{"id": BOT}]
        self.b.handle(msg("om_1", "你叫什么名字？", chat="oc_g", chat_type="group", mentions=bot))
        self.b.handle(msg("om_2", "在吗", chat="oc_g", chat_type="group", mentions=bot))
        self.assertEqual(len(self.w.replies), 2)
        self.assertTrue(all("尚未新建或启动" in reply["text"] for reply in self.w.replies))
        self.assertEqual(self.w.writes, [])

    def test_group_mention_of_bot_is_stripped(self) -> None:
        # 原始接口格式：占位符 + 机器人 open_id
        self.b.handle(msg("om_1", "@_user_1 需求：群里提的", mentions=[{"key": "@_user_1", "id": BOT, "name": "交付助手"}]))
        # lark-cli 事件实际格式（2026-11-02 实测）：content 已渲染成名字，机器人 id 是应用 ID
        self.b.handle(msg("om_2", "@交付助手-试点 需求：事件格式",
                          mentions=[{"key": "@_user_1", "id": "cli_abc", "name": "交付助手-试点"}]))
        titles = [w[2]["title"] for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(titles, ["群里提的", "事件格式"])

    def test_group_message_without_bot_mention_gets_no_reply(self) -> None:
        # 开了群消息权限后，群里所有话都会推过来：同事闲聊、本人没 @ 的话都不能回复或写 GitLab
        self.b.handle(msg("om_1", "导出又挂了", sender="ou_other", chat="oc_g", chat_type="group"))
        self.b.handle(msg("om_2", "需求：顺手提一个", chat="oc_g", chat_type="group"))
        self.b.handle(msg("om_3", "@小王 你看下", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_2", "id": "ou_x", "name": "小王"}]))
        self.assertEqual(self.w.replies, [])
        self.assertEqual(self.w.writes, [])
        self.b.handle(msg("om_4", "@交付助手-试点 需求：这次 @ 了", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": "cli_abc", "name": "交付助手-试点"}]))
        self.assertEqual([w[2]["title"] for w in self.w.writes if w[1].endswith("/issues")], ["这次 @ 了"])

    def test_cross_project_bind_by_qualified_ref_and_url_and_archived_reject(self) -> None:
        self.w.projects["backend/api"] = {"path_with_namespace": "backend/api", "archived": False}
        self.w.projects["legacy/old"] = {"path_with_namespace": "legacy/old", "archived": True}
        self.w.extra_issues[("backend/api", 99)] = {"iid": 99, "title": "跨项目接口", "state": "opened", "notes": []}
        self.w.extra_issues[("backend/api", 100)] = {"iid": 100, "title": "跨项目链接", "state": "opened", "notes": []}
        self.w.extra_issues[("legacy/old", 5)] = {"iid": 5, "title": "归档单", "state": "opened", "notes": []}
        url99 = "https://git.example.com/backend/api/-/issues/99"
        url100 = "https://git.example.com/backend/api/-/issues/100"
        url5 = "https://git.example.com/legacy/old/-/issues/5"
        self.b.handle(msg("om_q1", "backend/api#99 帮忙看下"))
        self.assertEqual(self.b.secretary.state["followed"][url99]["project"], "backend/api")
        self.assertEqual(self.b.secretary.state["followed"][url99]["iid"], 99)
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.assertIn("backend/api#99", self.w.replies[-1]["text"])
        self.b.handle(msg("om_q2", "https://git.example.com/backend/api/-/issues/100 也看看"))
        self.assertEqual(self.b.secretary.state["followed"][url100]["project"], "backend/api")
        self.assertEqual(self.b.secretary.state["followed"][url100]["iid"], 100)
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.b.handle(msg("om_q3", "legacy/old#5 看看"))
        self.assertNotIn(url5, self.b.secretary.state["followed"])
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.assertIn("已归档或机器人没有权限", self.w.replies[-1]["text"])
        self.assertEqual(self.b.handle(msg("om_g", "群里闲聊", sender="ou_other", chat="oc_g", chat_type="group")), None)
        self.assertFalse((Path(self.tmp.name) / "proactive-feishu-queue.jsonl").exists())

    def test_other_people_mentioned_keep_their_name(self) -> None:
        self.b.handle(msg("om_1", "需求：让 @_user_2 看下", mentions=[{"key": "@_user_2", "id": "ou_x", "name": "小王"}]))
        self.assertEqual(self.w.writes[0][2]["title"], "让 @小王 看下")

    def test_catch_up_skips_unreadable_group_and_unmentioned_group_messages(self) -> None:
        self.b.handle(msg("om_g1", "@交付助手-试点 #7 看下", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": "cli_abc", "name": "交付助手-试点"}]))
        self.state["chats"]["oc_g2"] = 1
        self.state["group_chats"].append("oc_g2")
        self.w.unreadable_chats.add("oc_g2")
        sender = {"id": ME, "name": "彭嘉辉", "sender_type": "user"}
        self.w.history["oc_g"] = [
            {"message_id": "om_g2", "chat_id": "oc_g", "content": "群里闲聊", "sender": sender},
            {"message_id": "om_g3", "chat_id": "oc_g", "content": "@交付助手-试点 需求：补漏到的", "sender": sender,
             "mentions": [{"key": "@_user_1", "id": "cli_abc", "name": "交付助手-试点"}]}]
        self.b.catch_up()  # oc_g2 读不到（230027 无权限）不应中断，也不误删该群
        self.assertIn("oc_g2", self.state["chats"])
        titles = [w[2]["title"] for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(titles, ["补漏到的"])
        self.assertFalse(any("用法" in r["text"] for r in self.w.replies))

    def test_catch_up_retires_chat_after_230002_out_of_chat(self) -> None:
        # 机器人被移出群聊（230002）属于永久不可达：自动从 chats/group_chats/cursors 摘除并关闭关联话题。
        self.b.handle(msg("om_gone", "@交付助手-试点 #7 看下", chat="oc_gone", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": "cli_abc", "name": "交付助手-试点"}]))
        self.assertIn("oc_gone", self.state["chats"])
        self.assertIn("oc_gone", self.state["group_chats"])
        self.assertFalse(self.state["threads"]["om_gone"]["closed"])
        self.w.retired_chats.add("oc_gone")

        self.b.catch_up()
        self.assertNotIn("oc_gone", self.state["chats"])
        self.assertNotIn("oc_gone", self.state["group_chats"])
        self.assertNotIn("chat:oc_gone", self.state["history_cursors"])
        self.assertNotIn("thread:om_gone", self.state["history_cursors"])
        self.assertTrue(self.state["threads"]["om_gone"]["closed"])

    def test_model_unavailable_in_unknown_thread_does_not_create_task(self) -> None:
        self.b.handle(msg("om_2", "这是啥", root="om_unknown", thread="omt_unknown"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.state["threads"], {})
        self.assertEqual([r["to"] for r in self.w.replies], ["om_2"])

    def test_quote_reply_to_image_makes_one_thread_with_image(self) -> None:
        # 私聊先单独发图，再对图引用回复写「需求：…」：普通回复不建话题，引用回执即可继续，评论经秘书推回私聊
        self.w.messages["om_img"] = "[Image: img_v3_abc-1]"
        self.b.handle(msg("om_img", "[Image: img_v3_abc-1]"))
        hint = self.w.replies[-1]
        self.assertFalse(hint["in_thread"])  # 提示不开话题
        self.b.handle(msg("om_req", "需求：测试环境报这个错，帮忙排查", root="om_img", reply_to="om_img"))
        create = [w for w in self.w.writes if w[1].endswith("/issues")][0]
        self.assertEqual(create[2]["title"], "测试环境报这个错，帮忙排查")
        self.assertIn("![img_v3_abc-1.jpg](/uploads/x/img_v3_abc-1.jpg)", create[2]["description"])
        self.assertEqual(len(self.w.downloads), 1)  # 待用图和被回复的图是同一张，只搬一次
        self.assertEqual(self.state["threads"], {})
        self.assertFalse(self.w.replies[-1]["in_thread"])
        receipt_mid = f"om_r{len(self.w.replies)}"
        # 在私聊引用机器人回执补充说明，不重复搬运图片，直接转交 #8
        self.b.handle(msg("om_more", "补充：只在测试环境", reply_to=receipt_mid))
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent 补充：只在测试环境\n\n_（来自飞书秘书）_")
        self.w.gitlab_comment(8, "看了，是权限问题")
        self.b.secretary.poll()
        self.assertEqual(self.w.sent[-1]["chat"], "oc_1")
        self.assertIn("看了，是权限问题", self.w.sent[-1]["text"])

        # 群聊中先引用图再建单，仍然创建群内话题并按 thread_id 找回
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.w.messages["om_g_img"] = "[Image: img_v3_g1]"
        self.b.handle(msg("om_g_req", "需求：群里看这个报错", root="om_g_img", reply_to="om_g_img",
                          chat="oc_g", chat_type="group", mentions=bot))
        self.assertEqual(self.state["thread_ids"], {"omt_om_g_req": "om_g_req"})
        self.b.handle(msg("om_g_more", "补充：群里也有", root="om_g_img", thread="omt_om_g_req",
                          chat="oc_g", chat_type="group", mentions=bot))
        self.assertEqual(self.w.writes[-1][2]["body"], "补充：群里也有\n\n_（来自飞书）_")

    def test_lone_image_is_attached_to_next_requirement_within_ten_minutes(self) -> None:
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        self.b.handle(msg("om_img", "[Image: img_v3_a]"))
        self.b.handle(msg("om_req", "需求：看下这个报错"))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][-1][2]["description"]
        self.assertIn("img_v3_a.jpg", desc)
        self.b.handle(msg("om_img2", "[Image: img_v3_b]"))
        clock[0] += 601
        self.b.handle(msg("om_req2", "需求：另一件事"))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][-1][2]["description"]
        self.assertNotIn("img_v3_b", desc)

    def test_image_reply_in_linked_thread_becomes_comment_with_image(self) -> None:
        # 群聊话题内纯图片回复直接写成评论
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_1", "需求：做个东西", chat="oc_group", chat_type="group", mentions=bot))
        self.b.handle(msg("om_2", "[Image: img_v3_zz]", root="om_1", chat="oc_group", chat_type="group", mentions=bot))
        body = self.w.writes[-1][2]["body"]
        self.assertTrue(body.startswith("![img_v3_zz.jpg]"))
        self.assertNotIn("[Image:", body)

        # 私聊引用已建单消息回复纯图片也直接转交对应 issue
        self.b.handle(msg("om_p1", "需求：私聊做个东西"))
        self.b.handle(msg("om_p2", "[Image: img_v3_p2]", reply_to="om_p1"))
        pbody = self.w.writes[-1][2]["body"]
        self.assertIn("![img_v3_p2.jpg]", pbody)
        self.assertNotIn("[Image:", pbody)
        self.assertFalse(self.w.replies[-1]["in_thread"])

    def test_image_download_failure_still_creates_issue(self) -> None:
        self.w.broken_images.add("img_v3_bad")
        self.b.handle(msg("om_1", "需求：看图 [Image: img_v3_bad]"))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][0][2]["description"]
        self.assertIn("没搬过来", desc)
        self.assertEqual(self.uploads, [])

    def test_file_root_then_demand_in_its_thread_carries_the_file(self) -> None:
        # 2026-11-04 实测（#459）：先单独发 zip，再在这条文件下面「回复话题」写「需求：…」，zip 曾被丢掉
        zip_tag = '<file key="file_v3_00174_zip" name="历史面板 · 可交互-html.zip"/>'
        self.w.messages["om_zip"] = zip_tag
        self.b.handle(msg("om_zip", zip_tag))
        hint = self.w.replies[-1]
        self.assertIn("收到附件", hint["text"])
        self.assertFalse(hint["in_thread"])
        self.b.handle(msg("om_req", "需求：按照交互设计优化画布快照交互效果", root="om_zip", thread="omt_zip"))
        create = [w for w in self.w.writes if w[1].endswith("/issues")][0]
        self.assertEqual(create[2]["title"], "按照交互设计优化画布快照交互效果")
        self.assertIn("历史面板 · 可交互-html.zip", create[2]["description"])
        self.assertEqual(self.w.downloads, [("om_zip", "file_v3_00174_zip", "file", "历史面板 · 可交互-html.zip")])
        self.assertEqual(self.uploads, [("frontend/web-v1", "历史面板 · 可交互-html.zip")])
        self.assertEqual(list(self.b.media_dir.iterdir()), [])  # 中转文件搬完就删

    def test_quoted_group_demand_keeps_text_and_attachment_once(self) -> None:
        self.w.messages["om_report"] = "邮箱出现在注册网址里\n点 Continue 后发生 [Image: img_quote]"
        bot = [{"id": BOT, "key": "@_user_1", "name": "嘉辉的Agent"}]
        self.b.handle(msg("om_req", "需求：修复这个小 bug", root="om_report", reply_to="om_report",
                          chat="oc_g", chat_type="group", mentions=bot))
        fields = next(w[2] for w in self.w.writes if w[1].endswith("/issues"))
        self.assertEqual(fields["title"], "修复这个小 bug")
        self.assertEqual(fields["description"].count("邮箱出现在注册网址里"), 1)
        self.assertIn("点 Continue 后发生", fields["description"])
        self.assertIn("![img_quote.jpg](/uploads/x/img_quote.jpg)", fields["description"])
        self.assertEqual(self.w.downloads, [("om_report", "img_quote")])

    def test_demand_recovers_quote_relationship_missing_from_compact_message(self) -> None:
        self.w.raw_messages["om_req"] = {"message_id": "om_req", "parent_id": "om_report",
                                        "root_id": "om_report"}
        self.w.messages["om_report"] = "邮箱不应出现在网址里"
        # 历史 mget 只保留正文和新话题号，原引用仍由原生接口提供。
        self.b.handle(msg("om_req", "需求：修这个", thread="omt_new"))
        fields = next(w[2] for w in self.w.writes if w[1].endswith("/issues"))
        self.assertIn("邮箱不应出现在网址里", fields["description"])

    def test_binding_existing_issue_carries_quoted_text(self) -> None:
        self.w.messages["om_report"] = "上传后图片是空白"
        self.b.handle(msg("om_bind", "#7 排查这条", root="om_report", reply_to="om_report"))
        self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
        self.assertIn("上传后图片是空白", self.w.issues[7]["notes"][-1]["body"])

    def test_follow_up_carries_selected_reply_without_reuploading_root(self) -> None:
        self.b.handle(msg("om_root", "需求：图片问题 [Image: img_root]"))
        self.w.messages["om_detail"] = "只在点击撤销后失败 [Image: img_detail]"
        self.b.handle(msg("om_reply", "请看这条", root="om_root", reply_to="om_detail"))
        body = self.w.issues[8]["notes"][-1]["body"]
        self.assertIn("只在点击撤销后失败", body)
        self.assertIn("img_detail.jpg", body)
        self.assertNotIn("img_root", body)
        self.assertEqual(self.w.downloads, [("om_root", "img_root"), ("om_detail", "img_detail")])

    def test_unreadable_quote_is_reported_instead_of_silently_dropped(self) -> None:
        self.w.unreadable_messages.add("om_report")
        self.b.handle(msg("om_req", "需求：修这个", root="om_report", reply_to="om_report"))
        fields = next(w[2] for w in self.w.writes if w[1].endswith("/issues"))
        self.assertIn("引用", fields["description"])
        self.assertIn("未能读取", fields["description"])

    def test_follow_up_slash_command_is_not_polluted_by_quote(self) -> None:
        # 私聊引用发 /go 不被其他引用正文污染
        self.b.handle(msg("om_root", "需求：图片问题"))
        self.w.messages["om_detail"] = "这条不是指令参数"
        self.b.handle(msg("om_go", "/go", root="om_root", reply_to="om_detail"))
        self.assertEqual(self.w.issues[8]["notes"][-1]["body"], "@pjhagent /go")

        # 群聊话题内发 /go 保持裸指令不被引用正文污染
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_g_root", "需求：群里图片问题", chat="oc_g", chat_type="group", mentions=bot))
        self.b.handle(msg("om_g_go", "/go", root="om_g_root", reply_to="om_detail",
                          chat="oc_g", chat_type="group", mentions=bot))
        self.assertEqual(self.w.issues[9]["notes"][-1]["body"], "/go")

    def test_raw_parent_id_in_event_keeps_quoted_content(self) -> None:
        self.w.messages["om_report"] = "按钮点不动"
        event = msg("om_req", "需求：处理这个")
        event["parent_id"] = "om_report"
        self.b.handle(FB.normalize_event(event))
        fields = next(w[2] for w in self.w.writes if w[1].endswith("/issues"))
        self.assertIn("按钮点不动", fields["description"])

    def test_selected_quote_survives_thread_context_truncation(self) -> None:
        self.w.messages["om_early"] = "必须保留的直接引用"
        self.w.threads["omt_old"] = [
            {"message_id": "om_early", "content": self.w.messages["om_early"],
             "sender": {"id": ME, "name": "同事", "sender_type": "user"}},
            {"message_id": "om_later", "content": "后续讨论" * FB.CONTEXT_TEXT_CAP,
             "sender": {"id": ME, "name": "同事", "sender_type": "user"}},
            {"message_id": "om_req", "content": "需求：修这个"},
        ]
        self.b.handle(msg("om_req", "需求：修这个", root="om_early", reply_to="om_early", thread="omt_old"))
        fields = next(w[2] for w in self.w.writes if w[1].endswith("/issues"))
        self.assertEqual(fields["description"].count("必须保留的直接引用"), 1)

    def test_private_relay_recovers_quoted_request_and_keeps_its_text(self) -> None:
        self.b.secretary.learn("oc_1")
        self.state["secretary"]["msgs"]["om_agent"] = "https://git.example.com/frontend/web-v1/-/issues/7"
        self.w.messages["om_agent"] = "原问题是保存后图片消失"
        self.w.raw_messages["om_reply"] = {"message_id": "om_reply", "parent_id": "om_agent", "root_id": "om_agent"}
        self.b.handle(msg("om_reply", "按这个修"))
        body = self.w.issues[7]["notes"][-1]["body"]
        self.assertIn("按这个修", body)
        self.assertIn("原问题是保存后图片消失", body)

    def test_quoted_bot_relay_of_gitlab_note_becomes_link(self) -> None:
        self.b.secretary.learn("oc_1")
        note = "https://git.example.com/frontend/web-v1/-/issues/7#note_71"
        self.state["secretary"]["msgs"]["om_agent"] = "https://git.example.com/frontend/web-v1/-/issues/7"
        self.w.messages["om_agent"] = f"**[#7]({note}) 旧单**\n@pengjh 很长的调度者原文，接收方能直接打开"
        self.w.message_senders["om_agent"] = {"id": "cli_x", "sender_type": "app"}
        self.w.raw_messages["om_reply"] = {"message_id": "om_reply", "parent_id": "om_agent", "root_id": "om_agent"}
        self.b.handle(msg("om_reply", "按这个修"))
        body = self.w.issues[7]["notes"][-1]["body"]
        self.assertIn("按这个修", body)
        self.assertIn(f"**引用的消息**：{note}", body)
        self.assertNotIn("很长的调度者原文", body)
    def test_demand_in_someone_elses_thread_carries_earlier_text(self) -> None:
        # 2026-11-12 实测（#479）：同事在话题里描述问题，我回「需求：处理这个问题」，问题描述曾被丢掉
        def item(mid, text, name, sender_type="user", sender="ou_qi", mentions=None):
            return {"message_id": mid, "chat_id": "oc_g", "content": text, "create_time": "2026-11-12 19:20",
                    "mentions": mentions or [], "thread_id": "omt_q",
                    "sender": {"id": sender, "name": name, "sender_type": sender_type}}
        bot = [{"id": BOT, "key": "@_user_1", "name": "嘉辉的Agent"}]
        self.w.messages["om_q"] = "@嘉辉的Agent \n![Image](img_v3_q)\n组织管理员看不到所有团队"
        self.w.threads["omt_q"] = [
            item("om_q", self.w.messages["om_q"], "祁子德", mentions=bot),
            item("om_deny", "你 @ 我也没用", "嘉辉的Agent", sender_type="app", sender="cli_x"),
            item("om_s", "第二行补充\n附图 [Image: img_v3_s]", "施楚宇"),
            item("om_req", "@嘉辉的Agent 需求：处理这个问题", "彭嘉辉", sender=ME, mentions=bot),
            item("om_later", "这条在需求之后", "施楚宇"),
        ]
        self.b.handle(msg("om_req", "需求：处理这个问题", root="om_q", thread="omt_q", chat="oc_g",
                          chat_type="group", mentions=bot))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][0][2]["description"]
        self.assertTrue(desc.startswith("处理这个问题\n\n**话题里的前文**"))
        self.assertIn("> **祁子德**（2026-11-12 19:20）：组织管理员看不到所有团队 [图片]", desc)
        self.assertIn("> **施楚宇**（2026-11-12 19:20）：第二行补充\n> 附图 [图片]", desc)
        self.assertNotIn("嘉辉的Agent", desc)
        self.assertNotIn("你 @ 我也没用", desc)
        self.assertNotIn("这条在需求之后", desc)
        self.assertEqual(desc.count("处理这个问题"), 1)
        self.assertEqual(sorted(self.w.downloads), [("om_q", "img_v3_q"), ("om_s", "img_v3_s")])
        self.assertLess(desc.index("**话题里的前文**"), desc.index("![img_v3_q.jpg]"))

    def test_unreadable_thread_still_creates_issue(self) -> None:
        self.w.unreadable_threads.add("omt_x")
        self.b.handle(msg("om_req", "需求：看下这个", root="om_root", thread="omt_x"))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][0][2]["description"]
        self.assertTrue(desc.startswith("看下这个\n\n---"))
        self.assertIn("#8", self.w.replies[-1]["text"])

    def test_any_file_kind_in_thread_reply_becomes_comment(self) -> None:
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_1", "需求：做个东西", chat="oc_group", chat_type="group", mentions=bot))
        text = ('设计稿 <file key="file_a" name="a&amp;b.fig"/> 录屏 <video key="file_v" name="demo.mp4"/> '
                '<audio key="file_s" duration="3s"/>')
        self.b.handle(msg("om_2", text, root="om_1", chat="oc_group", chat_type="group", mentions=bot))
        body = self.w.writes[-1][2]["body"]
        self.assertTrue(body.startswith("设计稿  录屏"))
        self.assertNotIn("<file", body)
        self.assertEqual([u[1] for u in self.uploads], ["a&b.fig", "demo.mp4", "file_s"])
        self.assertEqual({d[2] for d in self.w.downloads}, {"file"})

    def test_file_download_failure_names_the_file(self) -> None:
        self.w.broken_images.add("file_bad")
        self.b.handle(msg("om_1", '需求：看附件 <file key="file_bad" name="稿子.zip"/>'))
        desc = [w for w in self.w.writes if w[1].endswith("/issues")][0][2]["description"]
        self.assertIn("有一个文件「稿子.zip」没搬过来", desc)
        self.assertTrue(desc.startswith("看附件"))

    def test_attachment_parsing(self) -> None:
        text = ('![Image](img_v3_h) <folder key="file_d" name="assets" child_count="1">'
                '<file key="file_c" name="../x/.env"/></folder> [Image: img_v3_e]')
        self.assertEqual([(a["key"], a["kind"]) for a in FB.find_attachments(text)],
                         [("img_v3_h", "image"), ("file_c", "file"), ("img_v3_e", "image")])
        self.assertEqual(FB.strip_attachments(text), "")
        self.assertEqual(FB.safe_filename("../x/.env", "k"), "env")
        self.assertEqual(FB.safe_filename("", "k"), "k")

    def test_history_normalization(self) -> None:
        item = {"message_id": "om_9", "chat_id": "oc_1", "content": "hi", "create_time": "2026-11-02 15:34",
                "sender": {"id": ME, "name": "彭嘉辉", "sender_type": "user"}}
        n = FB.normalize_history(item, default_root="om_1")
        self.assertEqual((n["sender_type"], n["root_id"], n["sender_name"]), ("user", "om_1", "彭嘉辉"))
        bot = FB.normalize_history({"message_id": "om_8", "sender": {"id": "cli_x", "id_type": "app_id"}})
        self.assertEqual(bot["sender_type"], "bot")

    def test_explicit_commands_do_not_call_natural_classifier(self):
        def forbidden(*args, **kwargs):
            self.fail("显式指令不能交给模型改写")

        self.b.secretary.run_agent_turn = forbidden
        self.b.handle(msg("om_bind", "#7"))
        self.b.handle(msg("om_go", "/go debug", root="om_bind"))
        self.assertEqual(self.w.issues[7]["notes"][-1]["body"], "@pjhagent /go debug")

    def test_background_broadcast_does_not_change_recent_user_focus(self):
        self.b.handle(msg("om_bind", "#7"))
        before = json.loads(json.dumps(self.state["recent_targets"]))
        self.b.handle(msg("om_broadcast", "#8 任务完成", sender=BOT, sender_type="bot"))
        self.assertEqual(self.state["recent_targets"], before)
        recent = self.b.recent_targets(msg("om_next", "刚才那个"))
        self.assertEqual([(i["iid"], i["title"]) for i in recent], [(7, "旧单")])
        self.b.now = lambda: 1_001_801.0
        self.assertEqual(self.b.recent_targets(msg("om_later", "刚才那个")), [])

    def test_linked_closed_task_never_reopens_on_model_failure(self):
        self.b.handle(msg("om_bind", "#7"))
        self.w.issues[7]["state"] = "closed"
        self.b.handle(msg("om_resume", "继续修复", root="om_bind"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("已关闭", self.w.replies[-1]["text"])

    def test_hot_reload_detects_dependency_update_and_rejects_broken_syntax(self):
        import os
        with tempfile.TemporaryDirectory(prefix="hwf-fb-reload-") as tmp:
            root = Path(tmp)
            fb_py = root / "feishu-bridge.py"
            sec_py = root / "secretary.py"
            fb_py.write_text("a = 1\n", encoding="utf-8")
            sec_py.write_text("b = 2\n", encoding="utf-8")
            paths = (fb_py, sec_py)
            base = FB.snapshot_mtimes(paths)
            self.assertEqual(FB.reloadable_changes(base, paths), [])

            sec_py.write_text("def bad(:\n", encoding="utf-8")
            t1 = base[sec_py] + 1_000_000
            os.utime(sec_py, ns=(t1, t1))
            self.assertEqual(FB.reloadable_changes(base, paths), [])

            sec_py.write_text("b = 3\n", encoding="utf-8")
            os.utime(sec_py, ns=(t1 + 2_000_000, t1 + 2_000_000))
            self.assertEqual(FB.reloadable_changes(base, paths), [sec_py])

    def test_hot_reload_rejects_missing_entry_or_import_error_and_verifies_real_targets(self):
        import os
        from unittest.mock import patch
        from hwf_core.io import verify_reload_targets
        with tempfile.TemporaryDirectory(prefix="hwf-fb-verify-") as tmp:
            root = Path(tmp)
            fb_py = root / "feishu-bridge.py"
            sec_py = root / "secretary.py"
            fb_py.write_text("class Bridge:\n    def poll_gitlab(self): pass\n", encoding="utf-8")
            sec_py.write_text("class Secretary:\n    def poll(self): pass\n", encoding="utf-8")
            paths = (fb_py, sec_py)
            verify = ((fb_py, ("Bridge.poll_gitlab",)), (sec_py, ("Secretary.poll",)))
            base = FB.snapshot_mtimes(paths)
            logs: list[str] = []

            # secretary.py 语法合法但缺 Secretary.poll → 拦下不重载。
            sec_py.write_text("class Secretary:\n    pass\n", encoding="utf-8")
            t1 = base[sec_py] + 1_000_000
            os.utime(sec_py, ns=(t1, t1))
            with patch.object(FB, "log", side_effect=logs.append):
                self.assertEqual(FB.reloadable_changes(base, paths, verify=verify), [])
            self.assertTrue(any("Secretary" in m and "poll" in m for m in logs), logs)

            # 修好后自动放行重载。
            sec_py.write_text("class Secretary:\n    def poll(self): return 1\n", encoding="utf-8")
            os.utime(sec_py, ns=(t1 + 2_000_000, t1 + 2_000_000))
            self.assertEqual(FB.reloadable_changes(base, paths, verify=verify), [sec_py])

        self.assertIsNone(verify_reload_targets(FB.reload_targets()))

    def test_closed_issue_prunes_thread_cursor_and_stale_open_thread_archives_and_resumes(self):
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        self.b.handle(msg("om_c", "#7", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": BOT, "name": "Bot"}]))
        self.b.handle(msg("om_s", "需求：长期挂起的话题测试", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": BOT, "name": "Bot"}]))
        self.state["history_cursors"]["thread:om_c"] = 999_000_000
        self.state["history_cursors"]["thread:om_s"] = 999_000_000

        # 关单后 poll_gitlab 标记话题关闭并清掉 thread 补漏游标。
        self.w.issues[7]["state"] = "closed"
        self.b.poll_gitlab()
        self.assertTrue(self.state["threads"]["om_c"]["closed"])
        self.assertNotIn("thread:om_c", self.state["history_cursors"])
        self.assertFalse(self.state["threads"]["om_s"]["closed"])

        # 超过 14 天无活动的话题自动归档停止轮询，并清掉补漏游标。
        clock[0] += (FB.STALE_THREAD_DAYS + 1) * 86400
        self.b.poll_gitlab()
        self.assertTrue(self.state["threads"]["om_s"]["closed"])
        self.assertTrue(self.state["threads"]["om_s"].get("archived_stale"))
        self.assertNotIn("thread:om_s", self.state["history_cursors"])

        # 用户后续在飞书话题实时回复且 GitLab 工单仍打开时，自动解除静默归档并转交评论。
        self.b.handle(msg("om_s_follow", "@Bot 补充一点上下文", root="om_s", chat="oc_g", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": BOT, "name": "Bot"}]))
        self.assertFalse(self.state["threads"]["om_s"]["closed"])
        self.assertNotIn("archived_stale", self.state["threads"]["om_s"])
        self.assertTrue(any("补充一点上下文" in n["body"] for n in self.w.issues[8]["notes"]))

    def test_poll_history_aborts_batch_on_transient_network_outage_and_backs_off(self):
        clock = [2_000_000.0]
        self.b.now = lambda: clock[0]
        self.state["chats"] = {"oc_1": 1_000, "oc_2": 1_000, "oc_3": 1_000}
        self.w.transient_net_chats.add("oc_1")

        # 首个群遇到 DNS/TLS 瞬时断网时立即中止本轮，不再把 oc_2/oc_3 连刷一遍，且按阶梯退避。
        self.b.history_requested.set()
        self.b.poll_history()
        self.assertEqual(self.w.chat_list_calls, ["oc_1"])
        self.assertEqual(self.b.next_history_poll, clock[0] + 60)

        clock[0] += 61
        self.b.poll_history()
        self.assertEqual(self.w.chat_list_calls, ["oc_1", "oc_1"])
        self.assertEqual(self.b.next_history_poll, clock[0] + 120)

        # 网络恢复后补读全部聊天并重置退避。
        self.w.transient_net_chats.clear()
        clock[0] += 121
        self.b.poll_history()
        self.assertEqual(self.w.chat_list_calls[-3:], ["oc_1", "oc_2", "oc_3"])
        self.assertEqual(self.b._history_tracker.consecutive_failures, 0)

    def test_poll_gitlab_closes_deleted_issue_404_without_blocking_other_threads(self):
        self.state["threads"] = {
            "om_del": {"project": "frontend/web-v1", "iid": 999, "chat_id": "oc_g", "last_note": 1, "closed": False},
            "om_ok": {"project": "frontend/web-v1", "iid": 7, "chat_id": "oc_g", "last_note": 70, "closed": False},
        }
        self.state["history_cursors"]["thread:om_del"] = 1000
        self.w.gitlab_comment(7, "后续正常回复")

        self.b.poll_gitlab()

        self.assertTrue(self.state["threads"]["om_del"]["closed"])
        self.assertNotIn("thread:om_del", self.state["history_cursors"])
        self.assertTrue(any("后续正常回复" in r["text"] for r in self.w.replies))

    def test_private_create_execution_pending_failure_reports_and_routes_retry(self) -> None:
        # 私聊直接 debug 开工建单成功、但紧接着写 /go debug 失败时：发普通提示（不建话题），并记住提示 ID 供直接回复补发
        real_run = self.b.run
        post_count = {"n": 0}

        def fail_second_post(cmd, **kwargs):
            if cmd[0] == "glab" and "POST" in cmd:
                post_count["n"] += 1
                if post_count["n"] == 2:
                    raise subprocess.TimeoutExpired(cmd, FB.CMD_TIMEOUT_S)
            return real_run(cmd, **kwargs)

        self.b.run = fail_second_post
        self.b.secretary.run_agent_turn = lambda *_a, **_k: json.dumps({
            "tool_calls": [{"name": "create_task", "args": {"title": "修导出报错", "mode": "debug"}}],
        }, ensure_ascii=False)
        self.b.handle(msg("om_dbg", "帮我修导出报错"))
        self.b.run = real_run

        self.assertEqual(self.state["threads"], {})
        self.assertEqual(len(self.w.replies), 1)
        self.assertFalse(self.w.replies[0]["in_thread"])
        self.assertIn("开始修复", self.w.replies[0]["text"])
        self.assertIn("不要重发需求", self.w.replies[0]["text"])
        hint_mid = "om_r1"
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertIn(f"[frontend/web-v1#8]({url8})", self.w.replies[0]["text"])
        self.assertEqual(self.b.secretary.state["msgs"].get(hint_mid), url8)

        # 直接引用提示消息回复 /go debug，补发开工指令到 #8
        self.b.handle(msg("om_retry_go", "/go debug", reply_to=hint_mid))
        self.assertEqual(self.w.issues[8]["notes"][-1]["body"], "@pjhagent /go debug")

    def test_legacy_private_thread_stays_compatible(self) -> None:
        # 历史遗留的私聊话题（升级前已存在 state["threads"] 中）仍兼容回复同步且不发双份
        self.b.secretary.learn("oc_1")
        self.state["threads"]["om_old"] = {
            "project": "frontend/web-v1", "iid": 7, "chat_id": "oc_1",
            "title": "旧单", "last_note": 70, "closed": False, "last_active_at": 1_000_000,
        }
        self.b.handle(msg("om_old_reply", "老话题里继续补充", root="om_old"))
        self.assertEqual(self.w.issues[7]["notes"][-1]["body"], "老话题里继续补充\n\n_（来自飞书）_")

        before_sent = len(self.w.sent)
        before_replies = len(self.w.replies)
        self.w.gitlab_comment(7, "老话题里的 Agent 答复")
        self.b.poll_gitlab()
        self.b.secretary.poll()
        self.assertEqual(len(self.w.sent) - before_sent, 1)
        self.assertIn("老话题里的 Agent 答复", self.w.sent[-1]["text"])
        self.assertEqual(len(self.w.replies), before_replies)

    def test_group_topic_redirects_other_issue_without_rebind_or_upload(self) -> None:
        bot = [{"id": BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_g7", "#7", chat="oc_group", chat_type="group", mentions=bot))
        writes_before = len(self.w.writes)
        downloads_before = len(self.w.downloads)
        self.b.handle(msg("om_other", "#8 顺便看看 [Image: img_no_upload]",
                          root="om_g7", chat="oc_group", chat_type="group", mentions=bot))
        self.assertEqual(len(self.w.writes), writes_before)
        self.assertEqual(len(self.w.downloads), downloads_before)
        self.assertEqual(self.state["threads"]["om_g7"]["iid"], 7)
        self.assertIn("仍关联 frontend/web-v1#7", self.w.replies[-1]["text"])
        self.assertIn("未转发", self.w.replies[-1]["text"])

    def test_lock_bridge_rejects_second_consumer(self) -> None:
        lock_state = Path(self.tmp.name) / "bridge-lock-test.json"
        lock = FB.lock_bridge(lock_state)
        self.addCleanup(lock.close)
        with self.assertRaises(FB.BridgeError):
            FB.lock_bridge(lock_state)

    def test_is_bot_mention_rejects_other_cli_bots(self) -> None:
        self.assertTrue(self.b.is_bot_mention({"id": BOT}))
        self.assertTrue(self.b.is_bot_mention({"id": "cli_abc"}))
        self.assertFalse(self.b.is_bot_mention({"id": "cli_other_bot"}))
        self.b.handle(msg("om_other_bot_at", "帮我看看", chat="oc_group", chat_type="group",
                          mentions=[{"key": "@_user_1", "id": "cli_other_bot", "name": "别的机器人"}]))
        self.assertEqual(self.w.replies, [])
        self.assertEqual(self.w.writes, [])

    def test_watched_scripts_includes_hwf_core_modules(self) -> None:
        names = {p.name for p in FB.watched_scripts()}
        self.assertIn("feishu-bridge.py", names)
        self.assertIn("io.py", names)
        self.assertIn("state_docs.py", names)

    def test_recalled_during_intent_classification_aborts_before_download_and_gitlab(self) -> None:
        url7 = self.b.issue_url("frontend/web-v1", 7)
        self.b.secretary.state["msgs"]["om_prev"] = url7

        def classify_then_recall(*_a, **_k):
            self.w.deleted_messages.add("om_recalled")
            return json.dumps({
                "tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "换位太敏感", "mode": "analyze"}}],
            }, ensure_ascii=False)

        self.b.secretary.run_agent_turn = classify_then_recall
        self.b.handle(msg("om_recalled", "[Image: img_1]\n换位太敏感", reply_to="om_prev"))
        self.assertEqual(self.w.downloads, [])
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.w.replies, [])
        self.assertEqual(self.state["recent_deliveries"], {})

    def test_recalled_mid_download_234003_aborts_instead_of_posting_broken_note(self) -> None:
        real_run = self.b.run

        def recall_on_download(cmd, **kwargs):
            if cmd[:3] == ["lark-cli", "im", "+messages-resources-download"]:
                self.w.deleted_messages.add("om_img_race")
            return real_run(cmd, **kwargs)

        self.b.run = recall_on_download
        self.b.handle(msg("om_img_race", "#7 看看这张图 [Image: img_race]"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.w.replies, [])

    def test_withdrawn_230011_on_receipt_reply_immediately_rolls_back_note(self) -> None:
        real_run = self.b.run

        def recall_after_post(cmd, **kwargs):
            res = real_run(cmd, **kwargs)
            if cmd[0] == "glab" and "-X" in cmd and cmd[cmd.index("-X") + 1] == "POST":
                self.w.deleted_messages.add("om_race_reply")
            return res

        self.b.run = recall_after_post
        self.b.handle(msg("om_race_reply", "#7 发错任务了"))
        self.assertEqual([n for n in self.w.issues[7]["notes"] if "发错任务了" in n["body"]], [])
        self.assertTrue(any(m == "DELETE" and "/notes/" in p for m, p, _, _ in self.w.writes))
        self.assertEqual(self.state["recent_deliveries"], {})
        self.assertTrue(any("已删除对应评论（调度者尚未收到）" in s["text"] for s in self.w.sent))

    def test_post_send_recall_watch_deletes_note_before_inbox_and_prunes_after_window(self) -> None:
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        self.b.handle(msg("om_fast", "#7 补充一点说明"))
        self.assertEqual(len(self.w.issues[7]["notes"]), 2)
        self.assertIn("om_fast", self.state["recent_deliveries"])

        # 未撤回前轮询不删评
        clock[0] += 5
        self.assertEqual(self.b.poll_recalls(), [])
        self.assertEqual(len(self.w.issues[7]["notes"]), 2)

        # 10 秒后撤回：5 秒内检出并删评，通知用户调度者尚未收到
        self.w.deleted_messages.add("om_fast")
        clock[0] += 5
        self.assertEqual(self.b.poll_recalls(), ["om_fast"])
        self.assertEqual(len(self.w.issues[7]["notes"]), 1)
        self.assertEqual(self.state["recent_deliveries"], {})
        self.assertTrue(any("已删除对应评论（调度者尚未收到）" in s["text"] for s in self.w.sent))

        # 超过观察窗（180s）自动清理，不再调用 mget
        self.b.handle(msg("om_old_ok", "#7 正常不会撤回"))
        self.w.mget_calls.clear()
        clock[0] += FB.RECALL_WATCH_S + 1
        self.assertEqual(self.b.poll_recalls(), [])
        self.assertEqual(self.state["recent_deliveries"], {})
        self.assertEqual(self.w.mget_calls, [])

    def test_post_send_recall_after_inbox_forwarded_notifies_live_scheduler_or_posts_fallback(self) -> None:
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        inbox_path = Path(self.tmp.name) / "state" / "gitlab-inbox.json"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        local_cfg = Path(self.tmp.name) / "gitlab-inbox.local.json"
        local_cfg.write_text(json.dumps({"projects": {"frontend/web-v1": "/repo/web-v1"}}), encoding="utf-8")

        # 场景 A：已转发且调度者在线 → 删除原评并直发 hc send 撤回通知，不额外留 GitLab 评论
        self.b.handle(msg("om_live", "#7 误发给在线调度"))
        nid_live = self.w.issues[7]["notes"][-1]["id"]
        inbox_path.write_text(json.dumps({"forwarded": [nid_live]}), encoding="utf-8")
        self.b.secretary.owner = lambda repo, url, **_k: {"task": "frontend-web-v1-7", "pane": "w1:p9", "live_pane": "w1:p9"}
        self.w.deleted_messages.add("om_live")
        clock[0] += 6
        self.b.poll_recalls()
        self.assertFalse(any(n["id"] == nid_live for n in self.w.issues[7]["notes"]))
        self.assertEqual(len(self.w.hc_sends), 1)
        self.assertEqual(self.w.hc_sends[0][0], "w1:p9")
        self.assertIn("撤回", self.w.hc_sends[0][1])
        self.assertFalse(any(FB._RECALL_NOTE_TAG in n["body"] for n in self.w.issues[7]["notes"]))
        self.assertTrue(any("已通知调度者忽略" in s["text"] for s in self.w.sent))

        # 场景 B：已转发但调度者不在线 → 删原评并补发带撤回标记的兜底评论
        self.b.handle(msg("om_offline", "#7 误发给离线调度"))
        nid_off = self.w.issues[7]["notes"][-1]["id"]
        inbox_path.write_text(json.dumps({"forwarded": [nid_live, nid_off]}), encoding="utf-8")
        self.b.secretary.owner = lambda repo, url, **_k: {"task": "frontend-web-v1-7", "pane": None, "live_pane": None}
        self.w.deleted_messages.add("om_offline")
        clock[0] += 6
        self.b.poll_recalls()
        self.assertFalse(any(n["id"] == nid_off for n in self.w.issues[7]["notes"]))
        retract_notes = [n for n in self.w.issues[7]["notes"] if FB._RECALL_NOTE_TAG in n["body"]]
        self.assertEqual(len(retract_notes), 1)
        self.assertIn(retract_notes[0]["id"], self.state["posted_notes"])

    def test_post_send_recall_closes_newly_created_issue_and_notifies_when_launched(self) -> None:
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        inbox_path = Path(self.tmp.name) / "state" / "gitlab-inbox.json"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        local_cfg = Path(self.tmp.name) / "gitlab-inbox.local.json"
        local_cfg.write_text(json.dumps({"projects": {"frontend/web-v1": "/repo/web-v1"}}), encoding="utf-8")

        # 1. 建单后收件箱尚未拉起 → 关单、去标签、删 /go 评论、清秘书跟踪
        self.b.secretary.run_agent_turn = lambda *_a, **_k: json.dumps({
            "tool_calls": [{"name": "create_task", "args": {"title": "误建交付单", "mode": "deliver"}}],
        }, ensure_ascii=False)
        self.b.handle(msg("om_new1", "帮我做个误建交付单"))
        url8 = self.b.issue_url("frontend/web-v1", 8)
        self.assertEqual(self.w.issues[8]["state"], "opened")
        self.assertEqual(len(self.w.issues[8]["notes"]), 1)
        self.w.deleted_messages.add("om_new1")
        clock[0] += 6
        self.b.poll_recalls()
        self.assertEqual(self.w.issues[8]["state"], "closed")
        self.assertEqual(self.w.issues[8]["notes"], [])
        self.assertNotIn(url8, self.b.secretary.state["issues"])
        self.assertNotIn(url8, self.b.secretary.state["followed"])
        self.assertTrue(any("已自动关闭该误建任务（调度者尚未启动）" in s["text"] for s in self.w.sent))

        # 2. 建单后收件箱已登记并启动 launch_pane → 关单并直接 hc send 通知停止
        self.b.handle(msg("om_new2", "帮我做个已启动误建单"))
        url9 = self.b.issue_url("frontend/web-v1", 9)
        inbox_path.write_text(json.dumps({"origins": {url9: {"project": "frontend/web-v1", "iid": 9, "launch_pane": "w2:p3"}}}), encoding="utf-8")
        self.b.secretary.owner = lambda repo, url, **_k: {}
        self.w.deleted_messages.add("om_new2")
        clock[0] += 6
        self.b.poll_recalls()
        self.assertEqual(self.w.issues[9]["state"], "closed")
        self.assertEqual(self.w.hc_sends[-1][0], "w2:p3")
        self.assertIn("已自动关闭", self.w.hc_sends[-1][1])
        self.assertTrue(any("已自动关闭该误建任务并通知调度者停止" in s["text"] for s in self.w.sent))

    def test_rollback_retries_on_transient_delete_error_without_duplicate_notice(self) -> None:
        clock = [1_000_000.0]
        self.b.now = lambda: clock[0]
        self.b.handle(msg("om_retry_del", "#7 临时删评失败重试"))
        self.w.deleted_messages.add("om_retry_del")
        self.w.delete_note_failures = 4  # 耗尽单次 DELETE 的 3 次重试，验证下轮 poll_recalls 续试
        clock[0] += 6
        self.b.poll_recalls()
        self.assertIn("om_retry_del", self.state["recent_deliveries"])
        self.assertTrue(self.state["recent_deliveries"]["om_retry_del"]["recalled"])
        self.assertEqual([s for s in self.w.sent if "撤回" in s["text"]], [])

        self.w.mget_calls.clear()
        clock[0] += 6
        self.b.poll_recalls()
        self.assertEqual(self.w.mget_calls, [])
        self.assertNotIn("om_retry_del", self.state["recent_deliveries"])
        self.assertEqual(len([s for s in self.w.sent if "已删除对应评论" in s["text"]]), 1)

    def test_history_thread_context_pending_images_and_intents_skip_recalled_messages(self) -> None:
        # 1. catch_up 补收跳过 deleted=True 历史消息
        self.state["chats"]["oc_1"] = 999_000_000
        self.w.history["oc_1"] = [{
            "message_id": "om_hist_del", "chat_id": "oc_1", "content": "[Invalid rich text JSON]",
            "deleted": True, "create_time": "999999000", "sender": {"id": ME, "sender_type": "user"},
        }]
        self.b.catch_up()
        self.assertEqual(self.w.writes, [])
        self.assertIn("om_hist_del", self.state["seen"])

        # 2. thread_context 跳过已撤回的话题前文
        self.w.threads["omt_1"] = [
            {"message_id": "om_t_del", "chat_id": "oc_g", "content": "[Invalid rich text JSON]",
             "deleted": True, "sender": {"id": ME, "sender_type": "user", "name": "彭嘉辉"}},
            {"message_id": "om_t_ok", "chat_id": "oc_g", "content": "正常前文",
             "deleted": False, "sender": {"id": ME, "sender_type": "user", "name": "彭嘉辉"}},
        ]
        ctx, _, _ = self.b.thread_context(msg("om_t_cur", "继续", chat="oc_g", chat_type="group", thread="omt_1"))
        self.assertIn("正常前文", ctx)
        self.assertNotIn("Invalid rich text", ctx)

        # 3. 暂存图片撤回后，后续文本消息不再附带该图片
        self.b.handle(msg("om_img_stash", "[Image: img_recalled_stash]"))
        self.assertEqual(len(self.state["pending_images"]["oc_1"]), 1)
        self.w.deleted_messages.add("om_img_stash")
        self.b.handle(msg("om_after_img", "#7 只发文字不带已撤回图"))
        self.assertEqual(self.w.downloads, [])
        self.assertNotIn("没搬过来", self.w.issues[7]["notes"][-1]["body"])

        # 4. 滑动窗口中上一条已撤回的用户消息，新消息不再带入该撤回原话
        self.b.secretary.run_agent_turn = lambda *_a, **_k: json.dumps({"reply": "请说明具体模块"}, ensure_ascii=False)
        self.b.handle(msg("om_clarify_old", "修一下那个问题"))
        self.w.deleted_messages.add("om_clarify_old")
        captured = []

        def capture_agent(material, **_k):
            captured.append(json.loads(material))
            return json.dumps({"reply": "好的"}, ensure_ascii=False)

        self.b.secretary.run_agent_turn = capture_agent
        self.b.handle(msg("om_fresh_after_clarify", "今天天气不错"))
        self.assertEqual(captured[-1]["current_message"], "今天天气不错")
        self.assertFalse(any("修一下那个问题" in e.get("text", "") for e in captured[-1]["recent_chat"]))
        self.assertEqual(self.state["pending_intents"], {})

    def test_batch_relay_partial_recall_rolls_back_first_target(self) -> None:
        self.w.issues[8] = {"iid": 8, "title": "任务8", "state": "opened", "notes": []}
        self.b.secretary.run_agent_turn = lambda *_a, **_k: json.dumps({
            "tool_calls": [
                {"name": "relay_to_task", "args": {"iid": 7, "message": "停一下", "mode": "analyze"}},
                {"name": "relay_to_task", "args": {"iid": 8, "message": "停一下", "mode": "analyze"}},
            ],
        }, ensure_ascii=False)
        real_run = self.b.run

        def recall_after_first_note(cmd, **kwargs):
            res = real_run(cmd, **kwargs)
            if cmd[0] == "glab" and "-X" in cmd and cmd[cmd.index("-X") + 1] == "POST" and "/issues/7/notes" in cmd[cmd.index("-X") + 2]:
                self.w.deleted_messages.add("om_batch_recalled")
            return res

        self.b.run = recall_after_first_note
        self.b.handle(msg("om_batch_recalled", "告诉 7 和 8 停一下"))
        self.assertEqual(len(self.w.issues[7]["notes"]), 1)  # 原本只有 #70，刚发的那条已回滚删除
        self.assertEqual(self.w.issues[8]["notes"], [])
        self.assertEqual(self.state["pending_intents"], {})
        self.assertTrue(any("已删除对应评论（调度者尚未收到）" in s["text"] for s in self.w.sent))

    def test_explicit_help_command_works_everywhere_without_forwarding_or_throttle(self) -> None:
        # 1. 私聊直接发 /help 与 /帮助 均返回结构化功能说明（包含当前版本号、@discuss、/取消跟踪、/help）
        self.b.handle(msg("om_help_1", "/help"))
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)
        self.assertIn("team-up 当前版本：", FB.HELP_TEXT)
        self.assertNotIn("team-up 当前版本：unknown", FB.HELP_TEXT)
        self.assertIn("team-up 当前版本：2.1.0", FB.format_help_text("2.1.0"))
        self.assertIn("@discuss", FB.HELP_TEXT)
        self.assertIn("/取消跟踪", FB.HELP_TEXT)
        self.assertIn("/help", FB.HELP_TEXT)

        self.b.handle(msg("om_help_zh", "/帮助"))
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)

        # 2. 私聊引用已有任务回执发 /help，直接返回帮助，绝不把 /help 转发为 GitLab 评论
        self.b.handle(msg("om_bind7_for_help", "#7 记一条上下文"))
        bind_reply_id = f"om_r{len(self.w.replies)}"
        notes_before = len(self.w.issues[7]["notes"])
        self.b.handle(msg("om_help_reply_task", "/help", reply_to=bind_reply_id))
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)
        self.assertEqual(len(self.w.issues[7]["notes"]), notes_before)

        # 3. 群聊已关联话题内发 @bot /help 且 10 分钟内连续发两次，均立即在话题内回复，不写 GitLab 也不被节流吞掉
        self.b.handle(msg("om_grp_bind", "#7 群里跟进", chat="oc_g", chat_type="group", mentions=[{"id": BOT}]))
        notes_before_grp = len(self.w.issues[7]["notes"])
        replies_before = len(self.w.replies)
        self.b.handle(msg("om_grp_help1", "/help", chat="oc_g", chat_type="group", root="om_grp_bind", thread="omt_grp_1", mentions=[{"id": BOT}]))
        self.b.handle(msg("om_grp_help2", "/help", chat="oc_g", chat_type="group", root="om_grp_bind", thread="omt_grp_1", mentions=[{"id": BOT}]))
        self.assertEqual(len(self.w.replies), replies_before + 2)
        self.assertEqual(self.w.replies[-2]["text"], FB.HELP_TEXT)
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)
        self.assertTrue(self.w.replies[-1]["in_thread"])
        self.assertEqual(len(self.w.issues[7]["notes"]), notes_before_grp)


if __name__ == "__main__":
    unittest.main()
