#!/usr/bin/env python3
"""2026-12-30 team-up 前沿复盘与演进边界改造专项回归测试（覆盖 #1A/#1B/#1C/#2/#3/#4）。"""

from __future__ import annotations

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = REPO_ROOT / "tests"
for p in (SCRIPTS_DIR, TESTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import verify_base as VB
from hwf_core import evidence as EV
from hwf_core import memory as MEM
import test_feishu_bridge as TFB
import test_secretary as TS


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


TR = _load("frontier_task_record", "task-record.py")
DRL = _load("frontier_dev_review_loop", "dev-review-loop.py")
RG = _load("frontier_repo_gate", "repo-gate.py")
VE = _load("frontier_verify_evolve", "verify-evolve.py")
BOOT = _load("frontier_verify_bootstrap", "verify-bootstrap.py")
RETRO = _load("frontier_retrospect", "retrospect.py")
EVALH = _load("frontier_eval_harness", "eval-harness.py")
SS = _load("frontier_start_scheduler", "start-scheduler.py")
SA = _load("frontier_secretary_agent", "secretary_agent.py")


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert r.returncode == 0, f"git {args} failed: {r.stderr or r.stdout}"
    return r.stdout.strip()


def _init_repo(root: Path, name: str = "demo-app") -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: initial")
    return repo


class Item1AAcceptanceAndEvidenceTests(unittest.TestCase):
    """#1A: 验收表禁止默认填通过、阻断失败/无法判断，三方共用红绿留证校验底座。"""

    def test_render_acceptance_table_requires_explicit_result(self) -> None:
        with self.assertRaises(TR.RecordError):
            TR.render_acceptance_table([{"criterion": "1. 登录成功", "evidence": "录屏见下方"}])
        with self.assertRaises(TR.RecordError):
            TR.render_acceptance_table([{"criterion": "1. 登录成功", "result": "   ", "evidence": "录屏"}])
        rendered = TR.render_acceptance_table([
            {"criterion": "1. 登录成功", "result": "通过", "evidence": "单测全绿"},
            {"criterion": "2. 外部回调", "result": "无法判断", "evidence": "沙盒受限"},
        ])
        self.assertIn("| 1. 登录成功 | 通过 | 单测全绿 |", rendered)
        self.assertIn("| 2. 外部回调 | 无法判断 | 沙盒受限 |", rendered)

    def test_acceptance_table_blocks_failed_and_indeterminate_on_delivery_done(self) -> None:
        for bad_res in ("失败", "未通过", "无法判断", "阻塞", "待验证"):
            body = (
                "### 验收标准对账表\n"
                "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |\n"
                "| --- | --- | --- |\n"
                f"| 1. 核心保存流程 | {bad_res} | 详见日志 |\n"
            )
            probs = TR.acceptance_table_problems(body, kind="delivery-done")
            self.assertTrue(
                any("必验" in p or bad_res in p for p in probs),
                f"expected delivery-done block for result={bad_res!r}, got {probs}",
            )

        ok_body = (
            "### 验收标准对账表\n"
            "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |\n"
            "| --- | --- | --- |\n"
            "| 1. 后端接口返回 200 | 通过 | 纯后端无界面，单测与接口实测通过 |\n"
            "| 2. 国际站（默认不验） | 默认不验 | 按项目配置默认不验 |\n"
        )
        self.assertEqual(TR.acceptance_table_problems(ok_body, kind="delivery-done"), [])

    def test_unified_evidence_rejects_dirty_unpaired_and_env_error_red(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            head = "a" * 40
            # 1) 脏工作区绿跑 + 跨用例配对 + exit 127 环境错红跑，全部必须被拦
            bad_red_env = root / "evidence" / "case-a" / "red"
            bad_red_env.mkdir(parents=True)
            (bad_red_env / "run.json").write_text(json.dumps({
                "phase": "red", "test_exit_code": 127, "head": head, "dirty_count": 0,
                "case": "case-a", "command": ["pytest", "tests/test_a.py"],
            }), encoding="utf-8")
            (bad_red_env / "output.log").write_text("bash: pytest: command not found\n", encoding="utf-8")

            bad_green_dirty = root / "evidence" / "case-a" / "green"
            bad_green_dirty.mkdir(parents=True)
            (bad_green_dirty / "run.json").write_text(json.dumps({
                "phase": "green", "test_exit_code": 0, "source_unchanged": True,
                "head": head, "dirty_count": 2, "case": "case-a",
            }), encoding="utf-8")

            ok, reason = EV.has_valid_red_green_for_head([root], head, require_paired_red=True)
            self.assertFalse(ok)
            self.assertTrue(reason)
            summary = EV.summarize_red_green_evidence([root])
            self.assertFalse(summary["proven"])
            self.assertEqual(summary["env_error_red_cases"], ["case-a"])

            # 2) 跨用例（case-x 红 + case-y 绿）不可配对
            red_x = root / "evidence" / "case-x" / "red"
            red_x.mkdir(parents=True)
            (red_x / "run.json").write_text(json.dumps({
                "phase": "red", "test_exit_code": 1, "head": "b" * 40, "dirty_count": 0, "case": "case-x",
            }), encoding="utf-8")
            (red_x / "output.log").write_text("AssertionError: expected 2 got 1\n", encoding="utf-8")

            green_y = root / "evidence" / "case-y" / "green"
            green_y.mkdir(parents=True)
            (green_y / "run.json").write_text(json.dumps({
                "phase": "green", "test_exit_code": 0, "source_unchanged": True,
                "head": head, "dirty_count": 0, "case": "case-y",
            }), encoding="utf-8")
            ok_cross, _ = EV.has_valid_red_green_for_head([root], head, require_paired_red=True)
            self.assertFalse(ok_cross)

            # 3) 同用例真实断言红跑 + 干净终版 HEAD 绿跑 -> 通过
            red_y = root / "evidence" / "case-y" / "red"
            red_y.mkdir(parents=True)
            (red_y / "run.json").write_text(json.dumps({
                "phase": "red", "test_exit_code": 1, "source_unchanged": True,
                "head": "b" * 40, "dirty_count": 0, "case": "case-y",
            }), encoding="utf-8")
            (red_y / "output.log").write_text("FAILED test_y - AssertionError: wrong value\n", encoding="utf-8")

            ok_good, _ = EV.has_valid_red_green_for_head([root], head, require_paired_red=True)
            self.assertTrue(ok_good)
            self.assertTrue(EV.summarize_red_green_evidence([root])["proven"])


class Item1BRepoGateReceiptAndExemptFallbackTests(unittest.TestCase):
    """#1B: 门禁凭证绑定真实发布范围（禁空差异伪凭证）+ 免审路径 semantic-lint skipped 兜底。"""

    def test_empty_diff_does_not_write_shared_receipt_and_receipt_checks_required_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            repo = _init_repo(root)
            head = _git(repo, "rev-parse", "HEAD")

            # 空 diff（HEAD vs HEAD）运行 repo-gate：不得落盘共享凭证 receipts/<sha>.json
            res_empty = RG.run_repo_gate(repo, base="HEAD", state_root=state_dir)
            self.assertEqual(res_empty["exit_code"], 0)
            self.assertTrue(res_empty["empty_diff"])
            bdir = VB.base_dir_for(repo, state_root=state_dir)
            self.assertFalse((bdir / "receipts" / f"{head}.json").exists())
            ok_empty, _ = VB.has_valid_gate_receipt(repo, [head], state_root=state_dir, required_files=["src/app.py"])
            self.assertFalse(ok_empty)

            # 真实非空改动运行 repo-gate：凭证写入 changed_files 与 complete=True
            (repo / "src" / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: update app")
            new_head = _git(repo, "rev-parse", "HEAD")
            res_real = RG.run_repo_gate(repo, base="HEAD~1", state_root=state_dir)
            self.assertEqual(res_real["exit_code"], 0)
            self.assertFalse(res_real["empty_diff"])
            ok_real, _ = VB.has_valid_gate_receipt(repo, [new_head], state_root=state_dir, required_files=["src/app.py"])
            self.assertTrue(ok_real)
            # 若待发布范围超出该凭证覆盖的文件，必须拦下
            ok_wide, _ = VB.has_valid_gate_receipt(
                repo, [new_head], state_root=state_dir, required_files=["src/app.py", "src/extra.py"]
            )
            self.assertFalse(ok_wide)

    def test_exempt_delivery_done_blocks_skipped_semantic_lint_without_fallback_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            tdir = repo / ".hwf" / "tmp" / "demo-99"
            tdir.mkdir(parents=True)
            sha = "c" * 40
            (tdir / "STATE.md").write_text("# 状态\n流程模式：debug\n当前阶段：debug 修复\n", encoding="utf-8")
            (tdir / "semantic-lint-cache.json").write_text(json.dumps({
                f"k:{sha}": {"status": "skipped", "reason": "jev timeout", "head_sha": sha},
            }), encoding="utf-8")

            probs = TR.delivery_semantic_lint_fallback_problems(
                "已完成 debug 修复并验证通过。", repo=str(repo), task="demo-99"
            )
            self.assertTrue(probs, "expected skipped semantic-lint on exempt path to block without redline check")

            # 补齐独立红线自查记录后放行
            ok_body = "已完成 debug 修复；因 semantic-lint skipped，已独立核查三条红线（无密钥泄露、无远程执行、无自动合 main）。"
            probs_ok = TR.delivery_semantic_lint_fallback_problems(ok_body, repo=str(repo), task="demo-99")
            self.assertEqual(probs_ok, [])


class Item1CAnd2VerifyEvolveAndRetrospectTests(unittest.TestCase):
    """#1C + #2: 隔离失败不退主仓、shell=False、保留失败候选、跨模块覆盖校验、复盘统计与手动禁写 Jev。"""

    def test_isolated_worktree_failure_never_falls_back_to_live_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            repo = _init_repo(root)
            BOOT.bootstrap_repository(repo, state_root=state_dir, skip_calibration=True)
            # 制造主仓脏文件以触发临时 worktree 隔离分支
            (repo / "src" / "app.py").write_text("# dirty\n", encoding="utf-8")
            VE.capture_learnings(
                repo, task="t-iso", test_cmd="python3 -m unittest", globs=["src/app/**"], state_root=state_dir
            )

            real_git = VE._git
            def fake_git(r: Path, *args: str, timeout: int = 30):
                if args and args[0] == "worktree" and len(args) > 1 and args[1] == "add":
                    return subprocess.CompletedProcess(["git"], 128, "", "fatal: worktree add failed")
                return real_git(r, *args, timeout=timeout)

            called_cmds: list[str] = []
            def spy_run(cmd: str, cwd: Path, timeout_s: float):
                called_cmds.append(f"{cwd}:{cmd}")
                return 0, "Ran 1 test\nOK", 0.1

            with patch.object(VE, "_git", side_effect=fake_git):
                res = VE.evolve_repository(repo, state_root=state_dir, fetch_origin=False, run_fn=spy_run)
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("error"), "isolation_failed")
            self.assertEqual(called_cmds, [], "MUST NOT execute test command in live business repo when worktree fails")

    def test_run_cmd_blocks_shell_injection_without_shell_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            marker = cwd / "pwned.txt"
            rc, out, _ = VE._run_cmd(f"pytest tests/ && touch {marker}", cwd)
            self.assertEqual(rc, 126)
            self.assertIn("blocked unsafe", out)
            self.assertFalse(marker.exists())
            # 保留带空格引号参数的安全校验
            ok_q, rsn_q = VE.is_safe_test_command('pytest -k "test user login" tests/test_auth.py')
            self.assertTrue(ok_q, rsn_q)

    def test_evolve_persists_solo_failed_test_candidate_and_synth_checks_module_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            repo = _init_repo(root)
            (repo / "apps" / "studio" / "src").mkdir(parents=True)
            (repo / "apps" / "studio" / "src" / "canvas.test.ts").write_text("expect(1).toBe(1);\n", encoding="utf-8")
            (repo / "apps" / "admin" / "src").mkdir(parents=True)
            (repo / "apps" / "admin" / "src" / "page.ts").write_text("export const x = 1;\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: add apps")
            BOOT.bootstrap_repository(repo, state_root=state_dir, skip_calibration=True)
            bdir = VB.base_dir_for(repo, state_root=state_dir)

            # 1) 单条失败测试学习也必须落盘进 pending_candidates（修复 mutated 漏判丢候选 Bug）
            VE.capture_learnings(
                repo, task="t-fail-only",
                test_cmd="pytest tests/broken_only.py -q",
                globs=["apps/studio/src/**"],
                state_root=state_dir,
            )
            ev_res = VE.evolve_repository(
                repo, state_root=state_dir, fetch_origin=False,
                run_fn=lambda cmd, cwd, to: (1, "AssertionError: failed", 0.2),
            )
            self.assertTrue(ev_res["ok"])
            rdoc = VB.load_yaml(bdir / "rules.yaml", default={})
            pends = rdoc.get("pending_candidates") or []
            self.assertEqual(len(pends), 1)
            self.assertEqual(pends[0]["kind"], "test_bind_failed")

            # 2) manifest 仅覆盖 apps/admin/** 且 apps/studio 降级 -> already_covered 必须拒收；
            #    同命令 fixed_test_cmd 若旧门禁仅覆盖 apps/admin/**，不得误归档 apps/studio/src/**，应扩展 paths！
            manifest_p = bdir / "manifest.yaml"
            mdoc = VB.load_yaml(manifest_p, default={})
            mdoc["always"] = []
            mdoc["on_paths"] = [{"id": "g_admin", "paths": ["apps/admin/src/**"], "cmd": "pytest tests/shared.py -q"}]
            mdoc["degraded"] = [{"id": "studio_all", "cmd": "pnpm --dir apps/studio test", "reason": "timeout"}]
            VB.dump_yaml(manifest_p, mdoc)

            rdoc["pending_candidates"] = [
                {"learning_id": "lrn-cov-studio", "kind": "manual_guard_candidate", "summary": "studio 回归", "globs": ["apps/studio/src/**"]},
                {"learning_id": "lrn-cmd-cross", "kind": "manual_guard_candidate", "summary": "复用同命令覆 mobile", "globs": ["apps/mobile/src/**"]},
            ]
            VB.dump_yaml(bdir / "rules.yaml", rdoc)

            def fake_model(prompt: str, _cwd: Path):
                return json.dumps({"proposals": [
                    {
                        "learning_id": "lrn-cov-studio",
                        "action": "already_covered",
                        "evidence_files": ["apps/studio/src/canvas.test.ts"],
                        "reason": "主干有文件",
                    },
                    {
                        "learning_id": "lrn-cmd-cross",
                        "action": "fixed_test_cmd",
                        "test_cmd": "pytest tests/shared.py -q",
                        "globs": ["apps/mobile/src/**"],
                    },
                ]}, ensure_ascii=False), None, ""

            sres = VE.synthesize_pending_candidates(
                repo, state_root=state_dir, fetch_origin=False, model_fn=fake_model,
                run_fn=lambda cmd, cwd, to: (0, "1 passed in 0.1s", 0.1),
            )
            self.assertTrue(sres["ok"])
            self.assertEqual([r["learning_id"] for r in sres["rejected"]], ["lrn-cov-studio"])
            self.assertEqual([b["learning_id"] for b in sres["bound_tests"]], ["lrn-cmd-cross"])
            mdoc_after = VB.load_yaml(manifest_p, default={})
            self.assertIn("apps/mobile/src/**", mdoc_after["on_paths"][0]["paths"])

    def test_retrospect_review_escalations_loop_bounces_and_manual_run_disables_jev_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "biz-repo"
            tdir = repo / ".hwf" / "tmp" / "biz-101"
            (tdir / "loop-dev" / "run-001").mkdir(parents=True)
            (tdir / "STATE.md").write_text("# 状态\n当前阶段：debug 修复\n", encoding="utf-8")
            (tdir / "loop-dev" / "run-001" / "review-r1.md").write_text(
                "结论：常规评审需修改\n- 阻断：缺少边界校验导致空指针崩溃\n", encoding="utf-8"
            )
            now = time.time()
            now_s = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
            (tdir / "review-budget.json").write_text(json.dumps({
                "task": "biz-101",
                "worktrees": {
                    "/tmp/wt": {
                        "history": [
                            {"at": now_s, "verdict": "needs_fix", "escalate": True},
                            {"at": now_s, "verdict": "pass", "escalate": False},
                        ],
                        "arch_ruling_unlocks": [
                            {"kind": "arch_ruling", "consumed": True, "consumed_at": now_s, "file": "/tmp/r.md"},
                            {"kind": "user_ruling", "consumed": True, "consumed_at": now_s, "url": "https://git.example.com/a#note_1"},
                        ],
                    }
                },
            }), encoding="utf-8")

            hwf = root / "hwf"
            hwf.mkdir()
            (hwf / "PROTOCOL.md").write_text("# 协议\n", encoding="utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            files = RETRO.Files(state_dir)
            cfg = {"projects": {"grp/biz": str(repo)}, "allowed_users": []}
            dg = RETRO.collect_digest(cfg, files, now - 3600, now, run=lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""), hwf_home=hwf, omp_root=root / "no-omp", worktrees_root=root / "no-wt", memory_root=root / "no-mem")

            rb = dg["workflow_health"]["review_budget"]
            self.assertEqual(rb["escalate_rounds"], 1)
            self.assertEqual(rb["arch_unlocks"], 1)
            self.assertEqual(rb["user_unlocks"], 1)
            ms_rc = dg["maintenance_signals"]["review_convergence_and_fp"]
            self.assertEqual(ms_rc["escalate_rounds"], 1)
            self.assertEqual(ms_rc["arch_unlocks"], 1)
            self.assertEqual(ms_rc["user_unlocks"], 1)
            self.assertTrue(any("review-r1.md" in s for s in dg["delivery"]["review_test_bounce_samples"]))
            self.assertTrue(any("review-r1.md" in p for p in dg["failure_artifact_index"]))
            self.assertTrue(any("review-budget.json" in p for p in dg["failure_artifact_index"]))

            # parse_analysis_json 支持 verification / side_effects 可选字段且兼容旧输出
            parsed = RETRO.parse_analysis_json(json.dumps({
                "headline": "整体平稳", "problem_plain": "无", "solution_plain": "无", "why_plain": "无",
                "items": [{
                    "priority": "P1", "area": "交付流程", "category": "修缺陷提效",
                    "title": "修统计错位", "symptom_and_evidence": "escalate=0",
                    "action": "补字段", "verification": "跑单测断言 escalate_rounds==1", "side_effects": "无",
                }],
                "gate_updates": [{"op": "add_rule"}],
            }, ensure_ascii=False))
            self.assertEqual(parsed["items"][0]["verification"], "跑单测断言 escalate_rounds==1")

            # 手动 main(["run"]) 默认 apply_gates=False
            (hwf / "gitlab-inbox.config.json").write_text(json.dumps({"projects": {}}), encoding="utf-8")
            seen_apply: list[bool] = []
            def fake_exec(self_r, since_ts, now_ts, *, notify=True, apply_gates=None, **kw):
                seen_apply.append(bool(apply_gates))
                return {"report_path": "/tmp/r.html", "analysis": {"items": []}}

            with patch.object(RETRO, "HWF_HOME", hwf), patch.object(RETRO.Retrospect, "execute_review", fake_exec):
                RETRO.main(["run", "--no-notify"])
            self.assertEqual(seen_apply, [False])

    def test_eval_harness_detects_modified_or_removed_baseline_cases_and_harvests_redacted(self) -> None:
        base = {
            "total": 2, "passed": 2, "pass_rate": 1.0, "cases_digest": "aaaa",
            "case_digests": {"c1": "111", "c2": "222"},
            "by_suite": {"s1": {"total": 2, "passed": 2, "pass_rate": 1.0}},
        }
        mutated = {
            "ok": True, "total": 2, "passed": 2, "pass_rate": 1.0, "cases_digest": "bbbb",
            "case_digests": {"c1": "111", "c2": "999"},
            "by_suite": {"s1": {"total": 2, "passed": 2, "pass_rate": 1.0}},
        }
        cmp_res = EVALH.compare_with_baseline(mutated, base)
        self.assertFalse(cmp_res["ok"])
        self.assertEqual(cmp_res["case_changes"]["modified"], ["c2"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            bdir = state_dir / "verify-bases" / "demo"
            bdir.mkdir(parents=True)
            (bdir / "telemetry.jsonl").write_text(
                json.dumps({"event": "gate_run", "task": "t1", "cmd_env_errors": ["pytest_unit"]}) + "\n",
                encoding="utf-8",
            )
            (state_dir / "proactive-marks.jsonl").write_text(
                json.dumps({"id": "p1", "mark": "wrong", "reason": "泄露 Bearer secret123456 在 /Users/alice/code"}) + "\n",
                encoding="utf-8",
            )
            hres = EVALH.harvest_candidates(state_dir, limit=10)
            self.assertEqual(hres["harvested_count"], 2)
            pro_cand = next(c for c in hres["candidates"] if c["origin"] == "proactive_marks")
            self.assertIn("[REDACTED]", pro_cand["description"])
            self.assertNotIn("secret123456", pro_cand["description"])
            self.assertNotIn("/Users/alice", pro_cand["description"])


class Item3And4PromptReviewMemoryAndRecallTests(unittest.TestCase):
    """#3 + #4: 启动提示去冲突、盲评与 >80 截断提示、记忆反例记录、重开撤回依赖与并发保护。"""

    def test_start_scheduler_protocol_size_and_blind_review_truncation(self) -> None:
        self.assertNotIn("连续打回 2 轮熔断", SS.SCHEDULER_PROMPT_TEMPLATE)
        proto_bytes = (REPO_ROOT / "PROTOCOL.md").read_bytes()
        self.assertLess(len(proto_bytes), 20480)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "prompt-review.md"
            acc = Path(td) / "acc.md"
            acc.write_text("# 验收\n", encoding="utf-8")
            files = [f"src/f{i}.py" for i in range(95)]
            DRL._build_review_prompt_file(
                p, round_no=1, acceptance_file=acc, worktree=td, base="origin/main",
                head_sha="a" * 40, changed_files=files,
            )
            txt = p.read_text(encoding="utf-8")
            self.assertIn("盲评优先", txt)
            self.assertIn("仅列前 80 / 共 95 项", txt)

    def test_memory_counterexample_requires_evidence_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mroot = Path(td)
            pdir = mroot / "team-up"
            pdir.mkdir()
            (pdir / "MEMORY.md").write_text("# team-up\n\n- [sample](sample.md) — 示例\n", encoding="utf-8")
            (pdir / "sample.md").write_text(
                "---\nname: sample\ndescription: 示例\nmetadata:\n  type: project\n  created_by: codex\n  updated_by: codex\n---\n\n正文。\n",
                encoding="utf-8",
            )
            bad = MEM.record_memory_counterexample(mroot, project="team-up", filename="sample.md", evidence="", reason="无证据", sync=False)
            self.assertFalse(bad["ok"])
            ok1 = MEM.record_memory_counterexample(
                mroot, project="team-up", filename="sample.md",
                evidence="issue#99", reason="极简模式不适用该前提", author="agy", sync=False,
            )
            self.assertTrue(ok1["ok"])
            self.assertEqual(ok1["action"], "counterexample_added")
            content = (pdir / "sample.md").read_text(encoding="utf-8")
            self.assertIn("## 反例与适用边界", content)
            self.assertIn("[issue#99] 极简模式不适用该前提", content)
            self.assertIn("updated_by: antigravity", content)
            ok2 = MEM.record_memory_counterexample(
                mroot, project="team-up", filename="sample.md",
                evidence="issue#99", reason="极简模式不适用该前提", author="agy", sync=False,
            )
            self.assertEqual(ok2["action"], "unchanged")

    def _make_bridge(self):
        w = TS.World()
        state: dict = {}
        now_box = [datetime(2026, 12, 16, 22, 10, 0).timestamp()]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / "state").mkdir()
        (home / "state" / "gitlab-inbox.json").write_text(json.dumps({"origins": {}, "launched_at": {}}), encoding="utf-8")
        cfg = {"gitlab_host": "git.example.com", "default_project": "frontend/web-v1",
               "users": {TFB.ME: "pengjh"}, "bot_open_id": TFB.BOT}
        b = TFB.FB.Bridge(cfg, state, run=w, user_token="tok", now=lambda: now_box[0],
                          upload=lambda p, f: "", media_dir=home / "media")
        b.sleep = lambda _: None
        b._secretary = TS.SEC.Secretary(b, home=home, memory_root=home / "no-memory")
        b.handle(TFB.msg("om_init", "帮助"))
        return w, b, state, home, now_box

    def test_reopen_recall_waits_for_same_issue_note_delete_without_blocking_other_issue(self) -> None:
        w, b, state, _home, _now = self._make_bridge()
        w.issues[116] = {
            "iid": 116, "title": "问题A", "state": "opened", "labels": ["herdr-auto"],
            "notes": [{"id": 50, "body": "旧评", "system": False, "created_at": "2026-12-15T10:00:00Z"},
                      {"id": 51, "body": "新评A", "system": False, "created_at": "2026-12-16T22:10:01Z"}],
        }
        w.issues[200] = {
            "iid": 200, "title": "问题B", "state": "opened", "labels": ["herdr-auto"],
            "notes": [{"id": 60, "body": "旧评", "system": False, "created_at": "2026-12-15T10:00:00Z"},
                      {"id": 61, "body": "新评B", "system": False, "created_at": "2026-12-16T22:10:01Z"}],
        }
        src = TFB.msg("om_batch", "重开并评论 116 和 200")
        b.record_delivery("om_batch", src, {"kind": "reopen", "project": "frontend/web-v1", "iid": 116, "url": b.issue_url("frontend/web-v1", 116), "last_note_id": 50, "reopened_at": _now[0]})
        b.record_delivery("om_batch", src, {"kind": "note", "project": "frontend/web-v1", "iid": 116, "note_id": 51, "url": b.issue_url("frontend/web-v1", 116)})
        b.record_delivery("om_batch", src, {"kind": "reopen", "project": "frontend/web-v1", "iid": 200, "url": b.issue_url("frontend/web-v1", 200), "last_note_id": 60, "reopened_at": _now[0]})
        b.record_delivery("om_batch", src, {"kind": "note", "project": "frontend/web-v1", "iid": 200, "note_id": 61, "url": b.issue_url("frontend/web-v1", 200)})

        # 第 1 次删评（#116）连续 4 次 500（首试 + 3 次重试）耗尽单轮重试失败：#116 不得被关回；但 #200 必须正常完成删评+关回！
        w.delete_note_failures = 4
        b.rollback_recalled("om_batch")
        self.assertEqual(w.issues[116]["state"], "opened", "note delete failed -> MUST NOT close #116")
        self.assertEqual(len(w.issues[116]["notes"]), 2)
        self.assertEqual(w.issues[200]["state"], "closed", "other issue #200 MUST NOT be blocked")
        self.assertEqual(len(w.issues[200]["notes"]), 1)
        self.assertIn("om_batch", state["recent_deliveries"])

        # 下轮重试：#116 删评成功后顺利关回并清空待办
        b.rollback_recalled("om_batch")
        self.assertEqual(w.issues[116]["state"], "closed")
        self.assertEqual(len(w.issues[116]["notes"]), 1)
        self.assertNotIn("om_batch", state["recent_deliveries"])

    def test_reopen_recall_preserves_issue_on_concurrent_comment_or_scheduler_takeover(self) -> None:
        w, b, _state, home, now_box = self._make_bridge()
        # 场景 A：重开后他人发了新评论 -> 保留打开并明确通知
        w.issues[117] = {
            "iid": 117, "title": "并发评论单", "state": "opened", "labels": [],
            "notes": [
                {"id": 70, "body": "旧评", "system": False, "created_at": "2026-12-15T10:00:00Z"},
                {"id": 71, "body": "我刚撤回的评论", "system": False, "created_at": "2026-12-16T22:10:01Z"},
                {"id": 72, "body": "同事跟进评论", "system": False, "author": {"username": "colleague"}, "created_at": "2026-12-16T22:10:15Z"},
            ],
        }
        src_a = TFB.msg("om_conc_a", "重开 117")
        b.record_delivery("om_conc_a", src_a, {"kind": "reopen", "project": "frontend/web-v1", "iid": 117, "url": b.issue_url("frontend/web-v1", 117), "last_note_id": 70, "reopened_at": now_box[0]})
        b.record_delivery("om_conc_a", src_a, {"kind": "note", "project": "frontend/web-v1", "iid": 117, "note_id": 71, "url": b.issue_url("frontend/web-v1", 117)})
        lines_a = b.rollback_recalled("om_conc_a")
        self.assertEqual(w.issues[117]["state"], "opened")
        self.assertTrue(any("保留打开状态" in ln and "colleague" in ln for ln in lines_a), lines_a)

        # 场景 B：重开后收件箱已重新拉起调度者 -> 保留打开并明确通知
        w.issues[118] = {
            "iid": 118, "title": "调度接手单", "state": "opened", "labels": [],
            "notes": [{"id": 80, "body": "旧评", "system": False, "created_at": "2026-12-15T10:00:00Z"}],
        }
        u118 = b.issue_url("frontend/web-v1", 118)
        (home / "state" / "gitlab-inbox.json").write_text(json.dumps({
            "origins": {}, "launched_at": {u118: now_box[0] + 10.0},
        }), encoding="utf-8")
        src_b = TFB.msg("om_conc_b", "重开 118")
        b.record_delivery("om_conc_b", src_b, {"kind": "reopen", "project": "frontend/web-v1", "iid": 118, "url": u118, "last_note_id": 80, "reopened_at": now_box[0]})
        lines_b = b.rollback_recalled("om_conc_b")
        self.assertEqual(w.issues[118]["state"], "opened")
        self.assertTrue(any("调度者" in ln and "保留打开状态" in ln for ln in lines_b), lines_b)


if __name__ == "__main__":
    unittest.main()
