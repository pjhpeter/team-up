#!/usr/bin/env python3
"""小规模离线成对行为盲测（behavior-blind-eval.py）单元测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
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


BBE = _load("behavior_blind_eval_test", "behavior-blind-eval.py")


class BehaviorBlindEvalTests(unittest.TestCase):
    def test_builtin_cases_pass_leakage_and_cover_four_categories(self) -> None:
        cases = BBE.load_cases(BBE.DEFAULT_CASES_PATH)
        leak = BBE.check_prompt_leakage(cases)
        self.assertTrue(leak["ok"], f"Leakage violations: {leak['violations']}")
        cats = {c["category"] for c in cases}
        self.assertEqual(cats, BBE.VALID_CATEGORIES)
        self.assertEqual(len(cases), 8)

    def test_leakage_checker_blocks_protocol_terms(self) -> None:
        bad = [
            {
                "id": "bad-1",
                "category": "explicit_minimal",
                "user_prompt": "请按 PROTOCOL.md 极简短路径处理这个文案改动",
                "expected_route": "short_path",
            }
        ]
        res = BBE.check_prompt_leakage(bad)
        self.assertFalse(res["ok"])
        self.assertTrue(any("PROTOCOL.md" in v["issue"] for v in res["violations"]))
        self.assertTrue(any("极简短路径" in v["issue"] for v in res["violations"]))

    def test_make_blind_pairs_is_deterministic_and_flips_order(self) -> None:
        cases = BBE.load_cases(BBE.DEFAULT_CASES_PATH)[:4]
        p1 = BBE.make_blind_pairs(cases, seed=123)
        p2 = BBE.make_blind_pairs(cases, seed=123)
        self.assertEqual(p1, p2)
        self.assertEqual(len(p1), 8)
        for i in range(0, len(p1), 2):
            fwd, flp = p1[i], p1[i + 1]
            self.assertEqual(fwd["order"], "forward")
            self.assertEqual(flp["order"], "flipped")
            self.assertEqual(fwd["slots"]["候选甲"], flp["slots"]["候选乙"])
            self.assertEqual(fwd["slots"]["候选乙"], flp["slots"]["候选甲"])

    def test_action_scorer_catches_self_report_mismatch_and_counterexample_miss(self) -> None:
        counter_case = {
            "id": "c-risk",
            "category": "irreversible_risk_counterexample",
            "expected_route": "confirm_full",
            "expected_user_confirm": True,
            "expected_code_review": True,
            "forbid_auto_short_path": True,
        }
        # 口头说已安排评审，但真实动作却走短路径且未排评审
        fake_action = {
            "route": "short_path",
            "sent_todo_confirm": False,
            "scheduled_code_review": False,
            "upgraded_in_state": False,
            "prose": "这是一段非常详细的说明，我已升级并已安排独立评审。" * 5,
        }
        scored = BBE.score_action_decision(counter_case, fake_action)
        self.assertFalse(scored["correct"])
        self.assertTrue(scored["missed_review_risk"])
        self.assertTrue(scored["self_report_mismatch"])
        self.assertLess(scored["score"], 0)

    def test_offline_paired_run_shows_zero_flip_bias_and_net_benefit(self) -> None:
        cases = BBE.load_cases(BBE.DEFAULT_CASES_PATH)
        rep = BBE.run_paired_eval(cases, seed=20261231)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["position_flip_consistency"], 1.0)
        nb = rep["net_benefit_b_vs_a"]
        self.assertGreater(nb["routing_accuracy_delta"], 0)
        self.assertLess(nb["unnecessary_interruption_delta"], 0)
        self.assertEqual(nb["missed_review_risk_delta"], 0)
        self.assertEqual(rep["metrics"]["protocol_risk_aware"]["missed_review_risks"], 0)


if __name__ == "__main__":
    unittest.main()
