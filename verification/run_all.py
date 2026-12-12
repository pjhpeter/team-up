#!/usr/bin/env python3
"""Unified one-command formal verification & real-code counterexample runner.

Usage:
    python3 verification/run_all.py
    python3 verification/run_all.py --json
    python3 verification/run_all.py --filter INV-GATE
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.models import run_all_models


def run_ce_subprocess(rel_script: str) -> Dict[str, Any]:
    script_path = REPO_ROOT / rel_script
    if not script_path.is_file():
        return {"ok": False, "exit_code": -1, "output": f"Missing script: {script_path}", "elapsed_s": 0.0}
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    dt = time.monotonic() - t0
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    ok = proc.returncode == 0 and stdout.startswith("REPRODUCED [")
    return {
        "ok": ok,
        "exit_code": proc.returncode,
        "output": stdout if stdout else stderr,
        "stderr": stderr,
        "elapsed_s": round(dt, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run all team-up refactor/v2 formal proofs and real counterexamples.")
    parser.add_argument("--json", action="store_true", help="Emit full JSON report to stdout")
    parser.add_argument("--filter", default="", help="Only include invariants whose ID contains this substring")
    args = parser.parse_args()

    t_start = time.monotonic()
    records = run_all_models()
    if args.filter:
        records = [r for r in records if args.filter.upper() in r.inv_id.upper()]

    results: List[Dict[str, Any]] = []
    failures: List[str] = []

    for rec in records:
        item = rec.to_dict()
        if rec.verdict == "COUNTEREXAMPLE":
            if not rec.ce_script:
                failures.append(f"{rec.inv_id}: COUNTEREXAMPLE missing ce_script")
                item["real_ce"] = {"ok": False, "output": "missing ce_script"}
            else:
                ce_res = run_ce_subprocess(rec.ce_script)
                item["real_ce"] = ce_res
                if not ce_res["ok"]:
                    failures.append(f"{rec.inv_id}: real counterexample failed ({ce_res['output']})")
        else:
            item["real_ce"] = None
        results.append(item)

    total_elapsed = round(time.monotonic() - t_start, 2)
    proved_count = sum(1 for r in results if r["verdict"] == "PROVED")
    ce_count = sum(1 for r in results if r["verdict"] == "COUNTEREXAMPLE")
    p0_count = sum(1 for r in results if r["severity"] == "P0")
    p1_count = sum(1 for r in results if r["severity"] == "P1")
    p2_count = sum(1 for r in results if r["severity"] == "P2")

    summary = {
        "total": len(results),
        "proved": proved_count,
        "counterexample": ce_count,
        "severity_counts": {"P0": p0_count, "P1": p1_count, "P2": p2_count},
        "all_verified": len(failures) == 0,
        "failures": failures,
        "elapsed_s": total_elapsed,
        "records": results,
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not failures else 1

    print("=" * 104)
    print("team-up refactor/v2 隐式不变量形式化验证总览")
    print("=" * 104)
    header = f"{'ID':<14} {'VERDICT':<15} {'SEV':<4} {'STATES':>8}  {'REAL_CE':<10} {'TITLE'}"
    print(header)
    print("-" * 104)
    for item in results:
        ce_status = "—"
        if item["verdict"] == "COUNTEREXAMPLE":
            ce_status = "REPRODUCED" if (item["real_ce"] and item["real_ce"]["ok"]) else "FAILED!"
        print(
            f"{item['inv_id']:<14} {item['verdict']:<15} {item['severity']:<4} "
            f"{item['states_explored']:>8}  {ce_status:<10} {item['title']}"
        )
    print("-" * 104)
    print(
        f"Total: {len(results)} | PROVED: {proved_count} | COUNTEREXAMPLE: {ce_count} "
        f"(P0={p0_count}, P1={p1_count}, P2={p2_count}) | Elapsed: {total_elapsed:.2f}s"
    )
    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(f"  - {f}")
        return 1

    print("\nALL PROOFS & REAL-CODE COUNTEREXAMPLES VERIFIED SUCCESSFULLY.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
