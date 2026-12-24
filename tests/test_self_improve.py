#!/usr/bin/env python3
"""L3 受控自改与自动 MR 引擎（self-improve.py）安全红线与闭环单测。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SI = _load("self_improve_test", "self-improve.py")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r


def _init_mini_team_up_repo(root: Path) -> Path:
    repo = root / "dev-team-up"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# team-up\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / "verification").mkdir()
    (repo / "evals").mkdir()
    (repo / "scripts" / "role_config.py").write_text("import sys; print('[已同步]'); sys.exit(0)\n", encoding="utf-8")
    (repo / "scripts" / "eval-harness.py").write_text("import sys; print('Eval OK'); sys.exit(0)\n", encoding="utf-8")
    (repo / "evals" / "baseline.json").write_text("{}\n", encoding="utf-8")
    (repo / "verification" / "run_all.py").write_text("import sys; print('36/36'); sys.exit(0)\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class SelfImproveTests(unittest.TestCase):
    def test_refuses_to_modify_readonly_hwf_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-si-guard-") as tmp:
            fake_hwf = Path(tmp) / ".hwf"
            fake_hwf.mkdir()
            _git(fake_hwf, "init", "-b", "main")
            with self.assertRaises(SI.SelfImproveError) as ctx:
                SI.assert_safe_dev_repo(fake_hwf, hwf_home=fake_hwf)
            self.assertIn("只读运行目录", str(ctx.exception))

    def test_propose_applies_patch_in_isolated_worktree_and_creates_non_automerge_mr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-si-propose-") as tmp:
            root = Path(tmp)
            repo = _init_mini_team_up_repo(root)
            fake_hwf = root / "hwf-runtime"
            (fake_hwf / "state").mkdir(parents=True)

            # 构造合法 git patch（修改 README.md）
            patch_p = root / "change.patch"
            patch_p.write_text(
                "diff --git a/README.md b/README.md\n"
                "--- a/README.md\n"
                "+++ b/README.md\n"
                "@@ -1 +1,2 @@\n"
                " # team-up\n"
                "+Updated by self-improve\n",
                encoding="utf-8",
            )

            seen_mr_cmds: list[list[str]] = []
            seen_push_cmds: list[list[str]] = []
            real_run = subprocess.run

            def spy_run(cmd, **kw):
                cmd_list = list(cmd)
                if cmd_list[:2] == ["git", "push"]:
                    seen_push_cmds.append(cmd_list)
                    return subprocess.CompletedProcess(cmd_list, 0, stdout="pushed", stderr="")
                if Path(cmd_list[0]).name == "glab":
                    seen_mr_cmds.append(cmd_list)
                    return subprocess.CompletedProcess(
                        cmd_list, 0, stdout="https://git.example.com/group/team-up/-/merge_requests/88\n", stderr=""
                    )
                return real_run(cmd_list, **kw)

            res = SI.propose_self_improvement(
                repo,
                title="update readme",
                plan="补充说明",
                patch_file=patch_p,
                push=True,
                create_mr=True,
                draft_mr=True,
                state_dir=fake_hwf / "state",
                hwf_home=fake_hwf,
                runner=spy_run,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["stage"], "mr_created")
            self.assertFalse(res["auto_merge"])
            self.assertEqual(res["mr_url"], "https://git.example.com/group/team-up/-/merge_requests/88")
            self.assertTrue(res["branch"].startswith("self-improve/update-readme-"))

            # 原仓库 main 分支必须一字未动！
            self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "# team-up\n")
            cur_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            self.assertEqual(cur_branch, "main")

            # MR 命令严禁开启自动合并，且默认 Draft
            self.assertEqual(len(seen_push_cmds), 1)
            self.assertEqual(len(seen_mr_cmds), 1)
            mr_cmd_str = " ".join(seen_mr_cmds[0])
            self.assertNotIn("merge-when-pipeline-succeeds", mr_cmd_str)
            self.assertNotIn("auto-merge", mr_cmd_str)
            self.assertIn("Draft:", mr_cmd_str)

    def test_propose_aborts_and_cleans_branch_when_fitness_gate_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-si-fail-") as tmp:
            root = Path(tmp)
            repo = _init_mini_team_up_repo(root)
            fake_hwf = root / "hwf-runtime"
            (fake_hwf / "state").mkdir(parents=True)

            # 注入破坏单测的 patch
            patch_p = root / "break.patch"
            patch_p.write_text(
                "diff --git a/tests/test_ok.py b/tests/test_ok.py\n"
                "--- a/tests/test_ok.py\n"
                "+++ b/tests/test_ok.py\n"
                "@@ -1,3 +1,3 @@\n"
                " import unittest\n"
                " class T(unittest.TestCase):\n"
                "-    def test_ok(self): self.assertTrue(True)\n"
                "+    def test_ok(self): self.assertTrue(False)\n",
                encoding="utf-8",
            )
            res = SI.propose_self_improvement(
                repo,
                title="bad change",
                patch_file=patch_p,
                push=False,
                state_dir=fake_hwf / "state",
                hwf_home=fake_hwf,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stage"], "fitness_gates_failed")
            # 失败分支已被自动清理，不留垃圾分支
            branches = _git(repo, "branch", "--list", "self-improve/*").stdout.strip()
            self.assertEqual(branches, "")

    def test_heal_memory_anchors_tracks_git_rename_and_updates_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-si-mem-") as tmp:
            root = Path(tmp)
            code_root = root / "code"
            biz_repo = code_root / "demo-svc"
            biz_repo.mkdir(parents=True)
            _git(biz_repo, "init", "-b", "main")
            _git(biz_repo, "config", "user.name", "Test")
            _git(biz_repo, "config", "user.email", "test@example.com")
            (biz_repo / "internal").mkdir()
            (biz_repo / "internal" / "old_auth.go").write_text("package internal\n", encoding="utf-8")
            _git(biz_repo, "add", ".")
            _git(biz_repo, "commit", "-m", "add old_auth")
            (biz_repo / "internal" / "v2").mkdir()
            _git(biz_repo, "mv", "internal/old_auth.go", "internal/v2/auth_core.go")
            _git(biz_repo, "commit", "-m", "refactor: move old_auth to v2/auth_core")

            mem_root = root / "memory"
            pdir = mem_root / "demo-svc"
            pdir.mkdir(parents=True)
            (pdir / "MEMORY.md").write_text("- [Auth](auth.md) — auth notes\n", encoding="utf-8")
            entry_p = pdir / "auth.md"
            entry_p.write_text(
                "---\n"
                "name: auth\n"
                "description: auth notes\n"
                "metadata:\n"
                "  type: project\n"
                "  created_by: codex\n"
                "  updated_by: codex\n"
                "  anchors:\n"
                "    - internal/old_auth.go\n"
                "    - internal/deleted_forever.go\n"
                "---\n\nbody\n",
                encoding="utf-8",
            )

            # 1) dry-run 不改文件
            dry = SI.heal_memory_anchors(mem_root, code_root=code_root, apply=False)
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["repaired_count"], 1)
            self.assertEqual(dry["unresolved_count"], 1)
            self.assertEqual(dry["repaired"][0]["new_anchor"], "internal/v2/auth_core.go")
            self.assertIn("internal/old_auth.go", entry_p.read_text(encoding="utf-8"))

            # 2) apply 更新重命名锚点，保留待核查的彻底删除项不动
            applied = SI.heal_memory_anchors(mem_root, code_root=code_root, apply=True)
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["touched_files"], ["demo-svc/auth.md"])
            updated_text = entry_p.read_text(encoding="utf-8")
            self.assertIn("internal/v2/auth_core.go", updated_text)
            self.assertNotIn("internal/old_auth.go", updated_text)
            self.assertIn("internal/deleted_forever.go", updated_text)


if __name__ == "__main__":
    unittest.main()
