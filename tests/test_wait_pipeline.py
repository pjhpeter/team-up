"""验证 wait-pipeline.py：按 ref/sha 或 pipeline id 轮询、特定 job 等待、内网瞬断自动重试与错误退出码。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "wait_pipeline", Path(__file__).resolve().parents[1] / "scripts/wait-pipeline.py"
)
assert SPEC is not None and SPEC.loader is not None
WP = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = WP
SPEC.loader.exec_module(WP)


def _ok(payload: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["glab"], 0, json.dumps(payload), "")


def _err(stderr: str, code: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["glab"], code, "", stderr)


class WaitPipelineTest(unittest.TestCase):
    def test_waits_by_ref_and_recovers_from_transient_dns_errors(self) -> None:
        responses = [
            _err("dial tcp: lookup git.example.com: i/o timeout"),
            _ok([{"id": 901, "status": "running", "ref": "develop", "sha": "abc", "web_url": "https://git.example.com/p/901"}]),
            _err("dial tcp: lookup git.example.com: i/o timeout"),
            _ok({"id": 901, "status": "running", "ref": "develop", "sha": "abc", "web_url": "https://git.example.com/p/901"}),
            _ok({"id": 901, "status": "success", "ref": "develop", "sha": "abc", "web_url": "https://git.example.com/p/901"}),
        ]
        now = [0.0]
        sleeps: list[float] = []

        def fake_run(cmd, **_kw):
            return responses.pop(0)

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            now[0] += sec

        code, info = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            ref="develop",
            sha="abc",
            interval_s=10.0,
            timeout_s=300.0,
            retry_delays=(1.0,),
            run=fake_run,
            sleep_fn=fake_sleep,
            now_fn=lambda: now[0],
            log_fn=lambda _: None,
        )
        self.assertEqual(code, 0)
        self.assertEqual(info["pipeline_id"], 901)
        self.assertEqual(info["status"], "success")
        self.assertGreaterEqual(len(sleeps), 2)

    def test_waits_for_named_job_and_handles_manual_flag(self) -> None:
        def make_run(job_status: str):
            calls = [
                _ok({"id": 700, "status": "running", "ref": "develop", "sha": "111", "web_url": "https://git.example.com/p/700"}),
                _ok([
                    {"id": 10, "name": "build", "status": "success", "web_url": "https://git.example.com/j/10"},
                    {"id": 11, "name": "deploy-test", "status": job_status, "web_url": "https://git.example.com/j/11"},
                ]),
            ]
            return lambda cmd, **_kw: calls.pop(0)

        code_manual, info_manual = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=700,
            job_name="deploy-test",
            allow_manual=False,
            run=make_run("manual"),
            sleep_fn=lambda _: None,
            now_fn=lambda: 0.0,
            log_fn=lambda _: None,
        )
        self.assertEqual(code_manual, 2)
        self.assertEqual(info_manual["job"], "deploy-test")
        self.assertEqual(info_manual["status"], "manual")

        code_allow, _ = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=700,
            job_name="deploy-test",
            allow_manual=True,
            run=make_run("manual"),
            sleep_fn=lambda _: None,
            now_fn=lambda: 0.0,
            log_fn=lambda _: None,
        )
        self.assertEqual(code_allow, 0)

        code_fail, info_fail = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=700,
            job_name="deploy-test",
            run=make_run("failed"),
            sleep_fn=lambda _: None,
            now_fn=lambda: 0.0,
            log_fn=lambda _: None,
        )
        self.assertEqual(code_fail, 1)
        self.assertEqual(info_fail["status"], "failed")

    def test_non_transient_error_and_consecutive_network_error_limit(self) -> None:
        code_404, info_404 = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=888,
            retry_delays=(),
            run=lambda cmd, **_kw: _err("glab: 404 Not Found"),
            sleep_fn=lambda _: None,
            now_fn=lambda: 0.0,
            log_fn=lambda _: None,
        )
        self.assertEqual(code_404, 4)
        self.assertIn("404", info_404["error"])

        now = [0.0]

        def fake_sleep(sec: float) -> None:
            now[0] += sec

        code_net, info_net = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=888,
            interval_s=5.0,
            timeout_s=300.0,
            max_net_errors=2,
            retry_delays=(),
            run=lambda cmd, **_kw: _err("dial tcp: lookup git.example.com: i/o timeout"),
            sleep_fn=fake_sleep,
            now_fn=lambda: now[0],
            log_fn=lambda _: None,
        )
        self.assertEqual(code_net, 4)
        self.assertEqual(info_net["status"], "network_error")
        self.assertIn("i/o timeout", info_net["error"])

    def test_default_polling_slows_down_and_skips_jobs_until_needed(self) -> None:
        now = 0.0
        jobs_at = []
        pipelines_at = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def run(cmd, **kwargs):
            if "/jobs?" in cmd[-1]:
                jobs_at.append(now)
                return _ok([{"name": "deploy-test", "status": "running" if now < 345 else "success"}])
            pipelines_at.append(now)
            return _ok({"id": 700, "status": "pending" if now < 60 else "running"})

        code, result = WP.wait_for_pipeline(
            "git.example.com", "group/project", pipeline_id=700, job_name="deploy-test",
            run=run, sleep_fn=sleep, now_fn=lambda: now, log_fn=None,
        )
        self.assertEqual((code, result["status"], result["elapsed_s"]), (0, "success", 345))
        self.assertEqual(pipelines_at, [0, 15, 30, 45, *range(60, 301, 30), 345])
        self.assertEqual(jobs_at, pipelines_at[4:])

    def test_timeout_returns_exit_3(self) -> None:
        now = [0.0]

        def fake_sleep(sec: float) -> None:
            now[0] += sec

        code, info = WP.wait_for_pipeline(
            "git.example.com",
            "frontend/web-v1",
            pipeline_id=999,
            interval_s=10.0,
            timeout_s=15.0,
            run=lambda cmd, **_kw: _ok({"id": 999, "status": "running", "web_url": "https://git.example.com/p/999"}),
            sleep_fn=fake_sleep,
            now_fn=lambda: now[0],
            log_fn=lambda _: None,
        )
        self.assertEqual(code, 3)
        self.assertEqual(info["status"], "timeout")

    def test_main_holds_active_lock_in_herdr_pane_and_writes_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            saw_lock = {"reason": None}

            def fake_wait(*_args, **_kwargs):
                saw_lock["reason"] = WP.AL.has_live_active_lock(
                    "delivery-scheduler-w18-pzc", "w18:pZC", state_root=state_dir
                )
                return 0, {"ok": True, "pipeline_id": 123, "status": "success", "elapsed_s": 5.0, "web_url": "https://git.example.com/p/123"}

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir), "HC_TERMINAL_ID": "w18:pZC"}), \
                 patch.object(WP, "wait_for_pipeline", side_effect=fake_wait), \
                 patch("builtins.print"):
                rc = WP.main(["--host", "git.example.com", "--project", "frontend/look-monorepo", "--ref", "develop", "--sha", "75867adb"])

            self.assertEqual(rc, 0)
            self.assertIn("active wait-pipeline", str(saw_lock["reason"]))
            self.assertEqual(list(WP.AL.active_loops_dir(state_dir).glob("*.json")), [])
            self.assertEqual(len(list(WP.AL.cooldown_dir(state_dir).glob("*.json"))), 1)

            # 在 Herdr 外部且未传 --task 时不落盘锁文件
            state_dir_plain = Path(tmp) / "state-plain"
            env_without_herdr = {"HWF_STATE_DIR": str(state_dir_plain), "HC_TERMINAL_ID": ""}
            with patch.dict(os.environ, env_without_herdr), \
                 patch.object(WP, "wait_for_pipeline", return_value=(0, {"ok": True, "pipeline_id": 123, "status": "success"})), \
                 patch("builtins.print"):
                rc_plain = WP.main(["--host", "git.example.com", "--project", "frontend/look-monorepo", "--ref", "develop"])
            self.assertEqual(rc_plain, 0)
            self.assertFalse(WP.AL.active_loops_dir(state_dir_plain).exists())


if __name__ == "__main__":
    unittest.main()
