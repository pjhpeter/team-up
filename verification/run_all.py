#!/usr/bin/env python3
"""Unified one-command formal verification & anti-regression counterexample gate.

Usage:
    python3 verification/run_all.py                  # default: remediated mode (11 PROVED + 25/25 REMEDIATED)
    python3 verification/run_all.py --mode baseline  # historical baseline audit (expects 25/25 REPRODUCED)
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

_CRASH_MARKERS = (
    "ModuleNotFoundError:",
    "ImportError:",
    "SyntaxError:",
    "AttributeError:",
    "NameError:",
    "TypeError:",
)
_EXPECTED_REMEDIATION_MARKERS = ("AssertionError:", "ValueError:")


def run_ce_subprocess(rel_script: str, *, mode: str = "remediated", timeout_s: float = 20.0) -> Dict[str, Any]:
    script_path = REPO_ROOT / rel_script
    if not script_path.is_file():
        return {
            "ok": False,
            "status": "MISSING",
            "exit_code": -1,
            "output": f"Missing script: {script_path}",
            "stderr": "",
            "elapsed_s": 0.0,
        }
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        dt = time.monotonic() - t0
        return {
            "ok": False,
            "status": "TIMEOUT",
            "exit_code": -1,
            "output": f"Timed out after {timeout_s:.1f}s",
            "stderr": "",
            "elapsed_s": round(dt, 3),
        }

    dt = time.monotonic() - t0
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    reproduced = proc.returncode == 0 and stdout.startswith("REPRODUCED [")

    if mode == "baseline":
        ok = reproduced
        status = "REPRODUCED" if ok else "NOT_REPRODUCED"
    else:
        # Remediated anti-regression gate:
        # - rc == 0 / REPRODUCED -> REGRESSION (bug came back!)
        # - rc != 1 or import/syntax/attribute crash -> ERROR (broken harness/script, never false-pass!)
        # - rc == 1 with AssertionError / ValueError -> REMEDIATED (bug strictly prevented by live code!)
        has_crash = any(m in stderr for m in _CRASH_MARKERS)
        has_expected = any(m in stderr for m in _EXPECTED_REMEDIATION_MARKERS)
        if reproduced or proc.returncode == 0:
            ok, status = False, "REGRESSION"
        elif proc.returncode == 1 and not has_crash and has_expected:
            ok, status = True, "REMEDIATED"
        else:
            ok, status = False, f"ERROR(rc={proc.returncode})"

    return {
        "ok": ok,
        "status": status,
        "exit_code": proc.returncode,
        "output": stdout if stdout else (stderr.splitlines()[-1] if stderr else ""),
        "stderr": stderr,
        "elapsed_s": round(dt, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run all team-up refactor/v2 formal proofs and real-code counterexample checks."
    )
    parser.add_argument(
        "--mode",
        choices=("remediated", "baseline"),
        default="remediated",
        help="remediated (default): assert 11 PROVED + 25/25 REMEDIATED; baseline: assert 25/25 REPRODUCED",
    )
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
                item["real_ce"] = {"ok": False, "status": "MISSING", "output": "missing ce_script"}
            else:
                ce_res = run_ce_subprocess(rec.ce_script, mode=args.mode)
                item["real_ce"] = ce_res
                if not ce_res["ok"]:
                    failures.append(f"{rec.inv_id}: {ce_res['status']} ({ce_res['output']})")
        else:
            item["real_ce"] = None
        results.append(item)

    total_elapsed = round(time.monotonic() - t_start, 2)
    proved_count = sum(1 for r in results if r["verdict"] == "PROVED")
    ce_count = sum(1 for r in results if r["verdict"] == "COUNTEREXAMPLE")
    remediated_count = sum(
        1 for r in results if r["verdict"] == "COUNTEREXAMPLE" and (r["real_ce"] or {}).get("status") == "REMEDIATED"
    )
    reproduced_count = sum(
        1 for r in results if r["verdict"] == "COUNTEREXAMPLE" and (r["real_ce"] or {}).get("status") == "REPRODUCED"
    )
    p0_count = sum(1 for r in results if r["severity"] == "P0")
    p1_count = sum(1 for r in results if r["severity"] == "P1")
    p2_count = sum(1 for r in results if r["severity"] == "P2")

    summary = {
        "mode": args.mode,
        "total": len(results),
        "proved": proved_count,
        "counterexample": ce_count,
        "remediated": remediated_count,
        "reproduced": reproduced_count,
        "severity_counts": {"P0": p0_count, "P1": p1_count, "P2": p2_count},
        "all_verified": len(failures) == 0,
        "failures": failures,
        "elapsed_s": total_elapsed,
        "records": results,
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not failures else 1

    print("=" * 112)
    mode_zh = "Phase 2 修复后全量防回归复验（remediated）" if args.mode == "remediated" else "基线缺陷复现核验（baseline）"
    print(f"team-up refactor/v2 隐式不变量形式化验证总览 — {mode_zh}")
    print("=" * 112)
    header = f"{'ID':<14} {'BASELINE':<15} {'SEV':<4} {'STATES':>8}  {'LIVE_CHECK':<13} {'TITLE'}"
    print(header)
    print("-" * 112)
    for item in results:
        if item["verdict"] == "PROVED":
            live_status = "PROVED"
        else:
            live_status = (item["real_ce"] or {}).get("status", "FAILED")
        print(
            f"{item['inv_id']:<14} {item['verdict']:<15} {item['severity']:<4} "
            f"{item['states_explored']:>8}  {live_status:<13} {item['title']}"
        )
    print("-" * 112)
    if args.mode == "remediated":
        print(
            f"Total: {len(results)} | PROVED: {proved_count}/{proved_count} | "
            f"REMEDIATED: {remediated_count}/{ce_count} "
            f"(baseline P0={p0_count}, P1={p1_count}, P2={p2_count}) | Elapsed: {total_elapsed:.2f}s"
        )
    else:
        print(
            f"Total: {len(results)} | PROVED: {proved_count} | REPRODUCED: {reproduced_count}/{ce_count} "
            f"(P0={p0_count}, P1={p1_count}, P2={p2_count}) | Elapsed: {total_elapsed:.2f}s"
        )
    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(f"  - {f}")
        return 1

    if args.mode == "remediated":
        print(f"\nALL {len(results)}/{len(results)} INVARIANTS VERIFIED ({proved_count} PROVED + {remediated_count} REMEDIATED).")
    else:
        print("\nALL PROOFS & REAL-CODE BASELINE COUNTEREXAMPLES VERIFIED SUCCESSFULLY.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
