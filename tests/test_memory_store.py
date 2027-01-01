"""共用长期记忆库受控读写、体检回滚、Git 同步与撤回恢复单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core import memory as MEM


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )
    return res.stdout.strip()


def _install_fake_memory_scripts(root: Path, *, lint_fail: bool = False) -> None:
    """在临时记忆仓放入贴近真实契约的 memory-lint.py 与 memory-sync.py（不依赖宿主机目录）。"""
    lint_body = textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import argparse, json, re, sys
        from pathlib import Path
        ROOT = Path(__file__).resolve().parent
        ap = argparse.ArgumentParser()
        ap.add_argument("--project", action="append")
        ap.add_argument("--json", action="store_true")
        opts = ap.parse_args()
        if {lint_fail!r}:
            out = {{"ok": False, "errors": ["simulated lint failure"], "warnings": []}}
            print(json.dumps(out) if opts.json else "simulated lint failure")
            sys.exit(1)
        errors, warnings = [], []
        projects = opts.project or [
            d.name for d in sorted(ROOT.iterdir())
            if d.is_dir() and not d.name.startswith(".") and (d / "MEMORY.md").is_file()
        ]
        for proj in projects:
            pdir = ROOT / proj
            idx = (pdir / "MEMORY.md").read_text(encoding="utf-8")
            idx_files = re.findall(r"\\(([^)]+\\.md)\\)", idx)
            disk_files = sorted(f.name for f in pdir.glob("*.md") if f.name != "MEMORY.md")
            if set(idx_files) != set(disk_files):
                errors.append(f"{{proj}} index mismatch: idx={{idx_files}} disk={{disk_files}}")
            if len(idx_files) != len(set(idx_files)):
                errors.append(f"{{proj}} duplicate index entries")
            for fn in disk_files:
                txt = (pdir / fn).read_text(encoding="utf-8")
                if not txt.startswith("---\\n"):
                    errors.append(f"{{proj}}/{{fn}} missing frontmatter")
                if "created_by: agy\\n" in txt or "updated_by: agy\\n" in txt:
                    errors.append(f"{{proj}}/{{fn}} banned author alias agy")
        out = {{"ok": not errors, "errors": errors, "warnings": warnings}}
        print(json.dumps(out, ensure_ascii=False) if opts.json else ("ok" if not errors else "; ".join(errors)))
        sys.exit(1 if errors else 0)
    """)
    sync_body = textwrap.dedent("""\
        #!/usr/bin/env python3
        import argparse, subprocess, sys
        from pathlib import Path
        ROOT = Path(__file__).resolve().parent
        ap = argparse.ArgumentParser()
        ap.add_argument("-m", "--message", default="")
        ap.add_argument("--path", action="append", default=[])
        ap.add_argument("--remote", default="origin")
        opts = ap.parse_args()
        lint = subprocess.run([sys.executable, str(ROOT / "memory-lint.py")], capture_output=True, text=True)
        if lint.returncode != 0:
            print(lint.stdout + lint.stderr, file=sys.stderr)
            sys.exit(1)
        def git(*args, check=True):
            r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
            if check and r.returncode != 0:
                print((r.stderr or r.stdout).strip(), file=sys.stderr)
                sys.exit(1)
            return r
        st = git("status", "--porcelain", *(("--", *opts.path) if opts.path else ())).stdout.strip()
        if st:
            git("add", *(("--", *opts.path) if opts.path else ("-A",)))
            if git("diff", "--cached", "--quiet", check=False).returncode != 0:
                git("commit", "-m", opts.message or "sync")
        branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        git("push", opts.remote, branch)
        sha = git("rev-parse", "--short", "HEAD").stdout.strip()
        print(f"已提交并推送：{opts.remote}/{branch} @ {sha}")
    """)
    (root / "memory-lint.py").write_text(lint_body, encoding="utf-8")
    (root / "memory-sync.py").write_text(sync_body, encoding="utf-8")


class MemoryStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def _init_git_memory_repo(self) -> tuple[Path, Path]:
        bare = self.base / "remote.git"
        _git(self.base, "init", "--bare", "-b", "main", str(bare))
        mem = self.base / "memory"
        _git(self.base, "init", "-b", "main", str(mem))
        _git(mem, "config", "user.name", "Test User")
        _git(mem, "config", "user.email", "test@example.com")
        _git(mem, "remote", "add", "origin", str(bare))
        (mem / "_global").mkdir()
        (mem / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")
        (mem / "web-mono").mkdir()
        (mem / "web-mono" / "MEMORY.md").write_text(
            "# web-mono Memory\n\n- [旧规则](existing-rule.md) — 保留原创建者校验\n",
            encoding="utf-8",
        )
        (mem / "web-mono" / "existing-rule.md").write_text(
            "---\nname: existing-rule\ndescription: 保留原创建者校验\nmetadata:\n"
            "  type: project\n  created_by: codex\n  updated_by: codex\n"
            "  anchors:\n    - src/keep.ts\n---\n\n原始正文。\n",
            encoding="utf-8",
        )
        _install_fake_memory_scripts(mem)
        _git(mem, "add", "-A")
        _git(mem, "commit", "-m", "init memory")
        _git(mem, "push", "-u", "origin", "main")
        return mem, bare

    def test_unavailable_when_missing_empty_or_disabled(self) -> None:
        missing = self.base / "does-not-exist"
        empty = self.base / "empty-dir"
        empty.mkdir()

        for root in (None, missing, empty):
            self.assertFalse(MEM.is_available(root))
            for fn in (
                lambda r=root: MEM.list_memory(r),
                lambda r=root: MEM.read_memory(r, project="_global", filename="a.md"),
                lambda r=root: MEM.save_memory(
                    r, project="_global", filename="a.md", title="测试", summary="摘要", content="正文",
                ),
                lambda r=root: MEM.delete_memory(r, project="_global", filename="a.md"),
            ):
                res = fn()
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "memory_unavailable")
                self.assertIn("未接入可用的长期记忆系统", res["detail"])

        # 显式空串表示禁用
        self.assertIsNone(MEM.resolve_memory_root(""))

    def test_minimal_local_directory_without_git_supports_full_crud(self) -> None:
        local = self.base / "local-mem"
        (local / "_global").mkdir(parents=True)
        (local / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")
        self.assertTrue(MEM.is_available(local))

        saved = MEM.save_memory(
            local,
            project="_global",
            filename="reply-style",
            title="沟通偏好",
            summary="回复尽量直接说结论",
            content="2026-12-28：所有技术回复先给结论再展开。",
            entry_type="user",
            author="agy",
        )
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["action"], "created")
        self.assertEqual(saved["file"], "reply-style.md")
        self.assertFalse(saved["synced"])
        self.assertEqual(saved["sync_detail"], "local_only")

        read_back = MEM.read_memory(local, project="_global", filename="reply-style.md")
        self.assertTrue(read_back["ok"])
        self.assertEqual(read_back["created_by"], "antigravity")  # agy 自动规范化
        self.assertEqual(read_back["updated_by"], "antigravity")
        self.assertIn("先给结论", read_back["body"])

        listed = MEM.list_memory(local, project="_global", query="结论")
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["entries"]), 1)
        self.assertEqual(len(listed["matches"]), 1)

        deleted = MEM.delete_memory(local, project="_global", filename="reply-style.md")
        self.assertTrue(deleted["ok"])
        self.assertFalse((local / "_global" / "reply-style.md").exists())
        self.assertNotIn("reply-style.md", (local / "_global" / "MEMORY.md").read_text(encoding="utf-8"))

    def test_git_backed_memory_save_update_delete_and_push_only_target_paths(self) -> None:
        mem, bare = self._init_git_memory_repo()
        # 在工作区放一个其他 Agent 未提交的无关文件，验证 --path 不会误提交它
        (mem / "_global" / "untracked-other.tmp").write_text("wip", encoding="utf-8")

        created = MEM.save_memory(
            mem,
            project="web-mono",
            filename="build-cache-rule.md",
            title="构建缓存规则",
            summary="切换构建配置后必须清缓存并按原口径校验产物",
            content="2026-12-28：迁入 monorepo 时曾因旧缓存导致产物校验口径变化，后续不得擅自更改产物检查逻辑。",
            entry_type="feedback",
            author="pi",
        )
        self.assertTrue(created["ok"], created)
        self.assertTrue(created["synced"])
        self.assertEqual(created["action"], "created")
        # 远端 bare 仓库已收到新提交且未夹带无关文件
        remote_files = _git(bare, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertIn("web-mono/build-cache-rule.md", remote_files)
        self.assertNotIn("_global/untracked-other.tmp", remote_files)

        # 更新已有条目：保留 created_by=codex 与 anchors，剥离误塞入的 frontmatter
        updated = MEM.save_memory(
            mem,
            project="web-mono",
            filename="existing-rule.md",
            title="旧规则（已补充）",
            summary="补充新约束并保留原创建者",
            content="---\nname: dup\n---\n\n2026-12-28：更新后的正文。",
            entry_type="project",
            author="omp",
        )
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["action"], "updated")
        self.assertTrue(updated["synced"])
        after = MEM.read_memory(mem, project="web-mono", filename="existing-rule.md")
        self.assertEqual(after["created_by"], "codex")
        self.assertEqual(after["updated_by"], "omp")
        self.assertEqual(after["anchors"], ["src/keep.ts"])
        self.assertEqual(after["body"], "2026-12-28：更新后的正文。")
        idx_text = (mem / "web-mono" / "MEMORY.md").read_text(encoding="utf-8")
        self.assertEqual(idx_text.count("(existing-rule.md)"), 1)

        # 删除条目并推送
        deleted = MEM.delete_memory(mem, project="web-mono", filename="build-cache-rule.md")
        self.assertTrue(deleted["ok"], deleted)
        self.assertTrue(deleted["synced"])
        remote_after = _git(bare, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertNotIn("web-mono/build-cache-rule.md", remote_after)

    def test_lint_failure_rolls_back_dirty_writes_cleanly(self) -> None:
        mem, _ = self._init_git_memory_repo()
        _install_fake_memory_scripts(mem, lint_fail=True)

        res = MEM.save_memory(
            mem,
            project="brand-new-proj",
            filename="bad-entry.md",
            title="会失败的条目",
            summary="验证失败回滚",
            content="测试正文",
            create_project=True,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "lint_failed")
        # 新建目录与文件均已干净回滚
        self.assertFalse((mem / "brand-new-proj").exists())

    def test_push_failure_keeps_local_file_and_reports_sync_warning(self) -> None:
        mem, _ = self._init_git_memory_repo()
        _git(mem, "remote", "set-url", "origin", str(self.base / "broken-remote.git"))

        res = MEM.save_memory(
            mem,
            project="web-mono",
            filename="offline-note.md",
            title="离线记录",
            summary="断网时先落盘不丢失",
            content="2026-12-28：断网期间记录。",
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["synced"])
        self.assertIn("推送失败", res["sync_warning"])
        self.assertTrue((mem / "web-mono" / "offline-note.md").is_file())

    def test_security_size_and_project_existence_guards(self) -> None:
        mem, _ = self._init_git_memory_repo()

        # 路径穿越、保留名与 MEMORY.md 均被拒
        for bad_proj in ("../etc", "frontend/web-mono", "skills", ".git"):
            r = MEM.save_memory(mem, project=bad_proj, filename="a.md", title="t", summary="s", content="c")
            self.assertEqual(r["error"], "invalid_project")
        for bad_fn in ("MEMORY.md", "memory.md", "../a.md", "sub/a.md", "带空格.md"):
            r = MEM.save_memory(mem, project="web-mono", filename=bad_fn, title="t", summary="s", content="c")
            self.assertEqual(r["error"], "invalid_filename")

        # 单条超过 6KB 硬上限拒绝落盘
        huge = MEM.save_memory(
            mem, project="web-mono", filename="huge.md", title="超大", summary="超限测试", content="x" * 7000,
        )
        self.assertFalse(huge["ok"])
        self.assertEqual(huge["error"], "entry_too_large")
        self.assertFalse((mem / "web-mono" / "huge.md").exists())

        # 未知新项目默认拒绝并给出已有项目清单；显式 create_project=True 或命中已知仓名时放行
        unknown = MEM.save_memory(
            mem, project="typo-repo", filename="a.md", title="t", summary="s", content="c",
        )
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"], "project_not_found")
        self.assertIn("web-mono", unknown["existing_projects"])

        allowed = MEM.save_memory(
            mem, project="new-known-repo", filename="a.md", title="已知仓首条", summary="惰性建库",
            content="2026-12-28：首次写入。", known_repo_projects=["new-known-repo"],
        )
        self.assertTrue(allowed["ok"], allowed)
        self.assertTrue((mem / "new-known-repo" / "MEMORY.md").is_file())

    def test_rollback_memory_change_covers_create_update_delete_and_conflict(self) -> None:
        mem, _ = self._init_git_memory_repo()

        # 1. 新建项目与条目后撤回：连带空目录清理
        c = MEM.save_memory(
            mem, project="temp-proj", filename="tmp-note.md", title="临时记忆",
            summary="撤回测试", content="误发内容", create_project=True,
        )
        self.assertTrue(c["ok"])
        done, line = MEM.rollback_memory_change(c["rollback_token"])
        self.assertTrue(done)
        self.assertIn("删除刚才新建的记忆", line)
        self.assertFalse((mem / "temp-proj").exists())

        # 2. 更新后撤回：恢复原内容与原索引行
        orig = (mem / "web-mono" / "existing-rule.md").read_text(encoding="utf-8")
        u = MEM.save_memory(
            mem, project="web-mono", filename="existing-rule.md", title="改坏了",
            summary="新摘要", content="改坏的正文",
        )
        self.assertTrue(u["ok"])
        done, line = MEM.rollback_memory_change(u["rollback_token"])
        self.assertTrue(done)
        self.assertIn("恢复更新前的记忆内容", line)
        self.assertEqual((mem / "web-mono" / "existing-rule.md").read_text(encoding="utf-8"), orig)
        self.assertIn("- [旧规则](existing-rule.md)", (mem / "web-mono" / "MEMORY.md").read_text(encoding="utf-8"))

        # 3. 写入后被别人改过：拒绝盲目覆盖
        u2 = MEM.save_memory(
            mem, project="web-mono", filename="existing-rule.md", title="第二次改",
            summary="第二次摘要", content="第二次正文",
        )
        (mem / "web-mono" / "existing-rule.md").write_text("外部并发修改", encoding="utf-8")
        done, line = MEM.rollback_memory_change(u2["rollback_token"])
        self.assertTrue(done)
        self.assertIn("已有其他修改", line)
        self.assertEqual((mem / "web-mono" / "existing-rule.md").read_text(encoding="utf-8"), "外部并发修改")

        # 4. 删除后撤回：恢复原文件与索引行
        (mem / "web-mono" / "existing-rule.md").write_text(orig, encoding="utf-8")
        d = MEM.delete_memory(mem, project="web-mono", filename="existing-rule.md")
        self.assertTrue(d["ok"])
        self.assertFalse((mem / "web-mono" / "existing-rule.md").exists())
        done, line = MEM.rollback_memory_change(d["rollback_token"])
        self.assertTrue(done)
        self.assertIn("恢复刚才删除的记忆", line)
        self.assertEqual((mem / "web-mono" / "existing-rule.md").read_text(encoding="utf-8"), orig)

    def test_clean_anchors_preserves_hidden_dotdir_and_blocks_parent_traversal(self) -> None:
        cleaned = MEM._clean_anchors([
            ".ai/project-rules.md",
            "./.github/workflows/ci.yml",
            "../escape.txt",
            "AGENTS.md",
        ])
        self.assertEqual(cleaned, [".ai/project-rules.md", ".github/workflows/ci.yml", "AGENTS.md"])

    def test_dual_layer_routes_projects_to_team_and_keeps_global_personal(self) -> None:
        personal = self.base / "personal-mem"
        (personal / "_global").mkdir(parents=True)
        (personal / "_global" / "MEMORY.md").write_text("# Global Memory\n", encoding="utf-8")

        team = self.base / "team-mem"
        (team / "web-mono").mkdir(parents=True)
        (team / "web-mono" / "MEMORY.md").write_text(
            "# web-mono Memory\n\n- [团队坑](team-tip.md) — 团队共享避坑\n",
            encoding="utf-8",
        )
        (team / "web-mono" / "team-tip.md").write_text(
            MEM.render_entry(
                name="team-tip",
                description="团队共享避坑",
                entry_type="project",
                created_by="codex",
                updated_by="codex",
                body="2027-01-01：团队共享正文。",
            ),
            encoding="utf-8",
        )

        listed = MEM.list_memory(personal, team_root=team)
        self.assertTrue(listed["ok"])
        by_name = {r["project"]: r for r in listed["projects"]}
        self.assertEqual(by_name["_global"]["scope"], "personal")
        self.assertEqual(by_name["web-mono"]["scope"], "team")

        # 写 _global 只落个人仓，绝不落团队仓
        saved_g = MEM.save_memory(
            personal, team_root=team, project="_global", filename="my-style.md",
            title="个人风格", summary="只留本机", content="2027-01-01：个人习惯。", entry_type="user",
        )
        self.assertTrue(saved_g["ok"] and saved_g["scope"] == "personal", saved_g)
        self.assertTrue((personal / "_global" / "my-style.md").is_file())
        self.assertFalse((team / "_global").exists())

        # 写 web-mono 自动落团队仓，不污染个人仓
        saved_p = MEM.save_memory(
            personal, team_root=team, project="web-mono", filename="new-pitfall.md",
            title="新避坑", summary="团队同步", content="2027-01-01：团队新坑。", entry_type="project",
        )
        self.assertTrue(saved_p["ok"] and saved_p["scope"] == "team", saved_p)
        self.assertTrue((team / "web-mono" / "new-pitfall.md").is_file())
        self.assertFalse((personal / "web-mono").exists())

        # 纯团队仓（未装个人记忆库）下：项目读写与撤回正常，试图写 _global 明确报错
        read_team = MEM.read_memory(None, team_root=team, project="web-mono", filename="new-pitfall.md")
        self.assertTrue(read_team["ok"] and read_team["scope"] == "team")
        deny_g = MEM.save_memory(
            None, team_root=team, project="_global", filename="x.md",
            title="t", summary="s", content="c",
        )
        self.assertFalse(deny_g["ok"])
        self.assertEqual(deny_g["error"], "personal_memory_unavailable")
        self.assertFalse((team / "_global").exists())

        done, msg = MEM.rollback_memory_change(saved_p["rollback_token"])
        self.assertTrue(done and "删除刚才新建的记忆" in msg, msg)
        self.assertFalse((team / "web-mono" / "new-pitfall.md").exists())


if __name__ == "__main__":
    unittest.main()
