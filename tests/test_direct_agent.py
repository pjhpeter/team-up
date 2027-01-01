"""飞书秘书直连本机 Agent（direct_agent.py）单元测试与端到端集成测试。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HWF_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = HWF_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for p in (SCRIPTS_DIR, TESTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import direct_agent as DA
import herdr_runtime as HR
import role_config as RC
import test_feishu_bridge as TFB
import test_secretary as TS

FB, SEC, msg, ME = TFB.FB, TS.SEC, TFB.msg, TFB.ME


class FakeHerdr:
    """模拟 herdr_runtime 交互终端，不触发真实 hc / Herdr 进程。"""

    def __init__(self) -> None:
        self.seq = 0
        self.tab_seq = 0
        self.terminals: dict[str, dict] = {}
        self.screens: dict[str, str] = {}
        self.visible_screens: dict[str, str] = {}
        self.sent: list[tuple[str, str]] = []
        self.send_kwargs: list[dict] = []
        self.keys: list[tuple[str, tuple]] = []
        self.closed: list[str] = []
        self.renamed_tabs: list[tuple[str, str, str, str]] = []
        self.send_errors: list[Exception] = []
        self.not_found_panes: set[str] = set()

    def new_tab_id(self) -> str:
        self.tab_seq += 1
        return f"tb-hwf-fake-{self.tab_seq}"

    def find_space_for_scheduler(self, _cwd: str) -> str:
        return "sp-default"

    def start_terminal(self, *, argv, cwd, name, labels=None, **_kw) -> dict:
        self.seq += 1
        pane = f"pn-direct-{self.seq}"
        self.terminals[pane] = {
            "address": pane,
            "name": name,
            "cwd": cwd,
            "argv": list(argv),
            "labels": dict(labels or {}),
            "state": "live",
            "agent_status": "idle",
            "turn": 0,
        }
        self.screens[pane] = ""
        self.visible_screens[pane] = ""
        return {"address": pane, "name": name}

    def rename_tab(self, tab_id: str, label: str, *, space_id: str = "", layout_terminal_id: str = "") -> None:
        self.renamed_tabs.append((tab_id, label, space_id, layout_terminal_id))

    def wait_until_ready(self, pane_id: str, **_kw) -> dict:
        return dict(self.terminals[pane_id])

    def send_text(self, pane_id: str, text: str, **kw) -> None:
        if self.send_errors:
            err = self.send_errors.pop(0)
            raise err
        self.sent.append((pane_id, text))
        self.send_kwargs.append(dict(kw))
        if pane_id in self.terminals:
            self.terminals[pane_id]["agent_status"] = "working"

    def get_terminal(self, pane_id: str, **_kw) -> dict:
        if pane_id in self.not_found_panes or pane_id not in self.terminals:
            raise HR.HerdrRuntimeError("terminal not found", kind="not_found", returncode=1)
        return dict(self.terminals[pane_id])

    def list_terminals(self, **_kw) -> list[dict]:
        return [dict(v, pane_id=k) for k, v in self.terminals.items() if k not in self.not_found_panes]

    def read_screen(self, pane_id: str, *, visible_only: bool = False, **_kw) -> str:
        if visible_only:
            return self.visible_screens.get(pane_id, self.screens.get(pane_id, ""))
        return self.screens.get(pane_id, "")

    def close_terminal(self, pane_id: str, **_kw) -> None:
        self.closed.append(pane_id)
        if pane_id in self.terminals:
            self.terminals[pane_id]["state"] = "finished"

    def hc_json(self, *args, **_kw):
        if args and args[0] == "keys":
            self.keys.append((args[2], args[3:]))
        return {}

    def persist_session_label(self, pane_id: str, sid: str) -> None:
        if pane_id in self.terminals:
            self.terminals[pane_id].setdefault("labels", {})["hwf.session"] = sid


class WorkspaceDiscoveryAndCommandTests(unittest.TestCase):
    def test_discover_and_resolve_workspaces_with_safety_filters(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-direct-ws-") as tmp:
            root = Path(tmp)
            home = root / "hwf"
            home.mkdir()
            code = root / "code"
            (code / "team-up").mkdir(parents=True)
            (code / "agent-worker").mkdir(parents=True)
            (code / "look-monorepo").mkdir(parents=True)
            (code / "web-v1").mkdir(parents=True)
            (code / "web-v2").mkdir(parents=True)
            (code / ".hidden").mkdir(parents=True)
            custom_repo = root / "extra" / "ops-kit"
            custom_repo.mkdir(parents=True)

            # gitlab-inbox.local.json 接入仓库
            (home / "gitlab-inbox.local.json").write_text(json.dumps({
                "projects": {
                    "frontend/web-v1": str(code / "web-v1"),
                    "ai/look-monorepo": str(code / "look-monorepo"),
                }
            }), encoding="utf-8")

            # feishu-bridge.local.json 显式配置（~/.hwf 允许修改配置，仍禁止 / 和 ~）
            bridge_cfg = {
                "workspace_roots": [str(code)],
                "workspaces": {
                    "ops": {"path": str(custom_repo), "aliases": ["运维工具"], "agent": "codex-fast"},
                    "bad-root": "/",
                    "bad-home": "~",
                },
            }
            ws = DA.discover_workspaces(home=home, bridge_cfg=bridge_cfg)
            names = [w["name"] for w in ws]
            self.assertIn("ops", names)
            self.assertIn("hwf", names)
            self.assertIn("team-up", names)
            self.assertIn("agent-worker", names)
            self.assertIn("look-monorepo", names)
            self.assertIn("web-v1", names)
            self.assertNotIn(".hidden", names)
            self.assertNotIn("bad-root", names)
            self.assertNotIn("bad-home", names)

            # ~/.hwf 可通过 hwf / .hwf / ~/.hwf 直接定位
            for alias in ("hwf", ".hwf", "~/.hwf"):
                hwf_hit, hwf_err = DA.resolve_workspace(alias, ws)
                self.assertIsNone(hwf_err)
                self.assertEqual(hwf_hit["path"], str(home.resolve()))

            # 1. 精确主名与别名
            hit, err = DA.resolve_workspace("ops", ws)
            self.assertIsNone(err)
            self.assertEqual(hit["default_agent"], "codex-fast")
            hit2, err2 = DA.resolve_workspace("运维工具", ws)
            self.assertIsNone(err2)
            self.assertEqual(hit2["name"], "ops")

            # 2. GitLab 项目路径与归一化匹配（忽略 - / _）
            hit3, err3 = DA.resolve_workspace("ai/look-monorepo", ws)
            self.assertIsNone(err3)
            self.assertEqual(hit3["name"], "look-monorepo")
            hit4, err4 = DA.resolve_workspace("agent_worker", ws)
            self.assertIsNone(err4)
            self.assertEqual(hit4["name"], "agent-worker")

            # 3. 唯一子串匹配（>= 3 字符）
            hit5, err5 = DA.resolve_workspace("monorepo", ws)
            self.assertIsNone(err5)
            self.assertEqual(hit5["name"], "look-monorepo")

            # 4. 歧义与未命中
            miss, amb_err = DA.resolve_workspace("web", ws)
            self.assertIsNone(miss)
            self.assertEqual(amb_err["error"], "ambiguous_workspace")
            self.assertIn("web-v1", amb_err["candidates"])
            self.assertIn("web-v2", amb_err["candidates"])

            miss2, nf_err = DA.resolve_workspace("nonexistent-repo", ws)
            self.assertIsNone(miss2)
            self.assertEqual(nf_err["error"], "workspace_not_found")

    def test_parse_direct_command_variants(self) -> None:
        self.assertIsNone(DA.parse_direct_command("帮我改个 bug"))
        self.assertEqual(DA.parse_direct_command("/agent"), {"action": "list"})
        self.assertEqual(DA.parse_direct_command("/direct 列表"), {"action": "list"})
        self.assertEqual(DA.parse_direct_command("/agent 查看 d1"), {"action": "inspect", "target": "d1"})
        self.assertEqual(DA.parse_direct_command("/agent 清空 d1"), {"action": "clear", "target": "d1"})
        self.assertEqual(DA.parse_direct_command("/agent clear"), {"action": "clear", "target": ""})
        self.assertEqual(DA.parse_direct_command("/agent d1 /clear"), {"action": "clear", "target": "d1"})
        self.assertEqual(DA.parse_direct_command("/agent 关闭 全部"), {"action": "close", "target": "全部"})
        self.assertEqual(
            DA.parse_direct_command("/agent look-monorepo 打一个 v1.2.3 tag"),
            {"action": "run", "workspace": "look-monorepo", "preset": "", "instruction": "打一个 v1.2.3 tag",
             "raw": "look-monorepo 打一个 v1.2.3 tag", "new_session": False},
        )
        self.assertEqual(
            DA.parse_direct_command("/agent @codex-fast team-up 按复盘优化一下脚本"),
            {"action": "run", "workspace": "team-up", "preset": "codex-fast", "instruction": "按复盘优化一下脚本",
             "raw": "team-up 按复盘优化一下脚本", "new_session": False},
        )
        self.assertEqual(
            DA.parse_direct_command("/agent 新开 @direct agent-worker 跑一遍单测"),
            {"action": "run", "workspace": "agent-worker", "preset": "direct", "instruction": "跑一遍单测",
             "raw": "agent-worker 跑一遍单测", "new_session": True},
        )
        self.assertEqual(
            DA.parse_direct_command("/agent d1 顺便推送到远端"),
            {"action": "send", "session_id": "d1", "instruction": "顺便推送到远端"},
        )
        self.assertEqual(
            DA.parse_direct_command("/agent 你好"),
            {"action": "run", "workspace": "你好", "preset": "", "instruction": "", "raw": "你好", "new_session": False},
        )
        self.assertEqual(DA.parse_direct_command("/agent d1")["action"], "usage")
        self.assertEqual(DA.parse_direct_command("/agent @direct")["action"], "usage")


class DirectAgentIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.w = TS.World()
        self.state: dict = {}
        self.now = datetime(2026, 12, 30, 14, 0, 0).timestamp()
        tmp = tempfile.TemporaryDirectory(prefix="hwf-direct-int-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "hwf"
        (self.home / "state").mkdir(parents=True)
        self.code = self.root / "code"
        for repo in ("team-up", "agent-worker", "look-monorepo"):
            (self.code / repo).mkdir(parents=True)

        (self.home / "roles.yaml").write_text(
            """
default_profile: scheduler
team:
  scheduler:
    tool: agy
    model: gemini-4-neon-medium
services:
  secretary:
    tool: pi
    model: test-sec
direct_agents:
  direct:
    tool: agy
    model: gemini-4-neon-medium
    thinking: medium
    yolo: true
    description: 默认直连 Agent
  codex-fast:
    tool: codex
    model: gpt-5.4-mini
    thinking: low
    yolo: true
    description: 轻量快修
""".strip() + "\n",
            encoding="utf-8",
        )
        RC.clear_cache()

        cfg = {
            "gitlab_host": "git.example.com",
            "default_project": "frontend/web-v1",
            "users": {ME: "pengjh"},
            "bot_open_id": TFB.BOT,
            "workspace_roots": [str(self.code)],
        }
        self.b = FB.Bridge(
            cfg, self.state, run=self.w, user_token="tok",
            now=lambda: self.now, upload=lambda p, f: "", media_dir=self.home / "media",
        )
        self.b.sleep = lambda _: None
        self.b._secretary = SEC.Secretary(self.b, home=self.home, memory_root=self.home / "no-memory")
        self.hr = FakeHerdr()
        self.dm = DA.DirectAgentManager(self.b, home=self.home, hr=self.hr)
        self.b._direct_agents = self.dm
        # 建立私聊秘书窗口
        self.b.handle(msg("om_init", "帮助"))

    def test_slash_command_launch_isolation_reuse_new_inspect_and_close(self) -> None:
        # 1. 群聊拒绝直连命令
        bot_mention = [{"id": TFB.BOT, "key": "@_user_1", "name": "机器人"}]
        self.b.handle(msg("om_grp", "@_user_1 /agent look-monorepo 打 tag", chat="oc_grp", chat_type="group", mentions=bot_mention))
        self.assertIn("仅支持在私聊秘书窗口", self.w.replies[-1]["text"])
        self.assertEqual(len(self.hr.terminals), 0)

        # 2. 私聊用 /agent 启动直连终端，验证完全不建 GitLab issue 且隔离 delivery-scheduler-* 命名
        writes_before = len(self.w.writes)
        self.b.handle(msg("om_run1", "/agent look-monorepo 帮我打 v1.2.3 tag 并推送"))
        self.assertEqual(len(self.w.writes), writes_before)
        self.assertIn("d1", self.w.replies[-1]["text"])
        self.assertIn("look-monorepo", self.w.replies[-1]["text"])
        self.assertEqual(len(self.hr.terminals), 1)
        pane1 = next(iter(self.hr.terminals))
        term1 = self.hr.terminals[pane1]
        self.assertFalse(term1["name"].startswith("delivery-scheduler-"))
        self.assertTrue(term1["name"].startswith("direct-"))
        self.assertEqual(term1["labels"]["hwf.role"], "direct")
        self.assertEqual(term1["labels"]["hwf.direct_session"], "d1")
        self.assertEqual(term1["cwd"], str((self.code / "look-monorepo").resolve()))
        self.assertIn("不走", self.hr.sent[-1][1])
        self.assertIn("打 v1.2.3 tag", self.hr.sent[-1][1])
        self.assertEqual(len(self.hr.renamed_tabs), 1)

        # 3. 完成后 poll() 提取回复并推回飞书，记录 message_id -> d1
        self.hr.terminals[pane1]["agent_status"] = "idle"
        self.hr.terminals[pane1]["turn"] = 1
        with patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = ("已打好 tag `v1.2.3` 并推送到 origin。", "session_file")
            mock_settle.return_value.resolve_session_id.return_value = "sess-abc-1"
            pushed = self.dm.poll(force=True)
        self.assertEqual(pushed, 1)
        self.assertIn("已打好 tag `v1.2.3`", self.w.sent[-1]["text"])
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")
        self.assertFalse(self.dm.sessions["d1"]["awaiting_reply"])
        push_mid = f"om_s{len(self.w.sent)}"
        self.assertEqual(self.dm.msg_map.get(push_mid), "d1")

        # 4. 同一工作区+同预设空闲时再次 /agent 自动复用 d1，不新开终端
        self.b.handle(msg("om_reuse", "/agent look-monorepo 顺便检查一下 git tag -l"))
        self.assertEqual(len(self.hr.terminals), 1)
        self.assertIn("已复用", self.w.replies[-1]["text"])
        self.assertEqual(self.hr.sent[-1][0], pane1)

        # 5. 使用 /agent 新开 @codex-fast 开第二个独立会话 d2
        self.b.handle(msg("om_new2", "/agent 新开 @codex-fast agent-worker 按复盘优化日志"))
        self.assertEqual(len(self.hr.terminals), 2)
        self.assertIn("d2", self.w.replies[-1]["text"])
        pane2 = self.dm.sessions["d2"]["pane_id"]
        self.assertEqual(self.hr.terminals[pane2]["argv"][0], "codex")

        # 6. 引用回复之前直连推回的消息 -> 直接续发给 d1，不触发秘书模型也不写 GitLab
        omp_before = len(self.w.omp_cmds)
        self.b.handle(msg("om_quote", "再帮我写一段 changelog", reply_to=push_mid))
        self.assertEqual(len(self.w.omp_cmds), omp_before)
        self.assertEqual(self.hr.sent[-1], (pane1, "再帮我写一段 changelog"))
        self.assertIn("已发送给直连会话 `d1`", self.w.replies[-1]["text"])

        # 7. 查看屏幕与列表
        self.hr.screens[pane1] = "line 1\ncreating changelog...\nDone."
        self.b.handle(msg("om_inspect", "/agent 查看 d1"))
        self.assertIn("creating changelog...", self.w.replies[-1]["text"])
        self.b.handle(msg("om_list", "/agent 列表"))
        self.assertIn("d1", self.w.replies[-1]["text"])
        self.assertIn("d2", self.w.replies[-1]["text"])

        # 8. 在 ~/.hwf 目录下直连修改配置：放行且带运行目录提示
        self.b.handle(msg("om_hwf", "/agent ~/.hwf 帮我改一下 roles.local.yaml"))
        self.assertIn("d3", self.w.replies[-1]["text"])
        self.assertIn("roles.local.yaml", self.hr.sent[-1][1])
        self.assertIn("本机私有配置", self.hr.sent[-1][1])
        pane3 = self.dm.sessions["d3"]["pane_id"]
        self.assertEqual(self.hr.terminals[pane3]["cwd"], str(self.home.resolve()))

        # 9. 关闭全部会话
        self.b.handle(msg("om_close_all", "/agent 关闭 全部"))
        self.assertEqual(set(self.hr.closed), {pane1, pane2, pane3})
        self.assertEqual(self.dm.active_sessions(), [])

    def test_poll_states_blocked_error_background_task_nudge_and_long_reply(self) -> None:
        res = self.dm.start_or_send(workspace="team-up", instruction="按复盘优化脚本", chat_id="oc_priv")
        self.assertTrue(res["ok"])
        pane = res["pane_id"]

        # 1. agy 后台命令运行中：不误判完成
        self.hr.terminals[pane]["agent_status"] = "idle"
        self.hr.visible_screens[pane] = "1 background task running · press ctrl+b to view"
        with patch.object(DA._AL, "detect_agy_background_task", return_value=True):
            self.assertEqual(self.dm.poll(force=True), 0)
        self.assertTrue(self.dm.sessions["d1"]["awaiting_reply"])
        self.assertTrue(self.dm.sessions["d1"]["seen_working"])

        # 2. blocked 状态推送终端屏幕等待用户确认，且同屏不重复刷
        self.hr.terminals[pane]["agent_status"] = "blocked"
        self.hr.visible_screens[pane] = "确认执行 git push --tags 吗？\n1. 是\n2. 否"
        self.assertEqual(self.dm.poll(force=True), 1)
        self.assertIn("等待你确认", self.w.sent[-1]["text"])
        self.assertIn("git push --tags", self.w.sent[-1]["text"])
        self.assertEqual(self.dm.poll(force=True), 0)

        # 3. 触发 Verification Required 时提醒验证
        self.hr.terminals[pane]["agent_status"] = "idle"
        self.hr.visible_screens[pane] = "Verification Required\nVerify your account\nhttps://example.com/verify"
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False):
            self.assertEqual(self.dm.poll(force=True), 1)
        self.assertIn("触发验证中断", self.w.sent[-1]["text"])

        # 4. 超长回复（> 3000 字符）落盘保存并截断回传飞书
        long_reply = "开头结论\n" + ("优化明细一行\n" * 600) + "结尾验证通过"
        self.hr.visible_screens[pane] = "Done"
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False), \
             patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = (long_reply, "session_file")
            mock_settle.return_value.resolve_session_id.return_value = ""
            self.assertEqual(self.dm.poll(force=True), 1)
        self.assertIn("完整内容已保存至", self.w.sent[-1]["text"])
        saved_files = list((self.home / "state" / "direct-replies").glob("d1-*.md"))
        self.assertEqual(len(saved_files), 1)
        self.assertEqual(saved_files[0].read_text(encoding="utf-8").strip(), long_reply.strip())

        # 5. 新发一轮遇到 agy 未提交草稿：超过 12s 自动补敲一次 Enter
        self.dm.send_to_session("d1", "继续跑测试")
        self.hr.terminals[pane]["agent_status"] = "idle"
        self.hr.visible_screens[pane] = "> 继续跑测试"
        self.now += 15
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False), \
             patch.object(DA._HR, "has_agy_unsubmitted_draft", return_value=True), \
             patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = (None, "")
            self.assertEqual(self.dm.poll(force=True), 0)
        self.assertEqual(self.hr.keys[-1], (pane, ("enter",)))

        # 6. 无法解析会话文件时，seen_working + 宽限期后退回读屏回传
        self.dm.sessions["d1"]["seen_working"] = True
        self.hr.screens[pane] = "All 42 tests passed."
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False), \
             patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = (None, "")
            self.assertEqual(self.dm.poll(force=True), 0)  # 第一次记录 idle_since
            self.now += 5
            self.assertEqual(self.dm.poll(force=True), 1)  # 过宽限期退回读屏
        self.assertIn("All 42 tests passed.", self.w.sent[-1]["text"])

        # 7. 终端意外消失时通知用户并标记关闭
        self.dm.send_to_session("d1", "再来一轮")
        self.hr.not_found_panes.add(pane)
        self.assertEqual(self.dm.poll(force=True), 1)
        self.assertIn("已意外退出", self.w.sent[-1]["text"])
        self.assertEqual(self.dm.sessions["d1"]["status"], "closed")

    def test_cold_start_not_started_retry_and_attachment_download(self) -> None:
        # 首次 send_text 触发 not_started 且终端仍 idle/turn=0 时自动重试一次
        self.hr.send_errors.append(HR.HerdrRuntimeError("cold start", kind="not_started"))
        dl_calls: list[str] = []

        def fake_download(mid, att, target_dir, timeout):
            dl_calls.append(att["key"])
            target_dir.mkdir(parents=True, exist_ok=True)
            p = target_dir / "err.png"
            p.write_bytes(b"png")
            return p

        self.b.download = fake_download
        self.b.handle(msg("om_att", "/agent team-up 看下这张报错图\n![Image](img_err_1)"))
        self.assertEqual(dl_calls, ["img_err_1"])
        self.assertEqual(len(self.hr.sent), 1)
        self.assertIn("err.png", self.hr.sent[0][1])
        self.assertIn("已附带 1 个本机文件", self.w.replies[-1]["text"])

    def test_secretary_agent_natural_language_tools_and_reply_binding(self) -> None:
        # 私聊自然语言 -> 秘书模型调用 run_direct_agent -> 返回真实会话 ID receipt 并绑定回复映射
        writes_before = len(self.w.writes)
        self.w.respond({
            "tool_calls": [{
                "name": "run_direct_agent",
                "args": {"workspace": "agent-worker", "instruction": "根据最近复盘优化 worker 重试策略"},
            }],
            "reply": "好的，已经帮你拉起 agent-worker。",
        })
        self.b.handle(msg("om_nl_run", "直接让 agent-worker 按最近周期复盘优化一下重试策略，不走流程"))
        self.assertEqual(len(self.w.writes), writes_before)
        # 检查送给模型的 payload 含 direct_workspaces 与 direct_presets
        payload = json.loads(self.w.omp_cmds[-1][-1])
        ws_names = [w["name"] for w in payload["direct_workspaces"]]
        self.assertIn("agent-worker", ws_names)
        self.assertIn("look-monorepo", ws_names)
        self.assertEqual([p["name"] for p in payload["direct_presets"]], ["direct", "codex-fast"])
        # 回执强制含真实会话 ID d1 并记录到 direct_msgs
        reply_rec = self.w.replies[-1]
        reply_mid = f"om_r{len(self.w.replies)}"
        self.assertIn("d1", reply_rec["text"])
        self.assertIn("agent-worker", reply_rec["text"])
        self.assertEqual(self.dm.msg_map.get(reply_mid), "d1")

        # 续聊直接引用秘书回执 -> 直达 d1 终端
        self.b.handle(msg("om_nl_follow", "顺便跑完单测发我结果", reply_to=reply_mid))
        self.assertEqual(self.hr.sent[-1][1], "顺便跑完单测发我结果")

        # 自然语言查屏 + 关闭
        self.hr.screens[self.dm.sessions["d1"]["pane_id"]] = "pytest: 12 passed"
        self.w.respond({
            "tool_calls": [{"name": "inspect_direct_session", "args": {"session_id": "d1"}}],
        })
        self.w.respond({"reply": "d1 刚跑完 pytest，12 个用例全通过。"})
        self.b.handle(msg("om_nl_chk", "看看 agent-worker 跑完没"))
        self.assertIn("12 个用例全通过", self.w.replies[-1]["text"])

        self.w.respond({
            "tool_calls": [{"name": "close_direct_session", "args": {"session_id": "d1"}}],
        })
        self.b.handle(msg("om_nl_cls", "把 agent-worker 那个直连窗口关掉吧"))
        self.assertEqual(self.dm.active_sessions(), [])
        self.assertIn("已关闭直连会话", self.w.replies[-1]["text"])

        # 群聊中即便模型误调用 run_direct_agent 也必须被 private_only 拒绝
        bot_mention = [{"id": TFB.BOT, "key": "@_user_1", "name": "机器人"}]
        self.w.respond({
            "tool_calls": [{"name": "run_direct_agent", "args": {"workspace": "team-up", "instruction": "改个注释"}}],
        })
        self.w.respond({"reply": "直连本机 Agent 仅限私聊使用。"})
        self.b.handle(msg("om_grp_nl", "@_user_1 直接改一下 team-up 注释", chat="oc_grp", chat_type="group", mentions=bot_mention))
        self.assertEqual(self.dm.active_sessions(), [])

    def test_idle_auto_close_after_two_hours_and_local_turn_reset(self) -> None:
        res = self.dm.start_or_send(workspace="team-up", instruction="检查脚本", chat_id="oc_priv")
        self.assertTrue(res["ok"])
        pane = res["pane_id"]
        # 完成首轮回复进入空闲
        self.hr.terminals[pane]["agent_status"] = "idle"
        self.hr.terminals[pane]["turn"] = 1
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False), \
             patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = ("检查完成，一切正常。", "session_file")
            mock_settle.return_value.resolve_session_id.return_value = ""
            self.assertEqual(self.dm.poll(force=True), 1)
        push_mid = f"om_s{len(self.w.sent)}"
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")

        # 1. 空闲 100 分钟（未满 2 小时）：不关闭
        self.now += 100 * 60
        self.dm.poll(force=True)
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")
        self.assertNotIn(pane, self.hr.closed)

        # 2. 用户在电脑端 Herdr 终端直接多聊了 1 轮（turn 1 -> 2）：自动重置 2 小时空闲计时
        self.hr.terminals[pane]["turn"] = 2
        self.dm.poll(force=True)
        self.now += 100 * 60
        self.dm.poll(force=True)
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")
        self.assertNotIn(pane, self.hr.closed)

        # 3. 再满 25 分钟（距上次活跃累计 125 分钟 >= 120 分钟）：自动关闭并清理
        self.now += 25 * 60
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False):
            self.dm.poll(force=True)
        self.assertIn(pane, self.hr.closed)
        self.assertEqual(self.dm.sessions["d1"]["status"], "closed")
        self.assertEqual(self.dm.sessions["d1"]["close_reason"], "idle_timeout")

        # 4. 之后再引用旧消息：明确告知因空闲超时已自动关闭
        self.b.handle(msg("om_after_ttl", "再看下日志", reply_to=push_mid))
        self.assertIn("因空闲超时已自动关闭", self.w.replies[-1]["text"])

        # 5. direct_idle_ttl_minutes 设为 0 可关闭自动回收
        self.b.cfg["direct_idle_ttl_minutes"] = 0
        res2 = self.dm.start_or_send(workspace="team-up", instruction="长驻检查", chat_id="oc_priv")
        pane2 = res2["pane_id"]
        self.hr.terminals[pane2]["agent_status"] = "idle"
        self.dm.sessions["d2"]["awaiting_reply"] = False
        self.dm.sessions["d2"]["status"] = "idle"
        self.now += 10 * 3600
        self.dm.poll(force=True)
        self.assertEqual(self.dm.sessions["d2"]["status"], "idle")
        self.assertNotIn(pane2, self.hr.closed)

    def test_clear_session_in_place_via_command_quote_and_natural_language(self) -> None:
        # 1. 拉起 agy 会话 d1 与 codex 会话 d2
        self.b.handle(msg("om_c_run1", "/agent team-up 先看一下日志"))
        mid_r1 = f"om_r{len(self.w.replies)}"
        pane1 = self.dm.sessions["d1"]["pane_id"]
        self.b.handle(msg("om_c_run2", "/agent 新开 @codex-fast agent-worker 检查一下配置"))
        pane2 = self.dm.sessions["d2"]["pane_id"]

        # 2. 运行中（working）拒绝清空，不强行打断
        self.hr.terminals[pane1]["agent_status"] = "working"
        self.b.handle(msg("om_c_busy", "/agent 清空 d1"))
        self.assertIn("运行中状态", self.w.replies[-1]["text"])

        # 3. 空闲后引用直连消息直接回复 /clear -> agy 发送 /clear，保留原终端和 d1
        self.hr.terminals[pane1]["agent_status"] = "idle"
        self.hr.terminals[pane1]["agent_session"] = {"value": "agy-s1"}
        self.dm.sessions["d1"]["awaiting_reply"] = False
        self.dm.sessions["d1"]["status"] = "idle"
        self.dm.sessions["d1"]["session_id"] = "agy-s1"
        self.hr.visible_screens[pane1] = "Antigravity CLI"
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False):
            self.b.handle(msg("om_c_q", "/clear", reply_to=mid_r1))
        self.assertEqual(self.hr.sent[-1], (pane1, "/clear"))
        self.assertIn("已清空直连会话 `d1`", self.w.replies[-1]["text"])
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")
        self.assertFalse(self.dm.sessions["d1"]["awaiting_reply"])
        self.assertEqual(self.dm.sessions["d1"]["last_prompt"], "")
        self.assertNotIn(pane1, self.hr.closed)
        clear_mid = f"om_r{len(self.w.replies)}"
        self.assertEqual(self.dm.msg_map.get(clear_mid), "d1")

        # 4. codex 会话通过自然语言 clear_direct_session 清空 -> 发送 /new
        self.hr.terminals[pane2]["agent_status"] = "idle"
        self.dm.sessions["d2"]["awaiting_reply"] = False
        self.dm.sessions["d2"]["status"] = "idle"
        self.w.respond({
            "tool_calls": [{"name": "clear_direct_session", "args": {"session_id": "d2"}}],
        })
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False):
            self.b.handle(msg("om_c_nl", "帮我清空 d2 的上下文"))
        self.assertEqual(self.hr.sent[-1], (pane2, "/new"))
        self.assertIn("已清空直连会话 `d2`", self.w.replies[-1]["text"])
        self.assertIn("`/new`", self.w.replies[-1]["text"])
        self.assertNotIn(pane2, self.hr.closed)

    def test_casual_chat_without_workspace_uses_default_root(self) -> None:
        # 1. `/agent 你好`：首词不是工作区名，直接在默认根目录（~/code）拉起直连 Agent 开聊
        self.b.handle(msg("om_hi", "/agent 你好"))
        self.assertIn("d1", self.w.replies[-1]["text"])
        self.assertEqual(len(self.hr.terminals), 1)
        pane1 = self.dm.sessions["d1"]["pane_id"]
        self.assertEqual(self.hr.terminals[pane1]["cwd"], str(self.code.resolve()))
        self.assertIn("你好", self.hr.sent[-1][1])

        # 2. `/agent 帮我看看 最近改了什么`（多词且首词不是工作区名）：整段作为消息发给默认目录会话
        self.hr.terminals[pane1]["agent_status"] = "idle"
        self.dm.sessions["d1"]["awaiting_reply"] = False
        self.dm.sessions["d1"]["status"] = "idle"
        self.b.handle(msg("om_chat2", "/agent 帮我看看 最近改了什么"))
        self.assertIn("已复用", self.w.replies[-1]["text"])
        self.assertEqual(self.hr.sent[-1], (pane1, "帮我看看 最近改了什么"))

        # 3. 首词确实命中工作区但没写内容（`/agent team-up`）：提示补充要发给 team-up 的内容
        self.b.handle(msg("om_only_ws", "/agent team-up"))
        self.assertIn("请补充要发给 `team-up` 的内容", self.w.replies[-1]["text"])

    def test_close_and_idle_reap_cascade_clean_ephemeral_discuss_peers(self) -> None:
        # 1. 手动关闭直连会话时，级联关闭名下 hwf.ephemeral=1 临时子窗格，但保留普通终端与其他会话临时窗格
        res1 = self.dm.start_or_send(workspace="team-up", instruction="讨论架构", chat_id="oc_priv")
        pane1 = res1["pane_id"]
        self.hr.terminals["pn-peer-1"] = {
            "address": "pn-peer-1",
            "name": "peer-discuss-a1",
            "parent": pane1,
            "labels": {"hwf.ephemeral": "1", "hwf.parent": pane1, "hwf.role": "discuss"},
            "state": "live",
            "agent_status": "idle",
        }
        self.hr.terminals["pn-normal-1"] = {
            "address": "pn-normal-1",
            "name": "normal-child",
            "parent": pane1,
            "labels": {"hwf.role": "dev"},
            "state": "live",
            "agent_status": "idle",
        }
        self.hr.terminals["pn-other-peer"] = {
            "address": "pn-other-peer",
            "name": "peer-other",
            "parent": "pn-other",
            "labels": {"hwf.ephemeral": "1", "hwf.parent": "pn-other"},
            "state": "live",
            "agent_status": "idle",
        }
        closed = self.dm.close_session(session_id="d1")
        self.assertTrue(closed["ok"])
        self.assertIn("pn-peer-1", self.hr.closed)
        self.assertIn(pane1, self.hr.closed)
        self.assertNotIn("pn-normal-1", self.hr.closed)
        self.assertNotIn("pn-other-peer", self.hr.closed)

        # 2. 空闲超时自动回收时，同样级联关闭其名下 hwf.ephemeral=1 临时子窗格
        res2 = self.dm.start_or_send(workspace="team-up", instruction="再讨论一次", chat_id="oc_priv")
        pane2 = res2["pane_id"]
        self.hr.terminals["pn-peer-2"] = {
            "address": "pn-peer-2",
            "name": "peer-discuss-b2",
            "parent": pane2,
            "labels": {"hwf.ephemeral": "1", "hwf.parent": pane2},
            "state": "live",
            "agent_status": "idle",
        }
        self.hr.terminals[pane2]["agent_status"] = "idle"
        self.dm.sessions["d2"]["awaiting_reply"] = False
        self.dm.sessions["d2"]["status"] = "idle"
        self.now += 7300
        self.dm.poll(force=True)
        self.assertEqual(self.dm.sessions["d2"]["status"], "closed")
        self.assertIn("pn-peer-2", self.hr.closed)
        self.assertIn(pane2, self.hr.closed)

    def test_help_command_quoting_direct_session_replies_help_without_sending_to_pane(self) -> None:
        self.b.handle(msg("om_h_d1", "/agent team-up 看一下状态"))
        direct_reply_id = f"om_r{len(self.w.replies)}"
        sent_before = len(self.hr.sent)
        self.b.handle(msg("om_h_q", "/help", reply_to=direct_reply_id))
        self.assertEqual(self.w.replies[-1]["text"], FB.HELP_TEXT)
        self.assertEqual(len(self.hr.sent), sent_before)

    def test_agy_approve_plan_artifact_false_blocked_and_user_reply_to_blocked_session(self) -> None:
        res = self.dm.start_or_send(workspace="agent-worker", instruction="生成单文件 HTML 方案页", chat_id="oc_priv")
        self.assertTrue(res["ok"])
        pane = res["pane_id"]

        artifact_idle_screen = (
            "  已生成单文件方案页并上传：\n"
            "  https://reports.example.com/r/demo/report.html\n"
            "                                           1 artifact · /artifact to review\n"
            "────────────────────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────────────────────\n"
            "? for shortcuts                         accept-edits · Gemini Neon · xhigh\n"
        )
        # 1) agy 产物落盘后上报 Approve plan 假阻塞：poll 应照常提取 Markdown 正文回传飞书，不误推等待确认裸屏
        self.hr.terminals[pane].update(
            agent="agy",
            agent_status="blocked",
            status={"app": "antigravity", "kind": "permission", "msg": "Approve plan", "state": "blocked"},
            turn=4,
        )
        self.hr.visible_screens[pane] = artifact_idle_screen
        self.hr.screens[pane] = artifact_idle_screen
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False), \
             patch.object(DA, "_settle") as mock_settle:
            mock_settle.return_value.read_reply.return_value = (
                "已生成 HTML：https://reports.example.com/r/demo/report.html", "session_file"
            )
            mock_settle.return_value.resolve_session_id.return_value = "sess-d6"
            pushed = self.dm.poll(force=True)
        self.assertEqual(pushed, 1)
        self.assertIn("已生成 HTML：https://reports.example.com/r/demo/report.html", self.w.sent[-1]["text"])
        self.assertNotIn("等待你确认", self.w.sent[-1]["text"])
        self.assertEqual(self.dm.sessions["d1"]["status"], "idle")
        self.assertFalse(self.dm.sessions["d1"]["awaiting_reply"])
        push_mid = f"om_s{len(self.w.sent)}"

        # 2) inspect_session 与复用判定均识别为 idle，不误报等待确认
        insp = self.dm.inspect_session(session_id="d1")
        self.assertEqual(insp["status"], "idle")
        self.assertEqual(insp["status_zh"], "空闲待命")

        # 3) 底层 hc 状态仍停在假 Approve plan blocked 时，用户引用续聊自动带 force=True + verify_started=True
        self.b.handle(msg("om_follow_fake_blk", "按推荐方案开改", reply_to=push_mid))
        self.assertEqual(self.hr.sent[-1], (pane, "按推荐方案开改"))
        self.assertTrue(self.hr.send_kwargs[-1].get("force"))
        self.assertTrue(self.hr.send_kwargs[-1].get("verify_started"))

        # 4) 底层仍停在假 Approve plan blocked 时，/agent 清空 d1 同样放行并带 force=True
        self.hr.terminals[pane]["agent_status"] = "blocked"
        self.dm.sessions["d1"]["awaiting_reply"] = False
        self.dm.sessions["d1"]["status"] = "idle"
        with patch.object(DA._AL, "detect_agy_background_task", return_value=False):
            clr = self.dm.clear_session(session_id="d1")
        self.assertTrue(clr["ok"])
        self.assertEqual(self.hr.sent[-1], (pane, "/clear"))
        self.assertTrue(self.hr.send_kwargs[-1].get("force"))

        # 5) 真实确认弹窗（无 ? for shortcuts / 无 /artifact 提示）：poll 仍推等待确认，用户回复后带 force=True 送入答复
        self.hr.terminals[pane].update(
            agent="agy",
            agent_status="blocked",
            status={"app": "antigravity", "kind": "permission", "msg": "Allow command", "state": "blocked"},
        )
        self.dm.sessions["d1"]["awaiting_reply"] = True
        self.hr.visible_screens[pane] = "确认执行危险命令？\n1. 允许\n2. 拒绝\n↑/↓ Select · esc Cancel"
        self.assertEqual(self.dm.poll(force=True), 1)
        self.assertIn("等待你确认", self.w.sent[-1]["text"])
        blk_mid = f"om_s{len(self.w.sent)}"
        self.b.handle(msg("om_reply_real_blk", "1", reply_to=blk_mid))
        self.assertEqual(self.hr.sent[-1], (pane, "1"))
        self.assertTrue(self.hr.send_kwargs[-1].get("force"))
        self.assertNotIn("verify_started", self.hr.send_kwargs[-1])

    def test_discuss_preset_renders_configurable_max_rounds(self) -> None:
        (self.home / "roles.yaml").write_text(
            """
default_profile: scheduler
team:
  scheduler:
    tool: agy
    model: gemini-4-neon-medium
  discuss:
    tool: codex
    model: gpt-6.3-astra
services:
  secretary:
    tool: pi
    model: test-sec
direct_agents:
  direct:
    tool: agy
    model: gemini-4-neon-medium
  discuss:
    tool: agy
    model: gemini-4-neon-xhigh
    max_rounds: 5
    prompt_prefix: "当前阶段汇报轮次上限为 {max_rounds} 轮。"
""".strip() + "\n",
            encoding="utf-8",
        )
        RC.clear_cache()

        r1 = self.dm.start_or_send(workspace="team-up", agent_name="discuss", instruction="讨论架构", chat_id="oc_priv")
        self.assertTrue(r1["ok"])
        self.assertIn("当前阶段汇报轮次上限为 5 轮。", self.hr.sent[-1][1])

        (self.home / "roles.local.yaml").write_text(
            """
direct_agents:
  discuss:
    max_rounds: 8
""".strip() + "\n",
            encoding="utf-8",
        )
        RC.clear_cache()

        r2 = self.dm.start_or_send(
            workspace="team-up", agent_name="discuss", instruction="新开深聊", new_session=True, chat_id="oc_priv",
        )
        self.assertTrue(r2["ok"])
        self.assertIn("当前阶段汇报轮次上限为 8 轮。", self.hr.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
