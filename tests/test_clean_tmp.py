"""聚焦验证 tmp 与陈旧 worktree 清理：只删过期且已收尾、干净已推远端且无独有证据的目录。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "clean_tmp", Path(__file__).resolve().parents[1] / "scripts/clean-tmp.py"
)
assert SPEC is not None and SPEC.loader is not None
CLEAN = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CLEAN
SPEC.loader.exec_module(CLEAN)

DAY = 86400


class ExpiredDirsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = tempfile.mkdtemp(prefix="hwf-clean-")
        self.tmp = Path(self.repo) / ".hwf/tmp"
        self.tmp.mkdir(parents=True)
        self.now = time.time()
        (self.tmp / "INDEX.md").write_text(
            "| 任务标识 | 输入原文 | 调度者 | 状态 |\n"
            "| `closed-old` | x | `delivery-scheduler-a` | done |\n"
            "| `open-old` | x | `delivery-scheduler-b` | in-progress |\n"
            "| `origin-open` | x | `delivery-scheduler-c` | done（待用户关闭发起 issue） |\n"
            "| `closed-recent-file` | x | `delivery-scheduler-d` | closed |\n"
        )
        for name in ("closed-old", "open-old", "origin-open", "closed-recent-file", "orphan-old"):
            self.make(name, age_days=20)
        os.utime(self.tmp / "closed-recent-file" / "STATE.md", (self.now - DAY, self.now - DAY))

    def tearDown(self) -> None:
        shutil.rmtree(self.repo, ignore_errors=True)

    def make(self, name: str, age_days: int) -> None:
        path = self.tmp / name
        path.mkdir()
        (path / "STATE.md").write_text("x")
        stamp = self.now - age_days * DAY
        os.utime(path / "STATE.md", (stamp, stamp))
        os.utime(path, (stamp, stamp))

    def test_only_expired_closed_or_orphan_dirs(self) -> None:
        with patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset({"origin-open"})):
            names = [p.name for p in CLEAN.expired_dirs(self.repo, 10, self.now)]
        self.assertEqual(names, ["closed-old", "orphan-old"])

    def test_missing_tmp_is_empty(self) -> None:
        self.assertEqual(CLEAN.expired_dirs(tempfile.gettempdir() + "/hwf-none", 10, self.now), [])

    def test_archive_dir_is_never_expired_or_deleted(self) -> None:
        self.make("archive", age_days=40)
        with patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset({"origin-open"})):
            names = [p.name for p in CLEAN.expired_dirs(self.repo, 10, self.now)]
        self.assertNotIn("archive", names)

    def test_expired_dir_containing_nested_git_worktree_or_clone_is_preserved(self) -> None:
        """过期 .hwf/tmp 任务目录内误建嵌套 .git（worktree 文件或克隆目录）时，绝不直接 rmtree 防止代码丢失。"""
        self.make("closed-with-wt", age_days=25)
        wt = self.tmp / "closed-with-wt" / "be-wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /somewhere/.git/worktrees/be-wt\n", encoding="utf-8")
        stamp = self.now - 25 * DAY
        for p in (wt / ".git", wt, self.tmp / "closed-with-wt"):
            os.utime(p, (stamp, stamp))

        self.make("closed-with-clone", age_days=25)
        cl = self.tmp / "closed-with-clone" / "subrepo" / ".git"
        cl.mkdir(parents=True)
        for p in (cl, cl.parent, self.tmp / "closed-with-clone"):
            os.utime(p, (stamp, stamp))

        with patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset({"origin-open"})):
            rem, skipped = CLEAN.inspect_expired_dirs(self.repo, 10, self.now)
        self.assertEqual([p.name for p in rem], ["closed-old", "orphan-old"])
        self.assertEqual([(p.name, code) for p, code, _ in skipped], [
            ("closed-with-clone", "nested_git"),
            ("closed-with-wt", "nested_git"),
        ])

        # 移除嵌套 .git 后恢复正常清理放行
        (wt / ".git").unlink()
        os.utime(wt, (stamp, stamp))
        os.utime(self.tmp / "closed-with-wt", (stamp, stamp))
        with patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset({"origin-open"})):
            rem_after = [p.name for p in CLEAN.expired_dirs(self.repo, 10, self.now)]
        self.assertIn("closed-with-wt", rem_after)
        self.assertNotIn("closed-with-clone", rem_after)


class ExpiredWorktreesTest(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(os.path.realpath(tempfile.mkdtemp(prefix="hwf-clean-wt-")))
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        self.repo = base / "web-v1"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".hwf/tmp").mkdir(parents=True)
        (self.repo / ".hwf/tmp/INDEX.md").write_text(
            "| 任务标识 | 输入原文 | 调度者 | 状态 |\n"
            "| `frontend-web-v1-100` | old done | `delivery-scheduler-a` | done |\n"
            "| `frontend-web-v1-494` | active | `delivery-scheduler-b` | in-progress |\n",
            encoding="utf-8",
        )
        self.wt_root = base / "worktrees"
        self.wt_dir = self.wt_root / "web-v1"
        self.wt_dir.mkdir(parents=True)
        self.now = time.time()
        env = patch.dict(os.environ, {"HWF_WORKTREE_ROOT": str(self.wt_root)})
        env.start()
        self.addCleanup(env.stop)

    def _make_wt(self, name: str, age_days: int = 20) -> Path:
        p = self.wt_dir / name
        p.mkdir(parents=True)
        f = p / "README.md"
        f.write_text("ok", encoding="utf-8")
        stamp = self.now - age_days * DAY
        os.utime(f, (stamp, stamp))
        os.utime(p, (stamp, stamp))
        return p

    def test_reclaims_only_safe_expired_worktrees(self) -> None:
        clean_old = self._make_wt("frontend-web-v1-100-dev", age_days=20)
        active_old = self._make_wt("frontend-web-v1-494-dev", age_days=20)
        active_issue_wt = self._make_wt("issue-494-be", age_days=20)
        dirty_old = self._make_wt("frontend-web-v1-101-dirty", age_days=20)
        unpushed_old = self._make_wt("frontend-web-v1-102-unpushed", age_days=20)
        pane_busy = self._make_wt("frontend-web-v1-103-busy", age_days=20)
        unique_tmp = self._make_wt("frontend-web-v1-104-evidence", age_days=20)
        (unique_tmp / ".hwf/tmp/rec").mkdir(parents=True)
        ev = unique_tmp / ".hwf/tmp/rec/only-here.mp4"
        ev.write_bytes(b"video")
        old_stamp = self.now - 20 * DAY
        os.utime(ev, (old_stamp, old_stamp))
        os.utime(unique_tmp / ".hwf/tmp/rec", (old_stamp, old_stamp))
        os.utime(unique_tmp / ".hwf/tmp", (old_stamp, old_stamp))
        os.utime(unique_tmp, (old_stamp, old_stamp))

        standalone_clone = self._make_wt("frontend-web-v1-465-standalone", age_days=20)
        all_wts = [clean_old, active_old, active_issue_wt, dirty_old, unpushed_old, pane_busy, unique_tmp]

        def fake_list_wts(path: str):
            if path == str(standalone_clone):
                # 独立 git clone 的 entries[0][0] 是它自己，不是 self.repo 的 linked worktree
                return [(str(standalone_clone), "h", "main", False)]
            return [(str(self.repo), "h", "main", False)] + [(str(p), "h", "feat", False) for p in all_wts]

        def fake_list_terms(**_kw):
            return [{"pane_id": "w1:p1", "cwd": str(pane_busy)}]

        def fake_git(_repo: str, *args: str):
            return subprocess.CompletedProcess([], 0, "", "")

        def fake_unsaved(path: str):
            return "有未提交改动" if path == str(dirty_old) else None

        def fake_saved(path: str, _release: str):
            return None if path == str(unpushed_old) else "origin/develop"

        with (
            patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset()),
            patch.object(CLEAN._WR, "list_worktrees", side_effect=fake_list_wts),
            patch.object(CLEAN._WR, "list_terminals", side_effect=fake_list_terms),
            patch.object(CLEAN._WR, "git", side_effect=fake_git),
            patch.object(CLEAN._WR, "unsaved_reason", side_effect=fake_unsaved),
            patch.object(CLEAN._WR, "saved_ref", side_effect=fake_saved),
        ):
            picked = CLEAN.expired_worktrees(str(self.repo), 10, self.now)

        self.assertEqual(picked, [clean_old])

    def test_latest_mtime_skips_unpacked_bundles_and_caps_file_scan(self) -> None:
        task_dir = Path(self.repo) / ".hwf/tmp/heavy-task"
        task_dir.mkdir(parents=True)
        old_stamp = self.now - 15 * DAY
        fresh_stamp = self.now - DAY
        state_file = task_dir / "STATE.md"
        state_file.write_text("done", encoding="utf-8")
        os.utime(state_file, (old_stamp, old_stamp))

        # 解包目录里放了较新 mtime 的文件，latest_mtime 应跳过重型解包/缓存目录且受 max_files 上限保护。
        for skipped in ("unpacked-dmg/LookAI.app/Contents", "swift-cache/mod", "pkg.asar.unpacked/dist"):
            d = task_dir / skipped
            d.mkdir(parents=True)
            f = d / "fresh.bin"
            f.write_bytes(b"x")
            os.utime(f, (fresh_stamp, fresh_stamp))
            os.utime(d, (old_stamp, old_stamp))
        os.utime(task_dir / "unpacked-dmg/LookAI.app", (old_stamp, old_stamp))
        os.utime(task_dir / "unpacked-dmg", (old_stamp, old_stamp))
        os.utime(task_dir / "swift-cache", (old_stamp, old_stamp))
        os.utime(task_dir / "pkg.asar.unpacked", (old_stamp, old_stamp))
        os.utime(task_dir, (old_stamp, old_stamp))

        self.assertAlmostEqual(CLEAN.latest_mtime(task_dir, max_files=5), old_stamp, delta=1.0)

    def test_reclaims_cross_repo_sibling_worktrees_and_respects_sibling_index(self) -> None:
        be_repo = self.repo.parent / "member-be"
        (be_repo / ".git").mkdir(parents=True)
        (be_repo / ".hwf/tmp").mkdir(parents=True)
        (be_repo / ".hwf/tmp/INDEX.md").write_text(
            "| 任务标识 | 输入原文 | 调度者 | 状态 |\n"
            "| `backend-member-be-200` | old done | `delivery-scheduler-a` | done |\n"
            "| `backend-member-be-501` | active | `delivery-scheduler-b` | in-progress |\n",
            encoding="utf-8",
        )
        be_wt_dir = self.wt_root / "member-be"
        be_wt_dir.mkdir(parents=True)
        old_stamp = self.now - 20 * DAY

        def make_be_wt(name: str) -> Path:
            p = be_wt_dir / name
            p.mkdir(parents=True)
            f = p / "main.go"
            f.write_text("package main\n", encoding="utf-8")
            os.utime(f, (old_stamp, old_stamp))
            os.utime(p, (old_stamp, old_stamp))
            return p

        expired_be = make_be_wt("issue-200-api")
        active_be = make_be_wt("issue-501-api")
        active_from_primary = make_be_wt("issue-494-api")

        def fake_list_wts(path: str):
            if "member-be" in path:
                return [(str(be_repo), "h", "main", False),
                        (str(expired_be), "h", "feat/200", False),
                        (str(active_be), "h", "feat/501", False),
                        (str(active_from_primary), "h", "feat/494", False)]
            return [(str(self.repo), "h", "main", False)]

        with (
            patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset()),
            patch.object(CLEAN._WR, "list_worktrees", side_effect=fake_list_wts),
            patch.object(CLEAN._WR, "list_terminals", return_value=[]),
            patch.object(CLEAN._WR, "git", return_value=subprocess.CompletedProcess([], 0, "", "")),
            patch.object(CLEAN._WR, "unsaved_reason", return_value=None),
            patch.object(CLEAN._WR, "saved_ref", return_value="origin/develop"),
        ):
            pairs = CLEAN.expired_worktrees_with_repos(str(self.repo), 10, self.now)

        self.assertEqual(pairs, [(expired_be, str(be_repo))])

    def test_strips_only_known_regenerable_caches_and_reports_skipped_summary(self) -> None:
        cache_blocked = self._make_wt("frontend-web-v1-105-cache-only", age_days=20)
        (cache_blocked / ".cache" / "vite").mkdir(parents=True)
        (cache_blocked / ".cache" / "vite" / "dep.js").write_text("x", encoding="utf-8")
        (cache_blocked / "tsconfig.tsbuildinfo").write_text("{}", encoding="utf-8")
        old_stamp = self.now - 20 * DAY
        for p in (
            cache_blocked / ".cache" / "vite" / "dep.js",
            cache_blocked / ".cache" / "vite",
            cache_blocked / ".cache",
            cache_blocked / "tsconfig.tsbuildinfo",
            cache_blocked,
        ):
            os.utime(p, (old_stamp, old_stamp))

        source_blocked = self._make_wt("frontend-web-v1-106-real-untracked", age_days=20)
        (source_blocked / "src").mkdir(parents=True)
        (source_blocked / "src" / "draft.ts").write_text("export const x = 1\n", encoding="utf-8")
        for p in (source_blocked / "src" / "draft.ts", source_blocked / "src", source_blocked):
            os.utime(p, (old_stamp, old_stamp))

        all_wts = [cache_blocked, source_blocked]
        stripped_paths: set[str] = set()

        def fake_list_wts(_path: str):
            return [(str(self.repo), "h", "main", False)] + [(str(p), "h", "feat", False) for p in all_wts]

        def fake_git(path: str, *args: str):
            if args[:3] == ("ls-files", "--others", "--exclude-standard"):
                if path == str(cache_blocked):
                    if not (cache_blocked / "tsconfig.tsbuildinfo").exists() and not (cache_blocked / ".cache").exists():
                        return subprocess.CompletedProcess([], 0, "", "")
                    return subprocess.CompletedProcess([], 0, ".cache/vite/dep.js\0tsconfig.tsbuildinfo\0", "")
                if path == str(source_blocked):
                    return subprocess.CompletedProcess([], 0, "src/draft.ts\0.cache/vite/dep.js\0", "")
            return subprocess.CompletedProcess([], 0, "", "")

        def fake_unsaved(path: str):
            if path == str(cache_blocked):
                if (cache_blocked / "tsconfig.tsbuildinfo").exists() or (cache_blocked / ".cache").exists():
                    return "有未跟踪文件"
                stripped_paths.add(path)
                return None
            if path == str(source_blocked):
                return "有未跟踪文件"
            return None

        with (
            patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset()),
            patch.object(CLEAN._WR, "list_worktrees", side_effect=fake_list_wts),
            patch.object(CLEAN._WR, "list_terminals", return_value=[]),
            patch.object(CLEAN._WR, "git", side_effect=fake_git),
            patch.object(CLEAN._WR, "unsaved_reason", side_effect=fake_unsaved),
            patch.object(CLEAN._WR, "saved_ref", return_value="origin/develop"),
        ):
            # dry-run 模式不删除缓存文件，但识别 cache_blocked 可回收、source_blocked 保留
            dry_rm, dry_skip = CLEAN.inspect_worktrees(str(self.repo), 10, self.now, strip_caches=False)
            self.assertEqual([p for p, _ in dry_rm], [cache_blocked])
            self.assertTrue((cache_blocked / "tsconfig.tsbuildinfo").exists())
            self.assertEqual(len(dry_skip), 1)
            self.assertEqual(dry_skip[0][1], "unsaved")
            self.assertIn("src/draft.ts", dry_skip[0][2])

            # 真实清理模式会剥离纯缓存未跟踪文件并放行回收，同时绝不动 source_blocked 里的任何文件
            real_rm, real_skip = CLEAN.inspect_worktrees(str(self.repo), 10, self.now, strip_caches=True)
            self.assertEqual([p for p, _ in real_rm], [cache_blocked])
            self.assertFalse((cache_blocked / "tsconfig.tsbuildinfo").exists())
            self.assertFalse((cache_blocked / ".cache").exists())
            self.assertTrue((source_blocked / "src" / "draft.ts").exists())
            self.assertIn(str(cache_blocked), stripped_paths)
            summary_lines = CLEAN.format_skipped_summary(real_skip)
            self.assertTrue(any("skipped worktrees (total=1): unsaved=1" in ln for ln in summary_lines))
            self.assertTrue(any("src/draft.ts" in ln for ln in summary_lines))

    def test_closed_issue_expired_unpushed_worktree_exports_patch_and_reclaims(self) -> None:
        # INDEX.md 中已标记 done 的 issue #100，若远端分支已被删（saved_ref=None）且 >= 14 天干净未占用：
        # dry-run 允许回收但不写补丁；真实清理时先导出 patch 到 .hwf/tmp/archive/worktree-patches/ 再回收。
        closed_old = self._make_wt("frontend-web-v1-100-old-branch", age_days=20)
        closed_young = self._make_wt("frontend-web-v1-100-young", age_days=11)
        unknown_old = self._make_wt("frontend-web-v1-999-unknown", age_days=20)
        all_wts = [closed_old, closed_young, unknown_old]

        def fake_list_wts(_path: str):
            return [(str(self.repo), "h", "main", False)] + [(str(p), "a" * 40, "feat/x", False) for p in all_wts]

        def fake_git(path: str, *args: str):
            if args == ("rev-parse", "HEAD"):
                return subprocess.CompletedProcess([], 0, "a" * 40 + "\n", "")
            if args == ("merge-base", "HEAD", "origin/develop"):
                return subprocess.CompletedProcess([], 0, "c" * 40 + "\n", "")
            if args[0] == "format-patch":
                return subprocess.CompletedProcess([], 0, "From aaa Mon Sep 17 00:00:00 2001\ndiff --git a/x b/x\n", "")
            return subprocess.CompletedProcess([], 0, "", "")

        with (
            patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset()),
            patch.object(CLEAN._WR, "list_worktrees", side_effect=fake_list_wts),
            patch.object(CLEAN._WR, "list_terminals", return_value=[]),
            patch.object(CLEAN._WR, "git", side_effect=fake_git),
            patch.object(CLEAN._WR, "unsaved_reason", return_value=None),
            patch.object(CLEAN._WR, "saved_ref", return_value=None),
        ):
            dry_rm, dry_skip = CLEAN.inspect_worktrees(str(self.repo), 10, self.now, strip_caches=False)
            self.assertEqual([p for p, _ in dry_rm], [closed_old])
            self.assertEqual(
                {p: reason for p, reason, _ in dry_skip},
                {closed_young: "head_not_in_remote", unknown_old: "head_not_in_remote"},
            )
            patch_dir = self.repo / ".hwf/tmp/archive/worktree-patches"
            self.assertFalse(patch_dir.exists())

            real_rm, real_skip = CLEAN.inspect_worktrees(str(self.repo), 10, self.now, strip_caches=True)
            self.assertEqual([p for p, _ in real_rm], [closed_old])
            self.assertEqual(len(real_skip), 2)
            patches = list(patch_dir.glob("*.patch"))
            self.assertEqual(len(patches), 1)
            self.assertIn("frontend-web-v1-100-old-branch", patches[0].name)
            self.assertIn("diff --git a/x b/x", patches[0].read_text(encoding="utf-8"))

    def test_unnumbered_ancient_unpushed_worktree_over_30_days_exports_patch_and_reclaims(self) -> None:
        ancient_unnumbered = self._make_wt("feat-legacy-blob-20261015", age_days=35)
        recent_unnumbered = self._make_wt("feat-recent-experiment", age_days=20)
        ancient_dirty = self._make_wt("feat-recovery-pg-tests", age_days=40)
        all_wts = [ancient_unnumbered, recent_unnumbered, ancient_dirty]

        def fake_list_wts(_path: str):
            return [(str(self.repo), "h", "main", False)] + [(str(p), "b" * 40, "feat/old", False) for p in all_wts]

        def fake_git(_path: str, *args: str):
            if args == ("rev-parse", "HEAD"):
                return subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
            if args == ("merge-base", "HEAD", "origin/develop"):
                return subprocess.CompletedProcess([], 0, "c" * 40 + "\n", "")
            if args[0] == "format-patch":
                return subprocess.CompletedProcess([], 0, "From bbb Mon Sep 17 00:00:00 2001\ndiff --git a/y b/y\n", "")
            return subprocess.CompletedProcess([], 0, "", "")

        def fake_unsaved(path: str):
            return "有未提交改动" if path == str(ancient_dirty) else None

        with (
            patch.object(CLEAN.DISCOVERY, "open_origin_tasks", return_value=frozenset()),
            patch.object(CLEAN._WR, "list_worktrees", side_effect=fake_list_wts),
            patch.object(CLEAN._WR, "list_terminals", return_value=[]),
            patch.object(CLEAN._WR, "git", side_effect=fake_git),
            patch.object(CLEAN._WR, "unsaved_reason", side_effect=fake_unsaved),
            patch.object(CLEAN._WR, "saved_ref", return_value=None),
        ):
            real_rm, real_skip = CLEAN.inspect_worktrees(str(self.repo), 10, self.now, strip_caches=True)
            self.assertEqual([p for p, _ in real_rm], [ancient_unnumbered])
            self.assertEqual(
                {p: reason for p, reason, _ in real_skip},
                {recent_unnumbered: "head_not_in_remote", ancient_dirty: "unsaved"},
            )
            patch_dir = self.repo / ".hwf/tmp/archive/worktree-patches"
            patches = list(patch_dir.glob("*feat-legacy-blob-20261015*.patch"))
            self.assertEqual(len(patches), 1)

    def test_latest_mtime_stops_walking_subtrees_once_max_files_reached(self) -> None:
        root = Path(self.repo) / ".hwf/tmp/huge-tree"
        root.mkdir(parents=True)
        old_stamp = self.now - 20 * DAY
        fresh_stamp = self.now - DAY
        for i in range(6):
            f = root / f"f{i}.txt"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (old_stamp, old_stamp))
        deep = root / "sub_a" / "sub_b" / "sub_c"
        deep.mkdir(parents=True)
        deep_file = deep / "later.txt"
        deep_file.write_text("y", encoding="utf-8")
        os.utime(deep_file, (fresh_stamp, fresh_stamp))
        for d in (deep, root / "sub_a" / "sub_b", root / "sub_a", root):
            os.utime(d, (old_stamp, old_stamp))

        # 顶层已有 6 个文件，max_files=3 应在顶层即停止，不再下钻 sub_a/sub_b/sub_c。
        self.assertAlmostEqual(CLEAN.latest_mtime(root, max_files=3), old_stamp, delta=1.0)

    def test_directory_cache_entry_with_trailing_slash_is_stripped_without_following_symlink(self) -> None:
        wt = self._make_wt("frontend-web-v1-109-dir-cache", age_days=20)
        outside = Path(self.repo).parent / "outside-keep"
        outside.mkdir(parents=True)
        secret = outside / "keep.txt"
        secret.write_text("important", encoding="utf-8")
        (wt / ".cache").symlink_to(outside)
        (wt / ".vite").mkdir()
        (wt / ".vite" / "dep.js").write_text("x", encoding="utf-8")

        with patch.object(CLEAN._WR, "unsaved_reason", return_value=None):
            ok = CLEAN._strip_known_cache_paths(str(wt), [".cache/", ".vite/"])
        self.assertTrue(ok)
        self.assertFalse((wt / ".cache").exists() or (wt / ".cache").is_symlink())
        self.assertFalse((wt / ".vite").exists())
        # 软链目标目录及文件必须毫发无损。
        self.assertTrue(secret.is_file())

    def test_orphan_node_modules_temp_dirs_reclaimed_only_when_expired_and_idle(self) -> None:
        expired_orphan = self._make_wt(".node-modules-631-pretest.old", age_days=15)
        recent_orphan = self._make_wt(".node-modules-632-pretest.new", age_days=2)
        busy_orphan = self._make_wt(".node-modules-633-pretest.busy", age_days=15)
        other_non_git = self._make_wt("random-non-git-shell", age_days=25)

        panes = [{"pane_id": "w1:p2", "cwd": str(busy_orphan)}]
        rm, skipped = CLEAN.inspect_orphan_temp_dirs(10, self.now, panes=panes)
        self.assertEqual(rm, [expired_orphan])
        self.assertEqual(
            {p: cat for p, cat, _ in skipped},
            {recent_orphan: "recent", busy_orphan: "pane_busy"},
        )
        self.assertNotIn(other_non_git, rm)
        self.assertNotIn(other_non_git, [p for p, _, _ in skipped])

    def test_main_stops_worktree_processes_before_remove_and_prunes_orphans(self) -> None:
        import contextlib, io

        wt_ok = self._make_wt("frontend-web-v1-110-ok", age_days=20)
        wt_stuck = self._make_wt("frontend-web-v1-111-stuck", age_days=20)
        removed_cmds: list[tuple[str, ...]] = []
        stop_calls: list[tuple[list[str], bool]] = []
        orphan_calls: list[tuple[str, bool]] = []

        def fake_stop_roots(roots, ports=(), *, dry_run=False, quiet_empty=False):
            stop_calls.append((list(roots), dry_run))
            if str(wt_stuck) in roots:
                return False, ["RESIDUE: pid=999 ports=[] still running"]
            return True, ["stop: pid=888 ports=[] cmd=node --test"]

        def fake_prune_orphans(root, *, dry_run=False):
            orphan_calls.append((root, dry_run))
            return True, ["stop orphan: pid=777 missing_worktree=/tmp/gone cmd=node --test"]

        def fake_git(_repo: str, *args: str):
            removed_cmds.append(args)
            return subprocess.CompletedProcess([], 0, "", "")

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(CLEAN, "expired_dirs", return_value=[]),
            patch.object(CLEAN, "inspect_worktrees", return_value=([(wt_ok, str(self.repo)), (wt_stuck, str(self.repo))], [])),
            patch.object(CLEAN, "inspect_orphan_temp_dirs", return_value=([], [])),
            patch.object(CLEAN._WR, "git", side_effect=fake_git),
            patch.object(CLEAN._STS, "stop_roots", side_effect=fake_stop_roots),
            patch.object(CLEAN._STS, "prune_orphan_worktrees", side_effect=fake_prune_orphans),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = CLEAN.main([str(self.repo)])

        # wt_ok 停进程成功并删除；wt_stuck 残留进程未退出，拒绝删除并令整体退出码为 1
        self.assertEqual(rc, 1)
        self.assertEqual(stop_calls, [([str(wt_ok)], False), ([str(wt_stuck)], False)])
        self.assertIn(("worktree", "remove", "--force", str(wt_ok)), removed_cmds)
        self.assertNotIn(("worktree", "remove", "--force", str(wt_stuck)), removed_cmds)
        self.assertEqual(orphan_calls, [(str(self.wt_root), False)])
        self.assertIn("stop orphan: pid=777", stdout.getvalue())
        self.assertIn("残留进程未退出", stderr.getvalue())

    def test_main_dry_run_previews_worktree_and_orphan_process_cleanup(self) -> None:
        import contextlib, io

        wt_ok = self._make_wt("frontend-web-v1-112-dry", age_days=20)
        stop_calls: list[tuple[list[str], bool]] = []
        orphan_calls: list[tuple[str, bool]] = []

        def fake_stop_roots(roots, ports=(), *, dry_run=False, quiet_empty=False):
            stop_calls.append((list(roots), dry_run))
            return True, ["would stop: pid=888 ports=[] cmd=node --test"]

        def fake_prune_orphans(root, *, dry_run=False):
            orphan_calls.append((root, dry_run))
            return True, ["would stop orphan: pid=777 missing_worktree=/tmp/gone cmd=node --test"]

        stdout = io.StringIO()
        with (
            patch.object(CLEAN, "expired_dirs", return_value=[]),
            patch.object(CLEAN, "inspect_worktrees", return_value=([(wt_ok, str(self.repo))], [])),
            patch.object(CLEAN, "inspect_orphan_temp_dirs", return_value=([], [])),
            patch.object(CLEAN._WR, "git") as mock_git,
            patch.object(CLEAN._STS, "stop_roots", side_effect=fake_stop_roots),
            patch.object(CLEAN._STS, "prune_orphan_worktrees", side_effect=fake_prune_orphans),
            contextlib.redirect_stdout(stdout),
        ):
            rc = CLEAN.main([str(self.repo), "--dry-run"])

        self.assertEqual(rc, 0)
        self.assertEqual(stop_calls, [([str(wt_ok)], True)])
        self.assertEqual(orphan_calls, [(str(self.wt_root), True)])
        mock_git.assert_not_called()
        self.assertIn("would stop: pid=888", stdout.getvalue())
        self.assertIn("would stop orphan: pid=777", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
