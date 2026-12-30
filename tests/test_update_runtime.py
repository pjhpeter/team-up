"""验证 scripts/update-runtime.py 的默认 tag 通道、防降级保护、飞书升级通知、CI 门禁、更新锁与一键回滚。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from hwf_core.io import is_runtime_updating, reloadable_changes, snapshot_mtimes


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


UR = _load("update_runtime_mod", "update-runtime.py")


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        **(env or {}),
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


class UpdateRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hwf-update-test-")
        base = Path(self.tmp.name)
        self.bare = base / "remote.git"
        self.dev = base / "dev"
        self.runtime = base / "runtime"
        self.assertEqual(_git(base, "init", "--bare", str(self.bare)).returncode, 0)
        self.assertEqual(_git(base, "clone", str(self.bare), str(self.dev)).returncode, 0)
        _git(self.dev, "checkout", "-b", "main")
        (self.dev / "scripts").mkdir(parents=True)
        (self.dev / "scripts" / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.assertEqual(_git(self.dev, "add", ".").returncode, 0)
        self.assertEqual(_git(self.dev, "commit", "-m", "init v1").returncode, 0)
        self.assertEqual(_git(self.dev, "tag", "-a", "1.0.0", "-m", "# 1.0.0 更新说明\n\n## 新增\n- 初始版本").returncode, 0)
        self.assertEqual(_git(self.dev, "push", "-u", "origin", "main", "--tags").returncode, 0)
        self.v1_sha = _git(self.dev, "rev-parse", "HEAD").stdout.strip()

        self.assertEqual(_git(base, "clone", "-b", "main", str(self.bare), str(self.runtime)).returncode, 0)
        (self.runtime / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _push_v2(
        self,
        rel_path: str = "scripts/hello.py",
        content: str = "VALUE = 2\n",
        tag: str | None = None,
        tag_message: str | None = None,
    ) -> str:
        target = self.dev / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.assertEqual(_git(self.dev, "add", ".").returncode, 0)
        self.assertEqual(_git(self.dev, "commit", "-m", f"update {rel_path}").returncode, 0)
        if tag:
            msg = tag_message or f"# {tag} 更新说明\n\n## 新增\n- 发布版本 {tag}\n"
            self.assertEqual(_git(self.dev, "tag", "-a", tag, "-m", msg).returncode, 0)
            self.assertEqual(_git(self.dev, "push", "origin", "main", f"refs/tags/{tag}").returncode, 0)
        else:
            self.assertEqual(_git(self.dev, "push", "origin", "main").returncode, 0)
        return _git(self.dev, "rev-parse", "HEAD").stdout.strip()

    def test_default_channel_is_tag_and_ignores_untagged_main_commits(self) -> None:
        self.assertEqual(UR.AUTO_UPDATE_DEFAULTS["channel"], "tag")
        self._push_v2(content="VALUE = 2\n")  # 未打 tag 的 main 提交

        # 默认无参手动更新与自动更新都不会追未发版的 main 提交
        res_manual = UR.update_runtime(
            self.runtime,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
        )
        self.assertTrue(res_manual["ok"])
        self.assertFalse(res_manual["changed"])
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), self.v1_sha)

        res_auto = UR.auto_update_tick(
            self.runtime,
            now_ts=1_800_000_000.0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
        )
        self.assertEqual(res_auto["status"], "up_to_date")
        self.assertEqual(res_auto["ref"], "1.0.0")

    def test_update_to_main_fast_forward_records_history_and_clears_lock(self) -> None:
        v2_sha = self._push_v2()
        lock_seen_during_switch: list[bool] = []
        orig_switch = UR._switch_worktree

        def wrapped_switch(runtime: Path, target_sha: str, **kw: Any) -> str:
            lock_seen_during_switch.append((runtime / "state" / "updating.lock").is_file())
            return orig_switch(runtime, target_sha, **kw)

        UR._switch_worktree = wrapped_switch
        try:
            res = UR.update_runtime(
                self.runtime,
                channel="main",
                ci_check_fn=lambda _r, _s: {"checked": True, "status": "success", "pipeline_id": 101},
                health_fn=lambda _r: [],
            )
        finally:
            UR._switch_worktree = orig_switch

        self.assertTrue(res["ok"])
        self.assertTrue(res["changed"])
        self.assertEqual(res["from_sha"], self.v1_sha)
        self.assertEqual(res["to_sha"], v2_sha)
        self.assertEqual(res["branch"], "main")
        self.assertEqual(lock_seen_during_switch, [True])
        self.assertFalse((self.runtime / "state" / "updating.lock").exists())
        self.assertEqual((self.runtime / "scripts" / "hello.py").read_text(encoding="utf-8"), "VALUE = 2\n")

        hist = [json.loads(ln) for ln in (self.runtime / "state" / "deploy-history.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["to_sha"], v2_sha)

    def test_local_config_main_channel_override_applies_to_manual_and_status(self) -> None:
        (self.runtime / "gitlab-inbox.local.json").write_text(
            json.dumps({"auto_update": {"channel": "main"}}), encoding="utf-8"
        )
        v2_sha = self._push_v2(content="VALUE = 88\n")
        st_before = UR.inspect_status(self.runtime, fetch=True)
        self.assertEqual(st_before["channel"], "main")
        self.assertEqual(st_before["latest_tag"], "1.0.0")
        self.assertEqual(st_before["behind_remote_main"], 1)

        res = UR.update_runtime(
            self.runtime,
            skip_ci_check=True,
            health_fn=lambda _r: [],
        )
        self.assertTrue(res["changed"])
        self.assertEqual(res["to_sha"], v2_sha)
        self.assertEqual(res["branch"], "main")

    def test_ahead_of_latest_tag_prevents_silent_downgrade_until_new_tag_or_explicit_ref(self) -> None:
        # 模拟老用户此前处于 main 最新提交（领先 1.0.0），切到默认 tag 通道后绝不能被自动降级回 1.0.0
        v_ahead = self._push_v2(content="VALUE = 50\n")
        UR.update_runtime(self.runtime, ref="origin/main", skip_ci_check=True, health_fn=lambda _r: [])
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v_ahead)

        r_auto = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"channel": "tag"}},
            now_ts=1_800_000_000.0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
        )
        self.assertEqual(r_auto["status"], "ahead_of_latest_tag")
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v_ahead)

        r_manual = UR.update_runtime(self.runtime, channel="tag", skip_ci_check=True, health_fn=lambda _r: [])
        self.assertFalse(r_manual["changed"])
        self.assertEqual(r_manual["reason"], "ahead_of_latest_tag")
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v_ahead)

        # 显式指定 --ref 1.0.0 时允许主动降级
        r_explicit = UR.update_runtime(self.runtime, ref="1.0.0", skip_ci_check=True, health_fn=lambda _r: [])
        self.assertTrue(r_explicit["changed"])
        self.assertEqual(r_explicit["to_sha"], self.v1_sha)

        # 重新回到领先提交，新正式 tag 2.0.0 发布后自动无缝升级锁定到 2.0.0
        UR.update_runtime(self.runtime, ref="origin/main", skip_ci_check=True, health_fn=lambda _r: [])
        v2_tag_sha = self._push_v2(content="VALUE = 60\n", tag="2.0.0")
        r_upgrade = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"channel": "tag"}},
            now_ts=1_800_002_000.0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
            notify_fn=lambda _r, _m, _k: {"sent": True, "skipped": False},
        )
        self.assertEqual(r_upgrade["status"], "updated")
        self.assertEqual(r_upgrade["ref"], "2.0.0")
        self.assertEqual(r_upgrade["to_sha"], v2_tag_sha)

    def test_dirty_tracked_worktree_blocks_update(self) -> None:
        self._push_v2(tag="2.0.0")
        (self.runtime / "scripts" / "hello.py").write_text("DIRTY = True\n", encoding="utf-8")
        with self.assertRaises(UR.UpdateError) as ctx:
            UR.update_runtime(
                self.runtime,
                skip_ci_check=True,
                health_fn=lambda _r: [],
            )
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("未提交", str(ctx.exception))
        self.assertEqual((self.runtime / "scripts" / "hello.py").read_text(encoding="utf-8"), "DIRTY = True\n")

    def test_ci_not_success_blocks_update_and_github_remote_skips_gitlab_ci(self) -> None:
        v2_sha = self._push_v2(tag="2.0.0")
        _git(self.runtime, "remote", "set-url", "origin", "git@git.bootingai.net:ai-hub/skills/workflow/team-up.git")

        def fake_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd and cmd[0] == "glab":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps([{"id": 99, "status": "running", "web_url": "https://git.bootingai.net/p/99"}]), stderr=""
                )
            return subprocess.run(cmd, **kw)

        _git(self.runtime, "fetch", str(self.bare), "refs/heads/main:refs/remotes/origin/main", "refs/tags/2.0.0:refs/tags/2.0.0")
        with self.assertRaises(UR.UpdateError) as ctx:
            UR.update_runtime(self.runtime, fetch=False, runner=fake_runner, health_fn=lambda _r: [])
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("尚未通过", str(ctx.exception))

        # GitHub 镜像远端不调 glab，自动放行正式 tag
        _git(self.runtime, "remote", "set-url", "origin", "git@github.com:pjhpeter/team-up.git")
        ci_gh = UR.check_gitlab_ci_success(self.runtime, v2_sha)
        self.assertEqual(ci_gh["status"], "github_remote_skip_gitlab_ci")

        res = UR.update_runtime(self.runtime, fetch=False, health_fn=lambda _r: [])
        self.assertTrue(res["ok"])
        self.assertEqual(res["to_sha"], v2_sha)

    def test_rollback_and_recover_back_to_main(self) -> None:
        v2_sha = self._push_v2(tag="2.0.0")
        UR.update_runtime(self.runtime, channel="main", skip_ci_check=True, health_fn=lambda _r: [])
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v2_sha)

        rb = UR.update_runtime(self.runtime, rollback=True, health_fn=lambda _r: [])
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["action"], "rollback")
        self.assertEqual(rb["to_sha"], self.v1_sha)
        self.assertEqual(rb["branch"], "detached")

        v3_sha = self._push_v2(content="VALUE = 3\n")
        rec = UR.update_runtime(self.runtime, channel="main", skip_ci_check=True, health_fn=lambda _r: [])
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["to_sha"], v3_sha)
        self.assertEqual(rec["branch"], "main")

    def test_needs_reinstall_trigger_matching(self) -> None:
        self.assertFalse(UR.needs_reinstall(["scripts/gitlab-inbox.py", "README.md"]))
        self.assertTrue(UR.needs_reinstall(["skills/scoped-code-review/SKILL.md"]))
        self.assertTrue(UR.needs_reinstall(["roles.yaml"]))
        self.assertTrue(UR.needs_reinstall(["omp-extensions/hwf-scheduler-record-guard.ts"]))
        self.assertTrue(UR.needs_reinstall(["scripts/agy-scheduler-guard.py"]))

    def test_install_readonly_hook_blocks_commit_and_allows_escape(self) -> None:
        info = UR.install_readonly_hook(self.runtime)
        self.assertTrue(info["installed"])
        (self.runtime / "scripts" / "hello.py").write_text("EDIT = 1\n", encoding="utf-8")
        self.assertEqual(_git(self.runtime, "add", "scripts/hello.py").returncode, 0)

        blocked = _git(self.runtime, "commit", "-m", "should block")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("只读保护", blocked.stderr)

        allowed = _git(self.runtime, "commit", "-m", "emergency", env={"HWF_ALLOW_RUNTIME_COMMIT": "1"})
        self.assertEqual(allowed.returncode, 0)

        hook_path = Path(info["path"])
        hook_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        preserved = UR.install_readonly_hook(self.runtime)
        self.assertFalse(preserved["installed"])
        self.assertIn("preserved", preserved["reason"])

    def test_reloadable_changes_respects_updating_lock_and_stale_timeout(self) -> None:
        target = self.runtime / "scripts" / "hello.py"
        lock_path = self.runtime / "state" / "updating.lock"
        base = snapshot_mtimes((target,))
        target.write_text("VALUE = 99\n", encoding="utf-8")
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

        lock_path.write_text("{}", encoding="utf-8")
        self.assertTrue(is_runtime_updating(lock_path))
        logs: list[str] = []
        self.assertEqual(reloadable_changes(base, (target,), logger=logs.append, lock_path=lock_path), [])
        self.assertTrue(any("update lock active" in m for m in logs))

        old_ts = time.time() - 700
        os.utime(lock_path, (old_ts, old_ts))
        self.assertFalse(is_runtime_updating(lock_path))
        self.assertEqual(reloadable_changes(base, (target,), lock_path=lock_path), [target])

        lock_path.write_text("{}", encoding="utf-8")
        lock_path.unlink()
        self.assertEqual(reloadable_changes(base, (target,), lock_path=lock_path), [target])

    def test_auto_rollback_on_health_failure_restores_branch_and_records_history(self) -> None:
        v2_sha = self._push_v2(content="BROKEN = True\n")
        with self.assertRaises(UR.UpdateError) as ctx:
            UR.update_runtime(
                self.runtime,
                channel="main",
                skip_ci_check=True,
                auto_rollback_on_health_fail=True,
                health_fn=lambda _r: ["core import probe failed: SyntaxError"],
            )
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertIn("已自动回滚", str(ctx.exception))
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), self.v1_sha)
        self.assertEqual(_git(self.runtime, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual((self.runtime / "scripts" / "hello.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        hist = [json.loads(ln) for ln in (self.runtime / "state" / "deploy-history.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([h["action"] for h in hist[-2:]], ["update", "auto_rollback"])
        self.assertEqual(hist[-2]["to_sha"], v2_sha)
        self.assertFalse(hist[-2]["health_ok"])
        self.assertEqual(hist[-1]["to_sha"], self.v1_sha)

    def test_auto_update_tick_updates_after_ci_green_and_respects_cooldown(self) -> None:
        v2_sha = self._push_v2(content="VALUE = 22\n")
        t0 = 1_800_000_000.0
        res = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"interval_seconds": 900, "channel": "main"}},
            now_ts=t0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
        )
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["to_sha"], v2_sha)
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v2_sha)

        self._push_v2(content="VALUE = 33\n")
        res_cd = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"interval_seconds": 900, "channel": "main"}},
            now_ts=t0 + 120,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
        )
        self.assertEqual(res_cd["status"], "cooldown")
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v2_sha)

    def test_auto_update_tick_blacklists_failed_sha_and_recovers_on_new_commit(self) -> None:
        bad_sha = self._push_v2(content="VALUE = -1\n")
        t0 = 1_800_000_000.0
        calls = 0

        def flaky_health(rt: Path) -> list[str]:
            nonlocal calls
            calls += 1
            return ["import failed"] if "-1" in (rt / "scripts" / "hello.py").read_text(encoding="utf-8") else []

        cfg = {"auto_update": {"channel": "main"}}
        r1 = UR.auto_update_tick(
            self.runtime,
            config=cfg,
            now_ts=t0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=flaky_health,
        )
        self.assertEqual(r1["status"], "failed_rolled_back")
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), self.v1_sha)
        self.assertEqual(calls, 1)

        r2 = UR.auto_update_tick(
            self.runtime,
            config=cfg,
            now_ts=t0 + 1000,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=flaky_health,
        )
        self.assertEqual(r2["status"], "skipped_failed_sha")
        self.assertEqual(r2["target_sha"], bad_sha)
        self.assertEqual(calls, 1)

        good_sha = self._push_v2(content="VALUE = 200\n")
        r3 = UR.auto_update_tick(
            self.runtime,
            config=cfg,
            now_ts=t0 + 2000,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=flaky_health,
        )
        self.assertEqual(r3["status"], "updated")
        self.assertEqual(r3["to_sha"], good_sha)
        st = json.loads((self.runtime / "state" / "auto-update.json").read_text(encoding="utf-8"))
        self.assertEqual(st["failed_shas"], {})

    def test_auto_update_tick_channel_tag_tracks_latest_semver_and_sends_feishu_notice(self) -> None:
        v2_sha = self._push_v2(
            content="VALUE = 2\n",
            tag="2.0.0",
            tag_message=(
                "# 2.0.0 更新说明\n\n"
                "## 发布范围\n- 项目：team-up\n\n"
                "## 新增\n- 支持正式 tag 发版通道\n- 新增飞书升级提醒\n\n"
                "## 修复\n- 修复跨仓状态同步\n"
            ),
        )
        self._push_v2(content="VALUE = 3\n", tag="2.1.0-rc1")
        self._push_v2(content="VALUE = 4\n")  # 未打 tag 的 main 提交

        sent_notices: list[tuple[str, str]] = []

        def fake_notify(_rt: Path, md: str, ikey: str) -> dict[str, Any]:
            sent_notices.append((md, ikey))
            return {"sent": True, "skipped": False, "chat_id": "oc_1"}

        res = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"channel": "tag"}},
            now_ts=1_800_000_000.0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
            notify_fn=fake_notify,
        )
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["ref"], "2.0.0")
        self.assertEqual(res["to_sha"], v2_sha)
        self.assertTrue(res["feishu_notify"]["sent"])
        self.assertEqual(len(sent_notices), 1)
        md, ikey = sent_notices[0]
        self.assertIn("2.0.0", md)
        self.assertIn("1.0.0", md)
        self.assertIn("支持正式 tag 发版通道", md)
        self.assertNotIn("发布范围", md)
        self.assertTrue(ikey.startswith("hwf-update-2.0.0-"))

    def test_auto_update_feishu_notify_failure_does_not_fail_or_rollback_upgrade(self) -> None:
        v2_sha = self._push_v2(content="VALUE = 9\n", tag="2.0.0")

        def broken_notify(_rt: Path, _md: str, _ikey: str) -> dict[str, Any]:
            raise RuntimeError("network down")

        res = UR.auto_update_tick(
            self.runtime,
            config={"auto_update": {"channel": "tag"}},
            now_ts=1_800_000_000.0,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
            notify_fn=broken_notify,
        )
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["to_sha"], v2_sha)
        self.assertFalse(res["feishu_notify"]["sent"])
        self.assertEqual(_git(self.runtime, "rev-parse", "HEAD").stdout.strip(), v2_sha)

    def test_auto_update_tick_ci_not_ready_does_not_blacklist(self) -> None:
        v2_sha = self._push_v2(content="VALUE = 50\n", tag="2.0.0")
        t0 = 1_800_000_000.0

        def fail_ci(_r: Path, _s: str) -> dict[str, Any]:
            raise UR.UpdateError("CI running", exit_code=2)

        r1 = UR.auto_update_tick(self.runtime, now_ts=t0, ci_check_fn=fail_ci, health_fn=lambda _r: [])
        self.assertEqual(r1["status"], "ci_not_ready")
        st = json.loads((self.runtime / "state" / "auto-update.json").read_text(encoding="utf-8"))
        self.assertNotIn(v2_sha, st.get("failed_shas") or {})

        r2 = UR.auto_update_tick(
            self.runtime,
            now_ts=t0 + 1000,
            ci_check_fn=lambda _r, _s: {"checked": True, "status": "success"},
            health_fn=lambda _r: [],
            notify_fn=lambda _r, _m, _k: {"sent": False, "skipped": True, "reason": "no_feishu_chat"},
        )
        self.assertEqual(r2["status"], "updated")
        self.assertEqual(r2["to_sha"], v2_sha)


if __name__ == "__main__":
    unittest.main()
