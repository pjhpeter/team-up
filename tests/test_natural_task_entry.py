"""自然语言任务入口：用真实桥路由，只替换模型进程和外部服务。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

SPEC = importlib.util.spec_from_file_location(
    "natural_bridge_shared", Path(__file__).resolve().parent / "test_feishu_bridge.py")
assert SPEC is not None and SPEC.loader is not None
TFB = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TFB
SPEC.loader.exec_module(TFB)
FB, msg, ME, BOT = TFB.FB, TFB.msg, TFB.ME, TFB.BOT


class NaturalEntryTest(unittest.TestCase):
    setUp = TFB.BridgeTest.setUp
    fake_upload = TFB.BridgeTest.fake_upload

    def _decision_to_agent(self, payload, action, mode, reply, issue):
        trace = payload.get("tool_trace") or []
        if trace:
            last = trace[-1]["result"]
            if not last.get("ok"):
                return {"reply": last.get("detail") or "处理未完成。"}
            if trace[-1]["call"]["name"] == "get_task_detail":
                if last.get("tracked"):
                    return {"reply": reply or last.get("title", "")}
                return {"tool_calls": [{"name": "relay_to_task", "args": {
                    "iid": issue, "message": payload["current_message"], "mode": "analyze",
                }}]}
            return {"reply": reply or "已处理。"}
        if action == "create":
            return {"tool_calls": [{"name": "create_task", "args": {"title": reply, "mode": mode}}]}
        if action == "relay":
            msg_text = payload["current_message"]
            if (pr := payload.get("pending_retry")) and pr.get("earlier_messages"):
                msg_text = "\n\n".join([*pr["earlier_messages"], msg_text])
            return {"tool_calls": [{"name": "relay_to_task", "args": {"iid": issue, "message": msg_text, "mode": mode}}]}
        if action == "answer" and issue is not None:
            return {"tool_calls": [{"name": "get_task_detail", "args": {"iid": issue}}]}
        return {"reply": reply or "好的。"}

    def model(self, action="create", mode="analyze", reply="", issue=None, *, reference=None, evidence=None):
        previous = self.w
        upload_count = len(self.uploads)
        self.prompts = []

        def run(cmd, **kwargs):
            if cmd[0] in ("omp", "pi"):
                self.prompts.append(cmd)
                payload = json.loads(cmd[-1])
                if not payload.get("tool_trace"):
                    self.assertEqual(len(self.uploads), upload_count, "分类前不能上传附件")
                result = self._decision_to_agent(payload, action, mode, reply, issue)
                event = {"type": "turn_end", "message": {"content": [
                    {"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(event, ensure_ascii=False), "")
            return previous(cmd, **kwargs)
        self.b.run = run

    def test_natural_bug_request_creates_issue_and_enters_debug_once(self):
        self.model(mode="debug")
        text = "帮我修这个bug：画布保存以后再次打开内容丢失"
        self.b.handle(msg("om_bug", text))
        self.b.handle(msg("om_bug", text))
        creates = [w for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)
        self.assertIn(text, creates[0][2]["description"])
        notes = [w[2]["body"] for w in self.w.writes if w[1].endswith("/notes")]
        self.assertTrue(any(body.startswith("/go debug") for body in notes), notes)
        self.assertTrue(all(w[3] for w in self.w.writes))
        self.assertIn("修复", self.w.replies[-1]["text"])

    def test_retry_in_thread_claims_colleague_request_with_full_prior_conversation(self):
        # 2026-11-18 #492：同事在群里提需求，用户在话题里只说「处理这个问题」，首次模型超时后「重试」
        self.model(reply="Cookie 弹窗缩小并自动接受")
        succeed = self.b.run
        failures = [1]

        def run(cmd, **kwargs):
            if cmd[0] in ("omp", "pi") and failures:
                failures.pop()
                return subprocess.CompletedProcess(cmd, 1, "", "")
            return succeed(cmd, **kwargs)
        self.b.run = run

        def item(mid, text, name, sender="ou_tj", sender_type="user"):
            return {"message_id": mid, "chat_id": "oc_g", "content": text, "create_time": "2026-11-18 18:19",
                    "thread_id": "omt_c", "sender": {"id": sender, "name": name, "sender_type": sender_type}}
        bot = [{"id": BOT, "key": "@_user_1", "name": "嘉辉的Agent"}]
        request = "处理一下这个弹窗吧，最多只弹一次，弄小一点，收在右下角"
        self.w.messages["om_tj"] = f"![Image](img_cookie)\n{request}"
        self.w.threads["omt_c"] = [
            item("om_tj", self.w.messages["om_tj"], "唐杰"),
            item("om_deny", "你 @ 我也没用", "嘉辉的Agent", sender="cli_x", sender_type="app"),
            item("om_early", "最早的补充：海外站也有", "钟超", sender="ou_zc"),
            item("om_long", "后续讨论" * FB.CONTEXT_TEXT_CAP, "钟超", sender="ou_zc"),
            item("om_a", "@_user_1 处理这个问题", "彭嘉辉", sender=ME),
            item("om_fail", "这次消息处理失败", "嘉辉的Agent", sender="cli_x", sender_type="app"),
            item("om_b", "@_user_1 重试", "彭嘉辉", sender=ME),
        ]
        for mid, text in (("om_a", "@_user_1 处理这个问题"), ("om_b", "@_user_1 重试")):
            self.b.handle(msg(mid, text, root="om_tj", reply_to="om_tj", thread="omt_c",
                              chat="oc_g", chat_type="group", mentions=bot))
        creates = [w[2] for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0]["title"], "Cookie 弹窗缩小并自动接受")
        desc = creates[0]["description"]
        self.assertEqual(desc.count(request), 1, desc)
        self.assertIn("最早的补充：海外站也有", desc)
        self.assertNotIn("更早的消息省略", desc)
        self.assertNotIn("同一次待澄清请求", desc)
        self.assertNotIn("此前的用户原话", desc)
        self.assertEqual(desc.count("处理这个问题"), 1, desc)
        self.assertEqual(self.w.downloads, [("om_tj", "img_cookie")])
        self.assertEqual(self.uploads, [("frontend/web-v1", "img_cookie.jpg")])


    def test_feature_request_defaults_to_analysis_in_mentioned_group(self):
        self.model()
        text = "我想在画布列表加一个按名称排序的功能"
        self.b.handle(msg("om_feature", text, chat="oc_g", chat_type="group", mentions=[{"id": BOT}]))
        self.assertEqual(len(self.w.writes), 1)
        self.assertEqual(self.w.writes[0][2]["title"], text)
        self.assertIn("只读分析", self.w.replies[-1]["text"])

    def test_natural_entry_keeps_allowlist_and_group_mention_gate(self):
        self.model(mode="debug")
        self.b.handle(msg("om_no_at", "帮我修bug", chat="oc_g", chat_type="group"))
        self.b.handle(msg("om_stranger", "帮我修bug", sender="ou_other"))
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.w.writes, [])

    def test_discussion_and_negation_only_reply_without_upload(self):
        self.model(action="answer", reply="好的，先讨论，不开工。")
        self.w.messages["om_quote"] = "帮我修这个 bug #7 [Image: img_quote]"
        self.b.handle(msg("om_discuss", "先别修，只讨论怎么做 [Image: img_current]", reply_to="om_quote"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.w.downloads, [])
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.w.replies[-1]["text"], "好的，先讨论，不开工。")
        self.assertIn("帮我修这个 bug #7", self.prompts[-1][-1])

    def quoted_message(self, mid, text, sender=BOT, sender_type="app"):
        previous = self.b.run

        def run(cmd, **kwargs):
            if cmd[:3] == ["lark-cli", "im", "+messages-mget"] \
                    and cmd[cmd.index("--message-ids") + 1] == mid:
                return TFB.ok({"ok": True, "data": {"messages": [{
                    "message_id": mid, "content": text,
                    "sender": {"id": sender, "sender_type": sender_type}}]}})
            return previous(cmd, **kwargs)

        self.b.run = run

    def test_unknown_bot_progress_reply_routes_pause_without_creating(self):
        self.w.issues[488] = {"iid": 488, "title": "进度任务", "state": "opened", "notes": []}
        self.model(action="relay", issue=488)
        self.quoted_message("om_progress", "#488 还在测试中。\n"
                            "https://git.example.com/frontend/web-v1/-/issues/488")
        text = "先暂停测试，测试环境在维护"
        self.b.handle(msg("om_pause", text, reply_to="om_progress"))
        self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
        body = self.w.issues[488]["notes"][-1]["body"]
        self.assertIn(text, body)
        self.assertNotIn("/go", body)

    def test_known_progress_reply_preserves_pause_and_attachment(self):
        self.model(action="relay", issue=7)
        self.state["secretary"]["msgs"]["om_progress"] = self.b.issue_url(self.b.project, 7)
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护 [Image: img_pause]",
                          reply_to="om_progress"))
        self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
        body = self.w.issues[7]["notes"][-1]["body"]
        self.assertIn("先暂停测试，测试环境在维护", body)
        self.assertIn("/uploads/x/img_pause.jpg", body)
        self.assertNotIn("/go", body)

    def test_quoted_task_without_trusted_unique_target_never_creates(self):
        url = self.b.issue_url(self.b.project, 7)
        cases = [
            ("user", url, ME, "user"),
            ("other_bot", url, "cli_other_bot", "app"),
            ("foreign_project", "https://git.example.com/other/project/-/issues/7", BOT, "app"),
            ("foreign_host", "https://elsewhere.example/frontend/web-v1/-/issues/7", BOT, "app"),
            ("multiple", url + " " + self.b.issue_url(self.b.project, 488), BOT, "app"),
            ("mixed_projects", url + " https://git.example.com/other/project/-/issues/7", BOT, "app"),
        ]
        self.model(mode="debug")
        for name, quoted, sender, sender_type in cases:
            with self.subTest(name=name):
                self.quoted_message("om_" + name, quoted, sender, sender_type)
                self.b.handle(msg("om_pause_" + name, "先暂停测试，测试环境在维护", reply_to="om_" + name))
                self.assertEqual(self.w.writes, [])
                self.assertIn("任务", self.w.replies[-1]["text"])

    def test_unreadable_task_reply_never_falls_back_to_create(self):
        self.model(mode="debug")
        self.w.unreadable_messages.add("om_missing")
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护", reply_to="om_missing"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("任务", self.w.replies[-1]["text"])

    def test_recovered_bot_reply_keeps_group_mention_gate(self):
        self.model(action="relay", issue=7)
        self.quoted_message("om_progress", self.b.issue_url(self.b.project, 7))
        self.b.handle(msg("om_no_at", "先暂停测试，测试环境在维护", chat="oc_g", chat_type="group",
                          reply_to="om_progress"))
        self.assertEqual(self.w.writes, [])
        self.b.handle(msg("om_at", "先暂停测试，测试环境在维护", chat="oc_g", chat_type="group",
                          mentions=[{"id": BOT}], reply_to="om_progress"))
        self.assertEqual(len(self.w.writes), 1)
        self.assertEqual(self.w.writes[0][1], "projects/frontend/web-v1/issues/7/notes")
        self.assertNotIn("/go", self.w.writes[0][2]["body"])

    def test_reply_recovers_raw_parent_and_verifies_current_cli_bot(self):
        self.b.cfg.pop("bot_open_id")
        self.model(action="relay", issue=7)
        self.quoted_message("om_progress", self.b.issue_url(self.b.project, 7), sender="cli_this_bot")
        previous = self.b.run
        identities = []

        def run(cmd, **kwargs):
            if cmd[:2] == ["lark-cli", "whoami"]:
                identities.append(cmd)
                return TFB.ok({"appId": "cli_this_bot", "identity": "bot", "available": True,
                               "tokenStatus": "ready"})
            return previous(cmd, **kwargs)

        self.b.run = run
        self.w.raw_messages["om_pause"] = {"message_id": "om_pause", "parent_id": "om_progress"}
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护"))
        self.b.handle(msg("om_again", "测试环境恢复之前不要继续", reply_to="om_progress"))
        self.assertEqual(len(identities), 1)
        self.assertEqual(len(self.w.writes), 2)
        self.assertTrue(all(w[1] == "projects/frontend/web-v1/issues/7/notes" for w in self.w.writes))
        self.assertTrue(all("/go" not in w[2]["body"] for w in self.w.writes))

    def test_missing_cli_identity_or_issue_cannot_create_from_reply(self):
        self.model(mode="debug")
        self.quoted_message("om_gone", self.b.issue_url(self.b.project, 999))
        self.b.handle(msg("om_pause_gone", "先暂停测试，测试环境在维护", reply_to="om_gone"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("尚未新建", self.w.replies[-1]["text"])
        self.b.cfg.pop("bot_open_id")
        self.quoted_message("om_unknown_bot", self.b.issue_url(self.b.project, 7), sender="cli_other")
        previous = self.b.run

        def run(cmd, **kwargs):
            if cmd[:2] == ["lark-cli", "whoami"]:
                return TFB.ok({"identity": "bot", "available": False})
            return previous(cmd, **kwargs)

        self.b.run = run
        self.b.handle(msg("om_pause_unknown", "先暂停测试，测试环境在维护", reply_to="om_unknown_bot"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("尚未新建", self.w.replies[-1]["text"])

    def test_natural_progress_reply_records_only_bot_reply_for_followup(self):
        url = self.b.issue_url(self.b.project, 488)
        self.w.issues[488] = {"iid": 488, "title": "进度任务", "state": "opened", "notes": []}
        self.state["secretary"]["issues"][url] = {"iid": 488, "project": self.b.project, "title": "进度任务"}
        self.model(action="answer", issue=488, reply="#488 仍在测试，尚未结束。")
        self.b.handle(msg("om_question_488", "488现在是什么进度？"))
        # 秘书在跟进 #488：问进度由秘书直接答，不给调度者发评论；只登记机器人的答复，供用户点「回复」续聊。
        self.assertNotIn("om_question_488", self.state["secretary"]["msgs"])
        self.assertEqual(self.w.writes, [])
        self.assertIn("仍在测试，尚未结束。", self.w.replies[-1]["text"])
        self.assertEqual(self.state["secretary"]["msgs"][f"om_r{len(self.w.replies)}"], url)

    def test_bare_quoted_task_number_is_not_permission_to_create(self):
        self.model(mode="debug")
        self.w.messages["om_bare"] = "#7 还在测试"
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护", reply_to="om_bare"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("尚未新建", self.w.replies[-1]["text"])

    def test_missing_reply_metadata_cannot_create(self):
        self.model(mode="debug")
        self.w.unreadable_messages.add("om_pause")
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("尚未新建", self.w.replies[-1]["text"])

    def test_recovered_reply_keeps_attachment_and_receipt_failure_truthful(self):
        self.quoted_message("om_progress", self.b.issue_url(self.b.project, 7) + "#note_70")
        self.w.reply_failures = 1
        self.b.handle(msg("om_pause", "先暂停测试，测试环境在维护 [Image: img_pause]",
                          reply_to="om_progress"))
        self.assertEqual(len(self.w.writes), 1)
        self.assertIn("/uploads/x/img_pause.jpg", self.w.writes[0][2]["body"])
        self.assertNotIn("/go", self.w.writes[0][2]["body"])
        self.assertIn("不用重发", self.w.replies[-1]["text"])

    def test_unavailable_model_never_writes_or_claims_started(self):
        self.b.handle(msg("om_failed", "帮我修这个bug [Image: img_no_upload]"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.uploads, [])
        self.assertIn("尚未新建或启动", self.w.replies[-1]["text"])

    def test_thread_and_quote_background_are_preserved_after_classification(self):
        self.model(mode="debug")
        self.w.messages["om_report"] = "保存后图片消失 [Image: img_report]"
        self.w.threads["omt_report"] = [{"message_id": "om_report", "content": self.w.messages["om_report"],
                                         "sender": {"id": ME, "sender_type": "user"}}]
        self.b.handle(msg("om_fix", "帮我修这个bug", thread="omt_report", root="om_report", reply_to="om_report"))
        description = self.w.writes[0][2]["description"]
        self.assertIn("保存后图片消失", description)
        self.assertEqual(self.w.downloads, [("om_report", "img_report")])
        self.assertIn("保存后图片消失", self.prompts[-1][-1])

    def test_natural_bind_keeps_original_text_and_starts_existing_debug(self):
        self.model(action="relay", mode="debug", issue=7)
        text = "请帮我修复 #7 的图片丢失问题"
        self.b.handle(msg("om_bind", text))
        self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
        body = self.w.issues[7]["notes"][-1]["body"]
        self.assertTrue(body.startswith("@pjhagent /go debug"))
        self.assertIn(text, body)

    def test_natural_bind_rejects_foreign_project(self):
        self.model(action="relay", issue=7)
        self.b.handle(msg("om_foreign", "关联 https://git.example.com/other/project/-/issues/7"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("已归档或机器人没有权限", self.w.replies[-1]["text"])

    def test_explicit_foreign_link_also_stays_read_only(self):
        self.b.handle(msg("om_foreign", "https://git.example.com/other/project/-/issues/7"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("已归档或机器人没有权限", self.w.replies[-1]["text"])

    def test_background_issue_number_cannot_authorize_binding(self):
        self.model(action="relay", issue=7)
        self.w.messages["om_quote"] = "这是 #7"
        self.b.handle(msg("om_bind", "关联这个", reply_to="om_quote"))
        self.assertEqual(self.w.writes, [])

    def test_linked_natural_start_enters_debug_without_new_issue(self):
        # 私聊不建话题，引用原消息说「开始修复」由秘书加 @agent 转交 /go debug
        self.b.handle(msg("om_task", "需求：保存图片失败"))
        self.assertEqual(self.state["threads"], {})
        self.model(action="relay", mode="debug", issue=8)
        self.b.handle(msg("om_start", "开始修复", root="om_task"))
        self.assertEqual(sum(w[1].endswith("/issues") for w in self.w.writes), 1)
        self.assertTrue(self.w.issues[8]["notes"][-1]["body"].startswith("@pjhagent /go debug"))
        self.assertIn("开始修复", self.w.issues[8]["notes"][-1]["body"])
        self.assertFalse(self.w.replies[-1]["in_thread"])

        # 群聊保留独立话题，话题内说「开始修复」直接写裸 /go debug
        bot = [{"id": TFB.BOT, "key": "@_user_1", "name": "交付助手"}]
        self.b.handle(msg("om_g_task", "需求：群里保存失败", chat="oc_g", chat_type="group", mentions=bot))
        self.assertIn("om_g_task", self.state["threads"])
        self.model(action="relay", mode="debug", issue=9)
        self.b.handle(msg("om_g_start", "开始修复", root="om_g_task", chat="oc_g", chat_type="group", mentions=bot))
        self.assertTrue(self.w.issues[9]["notes"][-1]["body"].startswith("/go debug"))
        self.assertIn("开始修复", self.w.issues[9]["notes"][-1]["body"])

    def test_linked_negation_and_model_failure_keep_original_without_go(self):
        self.b.handle(msg("om_task", "需求：保存图片失败"))
        self.b.handle(msg("om_extra", "只在 Windows 出现", root="om_task"))
        self.model(action="relay", issue=8)
        self.b.handle(msg("om_stop", "先不要修复，补充一张图", root="om_task"))
        bodies = [n["body"] for n in self.w.issues[8]["notes"]]
        self.assertTrue(all(not body.startswith("/go") for body in bodies))
        self.assertIn("只在 Windows 出现", bodies[0])
        self.assertIn("先不要修复", bodies[1])

    def test_clarification_accepts_next_answer_and_preserves_original(self):
        self.model(action="clarify", reply="哪个页面需要排序？")
        self.b.handle(msg("om_question", "需要一个按名称排序功能"))
        self.assertEqual(self.w.writes, [])
        self.model()
        self.b.handle(msg("om_answer", "画布列表页"))
        description = self.w.writes[0][2]["description"]
        self.assertIn("需要一个按名称排序功能", description)
        self.assertIn("画布列表页", description)
        self.assertIn("哪个页面需要排序", self.prompts[-1][-1])
        self.assertEqual(self.state["pending_intents"], {})

    def test_clarification_accepts_direct_reply_after_other_discussion(self):
        self.model(action="clarify", reply="哪个页面？")
        self.b.handle(msg("om_question", "需要排序功能", thread="omt_a"))
        reply_id = f"om_r{len(self.w.replies)}"
        self.model(action="answer", reply="其他话题先讨论。")
        self.b.handle(msg("om_other", "先讨论权限", thread="omt_b"))
        self.model()
        self.b.handle(msg("om_answer", "画布列表", thread="omt_a", reply_to=reply_id))
        self.assertIn("需要排序功能", self.w.writes[0][2]["description"])

    def test_clarification_isolated_by_chat_thread_sender_and_reply(self):
        self.model(action="clarify", reply="哪个页面？")
        self.b.handle(msg("om_question", "保密排序需求", chat="oc_a", thread="omt_a"))
        self.b.users["ou_other"] = "other"
        cases = [{"chat": "oc_b", "thread": "omt_a"},
                 {"chat": "oc_a", "thread": "omt_b"},
                 {"chat": "oc_a", "thread": "omt_a", "sender": "ou_other"}]
        for index, values in enumerate(cases):
            with self.subTest(values=values):
                self.model(action="answer", reply="先确认需求。")
                self.b.handle(msg(f"om_isolated_{index}", "列表页", **values))
                self.assertNotIn("保密排序需求", self.prompts[-1][-1])
        # 同一聊天但回复无关消息：不承接未消费的前文附件
        self.model(action="answer", reply="先确认需求。")
        self.b.handle(msg("om_isolated_rel", "列表页", chat="oc_a", reply_to="om_unrelated"))
        self.assertNotIn("保密排序需求", json.loads(self.prompts[-1][-1]).get("reply_context", ""))
        self.assertEqual(self.w.writes, [])

    def test_created_issue_receipt_failure_does_not_lose_debug_command(self):
        self.model(mode="debug")
        self.w.reply_failures = 1
        self.b.handle(msg("om_bug", "帮我修图片丢失bug"))
        self.assertEqual(sum(w[1].endswith("/issues") for w in self.w.writes), 1)
        self.assertTrue(self.w.issues[8]["notes"][-1]["body"].startswith("/go debug"))
        self.assertIn("不用重发", self.w.replies[-1]["text"])

    def test_debug_write_failure_reports_created_but_not_started(self):
        self.model(mode="debug")
        run = self.b.run

        def fail_note(cmd, **kwargs):
            if cmd[0] == "glab" and "POST" in cmd and cmd[cmd.index("-X") + 2].endswith("/notes"):
                return subprocess.CompletedProcess(cmd, 1, "", "temporarily unavailable")
            return run(cmd, **kwargs)

        self.b.run = fail_note
        self.b.handle(msg("om_bug", "帮我修图片丢失bug"))
        self.assertEqual(sum(w[1].endswith("/issues") for w in self.w.writes), 1)
        self.assertIn("已建单", self.w.replies[-1]["text"])
        self.assertIn("未发送成功", self.w.replies[-1]["text"])
        self.assertIn("#8", self.w.replies[-1]["text"])
        self.assertEqual(self.w.issues[8]["notes"], [])

    def test_explicit_delivery_request_uses_existing_go_protocol(self):
        self.model(mode="deliver")
        text = "按刚才讨论的方案直接实现列表排序功能"
        self.b.handle(msg("om_deliver", text))
        self.assertEqual(self.w.issues[8]["notes"][-1]["body"], "/go\n\n用户原话：" + text)

    def test_clarified_bug_request_keeps_execution_intent_and_attachment(self):
        self.model(action="clarify", reply="哪一步出错？")
        self.b.handle(msg("om_question", "帮我修这个bug [Image: img_bug]"))
        self.assertEqual(self.uploads, [])
        self.model(mode="debug")
        self.b.handle(msg("om_answer", "画布里点导出就报500"))
        description = self.w.writes[0][2]["description"]
        self.assertIn("帮我修这个bug", description)
        self.assertIn("画布里点导出就报500", description)
        self.assertEqual(self.w.downloads, [("om_question", "img_bug")])
        self.assertTrue(self.w.issues[8]["notes"][-1]["body"].startswith("/go debug"))
        recent_texts = [e["text"] for e in json.loads(self.prompts[-1][-1])["recent_chat"]]
        self.assertTrue(any("帮我修这个bug" in t for t in recent_texts))

    def test_latest_clarification_cancellation_never_creates_task(self):
        self.model(action="clarify", reply="哪一步出错？")
        self.b.handle(msg("om_question", "帮我修这个bug"))
        self.model(action="answer", reply="好的，先不修改。")
        self.b.handle(msg("om_answer", "先别改，我再确认一下"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(self.state["pending_intents"], {})

    def test_quoted_clarification_accepts_next_unthreaded_answer(self):
        self.model(action="clarify", reply="在哪个页面？")
        self.w.messages["om_report"] = "列表排序有问题"
        self.b.handle(msg("om_question", "帮我修这个", reply_to="om_report"))
        self.model(mode="debug")
        self.b.handle(msg("om_answer", "画布列表页"))
        description = self.w.writes[0][2]["description"]
        self.assertIn("帮我修这个", description)
        self.assertIn("列表排序有问题", description)

    def test_clarification_survives_restart_and_unavailable_model(self):
        self.model(action="clarify", reply="哪个页面？")
        self.b.handle(msg("om_question", "需要列表排序功能"))
        restored = json.loads(json.dumps(self.state))
        self.b = FB.Bridge(self.b.cfg, restored, run=self.w, user_token="tok", now=lambda: 1_000_000.0,
                           upload=self.fake_upload, media_dir=Path(self.tmp.name) / "media")
        self.b._secretary = FB.secretary_module().Secretary(self.b, home=Path(self.tmp.name))
        self.b.handle(msg("om_unavailable", "画布页"))
        self.assertEqual(self.w.writes, [])
        self.model()
        self.b.handle(msg("om_answer", "画布列表页"))
        self.assertIn("需要列表排序功能", self.w.writes[0][2]["description"])

    def unified_decision(self, action, *, issue=None, reference="none", evidence="", reply="", mode="analyze"):
        self.decisions = []

        def answer(prompt, **kwargs):
            self.decisions.append(prompt)
            payload = json.loads(prompt)
            res = self._decision_to_agent(payload, action, mode, reply, issue)
            return json.dumps(res, ensure_ascii=False)

        self.b.secretary.run_agent_turn = answer

    def test_issue_link_with_note_anchor_or_markdown_is_not_rejected(self):
        # 2026-11-27 / 12-03：链接带 #note_ 锚点、或 Markdown 多链接连写，整条消息曾被当成「非法链接」拒收。
        base = "https://git.example.com/frontend/web-v1/-/issues"
        self.unified_decision("relay", issue=7, reference="explicit", evidence=f"{base}/7")
        self.b.handle(msg("om_anchor", f"方案确认，按这个做 {base}/7#note_29827"))
        self.assertNotIn("合法 issue 链接", self.w.replies[-1]["text"])
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")
        self.w.issues[9] = {"iid": 9, "title": "另一张单", "state": "opened", "notes": []}
        self.unified_decision("answer", reply="好的。")
        self.b.handle(msg("om_md", f"这两张什么关系 [7]({base}/7)、[9]({base}/9?x=1)，说说"))
        self.assertEqual(self.w.replies[-1]["text"], "好的。")
        payload = json.loads(self.decisions[-1])
        self.assertEqual({c["iid"] for c in payload["tasks"]}, {7, 9})

    def test_stale_pending_request_is_not_glued_to_later_messages(self):
        # 2026-12-04：过期的对话和失败请求超过 TTL 后自动滑出窗口，不污染后续消息。
        self.unified_decision("clarify", reply="要暂停哪张任务？")
        self.b.handle(msg("om_old", "先暂停测试"))
        self.b.now = lambda: 1_000_000.0 + FB.secretary_agent_module().HISTORY_TTL_S + 1
        self.unified_decision("answer", reply="现在没有在跑的需求。")
        self.b.handle(msg("om_new", "现在有什么在跑"))
        payload = json.loads(self.decisions[-1])
        self.assertNotIn("先暂停测试", payload["current_message"])
        self.assertEqual(payload["recent_chat"], [])
        self.assertEqual(self.state["pending_intents"], {})

    def test_stale_pending_request_still_accepts_direct_reply_within_a_day(self):
        # 模型失败挂起超过 30 分钟但在 24 小时内：直接引用失败提示回复仍可找回原请求。
        self.b.secretary.run_agent_turn = lambda *_a, **_k: None
        self.b.handle(msg("om_old", "先暂停测试"))
        question_id = next(iter(self.state["pending_intents"].values()))["reply_ids"][-1]
        self.b.now = lambda: 1_000_000.0 + FB.PENDING_INTENT_TTL_S + 1
        self.unified_decision("relay", issue=7, reference="explicit", evidence="#7")
        self.b.handle(msg("om_late", "#7", reply_to=question_id))
        self.assertIn("先暂停测试", self.w.writes[-1][2]["body"])
        self.b.secretary.run_agent_turn = lambda *_a, **_k: None
        self.b.handle(msg("om_old2", "再暂停一次"))
        question_id = next(iter(self.state["pending_intents"].values()))["reply_ids"][-1]
        self.b.now = lambda: 1_000_000.0 + FB.PENDING_INTENT_TTL_S + FB.PENDING_INTENT_MAX_S + 2
        self.unified_decision("answer", reply="请重新说明。")
        self.b.handle(msg("om_too_late", "#7", reply_to=question_id))
        self.assertEqual(self.state["pending_intents"], {})

    def test_mapped_private_progress_relays_with_one_decision(self):
        url = self.b.issue_url(self.b.project, 7)
        self.state["secretary"]["msgs"]["om_progress"] = url
        self.unified_decision("answer", issue=7, reference="linked", evidence="进展", reply="还在测试。")
        self.b.handle(msg("om_query", "有什么进展？", reply_to="om_progress"))
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")
        self.assertNotEqual(self.w.replies[-1]["text"], "还在测试。")

    def test_recovered_progress_question_relays(self):
        self.quoted_message("om_old", self.b.issue_url(self.b.project, 7))
        self.unified_decision("answer", issue=7, reference="linked", evidence="进展", reply="尚在测试。")
        self.b.handle(msg("om_query", "现在进展怎么样？", reply_to="om_old"))
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")

    def test_task_name_pause_relays_without_opening_topic(self):
        url = self.b.issue_url(self.b.project, 7)
        self.state["secretary"]["issues"][url] = {"iid": 7, "project": self.b.project, "title": "旧单"}
        self.unified_decision("relay", issue=7, reference="name", evidence="旧单")
        self.b.handle(msg("om_pause_name", "旧单先暂停测试 [Image: img_pause]"))
        self.assertEqual(len(self.decisions), 1)
        self.assertEqual(len(self.w.writes), 1)
        self.assertIn("旧单先暂停测试", self.w.writes[0][2]["body"])
        self.assertIn("/uploads/x/img_pause.jpg", self.w.writes[0][2]["body"])
        self.assertNotIn("/go", self.w.writes[0][2]["body"])
        self.assertFalse(self.w.replies[-1]["in_thread"])

    def test_recent_target_survives_restart_but_not_another_user_scope(self):
        self.unified_decision("relay", issue=7, reference="explicit", evidence="#7")
        self.b.handle(msg("om_query", "看看 #7 进度"))
        self.assertEqual(len(self.w.writes), 1)
        restored = json.loads(json.dumps(self.state))
        self.b = FB.Bridge(self.b.cfg, restored, run=self.w, user_token="tok", now=lambda: 1_000_000.0,
                           upload=self.fake_upload, media_dir=Path(self.tmp.name) / "media")
        self.b._secretary = FB.secretary_module().Secretary(self.b, home=Path(self.tmp.name))
        self.unified_decision("relay", issue=7, reference="recent", evidence="刚才那个")
        self.b.handle(msg("om_pause", "刚才那个先暂停测试"))
        self.assertEqual(len(self.w.writes), 2)
        self.assertEqual([r["iid"] for r in json.loads(self.decisions[-1])["recent_targets"]], [7])
        # 另一个用户不会看到当前用户的 recent_targets 和对话窗口
        self.b.users["ou_other"] = "other"
        self.unified_decision("clarify", reply="请问你说的是哪张任务？")
        self.b.handle(msg("om_other_pause", "刚才那个先暂停测试", sender="ou_other"))
        other_payload = json.loads(self.decisions[-1])
        self.assertNotIn("recent_targets", other_payload)
        self.assertEqual(other_payload["recent_chat"], [])
        self.assertEqual(len(self.w.writes), 2)

    def test_group_task_name_cannot_select_other_groups_task(self):
        url = self.b.issue_url(self.b.project, 7)
        self.state["secretary"]["issues"][url] = {"iid": 7, "project": self.b.project, "title": "旧单"}
        self.state["threads"]["om_elsewhere"] = {"iid": 7, "project": self.b.project, "chat_id": "oc_other"}
        self.unified_decision("relay", issue=7, reference="name", evidence="旧单")
        self.b.handle(msg("om_group", "旧单暂停测试", chat="oc_group", chat_type="group", mentions=[{"id": BOT}]))
        self.assertEqual(self.w.writes, [])

    def test_recent_with_two_targets_provides_both_for_disambiguation(self):
        for iid in (7, 9):
            self.w.issues.setdefault(iid, {"iid": iid, "title": f"任务{iid}", "state": "opened", "notes": []})
            self.unified_decision("relay", issue=iid, reference="explicit", evidence=f"#{iid}")
            self.b.handle(msg(f"om_query_{iid}", f"看看 #{iid} 的进度"))
        before = len(self.w.writes)
        self.unified_decision("clarify", reply="刚才提到了 #7 和 #9，请说一下要暂停哪张？")
        self.b.handle(msg("om_ambiguous", "刚才那个暂停测试"))
        self.assertEqual([r["iid"] for r in json.loads(self.decisions[-1])["recent_targets"]], [7, 9])
        self.assertEqual(len(self.w.writes), before)

    def test_pending_thread_cannot_be_adopted_by_main_chat(self):
        self.unified_decision("clarify", reply="指哪张任务？")
        self.b.handle(msg("om_thread", "暂停那个", thread="omt_old"))
        self.unified_decision("answer", reply="请说明需求。")
        self.b.handle(msg("om_main", "列表任务"))
        self.assertNotIn("暂停那个", self.decisions[-1])

    def test_linked_independent_new_request_creates_new_task(self):
        self.b.handle(msg("om_root", "需求：修复图片"))
        self.unified_decision("create", reference="new", evidence="另外新建搜索功能")
        self.b.handle(msg("om_independent", "另外新建搜索功能，与这个任务无关", root="om_root"))
        self.assertEqual(sum(w[1].endswith("/issues") for w in self.w.writes), 2)

    def test_legacy_pending_reference_key_survives_restart(self):
        self.state["pending_intents"][json.dumps(["oc_1", ME, "om_old_quote"])] = {
            "chat": "oc_1", "sender": ME, "thread": "", "question": "哪个页面？",
            "messages": [msg("om_old_request", "需要名称排序功能")],
            "reply_ids": ["om_old_request", "om_old_question"]}
        restored = json.loads(json.dumps(self.state))
        self.b = FB.Bridge(self.b.cfg, restored, run=self.w, user_token="tok", now=lambda: 1_000_000.0,
                           upload=self.fake_upload, media_dir=Path(self.tmp.name) / "media")
        self.b._secretary = FB.secretary_module().Secretary(self.b, home=Path(self.tmp.name))
        self.unified_decision("create", reference="new", evidence="名称排序功能")
        self.b.handle(msg("om_new_answer", "画布列表页"))
        self.assertIn("需要名称排序功能", self.w.writes[0][2]["description"])
        self.assertIn("画布列表页", self.w.writes[0][2]["description"])
        self.assertEqual(restored["pending_intents"], {})

    def test_numeric_answer_to_clarification_keeps_original_control(self):
        self.unified_decision("clarify", reply="要暂停哪张任务？")
        self.b.handle(msg("om_pause", "先暂停测试 [Image: img_pending]"))
        self.b.secretary.run_agent_turn = lambda *_a, **_k: json.dumps({
            "tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "先暂停测试", "mode": "analyze"}}],
        }, ensure_ascii=False)
        self.b.handle(msg("om_choose", "#7"))
        self.assertEqual(len(self.w.writes), 1)
        body = self.w.writes[0][2]["body"]
        self.assertIn("先暂停测试", body)
        self.assertIn("/uploads/x/img_pending.jpg", body)
        self.assertNotIn("/go", body)
        self.assertEqual(self.state["pending_intents"], {})

    def test_stale_closed_origin_excluded_from_classify_candidates_and_recent_notes(self):
        url566 = self.b.issue_url(self.b.project, 566)
        self.w.issues[566] = {"iid": 566, "title": "支持编辑文本功能", "state": "closed", "notes": []}
        self.state["secretary"]["issues"][url566] = {
            "iid": 566, "project": self.b.project, "title": "支持编辑文本功能", "state": "opened",
            "recent_notes": ["文本编辑已完成并关闭"],
        }
        (Path(self.tmp.name) / "state").mkdir(parents=True, exist_ok=True)
        (Path(self.tmp.name) / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {},
            "closed_origins": {url566: {"project": self.b.project, "iid": 566}},
        }), encoding="utf-8")
        self.b.remember_target(msg("om_prev", "prev"), {"iid": 566, "project": self.b.project, "title": "支持编辑文本功能"})
        self.unified_decision("create", reference="new", evidence="预览视频不生效", reply="编辑文本后预览视频不生效")

        self.b.handle(msg("om_new_bug", "用户编辑文本后，预览视频不生效，但是导出的视频又是生效的"))

        self.assertEqual(len(self.decisions), 1)
        payload = json.loads(self.decisions[0])
        self.assertNotIn(566, [c["iid"] for c in payload["tasks"]])
        self.assertNotIn(566, [r["iid"] for r in payload.get("recent_targets", [])])
        creates = [w for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)

    def test_fuzzy_name_hit_on_live_closed_issue_drops_stale_cache_and_reclassifies_to_create(self):
        url566 = self.b.issue_url(self.b.project, 566)
        self.w.issues[566] = {"iid": 566, "title": "支持编辑文本功能", "state": "closed", "notes": []}
        self.state["secretary"]["issues"][url566] = {
            "iid": 566, "project": self.b.project, "title": "支持编辑文本功能", "state": "opened",
        }
        self.b.remember_target(msg("om_prev", "prev"), {"iid": 566, "project": self.b.project, "title": "支持编辑文本功能"})

        prompts = []
        responses = iter([
            {"tool_calls": [{"name": "relay_to_task", "args": {"iid": 566, "message": "修复这个 bug：编辑文本后预览视频不生效", "mode": "debug"}}]},
            {"tool_calls": [{"name": "create_task", "args": {"title": "编辑文本后预览不生效", "mode": "debug"}}]},
        ])

        def answer(prompt, **kwargs):
            prompts.append(json.loads(prompt))
            return json.dumps(next(responses), ensure_ascii=False)

        self.b.secretary.run_agent_turn = answer
        self.b.handle(msg("om_bug_live", "修复这个 bug：编辑文本后预览视频不生效"))

        self.assertEqual(len(prompts), 2)
        self.assertIn(566, [c["iid"] for c in prompts[0]["tasks"]])
        self.assertNotIn(566, [c["iid"] for c in prompts[1]["tasks"]])
        self.assertNotIn(url566, self.state["secretary"]["issues"])
        self.assertFalse(any("已关闭" in r["text"] for r in self.w.replies))
        creates = [w for w in self.w.writes if w[1].endswith("/issues")]
        self.assertEqual(len(creates), 1)
        notes = [w[2]["body"] for w in self.w.writes if w[1].endswith("/notes")]
        self.assertTrue(any(body.startswith("/go debug") for body in notes), notes)

    def test_closed_target_rejection_preserves_context_for_direct_and_quoted_independent_new_request(self):
        for reply_mode in ("direct", "quote_bot_error", "quote_original"):
            with self.subTest(reply_mode=reply_mode):
                self.setUp()
                url566 = self.b.issue_url(self.b.project, 566)
                self.w.issues[566] = {"iid": 566, "title": "旧编辑文本任务", "state": "closed", "notes": []}
                self.state["secretary"]["msgs"]["om_bot_566"] = url566
                self.w.messages["om_colleague"] = "同事反馈：点击导出前预览画面没有更新 [Image: img_colleague]"

                # 1. 回复已关闭 #566 的消息提交新 bug：relay_to_task 返回 closed，秘书告知已关闭并保留原话
                self.unified_decision("relay", issue=566, reference="linked", evidence="编辑文本后预览不生效", mode="debug")
                bug_text = "编辑文本后预览不生效，但是导出视频正常 [Image: img_bug]"
                self.w.messages["om_bug_1"] = bug_text
                self.b.handle(msg("om_bug_1", bug_text, reply_to="om_colleague", root="om_bot_566"))
                self.assertEqual(self.w.writes, [])
                closed_reply = self.w.replies[-1]
                self.assertIn("已关闭，未转交", closed_reply["text"])
                self.assertEqual(len(self.state["pending_intents"]), 1)
                pending_item = next(iter(self.state["pending_intents"].values()))
                bot_err_mid = pending_item["reply_ids"][-1]
                self.quoted_message(bot_err_mid, closed_reply["text"], sender=BOT, sender_type="app")

                # 2. 用户回复「独立新需求」：解除旧 #566 绑定，原 bug、同事引用与图片完整进新单
                self.unified_decision(
                    "create", reference="new", evidence="独立新需求",
                    reply="编辑文本后预览视频不生效", mode="debug",
                )
                if reply_mode == "quote_bot_error":
                    followup = msg("om_confirm", "独立新需求", reply_to=bot_err_mid, root="om_bot_566")
                elif reply_mode == "quote_original":
                    followup = msg("om_confirm", "独立新需求", reply_to="om_bug_1", root="om_bot_566")
                else:
                    followup = msg("om_confirm", "独立新需求")
                self.b.handle(followup)

                self.assertEqual(len(self.decisions), 1)
                payload = json.loads(self.decisions[0])
                self.assertIsNone(payload.get("linked_issue"))
                self.assertTrue(any("编辑文本后预览不生效" in m for m in payload["pending_retry"]["earlier_messages"]))
                self.assertFalse(payload.get("unresolved_task_reference"))

                creates = [w for w in self.w.writes if w[1].endswith("/issues")]
                self.assertEqual(len(creates), 1)
                desc = creates[0][2]["description"]
                self.assertEqual(desc.count("编辑文本后预览不生效，但是导出视频正常"), 1)
                self.assertEqual(desc.count("同事反馈：点击导出前预览画面没有更新"), 1)
                self.assertEqual(desc.count("/uploads/x/img_bug.jpg"), 1)
                self.assertEqual(desc.count("/uploads/x/img_colleague.jpg"), 1)
                self.assertNotIn("已关闭，未转交", desc)
                self.assertEqual(self.state["pending_intents"], {})
                recent = self.b.recent_targets(followup)
                self.assertEqual(recent[-1]["title"], "编辑文本后预览视频不生效")

    def test_private_failed_pending_intent_does_not_leak_to_other_task_reply_or_bind(self):
        # 2026-12-14 #673/#671：私聊里 #673 失败挂起后，回复 #671 或发 #671 补充不能拼入 #673 原话，也不能清掉 #673 重试队列。
        url673 = self.b.issue_url(self.b.project, 673)
        url671 = self.b.issue_url(self.b.project, 671)
        self.w.issues[673] = {"iid": 673, "title": "画布拖拽被拉回", "state": "opened", "notes": []}
        self.w.issues[671] = {"iid": 671, "title": "全仓样式错杀", "state": "opened", "notes": []}
        self.state["secretary"]["msgs"]["om_card_673"] = url673
        self.state["secretary"]["msgs"]["om_card_671"] = url671
        self.w.messages["om_card_673"] = f"新登记待你处理：[#{673}]({url673}) 画布拖拽被拉回"
        self.w.messages["om_card_671"] = f"[#{671}]({url671}) 开工前请确认验收卡"

        # 1. 回复 #673 发「分析」时模型返回非法 JSON 失败，原请求按 #673 隔离挂起
        self.b.secretary.run_agent_turn = lambda *_a, **_k: "not-json"
        self.b.handle(msg("om_673_analyze", "分析", reply_to="om_card_673", root="om_card_673"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(len(self.state["pending_intents"]), 1)
        err_mid_673 = next(iter(self.state["pending_intents"].values()))["reply_ids"][-1]

        # 2. 在同一私聊里回复 #671 发「同意」：只转给 #671，绝不混入 #673 的「分析」，且保留 #673 挂起项
        self.unified_decision("relay", issue=671, reference="linked", evidence="同意")
        self.b.handle(msg("om_671_ok", "同意", reply_to="om_card_671", root="om_card_671"))
        self.assertEqual(len(self.w.issues[671]["notes"]), 1)
        note_671 = self.w.issues[671]["notes"][0]["body"]
        self.assertIn("同意", note_671)
        self.assertNotIn("分析", note_671)
        self.assertNotIn("画布拖拽被拉回", note_671)
        self.assertEqual(len(self.state["pending_intents"]), 1)
        self.assertEqual(next(iter(self.state["pending_intents"].values()))["linked_issue"], 673)

        # 3. 同一私聊直接发「#671 补充说明」：也不受 #673 挂起项干扰，仍保留 #673 挂起项
        self.b.handle(msg("om_671_bind", "#671 补充说明"))
        self.assertEqual(len(self.w.issues[671]["notes"]), 2)
        self.assertIn("补充说明", self.w.issues[671]["notes"][1]["body"])
        self.assertNotIn("分析", self.w.issues[671]["notes"][1]["body"])
        self.assertEqual(len(self.state["pending_intents"]), 1)

        # 4. 回到 #673 的失败提示回复「重试」：原「分析」仍在并成功转给 #673，随后清空队列
        self.unified_decision("relay", issue=673, reference="linked", evidence="分析")
        self.b.handle(msg("om_673_retry", "重试", reply_to=err_mid_673, root="om_card_673"))
        self.assertEqual(len(self.w.issues[673]["notes"]), 1)
        note_673 = self.w.issues[673]["notes"][0]["body"]
        self.assertIn("分析", note_673)
        self.assertEqual(self.state["pending_intents"], {})

    def test_private_unlinked_pending_intent_does_not_leak_into_task_card_reply(self):
        url671 = self.b.issue_url(self.b.project, 671)
        self.w.issues[671] = {"iid": 671, "title": "全仓样式错杀", "state": "opened", "notes": []}
        self.state["secretary"]["msgs"]["om_card_671"] = url671

        # 无关联任务的澄清追问在主聊
        self.unified_decision("clarify", reply="要暂停哪张任务？")
        self.b.handle(msg("om_unlinked", "先暂停测试"))

        # 点回复另一张任务的卡片发「同意」：只发给 #671，绝不混入主聊的「先暂停测试」
        self.unified_decision("relay", issue=671, reference="linked", evidence="同意")
        self.b.handle(msg("om_671_agree", "同意", reply_to="om_card_671", root="om_card_671"))
        self.assertEqual(len(self.w.issues[671]["notes"]), 1)
        self.assertNotIn("先暂停测试", self.w.issues[671]["notes"][0]["body"])

if __name__ == "__main__":
    unittest.main()
