"""聚焦验证秘书（私聊窗口）：Agent 每条发言马上转、对转达点回复回到对应 issue、巡检有变化才发、提问失败回总览。"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from urllib.parse import unquote

SPEC = importlib.util.spec_from_file_location(
    "test_feishu_bridge_shared", Path(__file__).resolve().parent / "test_feishu_bridge.py")
assert SPEC is not None and SPEC.loader is not None
TFB = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TFB
SPEC.loader.exec_module(TFB)
FB, ok, msg, ME = TFB.FB, TFB.ok, TFB.msg, TFB.ME
SEC = FB.secretary_module()

URL7 = "https://git.example.com/frontend/web-v1/-/issues/7"


class World(TFB.World):
    def __init__(self) -> None:
        super().__init__()
        self.issues[7].update(labels=["状态:开发中"])
        self.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": "in-progress"}
        self.agent_status = "working"
        self.agents: list[dict] = []
        self.pane_screens: dict[str, str] = {}
        self.ps_output = ""
        self.send_failures = 0  # 接下来几次往私聊发消息返回失败
        self.omp_out = ""
        self.omp_cmds: list[list[str]] = []
        self.label_events: list[dict] = []
        self.nudges: list[tuple[str, str]] = []  # 秘书直接打进调度者终端的催办 (pane, 文本)
        self.nudge_unreachable = False

    def __call__(self, cmd, input=None, env=None, cwd=None, **kw):
        if cmd[:2] == ["hc", "send"]:
            if self.nudge_unreachable:
                return subprocess.CompletedProcess(cmd, 1, "", "terminal not found")
            self.nudges.append((cmd[-2], cmd[-1]))
            return ok({"sent": True})
        if cmd[0] == "glab" and "/resource_label_events" in cmd[cmd.index("-X") + 2]:
            return ok(self.label_events)
        if cmd[0] == sys.executable and cmd[1].endswith("find-scheduler.py"):
            return ok(self.owner)
        if cmd[0] == "lark-cli" and cmd[1:3] == ["im", "+messages-send"] and self.send_failures:
            self.send_failures -= 1
            return ok({"ok": False, "error": {"message": "TLS handshake timeout"}})
        if cmd[:2] == ["hc", "ls"]:
            terms = [
                {
                    "address": a.get("pane_id") or a.get("address") or "",
                    "name": a.get("name"),
                    "state": "live",
                    "status": a.get("agent_status") or a.get("status") or "unknown",
                    "cwd": a.get("cwd") or "",
                }
                for a in self.agents
            ]
            return ok({"hidden_finished": 0, "terminals": terms})
        if cmd[:2] == ["hc", "get"]:
            target = cmd[-1]
            found = next((a for a in self.agents if a.get("pane_id") == target or a.get("name") == target), None)
            if target == self.owner.get("live_pane"):
                st = self.agent_status
            else:
                st = (found.get("agent_status") if found else None) or self.agent_status
            return ok({
                "address": (found.get("pane_id") if found else target),
                "name": (found.get("name") if found else None),
                "state": "live",
                "status": {"state": st},
                "cwd": (found.get("cwd") if found else ""),
                "labels": (found.get("labels") if found else {}) or {},
            })
        if cmd[:2] == ["hc", "read"]:
            target = cmd[-1]
            return ok({"complete": True, "how": "screen", "text": self.pane_screens.get(target, "")})
        if cmd[0] == "ps":
            return subprocess.CompletedProcess(cmd, 0, self.ps_output, "")
        if cmd[0] in ("omp", "pi"):
            self.omp_cmds.append(cmd)
        if cmd[0] in ("omp", "pi") and getattr(self, "omp_queue", None):
            out = self.omp_queue.pop(0)
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[0] in ("omp", "pi") and self.omp_out:
            return subprocess.CompletedProcess(cmd, 0, self.omp_out, "")
        return super().__call__(cmd, input, env, cwd, **kw)

    def respond(self, decision: dict) -> None:
        self.omp_queue = []
        self.omp_out = json.dumps({"type": "turn_end", "message": {"content": [
            {"type": "text", "text": json.dumps(decision, ensure_ascii=False)}]}})

    def respond_seq(self, *decisions: dict) -> None:
        self.omp_out = ""
        self.omp_queue = [
            json.dumps({"type": "turn_end", "message": {"content": [
                {"type": "text", "text": json.dumps(d, ensure_ascii=False)}]}})
            for d in decisions
        ]

    def agent_note(self, iid: int, body: str, at: str = "") -> None:
        self.gitlab_comment(iid, body)
        self.issues[iid]["notes"][-1]["author"]["username"] = "pjhagent"
        if at:
            self.issues[iid]["notes"][-1]["created_at"] = at

    def ship(self, iid: int, at: str) -> None:
        self.issues[iid]["labels"] = ["状态:待上线"]
        self.label_events.append({"action": "remove", "label": {"name": "状态:开发中"}, "created_at": at})
        self.label_events.append({"action": "add", "label": {"name": "状态:待上线"}, "created_at": at})


class SecretaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.w = World()
        self.state: dict = {}
        # 固定为本机当地时间上午 10:00，保证白天巡检用例在任意时区都不意外落入 23:00-09:00 夜间静默窗口
        self.now = datetime(2026, 11, 30, 10, 0, 0).timestamp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "state").mkdir()
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {URL7: {
            "project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}}}))
        cfg = {"gitlab_host": "git.example.com", "default_project": "frontend/web-v1",
               "users": {ME: "pengjh"}, "bot_open_id": TFB.BOT}
        self.b = FB.Bridge(cfg, self.state, run=self.w, user_token="tok", now=lambda: self.now,
                           upload=lambda p, f: "", media_dir=self.home / "media")
        self.b.sleep = lambda _: None
        self.b._secretary = SEC.Secretary(self.b, home=self.home)
        self.b.handle(msg("om_hi", "帮助"))  # 私聊里第一次说话就记下这个窗口
        self.sec = self.b.secretary
        self.sec.poll()

    def waiting(self) -> None:
        self.w.issues[7]["labels"] = ["状态:等你处理"]

    def forwarded(self) -> list[dict]:
        return self.w.sent[1:]

    def poll_bridge_and_secretary(self) -> None:
        watched = self.sec.watched()
        snapshot = self.b.gitlab_poll_snapshot(watched)
        self.b.poll_gitlab(snapshot, watched)
        self.sec.poll(snapshot=snapshot, watched=watched)

    def watch_for_review(self, iid, *, project="frontend/web-v1", status="standby"):
        path = self.home / "state/gitlab-inbox.json"
        inbox = json.loads(path.read_text())
        url = f"https://git.example.com/{project}/-/issues/{iid}"
        inbox.setdefault("watched_issues", {})[url] = {
            "project": project, "iid": iid, "title": f"工单 {iid}", "status": status,
            "kind": "assigned_user", "actor": "colleague", "event_key": f"todo:{iid}",
        }
        path.write_text(json.dumps(inbox))
        return url

    def test_standby_activation_forwards_all_new_replies_without_replaying_history(self) -> None:
        self.w.issues[8] = {"iid": 8, "state": "opened", "notes": []}
        self.watch_for_review(8)
        old = datetime.fromtimestamp(self.now - 60, timezone.utc).isoformat()
        self.w.agent_note(8, "旧答复不回放", old)
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        self.assertFalse(any("/issues/8/notes?" in path for path in self.w.reads))
        first = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        self.w.agent_note(8, "GitLab 新答复 0", first)
        self.now += 30
        self.watch_for_review(8, status="active")
        recent = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        for i in range(1, 23):
            self.w.agent_note(8, f"GitLab 新答复 {i}", recent)
        before = len(self.w.sent)
        self.poll_bridge_and_secretary()
        self.poll_bridge_and_secretary()
        actual = [m["text"].splitlines()[-1] for m in self.w.sent[before:]]
        self.assertEqual(actual, [f"GitLab 新答复 {i}" for i in range(23)])

    def test_legacy_standby_record_can_recover_replies_after_activation(self) -> None:
        self.w.issues[8] = {"iid": 8, "state": "opened", "notes": []}
        url = self.watch_for_review(8, status="active")
        self.sec.state["issues"][url] = {
            "project": "frontend/web-v1", "iid": 8, "standby": True, "last_agent_at": self.now,
        }
        old = datetime.fromtimestamp(self.now - 60, timezone.utc).isoformat()
        recent = datetime.fromtimestamp(self.now + 5, timezone.utc).isoformat()
        self.w.agent_note(8, "旧答复不回放", old)
        self.w.agent_note(8, "升级后收到答复", recent)
        self.poll_bridge_and_secretary()
        self.assertEqual([m["text"].splitlines()[-1] for m in self.forwarded() if "答复" in m["text"]],
                         ["升级后收到答复"])

    def test_relay_sets_note_cursor_on_existing_standby_issue(self) -> None:
        self.w.issues[8] = {"iid": 8, "state": "opened", "notes": []}
        url = self.watch_for_review(8)
        self.poll_bridge_and_secretary()
        self.sec.relay(url, msg("om_standby", "先分析一下"), "先分析一下")
        self.assertEqual(self.sec.state["issues"][url].get("last_note"), self.state["posted_notes"][-1])
        self.w.agent_note(8, "已回复飞书的请求")
        cursor = self.sec.state["issues"][url]["last_note"]
        self.sec.relay(url, msg("om_followup", "继续分析"), "继续分析")
        self.assertEqual(self.sec.state["issues"][url]["last_note"], cursor)
        before = len(self.w.sent)
        self.poll_bridge_and_secretary()
        self.assertEqual([m["text"].splitlines()[-1] for m in self.w.sent[before:]], ["已回复飞书的请求"])

    def test_group_sync_continues_while_secretary_is_standby_or_paused(self) -> None:
        self.state["group_chats"].append("oc_group")
        for iid, state in ((8, "standby"), (9, "paused")):
            with self.subTest(state=state):
                self.w.issues[iid] = {"iid": iid, "state": "opened", "notes": []}
                url = self.watch_for_review(iid, status="standby" if state == "standby" else "active")
                if state == "paused":
                    self.sec.state["patrol_paused"][url] = {}
                root = f"om_group_{iid}"
                self.state["threads"][root] = {
                    "project": "frontend/web-v1", "iid": iid, "chat_id": "oc_group", "last_note": 0,
                }
                body = f"群聊同步 {state}"
                self.w.agent_note(iid, body)
                self.w.reads.clear()
                self.poll_bridge_and_secretary()
                self.poll_bridge_and_secretary()
                self.assertEqual(sum(body in r["text"] for r in self.w.replies), 1)
                self.assertFalse(any(body in m["text"] for m in self.w.sent))
                self.assertEqual(sum(f"/issues/{iid}/notes?" in path for path in self.w.reads), 1)

    def test_batch_project_403_preserves_tracking_and_other_project_deliveries(self) -> None:
        project = "restricted/project"
        self.w.extra_issues[(project, 8)] = {"iid": 8, "state": "opened", "notes": []}
        url = self.watch_for_review(8, project=project, status="active")
        self.state["group_chats"].append("oc_group")
        for root, path, iid, last_note in (("om_bad", project, 8, 0), ("om_ok", "frontend/web-v1", 7, 70)):
            self.state["threads"][root] = {
                "project": path, "iid": iid, "chat_id": "oc_group", "last_note": last_note,
            }
        self.poll_bridge_and_secretary()
        inbox_path = self.home / "state/gitlab-inbox.json"
        inbox = json.loads(inbox_path.read_text())
        inbox["watched_issues"][url]["event_key"] = "todo:retry"
        inbox_path.write_text(json.dumps(inbox))
        original = self.b.run

        def fail_project(cmd, **kwargs):
            if cmd[:2] == ["glab", "api"] and unquote(cmd[6]).startswith(f"projects/{project}/issues?"):
                return subprocess.CompletedProcess(cmd, 1, "", "403 Forbidden (HTTP 403)")
            return original(cmd, **kwargs)

        self.b.run = fail_project
        self.w.agent_note(7, "正常项目的新答复")
        self.poll_bridge_and_secretary()
        self.assertFalse(self.state["threads"]["om_bad"].get("closed"))
        self.assertIn(url, self.sec.state["issues"])
        self.assertEqual(self.sec.state["announced"][url], "todo:8")
        self.assertIn("正常项目的新答复", self.forwarded()[-1]["text"])
        self.assertIn("正常项目的新答复", self.w.replies[-1]["text"])
        self.b.run = original
        self.poll_bridge_and_secretary()
        self.assertEqual(self.sec.state["announced"][url], "todo:retry")

    def test_batch_project_transient_error_reaches_outer_backoff(self) -> None:
        self.watch_for_review(8, project="overloaded/project")
        original = self.b.run
        for failure in ("HTTP 429", "HTTP 500", "HTTP 502", "TLS handshake timeout"):
            with self.subTest(failure=failure):
                def fail_project(cmd, **kwargs):
                    if cmd[:2] == ["glab", "api"] and "overloaded/project" in unquote(cmd[6]):
                        return subprocess.CompletedProcess(cmd, 1, "", failure)
                    return original(cmd, **kwargs)

                self.b.run = fail_project
                with self.assertRaisesRegex(FB.BridgeError, failure):
                    self.poll_bridge_and_secretary()

    def test_new_watch_registered_after_snapshot_is_announced_next_round(self) -> None:
        watched = self.sec.watched()
        snapshot = self.b.gitlab_poll_snapshot(watched)
        self.w.issues[8] = {"iid": 8, "state": "opened", "notes": []}
        url = self.watch_for_review(8)
        self.sec.poll(snapshot=snapshot, watched=watched)
        self.assertNotIn(url, self.sec.state["announced"])
        self.poll_bridge_and_secretary()
        self.assertEqual(self.sec.state["announced"][url], "todo:8")
        self.assertIn("新登记待你处理", self.forwarded()[-1]["text"])

    def test_shared_round_batches_status_and_reads_one_note_page_per_changed_issue(self) -> None:
        self.state["group_chats"].append("oc_group")
        self.state["threads"]["om_7"] = {"project": "frontend/web-v1", "iid": 7, "chat_id": "oc_group",
                                          "last_note": 70}
        self.w.agent_note(7, "@pengjh 已完成分析。\n<!-- hwf-kind:answer -->")
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        self.assertEqual(len(self.w.reads), 2)
        self.assertIn("/issues?state=all&per_page=100&iids[]=7", self.w.reads[0])
        self.assertIn("/issues/7/notes?sort=desc&order_by=created_at&per_page=20&page=1", self.w.reads[1])
        self.assertIn("已完成分析", self.w.replies[-1]["text"])
        self.assertIn("已完成分析", self.forwarded()[-1]["text"])
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        self.assertEqual(len(self.w.reads), 1)
        self.assertIn("&iids[]=7", self.w.reads[0])

    def test_paused_forwards_notes_while_standby_only_refreshes_status(self) -> None:
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.w.issues[8] = {"iid": 8, "title": "待开工", "state": "opened", "notes": []}
        self.sec.state["patrol_paused"][URL7] = {}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7}},
            "watched_issues": {url8: {"project": "frontend/web-v1", "iid": 8, "status": "standby"}},
        }))
        self.w.agent_note(7, "@pengjh 暂停期间的重要交卷\n<!-- hwf-kind:delivery-done -->")
        self.w.agent_note(8, "@pengjh 未启动")
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        # standby(#8) 仅刷新状态不拉评论；暂停巡检的 #7 仍会拉取并转发交卷/答复等实时评论
        self.assertIn("&iids[]=7&iids[]=8", self.w.reads[0])
        self.assertTrue(any("/issues/7/notes?" in p for p in self.w.reads))
        self.assertFalse(any("/issues/8/notes?" in p for p in self.w.reads))
        self.assertEqual(len(self.forwarded()), 1)
        self.assertIn("暂停期间的重要交卷", self.forwarded()[0]["text"])
        self.w.issues[8]["state"] = "closed"
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        self.assertNotIn(url8, self.sec.state["issues"])
        self.assertFalse(any("/issues/8/notes?" in path for path in self.w.reads))

    def test_shared_round_catches_up_multiple_pages_once_for_both_consumers(self) -> None:
        self.state["group_chats"].append("oc_group")
        self.state["threads"]["om_7"] = {"project": "frontend/web-v1", "iid": 7, "chat_id": "oc_group",
                                          "last_note": 70}
        for i in range(23):
            self.w.agent_note(7, f"@pengjh 第 {i} 条\n<!-- hwf-kind:answer -->")
        groups_before = len(self.w.replies)
        self.w.reads.clear()
        self.poll_bridge_and_secretary()
        note_pages = [path for path in self.w.reads if "/notes?" in path]
        self.assertEqual([path.rsplit("=", 1)[-1] for path in note_pages], ["1", "2"])
        self.assertEqual(len(self.w.replies) - groups_before, 23)
        self.assertEqual(len(self.forwarded()), 23)
        self.assertIn("第 0 条", self.forwarded()[0]["text"])
        self.assertIn("第 22 条", self.forwarded()[-1]["text"])

    def test_record_without_watermark_does_not_stop_forwarding(self) -> None:
        # 外部登记只带身份时按第一次看到处理：不回放旧评论，也不能让整轮巡检崩掉。
        self.state["secretary"]["issues"][URL7] = {"project": "frontend/web-v1", "iid": 7, "title": "x"}
        self.sec.poll()
        self.assertEqual(self.forwarded(), [])
        self.assertEqual(self.state["secretary"]["issues"][URL7]["last_note"], 70)
        self.w.agent_note(7, "新的进展")
        self.sec.poll()
        self.assertIn("新的进展", self.forwarded()[-1]["text"])

    def test_first_private_message_learns_chat_and_only_sets_watermark(self) -> None:
        self.assertEqual(self.state["secretary"]["chat_id"], "oc_1")
        self.assertEqual(len(self.w.sent), 1)  # 只有一段说明，旧评论不回放
        self.assertIn("秘书", self.w.sent[0]["text"])
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)
        self.assertFalse(self.w.replies[-1]["in_thread"])  # 私聊里就地回，不开话题
        self.assertEqual(self.state["secretary"]["issues"][URL7]["last_note"], 70)
        self.b.handle(msg("om_hi2", "帮助"))
        self.assertEqual(len(self.w.sent), 1)  # 同一窗口不重复发说明

    def test_group_message_does_not_become_secretary_chat(self) -> None:
        self.b.handle(msg("om_g", "进度", chat="oc_g", chat_type="group", mentions=[{"id": TFB.BOT}]))
        self.assertEqual(self.state["secretary"]["chat_id"], "oc_1")
        self.assertIn("尚未新建或启动", self.w.replies[-1]["text"])

    def test_question_only_scheduler_can_answer_is_relayed_with_known_status(self) -> None:
        # 引用调度者的发言问「为什么」，只有调度者答得了：原话转过去，回执里顺带说秘书看到的现状，不替它解释。
        self.w.agent_note(7, "尚未交付，后端回退演练还缺一个确认")
        self.sec.poll()
        forwarded = next(reversed(self.sec.state["msgs"]))
        self.w.respond({
            "tool_calls": [{"name": "relay_to_task", "args": {
                "iid": 7, "message": "回滚不就是代码回滚重新部署吗？为什么搞那么复杂？", "mode": "analyze",
            }}],
            "reply": "已转给 #7。\n目前 #7 调度者正在干活。",
        })
        self.b.handle(msg("om_why", "回滚不就是代码回滚重新部署吗？为什么搞那么复杂？", reply_to=forwarded))
        self.assertIn("为什么搞那么复杂", self.w.issues[7]["notes"][-1]["body"])
        self.assertNotIn("调度者正在干活", self.w.issues[7]["notes"][-1]["body"])
        receipt = self.w.replies[-1]["text"]
        self.assertTrue(receipt.startswith("已转给"), receipt)
        self.assertIn(f"目前 [frontend/web-v1#7]({URL7}) 调度者正在干活。", receipt)

    def test_task_status_question_is_answered_without_disturbing_scheduler(self) -> None:
        # 2026-12-08 用户改口：进度、在干什么、卡在哪，秘书按需调工具现查实时状态后直接答，不再原话转给调度者。
        notes_before = len(self.w.issues[7]["notes"])
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 7}}]},
            {"reply": "#7 正在开发，调度者在干活。"},
        )
        self.b.handle(msg("om_q1", "7进度怎么样？"))
        self.assertEqual(self.w.writes, [])
        self.assertEqual(len(self.w.issues[7]["notes"]), notes_before)
        answer = self.w.replies[-1]
        self.assertIn("正在开发，调度者在干活。", answer["text"])
        self.assertIn("回复这条消息可转给调度者", answer["text"])
        # 第二轮模型在 tool_trace 中拿到了现查的实时状态（首轮不把全量评论塞进上下文）
        second_payload = json.loads(self.w.omp_cmds[-1][-1])
        live_line = second_payload["tool_trace"][0]["result"]["live_status"]["summary_line"]
        self.assertIn("状态:开发中；调度者正在干活", live_line)
        # 对这条答复点「回复」接着说，能直接落到 #7。
        self.assertEqual(self.sec.state["msgs"][f"om_r{len(self.w.replies)}"], URL7)

    def test_status_answer_for_untracked_task_falls_back_to_relay(self) -> None:
        # 秘书没在跟进的任务查详情后 tracked=False，秘书改调 relay_to_task 转交调度者。
        self.w.issues[9] = {"iid": 9, "title": "没跟进的单", "state": "opened", "notes": []}
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 9}}]},
            {"tool_calls": [{"name": "relay_to_task", "args": {"iid": 9, "message": "9现在什么情况", "mode": "analyze"}}]},
        )
        self.b.handle(msg("om_q9", "9现在什么情况"))
        first_trace = json.loads(self.w.omp_cmds[-1][-1])["tool_trace"][0]["result"]
        self.assertFalse(first_trace["tracked"])
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/9/notes")

    def test_reply_to_task_message_can_get_overall_answer(self) -> None:
        self.sec.state["msgs"]["om_old_forward"] = URL7
        self.w.respond({"reply": "现在只有 #7 在跑。"})
        self.b.handle(msg("om_now", "现在总共有什么在跑？", reply_to="om_old_forward"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("在跑。", self.w.replies[-1]["text"])
        self.assertNotIn("回复这条消息可转给调度者", self.w.replies[-1]["text"])

    def test_numbered_status_question_is_answered_instead_of_bound(self) -> None:
        # 2026-12-04：「#编号 + 问句」先调 get_task_detail 直接答，不惊动调度者。
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 7}}]},
            {"reply": "还在开发，调度者在干活。"},
        )
        self.b.handle(msg("om_hash_q", "#7 现在什么情况？"))
        self.assertEqual(self.w.writes, [])
        self.assertIn("还在开发，调度者在干活。", self.w.replies[-1]["text"])
        # 问原因照旧转交，并顺带附上现状。
        self.w.respond({
            "tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "为什么改了方案？", "mode": "analyze"}}],
            "reply": "已转给 #7。\n目前调度者在干活。",
        })
        self.b.handle(msg("om_hash_cmd", "#7 为什么改了方案？"))
        self.assertIn("为什么改了方案？", self.w.writes[-1][2]["body"])
        receipt = self.w.replies[-1]["text"]
        self.assertIn("已转给", receipt)
        self.assertIn("目前调度者在干活。", receipt)
        # 模型不可用时不能卡住：照旧转交，但对已跟踪任务不再误回「已关联」。
        orig_turn = self.sec.run_agent_turn
        self.sec.run_agent_turn = lambda *_a, **_k: None
        try:
            self.b.handle(msg("om_hash_down", "#7 顺便看下日志"))
        finally:
            self.sec.run_agent_turn = orig_turn
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent 顺便看下日志\n\n_（来自飞书）_")
        self.assertTrue(self.w.replies[-1]["text"].startswith("已转给 [frontend/web-v1#7]"), self.w.replies[-1]["text"])
        self.assertNotIn("已关联", self.w.replies[-1]["text"])

    def test_bind_distinguishes_first_bind_and_already_tracked_in_private_chat(self) -> None:
        """回归 #758：私聊已跟踪任务兜底转交或重发 #编号 时不再误报「已关联」，也不重复记 bound 日志。"""
        self.w.issues[9] = {"iid": 9, "title": "桌面无感更新", "state": "opened", "labels": ["状态:开发中"], "notes": []}
        logs: list[str] = []
        self.b.log = logs.append
        # 1. 首次关联未跟踪任务：正常提示「已关联」并记录 bound 日志
        orig_log = TFB.FB.log
        TFB.FB.log = logs.append
        try:
            self.b.handle(msg("om_b1", "#9 首次补充"))
            first_reply = self.w.replies[-1]["text"]
            self.assertIn("已关联 [frontend/web-v1#9]", first_reply)
            self.assertIn("你的话已转给调度者。", first_reply)
            self.assertTrue(any("bound om_b1 → frontend/web-v1#9" in l for l in logs), logs)
            u9 = "https://git.example.com/frontend/web-v1/-/issues/9"
            self.assertTrue(self.sec.state["issues"][u9].get("relayed_from_feishu"))

            # 2. 已跟踪任务在秘书模型失败兜底时：直接回复「已转给」，记录 relayed 日志与动作摘要
            orig_turn = self.sec.run_agent_turn
            self.sec.run_agent_turn = lambda *_a, **_k: None
            try:
                self.b.handle(msg("om_b2", "#9 另外问下重大版本更新逻辑"))
            finally:
                self.sec.run_agent_turn = orig_turn
            second_reply = self.w.replies[-1]["text"]
            self.assertTrue(second_reply.startswith("已转给 [frontend/web-v1#9]"), second_reply)
            self.assertNotIn("已关联", second_reply)
            self.assertTrue(any("relayed om_b2 → frontend/web-v1#9" in l for l in logs), logs)
            self.assertFalse(any("bound om_b2 →" in l for l in logs), logs)
            scope = self.b.intent_scope(msg("om_b2", "#9 另外问下重大版本更新逻辑"))
            last_entry = self.state["secretary_chat"][scope][-1]
            self.assertTrue(any("转交 frontend/web-v1#9" in a for a in (last_entry.get("actions") or ())), last_entry)

            # 3. 对已跟踪任务只发裸 #编号：提示「已在跟进」且可被 _RCPT_HEAD 识别为机器人回执
            self.b.handle(msg("om_b3", "#9"))
            third_reply = self.w.replies[-1]["text"]
            self.assertTrue(third_reply.startswith("已在跟进 [frontend/web-v1#9]"), third_reply)
            self.assertNotIn("已关联", third_reply)
            self.assertIsNotNone(TFB.FB._RCPT_HEAD.match(third_reply))
            self.assertFalse(any("bound om_b3 →" in l for l in logs), logs)

            # 4. 已跟踪任务若刚在 GitLab 关闭（尚未被轮询摘除），也不再误报「已关联」
            self.w.issues[9]["state"] = "closed"
            self.b.handle(msg("om_b4", "#9"))
            fourth_reply = self.w.replies[-1]["text"]
            self.assertIn("（该 issue 已关闭）", fourth_reply)
            self.assertNotIn("已关联", fourth_reply)
        finally:
            TFB.FB.log = orig_log

    def idle_scheduler(self) -> Path:
        """让 #7 的调度者从现在起空闲、没有成员在干活，任务记录也停在此刻。"""
        state_file = self.home / "repo/.hwf/tmp/frontend-web-v1-7/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            "# #7\n\n<!-- hwf:top -->\n- 当前阶段：开发中\n- 下一动作：等待复核\n- 待用户事项：无\n<!-- /hwf:top -->\n",
            encoding="utf-8")
        os.utime(state_file, (self.now, self.now))
        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]
        return state_file

    def track_more(self, *iids: int) -> dict[int, str]:
        urls = {iid: f"https://git.example.com/frontend/web-v1/-/issues/{iid}" for iid in (7, *iids)}
        for iid in iids:
            self.w.issues[iid] = {"iid": iid, "title": f"任务{iid}", "state": "opened",
                                  "labels": ["状态:开发中"], "notes": [], "events": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {
            url: {"project": "frontend/web-v1", "iid": iid, "repo": str(self.home / "repo")}
            for iid, url in urls.items()}}))
        self.sec.poll()
        for url in urls.values():
            self.sec.state["issues"][url]["last_agent_at"] = self.now
        return urls

    def test_stalled_scheduler_is_nudged_once_before_alerting_user(self) -> None:
        self.idle_scheduler()
        sent_before = len(self.w.sent)
        # 停满 16 分钟：先把催办直接打进调度者终端，不打扰用户，也不在 GitLab 留评论。
        self.now += 16 * 60
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.assertEqual(len(self.w.nudges), 1)
        pane, nudge = self.w.nudges[0]
        self.assertEqual(pane, "w1:p1")
        self.assertIn("[秘书巡检催办] frontend/web-v1#7", nudge)
        self.assertIn("空闲约 16 分钟", nudge)
        self.assertIn("不构成任何开工、合并或上线授权", nudge)
        self.assertEqual(len(self.w.sent), sent_before)
        self.assertEqual(self.w.writes, [])
        # 催完先等：不重复催、不告警，被问到时如实说已经催过。
        self.now += 10 * 60
        self.assertEqual(self.sec.check_idle_stalls(), [])
        overview = "\n".join(self.sec.overview())
        self.assertIn("停了超过 15 分钟，我 10:16 已催它一次", overview)
        self.assertNotIn("⚠️", overview)
        self.assertEqual(len(self.w.nudges), 1)
        # 催后满 15 分钟仍没动静：这才告警用户，并说明已经催过。
        self.now += 6 * 60
        alerts = self.sec.check_idle_stalls()
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者疑似空转", alerts[0])
        self.assertIn("我已直接催过调度者：10:16 催过一次仍没恢复。", alerts[0])
        self.assertEqual(len(self.w.sent), sent_before + 1)
        self.assertEqual(len(self.w.nudges), 1)
        self.now += 6 * 60
        self.assertEqual(self.sec.check_idle_stalls(), [])  # 同一轮停工不重复告警
        # 调度者动了一下又停：两小时内不再催，直接告警，避免催办和应答来回空转。
        self.w.agent_status = "working"
        self.now += 6 * 60
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.w.agent_status = "idle"
        self.now += 16 * 60
        again = self.sec.check_idle_stalls()
        self.assertEqual(len(again), 1)
        self.assertIn("10:16 催过一次，之后它动过又停了", again[0])
        self.assertEqual(len(self.w.nudges), 1)
        # 过了冷却期再停工，重新从催一次开始。
        self.w.agent_status = "working"
        self.now += 6 * 60
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.w.agent_status = "idle"
        self.now += 2 * 3600
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.assertEqual(len(self.w.nudges), 2)
        self.assertEqual(len(self.w.sent), sent_before + 2)

    def test_half_hour_patrol_nudges_first_and_reports_only_after_grace(self) -> None:
        self.idle_scheduler()
        self.now += 30 * 60
        first = self.sec.patrol()
        self.assertEqual(len(self.w.nudges), 1)
        self.assertIn("停了超过 15 分钟，我 10:30 已催它一次", first)
        self.assertNotIn("⚠️", first)
        self.now += 30 * 60
        second = self.sec.patrol()
        self.assertEqual(len(self.w.nudges), 1)
        self.assertIn("⚠️ 进行中但调度者空闲且无活跃成员，已超过 15 分钟没有动静（10:30 催过一次仍没恢复）", second)

    def test_no_nudge_overnight_or_when_only_answering_a_question(self) -> None:
        self.idle_scheduler()
        self.now += 16 * 60
        # 用户问进度只读现状（通过 get_task_detail）：不催调度者，也不把这轮停工记成「已告警」。
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 7}}]},
            {"reply": "#7 停着，调度者空闲。"},
        )
        self.b.handle(msg("om_stall_q", "7进度怎么样？"))
        self.assertEqual(self.w.nudges, [])
        detail = json.loads(self.w.omp_cmds[-1][-1])["tool_trace"][0]["result"]["live_status"]
        self.assertIn("没有成员在干活，已超过 15 分钟没有动静", detail["summary_line"])
        self.assertEqual(detail["state_doc"]["当前阶段"], "开发中")
        self.assertEqual(detail["state_doc"]["下一动作"], "等待复核")
        self.assertNotIn("stall_alerted_activity", self.sec.state["issues"][URL7])
        # 夜间静默：不催也不报。
        self.now = datetime(2026, 11, 30, 23, 30, 0).timestamp()
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(self.w.nudges, [])

    def test_patrol_puts_user_todos_first_and_only_lists_changes(self) -> None:
        urls = self.track_more(8, 9)
        self.now += 30 * 60
        first = self.sec.patrol()
        self.assertIn("**有变化或异常 3 件**", first)  # 第一次没有可比的上一轮，全部列出
        self.assertNotIn("等你处理", first)
        snapshot = self.sec.state["status_snapshot"]
        self.assertEqual(snapshot["at"], self.now)
        self.assertEqual(set(snapshot["lines"]), {URL7, urls[8], urls[9]})
        # #8 向用户提问并打上等你处理：置顶，并用一句话说清要他做什么。
        self.w.issues[8]["labels"] = ["状态:等你处理"]
        self.w.agent_note(8, "@pengjh **需要你决定**\n\n- 方案 A 还是方案 B？\n\n详细对比见下文。")
        self.sec.poll()
        self.now += 30 * 60
        second = self.sec.patrol()
        head, todo_title, todo_line, quiet = second.split("\n")
        self.assertIn("半小时巡检", head)
        self.assertEqual(todo_title, "**等你处理 1 件**")
        self.assertEqual(todo_line, f"- [frontend/web-v1#8]({urls[8]}) 任务8：需要你决定：方案 A 还是方案 B？")
        self.assertEqual(quiet, f"其余 2 个没有变化：[frontend/web-v1#7]({URL7})、[frontend/web-v1#9]({urls[9]})")
        self.assertIn("要你处理：需要你决定：方案 A 还是方案 B？", self.sec.state["status_snapshot"]["lines"][urls[8]])
        # 只有 #9 变了：只展开它，#7 仍合成一行。
        self.w.issues[9]["labels"] = ["状态:测试中"]
        self.now += 30 * 60
        third = self.sec.patrol()
        self.assertIn("**等你处理 1 件**", third)
        self.assertIn(f"**有变化或异常 1 件**\n- [frontend/web-v1#9]({urls[9]}) 任务9：状态:测试中", third)
        self.assertIn(f"其余 1 个没有变化：[frontend/web-v1#7]({URL7})", third)
        # 用户主动要全量时不折叠。
        forced = self.sec.patrol(force=True)
        self.assertIn("**其他在跑 2 件**", forced)
        self.assertNotIn("没有变化", forced)

    def test_status_facts_checks_named_tasks_live_and_uses_snapshot_for_rest(self) -> None:
        urls = self.track_more(8, 9, 10)
        candidates = [{"iid": iid, "project": "frontend/web-v1"} for iid in (7, 8, 9, 10, 11)]
        self.now += 30 * 60
        self.sec.patrol()
        snapshot_at = self.now
        self.w.issues[8]["labels"] = ["状态:测试中"]
        self.w.issues[9]["labels"] = ["状态:测试中"]
        self.now += 10 * 60
        # 点名 #8：只现查它；其余用巡检快照并标明时间；没在跟进的 #11 不出现。
        facts = self.sec.status_facts("8现在怎么样", candidates)
        live, rest = facts.split("\n\n")
        self.assertTrue(live.startswith("## 任务实时状态（秘书 10:40 刚查到的事实）"), live)
        self.assertIn("任务8：状态:测试中", live)
        self.assertNotIn("任务9", live)
        self.assertIn(datetime.fromtimestamp(snapshot_at).strftime("%m-%d %H:%M") + " 巡检时的快照", rest)
        self.assertIn("任务9：状态:开发中", rest)
        self.assertNotIn("#11", facts)
        # 没点名且任务多：不逐个现查，全部用快照。
        overall = self.sec.status_facts("现在都什么情况", candidates)
        self.assertNotIn("## 任务实时状态", overall)
        self.assertIn("任务8：状态:开发中", overall)
        # 已暂停巡检的任务不当作现状材料；范围里没有跟进中的任务时不给材料。
        self.sec.pause_patrol(urls[10])
        self.assertNotIn("任务10", self.sec.status_facts("现在都什么情况", candidates))
        self.assertEqual(self.sec.status_facts("11怎么样", [{"iid": 11, "project": "frontend/web-v1"}]), "")

    def test_brief_and_user_todo_reduce_to_one_sentence(self) -> None:
        self.assertEqual(self.sec.brief("@pengjh **需要你决定**\n\n- 方案 A 还是方案 B？\n更多说明"),
                         "需要你决定：方案 A 还是方案 B？")
        self.assertEqual(self.sec.brief("请确认验收清单后回复同意，我再派开发开工\n第二行"), "请确认验收清单后回复同意，我再派开发开工")
        self.assertEqual(self.sec.brief("字" * 100), "字" * 80 + "…")
        # 链接不进摘要：截断到链接中间会留下点不开的坏链接。
        self.assertEqual(
            self.sec.brief("体验测试包（https://git.example.com/frontend/web-v1/-/issues/7#note_34347），有反馈直接回复，"
                           "详见 [验收清单](https://git.example.com/a/b/-/issues/7#note_1) 或 https://example.com/x"),
            "体验测试包，有反馈直接回复，详见 验收清单 或")
        self.assertEqual(self.sec.brief(" \n"), "")
        issue = self.sec.state["issues"][URL7]
        issue["last_question"] = "最近一次提问"
        state_file = self.idle_scheduler()
        self.assertEqual(self.sec.user_todo(issue), "最近一次提问")  # STATE 写「无」时退回最近提问
        state_file.write_text("<!-- hwf:top -->\n- 待用户事项：请拍板方案 1 或 2\n<!-- /hwf:top -->\n", encoding="utf-8")
        self.assertEqual(self.sec.user_todo(issue), "请拍板方案 1 或 2")

    def test_unknown_issue_number_is_flagged_for_the_model(self) -> None:
        self.w.respond({"reply": "这是新需求还是加在已有任务上？"})
        self.b.handle(msg("om_qty", "请增加484个测试样本"))  # 数量不是编号
        self.assertNotIn(484, [t["iid"] for t in json.loads(self.w.omp_cmds[-1][-1])["tasks"]])
        # 查不存在的 #999：工具如实返回 not_found，由秘书告知用户
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 999}}]},
            {"reply": "没找到 #999 这张任务，请贴完整链接。"},
        )
        self.b.handle(msg("om_999", "帮我查询999进度"))
        res_999 = json.loads(self.w.omp_cmds[-1][-1])["tool_trace"][0]["result"]
        self.assertEqual(res_999["error"], "not_found")
        self.assertIn("没找到 #999 这张任务", self.w.replies[-1]["text"])

    def test_private_thread_and_secretary_send_each_note_once(self) -> None:
        self.b.handle(msg("om_bind", "#7"))
        self.b.handle(msg("om_bind_again", "#7"))
        before, replies = len(self.w.sent), len(self.w.replies)
        self.w.agent_note(7, "Windows 测试包已准备好，请测试")
        self.b.poll_gitlab()
        self.sec.poll()
        self.b.poll_gitlab()
        self.assertEqual(len(self.w.sent) - before, 1)
        self.assertEqual(len(self.w.replies), replies)
        self.assertIn("Windows 测试包已准备好", self.w.sent[-1]["text"])
        forwarded = next(reversed(self.sec.state["msgs"]))
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "测试通过", "mode": "analyze"}}]})
        self.b.handle(msg("om_answer", "测试通过", reply_to=forwarded))
        self.assertIn("@pjhagent 测试通过", self.w.issues[7]["notes"][-1]["body"])

    def test_group_keeps_its_reply_while_private_uses_one_notification(self) -> None:
        self.b.handle(msg("om_group", "#7", chat="oc_group", chat_type="group", mentions=[{"id": TFB.BOT}]))
        before, replies = len(self.w.sent), len(self.w.replies)
        self.w.agent_note(7, "需要确认一个新风险")
        self.b.poll_gitlab()
        self.sec.poll()
        self.assertEqual(len(self.w.sent) - before, 1)
        self.assertEqual(len(self.w.replies) - replies, 1)
        self.assertEqual(self.w.replies[-1]["to"], "om_group")
        self.assertIn("需要确认一个新风险", self.w.sent[-1]["text"])

    def test_private_retry_survives_restart_without_a_second_thread_copy(self) -> None:
        self.b.handle(msg("om_bind", "#7"))
        self.assertEqual(self.state["threads"], {})
        self.assertFalse(self.w.replies[-1]["in_thread"])
        before, replies = len(self.w.sent), len(self.w.replies)
        self.w.agent_note(7, "第一条实质答复")
        self.w.agent_note(7, "第二条实质答复")
        self.w.send_failures = 1
        with self.assertRaises(FB.BridgeError):
            self.sec.poll()
        self.assertEqual(len(self.w.sent), before)
        restored = json.loads(json.dumps(self.state))
        bridge = FB.Bridge(self.b.cfg, restored, run=self.w, user_token="tok", now=lambda: self.now)
        bridge._secretary = SEC.Secretary(bridge, home=self.home)
        bridge.secretary.poll()
        bridge.poll_gitlab()
        bridge.secretary.poll()
        self.assertEqual([m["text"].split("\n", 1)[1] for m in self.w.sent[before:]],
                         ["第一条实质答复", "第二条实质答复"])
        self.assertEqual(len(self.w.replies), replies)

    def test_private_receipt_is_skipped_but_received_prefix_answer_is_delivered(self) -> None:
        self.b.handle(msg("om_bind", "#7"))
        before, replies = len(self.w.sent), len(self.w.replies)
        self.w.agent_note(7, f"已收到，已转交目标 issue {URL7} 的消息，等待调度者回复。")
        self.w.agent_note(7, "已收到，新的检查结果是磁盘空间不足，请清理后继续。")
        self.b.poll_gitlab()
        self.sec.poll()
        self.assertEqual(len(self.w.sent) - before, 1)
        self.assertIn("磁盘空间不足", self.w.sent[-1]["text"])
        self.assertEqual(len(self.w.replies), replies)

    def test_private_route_keeps_other_peoples_substantive_comments(self) -> None:
        self.b.handle(msg("om_bind", "#7"))
        before = len(self.w.sent)
        self.w.gitlab_comment(7, "同事补充：这个问题也出现在 Windows", name="同事")
        self.b.poll_gitlab()
        self.sec.poll()
        self.assertEqual(len(self.w.sent) - before, 1)
        self.assertIn("同事补充", self.w.sent[-1]["text"])

    def test_private_close_does_not_add_a_second_completion_notice(self) -> None:
        self.b.handle(msg("om_bind", "#7"))
        before, replies = len(self.w.sent), len(self.w.replies)
        self.w.agent_note(7, "交付完成，已经验收")
        self.w.issues[7]["state"] = "closed"
        self.b.poll_gitlab()
        self.sec.poll()
        self.assertEqual(len(self.w.sent) - before, 1)
        self.assertIn("交付完成", self.w.sent[-1]["text"])
        self.assertEqual(len(self.w.replies), replies)

    def test_forwards_agent_notes_but_not_receipts_process_notes_user_or_system(self) -> None:
        self.waiting()
        self.w.agent_note(7, "需要你决定：是否保留旧入口\n\n<details>全文</details>\n\n<!-- hwf-kind:todo -->")
        self.w.agent_note(7, "步骤 1 完成：列表改版\n\n<details>全文</details>\n\n<!-- hwf-kind:step-done -->")
        self.w.agent_note(7, f"已收到，已转交目标 issue {URL7} 的消息，等待调度者回复。")
        self.w.agent_note(7, f"@pengjh 已收到目标 issue {URL7} 的消息。目前没有在线负责人，已转交调度入口，等待接手后回复。")
        self.w.gitlab_comment(7, "我自己说的话")
        self.w.gitlab_comment(7, "改了标签", system=True)
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 1)
        sent = self.forwarded()[0]
        self.assertEqual(sent["chat"], "oc_1")
        self.assertIn("#7", sent["text"])
        self.assertIn("需要你决定：是否保留旧入口", sent["text"])
        self.assertNotIn("步骤 1 完成", sent["text"])
        self.assertNotIn("全文", sent["text"])
        self.assertNotIn("hwf-kind", sent["text"])
        self.sec.poll()  # 水位已推进，不重复
        self.assertEqual(len(self.forwarded()), 1)

    def test_reply_to_forwarded_message_becomes_issue_comment(self) -> None:
        self.waiting()
        self.w.agent_note(7, "方案要你确认：1. 选 A 2. 选 B")
        self.sec.poll()
        forwarded = list(self.state["secretary"]["msgs"])[0]
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "1", "mode": "analyze"}}]})
        self.b.handle(msg("om_u1", "1", reply_to=forwarded))
        method, path, fields, as_user = self.w.writes[-1]
        self.assertEqual((method, path, as_user), ("POST", "projects/frontend/web-v1/issues/7/notes", True))
        self.assertTrue(fields["body"].startswith("@pjhagent 1"))
        self.assertIn("已转给", self.w.replies[-1]["text"])
        self.assertFalse(self.w.replies[-1]["in_thread"])

    def test_relayed_but_receipt_failed_says_no_need_to_resend_without_opening_topic(self) -> None:
        self.waiting()
        self.w.agent_note(7, "要你看一下")
        self.sec.poll()
        forwarded = list(self.state["secretary"]["msgs"])[0]
        notes = sum(1 for w in self.w.writes if w[1].endswith("/issues/7/notes"))
        self.w.reply_failures = 1  # 评论已写进 issue，只是「已转给」这条回执没发出去
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "好的", "mode": "analyze"}}]})
        self.b.handle(msg("om_u1", "好的", root=forwarded, reply_to=forwarded))  # 引用回复带 root_id，但不在话题里
        self.assertEqual(sum(1 for w in self.w.writes if w[1].endswith("/issues/7/notes")), notes + 1)
        self.assertIn("#7", self.w.replies[-1]["text"])
        self.assertIn("不用重发", self.w.replies[-1]["text"])
        self.assertFalse(self.w.replies[-1]["in_thread"])

    def test_thread_under_forwarded_message_also_relays(self) -> None:
        self.waiting()
        self.w.agent_note(7, "要你看一下")
        self.sec.poll()
        forwarded = list(self.state["secretary"]["msgs"])[0]
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": "看过了", "mode": "analyze"}}]})
        self.b.handle(msg("om_u4", "看过了", root=forwarded, thread="omt_x"))
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")
        self.assertIn("看过了", self.w.writes[-1][2]["body"])
        self.assertTrue(self.w.replies[-1]["in_thread"])  # 本来就在话题里，回执也留在话题里

    def test_command_reply_keeps_command_bare(self) -> None:
        self.waiting()
        self.w.agent_note(7, "可以开工吗")
        self.sec.poll()
        forwarded = list(self.state["secretary"]["msgs"])[0]
        self.b.handle(msg("om_u2", "/go", reply_to=forwarded))
        self.assertEqual(self.w.writes[-1][2]["body"], "@pjhagent /go")

    def test_issue_number_prefix_still_binds_through_bridge(self) -> None:
        self.b.handle(msg("om_u3", "#7 先别合并"))
        self.assertIn("先别合并", self.w.writes[-1][2]["body"])
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")

    def test_patrol_half_hourly_only_when_changed_and_flags_problems(self) -> None:
        self.assertIsNone(self.sec.patrol())  # 刚开，没到半小时
        self.now += 29 * 60
        self.assertIsNone(self.sec.patrol())  # 29 分钟仍未到半小时
        self.now += 60
        first = self.sec.patrol()
        self.assertIsNotNone(first)
        self.assertIn("半小时巡检", first)
        self.assertIn("调度者正在干活", first)
        self.assertEqual(self.w.sent[-1]["chat"], "oc_1")
        self.now += 1800
        self.assertIsNone(self.sec.patrol())  # 没变化不发
        self.w.agent_status = "blocked"
        self.w.issues[7]["labels"] = ["状态:等你处理"]
        self.now += 1800
        text = self.sec.patrol()
        self.assertIsNotNone(text)
        self.assertIn("等你处理", text)
        self.assertIn("卡在确认界面", text)
        self.w.agent_status = "error"
        self.w.issues[7]["labels"] = ["状态:测试中"]
        self.now += 1800
        err_text = self.sec.patrol()
        self.assertIsNotNone(err_text)
        self.assertIn("报错停住", err_text)

    def test_waiting_label_after_user_reply_is_not_an_alert(self) -> None:
        self.w.issues[7]["labels"] = ["状态:等你处理"]
        self.w.agent_note(7, "要你在 A、B 里选一个")
        self.assertIn("⚠️ 等你处理", "\n".join(self.sec.overview()))
        self.w.gitlab_comment(7, "选 A")
        self.w.agent_note(7, f"已收到，已转交目标 issue {URL7} 的消息，等待调度者回复。")  # 回执不算
        line = "\n".join(self.sec.overview())
        self.assertIn("你已回复，等调度者接着处理", line)
        self.assertNotIn("⚠️", line)

    def test_quiet_mode_filters_process_notes_and_receipts_and_patrol_is_overview_only(self) -> None:
        # 免打扰下：过程存档、步骤完成、中途冒烟播报、无残留收尾回执只留 GitLab，不刷私聊；异常残留与最终交卷仍马上推。
        self.w.agent_note(7, "484 测试用例（已评审）：https://git.example.com/-/snippets/1\n\n<!-- hwf-kind:record -->")
        self.w.agent_note(7, "步骤 1 完成：接口接入\n\n<!-- hwf-kind:step-done -->")
        self.w.agent_note(7, "**国内冒烟首轮未通过**：站点可用，验收点未执行")
        self.w.agent_note(7, "**国内冒烟第2轮**：仍未进入验收")
        self.w.agent_note(7, "## 待定清单\n- 低风险文案优化")
        self.w.agent_note(7, "**收尾回执**（wrapup.py 生成）\n- worktree 已清理")
        self.w.agent_note(7, "**收尾回执**（wrapup.py 生成）\n- **残留**：端口 3001 未释放")
        self.w.agent_note(7, "@pengjh 整项交付完成，上线 MR：https://git.example.com/frontend/web-v1/-/merge_requests/9\n\n<!-- hwf-kind:delivery-done -->")
        self.sec.poll()
        texts = [s["text"] for s in self.forwarded()]
        self.assertEqual(len(texts), 2)
        self.assertIn("**残留**", texts[0])
        self.assertIn("整项交付完成", texts[1])
        self.assertTrue(all("hwf-kind" not in item for item in texts))
        self.assertEqual(self.state["secretary"]["held"], {})
        self.now += 1800
        text = self.sec.patrol()
        self.assertIn("半小时巡检", text)
        self.assertNotIn("这一小时的进展", text)

    def test_substantive_reply_starting_with_received_is_forwarded_while_command_acks_stay_quiet(self) -> None:
        self.w.agent_note(7, "已收到 note_25884 的重试要求，正在重新领取后台开发成员。")
        self.w.agent_note(7, f"@pengjh 开始跑交付流程。已收到，已转交目标 issue {URL7} 的消息，等待调度者回复。")
        self.w.agent_note(7, f"@pengjh 已切到免打扰模式，之后私聊只在需要你决定时发消息。已收到，已转交目标 issue {URL7} 的消息，等待调度者回复。")
        self.w.agent_note(7, "@pengjh 已清空调度者上下文（新会话 `sess-1`），它会按任务记录接着做。")
        self.sec.poll()
        texts = [s["text"] for s in self.forwarded()]
        self.assertEqual(len(texts), 1)
        self.assertIn("重新领取后台开发成员", texts[0])

    def test_note_mentioning_user_forwards_without_waiting_for_patrol(self) -> None:
        self.w.agent_note(7, "@pengjh test 的采集结果：共 231 条")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 1)
        self.assertIn("231 条", self.forwarded()[0]["text"])
        self.assertEqual(self.state["secretary"]["held"], {})

    def test_failed_send_is_kept_and_retried_next_round(self) -> None:
        self.waiting()
        self.w.agent_note(7, "第一条：要你选 A 或 B")
        self.w.agent_note(7, "第二条：补充说明")
        self.w.send_failures = 1
        with self.assertRaises(Exception):
            self.sec.poll()
        self.assertEqual(self.forwarded(), [])
        self.assertEqual(len(self.state["secretary"]["held"][URL7]), 2)
        self.sec.poll()
        self.assertEqual([("第一条" in s["text"], "第二条" in s["text"]) for s in self.forwarded()], [(True, False), (False, True)])
        self.assertEqual(self.state["secretary"]["held"], {})

    def test_ship_request_to_other_name_prefix_is_not_a_request(self) -> None:
        self.w.agent_note(7, "@pengjhx 请授权合并 MR", at="2026-11-12T10:00:00.000+08:00")
        self.w.ship(7, "2026-11-12T10:00:05.000+08:00")
        self.assertIn("没 @你", "\n".join(self.sec.overview()))

    def test_work_items_and_issues_links_are_one_issue(self) -> None:
        work_items = URL7.replace("/-/issues/", "/-/work_items/")
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {work_items: {
            "project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}}}))
        self.state["threads"] = {"om_t": {"project": "frontend/web-v1", "iid": 7}}
        self.w.agent_note(7, "进展：开发中")
        self.sec.poll()
        self.assertEqual(list(self.state["secretary"]["issues"]), [URL7])
        self.assertEqual(len(self.forwarded()), 1)
        self.assertEqual(len(self.sec.overview()), 1)

    def test_old_state_with_both_link_forms_is_merged(self) -> None:
        work_items = URL7.replace("/-/issues/", "/-/work_items/")
        entry = {"id": 71, "body": "进展"}
        sec_state = self.state["secretary"]
        sec_state["issues"][work_items] = dict(sec_state["issues"][URL7])
        sec_state["held"] = {work_items: [entry], URL7: [entry]}
        sec_state["msgs"] = {"om_x": work_items}
        SEC.Secretary(self.b, home=self.home)
        self.assertEqual(list(sec_state["issues"]), [URL7])
        self.assertEqual(sec_state["held"], {URL7: [entry]})
        self.assertEqual(sec_state["msgs"], {"om_x": URL7})

    def test_overview_lists_busy_members_of_the_scheduler(self) -> None:
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "working"},
                         {"pane_id": "w1:p2", "agent_status": "working"}, {"pane_id": "w1:p3", "agent_status": "idle"},
                         {"pane_id": "w1:p4", "agent_status": "working"}]
        (self.home / "state/members.json").write_text(json.dumps({
            "w1:p2": {"scheduler": "delivery-scheduler-w1-p1", "profile": "arch"},
            "w1:p3": {"scheduler": "delivery-scheduler-w1-p1", "profile": "test"},
            "w1:p4": {"scheduler": "delivery-scheduler-w9-p9", "profile": "dev-fe"}}))
        line = "\n".join(self.sec.overview())
        self.assertIn("调度者正在干活；架构师正在干活", line)
        self.assertNotIn("测试", line)
        self.assertNotIn("前端开发", line)

    def test_ready_to_ship_or_closed_forwards_immediately(self) -> None:
        self.w.issues[7]["labels"] = ["状态:待上线"]
        self.w.agent_note(7, "整项完成，MR 等你合并")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 1)

    def test_ship_label_without_asking_user_is_flagged(self) -> None:
        self.w.agent_note(7, "@pengjh 方案选 A 还是 B？", at="2026-11-12T08:00:00.000+08:00")  # 早先的 @ 不算
        self.w.agent_note(7, "全部完成，main MR 已建好", at="2026-11-12T10:00:00.000+08:00")
        self.w.ship(7, "2026-11-12T10:00:05.000+08:00")
        self.assertIn("已待上线，但调度者没 @你 请求授权合并", "\n".join(self.sec.overview()))

    def test_ship_label_with_request_shortly_before_is_fine(self) -> None:
        self.w.agent_note(7, "@pengjh 整项交付完成，请授权合并 MR", at="2026-11-12T01:50:00Z")
        self.w.ship(7, "2026-11-12T10:00:00.000+08:00")  # 评论先发、10 分钟后才改标签
        self.assertNotIn("没 @你", "\n".join(self.sec.overview()))

    def test_ship_label_after_user_reply_or_without_events_is_not_flagged(self) -> None:
        self.w.issues[7]["labels"] = ["状态:待上线"]  # 查不到标签记录：不报
        self.assertNotIn("没 @你", "\n".join(self.sec.overview()))
        self.w.ship(7, "2026-11-12T10:00:00.000+08:00")
        self.w.gitlab_comment(7, "可以合并了")
        self.assertNotIn("没 @你", "\n".join(self.sec.overview()))

    def test_verbose_issue_forwards_everything(self) -> None:
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {URL7: {
            "project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo"), "notify": "verbose"}}}))
        self.w.agent_note(7, "代码评审通过")
        self.w.agent_note(7, "步骤 1 完成：列表改版\n\n<!-- hwf-kind:step-done -->")
        self.sec.poll()
        texts = [s["text"] for s in self.forwarded()]
        self.assertEqual(len(texts), 2)
        self.assertTrue(all("hwf-kind" not in item for item in texts))

    def test_local_state_verbose_header_also_forwards_process_notes(self) -> None:
        state_file = self.home / "repo/.hwf/tmp/frontend-web-v1-7/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("# 调度记录\n\n<!-- hwf:top -->\n- 通知模式：详尽（会话切换）\n<!-- /hwf:top -->\n", encoding="utf-8")
        self.w.agent_note(7, "步骤 1 完成：列表改版\n\n<!-- hwf-kind:step-done -->")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 1)
        self.assertIn("步骤 1 完成", self.forwarded()[0]["text"])

    def test_patrol_flags_exited_scheduler_and_silence(self) -> None:
        self.w.owner = {"task": "frontend-web-v1-7", "live_pane": None, "status": "in-progress"}
        self.now += 4 * 3600
        text = self.sec.patrol()
        self.assertIn("调度者已退出", text)
        self.assertIn("超过 3 小时没有动静", text)

    def test_natural_status_question_uses_unified_decision(self) -> None:
        self.w.respond({"action": "answer", "mode": "analyze", "reply": "#7 正在开发。", "issue": None,
                        "reference": "none", "evidence": ""})
        self.b.handle(msg("om_q1", "进度"))
        self.assertIn("#7", self.w.replies[-1]["text"])
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.assertEqual(len(self.w.omp_cmds), 1)
        self.assertEqual(self.w.writes, [])

    def test_question_uses_classified_reply_and_reports_unavailable_model(self) -> None:
        decision = {"action": "answer", "mode": "analyze", "reply": "#7 在开发", "issue": None,
                    "reference": "none", "evidence": ""}
        self.w.omp_out = json.dumps({"type": "turn_end", "message": {"content": [
            {"type": "text", "text": json.dumps(decision)}]}})
        self.b.handle(msg("om_q2", "现在哪个最急？"))
        self.assertEqual(self.w.replies[-1]["text"], f"[frontend/web-v1#7]({URL7}) 在开发")
        self.assertFalse(self.w.replies[-1]["in_thread"])
        self.w.omp_out = ""
        self.b.handle(msg("om_q3", "还有吗？"))
        self.assertIn("尚未新建或启动", self.w.replies[-1]["text"])

    def test_model_answer_links_known_issue_numbers(self) -> None:
        answer = (
            "**#7 旧单**：开发中；frontend/web-v1#7 也能加链；"
            "[#7](x) 已有链接不重复；[父 frontend/web-v1#7 · 子1] 不拆括号；"
            f"{URL7}#note_1 不改链接；#70 不认识；见 note#7a"
        )
        decision = {"action": "answer", "mode": "analyze", "reply": answer, "issue": None,
                    "reference": "none", "evidence": ""}
        self.w.omp_out = json.dumps({"type": "turn_end", "message": {"content": [
            {"type": "text", "text": json.dumps(decision)}]}})
        self.b.handle(msg("om_q4", "现在有哪些需求？"))
        self.assertEqual(
            self.w.replies[-1]["text"],
            f"**[frontend/web-v1#7]({URL7}) 旧单**：开发中；[frontend/web-v1#7]({URL7}) 也能加链；"
            f"[#7](x) 已有链接不重复；[父 frontend/web-v1#7 · 子1] 不拆括号；"
            f"{URL7}#note_1 不改链接；#70 不认识；见 note#7a",
        )
        # 跨仓同编号时，裸 #7 不乱链，带项目路径各自精准链接
        u_other = "https://git.example.com/backend/api/-/issues/7"
        self.sec.state["issues"][u_other] = {"project": "backend/api", "iid": 7}
        self.assertEqual(
            self.sec.linkify("同时看 #7、frontend/web-v1#7 和 backend/api#7"),
            f"同时看 #7、[frontend/web-v1#7]({URL7}) 和 [backend/api#7]({u_other})",
        )

    def test_question_material_includes_bot_usage(self) -> None:
        self.w.respond({"reply": "直接说需求就行。"})
        self.b.handle(msg("om_q5", "我要新发起一个任务应该怎么做？"))
        sys_idx = self.w.omp_cmds[-1].index("--system-prompt") + 1
        sys_prompt = self.w.omp_cmds[-1][sys_idx]
        self.assertIn("机器人常用方式", sys_prompt)
        self.assertIn("/go", sys_prompt)

    def test_question_material_includes_recent_issue_comments(self) -> None:
        # 首轮不预塞全部评论，按需调 get_task_detail 现场拉回该单最近评论
        self.w.agent_note(7, "方案要你在 A、B 里选一个，选好前先停着")
        self.w.respond_seq(
            {"tool_calls": [{"name": "get_task_detail", "args": {"iid": 7}}]},
            {"reply": "#7 正在等你从 A、B 里选一个方案。"},
        )
        self.b.handle(msg("om_q6", "7 为什么还在等我？"))
        first_payload = self.w.omp_cmds[-2][-1]
        self.assertNotIn("A、B 里选一个", first_payload)
        second_payload = json.loads(self.w.omp_cmds[-1][-1])
        notes = second_payload["tool_trace"][0]["result"]["recent_notes"]
        self.assertTrue(any("A、B 里选一个" in n for n in notes))

    def test_recent_comments_respect_explicit_candidate_scope(self) -> None:
        self.w.agent_note(7, "只属于任务七的评论")
        self.assertEqual(self.sec.recent_notes(candidates=[]), [])
        notes = self.sec.recent_notes(candidates=[{"project": "frontend/web-v1", "iid": 7}])
        self.assertTrue(any("只属于任务七的评论" in note for note in notes))

    def test_natural_scheduler_request_binds_without_replacing_user_text(self) -> None:
        text = "你帮我问7的调度，为什么状态还是等我处理？"
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": text, "mode": "analyze"}}]})
        self.b.handle(msg("om_q7", text))
        method, path, fields, as_user = self.w.writes[-1]
        self.assertEqual((method, path, as_user), ("POST", "projects/frontend/web-v1/issues/7/notes", True))
        self.assertTrue(fields["body"].startswith("@pjhagent " + text))
        self.assertIn("#7", self.w.replies[-1]["text"])
        self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))

    def test_task_control_uses_one_decision_without_new_issue_or_go(self) -> None:
        for index, text in enumerate(("让7先停止测试，测试环境在维护", "让#7继续验证", "告诉7先别合并")):
            with self.subTest(text=text):
                self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {"iid": 7, "message": text, "mode": "analyze"}}]})
                before = len(self.w.omp_cmds)
                self.b.handle(msg(f"om_control_{index}", text))
                self.assertEqual(len(self.w.omp_cmds) - before, 1)
                self.assertFalse(any(w[1].endswith("/issues") for w in self.w.writes))
                self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/7/notes")
                self.assertIn(text, self.w.writes[-1][2]["body"])
                self.assertNotIn("/go", self.w.writes[-1][2]["body"])

    def test_ordinary_quantity_does_not_bind_existing_task(self) -> None:
        self.w.respond({"tool_calls": [{"name": "create_task", "args": {"title": "增加7个测试样本", "mode": "analyze"}}]})
        self.b.handle(msg("om_quantity", "请增加7个测试样本"))
        self.assertEqual(len(self.w.omp_cmds), 1)
        self.assertEqual(len([w for w in self.w.writes if w[1].endswith("/issues")]), 1)
        self.assertFalse(any(w[1].endswith("/issues/7/notes") for w in self.w.writes))

    def test_answer_mapping_rejects_unknown_foreign_and_ambiguous_targets(self) -> None:
        self.sec.state["issues"][URL7[:-1] + "8"] = {"project": "frontend/web-v1", "iid": 8}
        answers = ("#7 与 #8 都在测试。", f"{URL7} 和 https://git.example.com/other/project/-/issues/7",
                   "https://git.example.com/frontend/web-v1/-/issues/99", "没有任务链接。")
        for index, answer in enumerate(answers):
            with self.subTest(answer=answer):
                mid = f"om_ambiguous_{index}"
                self.sec.remember_reply(mid, self.sec.linkify(answer))
                self.assertNotIn(mid, self.sec.state["msgs"])

    def test_closed_origin_drops_out_of_watch(self) -> None:
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {}}))
        self.sec.poll()
        self.assertEqual(self.state["secretary"]["issues"], {})

    def test_notes_posted_right_before_close_are_forwarded_before_dropping(self) -> None:
        self.w.agent_note(7, "测试通过")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 1)
        self.w.agent_note(7, "生产验证通过")
        self.w.agent_note(7, "交付收尾")
        self.w.issues[7]["state"] = "closed"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {}}))  # 关闭后同一轮就掉出名单
        self.sec.poll()
        texts = [s["text"] for s in self.forwarded()]
        self.assertEqual(len(texts), 3)
        self.assertIn("测试通过", texts[0])
        self.assertIn("交付收尾", texts[2])
        self.assertEqual(self.state["secretary"]["issues"], {})
        self.assertEqual(self.state["secretary"]["held"], {})
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 3)

    def test_dropped_issue_is_kept_when_notes_cannot_be_read(self) -> None:
        self.w.agent_note(7, "交付收尾")
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {}}))
        self.w.note_errors[7] = "HTTP 502"
        with self.assertRaises(FB.BridgeError):
            self.sec.poll()
        self.assertIn(URL7, self.state["secretary"]["issues"])
        self.w.note_errors.clear()
        self.sec.poll()
        self.assertIn("交付收尾", self.forwarded()[-1]["text"])
        self.assertEqual(self.state["secretary"]["issues"], {})

    def test_jev_quiet_fallback_suppresses_untagged_progress_noise_and_forwards_real_answers(self) -> None:
        answers = [0.06, 0.91]
        self.sec.jev = SEC._JC.JevClient(
            {"api_key": "ts-test"},
            transport=lambda *a: {
                "model": "jev-1.14.0",
                "answers": {"attention": {"type": "noul", "noul": answers.pop(0)}},
                "usage": {},
            },
            sleep_fn=lambda _: None,
        )
        self.w.agent_note(7, "已切换到独立分支跑完构建，准备进入下一阶段自检。")
        self.w.agent_note(7, "排查结果：白屏是因为 CDN 缓存未刷新，刷新后已恢复正常。")
        self.sec.poll()
        texts = [s["text"] for s in self.forwarded()]
        self.assertEqual(len(texts), 1)
        self.assertIn("白屏是因为 CDN 缓存未刷新", texts[0])

    def test_patrol_warns_when_pending_reviews_reach_wip_limit(self) -> None:
        # 2 个待处理：不触发限流提示；3 个待处理（含待上线/等你处理）：触发顶部审核限流提示
        lines_two = [
            "- [#1](https://git.example.com/p/-/issues/1) 需求一：状态:等你处理\n  ⚠️ 等你处理",
            "- [#2](https://git.example.com/p/-/issues/2) 需求二：状态:待上线",
            "- [#3](https://git.example.com/p/-/issues/3) 需求三：状态:等你处理；你已回复，等调度者接着处理",
        ]
        self.assertEqual(self.sec.pending_review_count(lines_two), 2)
        self.assertEqual(self.sec.review_load_banner(lines_two), "")

        for iid, label in ((7, "状态:等你处理"), (8, "状态:待上线"), (9, "状态:等你处理")):
            url = f"https://git.example.com/frontend/web-v1/-/issues/{iid}"
            self.w.issues[iid] = {
                "iid": iid, "title": f"任务{iid}", "state": "opened", "labels": [label],
                "notes": [], "events": [],
            }
            self.state["secretary"]["issues"][url] = {
                "project": "frontend/web-v1", "iid": iid, "title": f"任务{iid}",
                "repo": str(self.home / "repo"), "last_note": 0, "last_agent_at": self.now,
            }
        self.now += 3600
        text = self.sec.patrol()
        self.assertIsNotNone(text)
        self.assertIn("同时等你拍板或确认上线", text)
        self.assertIn("达到审核提醒阈值 3", text)

    def test_watched_standby_issue_announced_and_reply_routes_cross_project(self) -> None:
        cross_url = "https://git.example.com/backend/api/-/issues/42"
        self.w.projects["backend/api"] = {"path_with_namespace": "backend/api", "archived": False}
        self.w.extra_issues[("backend/api", 42)] = {
            "iid": 42, "title": "订单导出报错", "state": "opened", "labels": [], "notes": [], "events": [],
        }
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {},
            "watched_issues": {
                cross_url: {
                    "project": "backend/api",
                    "iid": 42,
                    "title": "订单导出报错",
                    "status": "standby",
                    "kind": "assigned_user",
                    "actor": "colleague",
                    "event_key": "user_todo:777",
                }
            },
        }))
        self.sec.poll()
        self.assertTrue(any("backend/api#42" in s["text"] and "新登记待你处理" in s["text"] for s in self.w.sent))
        # 对应提醒消息已映射回跨项目 URL
        self.assertIn(cross_url, self.sec.state["msgs"].values())
        # 第二轮不重复推送同一条待命提醒
        sent_before = len(self.w.sent)
        self.sec.poll()
        self.assertEqual(len(self.w.sent), sent_before)

    def test_ambiguous_same_iid_across_projects_requires_disambiguation(self) -> None:
        cross_url = "https://git.example.com/backend/api/-/issues/7"
        self.w.projects["backend/api"] = {"path_with_namespace": "backend/api", "archived": False}
        self.w.extra_issues[("backend/api", 7)] = {
            "iid": 7, "title": "另一个七号", "state": "opened", "labels": [], "notes": [], "events": [],
        }
        self.sec.state["issues"][cross_url] = {
            "project": "backend/api", "iid": 7, "title": "另一个七号",
            "repo": "", "last_note": 0, "last_agent_at": self.now,
        }
        candidates = list(self.sec.known_tasks().values())
        self.assertIn(7, self.sec._ambiguous_iids(candidates))
        self.w.respond({"tool_calls": [{"name": "relay_to_task", "args": {
            "project": "backend/api", "iid": 7, "message": "帮我看下 backend/api#7 的进展", "mode": "analyze",
        }}]})
        self.b.handle(msg("om_cross7", "帮我看下 backend/api#7 的进展"))
        self.assertEqual(self.w.writes[-1][1], "projects/backend/api/issues/7/notes")

    def test_closed_watched_issue_is_not_announced_tracked_or_shown_in_patrol(self) -> None:
        closed_url = "https://git.example.com/backend/user/-/issues/1"
        self.w.projects["backend/user"] = {"path_with_namespace": "backend/user", "archived": False}
        self.w.extra_issues[("backend/user", 1)] = {
            "iid": 1, "title": "旧邮箱绑定", "state": "closed", "labels": [], "notes": [], "events": [],
        }
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {
                closed_url: {
                    "project": "backend/user",
                    "iid": 1,
                    "title": "旧邮箱绑定",
                    "status": "active",
                    "kind": "mentioned_agent",
                    "actor": "pengjh",
                    "event_key": "todo:3100",
                }
            },
        }))
        sent_before = len(self.w.sent)
        self.sec.poll()
        # 1. 已关闭的跨项目 watched_issues 既不推送飞书接活提醒，也不纳入 secretary.issues
        self.assertEqual(len(self.w.sent), sent_before)
        self.assertNotIn(closed_url, self.sec.state["issues"])

        # 2. 先在 #7 打开时跑一次巡检建立基线，再将 #7 关闭（仍挂在 watched 窗口期内、甚至残留等你处理标签），
        #    巡检与总览应直接跳过已关闭单，不展示「已关闭」也不误算待审数。
        self.now += 3600
        first_patrol = self.sec.patrol()
        self.assertIsNotNone(first_patrol)
        self.assertIn("#7", first_patrol)

        self.w.issues[7]["labels"] = ["状态:等你处理"]
        self.w.issues[7]["state"] = "closed"
        self.w.agent_note(7, "最终关单说明")
        self.assertEqual(self.sec.overview(), [])
        self.assertEqual(self.sec.pending_review_count(self.sec.overview()), 0)
        self.now += 3600
        # 所有任务均已关闭、无在跑需求时，常规半小时巡检保持静默不再推「现在没有在跑的需求」；主动查询（force=True）仍展示空态
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(self.sec.state["last_digest"], "")
        patrol_text = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_text)
        self.assertNotIn("已关闭", patrol_text)
        self.assertIn("现在没有在跑的需求", patrol_text)
        # 且当上游移除后，关闭前的最后一条评论仍会被补发再移出跟踪
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {}, "watched_issues": {}}))
        self.sec.poll()
        self.assertTrue(any("最终关单说明" in s["text"] for s in self.forwarded()))
        self.assertNotIn(URL7, self.sec.state["issues"])

    def test_routing_filters_closed_tasks_unless_explicitly_referenced_and_prioritizes_waiting_active_tasks(self) -> None:
        # 466 已关闭且标题与在途单 502 相近；不点名 466 时应过滤已关闭单，避免与在途 502 发生名称歧义。
        closed_url = "https://git.example.com/frontend/web-v1/-/issues/466"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "closed_origins": {closed_url: {"project": "frontend/web-v1", "iid": 466}},
        }))
        self.state["secretary"]["issues"][URL7]["waiting_user"] = True
        self.state["secretary"]["issues"][URL7]["last_question_at"] = self.now - 300

        candidates = [
            {"iid": 466, "project": "frontend/web-v1", "title": "支付卡失败弹窗优化", "state": "closed"},
            {"iid": 502, "project": "frontend/web-v1", "title": "支付卡失败弹窗样式修复", "state": "opened", "labels": []},
            {"iid": 7, "project": "frontend/web-v1", "title": "老任务七号", "state": "opened", "labels": ["状态:等你处理"]},
        ]
        recent = [
            {"iid": 466, "project": "frontend/web-v1", "title": "支付卡失败弹窗优化"},
            {"iid": 502, "project": "frontend/web-v1", "title": "支付卡失败弹窗样式修复"},
        ]

        # 1. 不点名 466：466 被剔除，502 成为唯一名称匹配且 recent 也只剩 502；在途等待回复的 #7 排在候选首位并带优先标记。
        f_cands, f_recent, idents = self.sec._prepare_routing_candidates("继续改支付卡失败弹窗", candidates, None, recent)
        self.assertEqual([c["iid"] for c in f_cands], [7, 502])
        self.assertEqual([r["iid"] for r in f_recent], [502])
        self.assertTrue(idents[0].get("waiting_user"))
        self.assertTrue(idents[0].get("recent_question"))
        self.assertEqual(idents[0].get("priority"), "high")
        self.assertNotIn("priority", idents[1])

        # 2. 显式点名 #466 时保留该历史单供用户查询/重开。
        f_cands_explicit, _, _ = self.sec._prepare_routing_candidates("帮我看下 #466 之前的结论", candidates, None, recent)
        self.assertIn(466, [c["iid"] for c in f_cands_explicit])

        # 3. 已砍掉旧 Jev 快转通道：即使配置了 Jev 客户端，classify_intent 也统一走带上下文的主模型，不调 Jev 快转。
        jev_calls: list[dict] = []

        def transport(url, body, headers, timeout_s):
            jev_calls.append(body)
            return {"model": "jev-1.14.0", "answers": {}, "usage": {}}

        self.sec.jev = SEC._JC.JevClient({"api_key": "ts-test"}, transport=transport, sleep_fn=lambda _: None)
        self.w.respond({"action": "relay", "issue": 502, "mode": "analyze", "reply": "", "reference": "name", "evidence": "支付卡失败弹窗"})
        res = self.sec.classify_intent("支付卡失败弹窗继续按刚才方案看下", candidates=candidates, recent=recent)
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "relay")
        self.assertEqual(res["issue"], 502)
        self.assertEqual(res["mode"], "analyze")
        self.assertEqual(jev_calls, [])

        self.w.respond({"action": "clarify", "issue": None, "mode": "analyze", "reply": "请问指哪个？", "reference": "none", "evidence": ""})
        res_low = self.sec.classify_intent("支付卡失败弹窗怎么样了", candidates=candidates, recent=recent)
        self.assertIsNotNone(res_low)
        self.assertEqual(res_low["action"], "clarify")
        self.assertEqual(jev_calls, [])

    def test_standby_overridden_when_followed_or_live_scheduler_exists(self) -> None:
        # 1. 收件箱里仍残留 standby，但已在 followed 中 -> watched() 直接视作非 standby
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {},
            "followed": {URL7: {"project": "frontend/web-v1", "iid": 7}},
            "watched_issues": {
                URL7: {
                    "project": "frontend/web-v1", "iid": 7, "title": "老任务",
                    "status": "standby", "kind": "assigned_user", "actor": "nmagent",
                    "event_key": "user-todo:1",
                }
            },
        }))
        (self.home / "gitlab-inbox.local.json").write_text(json.dumps({
            "projects": {"frontend/web-v1": str(self.home / "repo")}
        }))
        watched = self.sec.watched()
        self.assertFalse(watched[URL7]["standby"])

        # 2. 即使内存里仍标着 standby=True，只要本机仓库查到在线调度者，task_line 不得误报「暂未拉起 Agent」
        self.state["secretary"]["issues"][URL7]["standby"] = True
        self.state["secretary"]["issues"][URL7]["repo"] = str(self.home / "repo")
        line = self.sec.task_line(URL7, self.state["secretary"]["issues"][URL7])
        self.assertNotIn("暂未拉起 Agent", line)
        self.assertIn("调度者正在干活", line)
        self.assertFalse(self.state["secretary"]["issues"][URL7]["standby"])

    def test_fast_idle_stall_alert_and_exemptions(self) -> None:
        self.w.nudge_unreachable = True  # 本用例只看空转判定与告警；催办流程另有用例
        state_file = self.home / "repo/.hwf/tmp/frontend-web-v1-7/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            "# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 通知模式：免打扰\n"
            "- 当前阶段：P0 继续推进\n"
            "- 下一动作：等待复核\n"
            "- 待用户事项：无\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        # 将 STATE.md 的 mtime 对齐到模拟当前时间，避免真实墙钟干扰
        import os
        os.utime(state_file, (self.now, self.now))

        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]
        sent_before = len(self.w.sent)

        # 1. 刚静默 10 分钟（< 15 分钟）：不触发空转告警
        self.now += 10 * 60
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_before)

        # 2. 静默满 16 分钟（未到半小时定时巡检）：立刻推送空转告警，并可回复路由回原单
        self.now += 6 * 60
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_before + 1)
        alert_text = self.w.sent[-1]["text"]
        self.assertIn("调度者疑似空转", alert_text)
        self.assertIn("#7", alert_text)
        self.assertIn("已静默 16 分钟", alert_text)
        self.assertIn(URL7, self.sec.state["msgs"].values())

        # 3. 同一轮空转未恢复前，5 分钟后不再重复刷屏
        self.now += 6 * 60
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_before + 1)

        # 4. 半小时定时巡检总览也会明确标出空转告警
        self.now += 1800
        patrol_text = self.sec.patrol()
        self.assertIsNotNone(patrol_text)
        self.assertIn("进行中但调度者空闲且无活跃成员，已超过 15 分钟没有动静", patrol_text)

        # 5. 成员恢复干活后刷新活跃时间，之后若再次空转满 16 分钟会重新告警
        (self.home / "state/members.json").write_text(json.dumps({
            "w1:p2": {"scheduler": "delivery-scheduler-w1-p1", "profile": "dev-fe"}
        }))
        self.w.agents = [
            {"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"},
            {"pane_id": "w1:p2", "name": "i7-dev-fe", "agent_status": "working"},
        ]
        self.now += 6 * 60
        sent_after_patrol = len(self.w.sent)
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_after_patrol)

        # 成员停工后 10 分钟不报警，满 16 分钟再次报警
        self.w.agents[1]["agent_status"] = "idle"
        self.now += 10 * 60
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_after_patrol)
        self.now += 6 * 60
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_after_patrol + 1)
        self.assertIn("调度者疑似空转", self.w.sent[-1]["text"])

        # 6. 豁免场景：chat 对话模式、状态:等你处理、状态:待上线、STATE 待用户事项非无 均不报警
        sent_exempt_base = len(self.w.sent)
        for case in ("chat", "waiting_label", "ship_label", "state_todo"):
            self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
            self.w.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1",
                            "status": "chat（已答复）" if case == "chat" else "in-progress"}
            self.w.issues[7]["labels"] = (
                ["状态:等你处理"] if case == "waiting_label"
                else ["状态:待上线"] if case == "ship_label"
                else ["状态:开发中"]
            )
            todo_val = "请拍板方案 1 或 2" if case == "state_todo" else "无"
            state_file.write_text(
                f"# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                f"- 当前阶段：P0 继续推进\n- 待用户事项：{todo_val}\n<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            os.utime(state_file, (self.now - 3600, self.now - 3600))
            self.now += 6 * 60
            self.sec.check_idle_stalls(force=True)
            self.assertEqual(len(self.w.sent), sent_exempt_base, f"unexpected stall alert for case={case}")

    def test_subtask_feishu_routing_shared_vs_independent(self) -> None:
        parent_url = "https://git.example/frontend/web-v1/-/issues/100"
        shared_url = "https://git.example/frontend/web-v1/-/issues/101"
        indep_url = "https://git.example/frontend/web-v1/-/issues/102"
        other_proj_indep_url = "https://git.example/backend/api/-/issues/202"

        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                shared_url: {
                    "project": "frontend/web-v1", "iid": 101, "repo": str(self.home),
                    "notify": "quiet", "initiator": "pengjh",
                    "is_subtask": True, "parent_iid": 100, "parent_url": parent_url, "release_mode": "shared",
                },
                indep_url: {
                    "project": "frontend/web-v1", "iid": 102, "repo": str(self.home),
                    "notify": "quiet", "initiator": "pengjh",
                    "is_subtask": True, "parent_iid": 100, "parent_url": parent_url, "release_mode": "independent",
                },
                other_proj_indep_url: {
                    "project": "backend/api", "iid": 202, "repo": str(self.home),
                    "notify": "quiet", "initiator": "pengjh",
                    "is_subtask": True, "parent_iid": 200, "parent_url": "https://git.example/backend/api/-/issues/200",
                    "release_mode": "independent",
                },
            }
        }), encoding="utf-8")

        watched = self.sec.watched()
        self.assertEqual(watched[shared_url]["parent_iid"], 100)
        self.assertEqual(watched[shared_url]["release_mode"], "shared")
        self.assertEqual(watched[indep_url]["parent_iid"], 100)
        self.assertEqual(watched[indep_url]["release_mode"], "independent")

        # 1. 一起上线子单（shared）：免打扰下 step-done / answer / delivery-done 均留 GitLab 不刷飞书
        shared_issue = {**watched[shared_url], "title": "一起上子单"}
        for kind in ("step-done", "answer", "delivery-done"):
            note = {"id": 10, "author": {"username": "pjhagent"}, "body": f"正文\n<!-- hwf-kind:{kind} -->"}
            self.assertFalse(
                self.sec.should_forward(note, verbose=False, issue=shared_issue),
                f"shared subtask should archive {kind} in GitLab without pushing Feishu",
            )
        # 仅遇需要人工介入的 risk / todo 阻塞时才透传私聊
        for kind in ("todo", "risk"):
            note = {"id": 11, "author": {"username": "pjhagent"}, "body": f"阻塞告警\n<!-- hwf-kind:{kind} -->"}
            self.assertTrue(self.sec.should_forward(note, verbose=False, issue=shared_issue))

        # 2. 分开上线子单（independent）：父单在途时 delivery-done 留子单归档、统一由父单汇总验收；
        #    仅阻塞（todo/risk）或用户直接追问后的 answer 透传私聊并标明「父#100 → 子#102」
        indep_issue = {**watched[indep_url], "title": "独立子单"}
        done_note = {"id": 20, "author": {"username": "pjhagent"}, "body": "已验收完成，待合 main\n<!-- hwf-kind:delivery-done -->"}
        self.assertFalse(self.sec.should_forward(done_note, verbose=False, issue=indep_issue))
        for kind in ("todo", "risk", "answer"):
            k_note = {"id": 21, "author": {"username": "pjhagent"}, "body": f"直接回复 {kind}\n<!-- hwf-kind:{kind} -->"}
            self.assertTrue(self.sec.should_forward(k_note, verbose=False, issue=indep_issue))
        sent_before = len(self.w.sent)
        self.sec.forward(indep_url, indep_issue, {"id": 21, "body": "阻塞需要确认"})
        self.assertEqual(len(self.w.sent), sent_before + 1)
        msg_text = self.w.sent[-1]["text"]
        self.assertIn("frontend/web-v1 父#100 → 子#102", msg_text)
        self.assertIn("独立子单", msg_text)
        # 引用该消息回复时可直接路由到子单 #102，无需单独建话题
        msg_id = list(self.sec.state["msgs"].keys())[-1]
        self.assertEqual(self.sec.target({"reply_to": msg_id}), indep_url)

        # 父单已关闭后，孤立 independent 子单的 delivery-done 兜底照常转发，避免漏通知
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {indep_url: watched[indep_url]},
            "closed_origins": {parent_url: {"project": "frontend/web-v1", "iid": 100}},
        }), encoding="utf-8")
        self.assertTrue(self.sec.should_forward(done_note, verbose=False, issue=indep_issue))

        # 3. 跨项目分开上线子单带项目名前缀
        other_issue = {**watched[other_proj_indep_url], "title": "跨项目独立子单"}
        self.sec.forward(other_proj_indep_url, other_issue, {"id": 30, "body": "跨项目阻塞"})
        self.assertIn("backend/api 父#200 → 子#202", self.w.sent[-1]["text"])

    def test_patrol_and_idle_stall_are_silent_overnight_and_resume_at_9am(self) -> None:
        self.w.nudge_unreachable = True  # 本用例只看夜间静默；催办流程另有用例
        # 1. 夜间静默窗口 [23:00, 09:00) 边界判定（按本机当地时间）
        for hour, minute, expected in (
            (22, 59, False),
            (23, 0, True),
            (23, 30, True),
            (0, 0, True),
            (8, 59, True),
            (9, 0, False),
        ):
            ts = datetime(2026, 11, 30, hour, minute, 0).timestamp()
            self.assertEqual(
                self.sec.is_patrol_quiet_hours(ts),
                expected,
                f"unexpected quiet-hours verdict at {hour:02d}:{minute:02d}",
            )

        # 2. 22:30 白天正常发出巡检基线
        self.now = datetime(2026, 11, 30, 22, 30, 0).timestamp()
        self.state["secretary"]["last_patrol"] = datetime(2026, 11, 30, 22, 0, 0).timestamp()
        first = self.sec.patrol()
        self.assertIsNotNone(first)
        self.assertIn("半小时巡检（22:30）", first)
        saved_last_patrol = self.state["secretary"]["last_patrol"]
        saved_last_digest = self.state["secretary"]["last_digest"]

        # 制造空转与状态变化，并把 STATE.md 的 mtime 对齐到 22:30
        import os
        state_file = self.home / "repo/.hwf/tmp/frontend-web-v1-7/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            "# #7\n\n<!-- hwf:top -->\n- 当前阶段：开发中\n- 待用户事项：无\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        os.utime(state_file, (saved_last_patrol, saved_last_patrol))
        self.state["secretary"]["issues"][URL7]["last_agent_at"] = saved_last_patrol
        self.state["secretary"]["issues"][URL7]["last_active_at"] = saved_last_patrol
        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]

        # 3. 23:00、00:30、08:59 期间：停止巡检与空转告警播报，也不覆盖 last_patrol/last_digest
        sent_before_night = len(self.w.sent)
        for day, hour, minute in ((30, 23, 0), (30, 23, 30), (1, 0, 30), (1, 8, 59)):
            month = 11 if day == 30 else 12
            self.now = datetime(2026, month, day, hour, minute, 0).timestamp()
            self.assertIsNone(self.sec.patrol())
            self.assertEqual(self.sec.check_idle_stalls(), [])
            self.assertEqual(len(self.w.sent), sent_before_night)
            self.assertEqual(self.state["secretary"]["last_patrol"], saved_last_patrol)
            self.assertEqual(self.state["secretary"]["last_digest"], saved_last_digest)

        # 4. 夜间静默仅停巡查播报，不影响主动查询总览和 GitLab 实时评论转发（设为 00:30，到 09:00 仍超过 15 分钟空转阈值）
        self.now = datetime(2026, 12, 1, 0, 30, 0).timestamp()
        self.assertTrue(any("#7" in line for line in self.sec.overview()))
        self.w.agent_note(7, "@pengjh 夜间有阻塞需要确认\n<!-- hwf-kind:todo -->")
        self.sec.poll()
        self.assertEqual(len(self.w.sent), sent_before_night + 1)
        self.assertIn("夜间有阻塞需要确认", self.w.sent[-1]["text"])
        # 08:59 此时距 00:30 已远超 15 分钟，但仍在夜间静默时段内，patrol 和 check_idle_stalls 均不播报
        self.now = datetime(2026, 12, 1, 8, 59, 0).timestamp()
        self.assertIsNone(self.sec.patrol())
        self.assertEqual(self.sec.check_idle_stalls(), [])
        self.assertEqual(len(self.w.sent), sent_before_night + 1)

        # 5. 次日 09:00 恢复巡检播报，立即将夜间累积变化与告警报出
        self.now = datetime(2026, 12, 1, 9, 0, 0).timestamp()
        morning = self.sec.patrol()
        self.assertIsNotNone(morning)
        self.assertIn("半小时巡检（09:00）", morning)
        self.assertIn("进行中但调度者空闲且无活跃成员", morning)
        self.assertEqual(self.state["secretary"]["last_patrol"], self.now)

        # 6. 夜间显式 force=True 仍可强制巡检（用于手动调试）
        self.w.agent_status = "blocked"
        self.now = datetime(2026, 12, 2, 1, 0, 0).timestamp()
        forced = self.sec.patrol(force=True)
        self.assertIsNotNone(forced)
        self.assertIn("卡在确认界面", forced)

    def test_deleted_issue_404_does_not_block_subsequent_issues_or_patrol(self) -> None:
        url537 = "https://git.example.com/frontend/web-v1/-/issues/537"
        url538 = "https://git.example.com/frontend/web-v1/-/issues/538"
        url539 = "https://git.example.com/frontend/web-v1/-/issues/539"
        url557 = "https://git.example.com/frontend/web-v1/-/issues/557"
        self.w.issues[557] = {"iid": 557, "title": "处理上面提出的问题", "state": "opened", "notes": [
            {"id": 90, "body": "先分析一下", "system": False, "author": {"username": "pengjh", "name": "彭嘉辉"}}]}
        # #537 已掉出 watched 但返回 404；#538 未播报且返回 404；#539 在 watched 前排且返回 404
        self.state["secretary"]["issues"][url537] = {"project": "frontend/web-v1", "iid": 537, "title": "已删旧单", "last_note": 10}
        self.state["secretary"]["issues"][url539] = {"project": "frontend/web-v1", "iid": 539, "title": "已删单", "last_note": 20}
        self.state["secretary"]["issues"][url557] = {"project": "frontend/web-v1", "iid": 557, "title": "处理上面提出的问题", "last_note": 90}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {
                url538: {"url": url538, "project": "frontend/web-v1", "iid": 538, "title": "未播报已删",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:538", "status": "standby"},
                url539: {"url": url539, "project": "frontend/web-v1", "iid": 539, "title": "已删单",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:539", "status": "standby"},
                url557: {"url": url557, "project": "frontend/web-v1", "iid": 557, "title": "处理上面提出的问题",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:557", "status": "active"},
            },
        }))
        self.state["secretary"]["announced"][url539] = "user-todo:539"
        self.state["secretary"]["announced"][url557] = "user-todo:557"
        self.w.agent_note(557, "@pengjh 以下是 arch 的分析结论。\n<!-- hwf-kind:answer -->")

        self.sec.poll()

        self.assertNotIn(url537, self.state["secretary"]["issues"])
        self.assertNotIn(url539, self.state["secretary"]["issues"])
        self.assertEqual(self.state["secretary"]["announced"].get(url538), "user-todo:538")
        self.assertTrue(any("#557" in m["text"] and "arch 的分析结论" in m["text"] for m in self.forwarded()))

    def test_relay_tracks_unregistered_watched_issue_and_forwards_agent_reply(self) -> None:
        url557 = "https://git.example.com/frontend/web-v1/-/issues/557"
        self.w.issues[557] = {"iid": 557, "title": "处理上面提出的问题", "state": "opened", "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {
                url557: {"url": url557, "project": "frontend/web-v1", "iid": 557, "title": "处理上面提出的问题",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:557", "status": "standby"},
            },
        }))
        self.state["secretary"]["announced"][url557] = "user-todo:557"

        self.sec.relay(url557, msg("om_r557", "先分析一下"), "先分析一下")
        self.assertIn(url557, self.state["secretary"]["issues"])
        user_note_id = self.w.issues[557]["notes"][-1]["id"]
        self.assertEqual(self.state["secretary"]["issues"][url557]["last_note"], user_note_id)

        self.w.agent_note(557, "@pengjh 只读分析已完成。\n<!-- hwf-kind:answer -->")
        self.sec.poll()
        self.assertTrue(any("#557" in m["text"] and "只读分析已完成" in m["text"] for m in self.forwarded()))

    def test_first_poll_for_issue_with_posted_note_forwards_subsequent_agent_reply(self) -> None:
        url556 = "https://git.example.com/frontend/web-v1/-/issues/556"
        self.w.issues[556] = {"iid": 556, "title": "参数快照", "state": "opened", "notes": [
            {"id": 32050, "body": "@pengjh 很早的旧评论\n<!-- hwf-kind:answer -->", "system": False,
             "author": {"username": "pjhagent", "name": "pjhagent"}},
            {"id": 32057, "body": "@pjhagent 先分析一下\n\n_（来自飞书秘书）_", "system": False,
             "author": {"username": "pengjh", "name": "彭嘉辉"}},
            {"id": 32076, "body": "@pengjh 架构师（arch）的只读分析结果。\n<!-- hwf-kind:answer -->", "system": False,
             "author": {"username": "pjhagent", "name": "pjhagent"}},
        ]}
        self.state["posted_notes"].append(32057)
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {
                url556: {"url": url556, "project": "frontend/web-v1", "iid": 556, "title": "参数快照",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:556", "status": "active"},
            },
        }))
        self.state["secretary"]["announced"][url556] = "user-todo:556"

        self.sec.poll()

        texts = [m["text"] for m in self.forwarded()]
        self.assertTrue(any("#556" in t and "架构师（arch）的只读分析结果" in t for t in texts))
        self.assertFalse(any("很早的旧评论" in t for t in texts))
        self.assertEqual(self.state["secretary"]["issues"][url556]["last_note"], 32076)

    def test_non_404_single_issue_error_still_polls_other_issues(self) -> None:
        url557 = "https://git.example.com/frontend/web-v1/-/issues/557"
        self.w.issues[557] = {"iid": 557, "title": "正常单", "state": "opened", "notes": [
            {"id": 90, "body": "提问", "system": False, "author": {"username": "pengjh", "name": "彭嘉辉"}}]}
        self.state["secretary"]["issues"][url557] = {"project": "frontend/web-v1", "iid": 557, "title": "正常单", "last_note": 90}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {
                url557: {"url": url557, "project": "frontend/web-v1", "iid": 557, "title": "正常单",
                         "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:557", "status": "active"},
            },
        }))
        self.state["secretary"]["announced"][url557] = "user-todo:557"
        self.w.agent_note(557, "@pengjh 正常单结论。\n<!-- hwf-kind:answer -->")
        self.w.agent_note(7, "这条评论暂时读不到")
        self.w.note_errors[7] = "403 Forbidden (HTTP 403)"
        with self.assertRaises(FB.BridgeError):
            self.sec.poll()

        self.assertIn(URL7, self.state["secretary"]["issues"])
        self.assertTrue(any("#557" in m["text"] and "正常单结论" in m["text"] for m in self.forwarded()))

    def test_patrol_pause_excludes_from_patrol_overview_stalls_standby_and_resumes_cleanly(self) -> None:
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.w.issues[8] = {"iid": 8, "title": "另一个进行中任务", "state": "opened", "labels": ["状态:开发中"], "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")},
                url8: {"project": "frontend/web-v1", "iid": 8, "repo": str(self.home / "repo")},
            },
            "watched_issues": {
                URL7: {"url": URL7, "project": "frontend/web-v1", "iid": 7, "title": "原有任务",
                       "kind": "assigned_user", "actor": "nm", "event_key": "standby:7:v1", "status": "standby"},
            },
        }))
        self.sec.poll()

        # 制造 #7 的空转与超 3 小时静默条件（但先用 /暂停巡检 #7 移出巡检）
        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-demo", "agent_status": "idle"}]
        (self.home / "state/members.json").write_text(json.dumps({}))
        self.state["secretary"]["issues"][URL7]["last_active_at"] = self.now - 20 * 60
        self.state["secretary"]["issues"][URL7]["last_agent_at"] = self.now - 4 * 3600

        writes_before = len(self.w.writes)
        self.b.handle(msg("om_pause7", "/暂停巡检 #7"))
        self.assertEqual(len(self.w.writes), writes_before)  # 本地操作，绝不向 GitLab 写评论
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertIn("已暂停移出巡检", self.w.replies[-1]["text"])

        # overview 默认跳过已暂停项；include_paused=True 时带标记展示
        ov_default = self.sec.overview()
        self.assertTrue(all("#7" not in line for line in ov_default))
        self.assertTrue(any("#8" in line for line in ov_default))
        ov_all = self.sec.overview(include_paused=True)
        self.assertTrue(any("#7" in line and "已暂停巡检" in line for line in ov_all))

        # 5 分钟空转快检跳过已暂停的 #7，且 standby 新事件键不再弹提醒
        self.state["secretary"]["issues"][url8]["last_active_at"] = self.now
        self.now += 6 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")},
                url8: {"project": "frontend/web-v1", "iid": 8, "repo": str(self.home / "repo")},
            },
            "watched_issues": {
                URL7: {"url": URL7, "project": "frontend/web-v1", "iid": 7, "title": "原有任务",
                       "kind": "assigned_user", "actor": "nm", "event_key": "standby:7:v2", "status": "standby"},
            },
        }))
        sent_before_announce = len(self.w.sent)
        self.sec.announce_watched_issues()
        self.assertEqual(len(self.w.sent), sent_before_announce)
        self.assertEqual(self.state["secretary"]["announced"].get(URL7), "standby:7:v2")

        # 半小时巡检只报 #8，不报已暂停的 #7，并记下巡检消息对应的任务列表
        self.now += 30 * 60
        patrol_text = self.sec.patrol()
        self.assertIsNotNone(patrol_text)
        self.assertNotIn("#7", patrol_text)
        self.assertIn("#8", patrol_text)
        self.assertIn(url8, next(reversed(self.state["secretary"]["patrol_msgs"].values())))

        # 把最后一个在巡检的 #8 也移出：常规半小时巡检保持静默；force=True 给出暂停提示
        self.b.handle(msg("om_pause8", "/移出巡检 #8"))
        self.assertTrue(self.sec.is_patrol_paused(url8))
        self.now += 31 * 60
        self.assertIsNone(self.sec.patrol())
        forced = self.sec.patrol(force=True)
        self.assertIsNotNone(forced)
        self.assertIn("另有 2 个已暂停巡检", forced)

        # 恢复 #7 后刷新活跃基线：即便暂停期间已过数小时，刚恢复也不应立刻触发 15 分钟空转或 3 小时静默误报
        self.now += 4 * 3600
        self.b.handle(msg("om_resume7", "/恢复巡检 #7"))
        self.assertEqual(len(self.w.writes), writes_before)
        self.assertFalse(self.sec.is_patrol_paused(URL7))
        self.assertIn("已恢复巡检", self.w.replies[-1]["text"])
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        line7 = self.sec.task_line(URL7, self.state["secretary"]["issues"][URL7])
        self.assertNotIn("超过 3 小时没有动静", line7)
        self.assertNotIn("超过 15 分钟没有动静", line7)

    def test_followed_private_issue_auto_prunes_on_close_stale_and_404(self) -> None:
        # 1) 关闭后自动清理 followed
        self.b.handle(msg("om_c1", "需求：私聊自动清理测试"))
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.assertIn(url8, self.state["secretary"]["followed"])
        self.w.issues[8]["state"] = "closed"
        self.sec.poll()
        self.assertNotIn(url8, self.state["secretary"]["followed"])

        # 2) 超过 14 天无活动自动归档清理 followed
        self.b.handle(msg("om_c2", "需求：私聊 14 天静默测试"))
        url9 = "https://git.example.com/frontend/web-v1/-/issues/9"
        self.assertIn(url9, self.state["secretary"]["followed"])
        self.now += (SEC.STALE_FOLLOW_DAYS + 1) * 86400
        self.sec.poll()
        self.assertNotIn(url9, self.state["secretary"]["followed"])

        # 3) 404 不存在的 issue 自动摘除 followed 且不拖垮其他单
        url404 = "https://git.example.com/frontend/web-v1/-/issues/999"
        self.sec.follow(url404, {"project": "frontend/web-v1", "iid": 999, "title": "已删单"}, last_note=0)
        self.sec.poll()
        self.assertNotIn(url404, self.state["secretary"]["followed"])
        self.assertNotIn(url404, self.state["secretary"]["issues"])

    def test_patrol_slash_commands_support_reply_batch_list_all_and_legacy_message(self) -> None:
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.w.issues[8] = {"iid": 8, "title": "订单导出", "state": "opened", "labels": ["状态:开发中"], "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")},
                url8: {"project": "frontend/web-v1", "iid": 8, "repo": str(self.home / "repo")},
            },
        }))
        self.sec.poll()
        self.now += 31 * 60
        self.assertIsNotNone(self.sec.patrol())
        patrol_mid = next(reversed(self.state["secretary"]["patrol_msgs"]))

        # 1. 直接回复半小时巡检消息发「/暂停巡检」：整批移出，不写 GitLab
        writes_before = len(self.w.writes)
        self.b.handle(msg("om_reply_pause", "/暂停巡检", reply_to=patrol_mid))
        self.assertEqual(len(self.w.writes), writes_before)
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertTrue(self.sec.is_patrol_paused(url8))

        # 2. 单独发「/恢复巡检」列出暂停清单，再回复该清单发「/恢复巡检」整批恢复
        self.b.handle(msg("om_list_paused", "/恢复巡检"))
        self.assertIn("当前已暂停巡检的任务", self.w.replies[-1]["text"])
        self.assertIn("#7", self.w.replies[-1]["text"])
        self.assertIn("#8", self.w.replies[-1]["text"])
        list_mid = next(reversed(self.state["secretary"]["patrol_msgs"]))
        self.b.handle(msg("om_reply_resume", "/恢复巡检", reply_to=list_mid))
        self.assertFalse(self.sec.is_patrol_paused(URL7))
        self.assertFalse(self.sec.is_patrol_paused(url8))

        # 3. 支持「#编号 /暂停巡检」与「/暂停巡检 全部」「/恢复巡检 全部」
        self.b.handle(msg("om_prefix_pause", "#7 /暂停巡检"))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertFalse(self.sec.is_patrol_paused(url8))
        self.b.handle(msg("om_pause_all", "/暂停巡检 全部"))
        self.assertTrue(self.sec.is_patrol_paused(url8))
        self.b.handle(msg("om_resume_all", "/恢复巡检 全部"))
        self.assertFalse(self.sec.is_patrol_paused(URL7))
        self.assertFalse(self.sec.is_patrol_paused(url8))

        # 4. 升级前已发出的旧巡检消息（不在 patrol_msgs 映射中）也能通过引用恢复批量移出
        legacy_mid = "om_legacy_patrol"
        self.w.messages[legacy_mid] = (
            f"**半小时巡检（09:30）**\n- [#7]({URL7}) 任务七：开发中\n- [#8]({url8}) 订单导出：开发中"
        )
        self.w.message_senders[legacy_mid] = {"id": TFB.BOT, "sender_type": "app"}
        self.b.handle(msg("om_legacy_pause", "/暂停巡检", reply_to=legacy_mid))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertTrue(self.sec.is_patrol_paused(url8))
        self.assertEqual(len(self.w.writes), writes_before)

    def test_natural_language_patrol_pause_resume_and_mixed_batch_skip_gitlab_writes(self) -> None:
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        self.w.issues[8] = {"iid": 8, "title": "订单导出", "state": "opened", "labels": ["状态:开发中"], "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")},
                url8: {"project": "frontend/web-v1", "iid": 8, "repo": str(self.home / "repo")},
            },
        }))
        self.sec.poll()
        writes_before = len(self.w.writes)

        # 1. 「#7 移出巡检」与「#7 不要再跟踪了」均不得走 bind 写评论到 GitLab
        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": [{"iid": 7}]}}]})
        self.b.handle(msg("om_nat_pause", "#7 移出巡检"))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertEqual(len(self.w.writes), writes_before)
        self.assertIn("已暂停移出巡检", self.w.replies[-1]["text"])

        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"resume": [{"iid": 7}]}}]})
        self.b.handle(msg("om_nat_resume", "#7 恢复巡检"))
        self.assertFalse(self.sec.is_patrol_paused(URL7))
        self.assertEqual(len(self.w.writes), writes_before)

        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": [{"iid": 7}]}}]})
        self.b.handle(msg("om_nat_stop_track", "#7 不要再跟踪了"))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertEqual(len(self.w.writes), writes_before)

        # 2. 回复多任务巡检消息用自然语言批量移出
        self.sec.resume_patrol(URL7)
        self.now += 31 * 60
        self.sec.patrol()
        patrol_mid = next(reversed(self.state["secretary"]["patrol_msgs"]))
        self.w.respond({"tool_calls": [{"name": "set_patrol_tasks", "args": {"pause": [{"iid": 7}, {"iid": 8}]}}]})
        self.b.handle(msg("om_nat_batch_patrol", "这两个都移出巡检", reply_to=patrol_mid))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertTrue(self.sec.is_patrol_paused(url8))
        self.assertEqual(len(self.w.writes), writes_before)

        # 3. 混合批量：#7 暂停巡检（本地）+ #8 转交指令（写 GitLab 且自动恢复 #8 的巡检）
        self.sec.resume_patrol(URL7)
        self.w.respond({
            "tool_calls": [
                {"name": "set_patrol_tasks", "args": {"pause": [{"iid": 7}]}},
                {"name": "relay_to_task", "args": {"iid": 8, "message": "8 继续验证", "mode": "analyze"}},
            ],
        })
        self.b.handle(msg("om_nat_mixed", "7 移出巡检，8 继续验证"))
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertFalse(self.sec.is_patrol_paused(url8))
        self.assertEqual(len(self.w.writes), writes_before + 1)
        self.assertEqual(self.w.writes[-1][1], "projects/frontend/web-v1/issues/8/notes")
        reply_text = self.w.replies[-1]["text"]
        self.assertIn("已暂停移出巡检", reply_text)
        self.assertIn("已自动恢复巡检", reply_text)

    def test_patrol_auto_resume_boundary_and_cleanup_on_closed_issue(self) -> None:
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="任务七")
        self.assertTrue(self.sec.is_patrol_paused(URL7))

        # 纯查询或切通知模式（/status、/免打扰）不自动解除暂停
        self.sec.relay(URL7, msg("om_status_only", "/status"), "/status")
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.assertNotIn("已自动恢复巡检", self.w.replies[-1]["text"])

        # 向任务发送实质指令自动恢复巡检
        self.sec.relay(URL7, msg("om_continue_work", "继续推进，按方案 A 做"), "继续推进，按方案 A 做")
        self.assertFalse(self.sec.is_patrol_paused(URL7))
        self.assertIn("已自动恢复巡检", self.w.replies[-1]["text"])

        # 绑定话题内的 follow_up 同样遵守：/免打扰 不恢复，实质回复自动恢复
        self.state["threads"]["om_t7"] = {"project": "frontend/web-v1", "iid": 7, "chat_id": "oc_1", "last_note": 70}
        self.state["thread_ids"]["omt_7"] = "om_t7"
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="任务七")
        self.b.follow_up("om_t7", msg("om_q_cmd", "/免打扰", thread="omt_7"), "/免打扰")
        self.assertTrue(self.sec.is_patrol_paused(URL7))
        self.b.follow_up("om_t7", msg("om_real_fu", "补充一下边界条件", thread="omt_7"), "补充一下边界条件")
        self.assertFalse(self.sec.is_patrol_paused(URL7))

        # 任务关闭后自动清理 patrol_paused
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="任务七")
        self.w.issues[7]["state"] = "closed"
        self.assertEqual(self.sec.task_line(URL7, self.state["secretary"]["issues"][URL7]), "")
        self.assertFalse(self.sec.is_patrol_paused(URL7))

    def test_parent_waiting_on_subtasks_is_not_flagged_stalled_or_idle(self) -> None:
        self.w.nudge_unreachable = True  # 本用例只看空转判定；催办流程另有用例
        import os

        task_dir = self.home / "repo/.hwf/tmp/frontend-web-v1-7"
        task_dir.mkdir(parents=True, exist_ok=True)
        state_file = task_dir / "STATE.md"
        state_file.write_text(
            "# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 通知模式：免打扰\n"
            "- 当前阶段：交付模式（已落盘 4 子单 independent 拆解计划）\n"
            "- 下一动作：等待收件箱按序拉起子单\n"
            "- 待用户事项：无\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        os.utime(state_file, (self.now, self.now))

        progress_file = task_dir / "progress.json"
        plan = {
            "release_mode": "independent",
            "approved_by": f"{URL7}#note_1",
            "max_concurrency": 1,
            "main_branch": "main",
            "issue": URL7,
            "steps": [
                {"title": "BE-1", "state": "running", "child": 565, "blocked_by": []},
                {"title": "FE-1", "state": "pending", "blocked_by": [1]},
                {"title": "FE-2", "state": "pending", "blocked_by": [2]},
                {"title": "FE-3", "state": "pending", "blocked_by": [3]},
            ],
        }
        progress_file.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]
        self.state["secretary"]["issues"][URL7]["stall_alerted_activity"] = self.now - 1000

        # 1. 子单 #565 进行中：超过 15 分钟与超过 3 小时均不报空转/无动静，并明确标出等待子单进度
        self.now += 20 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        self.assertNotIn("stall_alerted_activity", self.state["secretary"]["issues"][URL7])

        self.now += 4 * 3600
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_text = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_text)
        self.assertIn("调度者等待子单（0/4 已完成，进行中：#565）", patrol_text)
        self.assertNotIn("调度者空闲", patrol_text)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_text)
        self.assertNotIn("超过 3 小时没有动静", patrol_text)

        # 2. 全部步骤尚在 pending 排队等待并发槽：同样不报空转，并展示待拉起数量
        plan_pending = {
            **plan,
            "steps": [
                {"title": "BE-1", "state": "pending", "blocked_by": []},
                {"title": "FE-1", "state": "pending", "blocked_by": [1]},
            ],
        }
        progress_file.write_text(json.dumps(plan_pending, ensure_ascii=False), encoding="utf-8")
        self.now += 20 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_pending = self.sec.patrol(force=True)
        self.assertIn("调度者等待子单（0/2 已完成，待拉起 2 个）", patrol_pending)
        self.assertNotIn("调度者空闲", patrol_pending)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_pending)

        # 3. 全部子单已完成并唤醒父单：以 parent_notified_at 为新起点，5 分钟内不误报，满 15 分钟才报空转且不立刻报 3 小时无动静
        notified_at = self.now
        plan_done = {
            **plan,
            "steps": [
                {"title": "BE-1", "state": "done", "child": 565, "blocked_by": []},
                {"title": "FE-1", "state": "done", "child": 566, "blocked_by": [1]},
            ],
            "parent_notified_at": datetime.fromtimestamp(notified_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        progress_file.write_text(json.dumps(plan_done, ensure_ascii=False), encoding="utf-8")
        self.now = notified_at + 5 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_just_woken = self.sec.patrol(force=True)
        self.assertNotIn("等待子单", patrol_just_woken)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_just_woken)
        self.assertNotIn("超过 3 小时没有动静", patrol_just_woken)

        self.now = notified_at + 16 * 60
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者疑似空转", alerts[0])
        patrol_stalled = self.sec.patrol(force=True)
        self.assertIn("进行中但调度者空闲且无活跃成员", patrol_stalled)

    def test_parent_subtask_wait_escalation_fallback_and_non_split_guard(self) -> None:
        self.w.nudge_unreachable = True  # 本用例只看空转判定；催办流程另有用例
        import os

        task_dir = self.home / "repo/.hwf/tmp/frontend-web-v1-7"
        task_dir.mkdir(parents=True, exist_ok=True)
        state_file = task_dir / "STATE.md"
        state_file.write_text(
            "# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：开发中\n- 待用户事项：无\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        os.utime(state_file, (self.now, self.now))
        progress_file = task_dir / "progress.json"
        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]

        # 1. 子单编排失败已升级到父调度者（split_step_failures.escalated_at）：不再豁免，15 分钟后恢复空转告警
        progress_file.write_text(json.dumps({
            "release_mode": "shared",
            "approved_by": f"{URL7}#note_2",
            "issue": URL7,
            "steps": [
                {"title": "子1", "state": "running", "child": 101, "blocked_by": []},
                {"title": "子2", "state": "pending", "blocked_by": []},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        esc_at = self.now + 60
        inbox_path = self.home / "state/gitlab-inbox.json"
        inbox_path.write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "split_step_failures": {
                f"{URL7}#2": {
                    "parent_url": URL7,
                    "parent_iid": 7,
                    "step_index": 2,
                    "stage": "create",
                    "count": 3,
                    "escalated_at": esc_at,
                }
            },
        }), encoding="utf-8")
        self.now = esc_at + 5 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        self.now = esc_at + 16 * 60
        self.assertEqual(len(self.sec.check_idle_stalls(force=True)), 1)

        # 2. 无 progress.json 时，回退识别 gitlab-inbox.json 中仍在运行的 subtasks；子单转 done 后恢复告警
        progress_file.unlink()
        self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
        inbox_path.write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "subtasks": {
                "https://git.example.com/frontend/web-v1/-/issues/101": {
                    "parent_url": URL7,
                    "parent_iid": 7,
                    "child_iid": 101,
                    "status": "running",
                }
            },
        }), encoding="utf-8")
        self.now += 30 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_fallback = self.sec.patrol(force=True)
        self.assertIn("调度者等待子单（进行中：#101）", patrol_fallback)
        self.assertNotIn("调度者空闲", patrol_fallback)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_fallback)

        # 子单标记 done 后，再静默 16 分钟恢复空转告警
        inbox_path.write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "subtasks": {
                "https://git.example.com/frontend/web-v1/-/issues/101": {
                    "parent_url": URL7,
                    "parent_iid": 7,
                    "child_iid": 101,
                    "status": "done",
                }
            },
        }), encoding="utf-8")
        self.now += 16 * 60
        self.assertEqual(len(self.sec.check_idle_stalls(force=True)), 1)

        # 2b. issue 缺少 repo 字段时，可通过 state/split-plans.json 索引定位 progress.json
        ext_progress = self.home / "ext-progress.json"
        ext_progress.write_text(json.dumps({
            "release_mode": "independent",
            "approved_by": f"{URL7}#note_3",
            "issue": URL7,
            "steps": [
                {"title": "子1", "state": "done", "child": 101},
                {"title": "子2", "state": "running", "child": 102},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        (self.home / "state/split-plans.json").write_text(json.dumps({
            URL7: {"progress_file": str(ext_progress)},
        }), encoding="utf-8")
        wait_via_reg = self.sec._parent_subtask_wait(
            URL7,
            {"project": "frontend/web-v1", "iid": 7, "repo": ""},
            {"task": "frontend-web-v1-7", "status": "in-progress"},
        )
        self.assertTrue(wait_via_reg["waiting"])
        self.assertEqual(wait_via_reg["summary"], "等待子单（1/2 已完成，进行中：#102）")
        (self.home / "state/split-plans.json").unlink()

        # 3. 普通单单的 progress.json（无 release_mode/approved_by）绝不误判为等待子单
        self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
        inbox_path.write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
        }), encoding="utf-8")
        progress_file.write_text(json.dumps({
            "issue": URL7,
            "steps": [
                {"title": "步骤1", "status": "进行中"},
                {"title": "步骤2", "status": "未开始"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        self.now += 20 * 60
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者疑似空转", alerts[0])

    def test_parent_subtask_wait_supports_chinese_index_status_and_preserves_abnormal_states(self) -> None:
        self.w.nudge_unreachable = True
        import os

        task_dir = self.home / "repo/.hwf/tmp/frontend-web-v1-7"
        task_dir.mkdir(parents=True, exist_ok=True)
        state_file = task_dir / "STATE.md"
        state_file.write_text(
            "# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：开发中（已登记 4 子单 shared 拆单计划，等待子单合回 release-7）\n"
            "- 待用户事项：无\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        os.utime(state_file, (self.now, self.now))
        progress_file = task_dir / "progress.json"
        progress_file.write_text(json.dumps({
            "release_mode": "shared",
            "approved_by": f"{URL7}#note_37914",
            "issue": URL7,
            "steps": [
                {"title": "子单B", "state": "done", "child": 675},
                {"title": "子单C", "state": "done", "child": 676},
                {"title": "子单A", "state": "running", "child": 680},
                {"title": "子单D", "state": "running", "child": 681},
            ],
        }, ensure_ascii=False), encoding="utf-8")

        self.w.agent_status = "done"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "done"}]
        self.now += 4 * 3600

        # 1. INDEX 状态为中文「进行中 / 开发中 / 待汇总」时，等待子单均不误报「调度者空闲」或「超过 3 小时没有动静」
        for idx_status in ("进行中", "开发中", "待汇总"):
            with self.subTest(idx_status=idx_status):
                self.w.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": idx_status}
                self.assertEqual(self.sec.check_idle_stalls(force=True), [])
                patrol = self.sec.patrol(force=True)
                self.assertIsNotNone(patrol)
                self.assertIn("调度者等待子单（2/4 已完成，进行中：#680、#681）", patrol)
                self.assertNotIn("调度者空闲", patrol)
                self.assertNotIn("超过 3 小时没有动静", patrol)
                self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol)

        # 2. 调度者处于 working / error 等非空闲态时，保留真实状态与告警，并附加等待子单进度
        self.w.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": "进行中"}
        self.w.agent_status = "working"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "working"}]
        patrol_work = self.sec.patrol(force=True)
        self.assertIn("调度者正在干活；等待子单（2/4 已完成，进行中：#680、#681）", patrol_work)

        self.w.agent_status = "error"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "error"}]
        overview_err = "\n".join(self.sec.overview())
        self.assertIn("调度者报错停住；等待子单（2/4 已完成，进行中：#680、#681）", overview_err)
        patrol_err = self.sec.patrol(force=True)
        self.assertIn("等你处理 1 件", patrol_err)
        self.assertIn("调度者报错停住，请检查终端或发送「继续」恢复", patrol_err)

        # 3. 普通中文在途单（无子单）真静默超 15 分钟仍检出空转；中文「待上线」仍豁免
        progress_file.unlink()
        self.w.agent_status = "idle"
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-w1-p1", "agent_status": "idle"}]
        for active_status in ("进行中", "开发中"):
            with self.subTest(active_status=active_status):
                self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
                self.state["secretary"]["issues"][URL7]["last_active_at"] = self.now - 1800
                self.w.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": active_status}
                alerts = self.sec.check_idle_stalls(force=True)
                self.assertEqual(len(alerts), 1)
                self.assertIn("调度者疑似空转", alerts[0])

        self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
        self.w.owner = {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": "待上线（等用户合并）"}
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

    def test_closed_origin_filters_stale_opened_candidate_and_unrefreshed_thread(self) -> None:
        closed_url = "https://git.example.com/frontend/web-v1/-/issues/566"
        work_item_url = "https://git.example.com/frontend/web-v1/-/work_items/566"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "closed_origins": {closed_url: {"project": "frontend/web-v1", "iid": 566}},
        }))
        # 飞书桥尚未完成 30s 轮询：threads 仍是 closed=False，候选里仍缓存 state="opened"
        self.state["threads"]["om_566"] = {
            "project": "frontend/web-v1", "iid": 566, "chat_id": "oc_1", "closed": False,
        }
        candidates = [
            {"iid": 566, "project": "frontend/web-v1", "title": "编辑文本功能优化", "state": "opened"},
            {"iid": 7, "project": "frontend/web-v1", "title": "老任务七号", "state": "opened"},
        ]
        recent = [{"iid": 566, "project": "frontend/web-v1", "title": "编辑文本功能优化"}]

        f_cands, f_recent, _ = self.sec._prepare_routing_candidates("编辑文本后预览视频不生效", candidates, None, recent)
        self.assertEqual([c["iid"] for c in f_cands], [7])
        self.assertEqual(f_recent, [])

        # 显式点名 #566 时仍允许保留
        f_explicit, _, _ = self.sec._prepare_routing_candidates("帮我看下 #566 结论", candidates, None, recent)
        self.assertIn(566, [c["iid"] for c in f_explicit])

        # 若收件箱已重开回 origins，不再按 closed_origins 误过滤
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                URL7: {"project": "frontend/web-v1", "iid": 7},
                closed_url: {"project": "frontend/web-v1", "iid": 566},
            },
            "closed_origins": {},
        }))
        f_reopened, _, _ = self.sec._prepare_routing_candidates("编辑文本后预览视频不生效", candidates, None, recent)
        self.assertIn(566, [c["iid"] for c in f_reopened])

        # _drop_issue 同时按规范化键和原始键清理
        self.state["secretary"]["issues"][closed_url] = {"iid": 566, "project": "frontend/web-v1"}
        self.state["secretary"]["followed"][work_item_url] = {"iid": 566, "project": "frontend/web-v1"}
        self.sec._drop_issue(work_item_url)
        self.assertNotIn(closed_url, self.state["secretary"]["issues"])
        self.assertNotIn(work_item_url, self.state["secretary"]["followed"])

    def test_agy_background_task_and_wait_pipeline_lock_prevent_false_stall_alert(self) -> None:
        self.w.nudge_unreachable = True  # 本用例只看空转判定；催办流程另有用例
        import os

        state_file = self.home / "repo/.hwf/tmp/frontend-web-v1-7/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            "# #7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：等待部署流水线\n- 待用户事项：无\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        os.utime(state_file, (self.now, self.now))

        self.w.agent_status = "idle"
        self.w.agents = [{
            "pane_id": "w1:p1",
            "name": "delivery-scheduler-w1-p1",
            "agent": "agy",
            "agent_status": "idle",
        }]
        self.w.pane_screens["w1:p1"] = (
            "  已在后台挂起 wait-pipeline.py 等待波次 1 develop 部署流水线跑完。\n\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "  ● [18:55:03] python3 ~/.hwf/scripts/wait-pipeline.py --repo /... running\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "? for shortcuts                      accept-edits · Gemini 4 Neon · medium\n"
        )

        # 1. agy 在后台跑 wait-pipeline.py 超过 20 分钟：绝不误报空转，且巡检明确标明后台等待流水线
        self.now += 20 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_wait = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_wait)
        self.assertIn("调度者正在后台等待流水线", patrol_wait)
        self.assertNotIn("调度者空闲", patrol_wait)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_wait)

        # 2. agy 跑任意其他后台命令（如 pnpm build）：同样免误报，巡检展示后台执行命令
        self.w.pane_screens["w1:p1"] = (
            "──────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "  ● [19:10:00] pnpm build --filter web running\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "? for shortcuts                      accept-edits · Gemini 4 Neon · medium\n"
        )
        self.now += 20 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol_cmd = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_cmd)
        self.assertIn("调度者正在后台执行命令", patrol_cmd)
        self.assertNotIn("进行中但调度者空闲且无活跃成员", patrol_cmd)

        # 3. 后台任务结束且托盘清空：静默计时从刚结束时重新起算（10 分钟不报，16 分钟才报真离线空转）
        self.w.pane_screens["w1:p1"] = (
            "──────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "? for shortcuts                      accept-edits · Gemini 4 Neon · medium\n"
        )
        self.now += 10 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        self.now += 6 * 60
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者疑似空转", alerts[0])

        # 4. 活跃锁（ActiveWorkGuard kind=wait-pipeline）同样生效，无需依赖屏幕托盘
        self.state["secretary"]["issues"][URL7].pop("stall_alerted_activity", None)
        with unittest.mock.patch.dict(os.environ, {"HWF_STATE_DIR": str(self.home / "state"), "HC_TERMINAL_ID": "w1:p1"}):
            with SEC._AL.ActiveWorkGuard(kind="wait-pipeline", target="develop@75867adb", task="frontend-web-v1-7"):
                self.now += 20 * 60
                self.assertEqual(self.sec.check_idle_stalls(force=True), [])
                patrol_lock = self.sec.patrol(force=True)
                self.assertIn("调度者正在后台等待流水线", patrol_lock)

        # 5. feishu-bridge 热重载监视列表包含 active_locks.py
        self.assertIn("active_locks.py", {p.name for p in FB.watched_scripts()})

    def test_owner_in_process_fast_path_passes_url_repo_and_agents_and_reuses_batch_cache(self) -> None:
        repo = self.home / "repo-fast-owner"
        (repo / ".hwf" / "tmp").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf" / "tmp" / "INDEX.md").write_text(
            "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
            f"| `frontend-web-v1-7` | {URL7} | `delivery-scheduler-fast` | 开发中 |\n"
            "| `frontend-web-v1-8` | https://git.bootingai.net/frontend/web-v1/-/issues/8 | `delivery-scheduler-fast` | 测试中 |\n",
            encoding="utf-8",
        )
        agents = [{"name": "delivery-scheduler-fast", "pane_id": "t99"}]
        orig_run = self.b.run
        self.b.run = subprocess.run
        try:
            with unittest.mock.patch.object(SEC._HR, "list_agents", return_value=agents) as mock_ls:
                info = self.sec.owner(str(repo), URL7)
                self.assertEqual(info["task"], "frontend-web-v1-7")
                self.assertEqual(info["pane"], "t99")
                self.assertEqual(info["live_pane"], "t99")
                self.assertEqual(info["scheduler"], "delivery-scheduler-fast")
                self.assertEqual(mock_ls.call_count, 1)
                self.assertFalse(mock_ls.call_args.kwargs.get("detailed"))

                # 同一轮巡检传入 _oc 缓存槽位时，多任务只调用一次 hc ls
                oc = [SEC._UNSET]
                r1 = self.sec.owner(str(repo), URL7, _oc=oc)
                r2 = self.sec.owner(str(repo), "https://git.bootingai.net/frontend/web-v1/-/issues/8", _oc=oc)
                self.assertEqual(r1["task"], "frontend-web-v1-7")
                self.assertEqual(r2["task"], "frontend-web-v1-8")
                self.assertEqual(mock_ls.call_count, 2)
        finally:
            self.b.run = orig_run

    def test_boot_stall_alert_in_fast_check_and_patrol_for_unregistered_subtask_and_origin(self) -> None:
        """回归 #671/#676：已派单但从未写 INDEX/STATE 的子单或普通单，快检与巡检不再静默漏检；正常建档与对话问答不误报。"""
        url_sub = "https://git.example.com/frontend/web-v1/-/issues/676"
        url_chat = "https://git.example.com/frontend/web-v1/-/issues/679"
        repo = str(self.home / "repo")
        self.w.issues[676] = {
            "iid": 676, "title": "[父#671 · 子2] 子单C", "state": "opened",
            "labels": ["子任务", "状态:待开始"], "author": {"username": "pjhagent"},
        }
        self.w.issues[679] = {
            "iid": 679, "title": "对话排查问题", "state": "opened",
            "labels": [], "author": {"username": "pengjh"},
        }
        self.w.owner = {"task": None, "pane": None, "live_pane": None, "scheduler": None, "status": None}
        self.state["secretary"]["issues"].pop(URL7, None)
        self.state["secretary"]["issues"][url_sub] = {
            "project": "frontend/web-v1", "iid": 676, "repo": repo, "title": "[父#671 · 子2] 子单C",
            "state": "opened", "labels": ["子任务", "状态:待开始"], "notify": "quiet",
            "is_subtask": True, "parent_iid": 671, "parent_url": URL7, "release_mode": "shared",
            "note_stamp": ["2026-12-14T07:32:15Z", 0, "opened"], "last_agent_at": self.now,
        }
        self.state["secretary"]["issues"][url_chat] = {
            "project": "frontend/web-v1", "iid": 679, "repo": repo, "title": "对话排查问题",
            "state": "opened", "labels": [], "note_stamp": ["2026-12-14T07:35:00Z", 2, "opened"],
            "last_agent_at": self.now,
        }

        launch_at = self.now
        inbox_path = self.home / "state/gitlab-inbox.json"
        inbox_path.write_text(json.dumps({
            "origins": {
                url_sub: {"project": "frontend/web-v1", "iid": 676, "repo": repo, "mode": "deliver", "is_subtask": True, "parent_url": URL7},
                url_chat: {"project": "frontend/web-v1", "iid": 679, "repo": repo, "mode": "chat"},
            },
            "subtasks": {
                url_sub: {
                    "parent_url": URL7, "parent_iid": 671, "child_iid": 676,
                    "status": "running", "launched_at": launch_at,
                    "pane_id": "t1d0", "scheduler": "delivery-scheduler-c1",
                }
            },
            "launched_at": {"frontend-web-v1-676": launch_at, url_chat: launch_at},
        }), encoding="utf-8")

        # 1. 记录窗格正在 working：绝不误报；同时对话模式已有评论的 #679 也不误报
        self.w.agents = [{"pane_id": "t1d0", "name": "delivery-scheduler-c1", "agent_status": "working"}]
        self.now = launch_at + 12 * 60
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

        # 2. 记录窗格 t1d0 提前退出且无替代窗格 -> 快检立刻告警一次（去重），巡检同样标出 ⚠️
        self.w.agents = []
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者启动未开工", alerts[0])
        self.assertIn("尚未建档就已退出", alerts[0])
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])  # 同一次 launch 不重复刷屏
        patrol_txt = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_txt)
        self.assertIn("尚未建档就已退出", patrol_txt)
        self.assertNotIn("仍未建档开工", patrol_txt)  # #679 对话模式已有评论，不误报

        # 3. 遗留无 pane 记录但满 10 分钟仍未建档 -> 兜底超时告警
        self.state["secretary"]["issues"][url_sub].pop("stall_alerted_activity", None)
        inbox_path.write_text(json.dumps({
            "origins": {url_sub: {"project": "frontend/web-v1", "iid": 676, "repo": repo, "mode": "deliver"}},
            "subtasks": {url_sub: {"parent_url": URL7, "parent_iid": 671, "child_iid": 676, "status": "running", "launched_at": launch_at}},
            "launched_at": {"frontend-web-v1-676": launch_at},
        }), encoding="utf-8")
        alerts_legacy = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts_legacy), 1)
        self.assertIn("仍未建档开工", alerts_legacy[0])

        # 4. 收件箱已熔断升级（split_step_failures.escalated_at）-> 直接透传熔断原因
        esc_at = self.now + 60
        self.now = esc_at + 10
        inbox_path.write_text(json.dumps({
            "origins": {url_sub: {"project": "frontend/web-v1", "iid": 676, "repo": repo, "mode": "deliver"}},
            "subtasks": {url_sub: {"parent_url": URL7, "parent_iid": 671, "child_iid": 676, "status": "running", "launched_at": launch_at}},
            "split_step_failures": {
                f"{URL7}#2": {
                    "parent_url": URL7, "parent_iid": 671, "step_index": 2, "child_iid": 676,
                    "stage": "boot", "count": 2, "error": "Verification Required", "escalated_at": esc_at,
                }
            },
        }), encoding="utf-8")
        alerts_esc = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts_esc), 1)
        self.assertIn("启动或编排已熔断阻塞", alerts_esc[0])
        self.assertIn("Verification Required", alerts_esc[0])

        # 5. 一旦落盘 STATE.md，立刻解除未建档告警
        st_file = Path(repo) / ".hwf/tmp/frontend-web-v1-676/STATE.md"
        st_file.parent.mkdir(parents=True, exist_ok=True)
        st_file.write_text("# frontend-web-v1-676\n", encoding="utf-8")
        self.state["secretary"]["issues"][url_sub].pop("stall_alerted_activity", None)
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

    def test_waiting_label_ignores_user_note_addressed_to_others(self) -> None:
        self.w.issues[7]["labels"] = ["状态:等你处理"]
        self.w.agent_note(7, "要你在 A、B 里选一个")
        self.w.gitlab_comment(7, "@alice 你看选 A 还是 B？")
        line = "\n".join(self.sec.overview())
        self.assertIn("⚠️ 等你处理", line)
        self.assertNotIn("你已回复", line)

        self.w.gitlab_comment(7, "选 A")
        line2 = "\n".join(self.sec.overview())
        self.assertIn("你已回复，等调度者接着处理", line2)
        self.assertNotIn("⚠️", line2)

    def test_patrol_marks_cancelled_task_without_3h_silence_alert(self) -> None:
        self.w.owner = {"task": "frontend-web-v1-7", "live_pane": None, "status": "cancelled（重复调度让位）"}
        self.now += 4 * 3600
        line = "\n".join(self.sec.overview())
        self.assertIn("调度已取消", line)
        self.assertNotIn("调度者已退出", line)
        self.assertNotIn("超过 3 小时没有动静", line)

    def test_announce_parent_ready_and_cross_repo_subtask_dref(self) -> None:
        parent_u = "https://git.example.com/frontend/look-monorepo/-/issues/14"
        url720 = "https://git.example.com/frontend/web-v1/-/issues/720"
        self.w.issues[720] = {"iid": 720, "title": "[架构联动] 第三阶段消费 @look/ui", "state": "opened", "labels": ["状态:待开始", "需求"], "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {},
            "watched_issues": {
                url720: {
                    "url": url720, "project": "frontend/web-v1", "project_id": 10, "iid": 720,
                    "title": "[架构联动] 第三阶段消费 @look/ui",
                    "kind": "parent_ready", "actor": "frontend/look-monorepo#14",
                    "event_key": f"parent-closed:{parent_u}", "status": "standby",
                    "parent_url": parent_u, "note_url": "", "excerpt": "上游 frontend/look-monorepo#14 已关闭",
                },
            },
        }), encoding="utf-8")
        sent_before = len(self.w.sent)
        self.sec.announce_watched_issues()
        self.assertEqual(len(self.w.sent), sent_before + 1)
        card = self.w.sent[-1]["text"]
        self.assertIn("上游已完成，关联单可开工", card)
        self.assertIn("frontend/look-monorepo#14", card)
        self.assertIn(parent_u, card)
        self.assertIn("/go", card)
        mid = f"om_s{len(self.w.sent)}"
        self.assertEqual(self.state["secretary"]["msgs"].get(mid), url720)
        # 幂等：重复轮询不再重复推卡片
        self.sec.announce_watched_issues()
        self.assertEqual(len(self.w.sent), sent_before + 1)
        # 跨仓子单清晰区分父子仓库；同仓子单也统一带上项目名
        self.assertEqual(
            self.sec._dref({"project": "frontend/web-v1", "iid": 720, "parent_iid": 14, "parent_url": parent_u}),
            "父 frontend/look-monorepo#14 → 子 frontend/web-v1#720",
        )
        self.assertEqual(
            self.sec._dref({"project": "frontend/web-v1", "iid": 722, "parent_iid": 720, "parent_url": url720}),
            "frontend/web-v1 父#720 → 子#722",
        )

    def test_last_question_cleared_on_user_reply_and_waiting_exit(self) -> None:
        self.idle_scheduler()
        self.w.issues[7]["labels"] = ["状态:等你处理", "需求"]
        self.w.agent_note(7, "需要你决定：选方案 1 还是方案 2？\n\n<!-- hwf-kind:todo -->")
        self.sec.poll()
        iss = self.state["secretary"]["issues"][URL7]
        self.assertTrue(iss.get("waiting_user"))
        self.assertIn("需要你决定", iss.get("last_question", ""))
        self.assertTrue(iss.get("last_question_at"))

        # 仅 @他人 的评论不清除待答提问缓存
        self.w.gitlab_comment(7, "@alice 你看下这个方案")
        self.sec.poll()
        self.assertIn("需要你决定", iss.get("last_question", ""))

        # 用户正式答复后，必须清空旧提问缓存，防止后续即使标签残留也翻出过期拍板文案
        self.w.gitlab_comment(7, "@pjhagent 同意")
        self.sec.poll()
        self.assertNotIn("last_question", iss)
        self.assertNotIn("last_question_at", iss)
        self.assertEqual(self.sec.user_todo(iss), "")

        # 再次提问后，若标签直接离开「状态:等你处理」（例如合并 MR 或自动切回开发中），同样清空缓存
        self.w.agent_note(7, "请确认是否合并上线？\n\n<!-- hwf-kind:todo -->")
        self.sec.poll()
        self.assertIn("请确认是否合并上线", iss.get("last_question", ""))
        self.w.issues[7]["labels"] = ["状态:开发中", "需求"]
        self.sec.poll()
        self.assertFalse(iss.get("waiting_user"))
        self.assertNotIn("last_question", iss)
        self.assertNotIn("last_question_at", iss)

    def test_completed_shared_subtask_hidden_from_patrol_and_3h_silence_exempts_ship_and_done(self) -> None:
        """回归 #19/#20：已完成的 shared 子单在巡检与空转快检中退场（问单号仍如实答），待上线与已收尾单不报 3 小时静默。"""
        u15 = "https://git.example.com/frontend/web-v1/-/issues/15"
        u19 = "https://git.example.com/frontend/web-v1/-/issues/19"
        u20 = "https://git.example.com/frontend/web-v1/-/issues/20"
        u21 = "https://git.example.com/frontend/web-v1/-/issues/21"
        self.w.issues[15] = {"iid": 15, "title": "父单", "state": "opened", "labels": ["需求", "状态:开发中"], "notes": []}
        self.w.issues[19] = {"iid": 19, "title": "[父#15 · 子1] 迁入代码", "state": "opened", "labels": ["子任务", "状态:待上线"], "notes": []}
        self.w.issues[20] = {"iid": 20, "title": "[父#15 · 子2] 迁入 CI", "state": "opened", "labels": ["子任务", "状态:开发中"], "notes": []}
        self.w.issues[21] = {"iid": 21, "title": "[父#15 · 子3] 终验切换", "state": "opened", "labels": ["子任务", "状态:开发中"], "notes": []}

        pf = self.home / "repo/.hwf/tmp/frontend-web-v1-15/progress.json"
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({
            "issue": u15, "release_mode": "shared", "approved_by": f"{u15}#note_1",
            "steps": [
                {"id": 1, "title": "子1", "child": 19, "child_url": u19, "state": "done"},
                {"id": 2, "title": "子2", "child": 20, "child_url": u20, "state": "done"},
                {"id": 3, "title": "子3", "child": 21, "child_url": u21, "state": "running"},
            ],
        }), encoding="utf-8")
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                u15: {"project": "frontend/web-v1", "iid": 15, "repo": str(self.home / "repo")},
                u19: {"project": "frontend/web-v1", "iid": 19, "repo": str(self.home / "repo"),
                      "is_subtask": True, "parent_iid": 15, "parent_url": u15, "release_mode": "shared"},
                u20: {"project": "frontend/web-v1", "iid": 20, "repo": str(self.home / "repo"),
                      "is_subtask": True, "parent_iid": 15, "parent_url": u15, "release_mode": "shared"},
                u21: {"project": "frontend/web-v1", "iid": 21, "repo": str(self.home / "repo"),
                      "is_subtask": True, "parent_iid": 15, "parent_url": u15, "release_mode": "shared"},
            },
            "subtasks": {
                u19: {"parent_url": u15, "parent_iid": 15, "child_iid": 19, "release_mode": "shared", "status": "done"},
                u20: {"parent_url": u15, "parent_iid": 15, "child_iid": 20, "release_mode": "shared", "status": "done"},
                u21: {"parent_url": u15, "parent_iid": 15, "child_iid": 21, "release_mode": "shared", "status": "running"},
            },
        }), encoding="utf-8")
        self.state["secretary"]["issues"].pop(URL7, None)
        self.sec.poll()

        owners = {
            u15: {"task": "frontend-web-v1-15", "live_pane": "w1:p15", "status": "in-progress"},
            u19: {"task": "frontend-web-v1-19", "live_pane": None, "status": "done（已合入 release-15）"},
            u20: {"task": "frontend-web-v1-20", "live_pane": "w1:p20", "status": "done（已合入 release-15）"},
            u21: {"task": "frontend-web-v1-21", "live_pane": "w1:p21", "status": "in-progress"},
        }
        self.sec.owner = lambda repo, url, _oc=None: owners.get(self.sec._canon(url), {"task": None, "live_pane": None, "status": ""})
        self.w.agents = [
            {"pane_id": "w1:p15", "name": "delivery-scheduler-15", "agent_status": "done"},
            {"pane_id": "w1:p20", "name": "delivery-scheduler-20", "agent_status": "done"},
            {"pane_id": "w1:p21", "name": "delivery-scheduler-21", "agent_status": "working"},
        ]
        self.sec.agent_status = lambda p: {"w1:p15": "done", "w1:p20": "done", "w1:p21": "working"}.get(p, "unknown")

        self.now += 4 * 3600
        self.state["secretary"]["issues"][u21]["last_agent_at"] = self.now - 600
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])
        patrol = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol)
        self.assertIn("调度者等待子单（2/3 已完成，进行中：#21）", patrol)
        self.assertIn("#21", patrol)
        # 已完成 shared 子单 #19（即使带 状态:待上线）与 #20（即使旧标签开发中、窗格未回收）均不出现在巡检与等你处理中
        self.assertNotIn("frontend/web-v1#19", patrol)
        self.assertNotIn("frontend/web-v1#20", patrol)
        self.assertNotIn("超过 3 小时没有动静", patrol)
        self.assertNotIn("已待上线，但调度者没 @你", patrol)
        self.assertEqual(self.sec.pending_review_count(self.sec.overview()), 0)

        # 但直接查询 #19 时（status_facts），仍须如实告知「已合入父单 frontend/web-v1#15 发布分支，待父单统一上线」，不得误报已关闭
        facts = self.sec.status_facts("19 怎么样了", [{"project": "frontend/web-v1", "iid": 19}], linked_issue=19)
        self.assertIn("已合入父单 frontend/web-v1#15 发布分支，待父单统一上线", facts)
        self.assertNotIn("issue 已关闭", facts)

        # 若人工把已完成 shared 子单切回「状态:等你处理」，必须重新浮出到巡检等你处理区
        self.w.issues[19]["labels"] = ["子任务", "状态:等你处理"]
        patrol_reask = self.sec.patrol(force=True)
        self.assertIn("#19", patrol_reask)
        self.assertIn("等你处理", patrol_reask)

        # 普通独立单：状态:待上线 与 INDEX=done 已收尾均不触发「超过 3 小时没有动静」
        u744 = "https://git.example.com/frontend/web-v1/-/issues/744"
        u745 = "https://git.example.com/frontend/web-v1/-/issues/745"
        self.w.issues[744] = {"iid": 744, "title": "待上线单", "state": "opened", "labels": ["需求", "状态:待上线"], "notes": []}
        self.w.issues[745] = {"iid": 745, "title": "已收尾单", "state": "opened", "labels": ["需求", "状态:开发中"], "notes": []}
        self.state["secretary"]["issues"][u744] = {
            "project": "frontend/web-v1", "iid": 744, "title": "待上线单", "repo": str(self.home / "repo"),
            "last_agent_at": self.now - 5 * 3600, "state": "opened", "labels": ["需求", "状态:待上线"],
        }
        self.state["secretary"]["issues"][u745] = {
            "project": "frontend/web-v1", "iid": 745, "title": "已收尾单", "repo": str(self.home / "repo"),
            "last_agent_at": self.now - 5 * 3600, "state": "opened", "labels": ["需求", "状态:开发中"],
        }
        owners[u744] = {"task": "frontend-web-v1-744", "live_pane": "w1:p21", "status": "待上线"}
        owners[u745] = {"task": "frontend-web-v1-745", "live_pane": None, "status": "done（已合并 main）"}
        line744 = self.sec.task_line(u744, self.state["secretary"]["issues"][u744])
        line745 = self.sec.task_line(u745, self.state["secretary"]["issues"][u745])
        self.assertNotIn("超过 3 小时没有动静", line744)
        self.assertIn("已收尾", line745)
        self.assertNotIn("超过 3 小时没有动静", line745)

    def test_parent_resume_and_relay_cascade_resume_paused_subtasks(self) -> None:
        """回归 #733：恢复父单巡检或给父单发新指令时，必须联动恢复同仓与跨仓的已暂停活跃子单。"""
        u733 = "https://git.example.com/frontend/web-v1/-/issues/733"
        u734 = "https://git.example.com/frontend/web-v1/-/issues/734"
        u23 = "https://git.example.com/frontend/look-monorepo/-/issues/23"
        self.w.issues[733] = {"iid": 733, "title": "活动父单", "state": "opened", "labels": ["需求", "状态:开发中"], "notes": []}
        self.w.issues[734] = {"iid": 734, "title": "[父#733 · 子1] App", "state": "opened", "labels": ["子任务", "状态:开发中"], "notes": []}
        self.w.extra_issues[("frontend/look-monorepo", 23)] = {
            "iid": 23, "title": "[父 frontend/web-v1#733 · 子2] 官网", "state": "opened",
            "labels": ["子任务", "状态:开发中"], "notes": [],
        }
        self.w.projects["frontend/look-monorepo"] = {"path_with_namespace": "frontend/look-monorepo", "archived": False}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                u733: {"project": "frontend/web-v1", "iid": 733, "repo": str(self.home / "repo")},
                u734: {"project": "frontend/web-v1", "iid": 734, "repo": str(self.home / "repo"),
                       "is_subtask": True, "parent_iid": 733, "parent_url": u733, "release_mode": "independent"},
                u23: {"project": "frontend/look-monorepo", "iid": 23, "repo": str(self.home / "mono"),
                      "is_subtask": True, "parent_iid": 733, "parent_url": u733, "release_mode": "independent"},
            },
            "subtasks": {
                u734: {"parent_url": u733, "parent_iid": 733, "child_iid": 734, "status": "running", "release_mode": "independent"},
                u23: {"parent_url": u733, "parent_iid": 733, "child_iid": 23, "status": "running", "release_mode": "independent"},
            },
        }), encoding="utf-8")
        self.sec.poll()
        self.sec.pause_patrol(u733, project="frontend/web-v1", iid=733, title="活动父单")
        self.sec.pause_patrol(u734, project="frontend/web-v1", iid=734, title="App")
        self.sec.pause_patrol(u23, project="frontend/look-monorepo", iid=23, title="官网")
        self.assertTrue(self.sec.is_patrol_paused(u733))
        self.assertTrue(self.sec.is_patrol_paused(u734))
        self.assertTrue(self.sec.is_patrol_paused(u23))

        # 给父单发新指令 → 联动恢复父单 + 全部暂停子单
        self.sec.relay(u733, msg("om_coupon", "用 promo-2026 对接"), "用 promo-2026 对接")
        self.assertFalse(self.sec.is_patrol_paused(u733))
        self.assertFalse(self.sec.is_patrol_paused(u734))
        self.assertFalse(self.sec.is_patrol_paused(u23))

        # 即使父单本身未暂停，只要子单暂停着，给父单再发新指令也必须联动恢复子单
        self.sec.pause_patrol(u23, project="frontend/look-monorepo", iid=23, title="官网")
        self.assertTrue(self.sec.is_patrol_paused(u23))
        self.sec.relay(u733, msg("om_switch", "加环境开关"), "加环境开关")
        self.assertFalse(self.sec.is_patrol_paused(u23))

    def test_delivered_independent_subtask_hides_from_patrol_and_routes_to_parent(self) -> None:
        """回归 #733：已交卷待上线的 independent 子单（无论同仓/跨仓）在巡检退场，统一在父单验收；查单仍如实回答。"""
        u733 = "https://git.example.com/frontend/web-v1/-/issues/733"
        u734 = "https://git.example.com/frontend/web-v1/-/issues/734"
        u23 = "https://git.example.com/frontend/look-monorepo/-/issues/23"
        self.w.issues[733] = {"iid": 733, "title": "活动父单", "state": "opened", "labels": ["需求", "状态:待上线"], "notes": []}
        self.w.issues[734] = {"iid": 734, "title": "[父#733 · 子1] App", "state": "opened", "labels": ["子任务", "状态:待上线"], "notes": []}
        self.w.extra_issues[("frontend/look-monorepo", 23)] = {
            "iid": 23, "title": "[父 frontend/web-v1#733 · 子2] 官网", "state": "opened",
            "labels": ["子任务", "状态:待上线"], "notes": [],
        }
        self.w.projects["frontend/look-monorepo"] = {"path_with_namespace": "frontend/look-monorepo", "archived": False}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                u733: {"project": "frontend/web-v1", "iid": 733, "repo": str(self.home / "repo")},
                u734: {"project": "frontend/web-v1", "iid": 734, "repo": str(self.home / "repo"),
                       "is_subtask": True, "parent_iid": 733, "parent_url": u733, "release_mode": "independent"},
                u23: {"project": "frontend/look-monorepo", "iid": 23, "repo": str(self.home / "mono"),
                      "is_subtask": True, "parent_iid": 733, "parent_url": u733, "release_mode": "independent"},
            },
            "subtasks": {
                u734: {"parent_url": u733, "parent_iid": 733, "child_iid": 734, "status": "running", "release_mode": "independent"},
                u23: {"parent_url": u733, "parent_iid": 733, "child_iid": 23, "status": "running", "release_mode": "independent"},
            },
        }), encoding="utf-8")
        self.sec.poll()
        self.w.agent_status = "done"
        self.w.agents = [
            {"pane_id": "w1:p733", "name": "delivery-scheduler-733", "agent_status": "done"},
            {"pane_id": "w1:p734", "name": "delivery-scheduler-734", "agent_status": "done"},
            {"pane_id": "w1:p23", "name": "delivery-scheduler-23", "agent_status": "done"},
        ]
        owners = {
            u733: {"task": "frontend-web-v1-733", "live_pane": "w1:p733", "status": "in-progress"},
            u734: {"task": "frontend-web-v1-734", "live_pane": "w1:p734", "status": "in-progress"},
            u23: {"task": "frontend-look-monorepo-23", "live_pane": "w1:p23", "status": "in-progress"},
        }
        self.sec.owner = lambda repo, url, _oc=None: owners.get(url, {"task": "", "live_pane": None, "status": ""})
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="旧单")
        self.now += 31 * 60
        patrol_txt = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_txt)
        self.assertIn("#733", patrol_txt)
        self.assertNotIn("#734", patrol_txt)
        self.assertNotIn("look-monorepo#23", patrol_txt)
        # 显式查子单状态时，如实返回「统一在父单 frontend/web-v1#733 验收」
        line734 = self.sec.task_line(u734, self.state["secretary"]["issues"][u734])
        self.assertIn("统一在父单 frontend/web-v1#733 验收", line734)

    def test_delivered_independent_subtask_working_pane_still_hides_and_error_pane_never_asks_standalone_merge(self) -> None:
        """回归 #38（11:01 巡检竞态）：刚交卷进待上线但窗格仍在 working 收尾的 independent 子单绝不误进等你处理；仅 blocked/error 报窗格故障且不附加独立合并催办。"""
        u35 = "https://git.example.com/frontend/web-v1/-/issues/35"
        u38 = "https://git.example.com/frontend/web-v1/-/issues/38"
        self.w.issues[35] = {"iid": 35, "title": "父单", "state": "opened", "labels": ["需求", "状态:开发中"], "notes": []}
        self.w.issues[38] = {
            "iid": 38, "title": "[父#35 · 子1] 前端降档", "state": "opened",
            "labels": ["子任务", "状态:待上线"], "notes": [],
        }
        pf = self.home / "repo/.hwf/tmp/frontend-web-v1-35/progress.json"
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({
            "issue": u35, "release_mode": "independent", "approved_by": f"{u35}#note_1",
            "steps": [
                {"id": 1, "title": "前端降档", "child": 38, "child_url": u38, "state": "running", "status": "待上线"},
                {"id": 2, "title": "后端小图", "project": "backend/media", "child": 3, "state": "running", "status": "待上线"},
            ],
        }), encoding="utf-8")
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                u35: {"project": "frontend/web-v1", "iid": 35, "repo": str(self.home / "repo")},
                u38: {"project": "frontend/web-v1", "iid": 38, "repo": str(self.home / "repo"),
                      "is_subtask": True, "parent_iid": 35, "parent_url": u35, "release_mode": "independent"},
            },
            "subtasks": {
                u38: {"parent_url": u35, "parent_iid": 35, "child_iid": 38, "status": "running", "release_mode": "independent"},
            },
        }), encoding="utf-8")
        self.sec.poll()
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="旧单")
        owners = {
            u35: {"task": "frontend-web-v1-35", "live_pane": "w1:p35", "status": "in-progress"},
            u38: {"task": "frontend-web-v1-38", "live_pane": "w1:p38", "status": "in-progress"},
        }
        self.sec.owner = lambda repo, url, _oc=None: owners.get(url, {"task": "", "live_pane": None, "status": ""})

        # 1. 子单刚贴「状态:待上线」但窗格仍在 working 收尾输出：必须照常隐藏归口父单，绝不误进「等你处理」
        self.w.agents = [
            {"pane_id": "w1:p35", "name": "delivery-scheduler-35", "agent_status": "done"},
            {"pane_id": "w1:p38", "name": "delivery-scheduler-38", "agent_status": "working"},
        ]
        self.sec.agent_status = lambda p: {"w1:p35": "done", "w1:p38": "working"}.get(p, "unknown")
        self.now += 31 * 60
        patrol_working = self.sec.patrol(force=True)
        self.assertIsNotNone(patrol_working)
        self.assertNotIn("等你处理", patrol_working)
        self.assertNotIn("验收后授权合并上线", patrol_working)
        self.assertNotIn("已待上线，但调度者没 @你", patrol_working)
        self.assertNotIn("[frontend/web-v1#38]", patrol_working)
        self.assertIn("等待子单（0/2 已完成，待上线：#38、backend/media#3）", patrol_working)

        # 2. 窗格真的进入 error：仍需告警窗格停住，但绝不误报独立子单「验收后授权合并上线」或「没 @你 请求授权合并」
        self.w.agents[1]["agent_status"] = "error"
        self.sec.agent_status = lambda p: {"w1:p35": "done", "w1:p38": "error"}.get(p, "unknown")
        st38_err = self.sec._task_status(u38, self.state["secretary"]["issues"][u38], act=False)
        self.assertIsNotNone(st38_err)
        self.assertFalse(st38_err.get("hide_in_patrol", False))
        self.assertTrue(any("报错停住" in a for a in st38_err["alerts"]), st38_err)
        self.assertFalse(any("授权合并" in a for a in st38_err["asks"] + st38_err["alerts"]), st38_err)

    def test_run_agent_turn_retries_transient_failures_and_logs_diagnostics(self) -> None:
        """回归 #733：秘书模型瞬时失败先记录诊断日志并自动重试，不直接甩「请回复重试」给用户。"""
        logs: list[str] = []
        self.b.log = logs.append
        calls = 0

        def flaky_run(cmd, **kw):
            nonlocal calls
            if cmd[0] in ("omp", "pi"):
                calls += 1
                if calls == 1:
                    raise subprocess.TimeoutExpired(cmd, 120)
                if calls == 2:
                    return subprocess.CompletedProcess(cmd, 1, "", "upstream 502 bad gateway")
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"type": "turn_end", "message": {"content": [{"type": "text", "text": '{"reply":"ok"}'}]}}), ""
                )
            return self.w(cmd, **kw)

        self.b.run = flaky_run
        rep = self.sec.run_agent_turn('{"current_message":"hi"}', system_prompt="sys")
        self.assertEqual(rep, '{"reply":"ok"}')
        self.assertEqual(calls, 3)
        self.assertIsNone(self.sec.intent_error)
        self.assertEqual(len(logs), 2)
        self.assertIn("attempt 1/3", logs[0])
        self.assertIn("timeout", logs[0])
        self.assertIn("attempt 2/3", logs[1])
        self.assertIn("502 bad gateway", logs[1])

    def test_check_idle_stalls_alerts_immediately_on_escalated_scheduler_recovery(self) -> None:
        """回归 #23 死机 2 小时：gitlab-inbox 记录调度者异常中断升级后，即使标签仍是待上线也立即推飞书告警。"""
        self.w.issues[7]["labels"] = ["需求", "状态:待上线"]
        self.w.agents = [{"pane_id": "w1:p1", "name": "delivery-scheduler-demo", "agent_status": "idle"}]
        self.w.agent_status = "idle"
        self.sec.owner = lambda repo, url, _oc=None: {"task": "frontend-web-v1-7", "live_pane": "w1:p1", "status": "in-progress"}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "scheduler_recoveries": {
                "w1:p1": {
                    "escalated_at": self.now - 10,
                    "reason": "终端报网络/连接中断（There was a network issue）；15 分钟内已自动续跑 2 次仍反复中断",
                }
            },
        }), encoding="utf-8")
        self.state["secretary"]["issues"][URL7]["repo"] = str(self.home / "repo")
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者异常中断", alerts[0])
        self.assertIn("There was a network issue", alerts[0])
        # 同一 escalated_at 不重复告警
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

    def test_nudge_dismisses_agy_overlay_and_rejects_not_started(self) -> None:
        overlay = "└ Models & Quota\n  ↑/↓ Scroll · esc Close\n  accept-edits · Gemini Neon · medium\n"
        normal = ">\n? for shortcuts   accept-edits · Gemini Neon · medium\n"
        self.w.pane_screens["w1:p1"] = overlay
        keys_sent: list[list[str]] = []
        started = [True]
        orig = self.w.__call__

        def run(cmd, **kw):
            if cmd[:2] == ["hc", "get"]:
                return ok({"address": cmd[-1], "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 3})
            if cmd[:2] == ["hc", "keys"]:
                keys_sent.append(list(cmd))
                self.w.pane_screens["w1:p1"] = normal
                return ok({"ok": True})
            if cmd[:2] == ["hc", "send"]:
                self.w.nudges.append((cmd[-2], cmd[-1]))
                return ok({"started": started[0], "status": "idle", "turn": 3})
            return orig(cmd, **kw)

        self.b.run = run
        iss = self.state["secretary"]["issues"][URL7]
        self.assertTrue(self.sec._nudge(iss, "w1:p1", self.now - 1800, self.now))
        self.assertEqual(len(keys_sent), 1)
        self.assertEqual(keys_sent[0][-1], "esc")
        self.assertEqual(iss.get("stall_nudged_at"), self.now)

        # started=false 时不得记已催办
        iss.pop("stall_nudged_at", None)
        started[0] = False
        self.assertFalse(self.sec._nudge(iss, "w1:p1", self.now - 1800, self.now + 60))
        self.assertNotIn("stall_nudged_at", iss)

    def test_forwarded_agent_notes_never_replay_after_issue_state_rebuild(self) -> None:
        """回归：单据状态重建/重开时，已转发的 Agent 评论绝不因 posted_notes 回退水位而重复推送飞书。"""
        # 用户从飞书发评论（记入 posted_notes），随后 Agent 连续回复 2 条并成功转发到飞书
        user_nid = self.w.next_note
        self.w.next_note += 1
        self.w.issues[7]["notes"].append({
            "id": user_nid, "body": "@pjhagent 暂停跟踪", "system": False,
            "author": {"username": "pengjh", "name": "彭嘉辉"},
        })
        self.state["posted_notes"].append(user_nid)
        self.w.agent_note(7, "@pengjh 收到，已暂停跟踪。\n<!-- hwf-kind:answer -->")
        self.w.agent_note(7, "@pengjh 好的，已结束调度。\n<!-- hwf-kind:answer -->")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 2)
        fwd_ids = list(self.state["secretary"]["forwarded_notes"])
        self.assertEqual(len(fwd_ids), 2)

        # 模拟单据记录被清空后重新进入跟踪（如意外丢状态或关单后重开）
        self.state["secretary"]["issues"].pop(URL7, None)
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 2)
        self.assertEqual(self.state["secretary"]["issues"][URL7]["last_note"], fwd_ids[-1])

        # 之后真正新增的 Agent 回复仍正常转发一次
        self.w.agent_note(7, "@pengjh 重开后的新回复。\n<!-- hwf-kind:answer -->")
        self.sec.poll()
        self.assertEqual(len(self.forwarded()), 3)
        self.assertIn("重开后的新回复", self.forwarded()[-1]["text"])

    def test_foreign_host_or_corrupt_inbox_file_preserves_tracked_issues_and_patrol_paused(self) -> None:
        """回归：gitlab-inbox.json 被异源测试覆盖或内容损坏时，不得误清在跟任务与暂停巡检名单。"""
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="旧单")
        self.assertIn(URL7, self.state["secretary"]["patrol_paused"])
        logs: list[str] = []
        self.b.log = logs.append

        # 1. 异源覆盖（例如某测试写入 git.example 的假单，而当前 bridge.host 是 git.example.com）
        foreign_url = "https://git.example/frontend/web-v1/-/issues/999"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {foreign_url: {"project": "frontend/web-v1", "iid": 999}},
            "watched_issues": {foreign_url: {"project": "frontend/web-v1", "iid": 999, "event_key": "todo:1", "title": "假单"}},
        }), encoding="utf-8")
        self.sec.poll()
        self.assertIn(URL7, self.state["secretary"]["issues"])
        self.assertIn(URL7, self.state["secretary"]["patrol_paused"])
        self.assertNotIn(foreign_url, self.state["secretary"]["issues"])
        self.assertTrue(any("foreign-host:git.example" in ln for ln in logs), logs)

        # 2. 文件损坏（非法 JSON）
        (self.home / "state/gitlab-inbox.json").write_text("{corrupt", encoding="utf-8")
        self.sec.poll()
        self.assertIn(URL7, self.state["secretary"]["issues"])
        self.assertIn(URL7, self.state["secretary"]["patrol_paused"])
        self.assertTrue(any("unreadable" in ln for ln in logs), logs)

        # 3. 恢复为合法空清单后，自动解除保护并按正常逻辑清理已退跟单据
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({"origins": {}}), encoding="utf-8")
        self.sec.poll()
        self.assertNotIn(URL7, self.state["secretary"]["issues"])
        self.assertNotIn(URL7, self.state["secretary"]["patrol_paused"])

    def test_untrack_command_permanently_drops_from_watch_and_survives_resume_all(self) -> None:
        """回归：/取消跟踪 彻底移出跟踪清单，不受「/恢复巡检 全部」复活，仅在新 GitLab 触发或显式发消息时恢复。"""
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {URL7: {
                "project": "frontend/web-v1", "iid": 7, "title": "旧单", "status": "active",
                "event_key": "todo:100", "updated_at": "2026-12-02T13:59:24Z",
            }},
        }), encoding="utf-8")
        self.sec.pause_patrol(URL7, project="frontend/web-v1", iid=7, title="旧单")
        self.b.handle(msg("om_untrack", "/取消跟踪 #7"))
        self.assertIn("已移出跟踪清单", self.w.replies[-1]["text"])
        self.assertNotIn(URL7, self.state["secretary"]["issues"])
        self.assertNotIn(URL7, self.state["secretary"]["patrol_paused"])
        self.assertIn(URL7, self.state["secretary"]["untracked"])
        mirror = json.loads((self.home / "state/untracked-issues.json").read_text(encoding="utf-8"))
        self.assertIn(URL7, mirror)

        # 后续轮询即使 gitlab-inbox.json 尚未清理旧 event_key，也不会重新纳管或推新评论
        self.w.agent_note(7, "@pengjh 退跟后的旧评论不应推送。\n<!-- hwf-kind:answer -->")
        self.sec.poll()
        self.assertNotIn(URL7, self.state["secretary"]["issues"])
        self.assertEqual(self.forwarded(), [])

        # 执行「/恢复巡检 全部」绝不会把已退跟任务拉回巡检
        self.b.handle(msg("om_res_all", "/恢复巡检 全部"))
        self.assertIn(URL7, self.state["secretary"]["untracked"])
        self.assertNotIn(URL7, self.state["secretary"]["issues"])

        # /取消跟踪 全部 必须被拒绝
        self.b.handle(msg("om_ut_all", "/取消跟踪 全部"))
        self.assertIn("不支持一次性移出全部任务", self.w.replies[-1]["text"])

        # 当 GitLab 出现全新 event_key 且更新时间晚于退跟时刻时，自动解除退跟并重新跟踪
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {URL7: {"project": "frontend/web-v1", "iid": 7, "repo": str(self.home / "repo")}},
            "watched_issues": {URL7: {
                "project": "frontend/web-v1", "iid": 7, "title": "旧单", "status": "active",
                "event_key": "todo:999", "updated_at": "2099-01-01T00:00:00Z",
            }},
        }), encoding="utf-8")
        self.sec.poll()
        self.assertNotIn(URL7, self.state["secretary"]["untracked"])
        self.assertIn(URL7, self.state["secretary"]["issues"])

    def test_boot_stall_alerts_on_escalated_recovery_via_launch_targets_for_unindexed_chat_issue(self) -> None:
        """回归 backend/asset#8：非 origins 对话模式单首轮报错熔断后，秘书通过 launch_targets + scheduler_recoveries 立刻推送告警。"""
        url8 = "https://git.example.com/frontend/web-v1/-/issues/8"
        repo = str(self.home / "repo")
        self.w.issues[8] = {
            "iid": 8, "title": "App出现cdn流量异常", "state": "opened",
            "labels": [], "author": {"username": "nmagent"},
        }
        self.w.owner = {"task": None, "pane": None, "live_pane": None, "scheduler": None, "status": None}
        self.state["secretary"]["issues"].pop(URL7, None)
        self.state["secretary"]["issues"][url8] = {
            "project": "frontend/web-v1", "iid": 8, "repo": repo, "title": "App出现cdn流量异常",
            "state": "opened", "labels": [], "note_stamp": ["2026-12-30T04:15:20Z", 2, "opened"],
            "last_agent_at": self.now,
        }
        launch_at = self.now
        esc_at = launch_at + 180
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {},
            "launched_at": {url8: launch_at},
            "launch_targets": {url8: {"pane_id": "t2zn", "scheduler": "delivery-scheduler-6764c2"}},
            "scheduler_recoveries": {
                "t2zn": {
                    "escalated_at": esc_at,
                    "reason": "终端报网络/连接中断（plan model not specified）；已自动发「继续」但终端仍停在原处",
                    "url": url8, "name": "delivery-scheduler-6764c2",
                }
            },
        }), encoding="utf-8")
        self.now = esc_at + 60
        alerts = self.sec.check_idle_stalls(force=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("调度者启动未开工", alerts[0])
        self.assertIn("plan model not specified", alerts[0])
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

    def test_reopened_issue_announces_with_reason_and_patrol_replaces_stale_wrapped_up_status(self) -> None:
        """已关闭任务被重开后，秘书立刻推送重开原因卡，巡检显示「已重新打开」而非旧「已收尾」，调度接手后自动复原。"""
        url131 = "https://git.example.com/frontend/web-v1/-/issues/131"
        repo = self.home / "repo"
        state_file = repo / ".hwf/tmp/frontend-web-v1-131/STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("- 当前阶段：已收尾：done（上轮上线关单）\n- 待用户事项：无\n", encoding="utf-8")
        old_mtime = self.now - 1800
        os.utime(state_file, (old_mtime, old_mtime))

        self.w.issues[131] = {
            "iid": 131, "title": "图片缩放清晰度不稳定", "state": "opened",
            "labels": ["需求", "状态:待开始"], "notes": [],
        }
        self.w.owner = {
            "task": "frontend-web-v1-131", "pane": None, "live_pane": None,
            "scheduler": "delivery-scheduler-old", "status": "done（MR !670 已合并上线）",
        }
        reopen_ts = self.now - 30
        excerpt = "提出人在飞书验收不通过，任务已重新打开，请继续修复。\n\n**不通过原因**\n> 缩放后图片仍偶尔模糊"
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                url131: {
                    "project": "frontend/web-v1", "iid": 131, "repo": str(repo),
                    "reopened_at": reopen_ts, "reopen_actor": "qa-bot", "reopen_excerpt": excerpt,
                },
            },
            "watched_issues": {
                url131: {
                    "url": url131, "project": "frontend/web-v1", "iid": 131,
                    "title": "图片缩放清晰度不稳定", "kind": "reopened", "actor": "qa-bot",
                    "event_key": f"reopened:{url131}:note:48152", "status": "active",
                    "note_url": f"{url131}#note_48152", "excerpt": excerpt,
                },
            },
        }), encoding="utf-8")

        # 1. poll 立刻推送「已重新打开」卡片（带验收不通过原因，且消息绑定 url131 方便直接回复）
        self.sec.poll()
        reopen_msgs = [s for s in self.w.sent if "已重新打开" in s["text"]]
        self.assertEqual(len(reopen_msgs), 1)
        self.assertIn("@qa-bot 重新打开了该任务", reopen_msgs[0]["text"])
        self.assertIn("缩放后图片仍偶尔模糊", reopen_msgs[0]["text"])
        self.assertIn(f"{url131}#note_48152", reopen_msgs[0]["text"])
        self.assertEqual(self.state["secretary"]["msgs"].get(f"om_s{len(self.w.sent)}"), url131)

        # 同一 event_key 不重复推送
        self.sec.poll()
        self.assertEqual(len([s for s in self.w.sent if "已重新打开" in s["text"]]), 1)

        # 2. 半小时巡检归入「等你处理」并显示「已重新打开，暂未拉起新调度者」，绝不再误报「已收尾」
        patrol_txt = self.sec.patrol(force=True)
        assert patrol_txt is not None
        self.assertIn("等你处理", patrol_txt)
        self.assertIn("图片缩放清晰度不稳定", patrol_txt)
        self.assertNotIn("已收尾", patrol_txt)
        st_row = self.sec._task_status(url131, self.state["secretary"]["issues"][url131])
        assert st_row is not None
        self.assertIn("已重新打开，暂未拉起新调度者", st_row["line"])
        self.assertNotIn("已收尾", st_row["line"])

        # 3. 用户回复并拉起调度后收件箱清掉 reopened_at，秘书同步清掉旧重开标记
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {url131: {"project": "frontend/web-v1", "iid": 131, "repo": str(repo)}},
            "watched_issues": {},
        }), encoding="utf-8")
        self.sec.poll()
        self.assertNotIn("reopened_at", self.state["secretary"]["issues"][url131])

    def test_feishu_self_reopen_without_external_comment_skips_duplicate_reopen_card(self) -> None:
        """用户刚在飞书通过秘书重开且无外部新评论时，不重复推一条「已重新打开」卡片。"""
        url132 = "https://git.example.com/frontend/web-v1/-/issues/132"
        self.w.issues[132] = {"iid": 132, "title": "自助重开单", "state": "opened", "labels": [], "notes": []}
        self.state["secretary"]["followed"][url132] = {
            "project": "frontend/web-v1", "iid": 132, "feishu_reopened_at": self.now - 10,
        }
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {url132: {"project": "frontend/web-v1", "iid": 132, "repo": str(self.home / "repo")}},
            "watched_issues": {
                url132: {
                    "url": url132, "project": "frontend/web-v1", "iid": 132,
                    "title": "自助重开单", "kind": "reopened", "actor": "pengjh",
                    "event_key": f"reopened:{url132}:ev:12", "status": "active",
                    "note_url": "", "excerpt": "",
                },
            },
        }), encoding="utf-8")
        self.sec.poll()
        self.assertEqual([s for s in self.w.sent if "已重新打开" in s["text"]], [])

    def test_patrol_stays_silent_when_no_active_tasks_even_without_paused_or_prior_digest(self) -> None:
        """无在跑需求时常规半小时巡检一律静默（含首次无 last_digest、任务清空及连续多轮），仅主动查询（force=True）展示空态。"""
        self.sec.state["issues"].clear()
        self.sec.state["patrol_paused"].clear()
        self.sec.state.pop("last_digest", None)
        sent_before = len(self.w.sent)

        # 1. 无 last_digest 且 0 任务、连续多轮每半小时巡检均保持静默
        for _ in range(3):
            self.now += 1800
            self.assertIsNone(self.sec.patrol())
        self.assertEqual(len(self.w.sent), sent_before)
        self.assertEqual(self.sec.state["last_digest"], "")
        self.assertEqual(self.sec.state["patrol_lines"], {})

        # 2. 主动查询（force=True）仍正常提示「现在没有在跑的需求。」
        forced = self.sec.patrol(force=True)
        assert forced is not None
        self.assertIn("现在没有在跑的需求。", forced)

        # 3. 之后新任务进入，下个半小时巡检立即恢复正常汇报
        self.sec.state["issues"][URL7] = {
            "project": "frontend/web-v1", "iid": 7, "title": "新需求",
            "repo": str(self.home / "repo"), "state": "opened", "last_agent_at": self.now,
        }
        self.now += 1800
        active_patrol = self.sec.patrol()
        assert active_patrol is not None
        self.assertIn("#7", active_patrol)

    def test_announce_watched_assigned_auto_analyze_delay_and_active_copy(self) -> None:
        """指派给本人的 standby 新单展示自动拉起只读分析倒计时文案；已直接 active 的指派单展示已自动接手文案。"""
        u_wait = "https://git.example.com/frontend/web-v1/-/issues/201"
        u_now = "https://git.example.com/frontend/web-v1/-/issues/202"
        self.w.issues[201] = {"iid": 201, "title": "等 3 分钟自动分析", "state": "opened", "labels": ["需求"], "notes": []}
        self.w.issues[202] = {"iid": 202, "title": "零延迟已自动接手", "state": "opened", "labels": ["需求"], "notes": []}
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {u_now: {"project": "frontend/web-v1", "iid": 202, "repo": str(self.home / "repo")}},
            "watched_issues": {
                u_wait: {
                    "url": u_wait, "project": "frontend/web-v1", "iid": 201, "title": "等 3 分钟自动分析",
                    "kind": "assigned_user", "actor": "nmagent", "event_key": "user-todo:201",
                    "status": "standby", "auto_analyze_delay_s": 180,
                },
                u_now: {
                    "url": u_now, "project": "frontend/web-v1", "iid": 202, "title": "零延迟已自动接手",
                    "kind": "assigned_user", "actor": "nmagent", "event_key": "user-todo:202",
                    "status": "active", "auto_analyze_delay_s": 0,
                },
            },
        }), encoding="utf-8")
        self.sec.poll()
        msg_wait = next(s["text"] for s in self.w.sent if "#201" in s["text"])
        msg_now = next(s["text"] for s in self.w.sent if "#202" in s["text"])
        self.assertIn("新登记待你处理", msg_wait)
        self.assertIn("约 3 分钟无人处理将自动拉起只读分析", msg_wait)
        self.assertIn("已自动接手只读分析", msg_now)
        self.assertNotIn("暂未拉起 Agent", msg_now)

    def test_patrol_and_stalls_do_not_alert_for_prerequisite_waiting_or_chat_mode_issues(self) -> None:
        """回归 agent-worker#7/#8：等待前置单未开工或纯只读对话模式不报「调度者已退出/空闲空转/超3小时」警告，进入交付后照常告警。"""
        u6 = "https://git.example.com/frontend/web-v1/-/issues/6"
        u7 = "https://git.example.com/frontend/web-v1/-/issues/70"
        u8 = "https://git.example.com/frontend/web-v1/-/issues/80"
        u9 = "https://git.example.com/frontend/web-v1/-/issues/90"
        repo = self.home / "repo"
        (repo / ".hwf/tmp/frontend-web-v1-70").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf/tmp/frontend-web-v1-80").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf/tmp/frontend-web-v1-90").mkdir(parents=True, exist_ok=True)
        (repo / ".hwf/tmp/frontend-web-v1-70/STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：对话只读分析完成，等待 #6 合入与用户 /go\n"
            "- 待用户事项：在前置单 #6 合入 main 后回复 /go 开工\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        (repo / ".hwf/tmp/frontend-web-v1-80/STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：对话模式：已完成只读代码分析，等待用户决定\n"
            "- 待用户事项：无\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        (repo / ".hwf/tmp/frontend-web-v1-90/STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：开发中\n"
            "- 待用户事项：无\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        self.w.issues[6] = {
            "iid": 6, "title": "[P0] 底座", "state": "opened", "labels": ["状态:开发中", "需求"],
            "description": "P0 底座", "notes": [],
        }
        self.w.issues[70] = {
            "iid": 70, "title": "[P1-A] 外部 MCP", "state": "opened", "labels": ["状态:待开始", "需求"],
            "description": f"- **前置依赖**：必须先完成并合入 `#6`（{u6.replace('/-/issues/', '/-/work_items/')}）。",
            "notes": [],
        }
        self.w.issues[80] = {
            "iid": 80, "title": "[P1-B] 内置插件", "state": "opened", "labels": ["状态:待开始", "需求"],
            "description": "- **前置依赖**：必须先完成 `#6`。",
            "notes": [],
        }
        self.w.issues[90] = {
            "iid": 90, "title": "普通交付单", "state": "opened", "labels": ["状态:开发中", "需求"],
            "description": "", "notes": [],
        }
        (self.home / "state/gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                u6: {"project": "frontend/web-v1", "iid": 6, "repo": str(repo), "mode": "deliver"},
                u9: {"project": "frontend/web-v1", "iid": 90, "repo": str(repo), "mode": "deliver"},
            },
            "followed": {u7: {"project": "frontend/web-v1", "iid": 70}, u8: {"project": "frontend/web-v1", "iid": 80}},
            "watched_issues": {},
        }), encoding="utf-8")
        old_ts = self.now - 15000
        self.sec.state["issues"] = {
            u6: {"project": "frontend/web-v1", "iid": 6, "repo": str(repo), "title": "[P0] 底座", "state": "opened", "last_agent_at": self.now},
            u7: {"project": "frontend/web-v1", "iid": 70, "repo": str(repo), "title": "[P1-A] 外部 MCP", "state": "opened", "last_agent_at": old_ts},
            u8: {"project": "frontend/web-v1", "iid": 80, "repo": str(repo), "title": "[P1-B] 内置插件", "state": "opened", "last_agent_at": old_ts},
            u9: {"project": "frontend/web-v1", "iid": 90, "repo": str(repo), "title": "普通交付单", "state": "opened", "last_agent_at": self.now},
        }
        owners = {
            u6: {"task": "frontend-web-v1-6", "scheduler": "delivery-scheduler-6", "status": "in-progress", "live_pane": "t6"},
            u7: {"task": "frontend-web-v1-70", "scheduler": "", "status": "in-progress", "live_pane": None},
            u8: {"task": "frontend-web-v1-80", "scheduler": "delivery-scheduler-80", "status": "chat（已答复待决定）", "live_pane": "t80"},
            u9: {"task": "frontend-web-v1-90", "scheduler": "", "status": "in-progress", "live_pane": None},
        }
        self.sec.owner = lambda r, u, _oc=None: owners.get(u, {})  # type: ignore[method-assign]
        self.sec.agent_status = lambda p: "working" if p == "t6" else "idle"  # type: ignore[method-assign]
        self.sec._asnap = lambda: [  # type: ignore[method-assign]
            {"pane_id": "t6", "name": "delivery-scheduler-6", "agent_status": "working"},
            {"pane_id": "t80", "name": "delivery-scheduler-80", "agent_status": "idle"},
        ]

        # 1. #6 打开时：#70（已退出）与 #80（空闲）均显示「等待前置 #6 完成（暂未开工）」，零警告
        pcache: dict[str, str] = {}
        st6 = self.sec._task_status(u6, self.sec.state["issues"][u6], _pc=pcache)
        st70 = self.sec._task_status(u7, self.sec.state["issues"][u7], _pc=pcache)
        st80 = self.sec._task_status(u8, self.sec.state["issues"][u8], _pc=pcache)
        st90 = self.sec._task_status(u9, self.sec.state["issues"][u9], _pc=pcache)
        assert st6 and st70 and st80 and st90
        self.assertEqual(st70["alerts"], [])
        self.assertIn("等待前置 #6 完成（暂未开工）", st70["line"])
        self.assertNotIn("调度者已退出", st70["line"])
        self.assertEqual(st80["alerts"], [])
        self.assertIn("等待前置 #6 完成（暂未开工）", st80["line"])
        self.assertNotIn("调度者空闲", st80["line"])
        # 真正交付中的 #90 调度者退出仍照常告警，防线不松动
        self.assertIn("调度者已退出，任务还没做完", st90["alerts"])
        # 5 分钟空转快检也不对 #80 误发空转告警
        self.assertEqual(self.sec.check_idle_stalls(force=True), [])

        # 2. #6 关闭后：#70（纯对话只读分析已退出）仍不误报「调度者已退出」，提示待 /go 开工
        self.w.issues[6]["state"] = "closed"
        pcache2: dict[str, str] = {}
        st70_after = self.sec._task_status(u7, self.sec.state["issues"][u7], _pc=pcache2)
        st80_after = self.sec._task_status(u8, self.sec.state["issues"][u8], _pc=pcache2)
        assert st70_after and st80_after
        self.assertEqual(st70_after["alerts"], [])
        self.assertIn("已只读分析，待你 /go 开工", st70_after["line"])
        self.assertEqual(st80_after["alerts"], [])
        self.assertIn("对话模式空闲（待你回复或 /go）", st80_after["line"])


if __name__ == "__main__":
    unittest.main()
