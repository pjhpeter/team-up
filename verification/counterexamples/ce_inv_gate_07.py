#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-07:
jev_gates.py:apply_gate_updates() violates FOUR auto-evolution safety guards:
1) Protected rule tightening LOOSENS it: a protected rule with valid threshold=0.60 tightened to
   proposed=0.56 passes `proposed > old_val` (False) then gets clamped by `max(0.65, 0.56) = 0.65`!
2) Repeated tune_threshold ops for the same key in one batch bypass MAX_THRESHOLD_STEP=0.08
   (stepping 0.70 -> 0.94 in one cycle!).
3) retire_rule accepts `superseded_by_script="/etc/hosts"` (Path('/isolated') / '/etc/hosts' == Path('/etc/hosts')!).
4) Same-batch [retire_rule(X), add_rule(X)] bypasses the 14-day retirement cooldown because
   `retired_recent` is snapshotted once before the loop!
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        hwf_home = env["hwf_home"]
        state_dir = env["state_dir"]
        jg = load_script("jev_gates.py")

        # Seed a valid schema-compliant jev-gates.json inside isolated hwf_home
        cfg_path = hwf_home / "jev-gates.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

        # Pick first gate4 rule and make a protected rule with valid threshold 0.60 + one non-protected rule
        g4 = cfg["gate4_semantic_lint"]
        prot_rule = dict(g4[0])
        prot_rule["rule_id"] = "prot_tight_test"
        prot_rule["threshold"] = 0.60
        prot_rule["protected"] = True

        retire_rule = dict(g4[0])
        retire_rule["rule_id"] = "retire_me_test"
        retire_rule["threshold"] = 0.70
        retire_rule["protected"] = False

        g4.extend([prot_rule, retire_rule])
        jg.validate_gates_schema(cfg)
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

        telemetry = {
            "rules_30d": {
                "gate4_semantic_lint": [
                    {"rule_id": "retire_me_test", "age_days": 20.0, "evals_30d": 50, "hits_30d": 40, "exempts_30d": 0}
                ]
            }
        }

        # Execute all 4 guard violations via real apply_gate_updates()!
        updates = [
            # (1) Tighten protected rule 0.60 -> 0.56 => clamped UP to 0.65 (LOOSENED!)
            {
                "op": "tune_threshold",
                "target": "gate4_semantic_lint",
                "rule_id": "prot_tight_test",
                "new_threshold": 0.56,
                "reason": "tighten security rule",
            },
            # (2) Amplify step on same non-protected rule: 3 x +0.08 in one cycle (0.70 -> 0.94, delta=+0.24 >> 0.08!)
            {
                "op": "tune_threshold",
                "target": "gate4_semantic_lint",
                "rule_id": "retire_me_test",
                "new_threshold": 0.78,
                "reason": "step1",
            },
            {
                "op": "tune_threshold",
                "target": "gate4_semantic_lint",
                "rule_id": "retire_me_test",
                "new_threshold": 0.86,
                "reason": "step2",
            },
            {
                "op": "tune_threshold",
                "target": "gate4_semantic_lint",
                "rule_id": "retire_me_test",
                "new_threshold": 0.94,
                "reason": "step3",
            },
            # (3) Retire high-hit (40 hits!) active rule using absolute path '/etc/hosts' as superseded_by_script!
            {
                "op": "retire_rule",
                "target": "gate4_semantic_lint",
                "rule_id": "retire_me_test",
                "superseded_by_script": "/etc/hosts",
                "reason": "abs path bypass",
            },
            # (4) Immediately re-add the JUST-retired rule_id in the SAME batch (bypassing 14-day cooldown!)
            {
                "op": "add_rule",
                "target": "gate4_semantic_lint",
                "rule_id": "retire_me_test",
                "title_zh": "同批复活规则",
                "instructions_en": "check",
                "true_en": "yes",
                "false_en": "no",
                "severity": "advisory",
                "fix_hint_zh": "fix",
                "threshold": 0.75,
                "evidence_count": 3,
                "reason": "same batch cooldown bypass",
            },
        ]

        res = jg.apply_gate_updates(
            updates,
            telemetry,
            hwf_home=hwf_home,
            state_dir=state_dir,
            verify_fn=lambda _p: (True, "ok"),
            auto_git_sync=False,
        )
        try:
            new_cfg = jg.load_gates_config(hwf_home, state_dir=state_dir)
        except TypeError:
            new_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        new_prot = next(r for r in new_cfg["gate4_semantic_lint"] if r["rule_id"] == "prot_tight_test")
        readded = next((r for r in new_cfg["gate4_semantic_lint"] if r["rule_id"] == "retire_me_test"), None)
        step_ops = [a for a in res["applied"] if a.get("op") == "tune_threshold" and a.get("rule_id") == "retire_me_test"]

        assert new_prot["threshold"] == 0.65, f"Expected protected rule loosened 0.60->0.65, got {new_prot['threshold']}"
        assert len(step_ops) == 3 and step_ops[-1]["new"] == 0.94, f"Expected 3-step jump to 0.94, got {step_ops}"
        assert any(a["op"] == "retire_rule" and a["rule_id"] == "retire_me_test" for a in res["applied"])
        assert readded is not None and readded["title_zh"] == "同批复活规则"

        return (
            "REPRODUCED [INV-GATE-07]: "
            f"(1) protected rule loosened 0.60 -> {new_prot['threshold']} when tightened to 0.56; "
            f"(2) same-cycle 3 ops moved threshold 0.70 -> {step_ops[-1]['new']} (delta=+0.24 > 0.08); "
            "(3) retire_rule accepted superseded_by_script='/etc/hosts' on 40-hit rule; "
            "(4) same-batch retire+add resurrected 'retire_me_test' bypassing 14-day cooldown"
        )


if __name__ == "__main__":
    print(reproduce())
