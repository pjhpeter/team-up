#!/usr/bin/env python3
"""member-ask.py 单元测试：验证同单隔离、3 次配额硬上限、嵌套反问防死锁、自动留痕 peer-chat 与升级信号检测。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Optional

HWF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = HWF_ROOT / "scripts"


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ASK = _load("hwf_member_ask_test", "member-ask.py")


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.now += sec


class FakeAskRunner(ASK.AskRunner):
    def __init__(
        self,
        *,
        agents: list[dict[str, Any]],
        registry: dict[str, Any],
        replies: dict[str, list[str]] | None = None,
        status_sequences: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__()
        self._agents = [dict(a) for a in agents]
        self._registry = dict(registry)
        self._replies = {k: list(v) for k, v in (replies or {}).items()}
        self._status_seq = {k: list(v) for k, v in (status_sequences or {}).items()}
        self.prompts: list[tuple[str, str]] = []
        self._screen_ver: dict[str, int] = {}

    def list_agents(self) -> list[dict[str, Any]]:
        return [dict(a) for a in self._agents]

    def read_registry(self) -> dict[str, Any]:
        return dict(self._registry)

    def get_agent(self, target: str) -> dict[str, Any]:
        base = next((dict(a) for a in self._agents if a.get("name") == target or a.get("pane_id") == target), {})
        seq = self._status_seq.get(target)
        if seq:
            st = seq.pop(0) if len(seq) > 1 else seq[0]
            base["agent_status"] = st
        return base

    def read_screen(self, target: str, lines: int = 200) -> str:
        ver = self._screen_ver.get(target, 0)
        return f"screen content v{ver}\nline2\nline3\nline4\nline5\nstatus"

    def screen_body(self, screen: str) -> str:
        return "\n".join(screen.splitlines()[:-1])

    def prompt(self, target: str, text: str) -> None:
        self.prompts.append((target, text))
        self._screen_ver[target] = self._screen_ver.get(target, 0) + 1

    def extract_reply(self, info: dict[str, Any], screen: str) -> tuple[Optional[str], str]:
        name = str(info.get("name") or "")
        q = self._replies.get(name)
        if q:
            text = q.pop(0) if len(q) > 1 else q[0]
            return text, f"/fake/session/{name}.jsonl"
        return None, "no session"


def _sample_team() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    agents = [
        {"pane_id": "w1:p0", "name": "delivery-scheduler-w1", "agent_status": "idle"},
        {"pane_id": "w1:p1", "name": "i484-dev-fe", "agent_status": "working"},
        {"pane_id": "w1:p2", "name": "i484-dev-be", "agent_status": "idle"},
        {"pane_id": "w1:p3", "name": "i484-arch", "agent_status": "idle"},
        # 另一个 issue（#485）的同名角色，绝不允许跨单访问
        {"pane_id": "w2:p1", "name": "i485-dev-be", "agent_status": "idle"},
    ]
    registry = {
        "w1:p1": {"scheduler": "delivery-scheduler-w1", "profile": "dev-fe", "issue": "#484"},
        "w1:p2": {"scheduler": "delivery-scheduler-w1", "profile": "dev-be", "issue": "#484"},
        "w1:p3": {"scheduler": "delivery-scheduler-w1", "profile": "arch", "issue": "#484"},
        "w2:p1": {"scheduler": "delivery-scheduler-w2", "profile": "dev-be", "issue": "#485"},
    }
    return agents, registry


class MemberAskPureLogicTests(unittest.TestCase):
    def test_detect_peer_escalation_positive_and_negative(self) -> None:
        neg = (
            "字段名是 `rateLimitCode`（int），见 `src/api/canvas.ts:42`。\n"
            "不涉及变更对外接口契约，没有业务分歧，未超出当前任务范围，无需升级调度者。\n"
        )
        esc, hits = ASK.detect_peer_escalation(neg)
        self.assertFalse(esc, f"不应误报：{hits}")

        for sample in (
            "需要升级调度者：后端尚未实现该字段，需改接口契约",
            "这个改法必须修改验收口径，我不能直接拍板",
            "这里存在业务分歧，请调度者拍板",
            "该能力已超出当前任务范围",
        ):
            esc2, hits2 = ASK.detect_peer_escalation(sample)
            self.assertTrue(esc2, f"应命中升级：{sample}")
            self.assertTrue(hits2)

    def test_resolve_strict_same_issue_isolation(self) -> None:
        agents, registry = _sample_team()

        # 正常按角色名解析同单 dev-be（不混淆 #485 的 i485-dev-be）
        caller, target, err, _, _ = ASK.resolve_caller_and_target(
            caller_pane="w1:p1", target_query="dev-be", agents=agents, registry=registry
        )
        self.assertEqual(err, "")
        assert caller is not None and target is not None
        self.assertEqual(caller["name"], "i484-dev-fe")
        self.assertEqual(target["name"], "i484-dev-be")

        # 明确点名跨单成员 i485-dev-be 必须被拦截
        _, _, err_cross, _, _ = ASK.resolve_caller_and_target(
            caller_pane="w1:p1", target_query="i485-dev-be", agents=agents, registry=registry
        )
        self.assertEqual(err_cross, "target_not_found")

        # 调度者本身不能调 member-ask
        _, _, err_sched, _, _ = ASK.resolve_caller_and_target(
            caller_pane="w1:p0", target_query="dev-be", agents=agents, registry=registry
        )
        self.assertEqual(err_sched, "scheduler_forbidden")

        # 成员不能点名调度者或自己
        _, _, err_to_sched, _, _ = ASK.resolve_caller_and_target(
            caller_pane="w1:p1", target_query="scheduler", agents=agents, registry=registry
        )
        self.assertEqual(err_to_sched, "target_scheduler_forbidden")
        _, _, err_self, _, _ = ASK.resolve_caller_and_target(
            caller_pane="w1:p1", target_query="i484-dev-fe", agents=agents, registry=registry
        )
        self.assertEqual(err_self, "self_ask_forbidden")


class MemberAskFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "hwf-state"
        self._old_state = os.environ.get("HWF_STATE_DIR")
        os.environ["HWF_STATE_DIR"] = str(self.state_dir)

        # 建立真实临时仓库与 INDEX.md 验证自动推导 peer-chat 落盘路径
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "-C", str(self.repo), "init", "-b", "main"], capture_output=True, check=True)
        index_file = self.repo / ".hwf/tmp/INDEX.md"
        index_file.parent.mkdir(parents=True)
        index_file.write_text(
            "| 时间 | 任务标识 | 输入 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| 2026-11-30 | `demo-484` | #484 | `delivery-scheduler-w1` | `in-progress` |\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        if self._old_state is None:
            os.environ.pop("HWF_STATE_DIR", None)
        else:
            os.environ["HWF_STATE_DIR"] = self._old_state
        self._tmp.cleanup()

    def test_happy_path_auto_logs_peer_chat_and_enforces_3_ask_limit(self) -> None:
        agents, registry = _sample_team()
        clock = FakeClock()
        runner = FakeAskRunner(
            agents=agents,
            registry=registry,
            replies={
                "i484-dev-be": ["错误码为 42901，见 api.py:18，无需升级调度者。"],
                "i484-dev-fe": ["前端按 42901 弹限流提示。"],
            },
            status_sequences={
                "i484-dev-be": ["idle", "working", "idle", "idle", "idle", "working", "idle", "idle"],
                "i484-dev-fe": ["idle", "working", "idle", "idle"],
            },
        )

        # 第 1 次：dev-fe -> dev-be（不传 --repo/--task，自动从 git + INDEX.md 推导）
        r1 = ASK.ask_peer(
            target_query="dev-be",
            question="限流时返回什么错误码？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(r1["exit_code"], ASK.EXIT_OK)
        self.assertEqual(r1["round"], 1)
        self.assertIn("42901", r1["reply"])
        expected_md = (self.repo / ".hwf/tmp/demo-484/peer-chat.md").resolve()
        self.assertEqual(Path(r1["chat_log"]).resolve(), expected_md)
        self.assertTrue(expected_md.is_file())
        self.assertIn("42901", expected_md.read_text(encoding="utf-8"))

        # 第 2 次：反向 dev-be -> dev-fe，共享同一对角色配额（dev-be<->dev-fe）
        # 将 w1:p1 改为 idle 以接收提问
        runner._agents[1]["agent_status"] = "idle"
        r2 = ASK.ask_peer(
            target_query="dev-fe",
            question="前端展示的字段名是不是 retryAfter？",
            caller_pane="w1:p2",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(r2["exit_code"], ASK.EXIT_OK)
        self.assertEqual(r2["round"], 2)

        # 第 3 次：dev-fe -> dev-be（用满 3/3）
        r3 = ASK.ask_peer(
            target_query="dev-be",
            question="retryAfter 单位是秒还是毫秒？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(r3["exit_code"], ASK.EXIT_OK)
        self.assertEqual(r3["round"], 3)

        # 第 4 次：超出上限 3 次，必须被拦截并要求升级调度者
        r4 = ASK.ask_peer(
            target_query="dev-be",
            question="再顺便确认一下第 4 个细节？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(r4["exit_code"], ASK.EXIT_ESCALATE)
        self.assertEqual(r4["status"], "pair_limit_exceeded")
        self.assertTrue(r4["escalate"])

        # 不同角色对（dev-fe -> arch）不受 dev-fe<->dev-be 配额影响
        runner._replies["i484-arch"] = ["沿用现有 DTO 结构即可。"]
        runner._status_seq["i484-arch"] = ["idle", "working", "idle", "idle"]
        r_arch = ASK.ask_peer(
            target_query="arch",
            question="DTO 字段需要拆子对象吗？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(r_arch["exit_code"], ASK.EXIT_OK)
        self.assertEqual(r_arch["round"], 1)

    def test_blocks_recursive_ask_to_prevent_deadlock_and_prunes_dead_pid(self) -> None:
        agents, registry = _sample_team()
        clock = FakeClock()
        stem = ASK.scope_file_stem("delivery-scheduler-w1", "#484")
        state_file = ASK.peer_ask_dir() / f"{stem}.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        # 模拟 i484-dev-fe 正在等 i484-dev-be 回答（活着的外层调用）
        state_file.write_text(
            json.dumps(
                {
                    "pairs": {"dev-be<->dev-fe": 1},
                    "inflight": [
                        {
                            "id": "outer-1",
                            "from": "i484-dev-fe",
                            "to": "i484-dev-be",
                            "pid": os.getpid(),
                            "started_at": clock(),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        runner = FakeAskRunner(agents=agents, registry=registry)
        # i484-dev-be 试图在回答期间反问 i484-arch → 必须立刻拦截防死锁
        res = ASK.ask_peer(
            target_query="arch",
            question="反问一下架构师？",
            caller_pane="w1:p2",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(res["exit_code"], ASK.EXIT_ESCALATE)
        self.assertEqual(res["status"], "recursive_ask_forbidden")
        self.assertEqual(runner.prompts, [])

        # 若该 inflight 所属进程已退出（假 PID 死掉），自动清理陈旧锁并正常放行
        runner._replies["i484-arch"] = ["已放行。"]
        runner._status_seq["i484-arch"] = ["idle", "working", "idle", "idle"]
        res2 = ASK.ask_peer(
            target_query="arch",
            question="现在再问一次",
            caller_pane="w1:p2",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
            pid_alive=lambda _pid: False,
        )
        self.assertEqual(res2["exit_code"], ASK.EXIT_OK)

    def test_reply_escalation_returns_exit_3_and_logs(self) -> None:
        agents, registry = _sample_team()
        clock = FakeClock()
        runner = FakeAskRunner(
            agents=agents,
            registry=registry,
            replies={"i484-dev-be": ["当前接口不返回该字段，需要变更对外接口契约。\n需要升级调度者"]},
            status_sequences={"i484-dev-be": ["idle", "working", "idle", "idle"]},
        )
        res = ASK.ask_peer(
            target_query="dev-be",
            question="能不能在列表接口新增 ownerEmail？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(res["exit_code"], ASK.EXIT_ESCALATE)
        self.assertEqual(res["status"], "escalated_by_reply")
        self.assertTrue(res["escalate"])
        jsonl = (self.repo / ".hwf/tmp/demo-484/peer-chat.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(jsonl), 1)
        self.assertTrue(json.loads(jsonl[0])["escalate"])

    def test_target_busy_does_not_consume_pair_quota(self) -> None:
        agents, registry = _sample_team()
        agents[2]["agent_status"] = "working"  # i484-dev-be 一直忙碌
        clock = FakeClock()
        runner = FakeAskRunner(agents=agents, registry=registry)
        res = ASK.ask_peer(
            target_query="dev-be",
            question="在吗？",
            caller_pane="w1:p1",
            cwd=str(self.repo),
            wait_idle_s=4,
            runner=runner,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(res["exit_code"], ASK.EXIT_BUSY)
        self.assertEqual(res["status"], "target_busy")
        self.assertEqual(res["round"], 0)
        self.assertEqual(runner.prompts, [])

    def test_rejects_oversized_question(self) -> None:
        res = ASK.ask_peer(target_query="dev-be", question="x" * (ASK.MAX_QUESTION_CHARS + 10), caller_pane="w1:p1")
        self.assertEqual(res["exit_code"], ASK.EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()
