"""验证基座内网 GitLab 共享仓同步器测试：GitHub 硬防线、白名单隔离、本机路径剥离、双机语义合并与断网容错。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


VB = _load("verify_base_sync_t", "verify_base.py")
SYNC = _load("verify_sync_t", "verify-sync.py")
BOOT = _load("verify_bootstrap_sync_t", "verify-bootstrap.py")
GATE = _load("repo_gate_sync_t", "repo-gate.py")


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {r.stderr or r.stdout}")
    return r.stdout.strip()


def _init_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["git", "init", "--bare", "-b", "main", str(path)], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        subprocess.run(["git", "init", "--bare", str(path)], check=True, capture_output=True, text=True)
    return path


def _remote_files(bare: Path, branch: str = "main") -> list[str]:
    out = _git(bare, "ls-tree", "-r", "--name-only", branch)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def _remote_show(bare: Path, rel: str, branch: str = "main") -> str:
    return _git(bare, "show", f"{branch}:{rel}")


class TestVerifySync(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="hwf-verify-sync-")
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)

    def test_security_blocks_github_remotes_and_non_gitlab_dirs(self) -> None:
        """硬拒 GitHub 远端与陌生域名；白名单 .gitignore 严格排除 GitHub 项目、本地项目及本机运行态。"""
        for bad_url in (
            "git@github.com:org/verify-bases.git",
            "https://github.com/org/verify-bases.git",
            "https://gist.github.com/abc.git",
            "git@sub.github.com:org/repo.git",
            "",
        ):
            with self.assertRaises(SYNC.SyncSecurityError, msg=bad_url):
                SYNC.validate_sync_remote(bad_url)

        with self.assertRaises(SYNC.SyncSecurityError):
            SYNC.validate_sync_remote("git@other.gitlab.local:a/b.git", allowed_hosts=["git.example.net"])

        host, proj = SYNC.validate_sync_remote("git@git.example.net:team/verify-bases.git", allowed_hosts=["git.example.net"])
        self.assertEqual((host, proj), ("git.example.net", "team/verify-bases"))

        # derive_sibling_remote：GitHub 严格返回 None，自建 GitLab 推导同组 verify-bases
        self.assertIsNone(SYNC.derive_sibling_remote("git@github.com:pjhpeter/team-up.git"))
        self.assertIsNone(SYNC.derive_sibling_remote("https://github.com/pjhpeter/team-up.git"))
        self.assertEqual(
            SYNC.derive_sibling_remote("git@git.example.net:ai-hub/skills/workflow/team-up.git"),
            "git@git.example.net:ai-hub/skills/workflow/verify-bases.git",
        )
        self.assertEqual(
            SYNC.derive_sibling_remote("https://git.example.net/ai-hub/team-up.git"),
            "https://git.example.net/ai-hub/verify-bases.git",
        )

        # 白名单路径校验
        self.assertTrue(SYNC.is_shareable_relpath("git.example.net__fe__web/manifest.yaml", ["git.example.net"]))
        self.assertTrue(SYNC.is_shareable_relpath("git.example.net__fe__web/rules.yaml", ["git.example.net"]))
        self.assertFalse(SYNC.is_shareable_relpath("git.example.net__fe__web/telemetry.jsonl", ["git.example.net"]))
        self.assertFalse(SYNC.is_shareable_relpath("git.example.net__fe__web/local.json", ["git.example.net"]))
        self.assertFalse(SYNC.is_shareable_relpath("git.example.net__fe__web/receipts/abc.json", ["git.example.net"]))
        self.assertFalse(SYNC.is_shareable_relpath("github.com__user__oss/manifest.yaml", ["git.example.net"]))
        self.assertFalse(SYNC.is_shareable_relpath("local__demo-1234/manifest.yaml", ["git.example.net"]))

        # 若有人手工把共享仓添加 github remote，push/pull 必须硬拦截
        bare = _init_bare(self.root / "remote.git")
        st = self.root / "state-sec"
        SYNC.init_sync(str(bare), state_root=st, allowed_hosts=["git.example.net"], allow_local_remote=True)
        broot = VB.bases_root(st)
        _git(broot, "remote", "add", "github", "git@github.com:evil/leak.git")
        with self.assertRaises(SYNC.SyncSecurityError):
            SYNC.push_bases(state_root=st, allow_local_remote=True)
        with self.assertRaises(SYNC.SyncSecurityError):
            SYNC.pull_bases(state_root=st, allow_local_remote=True)

    def test_sanitizes_main_root_and_report_file_and_filters_non_gitlab_projects(self) -> None:
        """推送前剥离本机 main_root 与绝对路径，并只上传白名单 GitLab 项目的共享文件。"""
        bare = _init_bare(self.root / "remote-clean.git")
        st = self.root / "state-clean"
        broot = VB.bases_root(st)

        # 1. 内网 GitLab 项目（含旧版残留本机路径、receipts、telemetry）
        gl_dir = broot / "git.example.net__fe__web-v1"
        gl_dir.mkdir(parents=True)
        VB.dump_yaml(gl_dir / "manifest.yaml", {
            "schema_version": 1,
            "repo_id": "git.example.net/fe/web-v1",
            "slug": gl_dir.name,
            "main_root": "/Users/alice/code/web-v1",
            "always": [{"id": "lint", "cmd": "pnpm lint"}],
            "on_paths": [],
            "high_risk_domains": ["src/pay/**"],
            "degraded": [],
            "updated_at": "2026-12-20T09:00:00+08:00",
        })
        (gl_dir / "learnings.jsonl").write_text(
            json.dumps({
                "learning_id": "lrn-1",
                "at": "2026-12-20T09:00:00+08:00",
                "report_file": "/Users/alice/code/web-v1/.hwf/tmp/t1/review-r1.md",
                "status": "pending",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (gl_dir / "changelog.jsonl").write_text(
            json.dumps({
                "id": "chg-1",
                "at": "2026-12-20T09:00:00+08:00",
                "action": "bootstrap",
                "summary": "init",
                "before_manifest": {"repo_id": "git.example.net/fe/web-v1", "main_root": "/Users/alice/code/web-v1"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (gl_dir / "telemetry.jsonl").write_text('{"event":"gate_run"}\n', encoding="utf-8")
        (gl_dir / "receipts").mkdir()
        (gl_dir / "receipts" / "deadbeef.json").write_text('{"exit_code":0}\n', encoding="utf-8")

        # 2. GitHub 项目与纯本地项目（必须被白名单拦在本地，绝不上传）
        for non_gl in ("github.com__pjhpeter__oss", "local__scratch-abcdef01"):
            d = broot / non_gl
            d.mkdir(parents=True)
            VB.dump_yaml(d / "manifest.yaml", {"schema_version": 1, "repo_id": non_gl, "always": []})

        res = SYNC.init_sync(str(bare), state_root=st, allowed_hosts=["git.example.net"], allow_local_remote=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["pushed"])
        self.assertEqual(res["shared_repos"], ["git.example.net__fe__web-v1"])
        self.assertEqual(sorted(res["skipped_local_repos"]), ["github.com__pjhpeter__oss", "local__scratch-abcdef01"])

        # 核验远端裸仓文件列表：绝无 receipts / telemetry / local.json / github / local
        rfiles = _remote_files(bare)
        self.assertIn(".gitignore", rfiles)
        self.assertIn("git.example.net__fe__web-v1/manifest.yaml", rfiles)
        self.assertIn("git.example.net__fe__web-v1/learnings.jsonl", rfiles)
        self.assertIn("git.example.net__fe__web-v1/changelog.jsonl", rfiles)
        self.assertFalse(any("github.com__" in f or "local__" in f for f in rfiles), rfiles)
        self.assertFalse(any("receipts" in f or "telemetry" in f or "local.json" in f for f in rfiles), rfiles)

        # 核验远端内容零 /Users/alice 与 main_root 泄露
        for rel in ("git.example.net__fe__web-v1/manifest.yaml", "git.example.net__fe__web-v1/learnings.jsonl", "git.example.net__fe__web-v1/changelog.jsonl"):
            txt = _remote_show(bare, rel)
            self.assertNotIn("/Users/alice", txt, rel)
            self.assertNotIn("main_root", txt, rel)
        self.assertIn(".hwf/tmp/t1/review-r1.md", _remote_show(bare, "git.example.net__fe__web-v1/learnings.jsonl"))

        # 本机 local.json 已接管 main_root，且本机 receipts/telemetry 完好无损
        self.assertEqual(VB.load_local_main_root(gl_dir), Path("/Users/alice/code/web-v1"))
        self.assertTrue((gl_dir / "receipts" / "deadbeef.json").is_file())
        self.assertTrue((gl_dir / "telemetry.jsonl").is_file())

    def test_two_machines_concurrent_evolution_merges_semantically(self) -> None:
        """双机同时离线演进同一项目：推送自动做字段级语义合并，零冲突、零丢失且不伤本机运行态。"""
        bare = _init_bare(self.root / "team-shared.git")
        st_a = self.root / "machine-a-state"
        st_b = self.root / "machine-b-state"
        slug = "git.example.net__fe__web-v1"

        # 1. Machine A 建立初始基座并推送
        dir_a = VB.bases_root(st_a) / slug
        dir_a.mkdir(parents=True)
        VB.dump_yaml(dir_a / "manifest.yaml", {
            "schema_version": 1, "repo_id": "git.example.net/fe/web-v1", "slug": slug,
            "stack_fingerprint": "sha256:fp1", "detected_stacks": ["node"], "packs": ["universal"],
            "always": [{"id": "lint", "cmd": "pnpm lint", "source": "auto-probe"}],
            "on_paths": [], "high_risk_domains": ["src/core/**"], "degraded": [],
            "created_at": "2026-12-19T10:00:00+08:00", "updated_at": "2026-12-19T10:00:00+08:00",
        })
        VB.dump_yaml(dir_a / "rules.yaml", {
            "schema_version": 1,
            "rules": [{"id": "rule_shared", "status": "enforced", "pattern": "bad\\(", "stats": {"evals": 3, "hits": 1, "false_positives": 0, "last_hit_at": ""}}],
            "pending_candidates": [],
            "updated_at": "2026-12-19T10:00:00+08:00",
        })
        (dir_a / "baselines.json").write_text(json.dumps({
            "schema_version": 1, "updated_at": "2026-12-19T10:00:00+08:00",
            "commands": {"node-tokens": {"baseline_sha": "sha1", "issue_count": 4, "fingerprints": {"a": 4}, "mode": "ratchet", "captured_at": "2026-12-19T10:00:00+08:00"}},
        }), encoding="utf-8")
        (dir_a / "learnings.jsonl").write_text(
            json.dumps({"learning_id": "lrn-shared", "at": "2026-12-19T10:00:00+08:00", "status": "pending", "summary": "shared"}) + "\n",
            encoding="utf-8",
        )
        SYNC.init_sync(str(bare), state_root=st_a, allowed_hosts=["git.example.net"], allow_local_remote=True)

        # 2. Machine B 本地先已有同名基座（含另一条本地演进测试）+ 本机 receipts，此时 init_sync 加入已有远端仓
        dir_b = VB.bases_root(st_b) / slug
        dir_b.mkdir(parents=True)
        VB.dump_yaml(dir_b / "manifest.yaml", {
            "schema_version": 1, "repo_id": "git.example.net/fe/web-v1", "slug": slug,
            "stack_fingerprint": "sha256:fp1", "detected_stacks": ["node"], "packs": ["universal"],
            "always": [{"id": "lint", "cmd": "pnpm lint", "source": "auto-probe"}],
            "on_paths": [{"id": "evolved_prejoin_b", "cmd": "pnpm test pre", "source": "auto-evolved:pre"}],
            "high_risk_domains": ["src/core/**"], "degraded": [],
            "created_at": "2026-12-19T10:00:00+08:00", "updated_at": "2026-12-19T09:50:00+08:00",
        })
        (dir_b / "receipts").mkdir(exist_ok=True)
        (dir_b / "receipts" / "local_b.json").write_text('{"exit_code":0}\n', encoding="utf-8")
        (dir_b / "telemetry.jsonl").write_text('{"event":"gate_run","machine":"B"}\n', encoding="utf-8")
        VB.save_local_meta(dir_b, main_root="/Users/bob/web-v1")
        gh_b = VB.bases_root(st_b) / "github.com__bob__toy"
        gh_b.mkdir(parents=True)
        VB.dump_yaml(gh_b / "manifest.yaml", {"schema_version": 1, "repo_id": "github.com/bob/toy"})

        res_b = SYNC.init_sync(str(bare), state_root=st_b, allowed_hosts=["git.example.net"], allow_local_remote=True)
        self.assertTrue(res_b["ok"])
        self.assertTrue((dir_b / "manifest.yaml").is_file())
        self.assertTrue((dir_b / "receipts" / "local_b.json").is_file())
        self.assertIn("evolved_prejoin_b", {g["id"] for g in VB.load_yaml(dir_b / "manifest.yaml")["on_paths"]})

        # 3. 两台机器并发修改同一套文件
        # Machine A: 新增 evolved_test_a, high_risk src/pay/**, rule_a, 退场 rule_shared, 收紧 node-tokens 4->3, 标记 lrn-shared processed + 新增 lrn-a
        ma = VB.load_yaml(dir_a / "manifest.yaml")
        ma["on_paths"].append({"id": "evolved_test_a", "cmd": "pnpm test a", "source": "auto-evolved:a"})
        ma["high_risk_domains"].append("src/pay/**")
        ma["updated_at"] = "2026-12-20T09:10:00+08:00"
        VB.dump_yaml(dir_a / "manifest.yaml", ma)
        ra = VB.load_yaml(dir_a / "rules.yaml")
        ra["rules"][0]["status"] = "retired"
        ra["rules"][0]["retired_reason"] = "fp"
        ra["rules"].append({"id": "rule_a", "status": "enforced", "pattern": "a_bad"})
        ra["pending_candidates"].append({"learning_id": "lrn-a", "summary": "cand a"})
        ra["updated_at"] = "2026-12-20T09:10:00+08:00"
        VB.dump_yaml(dir_a / "rules.yaml", ra)
        ba = json.loads((dir_a / "baselines.json").read_text())
        ba["commands"]["node-tokens"].update(issue_count=3, fingerprints={"a": 3}, tightened_at="2026-12-20T09:10:00+08:00")
        ba["updated_at"] = "2026-12-20T09:10:00+08:00"
        (dir_a / "baselines.json").write_text(json.dumps(ba), encoding="utf-8")
        (dir_a / "learnings.jsonl").write_text(
            json.dumps({"learning_id": "lrn-shared", "at": "2026-12-19T10:00:00+08:00", "status": "processed", "processed_at": "2026-12-20T09:10:00+08:00", "summary": "shared"}) + "\n"
            + json.dumps({"learning_id": "lrn-a", "at": "2026-12-20T09:10:00+08:00", "status": "processed", "summary": "from a"}) + "\n",
            encoding="utf-8",
        )
        pa = SYNC.push_bases(state_root=st_a, message="machine A evolve", allow_local_remote=True)
        self.assertTrue(pa["pushed"], pa)

        # Machine B（未先 pull 直接改！）: 新增 evolved_test_b, high_risk src/auth/**, rule_b, 更新 rule_shared evals=10, 新增 node-lint baseline, 新增 lrn-b
        mb = VB.load_yaml(dir_b / "manifest.yaml")
        mb["on_paths"].append({"id": "evolved_test_b", "cmd": "pnpm test b", "source": "auto-evolved:b"})
        mb["high_risk_domains"].append("src/auth/**")
        mb["updated_at"] = "2026-12-20T09:12:00+08:00"
        VB.dump_yaml(dir_b / "manifest.yaml", mb)
        rb = VB.load_yaml(dir_b / "rules.yaml")
        rb["rules"][0]["stats"]["evals"] = 10
        rb["rules"].append({"id": "rule_b", "status": "enforced", "pattern": "b_bad"})
        rb["pending_candidates"].append({"learning_id": "lrn-b", "summary": "cand b"})
        rb["updated_at"] = "2026-12-20T09:12:00+08:00"
        VB.dump_yaml(dir_b / "rules.yaml", rb)
        bb = json.loads((dir_b / "baselines.json").read_text())
        bb["commands"]["node-lint"] = {"baseline_sha": "sha1", "issue_count": 2, "fingerprints": {"b": 2}, "mode": "ratchet", "captured_at": "2026-12-20T09:12:00+08:00"}
        bb["updated_at"] = "2026-12-20T09:12:00+08:00"
        (dir_b / "baselines.json").write_text(json.dumps(bb), encoding="utf-8")
        (dir_b / "learnings.jsonl").write_text(
            json.dumps({"learning_id": "lrn-shared", "at": "2026-12-19T10:00:00+08:00", "status": "pending", "summary": "shared"}) + "\n"
            + json.dumps({"learning_id": "lrn-b", "at": "2026-12-20T09:12:00+08:00", "status": "pending", "summary": "from b"}) + "\n",
            encoding="utf-8",
        )

        # Machine B 推送：自动语义合并，零冲突！
        pb = SYNC.push_bases(state_root=st_b, message="machine B evolve", allow_local_remote=True)
        self.assertTrue(pb["ok"] and pb["pushed"], pb)

        # Machine A 拉取合并后的结果
        pull_a = SYNC.pull_bases(state_root=st_a, allow_local_remote=True)
        self.assertTrue(pull_a["ok"] and pull_a["changed"], pull_a)

        # 核验两端合并结果完整保留双方演进且棘轮取最紧
        for d in (dir_a, dir_b):
            m_fin = VB.load_yaml(d / "manifest.yaml")
            on_ids = {g["id"] for g in m_fin["on_paths"]}
            self.assertEqual(on_ids, {"evolved_prejoin_b", "evolved_test_a", "evolved_test_b"})
            self.assertTrue({"src/core/**", "src/pay/**", "src/auth/**"}.issubset(set(m_fin["high_risk_domains"])))

            r_fin = VB.load_yaml(d / "rules.yaml")
            r_map = {r["id"]: r for r in r_fin["rules"]}
            self.assertEqual(set(r_map), {"rule_shared", "rule_a", "rule_b"})
            self.assertEqual(r_map["rule_shared"]["status"], "retired")
            self.assertEqual(r_map["rule_shared"]["stats"]["evals"], 10)
            c_ids = {c["learning_id"] for c in r_fin["pending_candidates"]}
            self.assertEqual(c_ids, {"lrn-a", "lrn-b"})

            b_fin = json.loads((d / "baselines.json").read_text())
            self.assertEqual(b_fin["commands"]["node-tokens"]["issue_count"], 3)
            self.assertEqual(b_fin["commands"]["node-lint"]["issue_count"], 2)

            l_fin = {r["learning_id"]: r for r in VB.read_jsonl(d / "learnings.jsonl")}
            self.assertEqual(set(l_fin), {"lrn-shared", "lrn-a", "lrn-b"})
            self.assertEqual(l_fin["lrn-shared"]["status"], "processed")

        # Machine B 本机运行态与 GitHub 项目基座丝毫未受影响且未泄露到远端
        self.assertTrue((dir_b / "receipts" / "local_b.json").is_file())
        self.assertTrue((dir_b / "telemetry.jsonl").is_file())
        self.assertEqual(VB.load_local_main_root(dir_b), Path("/Users/bob/web-v1"))
        self.assertTrue((gh_b / "manifest.yaml").is_file())
        self.assertFalse(any("github.com__" in f for f in _remote_files(bare)))

    def test_merge_rules_docs_preserves_resolved_candidates_and_prevents_pending_resurrection(self) -> None:
        """任一端归档出队的 learning_id 合并后不得在 pending_candidates 复活，且保留 resolved_candidates。"""
        remote_doc = {
            "rules": [],
            "pending_candidates": [
                {"learning_id": "lrn-1", "summary": "a", "synth_attempts": 0},
                {"learning_id": "lrn-2", "summary": "b", "synth_attempts": 1, "synth_at": "2026-12-25T10:00:00+08:00"},
            ],
            "resolved_candidates": [
                {"learning_id": "lrn-0", "decision": "auto_already_covered", "resolved_at": "2026-12-24T10:00:00+08:00"},
            ],
            "updated_at": "2026-12-25T10:00:00+08:00",
        }
        local_doc = {
            "rules": [],
            "pending_candidates": [
                {"learning_id": "lrn-2", "summary": "b", "synth_attempts": 0},
                {"learning_id": "lrn-3", "summary": "c"},
            ],
            "resolved_candidates": [
                {"learning_id": "lrn-1", "decision": "auto_already_covered", "resolved_at": "2026-12-25T11:00:00+08:00"},
            ],
            "updated_at": "2026-12-25T11:00:00+08:00",
        }
        merged = SYNC._merge_rules_docs(remote_doc, local_doc)
        pending_ids = [c["learning_id"] for c in merged["pending_candidates"]]
        resolved_ids = [c["learning_id"] for c in merged["resolved_candidates"]]
        self.assertEqual(pending_ids, ["lrn-2", "lrn-3"])
        self.assertEqual(set(resolved_ids), {"lrn-0", "lrn-1"})
        # 同一 pending 保留 synth_attempts 更高的版本
        lrn2 = next(c for c in merged["pending_candidates"] if c["learning_id"] == "lrn-2")
        self.assertEqual(lrn2["synth_attempts"], 1)

    def test_offline_remote_failure_never_blocks_repo_gate_and_unconfigured_is_noop(self) -> None:
        """未配置同步仓时零副作用；已配置但断网/远端不可达时静默记错，绝不阻塞 repo-gate。"""
        st_unconf = self.root / "unconf"
        self.assertEqual(SYNC.pull_bases(state_root=st_unconf)["status"], "unconfigured")
        self.assertEqual(SYNC.push_bases(state_root=st_unconf)["status"], "unconfigured")
        self.assertIsNone(SYNC.VerifyBaseSyncer(state_root=st_unconf).tick())

        # 配置一个可达裸仓，随后破坏其路径模拟断网
        bare = _init_bare(self.root / "will-vanish.git")
        st_off = self.root / "offline-state"
        SYNC.init_sync(str(bare), state_root=st_off, allowed_hosts=["git.example.net"], allow_local_remote=True)
        # 指向一个不存在的本地路径模拟远端不可达（仍通过 allow_local_remote 校验）
        _git(VB.bases_root(st_off), "remote", "set-url", "origin", str(self.root / "missing-remote.git"))

        pr = SYNC.pull_bases(state_root=st_off, allow_local_remote=True)
        self.assertFalse(pr["ok"])
        self.assertEqual(pr["status"], "fetch_failed")
        self.assertIn("pull:", SYNC.sync_status(state_root=st_off)["last_error"])

        # repo-gate 在断网同步失败场景下照常返回 exit=0
        repo = self.root / "demo-repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@e.com")
        _git(repo, "remote", "add", "origin", "git@git.example.net:fe/demo.git")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        _git(repo, "checkout", "-b", "feat")
        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat")

        with patch.object(VB, "_sync_module", return_value=SYNC):
            rep = GATE.run_repo_gate(repo, "main", state_root=st_off, run_fn=lambda c, r, t: (0, "ok", 5.0, False))
        self.assertEqual(rep["exit_code"], VB.EXIT_OK, rep)

    def test_auto_init_skips_github_runtime_origin(self) -> None:
        """install.sh 调用 auto-init 时，GitHub 克隆的运行时必须静默跳过，绝不尝试共享。"""
        rt = self.root / "gh-runtime"
        rt.mkdir()
        _git(rt, "init", "-b", "main")
        _git(rt, "remote", "add", "origin", "git@github.com:pjhpeter/team-up.git")
        st = self.root / "gh-state"
        res = SYNC.auto_init_from_runtime(rt, state_root=st)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "skipped_non_gitlab_origin")
        self.assertFalse((VB.bases_root(st) / ".git").exists())

    def test_push_when_remote_matches_head_does_not_resurrect_removed_baselines(self) -> None:
        """回归同 HEAD 同步复活脏基线：远端与本地 HEAD 一致时 push/pull 不得用旧快照反向合并复活已清理的过期基线。"""
        bare = _init_bare(self.root / "no-resurrect.git")
        st = self.root / "state-no-resurrect"
        slug = "git.example.net__fe__mono"
        bdir = VB.bases_root(st) / slug
        bdir.mkdir(parents=True)
        VB.dump_yaml(bdir / "manifest.yaml", {
            "schema_version": 1,
            "repo_id": "git.example.net/fe/mono",
            "slug": slug,
            "always": [{"id": "guard-a", "cmd": "node a.mjs", "ratchet": True, "calibrated": "ratchet"}],
            "on_paths": [{"id": "pkg-clean", "cmd": "pnpm lint", "calibrated": "clean"}],
            "high_risk_domains": [],
            "degraded": [],
            "updated_at": "2026-12-20T19:44:40+08:00",
        })
        (bdir / "baselines.json").write_text(json.dumps({
            "schema_version": 1,
            "updated_at": "2026-12-20T19:44:40+08:00",
            "commands": {
                "guard-a": {"baseline_sha": "sha1", "issue_count": 2, "fingerprints": {"err": 2}, "mode": "ratchet"},
                "pkg-clean": {"baseline_sha": "sha1", "issue_count": 2, "fingerprints": {"line | ENOEXEC": 1}, "mode": "ratchet"},
            },
        }), encoding="utf-8")

        init_res = SYNC.init_sync(str(bare), state_root=st, allowed_hosts=["git.example.net"], allow_local_remote=True)
        self.assertTrue(init_res["ok"] and init_res["pushed"])

        # 本地清理掉已变成 clean 的脏基线 pkg-clean，远端此时无任何新提交（r_sha == l_sha）
        (bdir / "baselines.json").write_text(json.dumps({
            "schema_version": 1,
            "updated_at": "2026-12-22T10:30:00+08:00",
            "commands": {
                "guard-a": {"baseline_sha": "sha1", "issue_count": 2, "fingerprints": {"err": 2}, "mode": "ratchet"},
            },
        }), encoding="utf-8")

        push_res = SYNC.push_bases(state_root=st, message="prune stale baseline", allow_local_remote=True)
        self.assertTrue(push_res["ok"] and push_res["pushed"], push_res)

        local_b = json.loads((bdir / "baselines.json").read_text(encoding="utf-8"))
        remote_b = json.loads(_remote_show(bare, f"{slug}/baselines.json"))
        self.assertEqual(list(local_b["commands"]), ["guard-a"])
        self.assertEqual(list(remote_b["commands"]), ["guard-a"])

        # 再次 pull 也不得改动或复活任何已删条目
        pull_res = SYNC.pull_bases(state_root=st, allow_local_remote=True)
        self.assertTrue(pull_res["ok"] and not pull_res.get("changed"), pull_res)
        self.assertEqual(list(json.loads((bdir / "baselines.json").read_text(encoding="utf-8"))["commands"]), ["guard-a"])

    def test_merge_manifest_tombstones_prevent_resurrection_of_retired_gates_and_domains(self) -> None:
        """多机语义合并时，一方已写入退场墓碑的演进门禁与脏高危域绝不得被另一台旧机复活。"""
        old_machine = {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/mono",
            "always": [],
            "on_paths": [
                {"id": "evolved_dup", "paths": ["apps/studio/**"], "cmd": "pnpm test dup", "source": "auto-evolved:t1"},
                {"id": "evolved_alive", "paths": ["apps/studio/src/a/**"], "cmd": "pnpm test alive", "source": "auto-evolved:t2"},
            ],
            "high_risk_domains": ["apps/studio/**", "packages/subscribe/**"],
            "updated_at": "2026-12-30T10:00:00+08:00",
        }
        pruned_machine = {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/mono",
            "always": [],
            "on_paths": [
                {"id": "evolved_alive", "paths": ["apps/studio/src/a/**"], "cmd": "pnpm test alive", "source": "auto-evolved:t2"},
            ],
            "high_risk_domains": ["packages/subscribe/**"],
            "retired_gates": {"evolved_dup": {"retired_at": "2026-12-30T12:00:00+08:00", "reason": "redundant"}},
            "retired_high_risk_domains": {"apps/studio/**": {"retired_at": "2026-12-30T12:00:00+08:00", "reason": "polluted"}},
            "updated_at": "2026-12-30T12:00:00+08:00",
        }
        merged_ab = SYNC._merge_manifest_docs(old_machine, pruned_machine)
        merged_ba = SYNC._merge_manifest_docs(pruned_machine, old_machine)
        for m in (merged_ab, merged_ba):
            self.assertEqual([g["id"] for g in m["on_paths"]], ["evolved_alive"])
            self.assertEqual(m["high_risk_domains"], ["packages/subscribe/**"])
            self.assertIn("evolved_dup", m["retired_gates"])
            self.assertIn("apps/studio/**", m["retired_high_risk_domains"])

    def test_retrospect_digests_allowlist_concurrent_merge_and_prune(self) -> None:
        """retrospect-digests 白名单校验、双机并发上传零冲突合并及过期槽位删除同步。"""
        self.assertTrue(SYNC.is_shareable_relpath("retrospect-digests/_team.json", ["git.example.net"]))
        self.assertTrue(SYNC.is_shareable_relpath("retrospect-digests/2026-12-31-1200/alice.json", ["git.example.net"]))
        for bad_rel in (
            "retrospect-digests/bad-slot/alice.json",
            "retrospect-digests/2026-12-31-1200/alice.txt",
            "retrospect-digests/2026-12-31-1200/.hidden.json",
            "retrospect-digests/2026-12-31-1200/nested/alice.json",
            "retrospect-digests/../manifest.yaml",
            "retrospect-digests/other.json",
        ):
            self.assertFalse(SYNC.is_shareable_relpath(bad_rel, ["git.example.net"]), bad_rel)

        bare = _init_bare(self.root / "team-retro.git")
        st_a = self.root / "retro-a"
        st_b = self.root / "retro-b"
        SYNC.init_sync(str(bare), state_root=st_a, allowed_hosts=["git.example.net"], allow_local_remote=True)
        SYNC.init_sync(str(bare), state_root=st_b, allowed_hosts=["git.example.net"], allow_local_remote=True)

        ba = VB.bases_root(st_a) / "retrospect-digests"
        bb = VB.bases_root(st_b) / "retrospect-digests"
        (ba / "2026-09-01-1200").mkdir(parents=True, exist_ok=True)
        (ba / "2026-12-31-1200").mkdir(parents=True, exist_ok=True)
        (ba / "_team.json").write_text(json.dumps({
            "schema_version": 1, "aggregator": "alice", "aggregate_delay_minutes": 15,
            "updated_at": "2026-12-31T11:50:00+08:00",
        }), encoding="utf-8")
        (ba / "2026-09-01-1200" / "old.json").write_text(json.dumps({
            "member": "old", "collected_at": "2026-09-01T12:00:00+08:00",
        }), encoding="utf-8")
        (ba / "2026-12-31-1200" / "alice.json").write_text(json.dumps({
            "member": "alice", "collected_at": "2026-12-31T12:00:00+08:00", "tasks": 3,
        }), encoding="utf-8")
        pa = SYNC.push_bases(state_root=st_a, message="alice digest", allow_local_remote=True)
        self.assertTrue(pa["ok"] and pa["pushed"], pa)

        # Machine B 离线并发写自己的摘要与一个旧版 _team.json（不应覆盖新版），不先 pull 直接 push
        (bb / "2026-12-31-1200").mkdir(parents=True, exist_ok=True)
        (bb / "_team.json").write_text(json.dumps({
            "schema_version": 1, "aggregator": "stale", "aggregate_delay_minutes": 5,
            "updated_at": "2026-12-30T09:00:00+08:00",
        }), encoding="utf-8")
        (bb / "2026-12-31-1200" / "bob.json").write_text(json.dumps({
            "member": "bob", "collected_at": "2026-12-31T12:01:00+08:00", "tasks": 2,
        }), encoding="utf-8")
        pb = SYNC.push_bases(state_root=st_b, message="bob digest", allow_local_remote=True)
        self.assertTrue(pb["ok"] and pb["pushed"], pb)

        # Machine A pull 后同时拥有双方摘要且保留新版 _team.json，且 retrospect-digests 不进 skipped_local_repos
        pull_a = SYNC.pull_bases(state_root=st_a, allow_local_remote=True)
        self.assertTrue(pull_a["ok"] and pull_a["changed"], pull_a)
        self.assertEqual(json.loads((ba / "_team.json").read_text())["aggregator"], "alice")
        self.assertTrue((ba / "2026-12-31-1200" / "alice.json").is_file())
        self.assertTrue((ba / "2026-12-31-1200" / "bob.json").is_file())
        st_info = SYNC.sync_status(state_root=st_a)
        self.assertNotIn("retrospect-digests", st_info["skipped_local_repos"])

        # Machine A 删除过期槽位并 push：远端同步移除过期文件，保留当期文件
        import shutil
        shutil.rmtree(ba / "2026-09-01-1200")
        pp = SYNC.push_bases(state_root=st_a, message="prune old slot", allow_local_remote=True)
        self.assertTrue(pp["ok"] and pp["pushed"], pp)
        rfiles = _remote_files(bare)
        self.assertNotIn("retrospect-digests/2026-09-01-1200/old.json", rfiles)
        self.assertIn("retrospect-digests/2026-12-31-1200/alice.json", rfiles)
        self.assertIn("retrospect-digests/2026-12-31-1200/bob.json", rfiles)
        self.assertIn("retrospect-digests/_team.json", rfiles)

        # Machine B 随后 pull 同样同步移除已过期的 old.json，绝不反向复活
        pull_b = SYNC.pull_bases(state_root=st_b, allow_local_remote=True)
        self.assertTrue(pull_b["ok"] and pull_b["changed"], pull_b)
        self.assertFalse((bb / "2026-09-01-1200" / "old.json").exists())
        self.assertTrue((bb / "2026-12-31-1200" / "bob.json").is_file())

        # 同秒并发换汇总机时 _team.json 按 revision 单调递增胜出，避免旧机时钟相同反盖新机
        same_ts = "2026-12-31T12:00:00+08:00"
        old_meta = json.dumps({"schema_version": 1, "revision": 1, "enabled": True, "aggregator": "alice", "updated_at": same_ts})
        new_meta = json.dumps({"schema_version": 1, "revision": 2, "enabled": True, "aggregator": "bob", "updated_at": same_ts})
        merged_1 = json.loads(SYNC.merge_shareable_content("_team.json", new_meta, old_meta))
        merged_2 = json.loads(SYNC.merge_shareable_content("_team.json", old_meta, new_meta))
        self.assertEqual(merged_1["aggregator"], "bob")
        self.assertEqual(merged_2["aggregator"], "bob")

    def test_merge_manifest_replays_gate_overrides_into_effective_base(self) -> None:
        """#2 跨机合并 manifest.yaml 后，gate_overrides 的超时与收窄路径必须真正回放到活跃门禁并被 load_effective_base 读取。"""
        remote_doc = {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/demo",
            "slug": "git.example.com__fe__demo",
            "updated_at": "2027-01-01T12:05:00+08:00",
            "always": [],
            "on_paths": [
                {
                    "id": "node-test",
                    "cmd": "pnpm test",
                    "paths": ["src/**", "apps/**"],
                    "timeout_s": 90,
                    "source": "auto-probe",
                }
            ],
        }
        local_doc = {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/demo",
            "slug": "git.example.com__fe__demo",
            "updated_at": "2027-01-01T12:00:00+08:00",
            "always": [],
            "on_paths": [
                {
                    "id": "node-test",
                    "cmd": "pnpm test",
                    "paths": ["src/core/**"],
                    "timeout_s": 300,
                    "source": "auto-probe",
                }
            ],
            "gate_overrides": {
                "node-test": {"paths": ["src/core/**"], "timeout_s": 300},
            },
        }
        merged = SYNC._merge_manifest_docs(remote_doc, local_doc)
        self.assertEqual(merged["gate_overrides"]["node-test"], {"paths": ["src/core/**"], "timeout_s": 300})
        self.assertEqual(merged["on_paths"][0]["paths"], ["src/core/**"])
        self.assertEqual(merged["on_paths"][0]["timeout_s"], 300)

        # 通过真实 load_effective_base 验证运行时读取的是回放后的生效值
        repo = self.root / "ov-repo"
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "remote", "add", "origin", "git@git.example.com:fe/demo.git")
        st = self.root / "st-ov"
        bdir = VB.base_dir_for(repo, state_root=st)
        bdir.mkdir(parents=True, exist_ok=True)
        VB.dump_yaml(bdir / "manifest.yaml", merged)
        VB.dump_yaml(bdir / "rules.yaml", {"schema_version": 1, "rules": []})
        eff = VB.load_effective_base(repo, state_root=st)
        eff_gate = [g for g in eff["on_paths"] if g["id"] == "node-test"][0]
        self.assertEqual(eff_gate["paths"], ["src/core/**"])
        self.assertEqual(eff_gate["timeout_s"], 300)

    def test_merge_manifest_moves_path_overridden_always_gate_to_on_paths(self) -> None:
        """跨机合并时，若远端门禁在 always 而本地有 paths 覆盖，合并后必须落入 on_paths 保持路径限制生效。"""
        remote_doc = {
            "schema_version": 1,
            "repo_id": "git.example.com/team/go-demo",
            "slug": "git.example.com__team__go-demo",
            "updated_at": "2027-01-01T12:10:00+08:00",
            "always": [
                {"id": "go-build", "cmd": "go build ./...", "timeout_s": 90, "source": "auto-probe"},
            ],
            "on_paths": [],
        }
        local_doc = {
            "schema_version": 1,
            "repo_id": "git.example.com/team/go-demo",
            "slug": "git.example.com__team__go-demo",
            "updated_at": "2027-01-01T12:00:00+08:00",
            "always": [],
            "on_paths": [
                {"id": "go-build", "cmd": "go build ./...", "paths": ["src/**"], "timeout_s": 300, "source": "auto-probe"},
            ],
            "gate_overrides": {
                "go-build": {"paths": ["src/**"], "timeout_s": 300},
            },
        }
        merged = SYNC._merge_manifest_docs(remote_doc, local_doc)
        self.assertNotIn("go-build", [g["id"] for g in merged["always"]])
        gb = [g for g in merged["on_paths"] if g["id"] == "go-build"]
        self.assertEqual(len(gb), 1)
        self.assertEqual(gb[0]["paths"], ["src/**"])
        self.assertEqual(gb[0]["timeout_s"], 300)


if __name__ == "__main__":
    unittest.main()
