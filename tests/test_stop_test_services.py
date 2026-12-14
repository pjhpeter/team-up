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
