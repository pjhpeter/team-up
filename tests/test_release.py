"""验证 hwf_core/version.py 版本解析/摘要/通知，以及 scripts/release.py 发版校验、CHANGELOG 与双远端发布。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from hwf_core import version as VER


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


REL = _load("release_mod", "release.py")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)


class VersionAndReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hwf-release-test-")
        base = Path(self.tmp.name)
        self.origin_bare = base / "origin.git"
        self.github_bare = base / "github.git"
        self.dev = base / "dev"
        self.assertEqual(_git(base, "init", "--bare", str(self.origin_bare)).returncode, 0)
        self.assertEqual(_git(base, "init", "--bare", str(self.github_bare)).returncode, 0)
        self.assertEqual(_git(base, "clone", str(self.origin_bare), str(self.dev)).returncode, 0)
        _git(self.dev, "config", "user.name", "Tester")
        _git(self.dev, "config", "user.email", "tester@example.com")
        _git(self.dev, "checkout", "-b", "main")
        (self.dev / "README.md").write_text("# demo\n", encoding="utf-8")
        self.assertEqual(_git(self.dev, "add", ".").returncode, 0)
        self.assertEqual(_git(self.dev, "commit", "-m", "feat: init").returncode, 0)
        self.assertEqual(_git(self.dev, "tag", "-a", "1.0.0", "-m", "# 1.0.0 更新说明\n\n## 新增\n- 首个基线\n").returncode, 0)
        self.assertEqual(_git(self.dev, "push", "-u", "origin", "main", "--tags").returncode, 0)
        self.assertEqual(_git(self.dev, "remote", "add", "github", str(self.github_bare)).returncode, 0)
        self.assertEqual(_git(self.dev, "push", "github", "main", "--tags").returncode, 0)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_detect_runtime_version_tag_ahead_and_changelog_fallback(self) -> None:
        # 1. 精确命中 tag 1.0.0
        v1 = VER.detect_runtime_version(self.dev)
        self.assertTrue(v1["exact_tag"])
        self.assertEqual(v1["display"], "1.0.0")

        # 2. 领先 tag 1 个提交时自动感知变化（验证 mtime 缓存无陈旧值）
        (self.dev / "README.md").write_text("# demo v2\n", encoding="utf-8")
        _git(self.dev, "add", "README.md")
        _git(self.dev, "commit", "-m", "feat: second commit")
        v2 = VER.detect_runtime_version(self.dev)
        self.assertFalse(v2["exact_tag"])
        self.assertEqual(v2["ahead"], 1)
        self.assertIn("1.0.0+1", v2["display"])
        self.assertIn("main@", v2["display"])

        # 3. 非 git 目录回退读 CHANGELOG.md
        nongit = Path(self.tmp.name) / "exported"
        nongit.mkdir()
        (nongit / "CHANGELOG.md").write_text("# 更新日志\n\n## [2.1.0] - 2026-12-30\n\n- 新功能\n", encoding="utf-8")
        v3 = VER.detect_runtime_version(nongit)
        self.assertEqual(v3["source"], "changelog")
        self.assertEqual(v3["version"], "2.1.0")
        self.assertIn("2.1.0", v3["display"])

    def test_extract_release_summary_skips_meta_and_truncates(self) -> None:
        notes = (
            "# 2.1.0 更新说明\n\n"
            "## 发布范围\n"
            "- 项目：team-up\n\n"
            "## 新增\n"
            "- 支持 tag 发版与默认稳定通道\n"
            "- `/help` 显示当前版本号\n\n"
            "## 修复\n"
            "- 修复跨仓竞态\n\n"
            "## 验证与注意事项\n"
            "- 全量单测通过\n"
        )
        summary = VER.extract_release_summary(notes, max_lines=2)
        self.assertNotIn("发布范围", summary)
        self.assertNotIn("全量单测通过", summary)
        self.assertIn("[新增] 支持 tag 发版与默认稳定通道", summary)
        self.assertIn("另有 1 项", summary)

    def test_send_feishu_private_markdown_skips_without_chat_and_invokes_lark_cli(self) -> None:
        rt = Path(self.tmp.name) / "rt-feishu"
        (rt / "state").mkdir(parents=True)
        skipped = VER.send_feishu_private_markdown(rt, "hello", "key-1")
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["reason"], "no_feishu_chat")

        (rt / "state" / "feishu-bridge.json").write_text(
            json.dumps({"secretary": {"chat_id": "oc_priv_123"}}), encoding="utf-8"
        )
        captured: list[tuple[list[str], str]] = []

        def fake_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            captured.append((cmd, kw.get("input", "")))
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

        orig_find = VER.find_executable
        VER.find_executable = lambda _n, **_k: "/usr/local/bin/lark-cli"
        try:
            res = VER.send_feishu_private_markdown(rt, "**升级成功**", "hwf-update-2.1.0", runner=fake_runner)
        finally:
            VER.find_executable = orig_find

        self.assertTrue(res["sent"])
        self.assertEqual(res["chat_id"], "oc_priv_123")
        self.assertEqual(len(captured), 1)
        self.assertIn("oc_priv_123", captured[0][0])
        self.assertEqual(captured[0][1], "**升级成功**")

    def test_upsert_changelog_insert_idempotent_and_heading_downgrade(self) -> None:
        first = REL.upsert_changelog("", "1.0.0", "2026-12-05", "# 1.0.0 更新说明\n\n## 新增\n- 基线能力\n")
        self.assertIn("## [1.0.0] - 2026-12-05", first)
        self.assertIn("### 新增", first)
        self.assertNotIn("# 1.0.0 更新说明", first)

        second = REL.upsert_changelog(first, "2.1.0", "2026-12-30", "# 2.1.0 更新说明\n\n## 新增\n- 标签发版\n")
        self.assertLess(second.index("## [2.1.0]"), second.index("## [1.0.0]"))

        # 同版本重复写入幂等替换，不出现双节
        replaced = REL.upsert_changelog(second, "2.1.0", "2026-12-30", "## 新增\n- 标签发版（修订）\n")
        self.assertEqual(replaced.count("## [2.1.0]"), 1)
        self.assertIn("标签发版（修订）", replaced)
        self.assertIn("## [1.0.0] - 2026-12-05", replaced)

    def test_release_guardrails_reject_live_hwf_bad_version_and_secrets(self) -> None:
        with self.assertRaises(REL.ReleaseError):
            REL.assert_dev_repo(self.dev, live_home=self.dev)
        for bad in ("v2.1.0", "2.1", "2.1.0-rc1", "abc"):
            with self.assertRaises(REL.ReleaseError):
                REL.validate_version(bad)
        self.assertEqual(REL.validate_version("2.1.0"), "2.1.0")
        with self.assertRaises(REL.ReleaseError):
            REL.validate_release_notes("泄露了 token: glpat-1234567890abcdef")

    def test_generate_notes_draft_classifies_commits(self) -> None:
        (self.dev / "a.txt").write_text("1\n", encoding="utf-8")
        _git(self.dev, "add", "a.txt")
        _git(self.dev, "commit", "-m", "feat(release): 新增一键发版脚本")
        (self.dev / "b.txt").write_text("2\n", encoding="utf-8")
        _git(self.dev, "add", "b.txt")
        _git(self.dev, "commit", "-m", "fix(update): 修复默认通道防降级")

        draft = REL.generate_notes_draft(self.dev, "1.1.0")
        self.assertIn("# 1.1.0 更新说明", draft)
        self.assertIn("## 新增\n- feat(release): 新增一键发版脚本", draft)
        self.assertIn("## 修复\n- fix(update): 修复默认通道防降级", draft)

    def test_publish_release_dry_run_and_full_dual_remote_flow(self) -> None:
        (self.dev / "feat.txt").write_text("hello\n", encoding="utf-8")
        _git(self.dev, "add", "feat.txt")
        _git(self.dev, "commit", "-m", "feat: add tag release")

        # 模拟 GitLab / GitHub 远端地址与外部 CLI 响应，而实际 git 推送仍走本地 bare 仓
        created_gl_tags: dict[str, dict[str, str]] = {}
        created_gl_releases: list[dict[str, str]] = []
        created_gh_releases: list[list[str]] = []

        def fake_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 6 and cmd[:2] == ["git", "-C"] and cmd[3:5] == ["remote", "get-url"]:
                rname = cmd[5]
                if rname == "origin":
                    return subprocess.CompletedProcess(cmd, 0, stdout="git@git.bootingai.net:ai-hub/skills/workflow/team-up.git\n", stderr="")
                if rname == "github":
                    return subprocess.CompletedProcess(cmd, 0, stdout="git@github.com:pjhpeter/team-up.git\n", stderr="")
            if cmd and cmd[0] == "glab":
                endpoint = next((a for a in cmd if a.startswith("projects/")), "")
                method = cmd[cmd.index("--method") + 1] if "--method" in cmd else "GET"
                if "/repository/tags/" in endpoint and method == "GET":
                    tname = endpoint.rsplit("/", 1)[-1]
                    if tname in created_gl_tags:
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(created_gl_tags[tname]), stderr="")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Tag Not Found")
                if endpoint.endswith("/repository/tags") and method == "POST":
                    fields = dict(a.split("=", 1) for i, a in enumerate(cmd) if i > 0 and cmd[i - 1] == "--raw-field")
                    tname, sha = fields["tag_name"], fields["ref"]
                    # 在 origin_bare 中真正打上该 tag，模拟远端已创建，供后续 git fetch origin tag 使用
                    _git(self.dev, "tag", "-a", tname, sha, "-m", fields.get("message", tname))
                    _git(self.dev, "push", "origin", f"refs/tags/{tname}")
                    _git(self.dev, "tag", "-d", tname)
                    created_gl_tags[tname] = {"name": tname, "commit": {"id": sha}}
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(created_gl_tags[tname]), stderr="")
                if "/pipelines?" in endpoint:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps([{"id": 500, "status": "success", "web_url": "https://git.bootingai.net/p/500"}]), stderr=""
                    )
                if endpoint.endswith("/releases") and method == "POST":
                    fields = dict(a.split("=", 1) for i, a in enumerate(cmd) if i > 0 and cmd[i - 1] == "--raw-field")
                    created_gl_releases.append(fields)
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps({"_links": {"self": f"https://git.bootingai.net/ai-hub/skills/workflow/team-up/-/releases/{fields['tag_name']}"}}), stderr=""
                    )
            if cmd and cmd[0] == "gh":
                if cmd[1:3] == ["release", "view"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="release not found")
                if cmd[1:3] == ["release", "create"]:
                    created_gh_releases.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/pjhpeter/team-up/releases/tag/1.1.0\n", stderr="")
            return subprocess.run(cmd, **kw)

        notes = "# 1.1.0 更新说明\n\n## 新增\n- 正式 tag 发版上线\n"
        dry = REL.publish_release(self.dev, "1.1.0", notes, dry_run=True, run_tests=False, runner=fake_runner)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["changelog_will_change"])
        self.assertFalse((self.dev / "CHANGELOG.md").exists())

        pub = REL.publish_release(
            self.dev,
            "1.1.0",
            notes,
            run_tests=False,
            release_date="2026-12-30",
            runner=fake_runner,
        )
        self.assertTrue(pub["ok"])
        self.assertTrue(pub["changelog_committed"])
        self.assertIn("1.1.0", (self.dev / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertEqual(len(created_gl_releases), 1)
        self.assertEqual(len(created_gh_releases), 1)
        self.assertEqual(pub["github_release_url"], "https://github.com/pjhpeter/team-up/releases/tag/1.1.0")

        # 校验双远端 tag 均已推送且指向同一发版 commit
        target_sha = pub["target_sha"]
        self.assertIn(target_sha, _git(self.dev, "ls-remote", "--tags", "origin", "refs/tags/1.1.0^{}").stdout)
        self.assertIn(target_sha, _git(self.dev, "ls-remote", "--tags", "github", "refs/tags/1.1.0^{}").stdout)

        # 重复发同版本被远端冲突检查硬拦截
        with self.assertRaises(REL.ReleaseError):
            REL.publish_release(self.dev, "1.1.0", notes, run_tests=False, runner=fake_runner)


if __name__ == "__main__":
    unittest.main()
