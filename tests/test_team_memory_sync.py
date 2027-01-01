"""团队共享项目记忆同步器（scripts/team_memory_sync.py）安全红线与多人并发语义合并测试。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import team_memory_sync as TMS
from hwf_core import memory as MEM


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )
    return res.stdout.strip()


def _entry(name: str, desc: str, body: str, *, author: str = "codex", anchors: list[str] | None = None) -> str:
    return MEM.render_entry(
        name=name,
        description=desc,
        entry_type="project",
        created_by=author,
        updated_by=author,
        body=body,
        anchors=anchors or (),
    )


class TeamMemorySyncTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def _init_bare(self, name: str = "team-memory.git") -> Path:
        bare = self.base / name
        _git(self.base, "init", "--bare", "-b", "main", str(bare))
        return bare

    def _init_client(self, client_name: str, bare: Path, *, seed: dict[str, str] | None = None) -> Path:
        root = self.base / client_name
        if seed:
            for rel, content in seed.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
        res = TMS.init_sync(
            str(bare),
            team_root=root,
            allowed_hosts=["git.internal.local"],
            allow_local_remote=True,
        )
        self.assertTrue(res["ok"], res)
        return root

    def test_security_blocks_github_and_global_paths(self) -> None:
        for bad_url in (
            "git@github.com:org/team-memory.git",
            "https://github.com/org/team-memory.git",
            "https://api.github.com/org/team-memory.git",
        ):
            with self.assertRaises(TMS.MemorySyncSecurityError):
                TMS.validate_sync_remote(bad_url)

        self.assertIsNone(TMS.derive_sibling_remote("git@github.com:pjhpeter/team-up.git"))
        self.assertIsNone(TMS.derive_sibling_remote("https://github.com/pjhpeter/team-up.git"))
        self.assertEqual(
            TMS.derive_sibling_remote("git@git.internal.local:ai-hub/skills/workflow/team-up.git"),
            "git@git.internal.local:ai-hub/skills/workflow/team-memory.git",
        )
        self.assertEqual(
            TMS.derive_sibling_remote("https://git.internal.local/ai-hub/team-up.git"),
            "https://git.internal.local/ai-hub/team-memory.git",
        )

        # 白名单仅放行 .gitignore / README.md / <proj>/MEMORY.md / <proj>/<entry>.md
        self.assertTrue(TMS.is_shareable_relpath(".gitignore"))
        self.assertTrue(TMS.is_shareable_relpath("README.md"))
        self.assertTrue(TMS.is_shareable_relpath("web-mono/MEMORY.md"))
        self.assertTrue(TMS.is_shareable_relpath("web-mono/cache-rule.md"))

        for blocked in (
            "_global/MEMORY.md",
            "_global/user-profile.md",
            "skills/memory-dream/SKILL.md",
            ".team-memory-sync.json",
            "web-mono/.dream.lock",
            "web-mono/nested/deep.md",
            "web-mono/script.py",
            "../escape/a.md",
        ):
            self.assertFalse(TMS.is_shareable_relpath(blocked), f"should block {blocked}")

    def test_concurrent_two_machines_add_entries_same_project_zero_conflict(self) -> None:
        bare = self._init_bare()
        seed = {
            "web-mono/MEMORY.md": "# web-mono Memory\n\n- [基础规则](base-rule.md) — 初始规则\n",
            "web-mono/base-rule.md": _entry("base-rule", "初始规则", "2027-01-01：初始内容。"),
        }
        alice = self._init_client("alice", bare, seed=seed)
        bob = self._init_client("bob", bare)
        self.assertTrue((bob / "web-mono" / "base-rule.md").is_file())

        # Alice 与 Bob 同时往 web-mono 末尾追加不同记忆（传统 git pull --rebase 在 MEMORY.md 必冲突）
        (alice / "web-mono" / "alice-tip.md").write_text(
            _entry("alice-tip", "Alice 发现的坑", "2027-01-01：Alice 补充的缓存坑。"), encoding="utf-8",
        )
        (alice / "web-mono" / "MEMORY.md").write_text(
            (alice / "web-mono" / "MEMORY.md").read_text(encoding="utf-8")
            + "- [Alice 坑](alice-tip.md) — Alice 发现的坑\n",
            encoding="utf-8",
        )
        pa = TMS.push_team_memory(team_root=alice, message="docs(web-mono): alice add", allow_local_remote=True)
        self.assertTrue(pa["ok"] and pa["pushed"], pa)

        (bob / "web-mono" / "bob-tip.md").write_text(
            _entry("bob-tip", "Bob 发现的坑", "2027-01-01：Bob 补充的构建坑。", author="antigravity"),
            encoding="utf-8",
        )
        (bob / "web-mono" / "MEMORY.md").write_text(
            (bob / "web-mono" / "MEMORY.md").read_text(encoding="utf-8")
            + "- [Bob 坑](bob-tip.md) — Bob 发现的坑\n",
            encoding="utf-8",
        )
        pb = TMS.push_team_memory(team_root=bob, message="docs(web-mono): bob add", allow_local_remote=True)
        self.assertTrue(pb["ok"] and pb["pushed"], pb)
        self.assertEqual(pb["conflicts"], [])

        # Alice 拉取后，两边均拥有 3 条记忆且静态体检 0 错误
        pull_a = TMS.pull_team_memory(team_root=alice, allow_local_remote=True)
        self.assertTrue(pull_a["ok"] and pull_a["changed"], pull_a)
        for root in (alice, bob):
            for fn in ("base-rule.md", "alice-tip.md", "bob-tip.md"):
                self.assertTrue((root / "web-mono" / fn).is_file())
            ok, errs, _ = MEM.validate_project_entries(root, "web-mono")
            self.assertTrue(ok, errs)

    def test_remote_deletion_is_respected_and_not_resurrected(self) -> None:
        bare = self._init_bare()
        seed = {
            "web-mono/MEMORY.md": (
                "# web-mono Memory\n\n"
                "- [保留](keep.md) — 保留\n"
                "- [过期](obsolete.md) — 待删\n"
            ),
            "web-mono/keep.md": _entry("keep", "保留", "保留正文。"),
            "web-mono/obsolete.md": _entry("obsolete", "待删", "已过时。"),
        }
        alice = self._init_client("alice", bare, seed=seed)
        bob = self._init_client("bob", bare)

        # Alice 删除 obsolete.md 并推送
        (alice / "web-mono" / "obsolete.md").unlink()
        (alice / "web-mono" / "MEMORY.md").write_text("# web-mono Memory\n\n- [保留](keep.md) — 保留\n", encoding="utf-8")
        self.assertTrue(TMS.push_team_memory(team_root=alice, allow_local_remote=True)["ok"])

        # Bob 未拉取时新增 new.md 并推送，不能把 obsolete.md 复活
        (bob / "web-mono" / "new.md").write_text(_entry("new", "新增", "新增正文。"), encoding="utf-8")
        (bob / "web-mono" / "MEMORY.md").write_text(
            (bob / "web-mono" / "MEMORY.md").read_text(encoding="utf-8") + "- [新增](new.md) — 新增\n",
            encoding="utf-8",
        )
        pb = TMS.push_team_memory(team_root=bob, allow_local_remote=True)
        self.assertTrue(pb["ok"], pb)
        self.assertFalse((bob / "web-mono" / "obsolete.md").exists())
        self.assertNotIn("obsolete.md", (bob / "web-mono" / "MEMORY.md").read_text(encoding="utf-8"))
        self.assertTrue((bob / "web-mono" / "new.md").is_file())

    def test_same_file_non_overlapping_and_overlapping_conflicts(self) -> None:
        bare = self._init_bare()
        seed = {
            "web-mono/MEMORY.md": "# web-mono Memory\n\n- [共享条](shared.md) — 共享规则\n",
            "web-mono/shared.md": _entry(
                "shared",
                "共享规则",
                "第一段说明。\n\n第二段说明。\n\n第三段说明。",
                anchors=["src/old.ts"],
            ),
        }
        alice = self._init_client("alice", bare, seed=seed)
        bob = self._init_client("bob", bare)

        # 1. 非重叠修改：Alice 改 anchors，Bob 末尾追加反例 -> git merge-file 无冲突合并
        a_txt = (alice / "web-mono" / "shared.md").read_text(encoding="utf-8").replace("src/old.ts", "src/new.ts")
        (alice / "web-mono" / "shared.md").write_text(a_txt, encoding="utf-8")
        self.assertTrue(TMS.push_team_memory(team_root=alice, allow_local_remote=True)["ok"])

        b_txt = (bob / "web-mono" / "shared.md").read_text(encoding="utf-8") + "\n## 反例\n- 2027-01-01：补充反例。\n"
        (bob / "web-mono" / "shared.md").write_text(b_txt, encoding="utf-8")
        pb = TMS.push_team_memory(team_root=bob, allow_local_remote=True)
        self.assertTrue(pb["ok"], pb)
        self.assertEqual(pb["conflicts"], [])
        merged = (bob / "web-mono" / "shared.md").read_text(encoding="utf-8")
        self.assertIn("src/new.ts", merged)
        self.assertIn("补充反例", merged)

        # 2. 真实同行冲突：Alice 和 Bob 同时改同一行 -> 保留远端 + 落合规冲突副本且通过静态体检
        self.assertTrue(TMS.pull_team_memory(team_root=alice, allow_local_remote=True)["ok"])
        (alice / "web-mono" / "shared.md").write_text(
            (alice / "web-mono" / "shared.md").read_text(encoding="utf-8").replace("第一段说明。", "Alice 改写第一段。"),
            encoding="utf-8",
        )
        self.assertTrue(TMS.push_team_memory(team_root=alice, allow_local_remote=True)["ok"])

        (bob / "web-mono" / "shared.md").write_text(
            (bob / "web-mono" / "shared.md").read_text(encoding="utf-8").replace("第一段说明。", "Bob 改写第一段。"),
            encoding="utf-8",
        )
        pb2 = TMS.push_team_memory(team_root=bob, allow_local_remote=True)
        self.assertTrue(pb2["ok"] and pb2["pushed"], pb2)
        self.assertEqual(len(pb2["conflicts"]), 1)
        copy_rel = pb2["conflicts"][0]["conflict_copy"]
        self.assertIn("--conflict-", copy_rel)
        self.assertIn("Alice 改写第一段。", (bob / "web-mono" / "shared.md").read_text(encoding="utf-8"))
        self.assertIn("Bob 改写第一段。", (bob / copy_rel).read_text(encoding="utf-8"))
        ok, errs, _ = MEM.validate_project_entries(bob, "web-mono")
        self.assertTrue(ok, errs)

    def test_lint_rejects_broken_entry_and_blocks_global_directory(self) -> None:
        bare = self._init_bare()
        alice = self._init_client("alice", bare)

        # 误放 _global/ 到团队仓时直接拦截拒推
        (alice / "_global").mkdir()
        (alice / "_global" / "secret.md").write_text(_entry("secret", "个人隐私", "绝不可推"), encoding="utf-8")
        res_g = TMS.push_team_memory(team_root=alice, allow_local_remote=True)
        self.assertFalse(res_g["ok"])
        self.assertEqual(res_g["status"], "lint_failed")
        (alice / "_global" / "secret.md").unlink()
        (alice / "_global").rmdir()

        # 孤立未登记索引的文件同样拒推
        (alice / "web-mono").mkdir()
        (alice / "web-mono" / "MEMORY.md").write_text("# web-mono Memory\n", encoding="utf-8")
        (alice / "web-mono" / "orphan.md").write_text(_entry("orphan", "孤儿", "没进索引"), encoding="utf-8")
        res_o = TMS.push_team_memory(team_root=alice, allow_local_remote=True)
        self.assertFalse(res_o["ok"])
        self.assertEqual(res_o["status"], "lint_failed")

    def test_cooldown_and_syncer_background_tick(self) -> None:
        bare = self._init_bare()
        alice = self._init_client("alice", bare)
        bob = self._init_client("bob", bare)

        # 冷却期内直接跳过 fetch
        cd = TMS.pull_team_memory(team_root=bob, min_interval_s=300, allow_local_remote=True)
        self.assertTrue(cd["ok"])
        self.assertEqual(cd["status"], "cooldown")

        # Alice 推新条目，Bob 靠 TeamMemorySyncer.tick() 拉取
        (alice / "proj-x").mkdir()
        (alice / "proj-x" / "MEMORY.md").write_text("# proj-x Memory\n\n- [要点](tip.md) — 要点\n", encoding="utf-8")
        (alice / "proj-x" / "tip.md").write_text(_entry("tip", "要点", "自动同步验证。"), encoding="utf-8")
        self.assertTrue(TMS.push_team_memory(team_root=alice, allow_local_remote=True)["ok"])

        logs: list[str] = []
        syncer = TMS.TeamMemorySyncer({"team_memory_sync": {"interval_seconds": 60}}, team_root=bob, logger=logs.append)
        orig_pull = TMS.pull_team_memory
        orig_push = TMS.push_team_memory
        with (
            patch.object(TMS, "pull_team_memory", lambda **kw: orig_pull(**{**kw, "allow_local_remote": True})),
            patch.object(TMS, "push_team_memory", lambda **kw: orig_push(**{**kw, "allow_local_remote": True})),
        ):
            syncer.tick()
        self.assertTrue((bob / "proj-x" / "tip.md").is_file())
        self.assertTrue(any("pulled updates" in ln for ln in logs), logs)

    def test_auto_init_skips_github_and_unreachable_remotes(self) -> None:
        rt = self.base / "fake-hwf"
        rt.mkdir()
        _git(self.base, "init", "-b", "main", str(rt))
        _git(rt, "remote", "add", "origin", "git@github.com:pjhpeter/team-up.git")
        res = TMS.auto_init_from_runtime(rt, team_root=self.base / "team-mem-gh")
        self.assertEqual(res["status"], "skipped_non_gitlab_origin")
        self.assertFalse((self.base / "team-mem-gh").exists())


if __name__ == "__main__":
    unittest.main()
