"""聚焦验证 member-wait.py：成员断网、报错或屏幕长时间不动时，不再被当成「正在干活」一直等下去。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("member_wait", ROOT / "scripts/member-wait.py")
assert SPEC is not None and SPEC.loader is not None
MW = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MW
SPEC.loader.exec_module(MW)

TASK = "group-proj-47"
FOOTER = ["", "› Ask Codex", "  GPT · ~/wt", "  ← for agents"]


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class World:
    """回放 hc get / hc read；screens 按调用次序给屏幕，用完重复最后一屏。"""

    def __init__(self, statuses: list[str], screens: list[str]) -> None:
        self.statuses, self.screens = statuses, screens
        self.gets = self.reads = 0

    def get_terminal(self, _target: str, **_kw: object) -> dict[str, Any]:
        status = self.statuses[min(self.gets, len(self.statuses) - 1)]
        self.gets += 1
        return {"name": "i47-code-review", "pane_id": "w1:p9", "agent_status": status, "state": "live"}

    def read_screen(self, _target: str, **_kw: object) -> str:
        screen = self.screens[min(self.reads, len(self.screens) - 1)]
        self.reads += 1
        return "\n".join(screen.split("\n") + FOOTER)


_AGY_DIVIDER = "─" * 60
AGY_BACKGROUND_SCREEN = "\n".join([
    "● Ran 3 commands (+1 · pnpm type-check)",
    "",
    "  正在等待定向单测与 pnpm type-check 的后台校验完成，完成后输出正式评审结论。",
    "",
    _AGY_DIVIDER,
    ">",
    _AGY_DIVIDER,
    "  ● [19:03:04] pnpm type-check running",
    "  ● [19:02:39] pnpm test:vitest tests/scripts/checkGuard.vitest.... running",
    _AGY_DIVIDER,
    "? for shortcuts    accept-edits · Gemini 4 Neon · high · 2 task(s) · /tasks",
])
AGY_FINAL_SCREEN = "\n".join([
    "  常规评审通过",
    "  是否需要升级架构师（越界/违背决策/不可逆风险）：否",
    "",
    _AGY_DIVIDER,
    ">",
    _AGY_DIVIDER,
    "? for shortcuts    accept-edits · Gemini 4 Neon · high · /tasks",
])


class RawWorld(World):
    """屏幕原样返回，不追加 Codex 页脚，用于回放 agy 自带的输入框与任务托盘。"""

    def read_screen(self, _target: str, **_kw: object) -> str:
        screen = self.screens[min(self.reads, len(self.screens) - 1)]
        self.reads += 1
        return screen


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.realpath(tmp.name)
        patcher = patch.object(MW, "STATE_DIR", Path(tmp.name) / "state")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = Clock()

    def run_wait(self, world: World, repo: bool = True) -> tuple[int, str]:
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen):
            return MW.wait("i47-code-review", {"idle", "done", "blocked"}, self.repo if repo else None,
                           TASK if repo else None, self.clock, self.clock.sleep)

    def top(self) -> dict[str, str]:
        tr = MW.load_record()
        return tr.read_top(tr.state_path(self.repo, TASK).read_text(encoding="utf-8"))


class WaitTests(Case):
    def test_network_error_held_for_five_minutes_means_stuck_and_issue_says_so(self) -> None:
        # 2026-11-19 #484：评审断网后屏幕停在 Reconnecting，herdr 仍报 working，干等约 2 小时。
        world = World(["working"], ["• Reconnecting... waiting for network (2h 05m 43s • esc to interrupt)\n"
                                    "  └ Connection failed: error sending request"])
        code, text = self.run_wait(world)
        self.assertEqual(code, MW.EXIT_STUCK)
        self.assertIn("开新会话", text)
        self.assertLessEqual(self.clock.now - 1_000_000.0, MW.ERROR_GRACE_S + MW.POLL_S)
        self.assertTrue(self.top()["当前阶段"].startswith("⚠ i47-code-review 卡住"))

    def test_brief_disconnect_that_recovers_is_not_stuck(self) -> None:
        screens = ["Reconnecting... waiting for network"] * 4 + [f"• 读第 {n} 个文件" for n in range(40)]
        code, _ = self.run_wait(World(["working"], screens))
        self.assertEqual(code, MW.EXIT_TIMEOUT)

    def test_quiet_screen_for_fifteen_minutes_is_stuck_across_rewaits(self) -> None:
        # 续挂不能把「屏幕多久没变」清零，否则每 10 分钟重来一次，永远判不出卡住。
        world = World(["working"], ["• Working (31s • esc to interrupt)"])
        self.assertEqual(self.run_wait(world, repo=False)[0], MW.EXIT_TIMEOUT)
        code, text = self.run_wait(world, repo=False)
        self.assertEqual(code, MW.EXIT_STUCK)
        self.assertIn("分钟没有任何变化", text)

    def test_login_or_proxy_failure_needs_user(self) -> None:
        world = World(["working"], ["unexpected status 503 Service Unavailable: CC Switch local proxy failed"])
        code, text = self.run_wait(world)
        self.assertEqual(code, MW.EXIT_USER)
        self.assertIn("卡住需处理", text)
        self.assertNotIn("ntfy", text.lower())
        self.assertIn("503 Service Unavailable", self.top()["待用户事项"])

    def test_second_stall_within_an_hour_stops_retrying(self) -> None:
        stuck = ["Reconnecting... waiting for network"]
        self.assertEqual(self.run_wait(World(["working"], stuck))[0], MW.EXIT_STUCK)
        MW.state_file("w1:p9").unlink()
        self.clock.now += 1200
        self.assertEqual(self.run_wait(World(["working"], stuck))[0], MW.EXIT_USER)

    def test_reaching_target_state_returns_at_once(self) -> None:
        code, text = self.run_wait(World(["working", "done"], ["• 写结论", "常规评审通过"]))
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 done"))

    def test_agy_idle_with_running_background_task_keeps_waiting_until_tray_clears(self) -> None:
        # 2026-12-05 #583：评审启动后台校验后先交回合，agy 报 idle，过渡话被当成终稿收走，闭环两次误中断。
        world = RawWorld(["idle"], [AGY_BACKGROUND_SCREEN] * 3 + [AGY_FINAL_SCREEN])
        code, text = self.run_wait(world, repo=False)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 idle"))
        self.assertEqual(self.clock.now - 1_000_000.0, 3 * MW.POLL_S)

    def test_agy_background_task_still_running_after_ten_minutes_asks_to_rewait(self) -> None:
        code, text = self.run_wait(RawWorld(["idle"], [AGY_BACKGROUND_SCREEN]), repo=False)
        self.assertEqual(code, MW.EXIT_TIMEOUT)
        self.assertIn("后台命令仍在运行（pnpm type-check）", text)
        self.assertLessEqual(self.clock.now - 1_000_000.0, MW.MAX_WAIT_S + MW.POLL_S)

    def test_blocked_member_returns_at_once_even_with_background_task(self) -> None:
        code, text = self.run_wait(RawWorld(["blocked"], [AGY_BACKGROUND_SCREEN]), repo=False)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 blocked"))

    def test_changing_screen_waits_at_most_ten_minutes(self) -> None:
        code, _ = self.run_wait(World(["working"], [f"• 第 {n} 步" for n in range(100)]))
        self.assertEqual(code, MW.EXIT_TIMEOUT)
        self.assertLessEqual(self.clock.now - 1_000_000.0, MW.MAX_WAIT_S + MW.POLL_S)

    def test_reads_visible_source_while_working_to_avoid_agent_not_idle(self) -> None:
        seen_visible: list[bool] = []

        def fake_get(_target: str, **_kw: object) -> dict[str, Any]:
            st = "done" if seen_visible else "working"
            return {"name": "i494-dev-fe", "pane_id": "w18:pAJ", "agent_status": st, "state": "live"}

        def fake_read(_target: str, *, visible_only: bool = False, **_kw: object) -> str:
            seen_visible.append(visible_only)
            return "\n".join(["• Editing file.vue"] + FOOTER)

        with patch.object(MW.HR, "get_terminal", fake_get), patch.object(MW.HR, "read_screen", fake_read):
            code, text = MW.wait("i494-dev-fe", {"idle", "done", "blocked"}, None, None, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i494-dev-fe 已到 done"))
        # 干活时读一次；到达 done 时再读一次核对有无 agy 后台命令，两次都只读可见屏。
        self.assertEqual(seen_visible, [True, True])

    def test_missing_agent_cleans_state_and_returns_clean_error(self) -> None:
        calls = 0

        def fake_get(_target: str, **_kw: object) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"name": "i494-test", "pane_id": "w18:pB2", "agent_status": "working", "state": "live"}
            raise MW.HR.HerdrRuntimeError("not_found: i494-test", returncode=3)

        def fake_read(_target: str, **_kw: object) -> str:
            return "\n".join(["• Running browser"] + FOOTER)

        with patch.object(MW.HR, "get_terminal", fake_get), patch.object(MW.HR, "read_screen", fake_read):
            code, text = MW.wait("i494-test", {"idle", "done"}, None, None, self.clock, self.clock.sleep)
        self.assertEqual(code, MW.EXIT_ERROR)
        self.assertIn("已不存在", text)
        self.assertFalse(MW.state_file("w18:pB2").exists())

    def test_jev_detects_interactive_prompt_at_three_minutes_and_caches_per_digest(self) -> None:
        calls = 0

        class FakeWaitJev:
            def decide(self, **_: Any) -> Any:
                nonlocal calls
                calls += 1
                return MW.JC.JevResult.from_payload({
                    "model": "jev-1.14.0",
                    "answers": {
                        "stall_kind": {
                            "type": "choice",
                            "choice": "interactive_prompt",
                            "confidence": 0.90,
                            "probabilities": {
                                "normal_running": 0.03,
                                "interactive_prompt": 0.92,
                                "auth_or_quota": 0.03,
                                "network_drop": 0.02,
                            },
                        }
                    },
                })

        world = World(["working"], ["? Overwrite local config file? (y/N): "])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen):
            code, text = MW.wait(
                "i47-code-review", {"idle", "done"}, self.repo, TASK,
                self.clock, self.clock.sleep, jev=FakeWaitJev(),
            )
        self.assertEqual(code, MW.EXIT_USER)
        self.assertIn("交互确认", text)
        self.assertEqual(calls, 1)
        self.assertLessEqual(self.clock.now - 1_000_000.0, MW.JEV_QUIET_S + MW.POLL_S)

    def test_jev_network_drop_respects_five_minute_grace_without_duplicate_api_calls(self) -> None:
        calls = 0

        class FakeWaitJev:
            def decide(self, **_: Any) -> Any:
                nonlocal calls
                calls += 1
                return MW.JC.JevResult.from_payload({
                    "model": "jev-1.14.0",
                    "answers": {
                        "stall_kind": {
                            "type": "choice",
                            "choice": "network_drop",
                            "confidence": 0.88,
                            "probabilities": {
                                "normal_running": 0.04,
                                "interactive_prompt": 0.02,
                                "auth_or_quota": 0.04,
                                "network_drop": 0.90,
                            },
                        }
                    },
                })

        world = World(["working"], ["[transport] upstream socket closed unexpectedly, retrying #14"])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen):
            code, text = MW.wait(
                "i47-code-review", {"idle", "done"}, self.repo, TASK,
                self.clock, self.clock.sleep, jev=FakeWaitJev(),
            )
        self.assertEqual(code, MW.EXIT_STUCK)
        self.assertIn("断网或连接挂死", text)
        # 180s 查询一次并缓存到指纹文件，300s 宽限期满直接生效，不每 30s 重复调用 API。
        self.assertEqual(calls, 1)
        self.assertGreaterEqual(self.clock.now - 1_000_000.0, MW.ERROR_GRACE_S)
        self.assertLessEqual(self.clock.now - 1_000_000.0, MW.ERROR_GRACE_S + MW.POLL_S)

    def test_verification_required_auto_resumes_and_ignores_historical_banner(self) -> None:
        # 2026-12-14 #672：agy 遇 Google 403 Verification Required 停机，自动发「继续」恢复；
        # 恢复后旧报错仍留在可见屏上方，不能把历史报错再次当成当前中断。
        err_screen = "\n".join([
            "● Ran 3 commands (ego-browser nodejs <... ×3)",
            "",
            "⚠ Verification Required",
            "Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-16",
            "",
            _AGY_DIVIDER, ">", _AGY_DIVIDER,
            "? for shortcuts    accept-edits · Gemini 4 Hydrogen · high",
        ])
        resumed_screen = "\n".join([
            "⚠ Verification Required",
            "Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-16",
            _AGY_DIVIDER,
            "> 继续",
            "○ Thought for 12s (Resuming verification)",
            "● Ran 2 commands (ego-browser nodejs <...)",
            _AGY_DIVIDER, ">", _AGY_DIVIDER,
            "esc to cancel    accept-edits · Gemini 4 Hydrogen · high",
        ])
        sent: list[tuple[str, str]] = []
        world = RawWorld(["error", "working", "working", "done"], [err_screen, resumed_screen, resumed_screen, AGY_FINAL_SCREEN])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 done"))
        self.assertEqual(sent, [("w1:p9", MW.AUTO_RESUME_PROMPT)])

    def test_verification_required_under_idle_status_still_auto_resumes(self) -> None:
        err_screen = "\n".join([
            "⚠ Verification Required",
            "Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-55",
            _AGY_DIVIDER, ">", _AGY_DIVIDER,
            "? for shortcuts    accept-edits · Gemini 4 Hydrogen · high",
        ])
        sent: list[tuple[str, str]] = []
        world = RawWorld(["idle", "done"], [err_screen, AGY_FINAL_SCREEN])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 done"))
        self.assertEqual(sent, [("w1:p9", MW.AUTO_RESUME_PROMPT)])

    def test_verification_required_ineffective_resume_escalates_on_next_poll(self) -> None:
        err_screen = "\n".join([
            "⚠ Verification Required",
            "Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-99",
            _AGY_DIVIDER, ">", _AGY_DIVIDER,
            "? for shortcuts    accept-edits · Gemini 4 Hydrogen · high",
        ])
        sent: list[tuple[str, str]] = []
        world = RawWorld(["error"], [err_screen])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual(code, MW.EXIT_USER)
        self.assertIn("Verification Required", text)
        self.assertIn("仍停在原处", text)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.clock.now - 1_000_000.0, MW.POLL_S)
        self.assertIn("Verification Required", self.top()["待用户事项"])

    def test_verification_required_caps_auto_resumes_in_window_then_escalates(self) -> None:
        def make_err(step: int) -> str:
            return "\n".join([
                "⚠ Verification Required",
                f"Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-{step}",
                _AGY_DIVIDER, ">", _AGY_DIVIDER,
                "? for shortcuts    accept-edits · Gemini 4 Hydrogen · high",
            ])

        sent: list[tuple[str, str]] = []
        world = RawWorld(
            ["error", "working", "error", "working", "error"],
            [make_err(16), "• step 17\n" + _AGY_DIVIDER + "\n>\n" + _AGY_DIVIDER + "\nfooter",
             make_err(55), "• step 56\n" + _AGY_DIVIDER + "\n>\n" + _AGY_DIVIDER + "\nfooter",
             make_err(190)],
        )
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual(code, MW.EXIT_USER)
        self.assertIn("已自动续跑 2 次", text)
        self.assertEqual(len(sent), MW.AUTO_RESUME_MAX)
        self.assertIn("已自动续跑 2 次", self.top()["待用户事项"])

    def test_verification_required_window_resets_after_cooldown(self) -> None:
        def make_err(step: int) -> str:
            return "\n".join([
                "⚠ Verification Required",
                f"Error ID: 27672e74-171c-44e4-bc1b-864dbb74ee23-{step}",
                _AGY_DIVIDER, ">", _AGY_DIVIDER,
                "? for shortcuts    accept-edits · Gemini 4 Hydrogen · high",
            ])

        # 先在状态文件写入 2 次已过期的续跑记录，验证超过滑动窗口后自动清零放行。
        MW.remember("w1:p9", "old-digest", self.clock.now)
        rec = MW.read_json_dict(MW.state_file("w1:p9"))
        rec["auto_resumes"] = [self.clock.now - MW.AUTO_RESUME_WINDOW_S - 60, self.clock.now - MW.AUTO_RESUME_WINDOW_S - 10]
        MW.atomic_write_json(MW.state_file("w1:p9"), rec, compact=True)

        sent: list[tuple[str, str]] = []
        world = RawWorld(["error", "done"], [make_err(301), AGY_FINAL_SCREEN])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 done"))
        self.assertEqual(len(sent), 1)

    def test_error_status_with_hard_auth_failure_escalates_immediately_without_resume(self) -> None:
        sent: list[tuple[str, str]] = []
        world = World(["error"], ["HTTP 401 Unauthorized: token has expired, please re-login"])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual(code, MW.EXIT_USER)
        self.assertIn("401", text)
        self.assertEqual(sent, [])
        self.assertEqual(self.clock.now, 1_000_000.0)

    def test_generic_error_status_auto_resumes_then_returns_stuck_if_unchanged(self) -> None:
        sent: list[tuple[str, str]] = []
        world = World(["error"], ["unexpected internal upstream error"])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen), \
             patch.object(MW.HR, "send_text", lambda pane, text, **_kw: sent.append((pane, text)) or {}):
            code, text = MW.wait("i672-test", {"idle", "done", "blocked"}, self.repo, TASK, self.clock, self.clock.sleep)
        self.assertEqual(code, MW.EXIT_STUCK)
        self.assertIn("error", text)
        self.assertEqual(len(sent), 1)

    def test_unknown_status_quiet_screen_triggers_stuck_fallback(self) -> None:
        world = World(["unknown"], ["• stalled output"])
        self.assertEqual(self.run_wait(world, repo=False)[0], MW.EXIT_TIMEOUT)
        code, text = self.run_wait(world, repo=False)
        self.assertEqual(code, MW.EXIT_STUCK)
        self.assertIn("分钟没有任何变化", text)

    def test_explicit_until_error_returns_ok_immediately(self) -> None:
        world = World(["error"], ["⚠ Verification Required"])
        with patch.object(MW.HR, "get_terminal", world.get_terminal), \
             patch.object(MW.HR, "read_screen", world.read_screen):
            code, text = MW.wait("i672-test", {"error"}, None, None, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i47-code-review 已到 error"))

    def test_agy_approve_plan_artifact_false_blocked_normalizes_to_idle(self) -> None:
        screen = (
            "  方案页已生成。\n"
            "                                1 artifact · /artifact to review\n"
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "? for shortcuts                 accept-edits · Gemini Neon · xhigh\n"
        )
        info = {
            "pane_id": "t36w",
            "name": "i136-dev",
            "state": "live",
            "agent": "agy",
            "agent_status": "blocked",
            "status": {"app": "antigravity", "kind": "permission", "msg": "Approve plan", "state": "blocked"},
        }
        with patch.object(MW.HR, "get_terminal", return_value=info), \
             patch.object(MW.HR, "read_screen", return_value=screen):
            code, text = MW.wait("i136-dev", {"idle", "done", "blocked"}, None, None, self.clock, self.clock.sleep)
        self.assertEqual((code, text), (MW.EXIT_OK, "i136-dev 已到 idle"))


if __name__ == "__main__":
    unittest.main()
