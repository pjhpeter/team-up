"""验证 active_locks.py 三层防脑裂守卫与 member-wait.py 活跃锁/冷却期生命周期。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import active_locks as AL


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


MW = _load("hwf_member_wait_locks_test", "member-wait.py")
MS = _load("hwf_member_start_locks_test", "member-start.py")


class ActiveLocksTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        env = patch.dict(os.environ, {"HWF_STATE_DIR": str(self.state), "HERDR_PANE_ID": "w18:pKQ"})
        env.start()
        self.addCleanup(env.stop)

    def test_guard_blocks_while_alive_and_during_wakeup_cooldown(self) -> None:
        with AL.ActiveWorkGuard(kind="member-wait", target="i520-code-review", task="frontend-web-v1-520"):
            locks = list(AL.active_loops_dir().glob("*.json"))
            self.assertEqual(len(locks), 1)
            reason = AL.blocking_reason("delivery-scheduler-w18-pKQ", "w18:pKQ", ps_output="")
            self.assertIsNotNone(reason)
            self.assertIn("active member-wait", str(reason))

        # 退出后锁文件已删除，但刚退出冷却期内仍拦截自动清脑，防止 agy 唤醒旧会话引发双调度脑裂
        self.assertEqual(list(AL.active_loops_dir().glob("*.json")), [])
        now = time.time()
        reason_cool = AL.blocking_reason(
            "delivery-scheduler-w18-pKQ", "w18:pKQ", now=now + 5, ps_output=""
        )
        self.assertIsNotNone(reason_cool)
        self.assertIn("recent member-wait exit", str(reason_cool))

        # 超过冷却期自动清理标记并放行
        reason_after = AL.blocking_reason(
            "delivery-scheduler-w18-pKQ", "w18:pKQ", now=now + AL.WAKEUP_COOLDOWN_S + 2, ps_output=""
        )
        self.assertIsNone(reason_after)
        self.assertEqual(list(AL.cooldown_dir().glob("*.json")), [])

    def test_ps_fallback_catches_untracked_member_wait_and_ignores_unrelated(self) -> None:
        MS.record(
            {"pane_id": "w18:pMP", "tab_id": "w18:t1"},
            "delivery-scheduler-w18-pKQ",
            "code-review",
            issue="#520",
            name="i520-code-review",
        )
        # 1. 带前置 flag 的 member-wait.py 仍可按登记名命中
        ps_hit = (
            "12345 python3 /Users/pengjiahui/.hwf/scripts/member-wait.py --until done i520-code-review\n"
            "23456 echo member-wait.py i520-code-review\n"
        )
        reason = AL.blocking_reason("delivery-scheduler-w18-pKQ", "w18:pKQ", ps_output=ps_hit)
        self.assertIsNotNone(reason)
        self.assertIn("live member-wait.py", str(reason))

        # 2. 按 --task 命中同任务等待进程（含 env python3 拉起形式）
        ps_task = "12346 /usr/bin/env python3 ~/.hwf/scripts/member-wait.py other-name --repo /r --task frontend-web-v1-520\n"
        reason_task = AL.blocking_reason(
            "delivery-scheduler-w18-pKQ", "w18:pKQ", task="frontend-web-v1-520", ps_output=ps_task
        )
        self.assertIsNotNone(reason_task)
        self.assertIn("task=frontend-web-v1-520", str(reason_task))

        # 3. 仅是 echo 文本或其他任务的等待进程不误拦
        ps_clean = (
            "23456 /bin/sh -c echo member-wait.py i520-code-review\n"
            "23457 python3 ~/.hwf/scripts/member-wait.py i999-dev --repo /r --task other-999\n"
        )
        self.assertIsNone(
            AL.blocking_reason(
                "delivery-scheduler-w18-pKQ", "w18:pKQ", task="frontend-web-v1-520", ps_output=ps_clean
            )
        )

    def test_member_wait_main_holds_lock_during_wait_and_writes_cooldown(self) -> None:
        saw_lock = {"alive": False}

        def fake_wait(target: str, until: set[str], repo: str | None, task: str | None) -> tuple[int, str]:
            reason = AL.has_live_active_lock("delivery-scheduler-w18-pKQ", "w18:pKQ", task=task or "")
            saw_lock["alive"] = bool(reason and "active member-wait" in reason)
            return 0, f"{target} 已到 done"

        with patch.object(MW, "wait", side_effect=fake_wait), patch("builtins.print"):
            rc = MW.main(["i520-code-review", "--repo", "/tmp/repo", "--task", "frontend-web-v1-520"])

        self.assertEqual(rc, 0)
        self.assertTrue(saw_lock["alive"])
        self.assertEqual(list(AL.active_loops_dir().glob("*.json")), [])
        self.assertTrue(list(AL.cooldown_dir().glob("*.json")))


if __name__ == "__main__":
    unittest.main()
