"""通用验证基座、自动定标、单向棘轮、确定性硬门禁与四道沙盒自动迭代测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core.io import load_script, norm_relpath

VB = load_script("verify_base.py", module_name="test_verify_base_mod")
BOOT = load_script("verify-bootstrap.py", module_name="test_verify_bootstrap_mod")
GATE = load_script("repo-gate.py", module_name="test_repo_gate_mod")
EVOLVE = load_script("verify-evolve.py", module_name="test_verify_evolve_mod")
TR = load_script("task-record.py", module_name="test_task_record_vb")


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _init_git_repo(root: Path, *, remote: str = "git@git.example.com:team/demo.git") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "ci@example.com")
    _git(root, "config", "user.name", "CI")
    if remote:
        _git(root, "remote", "add", "origin", remote)
    return root


def _commit_file(repo: Path, rel: str, content: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


class TestVerifyBaseBootstrapAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="hwf-vb-")
        self.root = Path(self.td.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_multi_stack_probe_and_worktree_shared_identity(self) -> None:
        """探测覆盖 Node/TS/Vue、Go、Python 与空白仓，且主仓与 worktree 共享同一验证基座 slug。"""
        # 1. Node/Vue repo with existing guard + design audit scripts
        node_repo = _init_git_repo(self.root / "web", remote="git@git.example.com:fe/app.git")
        (node_repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        (node_repo / "package.json").write_text(json.dumps({
            "devDependencies": {"typescript": "5.0.0", "vue": "3.5.0"},
            "scripts": {
                "lint:oxlint": "oxlint",
                "check:guard": "node scripts/guard/check-guard.mjs",
                "type-check": "vue-tsc --noEmit",
                "audit:design-ai": "node scripts/audit.mjs",
                "test:invariants": "vitest run invariants",
            },
        }), encoding="utf-8")
        _commit_file(node_repo, "src/auth/login.ts", "export const ok = 1;\n", "init")
        probe = VB.probe_repository(node_repo)
        self.assertIn("node", probe["detected_stacks"])
        self.assertIn("typescript", probe["detected_stacks"])
        self.assertIn("vue", probe["detected_stacks"])
        self.assertIn("js_ts", probe["packs"])
        self.assertIn("src/auth/**", probe["high_risk_domains"])
        always_ids = {g["id"] for g in probe["always_candidates"]}
        path_ids = {g["id"] for g in probe["on_paths_candidates"]}
        self.assertTrue({"node-oxlint", "node-repo-guard", "node-type-check"} <= always_ids)
        self.assertTrue({"node-design-audit", "node-invariants"} <= path_ids)

        # Worktree maps to exact same repo_id & slug as main repo
        wt = self.root / "web-wt"
        _git(node_repo, "worktree", "add", "-b", "feat-wt", str(wt))
        self.assertEqual(VB.repo_identity(node_repo)["slug"], VB.repo_identity(wt)["slug"])

        # 2. Go repo with wire.go and CI commands
        go_repo = _init_git_repo(self.root / "svc", remote="git@git.example.com:be/user.git")
        _commit_file(go_repo, "go.mod", "module example.com/svc\ngo 1.22\n", "init")
        _commit_file(go_repo, "internal/billing/wire.go", "package billing\n", "add wire")
        go_probe = VB.probe_repository(go_repo)
        self.assertEqual(go_probe["detected_stacks"], ["go"])
        self.assertIn("go", go_probe["packs"])
        self.assertIn("internal/billing/**", go_probe["high_risk_domains"])
        self.assertIn("go-vet", {g["id"] for g in go_probe["always_candidates"]})
        self.assertIn("go-test-changed", {g["id"] for g in go_probe["on_paths_candidates"]})

        # 3. Blank / generic repo still gets universal anti-slop pack
        blank_repo = _init_git_repo(self.root / "blank", remote="")
        _commit_file(blank_repo, "README.md", "# empty\n", "init")
        b_probe = VB.probe_repository(blank_repo)
        self.assertEqual(b_probe["detected_stacks"], ["generic"])
        self.assertEqual(b_probe["packs"], ["universal"])

    def test_bootstrap_calibration_ratchet_and_auto_tighten(self) -> None:
        """实跑定标：历史报错自动进入单向棘轮（存量放行、新增秒拦、消债自动收紧），缺工具标 degraded。"""
        repo = _init_git_repo(self.root / "py-ratchet", remote="git@git.example.com:team/py-ratchet.git")
        _commit_file(repo, "app.py", "def ok(x):\n    return x + 1\n", "init")
        _commit_file(repo, "scripts/guard/check-style.py", "import sys\nsys.exit(0)\n", "add guard")

        # Fake runner during bootstrap: guard fails with 2 legacy issues; missing tool fails with env error
        def fake_boot_run(cmd: str, cwd: Path, timeout_s: float):
            if "check-style.py" in cmd:
                return 1, "legacy.py:10: error: legacy_rule_a\nlegacy.py:22: error: legacy_rule_b\n", 0.3, False
            return 0, "ok", 0.1, False

        res = BOOT.bootstrap_repository(repo, state_root=self.state, run_fn=fake_boot_run)
        self.assertEqual(res["status"], "bootstrap")
        self.assertEqual(res["ratchet_count"], 1)

        # Idempotent rerun when stack fingerprint unchanged
        res2 = BOOT.bootstrap_repository(repo, state_root=self.state, run_fn=fake_boot_run)
        self.assertEqual(res2["status"], "up_to_date")
        self.assertFalse(res2["changed"])

        # Feature branch adds clean code -> ratchet sees same 2 legacy issues (line shifted!) -> PASS
        _git(repo, "checkout", "-b", "feat-1")
        _commit_file(repo, "app.py", "def ok(x):\n    return x + 2\n", "feat: safe change")

        def run_same_debt(cmd: str, cwd: Path, timeout_s: float):
            if "check-style.py" in cmd:
                return 1, "legacy.py:15: error: legacy_rule_a\nlegacy.py:30: error: legacy_rule_b\n", 12.0, False
            return 0, "ok", 5.0, False

        g_ok = GATE.run_repo_gate(repo, "main", task="team-py-1", state_root=self.state, run_fn=run_same_debt)
        self.assertEqual(g_ok["exit_code"], VB.EXIT_OK, g_ok)
        self.assertIn("已冻结", g_ok["commands"][0]["ratchet_note"])

        # Feature branch introduces 1 NEW issue -> ratchet blocks with exit=2!
        def run_new_debt(cmd: str, cwd: Path, timeout_s: float):
            if "check-style.py" in cmd:
                return 1, (
                    "legacy.py:15: error: legacy_rule_a\n"
                    "legacy.py:30: error: legacy_rule_b\n"
                    "app.py:2: error: brand_new_violation\n"
                ), 12.0, False
            return 0, "ok", 5.0, False

        g_fail = GATE.run_repo_gate(repo, "main", task="team-py-1", state_root=self.state, run_fn=run_new_debt)
        self.assertEqual(g_fail["exit_code"], VB.EXIT_VIOLATION)
        self.assertTrue(any("brand_new_violation" in x for x in g_fail["commands"][0]["new_issues"]))

        # Fixing 1 legacy issue auto-tightens baseline from 2 -> 1
        def run_less_debt(cmd: str, cwd: Path, timeout_s: float):
            if "check-style.py" in cmd:
                return 1, "legacy.py:15: error: legacy_rule_a\n", 10.0, False
            return 0, "ok", 5.0, False

        g_tight = GATE.run_repo_gate(repo, "main", task="team-py-1", state_root=self.state, run_fn=run_less_debt)
        self.assertEqual(g_tight["exit_code"], VB.EXIT_OK)
        self.assertIn("已自动收紧", g_tight["commands"][0]["ratchet_note"])
        bjson = json.loads((VB.base_dir_for(repo, state_root=self.state) / "baselines.json").read_text())
        self.assertEqual(bjson["commands"]["guard-check-style"]["issue_count"], 1)

        # Environment error returns exit=1 (never exit=2)
        def run_env_err(cmd: str, cwd: Path, timeout_s: float):
            return 127, "bash: missing_bin: command not found", 1.0, False

        g_env = GATE.run_repo_gate(repo, "main", task="team-py-1", state_root=self.state, run_fn=run_env_err)
        self.assertEqual(g_env["exit_code"], VB.EXIT_ENV_ERROR)

    def test_repo_gate_auto_bootstraps_and_catches_builtin_anti_slop(self) -> None:
        """首次无基座直接跑 repo-gate.py 会自动建基座，精准拦截假单测、裸 except 与明文密钥。"""
        repo = _init_git_repo(self.root / "py-slop", remote="git@git.example.com:team/py-slop.git")
        _commit_file(repo, "service.py", "def run():\n    return 1\n", "init")
        _commit_file(repo, "tests/test_service.py", "def test_ok():\n    assert 1 + 1 == 2\n", "init test")

        _git(repo, "checkout", "-b", "feat-slop")
        _commit_file(
            repo,
            "service.py",
            "def run():\n    try:\n        return 1\n    except:\n        return 0\n",
            "bad: bare except",
        )
        _commit_file(
            repo,
            "tests/test_service.py",
            "def test_fake():\n    assert True\n",
            "bad: tautology test",
        )

        rep = GATE.run_repo_gate(repo, "main", task="team-slop-1", state_root=self.state)
        self.assertTrue(rep["bootstrapped"])
        self.assertEqual(rep["exit_code"], VB.EXIT_VIOLATION)
        hit_ids = {v["rule_id"] for v in rep["declarative"]["violations"]}
        self.assertIn("py_no_bare_except", hit_ids)
        self.assertIn("no_tautology_test_assert", hit_ids)

        # Fix both violations -> gate passes & writes SHA receipt
        _commit_file(
            repo,
            "service.py",
            "def run():\n    try:\n        return 1\n    except ValueError:\n        return 0\n",
            "fix: specific except",
        )
        good_sha = _commit_file(
            repo,
            "tests/test_service.py",
            "import service\ndef test_real():\n    assert service.run() == 1\n",
            "fix: real assertion",
        )
        rep_ok = GATE.run_repo_gate(repo, "main", task="team-slop-1", state_root=self.state)
        self.assertEqual(rep_ok["exit_code"], VB.EXIT_OK, rep_ok)
        ok, missing = VB.has_valid_gate_receipt(repo, [good_sha], state_root=self.state)
        self.assertTrue(ok, missing)

    def test_four_gate_sandbox_auto_evolve_retire_rollback_and_promote(self) -> None:
        """验证四道沙盒校验：全过自动生效并拦下次提交；历史误报退回待拍板；支持误报退场、30天零命中退场、回滚与升格入仓。"""
        repo = _init_git_repo(self.root / "evo", remote="git@git.example.com:team/evo.git")
        # Build clean main history
        for i in range(5):
            _commit_file(repo, f"src/auth/mod_{i}.py", f"def fn_{i}(x):\n    return x + {i}\n", f"feat: mod {i}")
        _commit_file(repo, "tests/test_auth.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(2 + 2, 4)\n", "add test")
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)

        # Create a bad commit and fix commit on a feature branch
        _git(repo, "checkout", "-b", "feat-101")
        bad_sha = _commit_file(
            repo,
            "src/auth/token.py",
            "def verify(tok):\n    return UNSAFE_BYPASS_TOKEN(tok)\n",
            "bad: unsafe bypass",
        )
        good_sha = _commit_file(
            repo,
            "src/auth/token.py",
            "def verify(tok):\n    return bool(tok)\n",
            "fix: remove unsafe bypass",
        )

        # 1. Clean rule passes all 4 sandbox gates -> auto-enforced immediately!
        EVOLVE.capture_learnings(
            repo,
            task="team-evo-101",
            source="review",
            bad_sha=bad_sha,
            good_sha=good_sha,
            rule_id="no_unsafe_bypass_token",
            pattern=r"\bUNSAFE_BYPASS_TOKEN\s*\(",
            globs=["src/auth/**/*.py"],
            message="禁止在鉴权模块调用 UNSAFE_BYPASS_TOKEN",
            fix_hint="改为标准签名校验",
            state_root=self.state,
        )
        ev1 = EVOLVE.evolve_repository(repo, state_root=self.state)
        self.assertEqual([r["id"] for r in ev1["activated_rules"]], ["no_unsafe_bypass_token"])

        # Immediately blocks any future commit repeating UNSAFE_BYPASS_TOKEN!
        _git(repo, "checkout", "main")
        _git(repo, "checkout", "-b", "feat-102")
        _commit_file(
            repo,
            "src/auth/new_check.py",
            "def check(t):\n    return UNSAFE_BYPASS_TOKEN(t)\n",
            "repeat bad pattern",
        )
        g_blocked = GATE.run_repo_gate(repo, "main", task="team-evo-102", state_root=self.state)
        self.assertEqual(g_blocked["exit_code"], VB.EXIT_VIOLATION)
        self.assertIn("no_unsafe_bypass_token", {v["rule_id"] for v in g_blocked["declarative"]["violations"]})

        # 2. Broad rule that false-positives on historical main commits -> rejected & queued to pending_candidates!
        EVOLVE.capture_learnings(
            repo,
            task="team-evo-103",
            source="review",
            bad_diff="diff --git a/src/auth/a.py b/src/auth/a.py\n@@ -0,0 +1,1 @@\n+return x + 1\n",
            good_diff="diff --git a/src/auth/a.py b/src/auth/a.py\n@@ -0,0 +1,1 @@\n+return x\n",
            rule_id="too_broad_return_plus",
            pattern=r"\breturn\s+x\s*\+",
            globs=["src/auth/**/*.py"],
            message="过宽规则测试",
            state_root=self.state,
        )
        ev2 = EVOLVE.evolve_repository(repo, state_root=self.state)
        self.assertEqual(ev2["activated_rules"], [])
        self.assertTrue(any(p.get("rule_id") == "too_broad_return_plus" for p in ev2["pending_for_review"]))

        # 3. Promote stable rule (hits >= 1, false_positives == 0) into .team-up/verify.yaml
        prom = BOOT.promote_base_to_repo(repo, state_root=self.state, apply=True)
        self.assertEqual(prom["status"], "promoted")
        self.assertEqual(prom["rules_count"], 1)
        self.assertTrue((repo / ".team-up/verify.yaml").is_file())
        (repo / ".team-up/verify.yaml").unlink()

        # 4. Recording >= 2 false positives auto-retires the evolved rule
        o1 = GATE.record_rule_override(repo, "no_unsafe_bypass_token", "fp1", state_root=self.state)
        self.assertFalse(o1["auto_retired"])
        o2 = GATE.record_rule_override(repo, "no_unsafe_bypass_token", "fp2", state_root=self.state)
        self.assertTrue(o2["auto_retired"])

        # After auto-retirement, the rule no longer blocks
        g_after = GATE.run_repo_gate(repo, "main", task="team-evo-102", state_root=self.state)
        self.assertNotIn("no_unsafe_bypass_token", {v["rule_id"] for v in g_after["declarative"]["violations"]})

        # 5. Rollback restores the evolved rule cleanly
        rb = VB.rollback_base(repo, steps=1, state_root=self.state)
        self.assertTrue(rb["ok"])
        g_restored = GATE.run_repo_gate(repo, "main", task="team-evo-102", state_root=self.state)
        self.assertIn("no_unsafe_bypass_token", {v["rule_id"] for v in g_restored["declarative"]["violations"]})

    def test_hot_dir_promotion_test_binding_and_cross_repo_summary(self) -> None:
        """测试：回归测试自动绑 on_paths、2 单同目录打回自动晋升高危域、跨 2 仓同模式触发全局升格候选。"""
        repo1 = _init_git_repo(self.root / "r1", remote="git@git.example.com:team/r1.git")
        _commit_file(repo1, "pkg/exporter/core.py", "def run_export(): return 1\n", "init")
        _commit_file(repo1, "tests/test_exporter.py", "import unittest\nclass T(unittest.TestCase):\n    def test_s(self): self.assertEqual(2, 2)\n", "init test")
        BOOT.bootstrap_repository(repo1, state_root=self.state, skip_calibration=True)

        # Simulate 2 distinct tasks with review bounce in pkg/exporter + a debug fix test command
        t1 = repo1 / ".hwf/tmp/team-r1-1/reviews"
        t1.mkdir(parents=True)
        (t1 / "r1.md").write_text("验证沉淀：禁止裸导出写入 ｜ 确定性规则 ｜ pkg/exporter/**/*.py\n", encoding="utf-8")
        EVOLVE.capture_learnings(repo1, task="team-r1-1", source="review", state_root=self.state)
        EVOLVE.capture_learnings(
            repo1,
            task="team-r1-2",
            source="debug_fix",
            test_cmd="python3 -m unittest tests/test_exporter.py",
            globs=["pkg/exporter/**"],
            message="exporter 回归验证",
            state_root=self.state,
        )
        # Also manually add prod_dirs via a second bounce learning in pkg/exporter
        bdir1 = VB.base_dir_for(repo1, state_root=self.state)
        with (bdir1 / "learnings.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"learning_id": "lrn-hot2", "task": "team-r1-2", "source": "test_escape", "prod_dirs": ["pkg/exporter"], "status": "pending"}) + "\n")

        ev = EVOLVE.evolve_repository(repo1, state_root=self.state)
        self.assertEqual(len(ev["bound_tests"]), 1)
        # 已下线“2单打回自动晋升高危域”，高危域不再自动膨胀
        self.assertEqual(ev["promoted_domains"], [])

        # Cross-repo candidate detection: same enforced pattern in repo1 & repo2
        repo2 = _init_git_repo(self.root / "r2", remote="git@git.example.com:team/r2.git")
        _commit_file(repo2, "app.py", "x = 1\n", "init")
        BOOT.bootstrap_repository(repo2, state_root=self.state, skip_calibration=True)
        for r in (repo1, repo2):
            bd = VB.base_dir_for(r, state_root=self.state)
            VB.dump_yaml(bd / "rules.yaml", {
                "schema_version": 1,
                "rules": [{
                    "id": "no_eval_call",
                    "status": "enforced",
                    "pattern": r"\beval\s*\(",
                    "message": "禁 eval",
                    "scope": "prod_code",
                    "stats": {"evals": 5, "hits": 1, "false_positives": 0},
                }],
                "pending_candidates": [],
            })
        summary = EVOLVE.summarize_all_bases(state_root=self.state)
        self.assertEqual(summary["bases_count"], 2)
        self.assertEqual(len(summary["cross_repo_promotion_candidates"]), 1)
        self.assertEqual(summary["cross_repo_promotion_candidates"][0]["id"], "no_eval_call")

    def test_release_check_enforces_repo_gate_receipt_even_for_minimal_and_debug(self) -> None:
        """决策 4A：即使在极简或 debug 免评审通道，release-check 也强制核验终版 SHA 已过 repo-gate.py。"""
        origin = self.root / "origin.git"
        repo = self.root / "rel-repo"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        _git(repo, "checkout", "-b", "main")
        _commit_file(repo, "app.py", "x = 1\n", "init")
        _git(repo, "push", "-u", "origin", "main")
        _git(repo, "push", "origin", "main:release-99")

        _git(repo, "checkout", "-b", "debug-99", "origin/release-99")
        fix_sha = _commit_file(repo, "app.py", "x = 2\n", "fix: quick bug")
        _git(repo, "branch", "-f", "release-99", fix_sha)

        # Mark task as debug mode (exempt from code-review, NOT exempt from repo-gate!)
        tdir = repo / ".hwf/tmp/repo-99"
        tdir.mkdir(parents=True)
        (tdir / "STATE.md").write_text("- 流程模式：debug 模式\n- 当前阶段：待上线\n", encoding="utf-8")

        with patch.dict(os.environ, {"HWF_STATE_DIR": str(self.state)}):
            BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
            # Without repo-gate receipt -> HELD!
            rel_bad = TR.release_check(str(repo), "release-99", "origin/main", [fix_sha], fetch=False, task="repo-99")
            self.assertTrue(any("repo-gate.py" in p for p in rel_bad["problems"]), rel_bad["problems"])

            # After running repo-gate.py -> OK!
            rep = GATE.run_repo_gate(repo, "origin/main", task="repo-99", state_root=self.state)
            self.assertEqual(rep["exit_code"], VB.EXIT_OK, rep)
            rel_ok = TR.release_check(str(repo), "release-99", "origin/main", [fix_sha], fetch=False, task="repo-99")
            self.assertEqual(rel_ok["problems"], [])

    def test_zero_hit_30d_auto_retire_and_dual_layer_overlay_merge(self) -> None:
        """测试满 30 天且评估 >= 10 次零命中的演进规则自动退场，以及仓库契约层与托管层并集叠加。"""
        repo = _init_git_repo(self.root / "dual", remote="git@git.example.com:team/dual.git")
        _commit_file(repo, "app.py", "def f(): return 1\n", "init")
        _commit_file(
            repo,
            "docs/agents/herdr-project.yaml",
            yaml.safe_dump({
                "quality_gates": {
                    "always": [{"name": "repo-custom-ok", "cmd": "python3 -c 'assert 1 == 1'"}],
                    "high_risk_domains": ["critical/**"],
                }
            }),
            "add repo contract",
        )
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
        eff = VB.load_effective_base(repo, state_root=self.state)
        self.assertTrue(eff["has_repo_contract"])
        self.assertIn("repo-custom-ok", {g["id"] for g in eff["always"]})
        self.assertIn("critical/**", eff["high_risk_domains"])

        # Seed a 35-day-old zero-hit evolved rule with 12 evaluations -> auto-retired on evolve
        bdir = VB.base_dir_for(repo, state_root=self.state)
        VB.dump_yaml(bdir / "rules.yaml", {
            "schema_version": 1,
            "rules": [{
                "id": "stale_zero_hit_rule",
                "status": "enforced",
                "protected": False,
                "pattern": r"\bNEVER_SEEN_TOKEN\b",
                "message": "stale rule",
                "scope": "prod_code",
                "created_at": "2026-10-01T00:00:00+08:00",
                "stats": {"evals": 12, "hits": 0, "false_positives": 0, "last_hit_at": ""},
            }],
            "pending_candidates": [],
        })
        ev = EVOLVE.evolve_repository(repo, state_root=self.state, now_ts=time.time() + 40 * 86400)
        self.assertTrue(any(r["id"] == "stale_zero_hit_rule" for r in ev["retired_rules"]))

    def test_build_command_env_resolves_nvm_default_and_main_repo_pnpm_cli(self) -> None:
        """回归 web-v1：非交互子进程自动补齐 nvm 默认版本与主仓 .pnpm-cli，不覆盖调用方既有 PATH。"""
        fake_home = self.root / "home"
        for ver in ("v9.9.9", "v24.14.0", "v24.14.1"):
            node_bin = fake_home / ".nvm/versions/node" / ver / "bin/node"
            node_bin.parent.mkdir(parents=True, exist_ok=True)
            node_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        alias_def = fake_home / ".nvm/alias/default"
        alias_def.parent.mkdir(parents=True, exist_ok=True)
        alias_def.write_text("24\n", encoding="utf-8")

        repo = _init_git_repo(self.root / "pnpm-repo", remote="git@git.example.com:fe/pnpm-repo.git")
        _commit_file(repo, "README.md", "# hi\n", "init")
        pnpm_bin = repo / ".pnpm-cli/pnpm"
        pnpm_bin.parent.mkdir(parents=True, exist_ok=True)
        pnpm_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        wt = self.root / "pnpm-repo-wt"
        _git(repo, "worktree", "add", "-b", "feat-env", str(wt))

        env = VB.build_command_env(wt, base_env={"PATH": "/custom/bin:/usr/bin"}, home=fake_home)
        parts = env["PATH"].split(os.pathsep)
        # 主仓 .pnpm-cli 前置，既有 PATH 保持顺序，nvm v24.14.1（按 semver 选主版本 24 最新）作为后备追加
        self.assertEqual(parts[0], str((repo / ".pnpm-cli").resolve()))
        self.assertEqual(parts[1:3], ["/custom/bin", "/usr/bin"])
        self.assertIn(str(fake_home / ".nvm/versions/node/v24.14.1/bin"), parts[3:])
        self.assertNotIn(str(fake_home / ".nvm/versions/node/v24.14.0/bin"), parts)

        # 也支持 lts/* 间接别名链
        (fake_home / ".nvm/alias/lts/krypton").parent.mkdir(parents=True, exist_ok=True)
        (fake_home / ".nvm/alias/lts/krypton").write_text("v24.14.0\n", encoding="utf-8")
        alias_def.write_text("lts/krypton\n", encoding="utf-8")
        env2 = VB.build_command_env(repo, base_env={"PATH": "/usr/bin"}, home=fake_home)
        self.assertIn(str(fake_home / ".nvm/versions/node/v24.14.0/bin"), env2["PATH"].split(os.pathsep))

    def test_refresh_protects_verified_gates_from_env_error_degradation(self) -> None:
        """回归 17:36 web-v1 事故：刷新遇到缺 node 等环境错误时绝不把已验证绿灯门禁清空进 degraded。"""
        repo = _init_git_repo(self.root / "node-protect", remote="git@git.example.com:fe/protect.git")
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"scripts": {"lint:oxlint": "oxlint", "type-check": "vue-tsc"}}),
            "init",
        )
        ok_run = lambda cmd, cwd, timeout_s: (0, "ok", 0.5, False)
        b1 = BOOT.bootstrap_repository(repo, state_root=self.state, run_fn=ok_run)
        self.assertEqual(b1["always_count"], 2)
        self.assertEqual(b1["degraded_count"], 0)

        # 变更 scripts 触发指纹变化，但模拟子进程缺 node（全部 env_error）-> 自动刷新必须拒绝覆盖原基座！
        _commit_file(
            repo,
            "package.json",
            json.dumps({"scripts": {"lint:oxlint": "oxlint", "type-check": "vue-tsc", "check:guard": "node g.mjs"}}),
            "add guard",
        )
        env_fail_run = lambda cmd, cwd, timeout_s: (127, "env: node: No such file or directory", 0.01, False)
        b2 = BOOT.bootstrap_repository(repo, state_root=self.state, run_fn=env_fail_run)
        self.assertEqual(b2["status"], "refresh_skipped_env_error")
        self.assertFalse(b2["changed"])
        manifest = VB.load_yaml(VB.base_dir_for(repo, state_root=self.state) / "manifest.yaml", default={})
        self.assertEqual({g["id"] for g in manifest["always"]}, {"node-oxlint", "node-type-check"})
        self.assertEqual(manifest["degraded"], [])

        # 若 --force 刷新时仅部分命令偶发 env_error，此前已验证过的同命令门禁仍被保留在原桶中不被误降级
        def partial_env_fail(cmd: str, cwd: Path, timeout_s: float):
            if "lint:oxlint" in cmd:
                return 127, "env: node: No such file or directory", 0.01, False
            return 0, "ok", 0.3, False

        b3 = BOOT.bootstrap_repository(repo, state_root=self.state, force=True, run_fn=partial_env_fail)
        self.assertEqual(b3["status"], "refresh")
        manifest3 = VB.load_yaml(VB.base_dir_for(repo, state_root=self.state) / "manifest.yaml", default={})
        self.assertEqual({g["id"] for g in manifest3["always"]}, {"node-oxlint", "node-type-check", "node-repo-guard"})
        self.assertEqual(manifest3["degraded"], [])

    def test_semantic_fingerprint_and_worktree_bootstrap_anchor_prevent_pingpong(self) -> None:
        """无关 CI 部署改动与版本号更新不触发重刷，且 worktree 跑门禁以主仓为定标锚点不互相改写指纹。"""
        repo = _init_git_repo(self.root / "fp-repo", remote="git@git.example.com:fe/fp-repo.git")
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"version": "1.0.0", "scripts": {"lint:oxlint": "oxlint"}}),
            "init pkg",
        )
        _commit_file(repo, ".gitlab-ci.yml", "deploy:\n  script:\n    - echo deploy-v1\n", "init ci")
        fp1 = VB.compute_stack_fingerprint(repo)

        # 修改无关部署脚本与版本号 -> 语义指纹必须保持不变
        _commit_file(repo, ".gitlab-ci.yml", "deploy:\n  script:\n    - echo deploy-v2\n    - echo extra\n", "ci deploy")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"version": "1.0.1", "scripts": {"lint:oxlint": "oxlint"}}),
            "bump version",
        )
        self.assertEqual(VB.compute_stack_fingerprint(repo), fp1)

        # 真正新增门禁脚本 -> 语义指纹必须变化
        _commit_file(
            repo,
            "package.json",
            json.dumps({"version": "1.0.1", "scripts": {"lint:oxlint": "oxlint", "check:guard": "node g.mjs"}}),
            "add guard script",
        )
        fp2 = VB.compute_stack_fingerprint(repo)
        self.assertNotEqual(fp2, fp1)

        # 主仓先建立基座；在 worktree 上改分支内契约后跑 repo-gate，不得反复触发共享基座刷新
        ok_run = lambda cmd, cwd, timeout_s: (0, "ok", 0.2, False)
        BOOT.bootstrap_repository(repo, state_root=self.state, run_fn=ok_run)
        wt = self.root / "fp-wt"
        _git(repo, "worktree", "add", "-b", "feat-fp", str(wt))
        _commit_file(wt, "docs/agents/herdr-project.yaml", "quality_gates:\n  high_risk_domains:\n    - custom/**\n", "wt contract")
        boot_calls: list[Path] = []

        def track_boot(cmd: str, cwd: Path, timeout_s: float):
            boot_calls.append(cwd)
            return 0, "ok", 0.2, False

        rep = GATE.run_repo_gate(
            wt,
            "main",
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (0, "ok", 10.0, False),
            bootstrap_run_fn=track_boot,
        )
        self.assertEqual(rep["exit_code"], VB.EXIT_OK)
        self.assertFalse(rep["bootstrapped"])
        self.assertEqual(boot_calls, [])
        # worktree 自身新增的契约高危域仍照常生效
        self.assertIn("custom/**", VB.load_effective_base(wt, state_root=self.state)["high_risk_domains"])

    def test_ratchet_freezes_chinese_nonstandard_output_and_self_heals_empty_baseline(self) -> None:
        """回归 web-v1 sync:design-tokens 事故：中文/非标准报错须提取稳定行指纹入棘轮，且旧空指纹基线能自动自愈。"""
        repo = _init_git_repo(self.root / "cn-ratchet", remote="git@git.example.com:fe/cn-ratchet.git")
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"scripts": {"sync:design-tokens": "node scripts/sync-tokens.mjs"}}),
            "init pkg",
        )
        _commit_file(repo, "src/App.vue", "<template><div /></template>\n", "init vue")

        cn_legacy_out = (
            "运营设计规范令牌已是最新（来源：https://example.test/marketing/tokens.css），无需更新。\n\n"
            "$ node scripts/design-system-audit/sync-tokens.mjs --check\n"
            "本地产品 UI 设计规范令牌与最新规范存在差异（来源：https://example.test/tokens.css）：\n"
            "  新增 (18)：dark:--plan-blue-bg, light:--plan-blue-bg\n"
            "请在 look-monorepo 同步产品令牌并发布 @look/ui，再更新本仓锁定版本。\n"
            "[ELIFECYCLE] Command failed with exit code 1.\n"
        )
        cn_new_drift_out = cn_legacy_out.replace("新增 (18)", "新增 (19)")

        # 1. 基线定标：中文输出提取出稳定行指纹（不含 $ 与 [ELIFECYCLE] 噪声），issue_count > 0
        res = BOOT.bootstrap_repository(
            repo,
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (1, cn_legacy_out, 1.2, False),
        )
        self.assertEqual(res["ratchet_count"], 1)
        bdir = VB.base_dir_for(repo, state_root=self.state)
        bjson = json.loads((bdir / "baselines.json").read_text(encoding="utf-8"))
        tok_b = bjson["commands"]["node-design-tokens"]
        self.assertGreaterEqual(tok_b["issue_count"], 4)
        self.assertFalse(any("ELIFECYCLE" in k or "$ node" in k for k in tok_b["fingerprints"]))

        # 2. 功能分支改 .vue 未引入新令牌差异 -> 棘轮完美冻结放行并签出 receipt
        _git(repo, "checkout", "-b", "feat-vue")
        head_ok = _commit_file(repo, "src/App.vue", "<template><div>ok</div></template>\n", "feat: update view")
        g_ok = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-cn-1",
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (1, cn_legacy_out, 500.0, False),
        )
        self.assertEqual(g_ok["exit_code"], VB.EXIT_OK, g_ok)
        self.assertIn("已冻结", g_ok["commands"][0]["ratchet_note"])
        ok_r, missing = VB.has_valid_gate_receipt(repo, [head_ok], state_root=self.state)
        self.assertTrue(ok_r, missing)

        # 3. 引入新的令牌漂移（新增 18 -> 19）-> 棘轮立刻拦截 exit=2
        g_bad = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-cn-1",
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (1, cn_new_drift_out, 500.0, False),
        )
        self.assertEqual(g_bad["exit_code"], VB.EXIT_VIOLATION)
        self.assertIn("突破存量基线", g_bad["commands"][0]["ratchet_note"])

        # 4. 模拟升级前遗留的坏空指纹基线（baseline_exit_code=1, issue_count=0, fingerprints={} 且无 tightened_at）
        #    repo-gate 应自动触发一次自愈重校准并放行，且下一轮不再重复重刷
        bjson["commands"]["node-design-tokens"] = {
            "baseline_sha": "deadbeef",
            "baseline_exit_code": 1,
            "issue_count": 0,
            "fingerprints": {},
            "captured_at": "2026-12-19T21:21:13+08:00",
            "mode": "ratchet",
        }
        (bdir / "baselines.json").write_text(json.dumps(bjson, ensure_ascii=False, indent=2), encoding="utf-8")
        heal_calls: list[str] = []

        def heal_boot(cmd: str, cwd: Path, timeout_s: float):
            heal_calls.append(cmd)
            return 1, cn_legacy_out, 1.0, False

        g_healed = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-cn-1",
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (1, cn_legacy_out, 500.0, False),
            bootstrap_run_fn=heal_boot,
        )
        self.assertEqual(g_healed["exit_code"], VB.EXIT_OK, g_healed)
        self.assertTrue(g_healed["bootstrapped"])
        self.assertEqual(len(heal_calls), 1)
        # 下一轮基线已健全，不再重复自愈重刷
        g_next = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-cn-1",
            state_root=self.state,
            run_fn=lambda cmd, cwd, timeout_s: (1, cn_legacy_out, 500.0, False),
            bootstrap_run_fn=heal_boot,
        )
        self.assertEqual(g_next["exit_code"], VB.EXIT_OK)
        self.assertFalse(g_next["bootstrapped"])
        self.assertEqual(len(heal_calls), 1)

        # 5. 无输出非零退出命令也能产出 exit|code 兜底指纹，避免 issue_count=0 死循环
        empty_fps = VB.extract_issue_fingerprints("[ELIFECYCLE] Command failed with exit code 2.\n", returncode=2)
        self.assertEqual(dict(empty_fps), {"exit | code=2": 1})

    def test_ci_job_token_required_is_classified_as_env_error_and_drops_broken_ratchet(self) -> None:
        """回归 web-v1 check:mutation-contract：本地缺 CI_JOB_TOKEN（JOB_TOKEN_REQUIRED）归类环境缺失进 degraded，不被旧空棘轮绑死。"""
        self.assertTrue(VB.is_environment_error(1, "$ node scripts/ci/check.mjs\nJOB_TOKEN_REQUIRED\n[ELIFECYCLE] Command failed with exit code 1.\n"))
        self.assertFalse(VB.is_environment_error(1, "tests/auth.test.ts:12:5: AssertionError: expected JOB_TOKEN_REQUIRED\n"))

        repo = _init_git_repo(self.root / "ci-tok", remote="git@git.example.com:fe/ci-tok.git")
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"scripts": {"lint:oxlint": "oxlint", "check:mutation-contract": "node ci.mjs"}}),
            "init pkg",
        )
        # 先塞入旧版本留下的坏 manifest + 空棘轮基线
        bdir = VB.base_dir_for(repo, state_root=self.state)
        bdir.mkdir(parents=True, exist_ok=True)
        VB.dump_yaml(bdir / "manifest.yaml", {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/ci-tok",
            "slug": bdir.name,
            "main_root": str(repo),
            "stack_fingerprint": "old",
            "detected_stacks": ["node"],
            "packs": ["universal", "js_ts"],
            "always": [{"id": "node-oxlint", "cmd": "pnpm run lint:oxlint", "calibrated": "clean"}],
            "on_paths": [{"id": "node-mutation-contract", "cmd": "pnpm run check:mutation-contract", "paths": ["src/**"], "ratchet": True, "calibrated": "ratchet"}],
            "high_risk_domains": [],
            "degraded": [],
        })
        (bdir / "baselines.json").write_text(json.dumps({
            "schema_version": 1,
            "commands": {
                "node-mutation-contract": {
                    "baseline_sha": "abc", "baseline_exit_code": 1, "issue_count": 0, "fingerprints": {}, "mode": "ratchet",
                },
            },
        }), encoding="utf-8")

        def run_ci_tok(cmd: str, cwd: Path, timeout_s: float):
            if "check:mutation-contract" in cmd:
                return 1, "JOB_TOKEN_REQUIRED\n[ELIFECYCLE] Command failed with exit code 1.\n", 0.08, False
            return 0, "ok", 0.2, False

        res = BOOT.bootstrap_repository(repo, state_root=self.state, force=True, run_fn=run_ci_tok)
        self.assertEqual(res["status"], "refresh")
        manifest = VB.load_yaml(bdir / "manifest.yaml", default={})
        self.assertEqual([g["id"] for g in manifest["always"]], ["node-oxlint"])
        self.assertNotIn("node-mutation-contract", [g["id"] for g in manifest["on_paths"]])
        self.assertEqual([g["id"] for g in manifest["degraded"]], ["node-mutation-contract"])
        bjson = json.loads((bdir / "baselines.json").read_text(encoding="utf-8"))
        self.assertNotIn("node-mutation-contract", bjson["commands"])

    def test_enoexec_polluted_ratchet_and_ci_only_token_self_heal_without_resurrection(self) -> None:
        """回归 CI 专用门禁与 pnpm ENOEXEC 污染：ENOEXEC 归类环境错误；被污染的非空假棘轮与 CI 凭据缺失刷新时不复活，并自动清孤儿基线。"""
        enoexec_out = (
            'ERROR Failed to switch pnpm to v12.23.0. Looks like pnpm CLI is missing at "/Users/dev/Library/pnpm/.tools/pnpm/12.23.0/bin" or is incorrect\n'
            "spawnSync /Users/dev/Library/pnpm/.tools/pnpm/12.23.0/bin/pnpm ENOEXEC\n"
        )
        self.assertTrue(VB.is_environment_error(1, enoexec_out))
        self.assertFalse(VB.is_ci_only_environment_error(1, enoexec_out))
        self.assertTrue(VB.is_ci_only_environment_error(1, "$ node scripts/ci/check.mjs\nJOB_TOKEN_REQUIRED\n"))
        self.assertFalse(VB.is_ci_only_environment_error(1, "tests/ci.test.ts:9:2: AssertionError: JOB_TOKEN_REQUIRED\n"))

        repo = _init_git_repo(self.root / "enoexec-ci", remote="git@git.example.com:fe/enoexec-ci.git")
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")
        _commit_file(
            repo,
            "package.json",
            json.dumps({"scripts": {"lint:oxlint": "oxlint", "check:mutation-contract": "node scripts/ci/check.mjs"}}),
            "init pkg",
        )
        _commit_file(repo, "src/canvas-v2/board.ts", "export const v = 1;\n", "init canvas")

        # 复现真实污染现场：on_paths 里存着带非空 ENOEXEC 指纹的假 ratchet，且 baselines.json 残留已变 clean 与孤儿旧项
        bdir = VB.base_dir_for(repo, state_root=self.state)
        bdir.mkdir(parents=True, exist_ok=True)
        cur_fp = VB.compute_stack_fingerprint(repo)
        VB.dump_yaml(bdir / "manifest.yaml", {
            "schema_version": 1,
            "repo_id": "git.example.com/fe/enoexec-ci",
            "slug": bdir.name,
            "stack_fingerprint": cur_fp,
            "detected_stacks": ["node"],
            "packs": ["universal", "js_ts"],
            "always": [{"id": "node-oxlint", "cmd": "pnpm run lint:oxlint", "calibrated": "clean"}],
            "on_paths": [{
                "id": "node-mutation-contract",
                "cmd": "pnpm run check:mutation-contract",
                "paths": ["src/canvas*/**"],
                "ratchet": True,
                "calibrated": "ratchet",
            }],
            "high_risk_domains": [],
            "degraded": [],
        })
        polluted_baselines = {
            "schema_version": 1,
            "commands": {
                "node-mutation-contract": {
                    "baseline_sha": "abc123",
                    "baseline_exit_code": 1,
                    "issue_count": 2,
                    "fingerprints": {
                        "line | ERROR Failed to switch pnpm to v12.23.0. Looks like pnpm CLI is missing": 1,
                        "line | spawnSync /Users/dev/Library/pnpm/.tools/pnpm/12.23.0/bin/pnpm ENOEXEC": 1,
                    },
                    "mode": "ratchet",
                },
                "node-oxlint": {
                    "baseline_sha": "abc123",
                    "baseline_exit_code": 1,
                    "issue_count": 2,
                    "fingerprints": {"line | spawnSync /tmp/pnpm ENOEXEC": 1},
                    "mode": "ratchet",
                },
                "obsolete-removed-gate": {
                    "baseline_sha": "abc123",
                    "baseline_exit_code": 1,
                    "issue_count": 0,
                    "fingerprints": {},
                    "tightened_at": "2026-12-20T00:00:00+08:00",
                    "mode": "ratchet",
                },
            },
        }
        (bdir / "baselines.json").write_text(json.dumps(polluted_baselines, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertTrue(VB.has_broken_ratchet_baseline(polluted_baselines))

        _git(repo, "checkout", "-b", "feat-canvas")
        _commit_file(repo, "src/canvas-v2/board.ts", "export const v = 2;\n", "feat: update canvas")

        boot_calls: list[str] = []

        def run_with_ci_token_missing(cmd: str, cwd: Path, timeout_s: float):
            boot_calls.append(cmd)
            if "check:mutation-contract" in cmd:
                return 1, "$ node scripts/ci/check.mjs\nJOB_TOKEN_REQUIRED\n[ELIFECYCLE] Command failed with exit code 1.\n", 0.09, False
            return 0, "ok", 0.12, False

        # repo-gate 自动识别 ENOEXEC 污染基线并触发一次自愈刷新：CI 专用门禁直接进 degraded，不被 prev_verified 复活
        rep1 = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-enoexec-40",
            state_root=self.state,
            run_fn=lambda c, r, t: (0, "ok", 5.0, False),
            bootstrap_run_fn=run_with_ci_token_missing,
        )
        self.assertEqual(rep1["exit_code"], VB.EXIT_OK, rep1)
        self.assertTrue(rep1["bootstrapped"])
        self.assertGreaterEqual(len(boot_calls), 2)

        manifest = VB.load_yaml(bdir / "manifest.yaml", default={})
        self.assertNotIn("node-mutation-contract", [g["id"] for g in manifest["on_paths"]])
        deg = [g for g in manifest["degraded"] if g["id"] == "node-mutation-contract"]
        self.assertEqual(len(deg), 1)
        self.assertNotIn("ratchet", deg[0])
        self.assertIn("CI 专用环境变量", deg[0]["reason"])
        bjson = json.loads((bdir / "baselines.json").read_text(encoding="utf-8"))
        self.assertEqual(bjson["commands"], {})
        self.assertFalse(VB.has_broken_ratchet_baseline(bjson))

        # 下一轮直接通过，不再重复自愈重刷
        prev_boot_calls = len(boot_calls)
        rep2 = GATE.run_repo_gate(
            repo,
            "main",
            task="fe-enoexec-40",
            state_root=self.state,
            run_fn=lambda c, r, t: (0, "ok", 5.0, False),
            bootstrap_run_fn=run_with_ci_token_missing,
        )
        self.assertEqual(rep2["exit_code"], VB.EXIT_OK)
        self.assertFalse(rep2["bootstrapped"])
        self.assertEqual(len(boot_calls), prev_boot_calls)

        # 非 force 增量刷新：原 clean 门禁改为依赖 CI_JOB_TOKEN 时也必须正常降级（不报 refresh_skipped_env_error）
        _git(repo, "checkout", "main")
        VB.dump_yaml(bdir / "manifest.yaml", {
            **manifest,
            "stack_fingerprint": "force-incremental-refresh",
            "on_paths": [{
                "id": "node-mutation-contract",
                "cmd": "pnpm run check:mutation-contract",
                "paths": ["src/canvas*/**"],
                "calibrated": "clean",
            }],
            "degraded": [],
        })
        inc = BOOT.bootstrap_repository(repo, state_root=self.state, force=False, run_fn=run_with_ci_token_missing)
        self.assertEqual(inc["status"], "refresh", inc)
        inc_m = VB.load_yaml(bdir / "manifest.yaml", default={})
        self.assertNotIn("node-mutation-contract", [g["id"] for g in inc_m["on_paths"]])
        self.assertEqual([g["id"] for g in inc_m["degraded"]], ["node-mutation-contract"])

    def test_json_syntax_check_skips_jsonc_configs_but_catches_invalid_json(self) -> None:
        """回归 JSONC 误报：tsconfig.*.json / jsconfig.*.json / .vscode/*.json / turbo.json 不应触发严格 JSON 报错，真坏 JSON 仍必拦。"""
        repo = _init_git_repo(self.root / "jsonc-repo", remote="git@git.example.com:fe/jsonc-repo.git")
        _commit_file(repo, "package.json", '{"name": "demo"}\n', "init")
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)

        _git(repo, "checkout", "-b", "feat-jsonc")
        _commit_file(
            repo,
            "apps/studio/tsconfig.app.json",
            "{\n  // TypeScript JSONC comment\n  \"compilerOptions\": { \"strict\": true, },\n}\n",
            "add tsconfig.app.json with comments",
        )
        _commit_file(
            repo,
            ".vscode/settings.json",
            "{\n  /* editor settings */\n  \"editor.tabSize\": 2,\n}\n",
            "add vscode settings",
        )
        _commit_file(
            repo,
            "turbo.json",
            "{\n  // turbo jsonc\n  \"tasks\": {},\n}\n",
            "add turbo jsonc",
        )
        _commit_file(
            repo,
            "jsconfig.base.json",
            "{\n  // jsconfig jsonc\n  \"compilerOptions\": {},\n}\n",
            "add jsconfig",
        )
        rep_ok = GATE.run_repo_gate(repo, "main", task="team-jsonc-1", state_root=self.state)
        self.assertEqual(rep_ok["exit_code"], VB.EXIT_OK, rep_ok)

        # Genuine broken regular JSON MUST still fail with EXIT_VIOLATION
        _commit_file(repo, "apps/studio/data.json", '{"broken": }\n', "add invalid json")
        rep_bad = GATE.run_repo_gate(repo, "main", task="team-jsonc-1", state_root=self.state)
        self.assertEqual(rep_bad["exit_code"], VB.EXIT_VIOLATION, rep_bad)
        self.assertTrue(any(c["id"] == "json-syntax-check" and not c["passed"] for c in rep_bad["commands"]))

    def test_probe_skips_guard_test_files_and_detects_build_tsc_typecheck(self) -> None:
        """scripts/guard/check*.test.* 不应被裸 node 探测为门禁；无独立 typecheck 脚本但 build 含 tsc 时补无产物类型检查。"""
        repo = _init_git_repo(self.root / "ts-app", remote="git@git.example.com:fe/ts-app.git")
        _commit_file(
            repo,
            "package.json",
            json.dumps({
                "name": "ts-app",
                "scripts": {
                    "lint": "eslint .",
                    "build": "tsc -b && vite build",
                },
                "devDependencies": {"typescript": "^5.8.0", "react": "^19.0.0"},
            }),
            "init pkg",
        )
        _commit_file(repo, "pnpm-lock.yaml", "lockfileVersion: '9.0'\n", "add lock")
        _commit_file(repo, "tsconfig.json", '{"files": [], "references": [{"path": "./tsconfig.app.json"}]}\n', "tsconfig")
        _commit_file(repo, "tsconfig.app.json", '{"compilerOptions": {"noEmit": true}}\n', "tsconfig app")
        _commit_file(repo, "scripts/guard/check-style.mjs", "console.log('ok')\n", "real guard")
        _commit_file(repo, "scripts/guard/check-style.test.mjs", "import { describe } from 'vitest'\n", "guard test")
        _commit_file(repo, "scripts/guard/check-style.spec.js", "import { it } from 'vitest'\n", "guard spec")

        probe = VB.probe_repository(repo)
        always_ids = [c["id"] for c in probe["always_candidates"]]
        always_cmds = {c["id"]: c["cmd"] for c in probe["always_candidates"]}
        self.assertIn("guard-check-style", always_ids)
        self.assertNotIn("guard-check-style-test", always_ids)
        self.assertNotIn("guard-check-style-spec", always_ids)
        self.assertEqual(always_cmds.get("node-typecheck"), "pnpm exec tsc --noEmit -p tsconfig.app.json")

        # 无 tsconfig.app.json 且 build 用 vue-tsc 时补 vue-tsc --noEmit
        vue_repo = _init_git_repo(self.root / "vue-app", remote="git@git.example.com:fe/vue-app.git")
        _commit_file(
            vue_repo,
            "package.json",
            json.dumps({"name": "vue-app", "scripts": {"build": "vue-tsc --noEmit && vite build"}}),
            "init vue",
        )
        _commit_file(vue_repo, "tsconfig.json", '{"compilerOptions": {"strict": true}}\n', "tsconfig")
        vue_cmds = {c["id"]: c["cmd"] for c in VB.probe_repository(vue_repo)["always_candidates"]}
        self.assertEqual(vue_cmds.get("node-typecheck"), "npx --no-install vue-tsc --noEmit")

    def test_brace_globs_expand_cleanly_and_refresh_prunes_broken_high_risk_domains(self) -> None:
        """含 `{a,b}` 花括号的验证沉淀路径必须按花括号展开，不得切碎为 `runtime}/**` 污染高危域。"""
        expanded = VB.split_and_expand_globs(
            "`apps/pkg/src/mod/{assets,engine/image,runtime}/**`, `apps/pkg/src/{a/f1,b/f2}.ts`"
        )
        self.assertEqual(
            expanded,
            [
                "apps/pkg/src/mod/assets/**",
                "apps/pkg/src/mod/engine/image/**",
                "apps/pkg/src/mod/runtime/**",
                "apps/pkg/src/a/f1.ts",
                "apps/pkg/src/b/f2.ts",
            ],
        )
        self.assertFalse(VB.is_valid_glob("runtime}/**"))
        self.assertFalse(VB.is_valid_glob("apps/pkg/src/{assets"))
        self.assertTrue(VB.is_valid_glob("apps/pkg/src/mod/runtime/**"))

        # 端到端验证 capture + evolve 不产生脏目录，且 bootstrap 刷新自动剔除历史脏高危域
        repo = _init_git_repo(self.root / "brace-repo", remote="git@git.example.com:fe/brace-repo.git")
        _commit_file(repo, "src/mod/assets/a.py", "x = 1\n", "init")
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
        bdir = VB.bases_root(self.state) / VB.repo_identity(repo)["slug"]

        for idx in (1, 2):
            task = f"fe-brace-{idx}"
            rev = repo / ".hwf/tmp" / task / "reviews/r1.md"
            rev.parent.mkdir(parents=True, exist_ok=True)
            rev.write_text(
                "验证沉淀：上传链路漏测 ｜ 补定向回归 ｜ `src/mod/{assets,runtime}/**`\n",
                encoding="utf-8",
            )
            EVOLVE.capture_learnings(repo, task=task, state_root=self.state)

        ev = EVOLVE.evolve_repository(repo, state_root=self.state)
        # 已下线自动晋升高危域，且捕获与展开均不产生破损花括号目录
        self.assertEqual(ev["promoted_domains"], [])
        self.assertFalse(any("{" in d or "}" in d for d in ev["promoted_domains"]))

        # 模拟历史已污染的 manifest.yaml，确认刷新时自动剔除破损花括号项并保留合法高危域
        m = VB.load_yaml(bdir / "manifest.yaml", default={})
        m["high_risk_domains"] = ["src/mod/**", "runtime}/**", "src/{broken/**"]
        VB.dump_yaml(bdir / "manifest.yaml", m)
        BOOT.bootstrap_repository(repo, state_root=self.state, force=True, skip_calibration=True)
        m2 = VB.load_yaml(bdir / "manifest.yaml", default={})
        self.assertIn("src/mod/**", m2["high_risk_domains"])
        self.assertNotIn("runtime}/**", m2["high_risk_domains"])
        self.assertNotIn("src/{broken/**", m2["high_risk_domains"])

    def test_summarize_all_bases_computes_sedimentation_funnel_catches_and_warnings(self) -> None:
        """verify-evolve 汇总看板应输出完整的验证沉淀转化漏斗、演进测试建功数、未校准门禁与健康告警。"""
        repo = _init_git_repo(self.root / "sed-repo", remote="git@git.example.com:team/sed-repo.git")
        _commit_file(repo, "app.py", "def run():\n    return 1\n", "init")
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
        bdir = VB.bases_root(self.state) / VB.repo_identity(repo)["slug"]

        # 注入 1 条未校准门禁 + 1 条自动绑定回归单测
        m = VB.load_yaml(bdir / "manifest.yaml", default={})
        m["always"] = [{"id": "py-check", "cmd": "python3 -V", "calibrated": "skipped"}]
        m["on_paths"] = [
            *m.get("on_paths", []),
            {
                "id": "evolved_test_demo_1",
                "cmd": "python3 -c 'print(1)'",
                "paths": ["app.py"],
                "source": "auto-evolved:demo-1",
            },
        ]
        VB.dump_yaml(bdir / "manifest.yaml", m)

        # 注入 1 条生效 0 命中规则 + 5 条待拍板候选（覆盖 3 类归因）
        VB.dump_yaml(bdir / "rules.yaml", {
            "schema_version": 1,
            "rules": [{
                "id": "evolved_demo_rule",
                "status": "enforced",
                "pattern": "BAD_CALL",
                "message": "禁 BAD_CALL",
                "stats": {"evals": 12, "hits": 0, "false_positives": 0},
            }],
            "pending_candidates": [
                {"learning_id": "l1", "kind": "manual_guard_candidate", "summary": "s1"},
                {"learning_id": "l2", "kind": "manual_guard_candidate", "summary": "s2"},
                {"learning_id": "l3", "kind": "manual_guard_candidate", "summary": "s3"},
                {"learning_id": "l4", "kind": "test_bind_failed", "summary": "s4"},
                {"learning_id": "l5", "kind": "rule_sandbox_rejected", "summary": "s5"},
            ],
        })

        # 注入 append-only learnings（含同一 learning_id 两次记录验证去重）
        (bdir / "learnings.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in (
                {"learning_id": "l1", "at": "2026-12-22T10:00:00+08:00", "task": "demo-1", "source": "review", "status": "pending"},
                {"learning_id": "l1", "at": "2026-12-22T10:05:00+08:00", "task": "demo-1", "source": "review", "status": "processed"},
                {"learning_id": "l2", "at": "2026-12-22T11:00:00+08:00", "task": "demo-2", "source": "debug_fix", "status": "processed"},
            )) + "\n",
            encoding="utf-8",
        )

        # 注入窗口内 telemetry（1 次演进回归单测建功拦住违规 + 1 次通过）
        (bdir / "telemetry.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in (
                {
                    "at": "2026-12-22T12:00:00+08:00", "event": "gate_run", "task": "demo-3",
                    "exit_code": 2, "status": "violation", "first_try": True,
                    "cmd_failures": ["evolved_test_demo_1"], "rule_hits": {},
                },
                {
                    "at": "2026-12-22T12:05:00+08:00", "event": "gate_run", "task": "demo-3",
                    "exit_code": 0, "status": "passed", "first_try": False,
                    "cmd_failures": [], "rule_hits": {},
                },
            )) + "\n",
            encoding="utf-8",
        )

        summary = EVOLVE.summarize_all_bases(state_root=self.state, known_repos={"team/sed-repo": str(repo)})
        sed = summary["sedimentation"]
        self.assertEqual(sed["learnings_total"], 2)  # l1 去重后剩 2 条
        self.assertEqual(sed["bound_evolved_tests_total"], 1)
        self.assertEqual(sed["enforced_evolved_rules_total"], 1)
        self.assertEqual(sed["pending_total"], 5)
        self.assertEqual(sed["pending_by_kind"]["manual_guard_candidate"], 3)
        self.assertAlmostEqual(sed["automation_conversion_rate"], round(2 / 7, 3), places=3)
        self.assertEqual(sed["gate_blocks_in_window"], 1)
        self.assertEqual(sed["evolved_test_catches_in_window"], 1)
        self.assertEqual(sed["zero_hit_enforced_rules"], 1)
        self.assertEqual(sed["uncalibrated_repos"], ["git.example.com/team/sed-repo"])
        self.assertTrue(any("未实跑校准" in w for w in sed["warnings"]))
        self.assertTrue(any("自动化转化率偏低" in w for w in sed["warnings"]))
        self.assertTrue(any("全部 0 命中" in w for w in sed["warnings"]))

    def test_gate_receipt_rejects_ancestor_after_new_commit_but_accepts_same_tree_and_fixes_env_error_classifier(self) -> None:
        """回归保护缺口：旧祖先提交凭证不得放行新代码提交（仅认精确 head_sha 或同 tree_sha）；测试断言日志含 ENOENT 不误判 env_error。"""
        # 1) Vitest/pytest 真实失败日志中包含被测逻辑模拟的 ENOENT / Cannot find module -> 绝不误判为 env_error
        vitest_fail = (
            "FAIL tests/canvas-v2/assetResolver.test.ts > falls back when file missing\n"
            "AssertionError: expected ENOENT: no such file or directory to be caught\n"
            "Tests  1 failed | 12 passed (13)\n"
        )
        self.assertFalse(VB.is_environment_error(1, vitest_fail))
        self.assertTrue(VB.is_environment_error(127, "zsh: command not found: vitest"))
        self.assertTrue(VB.is_environment_error(1, "spawnSync /tmp/pnpm ENOEXEC"))

        # 2) has_valid_gate_receipt 不再接受祖先提交凭证，但接受相同 tree_sha（如 amend 提交信息或无内容变基）
        repo = _init_git_repo(self.root / "receipt-strict", remote="git@git.example.com:team/receipt-strict.git")
        _commit_file(repo, "app.py", "def ok():\n    return 1\n", "init")
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
        _git(repo, "checkout", "-b", "feat-r")
        sha1 = _commit_file(repo, "app.py", "def ok():\n    return 2\n", "feat: step 1")
        rep1 = GATE.run_repo_gate(repo, "main", task="team-rc-1", state_root=self.state)
        self.assertEqual(rep1["exit_code"], VB.EXIT_OK)

        # 仅改 commit message（相同 tree_sha，新 head_sha）-> 同树凭证有效
        _git(repo, "commit", "--amend", "-m", "feat: step 1 reword")
        sha1_reword = _git(repo, "rev-parse", "HEAD")
        self.assertNotEqual(sha1, sha1_reword)
        ok_tree, _ = VB.has_valid_gate_receipt(repo, [sha1_reword], state_root=self.state)
        self.assertTrue(ok_tree)

        # 在已过审提交后追加新代码提交 -> 旧祖先凭证不得放行新提交！
        sha2 = _commit_file(repo, "app.py", "def ok():\n    return 3\n", "feat: unverified step 2")
        ok_anc, missing = VB.has_valid_gate_receipt(repo, [sha2], state_root=self.state)
        self.assertFalse(ok_anc)
        self.assertIn(sha2[:12], missing)

    def test_hidden_dotdir_paths_preserved_in_repo_gate_receipt_and_release_check(self) -> None:
        """回归保护：.ai/、.github/ 等隐藏目录路径不被剥离前导点，且 ../ 不绕过越界校验。"""
        # 1) norm_relpath 边界：去 ./ 与 /，保留隐藏目录点与 .. 段
        cases = {
            ".ai/project-rules.md": ".ai/project-rules.md",
            "./.ai/project-rules.md": ".ai/project-rules.md",
            "././.ai/project-rules.md": ".ai/project-rules.md",
            "/.ai/project-rules.md": ".ai/project-rules.md",
            "/./.github/workflows/ci.yml": ".github/workflows/ci.yml",
            r".\.ai\project-rules.md": ".ai/project-rules.md",
            ".gitignore": ".gitignore",
            "../escape.txt": "../escape.txt",
            "AGENTS.md": "AGENTS.md",
            ".": "",
            "./": "",
            "/": "",
            "": "",
        }
        for raw, expected in cases.items():
            self.assertEqual(norm_relpath(raw), expected, raw)
            self.assertEqual(VB._norm_path(raw), expected, raw)

        # 2) 端到端重现：仅改 AGENTS.md 与 .ai/project-rules.md 时，repo-gate 凭证与 release-check 全链路一致
        origin = self.root / "dotdir-origin.git"
        repo = self.root / "dotdir-repo"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        _git(repo, "checkout", "-b", "main")
        _commit_file(repo, "AGENTS.md", "# Rules\n", "init agents")
        _commit_file(repo, ".ai/project-rules.md", "# Old rule\n", "init dotdir rules")
        _commit_file(repo, "escape.txt", "trap\n", "init trap")
        _git(repo, "push", "-u", "origin", "main")
        _git(repo, "push", "origin", "main:release-6")

        _git(repo, "checkout", "-b", "feat-6", "origin/release-6")
        _commit_file(repo, "AGENTS.md", "# Rules v2\n", "update agents")
        fix_sha = _commit_file(repo, ".ai/project-rules.md", "# Updated rule\n", "update dotdir rules")
        _git(repo, "branch", "-f", "release-6", fix_sha)

        tdir = repo / ".hwf/tmp/repo-6"
        tdir.mkdir(parents=True)
        (tdir / "STATE.md").write_text("- 流程模式：极简模式\n- 当前阶段：待上线\n", encoding="utf-8")

        with patch.dict(os.environ, {"HWF_STATE_DIR": str(self.state)}):
            BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)
            rep = GATE.run_repo_gate(repo, "origin/main", task="repo-6", state_root=self.state)
            self.assertEqual(rep["exit_code"], VB.EXIT_OK, rep)
            self.assertIn(".ai/project-rules.md", rep["changed_files"])
            self.assertNotIn("ai/project-rules.md", rep["changed_files"])

            rel_ok = TR.release_check(str(repo), "release-6", "origin/main", [fix_sha], fetch=False, task="repo-6")
            self.assertEqual(rel_ok["problems"], [])

            # 调用方传入 ./ 前缀时同样匹配
            ok_req, missing = VB.has_valid_gate_receipt(
                repo,
                [fix_sha],
                task_dir=tdir,
                state_root=self.state,
                base_ref="origin/main",
                required_files=["./.ai/project-rules.md", "AGENTS.md"],
            )
            self.assertTrue(ok_req, missing)

            # {changed_files} 渲染能找到真实隐藏文件，不被错误过滤
            rendered = GATE._render_cmd(
                "echo {changed_files}",
                repo=repo,
                base="origin/main",
                head_sha=fix_sha,
                changed_files=rep["changed_files"],
            )
            self.assertIsNotNone(rendered)
            self.assertIn(".ai/project-rules.md", rendered or "")

        # 3) verify-evolve 路径辅助保留隐藏目录且拦截 ../ 与绝对路径（即使仓内存在同名 escape.txt）
        self.assertEqual(EVOLVE._dir_prefix(".github/workflows/ci.yml"), ".github/workflows")
        self.assertEqual(EVOLVE._sample_path_for_glob(".ai/**"), ".ai/__sample__.ts")
        verified = EVOLVE._verify_evidence_files(
            repo,
            [".ai/project-rules.md", "./.ai/project-rules.md", "../escape.txt", "/etc/passwd"],
        )
        self.assertEqual(verified, [".ai/project-rules.md"])

    def test_build_command_env_prefers_repo_node_version_and_injects_python_src(self) -> None:
        """#1 build_command_env 优先读取 .nvmrc/.node-version 前置 nvm bin，并为 Python src/ 仓前置 PYTHONPATH。"""
        fake_home = self.root / "home-node-pin"
        for ver in ("v18.19.0", "v22.14.0", "v24.11.0"):
            nb = fake_home / ".nvm/versions/node" / ver / "bin/node"
            nb.parent.mkdir(parents=True, exist_ok=True)
            nb.write_text("#!/bin/sh\n", encoding="utf-8")
        (fake_home / ".nvm/alias/default").parent.mkdir(parents=True, exist_ok=True)
        (fake_home / ".nvm/alias/default").write_text("18\n", encoding="utf-8")

        repo = _init_git_repo(self.root / "pin-repo", remote="git@git.example.com:fe/pin-repo.git")
        _commit_file(repo, ".nvmrc", "v22.14\n", "pin node 22")
        pnpm_bin = repo / ".pnpm-cli/pnpm"
        pnpm_bin.parent.mkdir(parents=True, exist_ok=True)
        pnpm_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        old_bin = str(fake_home / ".nvm/versions/node/v18.19.0/bin")
        pin_bin = str(fake_home / ".nvm/versions/node/v22.14.0/bin")

        env = VB.build_command_env(repo, base_env={"PATH": f"{old_bin}:/usr/bin"}, home=fake_home)
        parts = env["PATH"].split(os.pathsep)
        self.assertEqual(parts[0], str((repo / ".pnpm-cli").resolve()))
        self.assertEqual(parts[1], pin_bin)
        self.assertLess(parts.index(pin_bin), parts.index(old_bin))
        self.assertNotIn("PYTHONPATH", env)

        # .node-version 回退（无 .nvmrc）且 worktree 继承主仓配置
        py_repo = _init_git_repo(self.root / "py-src-repo", remote="git@git.example.com:be/py-src-repo.git")
        _commit_file(py_repo, ".node-version", "24\n", "node ver")
        _commit_file(py_repo, "pyproject.toml", "[project]\nname = 'demo'\n", "pyproject")
        _commit_file(py_repo, "src/demo/__init__.py", "", "src init")
        src_str = str((py_repo / "src").resolve())
        env_py = VB.build_command_env(
            py_repo,
            base_env={"PATH": f"{old_bin}:/usr/bin", "PYTHONPATH": f"/opt/pylib:{src_str}"},
            home=fake_home,
        )
        self.assertEqual(env_py["PATH"].split(os.pathsep)[0], str(fake_home / ".nvm/versions/node/v24.11.0/bin"))
        self.assertEqual(env_py["PYTHONPATH"].split(os.pathsep), [src_str, "/opt/pylib"])

        # 纯前端 src/ 不注入 PYTHONPATH
        js_repo = _init_git_repo(self.root / "js-src-repo", remote="git@git.example.com:fe/js-src-repo.git")
        _commit_file(js_repo, "package.json", "{}\n", "pkg")
        _commit_file(js_repo, "src/index.ts", "export const x = 1;\n", "ts")
        env_js = VB.build_command_env(js_repo, base_env={"PATH": "/usr/bin"}, home=fake_home)
        self.assertNotIn("PYTHONPATH", env_js)

    def test_is_environment_error_prefers_test_failure_and_multiline_issue_line(self) -> None:
        """#3 单测已产生真实断言/FAIL 输出时，即使日志含模拟 command not found 也不误判为 env_error。"""
        mixed_fail = (
            "RUN v3.0.0\n"
            "FAIL tests/infra/infra-health.test.mjs > handles missing binary\n"
            "AssertionError: expected 'zsh: command not found: foo' to contain 'missing'\n"
            "Test Files  1 failed (1)\n"
        )
        self.assertFalse(VB.is_environment_error(1, mixed_fail))

        multiline_issue = (
            "starting check...\n"
            "src/app.py:42:1: command not found literal in message\n"
            "done\n"
        )
        self.assertIsNotNone(VB._ISSUE_LINE_RE.search(multiline_issue))
        self.assertFalse(VB.is_environment_error(1, multiline_issue))

        self.assertTrue(VB.is_environment_error(127, "zsh: command not found: vitest"))
        self.assertTrue(VB.is_environment_error(126, "Permission denied"))
        self.assertTrue(VB.is_environment_error(1, "zsh: command not found: pnpm"))

        # r1 #2: 真实 Node 缺模块输出末尾带 `Node.js v24.14.1` 版本号，不得被误判为源码报错行或录入棘轮基线
        real_node_err = (
            "node:internal/modules/cjs/loader:1459\n"
            "  throw err;\n"
            "  ^\n\n"
            "Error: Cannot find module '/tmp/nonexistent-script.js'\n"
            "    at Module._resolveFilename (node:internal/modules/cjs/loader:1456:15)\n"
            "    at node:internal/main/run_main_module:33:47 {\n"
            "  code: 'MODULE_NOT_FOUND',\n"
            "  requireStack: []\n"
            "}\n\n"
            "Node.js v24.14.1\n"
        )
        self.assertIsNone(VB._ISSUE_LINE_RE.search(real_node_err))
        self.assertIsNone(VB._ISSUE_LINE_RE.search("package.json not found\n"))
        self.assertIsNone(VB._ISSUE_LINE_RE.search("v24.14.1: failed\n"))
        self.assertIsNotNone(VB._ISSUE_LINE_RE.search("src/app.ts(12,5): error TS2322: bad type\n"))
        self.assertTrue(VB.is_environment_error(1, real_node_err))

        repo = _init_git_repo(self.root / "node-env-repo", remote="git@git.example.com:fe/node-env.git")
        _commit_file(repo, "package.json", "{}\n", "init")
        bucket, entry, b_rec, env_failed, _ = BOOT._calibrate_candidate(
            repo,
            {"id": "node-check", "cmd": "node scripts/check.js", "timeout_s": 30},
            is_always=True,
            run_fn=lambda cmd, cwd, to: (1, real_node_err, 0.2, False),
        )
        self.assertEqual(bucket, "degraded")
        self.assertTrue(env_failed)
        self.assertIsNone(b_rec)
        self.assertNotEqual(entry.get("calibrated"), "ratchet")

    def test_repo_gate_honors_paths_on_stale_always_gate(self) -> None:
        """旧 manifest 若在 always 桶里残留显式 paths，repo-gate 仍按路径限制筛选。"""
        repo = _init_git_repo(self.root / "stale-always-paths", remote="git@git.example.com:team/stale-ap.git")
        _commit_file(repo, "README.md", "# hi\n", "init")
        _commit_file(repo, "src/main.py", "print(1)\n", "src")
        bdir = VB.base_dir_for(repo, state_root=self.state)
        bdir.mkdir(parents=True, exist_ok=True)
        VB.dump_yaml(bdir / "manifest.yaml", {
            "schema_version": 1,
            "repo_id": "git.example.com/team/stale-ap",
            "slug": bdir.name,
            "always": [
                {"id": "go-build", "cmd": "go build ./...", "paths": ["src/**"], "timeout_s": 60, "source": "auto-probe"},
            ],
            "on_paths": [],
        })
        VB.dump_yaml(bdir / "rules.yaml", {"schema_version": 1, "rules": []})
        _git(repo, "checkout", "-b", "feat/docs")
        _commit_file(repo, "README.md", "# updated\n", "docs")
        rep_docs = GATE.run_repo_gate(repo, "main", state_root=self.state, run_fn=lambda cmd, cwd, to: (0, "ok", 0.1, False))
        self.assertNotIn("go-build", [c["id"] for c in rep_docs["commands"]])


if __name__ == "__main__":
    unittest.main()
