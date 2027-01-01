#!/usr/bin/env python3
"""agy 调度者守卫（PreToolUse / Stop / install-hooks）与 reset-session.py agy 分支单元测试。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HWF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = HWF_ROOT / "scripts"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


GUARD = _load("hwf_agy_guard_test", "agy-scheduler-guard.py")
RESET = _load("hwf_reset_session_test", "reset-session.py")
START = _load("hwf_start_scheduler_test", "start-scheduler.py")


class AgyPreToolUseTests(unittest.TestCase):
    def test_blocks_ask_question_and_subagents(self) -> None:
        self.assertIsNotNone(GUARD.pre_tool_violation("ask_question", {"question": "选哪个？"}))
        for tool in ("invoke_subagent", "define_subagent", "browser_subagent", "manage_subagents", "run_workflow"):
            self.assertIsNotNone(GUARD.pre_tool_violation(tool, {}), f"{tool} should be denied")

    def test_blocks_record_guard_shell_and_file_violations(self) -> None:
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "echo x >> .hwf/tmp/INDEX.md"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "glab issue note 42 -m hi"}))
        self.assertIsNotNone(
            GUARD.pre_tool_violation("run_command", {"CommandLine": "glab api projects/1/issues/2/notes -X POST -f body=hi"})
        )
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "herdr agent wait my-dev"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "hc wait my-dev"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "hc send --wait my-dev hello"}))
        long_prompt = "herdr agent prompt my-dev " + ("x" * 2600)
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": long_prompt}))
        self.assertIsNotNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "hc send my-dev " + ("x" * 2600)}))
        self.assertIsNotNone(
            GUARD.pre_tool_violation("write_to_file", {"TargetFile": "/repo/.hwf/tmp/INDEX.md"})
        )
        # agy 真实工具参数键为大写 Path：无论是 INDEX.md 还是主仓/worktree 业务源码都必须拦截
        self.assertIsNotNone(
            GUARD.pre_tool_violation("write_file", {"Path": "/repo/.hwf/tmp/INDEX.md"})
        )
        worktree_vue = "/Users/pengjiahui/.herdr/worktrees/web-v1/frontend-web-v1-517-develop-int/src/views/CanvasV2View.vue"
        reason = GUARD.pre_tool_violation("edit_file", {"Path": worktree_vue, "Target": "a", "Replacement": "b"})
        self.assertIsNotNone(reason)
        self.assertIn("禁止直接修改业务代码", reason or "")
        self.assertIn("dev", reason or "")
        # 相对路径与路径穿越同样拦截
        self.assertIsNotNone(GUARD.pre_tool_violation("edit_file", {"Path": "src/views/CanvasV2View.vue"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("write_file", {"Path": "/repo/.hwf/tmp/../../src/app.ts"}))
        # 禁止把 git worktree add 目标指向 .hwf/tmp 或系统 /tmp（跨仓配合极易误删丢代码）
        for bad_cmd in (
            "git -C ~/code/backend worktree add /repo/.hwf/tmp/task-1/be-wt -b feat/x origin/main",
            "git worktree add -b feat/x ~/.hwf/tmp/be-wt origin/main",
            "git worktree add --detach .hwf/tmp/task-1/wt HEAD",
            "git -C /repo worktree add /tmp/repo-wt origin/main",
            "git worktree add /private/tmp/repo-wt -B fix/1 origin/main",
            "git worktree add -- $TMPDIR/repo-wt HEAD",
        ):
            wt_err = GUARD.pre_tool_violation("run_command", {"CommandLine": bad_cmd})
            self.assertIsNotNone(wt_err, f"should block unsafe worktree add: {bad_cmd}")
            self.assertIn("~/.herdr/worktrees/", wt_err or "")

    def test_allows_safe_commands_and_scripts(self) -> None:
        self.assertIsNone(
            GUARD.pre_tool_violation(
                "run_command",
                {"CommandLine": "git -C ~/code/backend worktree add ~/.herdr/worktrees/backend/task-1-be -b feat/x origin/main"},
            )
        )
        self.assertIsNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "git worktree list"}))
        self.assertIsNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "git worktree add --help"}))
        self.assertIsNone(
            GUARD.pre_tool_violation(
                "run_command",
                {"CommandLine": "python3 ~/.hwf/scripts/task-record.py note --kind todo --body-file /tmp/a.md"},
            )
        )
        self.assertIsNone(
            GUARD.pre_tool_violation(
                "run_command",
                {"CommandLine": "python3 ~/.hwf/scripts/member-wait.py dev-1 --repo /repo --task #1"},
            )
        )
        self.assertIsNone(GUARD.pre_tool_violation("run_command", {"CommandLine": "glab issue view 42"}))
        self.assertIsNone(GUARD.pre_tool_violation("write_to_file", {"TargetFile": "/repo/.hwf/tmp/t1/dispatch-dev.md"}))
        self.assertIsNone(GUARD.pre_tool_violation("write_file", {"Path": "/repo/.hwf/tmp/t1/note.md"}))
        self.assertIsNone(GUARD.pre_tool_violation("write_file", {"Path": ".hwf/tmp/t1/dispatch-dev.md"}))
        self.assertIsNone(GUARD.pre_tool_violation("write_file", {"Path": "/tmp/hwf-draft.md"}))
        self.assertIsNone(GUARD.pre_tool_violation("edit_file", {"Path": "~/.agents/memory/team-up/MEMORY.md"}))
        self.assertIsNone(GUARD.pre_tool_violation("edit_file", {"Path": "~/.agents/team-memory/team-up/MEMORY.md"}))

    def test_non_scheduler_or_non_herdr_always_allowed(self) -> None:
        raw = json.dumps({"toolCall": {"name": "ask_question", "args": {}}})
        # 非 Herdr 环境毫秒放行
        self.assertEqual(GUARD.handle_pre_tool_use(raw, env={}), {"decision": "allow"})
        # Herdr 里非调度者（如 arch）放行
        with patch.object(GUARD, "_self_scheduler_name", return_value=""):
            self.assertEqual(
                GUARD.handle_pre_tool_use(raw, env={"HC_TERMINAL_ID": "t_arch"}),
                {"decision": "allow"},
            )
        # Herdr 里的 delivery-scheduler-* 被拦截
        with patch.object(GUARD, "_self_scheduler_name", return_value="delivery-scheduler-t_sched"):
            res = GUARD.handle_pre_tool_use(raw, env={"HC_TERMINAL_ID": "t_sched"})
            self.assertEqual(res["decision"], "deny")
            self.assertIn("交互提问框", res["reason"])


class AgyStopGuardTests(unittest.TestCase):
    def test_blocks_unwatched_active_member_when_fully_idle(self) -> None:
        agents = [
            {"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"},
            {"pane_id": "p-dev", "name": "demo-1-dev", "agent_status": "working"},
            {"pane_id": "p-other", "name": "other-dev", "agent_status": "working"},
        ]
        registry = {
            "p-dev": {"scheduler": "delivery-scheduler-w1", "profile": "dev"},
            "p-other": {"scheduler": "delivery-scheduler-other", "profile": "dev"},
        }
        reason, sig = GUARD.evaluate_stop(
            {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
            agents=agents,
            self_pane="p-sched",
            self_scheduler="delivery-scheduler-w1",
            registry=registry,
            repo_dir="",
        )
        self.assertIsNotNone(reason)
        self.assertIn("demo-1-dev", reason or "")
        self.assertNotIn("other-dev", reason or "")
        self.assertEqual(sig, "unwatched:demo-1-dev:working")

        # 若有后台等待任务（fullyIdle=False），允许结束本轮等待唤醒
        reason_bg, _ = GUARD.evaluate_stop(
            {"fullyIdle": False, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
            agents=agents,
            self_pane="p-sched",
            self_scheduler="delivery-scheduler-w1",
            registry=registry,
            repo_dir="",
        )
        self.assertIsNone(reason_bg)

    def test_blocks_when_owned_member_is_in_error_state(self) -> None:
        agents = [
            {"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"},
            {"pane_id": "p-test", "name": "i672-test", "agent_status": "error"},
        ]
        registry = {"p-test": {"scheduler": "delivery-scheduler-w1", "profile": "test"}}
        reason, sig = GUARD.evaluate_stop(
            {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
            agents=agents,
            self_pane="p-sched",
            self_scheduler="delivery-scheduler-w1",
            registry=registry,
            repo_dir="",
        )
        self.assertIsNotNone(reason)
        self.assertIn("i672-test（error）", reason)
        self.assertEqual(sig, "unwatched:i672-test:error")

    def test_blocks_silent_stall_when_in_progress_and_no_user_todo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".hwf/tmp/demo-42").mkdir(parents=True)
            (repo / ".hwf/tmp/INDEX.md").write_text(
                "| 时间 | 任务标识 | 输入 | 负责人 | 状态 |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| 2026-11-20 | `demo-42` | #42 | `delivery-scheduler-w1` | `in-progress` |\n",
                encoding="utf-8",
            )
            (repo / ".hwf/tmp/demo-42/STATE.md").write_text(
                "<!-- hwf-state-top -->\n"
                "- 当前阶段：开发中\n"
                "- 待用户事项：无\n"
                "- 下一动作：等开发完成后代码评审\n"
                "<!-- /hwf-state-top -->\n",
                encoding="utf-8",
            )
            reason, sig = GUARD.evaluate_stop(
                {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
                agents=[{"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"}],
                self_pane="p-sched",
                self_scheduler="delivery-scheduler-w1",
                registry={},
                repo_dir=str(repo),
            )
            self.assertIsNotNone(reason)
            self.assertEqual(sig, "stall:demo-42")

            # 带括号说明的「无（交付进行中）」同样视作无待用户事项，不可放行静默躺平
            (repo / ".hwf/tmp/demo-42/STATE.md").write_text(
                "<!-- hwf-state-top -->\n"
                "- 当前阶段：开发中\n"
                "- 待用户事项：无（交付进行中）\n"
                "- 下一动作：等开发完成后代码评审\n"
                "<!-- /hwf-state-top -->\n",
                encoding="utf-8",
            )
            reason_paren, sig_paren = GUARD.evaluate_stop(
                {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
                agents=[{"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"}],
                self_pane="p-sched",
                self_scheduler="delivery-scheduler-w1",
                registry={},
                repo_dir=str(repo),
            )
            self.assertIsNotNone(reason_paren)
            self.assertEqual(sig_paren, "stall:demo-42")

            # 更新为有待用户事项后允许停止
            (repo / ".hwf/tmp/demo-42/STATE.md").write_text(
                "<!-- hwf-state-top -->\n"
                "- 当前阶段：待用户确认验收清单\n"
                "- 待用户事项：确认验收清单后回复 /go\n"
                "<!-- /hwf-state-top -->\n",
                encoding="utf-8",
            )
            reason2, _ = GUARD.evaluate_stop(
                {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"},
                agents=[{"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"}],
                self_pane="p-sched",
                self_scheduler="delivery-scheduler-w1",
                registry={},
                repo_dir=str(repo),
            )
            self.assertIsNone(reason2)

    def test_chinese_active_status_catches_stall_and_exempts_parent_waiting_subtasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            state_dir = root / "state"
            (repo / ".hwf/tmp/demo-671").mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (repo / ".hwf/tmp/INDEX.md").write_text(
                "| 任务标识 | 输入原文 | 调度者 | 状态 |\n"
                "| --- | --- | --- | --- |\n"
                "| `demo-671` | #671 | `delivery-scheduler-w1` | 进行中 |\n",
                encoding="utf-8",
            )
            (repo / ".hwf/tmp/demo-671/STATE.md").write_text(
                "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 当前阶段：开发中（已登记 4 子单 shared 拆单计划，等待子单合回 release-671）\n"
                "- 待用户事项：无\n"
                "<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            agents = [{"pane_id": "p-sched", "name": "delivery-scheduler-w1", "agent_status": "working"}]
            payload = {"fullyIdle": True, "continuationActive": False, "terminationReason": "NO_TOOL_CALL"}

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
                # 1. 中文「进行中」且无拆单计划：同样拦下静默停止
                reason_cn, sig_cn = GUARD.evaluate_stop(
                    payload, agents=agents, self_pane="p-sched",
                    self_scheduler="delivery-scheduler-w1", registry={}, repo_dir=str(repo),
                )
                self.assertIsNotNone(reason_cn)
                self.assertEqual(sig_cn, "stall:demo-671")

                # 2. 有已批准且未完结的拆单计划：父单正常结束回合等子单，放行
                prog = repo / ".hwf/tmp/demo-671/progress.json"
                plan = {
                    "issue": "https://git.example.com/frontend/web-v1/-/issues/671",
                    "release_mode": "shared",
                    "approved_by": "https://git.example.com/frontend/web-v1/-/issues/671#note_1",
                    "steps": [
                        {"id": 1, "title": "子1", "state": "done", "child": 675},
                        {"id": 2, "title": "子2", "state": "running", "child": 680},
                    ],
                }
                prog.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                reason_wait, _ = GUARD.evaluate_stop(
                    payload, agents=agents, self_pane="p-sched",
                    self_scheduler="delivery-scheduler-w1", registry={}, repo_dir=str(repo),
                )
                self.assertIsNone(reason_wait)

                # 3. 子单编排熔断升级到父单后，恢复拦截，不能静默躺平
                (state_dir / "gitlab-inbox.json").write_text(json.dumps({
                    "split_step_failures": {
                        "https://git.example.com/frontend/web-v1/-/issues/671#2": {
                            "parent_url": "https://git.example.com/frontend/web-v1/-/issues/671",
                            "escalated_at": 1797240000.0,
                        }
                    }
                }), encoding="utf-8")
                reason_esc, sig_esc = GUARD.evaluate_stop(
                    payload, agents=agents, self_pane="p-sched",
                    self_scheduler="delivery-scheduler-w1", registry={}, repo_dir=str(repo),
                )
                self.assertIsNotNone(reason_esc)
                self.assertEqual(sig_esc, "stall:demo-671")

    def test_install_hooks_preserves_existing_groups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hooks_file = Path(tmp) / "hooks.json"
            hooks_file.write_text(
                json.dumps({"shared-memory": {"Stop": [{"type": "command", "command": "echo keep"}]}}),
                encoding="utf-8",
            )
            GUARD.install_hooks(hooks_file, script_path=Path("/opt/hwf/scripts/agy-scheduler-guard.py"))
            saved = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn("shared-memory", saved)
            self.assertIn("hwf-scheduler", saved)
            pre_group = saved["hwf-scheduler"]["PreToolUse"][0]
            self.assertIn("run_command", pre_group["matcher"])
            self.assertIn("ask_question", pre_group["matcher"])
            self.assertEqual(pre_group["hooks"][0]["type"], "command")
            self.assertIn("pre-tool-use", pre_group["hooks"][0]["command"])
            self.assertIn("stop", saved["hwf-scheduler"]["Stop"][0]["command"])


class ResetAndStartSchedulerAgyTests(unittest.TestCase):
    def test_reset_session_supports_agy_clear(self) -> None:
        fake_agent = {"agent": "agy", "agent_status": "done", "agent_session": None}
        with patch.object(RESET, "agent", return_value=fake_agent), \
             patch.object(RESET, "_agy_db_snapshot", side_effect=[{"old.db"}, {"old.db", "new.db"}]), \
             patch.object(RESET, "screen_text", return_value="Antigravity CLI 1.5.19"), \
             patch.object(RESET.HR, "persist_session_label"), \
             patch.object(RESET.HR, "send_text") as mock_send:
            out = RESET.reset("delivery-scheduler-w1")
        self.assertTrue(out.startswith("agy-cleared:"))
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][1], "/clear")

    def test_reset_session_supports_agy_clear_even_when_agent_session_reported(self) -> None:
        fake_agent = {
            "agent": "agy",
            "agent_status": "done",
            "agent_session": {
                "agent": "agy",
                "kind": "id",
                "source": "herdr:antigravity_cli",
                "value": "25072b86-8308-4066-90a4-911ba45240fb",
            },
        }
        with patch.object(RESET, "agent", return_value=fake_agent), \
             patch.object(RESET, "_agy_db_snapshot", side_effect=[{"old.db"}, {"old.db"}]), \
             patch.object(RESET, "screen_text", return_value="Antigravity CLI 1.5.22"), \
             patch.object(RESET.HR, "persist_session_label"), \
             patch.object(RESET.HR, "send_text") as mock_send:
            out = RESET.reset("delivery-scheduler-w18-ps0")
        self.assertTrue(out.startswith("agy-cleared:"))
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][1], "/clear")

    def test_reset_session_refuses_when_active_wait_or_cooldown_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            fake_agent = {
                "agent": "agy",
                "name": "delivery-scheduler-w18-pKQ",
                "pane_id": "w18:pKQ",
                "agent_status": "done",
                "agent_session": None,
            }
            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir), "HC_TERMINAL_ID": "w18:pKQ"}), \
                 patch.object(RESET, "agent", return_value=fake_agent), \
                 patch.object(RESET.HR, "send_text") as mock_send:
                # 1. 后台 member-wait 存活时拒绝 /clear
                with RESET.AL.ActiveWorkGuard(kind="member-wait", target="i520-code-review"):
                    with self.assertRaises(RuntimeError) as ctx:
                        RESET.reset("w18:pKQ")
                    self.assertIn("active member-wait", str(ctx.exception))
                # 2. 刚刚退出进入唤醒冷却期时仍拒绝 /clear
                with self.assertRaises(RuntimeError) as ctx2:
                    RESET.reset("w18:pKQ")
                self.assertIn("recent member-wait exit", str(ctx2.exception))
                mock_send.assert_not_called()

            # 3. 无活跃锁文件，但 agy 底部托盘仍在运行后台命令（如历史启动的 wait-pipeline.py）-> 仍拒绝 /clear
            tray_screen = (
                "──────────────────────────────────────────────────────────────────────────\n"
                ">\n"
                "──────────────────────────────────────────────────────────────────────────\n"
                "  ● [18:55:03] python3 ~/.hwf/scripts/wait-pipeline.py --repo /... running\n"
                "──────────────────────────────────────────────────────────────────────────\n"
                "? for shortcuts                      accept-edits · Gemini 4 Neon · medium\n"
            )
            state_dir_tray = Path(tmp) / "state-tray"
            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir_tray)}), \
                 patch.object(RESET, "agent", return_value=fake_agent), \
                 patch.object(RESET, "screen_text", return_value=tray_screen), \
                 patch.object(RESET.HR, "send_text") as mock_send_tray:
                with self.assertRaises(RuntimeError) as ctx3:
                    RESET.reset("w18:pKQ")
                self.assertIn("active agy background task", str(ctx3.exception))
                mock_send_tray.assert_not_called()

    def test_start_scheduler_injects_trusted_workspaces_for_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "my-repo"
            repo.mkdir()
            kind, args = START.resolve_scheduler_launch("", "", repo=str(repo), hwf_home=HWF_ROOT)
            self.assertEqual(kind, "agy")
            self.assertIn("--model", args)
            self.assertIn("gemini-4-neon-medium", args)
            self.assertNotIn("--mode", args)
            self.assertIn("--settings", args)
            payload = json.loads(args[args.index("--settings") + 1])
            self.assertIn(str(repo), payload["trustedWorkspaces"])
            self.assertEqual(payload["queuedMessages"], "send-immediately")

            kind_no_repo, args_no_repo = START.resolve_scheduler_launch("", "", repo=None, hwf_home=HWF_ROOT)
            self.assertEqual(kind_no_repo, "agy")
            self.assertIn("--settings", args_no_repo)
            payload_no_repo = json.loads(args_no_repo[args_no_repo.index("--settings") + 1])
            self.assertEqual(payload_no_repo, {"queuedMessages": "send-immediately"})

    def test_start_scheduler_claims_pane_and_releases_claim_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "my-repo"
            state_dir = Path(tmp) / "state"
            repo.mkdir()
            state_dir.mkdir()
            claims_file = state_dir / "scheduler-claims.json"

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-1"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t_sched1", "pane_id": "t_sched1", "name": "delivery-scheduler-x"}) as mock_start, \
                 patch.object(START.HR, "wait_until_ready", return_value={"pane_id": "t_sched1", "agent_status": "idle"}), \
                 patch.object(START.HR, "rename_tab") as mock_rename, \
                 patch.object(START.HR, "send_text") as mock_send:
                name = START.start(str(repo), "", "", "run task")
            self.assertTrue(name.startswith("delivery-scheduler-"))
            self.assertIn("t_sched1", json.loads(claims_file.read_text(encoding="utf-8")))
            self.assertEqual(mock_start.call_args.kwargs["terminal_env"]["AGENTS_MEMORY_QUIET"], "1")
            self.assertIn("PATH", mock_start.call_args.kwargs["terminal_env"])
            self.assertEqual(mock_rename.call_args.kwargs["space_id"], "sp-1")
            self.assertEqual(mock_rename.call_args.kwargs["layout_terminal_id"], "t_sched1")
            mock_send.assert_called_once()

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-2"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t_sched2", "pane_id": "t_sched2", "name": "delivery-scheduler-y"}), \
                 patch.object(START.HR, "rename_tab"), \
                 patch.object(START.HR, "wait_until_ready", side_effect=RuntimeError("boom")), \
                 patch.object(START.HR, "close_terminal") as mock_close:
                with self.assertRaises(RuntimeError):
                    START.start(str(repo), "", "", "run task")
            self.assertNotIn("t_sched2", json.loads(claims_file.read_text(encoding="utf-8")))
            mock_close.assert_called_once()
            self.assertEqual(mock_close.call_args[0][0], "t_sched2")

    def test_launch_team_up_returns_pane_id_for_created_and_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "my-repo"
            state_dir = Path(tmp) / "state"
            repo.mkdir()
            state_dir.mkdir()

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START.subprocess, "run", return_value=START.subprocess.CompletedProcess(["find-scheduler.py"], 0, "", "")), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-c"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t_new1", "pane_id": "t_new1"}), \
                 patch.object(START.HR, "wait_until_ready", return_value={"pane_id": "t_new1", "agent_status": "idle"}), \
                 patch.object(START.HR, "rename_tab"), \
                 patch.object(START.HR, "send_text"):
                created = START.launch_team_up(str(repo), "task-a")
            self.assertEqual(created["action"], "created")
            self.assertTrue(created["target"].startswith("delivery-scheduler-"))
            self.assertEqual(created["pane_id"], "t_new1")

            def fake_reuse_run(cmd, **_kw):
                if str(cmd[1]).endswith("find-scheduler.py"):
                    return START.subprocess.CompletedProcess(cmd, 0, "t_old1\n", "")
                return START.subprocess.CompletedProcess(cmd, 0, "sess-2\n", "")

            with patch.object(START.subprocess, "run", side_effect=fake_reuse_run), \
                 patch.object(START.HR, "send_text"):
                reused = START.launch_team_up(str(repo), "task-b")
            self.assertEqual(reused, {"action": "reused", "target": "t_old1", "pane_id": "t_old1", "session": "sess-2"})

    def test_start_scheduler_retries_in_same_pane_only_when_session_confirmed_unstarted(self) -> None:
        """回归 12-28 t2s7..t2sb 连续启动失败：确认未启动后在同窗格重试 1 次，已启动则不重发，仍失败再回收。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "my-repo"
            state_dir = Path(tmp) / "state"
            repo.mkdir()
            state_dir.mkdir()
            claims_file = state_dir / "scheduler-claims.json"

            # 1) 首次 not_started，回读确认仍 idle/turn=0 -> 同窗格重试 1 次成功，不重复开窗
            send_calls = {"n": 0}
            def send_once_fail_then_ok(tid, text):
                send_calls["n"] += 1
                if send_calls["n"] == 1:
                    raise START.HR.HerdrRuntimeError(
                        f"hc send to {tid} did not start session (status=idle, started=false)",
                        returncode=1, kind="not_started",
                    )
                return {"started": True, "status": "idle", "turn": 0}

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-r1"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t2s7", "pane_id": "t2s7"}) as mock_start, \
                 patch.object(START.HR, "rename_tab"), \
                 patch.object(START.HR, "wait_until_ready", return_value={"pane_id": "t2s7", "agent_status": "idle"}) as mock_wait, \
                 patch.object(START.HR, "get_terminal", return_value={"address": "t2s7", "state": "live", "agent_status": "idle", "turn": 0}), \
                 patch.object(START.HR, "send_text", side_effect=send_once_fail_then_ok), \
                 patch.object(START.HR, "close_terminal") as mock_close, \
                 patch.object(START, "SEND_RETRY_DELAY_S", 0.0):
                name = START.start(str(repo), "", "", "run task")
            self.assertTrue(name.startswith("delivery-scheduler-"))
            self.assertEqual(mock_start.call_count, 1)
            self.assertEqual(mock_wait.call_args.kwargs["ready_settle_s"], 6.0)
            self.assertEqual(send_calls["n"], 2)
            mock_close.assert_not_called()
            self.assertIn("t2s7", json.loads(claims_file.read_text(encoding="utf-8")))

            # 2) 首次 not_started 但回读已切 working -> 视为已启动，绝不重复发送
            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-r2"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t2s8", "pane_id": "t2s8"}), \
                 patch.object(START.HR, "rename_tab"), \
                 patch.object(START.HR, "wait_until_ready", return_value={"pane_id": "t2s8", "agent_status": "idle"}), \
                 patch.object(START.HR, "get_terminal", return_value={"address": "t2s8", "state": "live", "agent_status": "working", "turn": 0}), \
                 patch.object(
                     START.HR, "send_text",
                     side_effect=START.HR.HerdrRuntimeError("not started", returncode=1, kind="not_started"),
                 ) as mock_send2, \
                 patch.object(START.HR, "close_terminal") as mock_close2:
                START.start(str(repo), "", "", "run task 2")
            mock_send2.assert_called_once()
            mock_close2.assert_not_called()

            # 3) 重试仍 not_started -> 正常关闭窗格并释放 claim
            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}), \
                 patch.object(START, "resolve_scheduler_launch", return_value=("agy", ["--model", "m"])), \
                 patch.object(START.HR, "list_agents", return_value=[]), \
                 patch.object(START.HR, "find_space_for_scheduler", return_value="sp-1"), \
                 patch.object(START.HR, "new_tab_id", return_value="tab-r3"), \
                 patch.object(START.HR, "start_terminal", return_value={"address": "t2s9", "pane_id": "t2s9"}), \
                 patch.object(START.HR, "rename_tab"), \
                 patch.object(START.HR, "wait_until_ready", return_value={"pane_id": "t2s9", "agent_status": "idle"}), \
                 patch.object(START.HR, "get_terminal", return_value={"address": "t2s9", "state": "live", "agent_status": "idle", "turn": 0}), \
                 patch.object(
                     START.HR, "send_text",
                     side_effect=START.HR.HerdrRuntimeError("not started", returncode=1, kind="not_started"),
                 ) as mock_send3, \
                 patch.object(START.HR, "close_terminal") as mock_close3, \
                 patch.object(START, "SEND_RETRY_DELAY_S", 0.0):
                with self.assertRaises(START.HR.HerdrRuntimeError):
                    START.start(str(repo), "", "", "run task 3")
            self.assertEqual(mock_send3.call_count, 2)
            mock_close3.assert_called_once_with("t2s9")
            self.assertNotIn("t2s9", json.loads(claims_file.read_text(encoding="utf-8")))

    def test_pre_tool_allows_readonly_research_subagent_but_blocks_write_subagents(self) -> None:
        self.assertIsNone(GUARD.pre_tool_violation("invoke_subagent", {"TypeName": "research", "Prompt": "读代码"}))
        self.assertIsNone(GUARD.pre_tool_violation("invoke_subagent", {"typeName": "Research", "Prompt": "只读"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("invoke_subagent", {"TypeName": "self", "Prompt": "改代码"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("invoke_subagent", {"Prompt": "未指定类型"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("define_subagent", {"Name": "custom"}))
        self.assertIsNotNone(GUARD.pre_tool_violation("run_workflow", {"Script": "pass"}))


if __name__ == "__main__":
    unittest.main()
