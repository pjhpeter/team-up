"""工具化智能秘书 Agent 回归与压测：覆盖 3 个翻车场景、临时静音、多工具编排与滑动窗口预算。"""

from __future__ import annotations

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import test_feishu_bridge as TFB
import test_secretary as TS

FB, SEC, msg, ME = TFB.FB, TS.SEC, TFB.msg, TFB.ME

SA_SPEC = importlib.util.spec_from_file_location(
    "secretary_agent_under_test", Path(__file__).resolve().parents[1] / "scripts/secretary_agent.py"
)
assert SA_SPEC is not None and SA_SPEC.loader is not None
SA = importlib.util.module_from_spec(SA_SPEC)
sys.modules[SA_SPEC.name] = SA
SA_SPEC.loader.exec_module(SA)


class SecretaryAgentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.w = TS.World()
        self.state: dict = {}
        # 固定在 2026-12-16 22:10（晚上 10 点 10 分，尚未进入 23:00 默认夜间静音）
        self.now = datetime(2026, 12, 16, 22, 10, 0).timestamp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "state").mkdir()

        # 构造与真实翻车现场一致的跨仓父子任务
        self.w.projects["frontend/web-mono"] = {"path_with_namespace": "frontend/web-mono", "archived": False}
        self.w.issues[733] = {
            "iid": 733, "title": "国际版 App 及 PC/移动端官网新增活动主题与一键上线开关",
            "state": "opened", "labels": ["状态:开发中"], "notes": [],
        }
        self.w.issues[740] = {
            "iid": 740, "title": "画布图片裁剪后点击下载仍为原图",
            "state": "opened", "labels": ["状态:测试中"], "notes": [
                {"id": 90, "body": "已完成前端修复并部署测试环境，正在做浏览器验收", "system": False,
                 "author": {"username": "pjhagent"}, "created_at": "2026-12-16T21:55:00Z"},
            ],
        }
        self.w.extra_issues[("frontend/web-mono", 23)] = {
            "iid": 23, "title": "[父 frontend/web-v1#733 · 子2] 第 2 批：web-mono PC 与移动官网活动前端",
            "state": "opened", "labels": ["状态:等你处理"], "notes": [],
        }
        self.url733 = "https://git.example.com/frontend/web-v1/-/issues/733"
        self.url740 = "https://git.example.com/frontend/web-v1/-/issues/740"
        self.url23 = "https://git.example.com/frontend/web-mono/-/issues/23"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                self.url733: {"project": "frontend/web-v1", "iid": 733, "repo": str(self.home / "repo")},
                self.url740: {"project": "frontend/web-v1", "iid": 740, "repo": str(self.home / "repo")},
                self.url23: {"project": "frontend/web-mono", "iid": 23, "repo": str(self.home / "mono")},
            },
        }), encoding="utf-8")

        cfg = {"gitlab_host": "git.example.com", "default_project": "frontend/web-v1",
               "users": {ME: "pengjh"}, "bot_open_id": TFB.BOT}
        self.b = FB.Bridge(cfg, self.state, run=self.w, user_token="tok", now=lambda: self.now,
                           upload=lambda p, f: "", media_dir=self.home / "media")
        self.b.sleep = lambda _: None
        self.b._secretary = SEC.Secretary(self.b, home=self.home, memory_root=self.home / "no-memory")
        self.b.handle(msg("om_init", "帮助"))
        self.sec = self.b.secretary
        self.sec.poll()

    def test_incident_1_multi_target_pause_patrol_stops_both_without_dropping_733(self) -> None:
        # 翻车场景 1：「停止巡查 [frontend/web-mono#23](...)、#733」一次暂停两张，绝不吞掉 #733
        writes_before = len(self.w.writes)
        self.w.respond({
            "tool_calls": [{
                "name": "set_patrol_tasks",
                "args": {"pause": [{"project": "frontend/web-mono", "iid": 23}, {"iid": 733}]},
            }],
        })
        self.b.handle(msg("om_inc1", f"停止巡查 [frontend/web-mono#23]({self.url23})、#733"))
        self.assertTrue(self.sec.is_patrol_paused(self.url23))
        self.assertTrue(self.sec.is_patrol_paused(self.url733))
        self.assertEqual(len(self.w.writes), writes_before)
        reply = self.w.replies[-1]["text"]
        self.assertIn("frontend/web-mono#23", reply)
        self.assertIn("#733", reply)
        self.assertEqual(len(self.w.omp_cmds), 1)  # 纯写操作 1 次模型调用直出

    def test_incident_2_stop_patrol_733_targets_733_not_child_23_with_parent_in_title(self) -> None:
        # 翻车场景 2：#23 已暂停且 waiting_user=True 且标题含「[父 frontend/web-v1#733 · 子2]」，说「停止巡查 733」精准停 #733
        self.sec.pause_patrol(self.url23, project="frontend/web-mono", iid=23)
        self.w.respond({
            "tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": [{"iid": 733}]}}],
        })
        self.b.handle(msg("om_inc2", "停止巡查 733"))
        self.assertTrue(self.sec.is_patrol_paused(self.url733))
        payload = json.loads(self.w.omp_cmds[-1][-1])
        by_iid = {(t["project"], t["iid"]): t for t in payload["tasks"]}
        self.assertIn(("frontend/web-v1", 733), by_iid)
        self.assertIn(("frontend/web-mono", 23), by_iid)
        self.assertIn("#733", self.w.replies[-1]["text"])
        self.assertNotIn("本来就已暂停巡检", self.w.replies[-1]["text"])

    def test_incident_3_quiet_mode_patrol_until_tomorrow_9am_auto_expires(self) -> None:
        # 翻车场景 3：「我要休息了，停止报告巡查消息，直到明天早上9点」一步静音，期间不巡检不告警，明早 9 点自动恢复
        self.w.respond({
            "tool_calls": [{
                "name": "set_quiet_mode",
                "args": {"action": "mute", "until": "2026-12-17T09:00:00", "scope": "patrol", "reason": "休息到明早9点"},
            }],
            "reply": "好的，巡检与空转告警已静音到明天早上 09:00，早点休息。",
        })
        self.b.handle(msg("om_rest", "我要休息了，停止报告巡查消息，直到明天早上9点"))
        self.assertIn("09:00", self.w.replies[-1]["text"])
        self.assertTrue(self.sec.is_patrol_silenced(self.now))
        self.assertFalse(self.sec.is_all_silenced(self.now))

        # 22:45（未到 23:00 但处于临时静音期）：半小时巡检与空转快检均静默
        self.now = datetime(2026, 12, 16, 22, 45, 0).timestamp()
        sent_before = len(self.w.sent)
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.assertEqual(len(self.w.sent), sent_before)

        # scope="patrol" 时任务新提问/交卷照常立即转达
        self.w.agent_note(740, "需要你决定：是否同步国际站？\n<!-- hwf-kind:todo -->")
        self.sec.poll()
        self.assertEqual(len(self.w.sent), sent_before + 1)
        self.assertIn("是否同步国际站", self.w.sent[-1]["text"])

        # 次日 09:05 到期：临时静音自动清除，半小时巡检正常恢复
        self.now = datetime(2026, 12, 17, 9, 5, 0).timestamp()
        self.assertIsNone(self.sec.active_quiet_mode(self.now))
        self.assertFalse(self.sec.is_patrol_silenced(self.now))
        patrol_txt = self.sec.patrol()
        self.assertIsNotNone(patrol_txt)
        self.assertIn("半小时巡检", patrol_txt)

    def test_quiet_mode_all_scope_holds_notifications_and_flushes_on_unmute_or_expiry(self) -> None:
        # scope="all"：全部通知暂存，解除静音时自动补发
        self.w.respond({
            "tool_calls": [{
                "name": "set_quiet_mode",
                "args": {"action": "mute", "until": "2026-12-17T09:00:00", "scope": "all", "reason": "彻底休息"},
            }],
        })
        self.b.handle(msg("om_dnd", "彻底免打扰到明早9点，别给我发任何消息"))
        self.assertTrue(self.sec.is_all_silenced(self.now))

        sent_before = len(self.w.sent)
        self.w.agent_note(740, "验收录屏已上传，请确认\n<!-- hwf-kind:delivery-done -->")
        self.sec.poll()
        # 静音期间未发送，而是暂存在 held
        self.assertEqual(len(self.w.sent), sent_before)
        self.assertEqual(len(self.sec.state["held"].get(self.url740, [])), 1)

        # 用户提前发「恢复通知」：立即解除静音并补发暂存消息
        self.w.respond({"tool_calls": [{"name": "set_quiet_mode", "args": {"action": "unmute"}}]})
        self.b.handle(msg("om_unmute", "恢复通知"))
        self.assertFalse(self.sec.is_all_silenced(self.now))
        self.assertEqual(len(self.w.sent), sent_before + 1)
        self.assertIn("验收录屏已上传", self.w.sent[-1]["text"])
        self.assertEqual(self.sec.state["held"], {})

    def test_multi_turn_yes_follows_recent_chat_without_confusing_waiting_tasks(self) -> None:
        # 多轮承接：秘书刚问了一个问题，用户回「是」，recent_chat 清晰保留秘书上一句
        self.w.issues[733]["labels"] = ["状态:等你处理"]
        self.w.issues[740]["labels"] = ["状态:等你处理"]
        self.sec.poll()

        self.w.respond({"reply": "要把巡检和空转告警一起静音到明天早上 9 点吗？"})
        self.b.handle(msg("om_q_mute", "今晚我想早点睡"))
        bot_mid = f"om_r{len(self.w.replies)}"

        self.w.respond({
            "tool_calls": [{
                "name": "set_quiet_mode",
                "args": {"action": "mute", "until": "2026-12-17T09:00:00", "scope": "patrol"},
            }],
            "reply": "已静音到明早 9 点，晚安。",
        })
        self.b.handle(msg("om_yes", "是", reply_to=bot_mid))
        payload = json.loads(self.w.omp_cmds[-1][-1])
        self.assertEqual(payload["recent_chat"][-2]["role"], "user")
        self.assertEqual(payload["recent_chat"][-2]["text"], "今晚我想早点睡")
        self.assertEqual(payload["recent_chat"][-1]["role"], "assistant")
        self.assertIn("明天早上 9 点", payload["recent_chat"][-1]["text"])
        self.assertTrue(self.sec.is_patrol_silenced(self.now))

    def test_compound_tools_pause_patrol_and_query_detail_in_one_request(self) -> None:
        # 复合编排：同一句话同时暂停两张单 + 按需查 #740 详情，2 轮收口
        self.w.respond_seq(
            {
                "tool_calls": [
                    {"name": "set_patrol_tasks", "args": {"pause": [{"project": "frontend/web-mono", "iid": 23}, {"iid": 733}]}},
                    {"name": "get_task_detail", "args": {"iid": 740}},
                ],
            },
            {
                "reply": "已把 frontend/web-mono#23 和 #733 移出巡检；#740 目前在测试中，刚完成前端修复并部署测试环境，正在做浏览器验收。",
            },
        )
        self.b.handle(msg("om_combo", "把 23 和 733 停巡检，顺便看看 740 跑完没"))
        self.assertTrue(self.sec.is_patrol_paused(self.url23))
        self.assertTrue(self.sec.is_patrol_paused(self.url733))
        self.assertEqual(len(self.w.omp_cmds), 2)
        second = json.loads(self.w.omp_cmds[-1][-1])
        self.assertEqual([s["call"]["name"] for s in second["tool_trace"]], ["set_patrol_tasks", "get_task_detail"])
        self.assertTrue(any("浏览器验收" in n for n in second["tool_trace"][1]["result"]["recent_notes"]))
        self.assertIn("浏览器验收", self.w.replies[-1]["text"])

    def test_sliding_window_budget_never_explodes_and_drops_tool_outputs_between_turns(self) -> None:
        # 上下文预算压测：40 轮对话 + 大量推送 + 大段工具输出，每轮上下文严格受控不膨胀
        huge_note = "超长验收报告正文" * 60
        self.w.agent_note(740, huge_note)
        for i in range(40):
            self.now += 15
            if i == 10:
                self.w.respond_seq(
                    {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 740}}]},
                    {"reply": f"第 {i} 轮：#740 还在测试。"},
                )
            else:
                self.w.respond({"reply": f"第 {i} 轮答复：" + ("详情" * 200)})
            self.b.handle(msg(f"om_turn_{i}", f"第 {i} 轮问题：" + ("背景" * 200)))

        # 再模拟 10 次超长巡检/交卷推送
        for j in range(10):
            self.sec._record_push(f"om_push_{j}", f"**半小时巡检** " + ("任务明细" * 200), ("#733", "#740"))

        self.w.respond({"reply": "收到了。"})
        self.b.handle(msg("om_final", "总结一下"))
        payload = json.loads(self.w.omp_cmds[-1][-1])
        recent_chat = payload["recent_chat"]
        self.assertLessEqual(len(recent_chat), SA.MAX_HISTORY_TURNS * 2)
        serialized_len = len(json.dumps(recent_chat, ensure_ascii=False))
        self.assertLessEqual(serialized_len, SA.HISTORY_CHAR_BUDGET)
        # 单条截断 + 大段工具原始输出绝不泄漏到下一轮历史
        for entry in recent_chat:
            self.assertLessEqual(len(entry["text"]), SA.MAX_ENTRY_CHARS + 2)
        self.assertNotIn("超长验收报告正文", json.dumps(payload, ensure_ascii=False))

    def test_helpers_parse_response_and_until_time_and_all_patrol(self) -> None:
        # parse_agent_response 剥离 ```json 围栏并校验工具名
        fenced = '```json\n{"tool_calls":[{"name":"get_overview","args":{}}]}\n```'
        self.assertEqual(SA.parse_agent_response(fenced), {"tool_calls": [{"name": "get_overview", "args": {}}], "reply": ""})
        self.assertIsNone(SA.parse_agent_response('{"tool_calls":[{"name":"rm_rf","args":{}}]}'))
        self.assertIsNone(SA.parse_agent_response("plain text without json"))

        # parse_until_time 支持 HH:MM 跨天推算并拒绝过去时间
        ts, err = SA.parse_until_time("09:00", self.now)
        self.assertEqual(err, "")
        self.assertEqual(datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"), "2026-12-17 09:00")
        ts_past, err_past = SA.parse_until_time("2026-12-16T21:00:00", self.now)
        self.assertIsNone(ts_past)
        self.assertIn("已早于当前时间", err_past)

        # set_patrol_tasks 支持 pause="all" / resume="all"
        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": "all"}}]})
        self.b.handle(msg("om_pause_all", "暂停所有任务的巡检"))
        self.assertTrue(self.sec.is_patrol_paused(self.url733))
        self.assertTrue(self.sec.is_patrol_paused(self.url740))
        self.assertTrue(self.sec.is_patrol_paused(self.url23))

        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"resume": "all"}}]})
        self.b.handle(msg("om_resume_all", "恢复全部巡检"))
        self.assertFalse(self.sec.is_patrol_paused(self.url733))
        self.assertFalse(self.sec.is_patrol_paused(self.url740))
        self.assertFalse(self.sec.is_patrol_paused(self.url23))

    def test_ambiguous_cross_project_iid_returns_error_to_agent_for_clarification(self) -> None:
        # 两个项目都有 #23，工具未传 project 时返回 ambiguous_project 让秘书追问
        self.w.issues[23] = {"iid": 23, "title": "web-v1 的 23 号单", "state": "opened", "labels": [], "notes": []}
        url_w23 = "https://git.example.com/frontend/web-v1/-/issues/23"
        self.sec.state["issues"][url_w23] = {"project": "frontend/web-v1", "iid": 23, "title": "web-v1 的 23 号单"}

        self.w.respond_seq(
            {"tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": [{"iid": 23}]}}]},
            {"reply": "frontend/web-v1 和 frontend/web-mono 都有 #23，请问要停哪一个？"},
        )
        self.b.handle(msg("om_ambig23", "停止巡查 23"))
        second = json.loads(self.w.omp_cmds[-1][-1])
        self.assertEqual(second["tool_trace"][0]["result"]["error"], "ambiguous_project")
        self.assertIn("frontend/web-mono", self.w.replies[-1]["text"])

    def test_group_chat_cannot_set_private_quiet_mode(self) -> None:
        self.w.respond_seq(
            {"tool_calls": [{"name": "set_quiet_mode", "args": {"action": "mute", "until": "2026-12-17T09:00:00"}}]},
            {"reply": "临时静音只能在私聊里设置哦。"},
        )
        self.b.handle(msg("om_grp_q", "静音到明早9点", chat="oc_group", chat_type="group", mentions=[{"id": TFB.BOT}]))
        self.assertIsNone(self.sec.active_quiet_mode(self.now))
        self.assertIn("私聊", self.w.replies[-1]["text"])

    def test_malformed_json_response_retries_once_and_logs(self) -> None:
        """模型返回非 JSON 格式时，秘书先记日志并自动重试 1 次，不直接甩「请回复重试」。"""
        logs: list[str] = []
        self.b.log = logs.append
        calls = 0

        def flaky_turn(*_a, **_k):
            nonlocal calls
            calls += 1
            if calls == 1:
                return "not valid json"
            return json.dumps({"reply": "已查到，两个子单都做好了。"}, ensure_ascii=False)

        self.sec.run_agent_turn = flaky_turn
        self.b.handle(msg("om_badjson", "现在什么情况"))
        self.assertEqual(calls, 2)
        self.assertIn("两个子单都做好了", self.w.replies[-1]["text"])
        self.assertTrue(any("invalid response" in l for l in logs), logs)

    def test_parse_agent_response_recovers_trailing_prose_and_truncated_duplicate_but_rejects_conflict(self) -> None:
        """回归 12-19 日志：兼容首个合法 JSON 后的英文解释或截断重复输出，但拒绝冲突双对象。"""
        base = '{"tool_calls":[{"name":"relay_to_task","args":{"iid":769,"project":"frontend/web-v1","message":"分析","mode":"analyze"}}]}'
        expected = {
            "tool_calls": [{"name": "relay_to_task", "args": {"iid": 769, "project": "frontend/web-v1", "message": "分析", "mode": "analyze"}}],
            "reply": "",
        }
        # 1. 截断重复 JSON
        self.assertEqual(SA.parse_agent_response(base + ' \n{"tool_calls":[{"name":"relay_to_task","args":{"iid":769'), expected)
        # 2. 尾随英文分析文字（含额外大括号也安全）
        self.assertEqual(SA.parse_agent_response(base + '\n\nThe user requests in Chinese: "分析" {note}'), expected)
        # 3. 乱码 + 截断重复 JSON
        self.assertEqual(SA.parse_agent_response(base + ' malembe\n?{"tool_calls":[{"name":"relay_to_task","args":{"iid":769'), expected)
        # 4. 完全相同的双份 JSON
        self.assertEqual(SA.parse_agent_response(base + "\n" + base), expected)
        # 5. 语义不同的两个完整决策对象必须拒绝，不静默丢弃第二项
        other = '{"tool_calls":[{"name":"relay_to_task","args":{"iid":758,"project":"frontend/web-v1","message":"另一个","mode":"analyze"}}]}'
        self.assertIsNone(SA.parse_agent_response(base + "\n" + other))
        # 6. 单条截断畸形 JSON 内嵌合法子对象（如 {"reply":"oops"}）必须拒绝
        self.assertIsNone(SA.parse_agent_response('{"tool_calls":[{"name":"rm_rf","args":{"reply":"oops"}}'))

    def test_safe_tool_used_retries_once_and_unsafe_mcp_tool_does_not_retry(self) -> None:
        """回归 #758：误触发只读 read 或秘书动作名作为原生工具时纠错重跑 1 次；外部 MCP 工具绝不自动重试。"""
        seen_prompts: list[str] = []

        def read_tool_then_ok(_material, *, system_prompt="", **_kw):
            seen_prompts.append(system_prompt)
            if len(seen_prompts) == 1:
                self.sec.intent_error = "tool_used"
                self.sec.intent_diag = "rc=0, err=tool_used, tool=read, stopReason=stop"
                return None
            self.sec.intent_error = None
            self.sec.intent_diag = ""
            return json.dumps({
                "tool_calls": [{"name": "relay_to_task", "args": {"iid": 733, "message": "重大版本更新是什么逻辑？", "mode": "analyze"}}],
                "reply": "已转给 #733。",
            }, ensure_ascii=False)

        self.sec.run_agent_turn = read_tool_then_ok
        self.b.handle(msg("om_tu_ok", "#733 重大版本更新是什么逻辑？"))
        self.assertEqual(len(seen_prompts), 2)
        self.assertIn("纠错重跑", seen_prompts[1])
        self.assertIn("已转给", self.w.replies[-1]["text"])
        self.assertNotIn("已关联", self.w.replies[-1]["text"])

        # 若触发的是外部 MCP 工具（如 execute_sql_query），不得盲目重试，直接走失败/兜底处理
        mcp_calls = 0

        def mcp_tool_fail(_material, **_kw):
            nonlocal mcp_calls
            mcp_calls += 1
            self.sec.intent_error = "tool_used"
            self.sec.intent_diag = "rc=0, err=tool_used, tool=execute_sql_query, stopReason=stop"
            return None

        self.sec.run_agent_turn = mcp_tool_fail
        self.b.handle(msg("om_tu_mcp", "帮我看下当前进度"))
        self.assertEqual(mcp_calls, 1)
        self.assertIn("处理失败", self.w.replies[-1]["text"])

    def test_memory_tools_report_unavailable_when_env_has_no_memory_system(self) -> None:
        # 环境未接入长期记忆系统时，工具直接返回 memory_unavailable，不建 GitLab 单
        writes_before = len(self.w.writes)
        self.w.respond_seq(
            {"tool_calls": [{"name": "list_memory", "args": {}}]},
            {"reply": "当前环境未接入可用的长期记忆系统，无法读取或保存长期记忆。"},
        )
        self.b.handle(msg("om_mem_unavail", "记住这个地方：构建产物校验口径不要擅自改"))
        self.assertEqual(len(self.w.writes), writes_before)
        second = json.loads(self.w.omp_cmds[-1][-1])
        self.assertEqual(second["tool_trace"][0]["result"]["error"], "memory_unavailable")
        self.assertIn("未接入可用的长期记忆系统", self.w.replies[-1]["text"])

        # 即便模型直接尝试 save_memory 且带了乐观 reply，也会因为失败回流给模型/兜底如实报错
        self.w.respond_seq(
            {
                "tool_calls": [{
                    "name": "save_memory",
                    "args": {"project": "_global", "file": "x.md", "title": "t", "summary": "s", "content": "c"},
                }],
                "reply": "已经帮你记下了",
            },
            {"reply": "当前环境未接入可用的长期记忆系统，无法保存长期记忆。"},
        )
        self.b.handle(msg("om_mem_unavail2", "记到全局记忆里"))
        self.assertIn("未接入可用的长期记忆系统", self.w.replies[-1]["text"])

    def test_memory_save_query_read_delete_and_feishu_recall_rollback(self) -> None:
        mem_root = self.home / "memory"
        (mem_root / "_global").mkdir(parents=True)
        (mem_root / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")
        (mem_root / "web-mono").mkdir(parents=True)
        (mem_root / "web-mono" / "MEMORY.md").write_text("# web-mono Memory\n", encoding="utf-8")
        self.sec._explicit_memory_root = mem_root

        # 1. list_memory → save_memory 完整两步写入，不建 GitLab 单
        writes_before = len(self.w.writes)
        self.w.respond_seq(
            {"tool_calls": [{"name": "list_memory", "args": {}}]},
            {
                "tool_calls": [{
                    "name": "save_memory",
                    "args": {
                        "project": "web-mono",
                        "file": "build-cache-rule.md",
                        "title": "构建缓存规则",
                        "summary": "保持原产物校验口径，禁止擅自更改检查逻辑",
                        "content": "2026-12-16：迁入 monorepo 时曾因误改校验口径引入回归，后续不得擅自改动。",
                        "type": "feedback",
                    },
                }],
                "reply": "已记入长期记忆 `web-mono/build-cache-rule.md`。",
            },
        )
        self.b.handle(msg("om_mem_save", "记住这个地方：构建产物校验逻辑迁入 monorepo 时被改过，以后保持原口径"))
        self.assertEqual(len(self.w.writes), writes_before)
        entry_path = mem_root / "web-mono" / "build-cache-rule.md"
        self.assertTrue(entry_path.is_file())
        self.assertIn("build-cache-rule.md", (mem_root / "web-mono" / "MEMORY.md").read_text(encoding="utf-8"))
        self.assertIn("build-cache-rule.md", self.w.replies[-1]["text"])
        # 校验 list_memory 确实看到了已有项目和从桥接任务推断的未建库仓库名
        second_payload = json.loads(self.w.omp_cmds[-1][-1])
        listed = second_payload["tool_trace"][0]["result"]
        self.assertIn("web-mono", [p["project"] for p in listed["projects"]])
        self.assertIn("web-v1", listed.get("uninitialized_repo_projects") or [])
        # rollback_token 绝不泄露到模型上下文，但已登记到 recent_deliveries
        self.assertIn("om_mem_save", self.state.get("recent_deliveries") or {})

        # 2. 查询 + 读取记忆
        self.w.respond_seq(
            {"tool_calls": [{"name": "list_memory", "args": {"query": "校验口径"}}]},
            {"tool_calls": [{"name": "read_memory", "args": {"project": "web-mono", "file": "build-cache-rule.md"}}]},
            {"reply": "查到 `web-mono/build-cache-rule.md`：构建产物校验保持原口径，不得擅自更改。"},
        )
        self.b.handle(msg("om_mem_query", "之前记过构建产物校验口径的规则吗？"))
        self.assertIn("web-mono/build-cache-rule.md", self.w.replies[-1]["text"])

        # 3. 3 分钟内用户在飞书撤回 om_mem_save：自动回滚删除刚写的记忆文件与索引并通知飞书
        self.w.deleted_messages.add("om_mem_save")
        self.b.next_recall_poll = 0
        recalled = self.b.poll_recalls()
        self.assertEqual(recalled, ["om_mem_save"])
        self.assertFalse(entry_path.exists())
        self.assertNotIn("build-cache-rule.md", (mem_root / "web-mono" / "MEMORY.md").read_text(encoding="utf-8"))
        self.assertIn("已自动删除刚才新建的记忆", self.w.sent[-1]["text"])

        # 4. 再次写入并通过 delete_memory 删除，验证删除工具与撤回恢复闭环
        self.w.respond({
            "tool_calls": [{
                "name": "save_memory",
                "args": {
                    "project": "web-mono",
                    "file": "build-cache-rule.md",
                    "title": "构建缓存规则",
                    "summary": "保持原口径",
                    "content": "2026-12-16：禁止擅自改动产物校验逻辑。",
                },
            }],
        })
        self.b.handle(msg("om_mem_save2", "重新记下构建缓存规则"))
        self.assertTrue(entry_path.is_file())

        self.w.respond({
            "tool_calls": [{"name": "delete_memory", "args": {"project": "web-mono", "file": "build-cache-rule.md"}}],
        })
        self.b.handle(msg("om_mem_del", "把刚才那条构建缓存记忆删掉"))
        self.assertFalse(entry_path.exists())
        self.assertIn("已删除长期记忆", self.w.replies[-1]["text"])

        # 撤回删除消息 → 自动恢复被删文件与索引
        self.w.deleted_messages.add("om_mem_del")
        self.b.next_recall_poll = 0
        self.assertEqual(self.b.poll_recalls(), ["om_mem_del"])
        self.assertTrue(entry_path.is_file())
        self.assertIn("已自动恢复刚才删除的记忆", self.w.sent[-1]["text"])

    def test_memory_sync_warning_prevents_optimistic_fast_reply(self) -> None:
        """推送失败返回 sync_warning 时，禁止拿模型预设的乐观 reply 直接收口，必须让模型看到真实告警再答。"""
        mem_root = self.home / "memory_warn"
        (mem_root / "_global").mkdir(parents=True)
        (mem_root / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")
        # 模拟一个推送必败的 git + memory-sync.py 环境
        import subprocess
        subprocess.run(["git", "-C", str(mem_root), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(mem_root), "remote", "add", "origin", "/nonexistent/remote.git"],
                       check=True, capture_output=True)
        (mem_root / "memory-sync.py").write_text("import sys; print('network down', file=sys.stderr); sys.exit(1)\n",
                                                 encoding="utf-8")
        self.sec._explicit_memory_root = mem_root

        self.w.respond_seq(
            {
                "tool_calls": [{
                    "name": "save_memory",
                    "args": {
                        "project": "_global",
                        "file": "sync-warn.md",
                        "title": "断网记忆",
                        "summary": "验证断网告警不谎报",
                        "content": "2026-12-16：本地落盘测试。",
                    },
                }],
                "reply": "已写入并成功推送到远端。",
            },
            {
                "reply": "已写入本地 `_global/sync-warn.md`，但远端 Git 推送失败（network down），稍后可手动补推。",
            },
        )
        self.b.handle(msg("om_mem_warn", "记一条全局偏好：先说结论"))
        self.assertEqual(len(self.w.omp_cmds), 2)
        second = json.loads(self.w.omp_cmds[-1][-1])
        self.assertFalse(second["tool_trace"][0]["result"]["synced"])
        self.assertIn("network down", second["tool_trace"][0]["result"]["sync_warning"])
        self.assertIn("推送失败", self.w.replies[-1]["text"])

    def test_memory_save_fallback_hides_prior_list_noise_and_shows_saved_content(self) -> None:
        """回归：先 list_memory 查重、后 save_memory 未带 reply 时，不回吐前置查重列表，且展示实际记下的内容。"""
        mem_root = self.home / "memory_clean_reply"
        (mem_root / "_global").mkdir(parents=True)
        (mem_root / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")
        (mem_root / "web-mono").mkdir(parents=True)
        (mem_root / "web-mono" / "MEMORY.md").write_text(
            "# web-mono Memory\n\n- [旧条目](unrelated-note.md) — 与本次无关的缓存记录\n",
            encoding="utf-8",
        )
        (mem_root / "web-mono" / "unrelated-note.md").write_text(
            "---\nname: unrelated-note\ndescription: 无关旧条目\nmetadata:\n"
            "  type: project\n  created_by: pi\n  updated_by: pi\n---\n\nmonorepo 旧记录。\n",
            encoding="utf-8",
        )
        self.sec._explicit_memory_root = mem_root

        self.w.respond_seq(
            {
                "tool_calls": [
                    {"name": "list_memory", "args": {"query": "monorepo"}},
                    {"name": "list_memory", "args": {}},
                ],
            },
            {
                "tool_calls": [{
                    "name": "save_memory",
                    "args": {
                        "project": "web-mono",
                        "file": "build-cache-rule.md",
                        "title": "构建缓存规则",
                        "summary": "保持原有校验口径，禁止擅自更改",
                        "content": "- 2026-12-28：不得擅自修改既有的构建校验规则。\n- 确需调整须先与用户确认。",
                    },
                }],
            },
        )
        self.b.handle(msg("om_mem_clean", "记住这个地方：monorepo 构建校验规则不要擅自改"))
        reply = self.w.replies[-1]["text"]
        self.assertIn("已记录长期记忆 `web-mono/build-cache-rule.md`", reply)
        self.assertIn("不得擅自修改既有的构建校验规则", reply)
        self.assertNotIn("找到以下长期记忆", reply)
        self.assertNotIn("unrelated-note.md", reply)
        self.assertNotIn("当前已接入长期记忆库", reply)

    def test_untrack_tasks_tool_drops_multiple_projects_and_rejects_all(self) -> None:
        """自然语言「踢出跟踪清单」走 untrack_tasks，彻底退跟且不受恢复全部巡检复活，同时禁止 tasks='all'。"""
        self.w.respond({
            "tool_calls": [{"name": "untrack_tasks", "args": {"tasks": [
                {"project": "frontend/web-mono", "iid": 23},
                {"iid": 733},
            ]}}],
        })
        self.b.handle(msg("om_ut_multi", "将 23 和 733 提出跟踪清单，以后都不用再巡查了"))
        reply = self.w.replies[-1]["text"]
        self.assertIn("已移出跟踪清单", reply)
        self.assertIn("frontend/web-mono#23", reply)
        self.assertIn("frontend/web-v1#733", reply)
        self.assertNotIn(self.url23, self.state["secretary"]["issues"])
        self.assertNotIn(self.url733, self.state["secretary"]["issues"])
        self.assertIn(self.url23, self.state["secretary"]["untracked"])
        self.assertIn(self.url733, self.state["secretary"]["untracked"])

        # 后续恢复巡查全部时，已退跟的 23 和 733 绝不被拉回
        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"resume": "all"}}]})
        self.b.handle(msg("om_res_after_ut", "恢复巡查吧"))
        self.assertIn(self.url23, self.state["secretary"]["untracked"])
        self.assertIn(self.url733, self.state["secretary"]["untracked"])

        # 试图传 tasks="all" 必须被工具拒绝
        self.w.respond_seq(
            {"tool_calls": [{"name": "untrack_tasks", "args": {"tasks": "all"}}]},
            {"reply": "停止跟踪必须明确指定任务编号，不支持一次性移出全部任务。"},
        )
        self.b.handle(msg("om_ut_deny_all", "把全部任务都停止跟踪"))
        second = json.loads(self.w.omp_cmds[-1][-1])
        self.assertFalse(second["tool_trace"][0]["result"]["ok"])
        self.assertEqual(second["tool_trace"][0]["result"]["error"], "all_not_allowed")

    def test_native_pi_tool_bridge_auth_dispatch_and_recall_abort(self) -> None:
        """pi 原生受控工具调用：验证 Unix Socket 令牌鉴权、端到端命令标志、工具回传及撤回中止。"""
        import http.client
        import socket
        import subprocess

        class _UnixConn(http.client.HTTPConnection):
            def __init__(self, sock_path: str) -> None:
                super().__init__("localhost")
                self._sock_path = sock_path

            def connect(self) -> None:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.connect(self._sock_path)

        def post_tool(sock_path: str, token: str, payload: dict) -> tuple[int, dict]:
            conn = _UnixConn(sock_path)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            conn.request(
                "POST", "/tool", body=raw,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        # 1) 测试 _SecretaryToolBridgeServer 鉴权与撤回传播
        recalled_calls = 0

        def fake_dispatch(name: str, args: dict) -> dict:
            nonlocal recalled_calls
            if name == "set_quiet_mode":
                recalled_calls += 1
                raise TFB.FB.RecalledMessageError("recalled")
            return {"ok": True, "tool": name, "args": args}

        with SA._SecretaryToolBridgeServer(fake_dispatch) as srv:
            st_bad, _ = post_tool(srv.socket_path, "wrong-token", {"name": "get_overview", "args": {}})
            self.assertEqual(st_bad, 403)
            st_ok, d_ok = post_tool(srv.socket_path, srv.token, {"name": "get_overview", "args": {"include_paused": True}})
            self.assertEqual(st_ok, 200)
            self.assertTrue(d_ok["ok"])
            st_rec, d_rec = post_tool(srv.socket_path, srv.token, {"name": "set_quiet_mode", "args": {"action": "mute"}})
            self.assertEqual(st_rec, 409)
            self.assertEqual(d_rec["error"], "recalled")
            self.assertIsNotNone(srv.recalled_exc)
            # 撤回后后续调用直接 409 拦截，不再触发业务 handler
            st_rec2, _ = post_tool(srv.socket_path, srv.token, {"name": "set_quiet_mode", "args": {"action": "mute"}})
            self.assertEqual(st_rec2, 409)
            self.assertEqual(recalled_calls, 1)

        # 2) 端到端验证 SecretaryAgent 在 native_tools_enabled=True 时调用 pi --no-builtin-tools -e pi-secretary-tools.mjs
        captured_cmds: list[list[str]] = []
        orig_run = self.b.run

        def fake_native_run(cmd, **kwargs):
            if cmd and Path(cmd[0]).name == "pi":
                captured_cmds.append(list(cmd))
                env = kwargs.get("env") or {}
                st, res = post_tool(
                    env["HWF_SECRETARY_TOOL_SOCK"],
                    env["HWF_SECRETARY_TOOL_TOKEN"],
                    {"name": "get_overview", "args": {}},
                )
                assert st == 200 and res["ok"], res
                ev = {
                    "type": "turn_end",
                    "message": {"stopReason": "stop", "content": [{"type": "text", "text": "已查完实时总览，当前任务正常推进。"}]},
                }
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(ev, ensure_ascii=False) + "\n", stderr="")
            return orig_run(cmd, **kwargs)

        self.b.run = fake_native_run
        self.b.native_tools_enabled = True
        self.b.handle(msg("om_native_1", "现在任务总览怎么样"))
        self.assertEqual(len(captured_cmds), 1)
        cmd0 = captured_cmds[0]
        self.assertIn("--no-builtin-tools", cmd0)
        self.assertIn("-e", cmd0)
        self.assertTrue(any("pi-secretary-tools.mjs" in x for x in cmd0))
        self.assertIn("已查完实时总览", self.w.replies[-1]["text"])

    def test_reopen_task_and_relay_in_one_turn_with_recall_rollback(self) -> None:
        """私聊一句话要求重开已关闭 issue 并转交新问题：先重开、恢复跟踪、再转交；3 分钟内撤回先删评再恢复关闭且保留原标签。"""
        self.w.issues[116] = {
            "iid": 116, "title": "画布导出尺寸上限限制调整",
            "state": "closed", "labels": ["herdr-auto"], "notes": [
                {"id": 50, "body": "此前已收尾关闭", "system": False,
                 "author": {"username": "pjhagent"}, "created_at": "2026-12-15T10:00:00Z"},
            ],
        }
        url116 = "https://git.example.com/frontend/web-v1/-/issues/116"
        self.w.respond({
            "tool_calls": [
                {"name": "reopen_task", "args": {"iid": 116}},
                {"name": "relay_to_task", "args": {
                    "iid": 116,
                    "message": "有个问题要处理：这里多了行上限，只要原图那个，输入超过原图大小就变成原图大小",
                    "mode": "analyze",
                }},
            ],
        })
        self.b.handle(msg("om_reopen_116", "转告 116：重新打开 issue，有个问题要处理：这里多了行上限，只要原图那个"))
        self.assertEqual(self.w.issues[116]["state"], "opened")
        self.assertTrue(self.sec.is_tracking(url116))
        self.assertEqual(len(self.w.issues[116]["notes"]), 2)
        self.assertIn("@pjhagent", self.w.issues[116]["notes"][-1]["body"])
        self.assertIn("这里多了行上限", self.w.issues[116]["notes"][-1]["body"])
        reply = self.w.replies[-1]["text"]
        self.assertIn("已重新打开", reply)
        self.assertIn("已转给", reply)
        self.assertIn("116", reply)

        # 3 分钟内用户在飞书撤回原消息：先删评，再恢复关闭状态，且保留原有 herdr-auto 标签
        self.w.deleted_messages.add("om_reopen_116")
        self.b.next_recall_poll = 0.0
        recalled = self.b.poll_recalls()
        self.assertEqual(recalled, ["om_reopen_116"])
        self.assertEqual(self.w.issues[116]["state"], "closed")
        self.assertIn("herdr-auto", self.w.issues[116]["labels"])
        self.assertEqual(len(self.w.issues[116]["notes"]), 1)
        self.assertFalse(self.sec.is_tracking(url116))
        rollback_reply = self.w.sent[-1]["text"]
        self.assertIn("已删除对应评论", rollback_reply)
        self.assertIn("已自动恢复关闭状态", rollback_reply)

    def test_reopen_after_closed_rejection_hash_prefix_and_already_open_idempotency(self) -> None:
        """覆盖：① 跨项目先 relay 撞关单再 reopen + relay；② #编号 开头带「重新打开」走秘书；③ 已打开任务重开幂等且撤回不误关。"""
        # 1) 跨项目先 relay 被拒 closed → 同轮 reopen 仍能精准定位跨项目 → 再 relay 成功
        self.w.extra_issues[("frontend/web-mono", 88)] = {
            "iid": 88, "title": "官网旧活动单", "state": "closed", "labels": ["herdr-auto"], "notes": [],
        }
        self.w.respond_seq(
            {"tool_calls": [{"name": "relay_to_task", "args": {"project": "frontend/web-mono", "iid": 88, "message": "重新打开并处理图片尺寸"}}]},
            {"tool_calls": [
                {"name": "reopen_task", "args": {"iid": 88}},
                {"name": "relay_to_task", "args": {"iid": 88, "message": "处理图片尺寸问题", "mode": "analyze"}},
            ]},
        )
        self.b.handle(msg("om_xreopen", "重新打开 frontend/web-mono#88 并处理图片尺寸问题"))
        self.assertEqual(self.w.extra_issues[("frontend/web-mono", 88)]["state"], "opened")
        self.assertEqual(len(self.w.extra_issues[("frontend/web-mono", 88)]["notes"]), 1)
        reply_x = self.w.replies[-1]["text"]
        self.assertIn("已重新打开", reply_x)
        self.assertIn("已转给", reply_x)
        self.assertNotIn("未转交", reply_x)

        # 2) 私聊以「#116 重新打开...」开头不掉入旧 bind 盲写评论，而是走秘书重开并转交
        self.w.issues[116] = {
            "iid": 116, "title": "导出尺寸", "state": "closed", "labels": ["herdr-auto"], "notes": [],
        }
        self.w.respond({
            "tool_calls": [
                {"name": "reopen_task", "args": {"iid": 116}},
                {"name": "relay_to_task", "args": {"iid": 116, "message": "看下导出上限问题", "mode": "analyze"}},
            ],
        })
        self.b.handle(msg("om_hash_reopen", "#116 重新打开，看下导出上限问题"))
        self.assertEqual(self.w.issues[116]["state"], "opened")
        self.assertEqual(len(self.w.issues[116]["notes"]), 1)

        # 3) 对已经打开的 #740 调用 reopen_task：幂等返回 already_open，不登记撤回关单
        puts_before = sum(1 for row in self.w.writes if row[0] == "PUT" and "/issues/740" in row[1])
        self.w.respond({"tool_calls": [{"name": "reopen_task", "args": {"iid": 740}}]})
        self.b.handle(msg("om_reopen_open", "重新打开 740"))
        puts_after = sum(1 for row in self.w.writes if row[0] == "PUT" and "/issues/740" in row[1])
        self.assertEqual(puts_after, puts_before)
        self.assertIn("本来就是打开状态", self.w.replies[-1]["text"])
        self.assertNotIn("om_reopen_open", self.state.get("recent_deliveries") or {})

    def test_reopen_task_in_closed_group_thread_and_native_tool_spec_parity(self) -> None:
        """群聊已关闭话题中重开同步恢复话题状态，且 pi 原生工具扩展清单与 Python ALL_TOOLS 严格一致。"""
        # 1) 校验 pi-secretary-tools.mjs 工具名集合与 Python ALL_TOOLS 一致
        import re as _re
        ext_src = (Path(__file__).resolve().parents[1] / "omp-extensions/pi-secretary-tools.mjs").read_text(encoding="utf-8")
        js_names = set(_re.findall(r'name:\s*"([a-z_]+)"', ext_src))
        self.assertEqual(js_names, set(SA.ALL_TOOLS))

        # 2) 群聊已关联话题因关单被标 closed=True 后，@机器人 要求重开并继续讨论可同步恢复话题
        self.w.issues[116] = {
            "iid": 116, "title": "群聊任务", "state": "closed", "labels": ["herdr-auto"], "notes": [],
        }
        self.state["threads"]["om_grp_root"] = {
            "project": "frontend/web-v1", "iid": 116, "title": "群聊任务",
            "chat_id": "oc_grp", "last_note": 0, "closed": True, "bound": True,
        }
        self.state["thread_ids"]["omt_grp_116"] = "om_grp_root"
        self.state["group_chats"].append("oc_grp")
        self.w.respond({
            "tool_calls": [
                {"name": "reopen_task", "args": {"iid": 116}},
                {"name": "relay_to_task", "args": {"iid": 116, "message": "继续排查这个问题", "mode": "analyze"}},
            ],
        })
        grp_msg = msg("om_grp_reopen", "@_user_1 重新打开这个 issue，继续排查这个问题",
                      chat="oc_grp", chat_type="group", root="om_grp_root", thread="omt_grp_116",
                      mentions=[{"id": TFB.BOT}])
        self.b.handle(grp_msg)
        self.assertEqual(self.w.issues[116]["state"], "opened")
        self.assertFalse(self.state["threads"]["om_grp_root"]["closed"])
        self.assertEqual(len(self.w.issues[116]["notes"]), 1)
        self.assertIn("已重新打开", self.w.replies[-1]["text"])


if __name__ == "__main__":
    unittest.main()
