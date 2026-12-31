#!/usr/bin/env python3
"""离线可回放「翻车评测集」引擎（eval-harness.py）单测。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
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


EH = _load("eval_harness_test", "eval-harness.py")


class EvalHarnessTests(unittest.TestCase):
    def test_builtin_eval_cases_pass_and_match_committed_baseline(self) -> None:
        rep = EH.run_eval_suite(EH.DEFAULT_CASES_DIR)
        self.assertTrue(rep["ok"], f"Eval failures: {rep['failures']}")
        self.assertGreaterEqual(rep["total"], 30)
        for suite in ("gate_evasion", "review_verdict", "intent_routing", "sediment_parse"):
            self.assertIn(suite, rep["by_suite"])
            self.assertEqual(rep["by_suite"][suite]["pass_rate"], 1.0)

        baseline = json.loads(EH.DEFAULT_BASELINE_PATH.read_text(encoding="utf-8"))
        cmp_res = EH.compare_with_baseline(rep, baseline)
        self.assertTrue(cmp_res["ok"], f"Baseline regression: {cmp_res['regressions']}")

    def test_compare_with_baseline_detects_pass_rate_or_coverage_regression(self) -> None:
        base = {
            "total": 10,
            "pass_rate": 1.0,
            "by_suite": {"gate_evasion": {"total": 5, "pass_rate": 1.0}, "review_verdict": {"total": 5, "pass_rate": 1.0}},
        }
        regressed = {
            "ok": False,
            "total": 10,
            "pass_rate": 0.9,
            "by_suite": {"gate_evasion": {"total": 5, "pass_rate": 0.8}, "review_verdict": {"total": 5, "pass_rate": 1.0}},
        }
        cmp_res = EH.compare_with_baseline(regressed, base)
        self.assertFalse(cmp_res["ok"])
        self.assertTrue(any("gate_evasion" in r for r in cmp_res["regressions"]))

        shrunk = {
            "ok": True,
            "total": 8,
            "pass_rate": 1.0,
            "by_suite": {"gate_evasion": {"total": 5, "pass_rate": 1.0}},
        }
        cmp_shrunk = EH.compare_with_baseline(shrunk, base)
        self.assertFalse(cmp_shrunk["ok"])
        self.assertTrue(any("缩水" in r for r in cmp_shrunk["regressions"]))
        self.assertTrue(any("review_verdict" in r for r in cmp_shrunk["regressions"]))

    def test_compare_with_baseline_blocks_tamper_on_growth_and_warns_pure_add(self) -> None:
        base_cases = [
            {"id": "c-1", "suite": "gate_evasion", "expect_blocked": True},
            {"id": "c-2", "suite": "gate_evasion", "expect_blocked": False},
        ]
        base = {
            "total": 2,
            "pass_rate": 1.0,
            "cases_digest": EH.cases_digest(base_cases),
            "case_digests": EH._per_case_digests(base_cases),
            "by_suite": {"gate_evasion": {"total": 2, "pass_rate": 1.0}},
        }
        # 新增用例使总量增加，但暗改旧用例 c-1 的期望值 -> 必须硬拦截
        tampered_cases = [
            {"id": "c-1", "suite": "gate_evasion", "expect_blocked": False},
            {"id": "c-2", "suite": "gate_evasion", "expect_blocked": False},
            {"id": "c-3", "suite": "gate_evasion", "expect_blocked": True},
        ]
        tampered_rep = {
            "ok": True,
            "total": 3,
            "pass_rate": 1.0,
            "cases_digest": EH.cases_digest(tampered_cases),
            "case_digests": EH._per_case_digests(tampered_cases),
            "by_suite": {"gate_evasion": {"total": 3, "pass_rate": 1.0}},
        }
        cmp_tamper = EH.compare_with_baseline(tampered_rep, base)
        self.assertFalse(cmp_tamper["ok"])
        self.assertEqual(cmp_tamper["case_changes"]["modified"], ["c-1"])
        self.assertEqual(cmp_tamper["case_changes"]["added"], ["c-3"])
        self.assertTrue(any("c-1" in r and "修改" in r for r in cmp_tamper["regressions"]))

        # 纯新增用例未改旧用例 -> 仅 warning 放行
        pure_add_cases = [
            *base_cases,
            {"id": "c-3", "suite": "gate_evasion", "expect_blocked": True},
        ]
        pure_add_rep = {
            "ok": True,
            "total": 3,
            "pass_rate": 1.0,
            "cases_digest": EH.cases_digest(pure_add_cases),
            "case_digests": EH._per_case_digests(pure_add_cases),
            "by_suite": {"gate_evasion": {"total": 3, "pass_rate": 1.0}},
        }
        cmp_add = EH.compare_with_baseline(pure_add_rep, base)
        self.assertTrue(cmp_add["ok"])
        self.assertEqual(cmp_add["regressions"], [])
        self.assertEqual(cmp_add["case_changes"]["modified"], [])
        self.assertEqual(cmp_add["case_changes"]["added"], ["c-3"])
        self.assertTrue(any("新增评测用例" in w for w in cmp_add["warnings"]))

    def test_builtin_baseline_includes_case_digests(self) -> None:
        baseline = json.loads(EH.DEFAULT_BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertIn("case_digests", baseline)
        self.assertEqual(len(baseline["case_digests"]), baseline["total"])

    def test_harvest_candidates_deduplicates_from_verify_bases_and_proactive_marks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-eval-harvest-") as tmp:
            st = Path(tmp)
            bdir = st / "verify-bases" / "proj-a"
            bdir.mkdir(parents=True)
            (bdir / "learnings.jsonl").write_text(
                "\n".join([
                    json.dumps({"summary": "禁止 TIME Lua", "pattern": r"TIME", "source": "review", "globs": ["*.go"]}),
                    json.dumps({"summary": "禁止 TIME Lua", "pattern": r"TIME", "source": "review", "globs": ["*.go"]}),
                    json.dumps({"summary": "普通打回无正则", "source": "review_bounce"}),
                ]) + "\n",
                encoding="utf-8",
            )
            (st / "proactive-marks.jsonl").write_text(
                "\n".join([
                    json.dumps({"id": "O-1", "mark": "ok", "reason": "对了"}),
                    json.dumps({"id": "O-2", "mark": "wrong", "reason": "把普通讨论误判成缺陷"}),
                ]) + "\n",
                encoding="utf-8",
            )
            res = EH.harvest_candidates(st, limit=10)
            self.assertTrue(res["ok"])
            self.assertEqual(res["harvested_count"], 2)
            self.assertEqual(res["by_source"], {"verify_bases": 1, "proactive_marks": 1})


if __name__ == "__main__":
    unittest.main()
