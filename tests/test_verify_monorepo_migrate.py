"""Monorepo 子包自动探测与验证基座跨仓迁移（verify-evolve.py migrate）单元测试。"""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core.io import load_script, read_jsonl

VB = load_script("verify_base.py", module_name="test_mono_vb")
BOOT = load_script("verify-bootstrap.py", module_name="test_mono_boot")
GATE = load_script("repo-gate.py", module_name="test_mono_gate")
EVOLVE = load_script("verify-evolve.py", module_name="test_mono_evolve")
SYNC = load_script("verify-sync.py", module_name="test_mono_sync")


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _init_git_repo(root: Path, *, remote: str) -> Path:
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


class TestMonorepoProbeAndMigrate(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="hwf-mono-")
        self.root = Path(self.td.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def tearDown(self) -> None:
        self.td.cleanup()

    def _build_turbo_monorepo(self, name: str = "mono", *, include_studio: bool = True) -> Path:
        repo = _init_git_repo(self.root / name, remote="git@git.example.com:fe/demo-monorepo.git")
        _commit_file(
            repo,
            "pnpm-workspace.yaml",
            "packages:\n  - 'apps/*'\n  - 'packages/*'\n  - 'examples/*'\n  - '!packages/ignored'\n",
            "add workspace",
        )
        _commit_file(repo, "pnpm-lock.yaml", "lockfileVersion: 9\n", "add lockfile")
        _commit_file(
            repo,
            "package.json",
            json.dumps({
                "private": True,
                "scripts": {
                    "lint": "turbo run lint",
                    "typecheck": "turbo run typecheck",
                    "test": "vitest run",
                    "i18n:check": "node scripts/check-i18n.mjs",
                },
            }),
            "add root pkg",
        )
        # Ordinary shared package covered by root turbo + vitest -> should not create duplicate gates
        _commit_file(
            repo,
            "packages/utils/package.json",
            json.dumps({
                "name": "@mono/utils",
                "devDependencies": {"typescript": "5.6.0"},
                "scripts": {"lint": "eslint src", "typecheck": "tsc --noEmit", "test": "vitest run"},
            }),
            "add utils",
        )
        # Ignored / examples packages -> must be excluded
        _commit_file(
            repo,
            "packages/ignored/package.json",
            json.dumps({"name": "@mono/ignored", "scripts": {"lint:oxlint": "oxlint"}}),
            "add ignored",
        )
        _commit_file(
            repo,
            "examples/demo/package.json",
            json.dumps({"name": "@mono/demo", "scripts": {"lint:oxlint": "oxlint"}}),
            "add example",
        )
        # Non-code dirs containing high-risk tokens must NOT pollute high_risk_domains
        _commit_file(repo, "openspec/changes/auth-rfc/spec.md", "# spec\n", "add openspec")
        _commit_file(repo, "apps/website/assets/images/subscribe/banner.txt", "img\n", "add asset")
        _commit_file(
            repo,
            "apps/website/package.json",
            json.dumps({
                "name": "@mono/website",
                "dependencies": {"nuxt": "3.14.0"},
                "scripts": {"lint": "eslint .", "typecheck": "nuxt typecheck"},
            }),
            "add website",
        )
        _commit_file(repo, "apps/website/services/auth/session.ts", "export const ok = true;\n", "add website auth")

        if include_studio:
            _commit_file(
                repo,
                "apps/studio/package.json",
                json.dumps({
                    "name": "@mono/studio",
                    "dependencies": {"vue": "3.5.0"},
                    "devDependencies": {"typescript": "5.6.0"},
                    "scripts": {
                        "lint:oxlint": "oxlint",
                        "check:guard": "node scripts/guard/check-guard.mjs",
                        "type-check": "vue-tsc --noEmit",
                        "audit:design-ai": "node scripts/audit-design.mjs",
                        "sync:design-tokens": "node scripts/sync-tokens.mjs",
                        "check:mutation-contract": "node scripts/check-mutation.mjs",
                        "test:invariants": "vitest run tests/invariants",
                        "test:pbt": "vitest run tests/pbt",
                        "test:vitest": "vitest run",
                    },
                }),
                "add studio pkg",
            )
            _commit_file(repo, "apps/studio/scripts/guard/check-guard.mjs", "process.exit(0);\n", "wrapped guard")
            _commit_file(repo, "apps/studio/scripts/guard/check-extra.mjs", "process.exit(0);\n", "standalone guard")
            _commit_file(repo, "apps/studio/electron/main/index.ts", "export const main = 1;\n", "add electron main")
            _commit_file(repo, "apps/studio/src/canvas-v2/node.ts", "export const node = 1;\n", "add canvas-v2")
            _commit_file(repo, "apps/studio/src/composables/agent-core/loop.ts", "export const loop = 1;\n", "add agent-core")
        return repo

    def test_monorepo_subpackage_probing_dedup_and_high_risk_domains(self) -> None:
        """Monorepo 探测跳过已被根 turbo/test 覆盖的通用脚本，精准探测子包独有门禁与深层高危域。"""
        repo = self._build_turbo_monorepo()
        probe = VB.probe_repository(repo)

        self.assertIn("node", probe["detected_stacks"])
        self.assertIn("typescript", probe["detected_stacks"])
        self.assertIn("vue", probe["detected_stacks"])

        always_ids = {g["id"] for g in probe["always_candidates"]}
        self.assertEqual(always_ids, {"node-lint", "node-typecheck"})

        on_paths = {g["id"]: g for g in probe["on_paths_candidates"]}
        # Root path-scoped checks
        self.assertIn("node-i18n-check", on_paths)
        self.assertIn("apps/**", on_paths["node-test"]["paths"])

        # packages/utils, packages/ignored, examples/demo should NOT produce duplicate/excluded gates
        for gid in on_paths:
            self.assertFalse(gid.startswith("pkg-packages-utils-"), gid)
            self.assertFalse(gid.startswith("pkg-packages-ignored-"), gid)
            self.assertFalse(gid.startswith("pkg-examples-"), gid)

        # apps/studio distinct gates must be probed into on_paths with pnpm --dir apps/studio & scoped paths
        expected_studio_gates = {
            "pkg-apps-studio-oxlint": "pnpm --dir apps/studio run lint:oxlint",
            "pkg-apps-studio-repo-guard": "pnpm --dir apps/studio run check:guard",
            "pkg-apps-studio-type-check": "pnpm --dir apps/studio run type-check",
            "pkg-apps-studio-design-audit": "pnpm --dir apps/studio run audit:design-ai --base {base}",
            "pkg-apps-studio-design-tokens": "pnpm --dir apps/studio run sync:design-tokens --check",
            "pkg-apps-studio-mutation-contract": "pnpm --dir apps/studio run check:mutation-contract",
            "pkg-apps-studio-invariants": "pnpm --dir apps/studio run test:invariants",
            "pkg-apps-studio-pbt": "pnpm --dir apps/studio run test:pbt",
            "pkg-apps-studio-test-vitest": "pnpm --dir apps/studio run test:vitest",
            "pkg-apps-studio-guard-check-extra": "cd apps/studio && node scripts/guard/check-extra.mjs",
        }
        for gid, expected_cmd in expected_studio_gates.items():
            self.assertIn(gid, on_paths, f"missing {gid}, got {sorted(on_paths)}")
            self.assertEqual(on_paths[gid]["cmd"], expected_cmd)
            self.assertTrue(
                all(p.startswith("apps/studio/") for p in on_paths[gid]["paths"]),
                f"unscoped paths on {gid}: {on_paths[gid]['paths']}",
            )
        # check-guard.mjs is already referenced by package.json -> must not be duplicated
        self.assertNotIn("pkg-apps-studio-guard-check-guard", on_paths)

        # High-risk domains detect subpackage internals and ignore openspec/assets
        hr = set(probe["high_risk_domains"])
        self.assertIn("apps/website/services/auth/**", hr)
        self.assertIn("apps/studio/electron/main/**", hr)
        self.assertIn("apps/studio/src/canvas-v2/**", hr)
        self.assertIn("apps/studio/src/composables/agent-core/**", hr)
        self.assertFalse(any("openspec" in d or "/assets/" in d for d in hr), hr)

    def test_pure_root_npm_workspaces_probing(self) -> None:
        """纯 workspace 根（无 root turbo/lint/test）通过 package.json workspaces 探测各子包门禁。"""
        repo = _init_git_repo(self.root / "npm-ws", remote="git@git.example.com:fe/npm-ws.git")
        _commit_file(
            repo,
            "package.json",
            json.dumps({
                "private": True,
                "packageManager": "npm@10.8.0",
                "workspaces": {"packages": ["apps/*"]},
            }),
            "root pkg",
        )
        _commit_file(
            repo,
            "apps/web/package.json",
            json.dumps({
                "name": "web",
                "dependencies": {"react": "19.0.0"},
                "scripts": {"lint": "eslint .", "typecheck": "tsc --noEmit", "test": "vitest run"},
            }),
            "web pkg",
        )
        probe = VB.probe_repository(repo)
        self.assertIn("react", probe["detected_stacks"])
        self.assertEqual(probe["always_candidates"], [])
        on_paths = {g["id"]: g for g in probe["on_paths_candidates"]}
        self.assertEqual(on_paths["pkg-apps-web-lint"]["cmd"], "npm --prefix apps/web run lint")
        self.assertEqual(on_paths["pkg-apps-web-typecheck"]["cmd"], "npm --prefix apps/web run typecheck")
        self.assertEqual(on_paths["pkg-apps-web-test"]["cmd"], "npm --prefix apps/web run test")
        self.assertEqual(on_paths["pkg-apps-web-lint"]["paths"], ["apps/web/**"])

    def test_repo_gate_path_isolation_and_incremental_refresh(self) -> None:
        """修改 apps/website 不触发 apps/studio 门禁；后续合入 apps/studio 自动刷新并保留演进门禁。"""
        repo = self._build_turbo_monorepo(name="mono-gate", include_studio=True)
        BOOT.bootstrap_repository(repo, state_root=self.state, skip_calibration=True)

        executed_website: list[str] = []

        def fake_run(log: list[str]):
            def _fn(cmd: str, cwd: Path, timeout_s: float):
                log.append(cmd)
                return 0, "ok", 5.0, False
            return _fn

        _git(repo, "checkout", "-b", "feat-website")
        _commit_file(repo, "apps/website/index.ts", "export const site = 2;\n", "edit website")
        rep_w = GATE.run_repo_gate(repo, "main", task="team-w-1", state_root=self.state, run_fn=fake_run(executed_website))
        self.assertEqual(rep_w["exit_code"], VB.EXIT_OK, rep_w)
        self.assertFalse(any("apps/studio" in c for c in executed_website), executed_website)

        executed_studio: list[str] = []
        _git(repo, "checkout", "main")
        _git(repo, "checkout", "-b", "feat-studio")
        _commit_file(repo, "apps/studio/src/canvas-v2/node.ts", "export const node = 2;\n", "edit studio canvas")
        rep_s = GATE.run_repo_gate(repo, "main", task="team-s-1", state_root=self.state, run_fn=fake_run(executed_studio))
        self.assertEqual(rep_s["exit_code"], VB.EXIT_OK, rep_s)
        self.assertTrue(any("pnpm --dir apps/studio run lint:oxlint" in c for c in executed_studio), executed_studio)
        self.assertTrue(any("pnpm --dir apps/studio run check:mutation-contract" in c for c in executed_studio), executed_studio)
        self.assertIn("apps/studio/src/canvas-v2/**", rep_s["high_risk_touched"])

    def test_migrate_base_rewrites_isolates_idempotent_rollback_and_preserves_on_refresh(self) -> None:
        """verify-evolve.py migrate 精准改写路径/命令、自动隔离规则作用域、幂等防重复、支持回滚并在后续刷新时保留。"""
        # 1. Build legacy web-v1 repo & rich verify-base
        src_repo = _init_git_repo(self.root / "web-v1", remote="git@git.example.com:fe/web-v1.git")
        _commit_file(
            src_repo,
            "package.json",
            json.dumps({"scripts": {"lint:oxlint": "oxlint", "test:vitest": "vitest run"}}),
            "init web-v1",
        )
        _commit_file(src_repo, "src/canvas-v2/engine.ts", "export const e = 1;\n", "add engine")
        BOOT.bootstrap_repository(src_repo, state_root=self.state, skip_calibration=True)
        src_bdir = VB.base_dir_for(src_repo, state_root=self.state)

        src_manifest = VB.load_yaml(src_bdir / "manifest.yaml")
        src_manifest["always"].append({
            "id": "evolved_always_check",
            "cmd": "npm run check:custom",
            "timeout_s": 60,
            "source": "auto-evolved:task-1",
            "fix_hint": "修自定义检查",
            "calibrated": "clean",
        })
        src_manifest["on_paths"].append({
            "id": "evolved_vitest_758",
            "paths": ["src/components/**", "src/canvas-v2/**"],
            "cmd": "pnpm test:vitest tests/canvas/engine.test.ts",
            "timeout_s": 90,
            "source": "auto-evolved:task-758",
            "fix_hint": "修单测",
            "ratchet": True,
        })
        src_manifest["on_paths"].append({
            "id": "evolved_raw_py",
            "paths": ["scripts/**"],
            "cmd": "python3 scripts/check_tokens.py",
            "timeout_s": 60,
            "source": "auto-evolved:task-759",
        })
        VB.dump_yaml(src_bdir / "manifest.yaml", src_manifest)

        # Populate rules.yaml with 1 global enforced rule (empty globs!), 1 scoped rule, 1 retired rule, 1 pending
        VB.dump_yaml(
            src_bdir / "rules.yaml",
            {
                "schema_version": 1,
                "rules": [
                    {
                        "id": "no_legacy_helper_import",
                        "scope": "prod_code",
                        "globs": [],
                        "exclude_globs": ["src/vendor/**"],
                        "added_only": True,
                        "pattern": r"FORBIDDEN_STUDIO_API",
                        "message": "禁止调用已废弃的 studio API",
                        "fix_hint": "改用新接口",
                        "severity": "error",
                        "status": "enforced",
                        "stats": {"evals": 12, "hits": 3, "false_positives": 0},
                    },
                    {
                        "id": "scoped_canvas_rule",
                        "scope": "prod_code",
                        "globs": ["src/canvas-v2/**"],
                        "added_only": True,
                        "pattern": r"MUTATE_DIRECTLY",
                        "message": "禁止直接修改画布状态",
                        "severity": "error",
                        "status": "enforced",
                    },
                    {
                        "id": "old_retired_rule",
                        "scope": "prod_code",
                        "globs": ["src/**"],
                        "pattern": r"OLD_STUFF",
                        "message": "已退役规则",
                        "severity": "error",
                        "status": "retired",
                    },
                ],
                "pending_candidates": [
                    {
                        "learning_id": "lrn-pend-1",
                        "kind": "manual_guard_candidate",
                        "summary": "暗黑模式 CSS 变量必须成对声明",
                        "globs": ["src/styles/**"],
                        "test_cmd": "pnpm test:vitest tests/styles/tokens.test.ts",
                    },
                ],
            },
        )
        # Legacy baselines.json (must NOT be copied!)
        (src_bdir / "baselines.json").write_text(
            json.dumps({"schema_version": 1, "commands": {"node-oxlint": {"issue_count": 9, "mode": "ratchet"}}}),
            encoding="utf-8",
        )
        (src_bdir / "learnings.jsonl").write_text(
            json.dumps({
                "learning_id": "lrn-1",
                "repo_id": "git.example.com/fe/web-v1",
                "source": "debug_fix",
                "summary": "画布节点崩溃修复",
                "prod_dirs": ["src/canvas-v2"],
                "globs": ["src/canvas-v2/**"],
                "test_cmd": "pnpm test:vitest tests/canvas/crash.test.ts",
                "status": "processed",
            }) + "\n",
            encoding="utf-8",
        )

        # 2. Target monorepo (initially WITHOUT apps/studio yet, simulating pre-merge migration)
        dst_repo = self._build_turbo_monorepo(name="demo-monorepo", include_studio=False)
        BOOT.bootstrap_repository(dst_repo, state_root=self.state, skip_calibration=True)
        dst_bdir = VB.base_dir_for(dst_repo, state_root=self.state)

        # 3. Dry-run must NOT mutate target base
        dry = EVOLVE.migrate_base("web-v1", dst_repo, prefix="./apps/studio/", state_root=self.state, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["changed"])
        self.assertEqual(len(dry["migrated_gates"]), 3)
        self.assertEqual(len(dry["migrated_rules"]), 2)
        self.assertEqual(dry["skipped_retired_rules"], 1)
        self.assertEqual(dry["migrated_learnings_count"], 1)
        self.assertEqual(VB.load_yaml(dst_bdir / "rules.yaml").get("rules"), [])

        # 4. Real migrate via short suffix 'web-v1' -> dst_repo
        res = EVOLVE.migrate_base("web-v1", dst_repo, prefix="apps/studio", state_root=self.state)
        self.assertTrue(res["ok"])
        self.assertFalse(res["dry_run"])
        self.assertTrue(res["changed"])
        self.assertEqual(len(res["migrated_gates"]), 3)
        self.assertEqual(len(res["migrated_rules"]), 2)

        dst_m = VB.load_yaml(dst_bdir / "manifest.yaml")
        dst_on_paths = {g["id"]: g for g in dst_m["on_paths"]}
        # auto-probe from web-v1 must NOT be copied
        self.assertNotIn("node-oxlint", dst_on_paths)
        self.assertNotIn("node-oxlint", {g["id"] for g in dst_m["always"]})
        # evolved always gate became on_paths scoped to apps/studio/**
        self.assertNotIn("evolved_always_check", {g["id"] for g in dst_m["always"]})
        self.assertEqual(dst_on_paths["evolved_always_check"]["cmd"], "npm --prefix apps/studio run check:custom")
        self.assertEqual(dst_on_paths["evolved_always_check"]["paths"], ["apps/studio/**"])
        self.assertNotIn("calibrated", dst_on_paths["evolved_always_check"])
        # evolved pnpm & python gates rewritten cleanly
        self.assertEqual(
            dst_on_paths["evolved_vitest_758"]["cmd"],
            "pnpm --dir apps/studio test:vitest tests/canvas/engine.test.ts",
        )
        self.assertEqual(
            dst_on_paths["evolved_vitest_758"]["paths"],
            ["apps/studio/src/components/**", "apps/studio/src/canvas-v2/**"],
        )
        self.assertNotIn("ratchet", dst_on_paths["evolved_vitest_758"])
        self.assertEqual(dst_on_paths["evolved_raw_py"]["cmd"], "cd apps/studio && python3 scripts/check_tokens.py")
        self.assertEqual(dst_on_paths["evolved_raw_py"]["paths"], ["apps/studio/scripts/**"])
        # high_risk_domains prefixed
        self.assertIn("apps/studio/src/canvas-v2/**", dst_m["high_risk_domains"])
        # baselines.json NOT copied
        dst_bjson = json.loads((dst_bdir / "baselines.json").read_text(encoding="utf-8"))
        self.assertNotIn("node-oxlint", dst_bjson.get("commands", {}))

        # Rules scoped cleanly & retired skipped
        dst_r = VB.load_yaml(dst_bdir / "rules.yaml")
        rules_by_id = {r["id"]: r for r in dst_r["rules"]}
        self.assertEqual(set(rules_by_id), {"no_legacy_helper_import", "scoped_canvas_rule"})
        # Rule with originally empty globs MUST be scoped to apps/studio/** so sibling apps aren't hit!
        self.assertEqual(rules_by_id["no_legacy_helper_import"]["globs"], ["apps/studio/**"])
        self.assertEqual(rules_by_id["no_legacy_helper_import"]["exclude_globs"], ["apps/studio/src/vendor/**"])
        self.assertEqual(rules_by_id["scoped_canvas_rule"]["globs"], ["apps/studio/src/canvas-v2/**"])
        self.assertEqual(dst_r["pending_candidates"][0]["globs"], ["apps/studio/src/styles/**"])
        self.assertEqual(
            dst_r["pending_candidates"][0]["test_cmd"],
            "pnpm --dir apps/studio test:vitest tests/styles/tokens.test.ts",
        )

        # Learnings rewritten
        dst_lrns = read_jsonl(dst_bdir / "learnings.jsonl")
        self.assertEqual(len(dst_lrns), 1)
        self.assertEqual(dst_lrns[0]["prod_dirs"], ["apps/studio/src/canvas-v2"])
        self.assertEqual(dst_lrns[0]["globs"], ["apps/studio/src/canvas-v2/**"])
        self.assertEqual(dst_lrns[0]["test_cmd"], "pnpm --dir apps/studio test:vitest tests/canvas/crash.test.ts")
        self.assertEqual(dst_lrns[0]["migrated_from"], "git.example.com/fe/web-v1")

        # 5. Idempotent re-run: zero duplicates & no double-prefixing!
        res2 = EVOLVE.migrate_base("web-v1", dst_repo, prefix="apps/studio", state_root=self.state)
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["changed"])
        self.assertEqual(res2["migrated_gates"], [])
        self.assertEqual(res2["migrated_rules"], [])
        self.assertEqual(res2["migrated_learnings_count"], 0)

        # 6. Verify migrated rule enforces on apps/studio/** and does NOT hit apps/website/**
        _git(dst_repo, "checkout", "-b", "feat-rule-scope")
        _commit_file(dst_repo, "apps/website/use.ts", "export const x = FORBIDDEN_STUDIO_API();\n", "website untouched by studio rule")
        rep_w = GATE.run_repo_gate(
            dst_repo, "main", task="team-m-1", state_root=self.state,
            run_fn=lambda cmd, cwd, t: (0, "ok", 5.0, False),
        )
        self.assertEqual(rep_w["exit_code"], VB.EXIT_OK, rep_w)

        _commit_file(dst_repo, "apps/studio/src/bad.ts", "export const y = FORBIDDEN_STUDIO_API();\n", "studio hits rule")
        rep_s = GATE.run_repo_gate(
            dst_repo, "main", task="team-m-1", state_root=self.state,
            run_fn=lambda cmd, cwd, t: (0, "ok", 5.0, False),
        )
        self.assertEqual(rep_s["exit_code"], VB.EXIT_VIOLATION)
        self.assertIn("no_legacy_helper_import", {v["rule_id"] for v in rep_s["declarative"]["violations"]})

        # 7. Later merging apps/studio triggers bootstrap refresh, preserving migrated evolved gates & rules!
        _git(dst_repo, "checkout", "main")
        _commit_file(
            dst_repo,
            "apps/studio/package.json",
            json.dumps({"name": "@mono/studio", "scripts": {"lint:oxlint": "oxlint"}}),
            "merge studio app",
        )
        refreshed = BOOT.bootstrap_repository(dst_repo, state_root=self.state, skip_calibration=True)
        self.assertEqual(refreshed["status"], "refresh")
        ref_ids = {g["id"] for g in refreshed["manifest"]["on_paths"]}
        self.assertIn("pkg-apps-studio-oxlint", ref_ids)
        self.assertIn("evolved_vitest_758", ref_ids)
        self.assertIn("evolved_always_check", ref_ids)

        # 8. Rollback reverts migration cleanly
        VB.rollback_base(dst_repo, steps=2, state_root=self.state)
        reverted_r = VB.load_yaml(dst_bdir / "rules.yaml")
        self.assertEqual(reverted_r.get("rules"), [])

    def test_migrate_initializes_unbootstrapped_target_and_syncs_push(self) -> None:
        """目标仓尚无验证基座时 migrate 自动创建骨架（留空 fingerprint），并自动推送到已绑定的共享同步仓。"""
        remote_bare = self.root / "shared-bases.git"
        _git(self.root, "init", "--bare", "-b", "main", str(remote_bare))
        SYNC.init_sync(
            str(remote_bare),
            state_root=self.state,
            allowed_hosts=["git.example.com"],
            allow_local_remote=True,
        )

        src_repo = _init_git_repo(self.root / "src-app", remote="git@git.example.com:fe/src-app.git")
        _commit_file(src_repo, "src/auth/login.ts", "export const a = 1;\n", "init")
        BOOT.bootstrap_repository(src_repo, state_root=self.state, skip_calibration=True)

        dst_repo = _init_git_repo(self.root / "new-mono", remote="git@git.example.com:fe/new-mono.git")
        _commit_file(dst_repo, "README.md", "# mono\n", "init")

        buf = io.StringIO()
        push_calls: list[tuple[object, str]] = []
        orig_try_push = EVOLVE.VB.try_sync_push

        def _spy_push(*, state_root=None, reason=""):
            push_calls.append((state_root, reason))
            return SYNC.push_bases(state_root=state_root, message=reason, allow_local_remote=True)

        with patch.object(EVOLVE.VB, "try_sync_push", side_effect=_spy_push), redirect_stdout(buf):
            rc = EVOLVE.main([
                "migrate",
                "--from", "src-app",
                "--to", str(dst_repo),
                "--prefix", "apps/app",
                "--state-dir", str(self.state),
            ])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(len(push_calls), 1)
        self.assertIn("migrate:", push_calls[0][1])

        dst_bdir = VB.base_dir_for(dst_repo, state_root=self.state)
        dst_m = VB.load_yaml(dst_bdir / "manifest.yaml")
        self.assertEqual(dst_m["stack_fingerprint"], "")
        self.assertIn("apps/app/src/auth/**", dst_m["high_risk_domains"])

        # Verify shared sync repo pushed the migrated base automatically!
        ls_tree = _git(remote_bare, "ls-tree", "-r", "--name-only", "HEAD")
        self.assertIn("git.example.com__fe__new-mono/manifest.yaml", ls_tree)
        self.assertIsNotNone(orig_try_push)

    def test_migrate_error_guards(self) -> None:
        """校验非法前缀 '..'、源目标相同与歧义短名错误提示。"""
        r1 = _init_git_repo(self.root / "g1-app", remote="git@git.example.com:g1/dup.git")
        _commit_file(r1, "README.md", "1\n", "init")
        BOOT.bootstrap_repository(r1, state_root=self.state, skip_calibration=True)

        r2 = _init_git_repo(self.root / "g2-app", remote="git@git.example.com:g2/dup.git")
        _commit_file(r2, "README.md", "2\n", "init")
        BOOT.bootstrap_repository(r2, state_root=self.state, skip_calibration=True)

        with self.assertRaises(ValueError):
            EVOLVE.migrate_base(r1, r2, prefix="../escape", state_root=self.state)
        with self.assertRaises(ValueError):
            EVOLVE.migrate_base(r1, r1, prefix="apps/a", state_root=self.state)
        with self.assertRaises(ValueError):
            EVOLVE.migrate_base("dup", r2, prefix="apps/a", state_root=self.state)


if __name__ == "__main__":
    unittest.main()
