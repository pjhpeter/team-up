"""验证 stop-test-services.py 的 CLI 参数兼容、Agent 白名单与自身祖先链保护。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "stop_test_services", Path(__file__).resolve().parents[1] / "scripts/stop-test-services.py"
)
assert SPEC is not None and SPEC.loader is not None
STS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = STS
SPEC.loader.exec_module(STS)


class StopTestServicesCliTest(unittest.TestCase):
    def test_accepts_repo_flag_and_positional_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt1 = Path(tmp) / "wt1"
            wt2 = Path(tmp) / "wt2"
            wt1.mkdir()
            wt2.mkdir()
            captured_roots: list[list[str]] = []

            def fake_select(roots):
                captured_roots.append(list(roots))
                return {}, set(), {}

            with (
                patch.object(STS, "registered_port", return_value=None),
                patch.object(STS, "select", side_effect=fake_select),
                patch.object(STS, "listening", return_value={}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc1 = STS.main(["--repo", str(wt1), "--dry-run"])
                rc2 = STS.main([str(wt1), "--worktree", str(wt2), "--dry-run"])
            self.assertEqual((rc1, rc2), (0, 0))
            self.assertEqual(captured_roots[0], [str(wt1.resolve())])
            self.assertEqual(captured_roots[1], [str(wt1.resolve()), str(wt2.resolve())])

    def test_rejects_empty_targets(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            STS.main(["--dry-run"])
        self.assertEqual(exc.exception.code, 2)

    def test_cli_prune_orphan_worktrees_flag_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_root = Path(tmp) / "worktrees"
            wt_root.mkdir()
            missing = str((wt_root / "web-v1" / "deleted-612-dev").resolve())
            fake_table = {80057: (1, "node", "node --test /tmp/x.test.mjs")}
            buf = io.StringIO()
            with (
                patch.object(
                    STS,
                    "select_orphan_worktrees",
                    return_value=({80057: missing}, {80057}, fake_table),
                ),
                contextlib.redirect_stdout(buf),
            ):
                rc = STS.main(["--prune-orphan-worktrees", str(wt_root), "--dry-run"])
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("would stop orphan: pid=80057", out)
            self.assertIn(f"missing_worktree={missing}", out)


class StopTestServicesProtectionTest(unittest.TestCase):
    def test_skips_agy_droid_antigravity_and_wrapped_agents_but_stops_test_server(self) -> None:
        repo = "/tmp/fake-repo"
        table = {
            100: (1, "herdr", "herdr"),
            200: (100, "agy", "agy --conversation=6ba68703"),
            201: (100, "droid", "droid"),
            202: (100, "antigravity", "/Applications/Antigravity.app/Contents/MacOS/antigravity"),
            203: (100, "node", "node /usr/local/bin/codex --model gpt-6.2-sol"),
            204: (100, "env", "/usr/bin/env FOO=1 node /opt/bin/agy --model gemini"),
            300: (200, "pnpm", "pnpm exec vite --port 5173"),
            301: (300, "node", "node /tmp/fake-repo/node_modules/.bin/vite --port 5173"),
            302: (100, "node", "node /tmp/fake-repo/server.mjs --agent agy"),
            900: (200, "python3", "python3 stop-test-services.py /tmp/fake-repo"),
        }
        listeners = {
            200: {50819, 50820},
            201: {50821},
            202: {50822},
            203: {50823},
            204: {50824},
            301: {5173},
            302: {5174},
        }
        cwd_map = {pid: repo for pid in table}

        with (
            patch.object(STS, "listening", return_value=listeners),
            patch.object(STS, "process_table", return_value=table),
            patch.object(STS, "cwds", side_effect=lambda pids: {p: cwd_map[p] for p in pids if p in cwd_map}),
            patch.object(os, "getpid", return_value=900),
        ):
            targets, victims, _ = STS.select([repo])

        self.assertEqual(targets, {301: {5173}, 302: {5174}})
        self.assertEqual(victims, {300, 301, 302})

    def test_protects_unknown_caller_ancestor_chain_from_self_kill(self) -> None:
        repo = "/tmp/fake-repo"
        table = {
            500: (1, "future-agent", "future-agent --serve"),
            501: (500, "node", "node /tmp/fake-repo/launcher.mjs"),
            502: (501, "zsh", "zsh -c python3 stop-test-services.py"),
            503: (502, "python3", "python3 stop-test-services.py /tmp/fake-repo"),
            600: (501, "node", "node /tmp/fake-repo/vite.mjs"),
        }
        listeners = {
            500: {55001},
            501: {55002},
            600: {5173},
        }
        cwd_map = {pid: repo for pid in table}

        with (
            patch.object(STS, "listening", return_value=listeners),
            patch.object(STS, "process_table", return_value=table),
            patch.object(STS, "cwds", side_effect=lambda pids: {p: cwd_map[p] for p in pids if p in cwd_map}),
            patch.object(os, "getpid", return_value=503),
        ):
            targets, victims, _ = STS.select([repo])

        # 调用链 500 -> 501 -> 502 -> 503 均受保护；501 虽是 node 包装进程，也不得被 600 向上收拢
        self.assertEqual(targets, {600: {5173}})
        self.assertEqual(victims, {600})

    def test_ancestors_handles_cycle_safely(self) -> None:
        table = {
            10: (11, "a", "a"),
            11: (10, "b", "b"),
        }
        self.assertEqual(STS.ancestors(10, table), {10, 11})

    def test_stops_detached_non_listening_worktree_processes_while_protecting_active_agents_and_shells(self) -> None:
        repo = "/tmp/fake-repo"
        scripts_dir = str(Path(STS.__file__).resolve().parent)
        table = {
            # 1) 脱离编码 Agent 的卡死单测树（PPID=1，cwd 在 worktree，无监听端口）
            23089: (1, "node", "node scripts/test/run-tests.mjs tests/login.test.ts"),
            23115: (23089, "esbuild", f"{repo}/node_modules/.pnpm/@esbuild/bin/esbuild --service"),
            23134: (23089, "node", "node --test /var/folders/tmp/login.test.mjs"),
            # 2) 脱离编码 Agent 的残留 Electron（cwd='/'，但可执行路径在 worktree 内且含空格）
            18975: (1, "Electron", f"{repo}/node_modules/.pnpm/electron/Electron.app/Contents/MacOS/Electron"),
            19002: (
                18975,
                "Electron Helper",
                f"{repo}/node_modules/.pnpm/electron/Electron.app/Contents/Frameworks/Electron Helper (Renderer) --type=renderer",
            ),
            # 3) 活着的编码 Agent 及其内部助手与正在运行的命令（cwd 均在 worktree，必须保护）
            3003: (1, "codex", "/Users/u/.local/bin/codex --no-daemon"),
            3129: (3003, "node_repl", "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl"),
            3901: (3003, "codex-code-mode-host", "/Users/u/.codex/bin/codex-code-mode-host"),
            54999: (3003, "node", "node /Users/u/.nvm/bin/pnpm lint"),
            55009: (54999, "pnpm-native", "/Users/u/.cache/pnpm/pnpm-native lint"),
            # 4) 交互式 Shell、桌面编辑器、HWF 调度脚本（命令行参数带 --worktree 但不属于 worktree 内部进程）
            4001: (1, "-zsh", "-zsh"),
            4002: (1, "Code Helper", "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper"),
            4003: (1, "Python", f"/usr/bin/python3 {scripts_dir}/dev-review-loop.py --worktree {repo}"),
            # 5) 自身调用进程
            9000: (1, "python3", f"python3 {scripts_dir}/stop-test-services.py {repo}"),
        }
        cwd_map = {
            23089: repo,
            23115: repo,
            23134: repo,
            18975: "/",
            19002: "/",
            3003: repo,
            3129: repo,
            3901: repo,
            54999: repo,
            55009: repo,
            4001: repo,
            4002: repo,
            4003: repo,
            9000: repo,
        }
        with (
            patch.object(STS, "listening", return_value={}),
            patch.object(STS, "process_table", return_value=table),
            patch.object(STS, "cwds", side_effect=lambda pids: {p: cwd_map[p] for p in pids if p in cwd_map}),
            patch.object(os, "getpid", return_value=9000),
        ):
            targets, victims, _ = STS.select([repo])

        self.assertEqual(targets, {23089: set(), 18975: set()})
        self.assertEqual(victims, {23089, 23115, 23134, 18975, 19002})

    def test_select_orphan_worktrees_only_hits_missing_worktree_dirs(self) -> None:
        scripts_dir = str(Path(STS.__file__).resolve().parent)
        with tempfile.TemporaryDirectory() as tmp:
            wt_root = Path(tmp).resolve() / "worktrees"
            live_wt = wt_root / "web-v1" / "live-668-dev"
            live_wt.mkdir(parents=True)
            gone_612 = wt_root / "web-v1" / "frontend-web-v1-612-dev"
            gone_576 = wt_root / "web-v1" / "frontend-web-v1-576-dev"

            table = {
                23089: (1, "node", "node scripts/test/run-tests.mjs"),
                23134: (23089, "node", "node --test /tmp/tests/a.test.mjs"),
                18975: (1, "Electron", f"{gone_576}/node_modules/.pnpm/electron/Electron"),
                19002: (18975, "Electron Helper", f"{gone_576}/node_modules/.pnpm/electron/Electron Helper"),
                # 仍存在的 worktree 中的进程不得误命中
                7001: (1, "node", "node scripts/dev.mjs"),
                # 已删目录里的受保护进程（Agent、活跃 Agent 子树、交互式 shell、HWF 控制脚本）不得命中
                7002: (1, "hc", "/Users/u/.local/bin/hc --hc-launchd /tmp/ready"),
                7003: (1, "agy", "/Users/u/.local/bin/agy --model x"),
                7004: (7003, "node", "node /tmp/helper.mjs"),
                7005: (1, "zsh", "/bin/zsh"),
                7006: (1, "python3", f"python3 {scripts_dir}/clean-tmp.py --worktree {gone_612}"),
                9000: (1, "python3", f"python3 {scripts_dir}/stop-test-services.py"),
            }
            cwd_map = {
                23089: str(gone_612),
                23134: str(gone_612 / "tests"),
                18975: "/",
                19002: "/",
                7001: str(live_wt),
                7002: str(gone_612),
                7003: str(gone_612),
                7004: str(gone_612),
                7005: str(gone_612),
                7006: "/",
                9000: "/",
            }
            with (
                patch.object(STS, "process_table", return_value=table),
                patch.object(STS, "cwds", side_effect=lambda pids: {p: cwd_map[p] for p in pids if p in cwd_map}),
                patch.object(os, "getpid", return_value=9000),
            ):
                orphans, victims, _ = STS.select_orphan_worktrees(str(wt_root))

            self.assertEqual(orphans, {23089: str(gone_612), 18975: str(gone_576)})
            self.assertEqual(victims, {23089, 23134, 18975, 19002})

    def test_real_orphan_worktree_process_stopped_end_to_end(self) -> None:
        import signal
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as tmp:
            wt_root = Path(tmp).resolve() / "worktrees"
            gone_wt = wt_root / "web-v1" / "gone-e2e-wt"
            gone_wt.mkdir(parents=True)
            # 通过短命中间进程派生真正 PPID=1 的脱离孤儿进程，0 mock 全链路验证真实 ps + cwd 探测 + SIGTERM 回收
            launcher = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import subprocess, sys; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
                        "start_new_session=True, close_fds=True); print(p.pid)"
                    ),
                ],
                cwd=str(gone_wt),
                capture_output=True,
                text=True,
                check=True,
            )
            orphan_pid = int(launcher.stdout.strip())
            try:
                gone_wt.rmdir()
                ok, lines = STS.prune_orphan_worktrees(str(wt_root), dry_run=False)
                self.assertTrue(ok, lines)
                self.assertTrue(any(f"stop orphan: pid={orphan_pid}" in ln for ln in lines), lines)
                deadline = time.time() + 3.0
                while STS.pid_alive(orphan_pid) and time.time() < deadline:
                    time.sleep(0.05)
                self.assertFalse(STS.pid_alive(orphan_pid))
            finally:
                if STS.pid_alive(orphan_pid):
                    with contextlib.suppress(OSError):
                        os.kill(orphan_pid, signal.SIGKILL)

    def test_process_table_real_invocation_returns_valid_dict_with_current_pid(self) -> None:
        # 回归：防止重构后错把返回 str 的 hwf_core.proc.ps_table() 当 dict 调用 .items()
        table = STS.process_table()
        self.assertIsInstance(table, dict)
        my_pid = os.getpid()
        self.assertIn(my_pid, table)
        ppid, comm, cmd = table[my_pid]
        self.assertIsInstance(ppid, int)
        self.assertIsInstance(comm, str)
        self.assertIsInstance(cmd, str)
        self.assertTrue(bool(cmd))

    def test_hwf_core_caches_detect_same_size_and_longer_in_place_overwrites(self) -> None:
        # 回归：覆盖 Linux coarse mtime 下同大小原地覆写（StatCache）及更长原地覆写（IncrementalJsonlIndex）
        from hwf_core.io import IncrementalJsonlIndex, StatCache

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "same_size.txt"
            cache = StatCache()
            p.write_text("AAAA", encoding="utf-8")
            st = p.stat()
            self.assertEqual(cache.get(p, lambda x: x.read_text(encoding="utf-8")), "AAAA")
            p.write_text("BBBB", encoding="utf-8")
            # 模拟 Linux 4ms coarse clock 同 tick 覆写（mtime_ns 与 size 均不变）
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(cache.get(p, lambda x: x.read_text(encoding="utf-8")), "BBBB")

            jl = Path(tmp) / "ledger.jsonl"
            idx = IncrementalJsonlIndex()
            rows: list[dict] = []
            jl.write_text('{"id":1,"role":"dev"}\n', encoding="utf-8")
            idx.sync(jl, lambda obj, _: rows.append(obj), on_reset=rows.clear)
            self.assertEqual([r["id"] for r in rows], [1])
            # 原地覆写为更长文件（inode 不变且 size >= prev_offset），必须自动重置而非沿用旧记录
            jl.write_text('{"id":2,"role":"code-review"}\n{"id":3,"role":"test"}\n', encoding="utf-8")
            idx.sync(jl, lambda obj, _: rows.append(obj), on_reset=rows.clear)
            self.assertEqual([r["id"] for r in rows], [2, 3])

            # 模拟 Linux 同 tick 同大小覆写 JSONL 中间行（头尾 >64B 均不变，仅改中段 1 字节）
            mid_base = [
                '{"issue":"#501","profile":"dev","name":"i501-dev","pane_id":"w1:p1","session":"s-dev-1"}',
                '{"issue":"#501","profile":"code-review","name":"i501-rev","pane_id":"w1:p2","session":"s-rev-1"}',
                '{"issue":"#502","profile":"dev","name":"i502-dev","pane_id":"w1:p3","session":"s-dev-2"}',
                '{"issue":"#502","profile":"code-review","name":"i502-rev","pane_id":"w1:p4","session":"s-rev-2"}',
                '{"issue":"#47","profile":"test","name":"i47-test","pane_id":"w1:p5","session":"s-test"}',
            ]
            jl.write_text("\n".join(mid_base) + "\n", encoding="utf-8")
            st_jl = jl.stat()
            idx.sync(jl, lambda obj, _: rows.append(obj), on_reset=rows.clear)
            self.assertEqual([r["pane_id"] for r in rows], ["w1:p1", "w1:p2", "w1:p3", "w1:p4", "w1:p5"])

            mid_edited = list(mid_base)
            mid_edited[3] = mid_edited[3].replace("w1:p4", "w1:p3")
            jl.write_text("\n".join(mid_edited) + "\n", encoding="utf-8")
            os.utime(jl, ns=(st_jl.st_atime_ns, st_jl.st_mtime_ns))
            idx.sync(jl, lambda obj, _: rows.append(obj), on_reset=rows.clear)
            self.assertEqual([r["pane_id"] for r in rows], ["w1:p1", "w1:p2", "w1:p3", "w1:p3", "w1:p5"])

            # 模拟 Linux 同 tick 同大小原地覆写 INDEX.md：find-scheduler 缓存必须失效
            from hwf_core.io import load_script
            fs = load_script("find-scheduler.py", module_name="fs_cache_regression")
            repo = Path(tmp) / "repo"
            idx_md = repo / ".hwf" / "tmp" / "INDEX.md"
            idx_md.parent.mkdir(parents=True, exist_ok=True)
            hdr = "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
            idx_md.write_text(hdr + "| `frontend-web-v1-542` | x | `delivery-scheduler-w9-p2` | done（已合入 release-530） |\n", encoding="utf-8")
            st_idx = idx_md.stat()
            self.assertEqual([r.task for r in fs.read_index(str(repo))], ["frontend-web-v1-542"])
            idx_md.write_text(hdr + "| `frontend-web-v1-543` | x | `delivery-scheduler-w9-p2` | done（待用户合并关单） |\n", encoding="utf-8")
            os.utime(idx_md, ns=(st_idx.st_atime_ns, st_idx.st_mtime_ns))
            self.assertEqual([r.task for r in fs.read_index(str(repo))], ["frontend-web-v1-543"])


if __name__ == "__main__":
    unittest.main()
