#!/usr/bin/env python3
"""dev-review-loop.py 单元测试：覆盖结论/升级解析、真实临时 Git 仓库闭环、lint 自修、打回复审、超轮次与独立性兜底。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Callable, Sequence

HWF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = HWF_ROOT / "scripts"


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


LOOP = _load("hwf_dev_review_loop_test", "dev-review-loop.py")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")
    return res.stdout.strip()


def _init_temp_git_repo(root: Path) -> tuple[Path, Path, Path]:
    """创建真实临时主仓库 + worktree + dispatch 文件，避免 mock 掩盖真实 git 行为。"""
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    _git(repo, "branch", "release-484")

    wt = root / "wt-484"
    _git(repo, "worktree", "add", "-b", "feat-484", str(wt), "release-484")

    task_dir = repo / ".hwf/tmp/demo-484"
    task_dir.mkdir(parents=True)
    dispatch = task_dir / "dispatch-dev.md"
    dispatch.write_text("# 派活\n- 验收1：greet 返回包含 world\n", encoding="utf-8")
    return repo, wt, dispatch


class FakeLoopRunner(LOOP.LoopRunner):
    """可控测试替身：真实执行 git，仅模拟 Herdr 窗格、member-start/wait/settle 与 semantic-lint。"""

    def __init__(
        self,
        *,
        on_prompt: Callable[[str, str, int], None],
        lint_results: Sequence[tuple[int, dict[str, Any], str]] = ((0, {"status": "clean", "critical": [], "advisory": []}, ""),),
        wait_results: Sequence[tuple[int, str]] | None = None,
        settle_overrides: dict[int, tuple[int, str, str]] | None = None,
        member_start_override: Callable[[str, int], dict[str, Any]] | None = None,
        scheduler_name: str = "delivery-scheduler-w1-t1-p1",
    ) -> None:
        super().__init__()
        self.on_prompt = on_prompt
        self.lint_results = list(lint_results)
        self.wait_results = list(wait_results) if wait_results is not None else []
        self.settle_overrides = dict(settle_overrides or {})
        self.member_start_override = member_start_override
        self.scheduler_name = scheduler_name

        self.start_calls: list[dict[str, Any]] = []
        self.prompt_calls: list[tuple[str, str]] = []
        self.closed_panes: list[str] = []
        self.state_updates: list[tuple[str, str]] = []
        self.active_lock_seen = False

        self._turn_idx = 0
        self._lint_idx = 0
        self._wait_idx = 0
        self._pane_seq = 0
        self._reply_by_target: dict[str, str] = {}

    def set_next_reply(self, target: str, text: str) -> None:
        self._reply_by_target[target] = text

    def current_scheduler_name(self) -> str:
        return self.scheduler_name

    def member_start(
        self,
        profile: str,
        *,
        task_label: str,
        cwd: str,
        exclude: Sequence[str] = (),
        keep_session: bool = False,
    ) -> dict[str, Any]:
        # 验证运行中活跃闭环锁已落盘
        if list(LOOP.active_loops_dir().glob("*.json")):
            self.active_lock_seen = True
        self._pane_seq += 1
        self.start_calls.append(
            {"profile": profile, "task_label": task_label, "cwd": cwd, "exclude": list(exclude), "keep_session": keep_session}
        )
        if self.member_start_override is not None:
            return self.member_start_override(profile, self._pane_seq)
        return {
            "action": "kept" if keep_session else "created",
            "name": f"i484-{profile}" if self._pane_seq <= 2 else f"i484-{profile}-{self._pane_seq}",
            "pane_id": f"w1:p{self._pane_seq}",
            "tab_id": "w1:t1",
            "session": f"sess-{self._pane_seq}",
        }

    def agent_prompt(self, target: str, text: str) -> None:
        self._turn_idx += 1
        self.prompt_calls.append((target, text))
        self.on_prompt(target, text, self._turn_idx)

    def pane_close(self, pane_id: str) -> None:
        self.closed_panes.append(pane_id)

    def member_wait(self, target: str, *, repo: str, task: str) -> tuple[int, str]:
        if self._wait_idx < len(self.wait_results):
            res = self.wait_results[self._wait_idx]
            self._wait_idx += 1
            return res
        return 0, f"{target} 已到 idle"

    def member_settle(self, target: str, outfile: Path) -> tuple[int, str]:
        if self._turn_idx in self.settle_overrides:
            code, stdout, content = self.settle_overrides[self._turn_idx]
            outfile.parent.mkdir(parents=True, exist_ok=True)
            outfile.write_text(content, encoding="utf-8")
            return code, stdout
        content = self._reply_by_target.get(target, "已完成。\n")
        outfile.parent.mkdir(parents=True, exist_ok=True)
        outfile.write_text(content, encoding="utf-8")
        return 0, f"status: idle -> idle | screen stable: yes | finished: yes\nsaved: {outfile} (2 lines)\nformat: markdown\n"

    def semantic_lint(self, worktree: str, base: str) -> tuple[int, dict[str, Any], str]:
        idx = min(self._lint_idx, len(self.lint_results) - 1)
        self._lint_idx += 1
        return self.lint_results[idx]

    def state_set(self, repo: str, task: str, field_name: str, value: str) -> None:
        self.state_updates.append((field_name, value))


class ParseHelpersTests(unittest.TestCase):
    def test_parse_review_result_pass_and_arch_override(self) -> None:
        clean = "检查完毕，单测真实有效。\n\n常规评审通过\n是否需要升级架构师（越界/违背决策/不可逆风险）：否，局部改动无风险。\n"
        parsed = LOOP.parse_review_result(clean)
        self.assertEqual(parsed["verdict"], "pass")
        self.assertFalse(parsed["escalate"])

        # 即便结论行写了通过，只要标了需要升级架构师仍必须拦截升级
        escalated_pass = "常规评审通过\n是否需要升级架构师（越界/违背决策/不可逆风险）：**是**，涉及公共状态契约调整。\n"
        parsed2 = LOOP.parse_review_result(escalated_pass)
        self.assertEqual(parsed2["verdict"], "pass")
        self.assertTrue(parsed2["escalate"])
        self.assertTrue(parsed2["escalation_reasons"])

        # 前文提及旧结论，后文最终结论为通过，应取最后一条
        multi = "上一轮结论为：\n常规评审需修改\n\n本轮复核全部关闭，无需升级架构师。\n**常规评审通过**\n是否碰到关键决定 / 方案取舍 / 验收口径：否\n"
        parsed3 = LOOP.parse_review_result(multi)
        self.assertEqual(parsed3["verdict"], "pass")
        self.assertFalse(parsed3["escalate"])

    def test_parse_review_result_needs_fix_decision_and_unclear(self) -> None:
        fix = "发现单测 mock 了核心函数。\n常规评审需修改\n是否需要升级架构师：否\n"
        p1 = LOOP.parse_review_result(fix)
        self.assertEqual(p1["verdict"], "needs_fix")
        self.assertFalse(p1["escalate"])

        dec = "回改触及旧架构约定。\n常规评审需修改\n是否碰到关键决定 / 方案取舍 / 验收口径：是 + 需重定持久化语义\n"
        p2 = LOOP.parse_review_result(dec)
        self.assertTrue(p2["escalate"])

        clarify = "验收边界存在歧义。\n待澄清\n"
        p3 = LOOP.parse_review_result(clarify)
        self.assertEqual(p3["verdict"], "clarify")
        self.assertTrue(p3["escalate"])

        unclear = "看起来大体还行，有些小地方可以再看看。"
        p4 = LOOP.parse_review_result(unclear)
        self.assertEqual(p4["verdict"], "unclear")

    def test_parse_dev_escalation_respects_negation(self) -> None:
        self.assertEqual(LOOP.parse_dev_escalation("实现已完成，无需升级调度者。"), (False, ""))
        esc, reason = LOOP.parse_dev_escalation("查源码发现需改公共接口：\n需要升级调度者：改动超过 3 个文件且涉及跨端契约")
        self.assertTrue(esc)
        self.assertIn("超过 3 个文件", reason)

    def test_filter_dirty_status_lines(self) -> None:
        out = "?? .hwf/tmp/demo/STATE.md\n M src/app.py\n?? temp.log\n"
        self.assertEqual(LOOP.filter_dirty_status_lines(out), [" M src/app.py", "?? temp.log"])


class DevReviewLoopFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "hwf-state"
        self._old_state = os.environ.get("HWF_STATE_DIR")
        os.environ["HWF_STATE_DIR"] = str(self.state_dir)
        self.repo, self.wt, self.dispatch = _init_temp_git_repo(self.root)

    def tearDown(self) -> None:
        if self._old_state is None:
            os.environ.pop("HWF_STATE_DIR", None)
        else:
            os.environ["HWF_STATE_DIR"] = self._old_state
        self._tmp.cleanup()

    def _commit_change(self, filename: str, content: str, msg: str) -> str:
        (self.wt / filename).write_text(content, encoding="utf-8")
        _git(self.wt, "add", filename)
        _git(self.wt, "commit", "-m", msg)
        return _git(self.wt, "rev-parse", "HEAD")

    def test_happy_path_single_round_and_lock_cleanup(self) -> None:
        def on_prompt(target: str, _text: str, turn: int) -> None:
            if turn == 1:
                self._commit_change("app.py", "def greet():\n    return 'hello world'\n", "feat: greet world")
                runner.set_next_reply(target, "开发完成，单测通过。\n")
            else:
                runner.set_next_reply(target, "核对无误。\n常规评审通过\n是否需要升级架构师：否\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertEqual(res.outcome, "approved")
        self.assertEqual(res.review_rounds, 1)
        self.assertEqual(res.changed_files, ["app.py"])
        self.assertTrue(runner.active_lock_seen)
        # 退出后锁文件必须清理干净
        self.assertEqual(list(LOOP.active_loops_dir().glob("*.json")), [])
        # summary.json 与 latest.json 均完整落盘
        self.assertTrue((Path(res.run_dir) / "summary.json").is_file())
        self.assertTrue((self.repo / ".hwf/tmp/demo-484/loop-dev/latest.json").is_file())
        # 评审成员领取时排除了 dev 成员
        self.assertEqual(runner.start_calls[1]["profile"], "code-review")
        self.assertIn(res.dev_member, runner.start_calls[1]["exclude"])

    def test_auto_lint_fix_then_review_reject_then_round2_pass(self) -> None:
        def on_prompt(target: str, _text: str, turn: int) -> None:
            if turn == 1:
                # 首次开发提交带违规日志
                self._commit_change("app.py", "def greet():\n    print('中文日志')\n    return 'hello world'\n", "feat: first")
                runner.set_next_reply(target, "首次开发完成。\n")
            elif turn == 2:
                # semantic-lint 报红自动返修
                self._commit_change("app.py", "def greet():\n    return 'hello world'\n", "fix: english log")
                runner.set_next_reply(target, "已按 lint 修正并提交。\n")
            elif turn == 3:
                # 第 1 轮评审打回
                runner.set_next_reply(target, "缺边界单测。\n常规评审需修改\n是否需要升级架构师：否\n")
            elif turn == 4:
                # dev 按评审意见回改
                self._commit_change("test_app.py", "from app import greet\nassert 'world' in greet()\n", "test: add unit test")
                runner.set_next_reply(target, "已补真实单测并提交。\n")
            elif turn == 5:
                # 第 2 轮增量复审通过
                runner.set_next_reply(
                    target,
                    "增量修复全部关闭。\n常规评审通过\n是否需要升级架构师：否\n是否碰到关键决定 / 方案取舍 / 验收口径：否\n",
                )

        lint_seq = [
            (
                2,
                {
                    "status": "critical_failed",
                    "critical": [{"rule_id": "english_log", "title": "日志必须用英文", "fix_hint": "改为英文", "files": ["app.py"]}],
                    "advisory": [],
                },
                "",
            ),
            (0, {"status": "clean", "critical": [], "advisory": []}, ""),
            (0, {"status": "clean", "critical": [], "advisory": []}, ""),
        ]
        runner = FakeLoopRunner(on_prompt=on_prompt, lint_results=lint_seq)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
            stage_tag="fe",
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertEqual(res.lint_attempts, 3)
        self.assertEqual(res.review_rounds, 2)
        self.assertIn("loop-fe", res.run_dir)
        # 第 2 轮评审复用了评审会话（keep_session=True）
        review_starts = [c for c in runner.start_calls if c["profile"] == "code-review"]
        self.assertEqual(len(review_starts), 2)
        self.assertFalse(review_starts[0]["keep_session"])
        self.assertTrue(review_starts[1]["keep_session"])

    def test_escalates_when_max_review_rounds_reached(self) -> None:
        def on_prompt(target: str, _text: str, turn: int) -> None:
            if turn in (1, 3):
                self._commit_change("app.py", f"def greet():\n    return 'v{turn}'\n", f"feat: v{turn}")
                runner.set_next_reply(target, "已改完。\n")
            else:
                runner.set_next_reply(target, "核心逻辑仍有缺陷。\n常规评审需修改\n是否需要升级架构师：否\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
            max_review_rounds=2,
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_ESCALATE)
        self.assertEqual(res.reason, "max_review_rounds_reached")
        self.assertEqual(res.review_rounds, 2)

    def test_escalates_on_arch_flag_even_with_pass_verdict(self) -> None:
        def on_prompt(target: str, _text: str, turn: int) -> None:
            if turn == 1:
                self._commit_change("app.py", "def greet():\n    return 'hello world'\n", "feat: change")
                runner.set_next_reply(target, "开发完成。\n")
            else:
                runner.set_next_reply(
                    target,
                    "代码能跑但动了公共数据结构。\n常规评审通过\n是否需要升级架构师（越界/违背决策/不可逆风险）：是 + 需确认迁移回滚\n",
                )

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_ESCALATE)
        self.assertEqual(res.reason, "review_requested_arch_escalation")

    def test_escalates_immediately_when_dev_requests_escalation(self) -> None:
        def on_prompt(target: str, _text: str, _turn: int) -> None:
            runner.set_next_reply(target, "改动面超 3 个文件且涉及公共状态。\n需要升级调度者：超出局部简单单范围\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_ESCALATE)
        self.assertEqual(res.reason, "dev_escalated")
        self.assertEqual(res.review_rounds, 0)

    def test_dirty_worktree_nudges_dev_once_then_succeeds(self) -> None:
        def on_prompt(target: str, _text: str, turn: int) -> None:
            if turn == 1:
                # 忘了 git commit
                (self.wt / "app.py").write_text("def greet():\n    return 'hello world'\n", encoding="utf-8")
                runner.set_next_reply(target, "改好了。\n")
            elif turn == 2:
                # 收到自动提醒后补提交
                _git(self.wt, "add", "app.py")
                _git(self.wt, "commit", "-m", "feat: commit pending")
                runner.set_next_reply(target, "已补提交，工作树干净。\n")
            else:
                runner.set_next_reply(target, "常规评审通过\n是否需要升级架构师：否\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertEqual(len(runner.prompt_calls), 3)

    def test_empty_diff_escalates_without_review(self) -> None:
        def on_prompt(target: str, _text: str, _turn: int) -> None:
            runner.set_next_reply(target, "看完了但没改文件。\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_ESCALATE)
        self.assertEqual(res.reason, "empty_diff")
        self.assertEqual(res.review_rounds, 0)

    def test_independence_hard_guard_rejects_same_pane_reviewer(self) -> None:
        def on_prompt(target: str, _text: str, _turn: int) -> None:
            self._commit_change("app.py", "def greet():\n    return 'world'\n", "feat: x")
            runner.set_next_reply(target, "完成。\n")

        # 强行让 dev 和 code-review 返回同一个 pane_id，必须被硬门禁拦下
        runner = FakeLoopRunner(
            on_prompt=on_prompt,
            member_start_override=lambda profile, _seq: {
                "name": f"i484-{profile}",
                "pane_id": "w1:pSAME",
                "tab_id": "w1:t1",
            },
        )
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_ERROR)
        self.assertIn("独立性硬校验失败", res.next_action)

    def test_stuck_member_recovers_once_and_blocked_returns_need_user(self) -> None:
        # 场景 1：首次等待退出 4（断网卡死）→ 关闭旧窗格、重领新会话、重试通过
        def on_prompt_recover(target: str, _text: str, turn: int) -> None:
            if turn <= 2:
                if turn == 2:
                    self._commit_change("app.py", "def greet():\n    return 'recovered'\n", "feat: recovered")
                runner.set_next_reply(target, "恢复完成。\n")
            else:
                runner.set_next_reply(target, "常规评审通过\n是否需要升级架构师：否\n")

        runner = FakeLoopRunner(
            on_prompt=on_prompt_recover,
            wait_results=[(4, "断网重连超时"), (0, "已到 idle"), (0, "已到 idle")],
        )
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            dispatch_file=str(self.dispatch),
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertEqual(runner.closed_panes, ["w1:p1"])

        # 场景 2：等待退出 5（鉴权/额度问题）→ 立刻返回 EXIT_NEED_USER，且目录升为 run-002 不覆盖 run-001
        runner2 = FakeLoopRunner(
            on_prompt=lambda *_args: None,
            wait_results=[(5, "token expired，需人工重新登录")],
        )
        res2 = LOOP.run_loop(cfg, runner=runner2)
        self.assertEqual(res2.exit_code, LOOP.EXIT_NEED_USER)
        self.assertEqual(res2.outcome, "need_user")
        self.assertTrue(res2.run_dir.endswith("run-002"))
        self.assertTrue((self.repo / ".hwf/tmp/demo-484/loop-dev/run-001/summary.json").is_file())

    def test_skip_initial_dev_starts_directly_at_lint_and_review(self) -> None:
        self._commit_change("app.py", "def greet():\n    return 'pre-committed'\n", "feat: ready")

        def on_prompt(target: str, _text: str, _turn: int) -> None:
            runner.set_next_reply(target, "常规评审通过\n是否需要升级架构师：否\n")

        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="demo-484",
            worktree=str(self.wt),
            base="release-484",
            acceptance_file=str(self.dispatch),
            dev_member="i484-dev",
            skip_initial_dev=True,
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertEqual(len(runner.start_calls), 1)
        self.assertEqual(runner.start_calls[0]["profile"], "code-review")
        self.assertIn("i484-dev", runner.start_calls[0]["exclude"])

    def test_shared_subtask_approved_next_action_auto_and_explicit(self) -> None:
        self._commit_change("app.py", "def greet():\n    return 'subtask'\n", "feat: subtask")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "gitlab-inbox.json").write_text(json.dumps({
            "origins": {
                "https://git.example/frontend/web-v1/-/issues/542": {
                    "project": "frontend/web-v1",
                    "iid": 542,
                    "repo": str(self.repo),
                    "is_subtask": True,
                    "parent_iid": 530,
                    "parent_task": "frontend-web-v1-530",
                    "release_mode": "shared",
                }
            }
        }, ensure_ascii=False), encoding="utf-8")

        def on_prompt(target: str, _text: str, _turn: int) -> None:
            runner.set_next_reply(target, "常规评审通过\n是否需要升级架构师：否\n")

        # 1. auto 模式自动从 gitlab-inbox.json 识别为 shared 子单，不再误导合 develop + 派 test
        runner = FakeLoopRunner(on_prompt=on_prompt)
        cfg = LOOP.LoopConfig(
            repo=str(self.repo),
            task="frontend-web-v1-542",
            worktree=str(self.wt),
            base="release-484",
            acceptance_file=str(self.dispatch),
            dev_member="i542-dev",
            skip_initial_dev=True,
        )
        res = LOOP.run_loop(cfg, runner=runner)
        self.assertEqual(res.exit_code, LOOP.EXIT_OK)
        self.assertIn("release-530", res.next_action)
        self.assertIn("step-done", res.next_action)
        self.assertIn("免单独合 develop", res.next_action)

        # 2. 若父单 progress.json 显式开启 deploy_develop=True，则回到标准 develop+test 提示
        parent_prog = self.repo / ".hwf/tmp/frontend-web-v1-530/progress.json"
        parent_prog.parent.mkdir(parents=True, exist_ok=True)
        parent_prog.write_text(json.dumps({
            "release_mode": "shared",
            "steps": [{"child": 542, "deploy_develop": True}],
        }), encoding="utf-8")
        def on_prompt2(target: str, _text: str, _turn: int) -> None:
            runner2.set_next_reply(target, "常规评审通过\n是否需要升级架构师：否\n")

        runner2 = FakeLoopRunner(on_prompt=on_prompt2)
        res2 = LOOP.run_loop(cfg, runner=runner2)
        self.assertEqual(res2.exit_code, LOOP.EXIT_OK)
        self.assertIn("可合并 develop 部署并派独立 test 真机验收", res2.next_action)

        # 3. 显式 --release-mode shared 参数被 CLI 解析并生效
        parsed = LOOP.build_parser().parse_args([
            "--repo", str(self.repo), "--task", "demo-1", "--worktree", str(self.wt),
            "--base", "release-99", "--dispatch-file", str(self.dispatch), "--release-mode", "shared",
        ])
        self.assertEqual(parsed.release_mode, "shared")


if __name__ == "__main__":
    unittest.main()
