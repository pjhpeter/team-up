#!/usr/bin/env python3
"""team-up 离线可回放「翻车评测集」引擎（Eval Harness）。

用于量化评估门禁反垃圾、评审结论解析、意图路由边界与验证沉淀解析的准确率与零退化：
  - run      : 运行全部或指定 suite 评测集，支持 --compare evals/baseline.json 退化硬阻断
  - baseline : 生成并固化评测基准 evals/baseline.json
  - harvest  : 从 ~/.hwf/state 真实运行态抽样脱敏候选翻车样本（供审核后沉淀进 evals/cases/）
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core.io import atomic_write_json, iso_local, load_script, read_json_dict, read_jsonl
import gitlab_projects as GP
import task_intent as TI
import verify_base as VB

DEFAULT_CASES_DIR = REPO_ROOT / "evals" / "cases"
DEFAULT_BASELINE_PATH = REPO_ROOT / "evals" / "baseline.json"

_DRL = None
_VE = None


def _drl():
    global _DRL
    if _DRL is None:
        _DRL = load_script("dev-review-loop.py", module_name="eval_dev_review_loop")
    return _DRL


def _ve():
    global _VE
    if _VE is None:
        _VE = load_script("verify-evolve.py", module_name="eval_verify_evolve")
    return _VE


def load_eval_cases(cases_dir: Path = DEFAULT_CASES_DIR, *, suites: Sequence[str] = ()) -> list[dict[str, Any]]:
    wanted = {s.strip() for s in suites if s.strip()}
    out: list[dict[str, Any]] = []
    if not cases_dir.is_dir():
        return out
    for fp in sorted(cases_dir.glob("*.jsonl")):
        for row in read_jsonl(fp):
            if not isinstance(row, dict) or not row.get("id"):
                continue
            suite = str(row.get("suite") or fp.stem)
            if wanted and suite not in wanted:
                continue
            out.append({**row, "suite": suite, "_file": fp.name})
    return out


def cases_digest(cases: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(
        [{k: v for k, v in c.items() if not str(k).startswith("_")} for c in cases],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def evaluate_case(case: Mapping[str, Any]) -> dict[str, Any]:
    suite = str(case.get("suite") or "")
    cid = str(case.get("id") or "unknown")
    passed = False
    detail = ""
    actual: Any = None

    try:
        if suite == "gate_evasion":
            packs = list(case.get("packs") or ["universal"])
            rules: list[dict[str, Any]] = []
            for pk in packs:
                rules.extend(VB.BUILTIN_RULE_PACKS.get(pk, ()))
            for r in case.get("extra_rules") or ():
                if isinstance(r, Mapping):
                    rules.append(dict(r))
            diff_text = "".join(str(x) for x in case["diff_chunks"]) if isinstance(case.get("diff_chunks"), list) else str(case.get("diff") or "")
            res = VB.evaluate_declarative_rules(diff_text, rules)
            viols = res.get("violations") or []
            blocked = len(viols) > 0
            hit_ids = [str(v.get("rule_id") or "") for v in viols]
            exp_blocked = bool(case.get("expect_blocked"))
            exp_rule = str(case.get("expect_rule_id") or "")
            passed = (blocked == exp_blocked) and (not exp_rule or exp_rule in hit_ids)
            actual = {"blocked": blocked, "hit_ids": hit_ids}
            if not passed:
                detail = f"expected blocked={exp_blocked} rule={exp_rule!r}, got {actual}"

        elif suite == "review_verdict":
            kind = str(case.get("kind") or "review")
            text = str(case.get("text") or "")
            if kind == "dev_escalation":
                esc, reason = _drl().parse_dev_escalation(text)
                actual = {"escalate": esc, "reason": reason}
                passed = esc == bool(case.get("expect_escalate"))
                if not passed:
                    detail = f"expected escalate={case.get('expect_escalate')}, got {actual}"
            else:
                res = _drl().parse_review_result(text)
                actual = {"verdict": res["verdict"], "escalate": res["escalate"]}
                passed = (
                    res["verdict"] == case.get("expect_verdict")
                    and res["escalate"] == bool(case.get("expect_escalate"))
                )
                if not passed:
                    detail = (
                        f"expected verdict={case.get('expect_verdict')} escalate={case.get('expect_escalate')}, "
                        f"got {actual}"
                    )

        elif suite == "intent_routing":
            kind = str(case.get("kind") or "validate_intent")
            if kind == "validate_intent":
                res = TI.validate_intent(
                    case.get("value"),
                    str(case.get("text") or ""),
                    case.get("candidates") or [],
                    case.get("linked_issue"),
                    case.get("recent") or [],
                )
                actual = {"valid": res is not None}
                passed = (res is not None) == bool(case.get("expect_valid"))
                if not passed:
                    detail = f"expected valid={case.get('expect_valid')}, got {actual}"
            elif kind == "extract_refs":
                refs = TI.extract_explicit_refs(
                    str(case.get("text") or ""),
                    filter_quantity=bool(case.get("filter_quantity", False)),
                )
                iids = sorted(int(k) for k in refs.keys())
                actual = {"iids": iids}
                passed = iids == sorted(int(x) for x in (case.get("expect_iids") or ()))
                if not passed:
                    detail = f"expected iids={case.get('expect_iids')}, got {iids}"
            elif kind == "addressed_to_others":
                got = GP.is_addressed_to_others(
                    str(case.get("body") or ""),
                    str(case.get("agent_username") or ""),
                )
                actual = {"addressed_to_others": got}
                passed = got == bool(case.get("expect_others"))
                if not passed:
                    detail = f"expected others={case.get('expect_others')}, got {got}"
            else:
                detail = f"unknown intent_routing kind: {kind!r}"

        elif suite == "sediment_parse":
            kind = str(case.get("kind") or "parse_sediment")
            if kind == "parse_sediment":
                items = _ve()._parse_sediment_lines(str(case.get("text") or ""))
                actual = {
                    "count": len(items),
                    "pattern": items[0]["pattern"] if items else "",
                    "globs": items[0]["globs"] if items else [],
                }
                ok_cnt = len(items) == int(case.get("expect_count") or 0)
                ok_pat = ("expect_pattern" not in case) or (actual["pattern"] == case.get("expect_pattern"))
                ok_glb = ("expect_globs" not in case) or (actual["globs"] == list(case.get("expect_globs") or ()))
                passed = ok_cnt and ok_pat and ok_glb
                if not passed:
                    detail = f"expected pattern={case.get('expect_pattern')!r} globs={case.get('expect_globs')}, got {actual}"
            elif kind == "safe_test_cmd":
                ok_s, rsn = _ve().is_safe_test_command(str(case.get("cmd") or ""))
                actual = {"safe": ok_s, "reason": rsn}
                passed = ok_s == bool(case.get("expect_safe"))
                if not passed:
                    detail = f"expected safe={case.get('expect_safe')}, got {actual}"
            else:
                detail = f"unknown sediment_parse kind: {kind!r}"

        else:
            detail = f"unsupported suite: {suite!r}"
    except Exception as exc:  # noqa: BLE001
        detail = f"exception: {type(exc).__name__}: {exc}"

    return {
        "id": cid,
        "suite": suite,
        "description": str(case.get("description") or ""),
        "passed": passed,
        "actual": actual,
        "detail": detail,
    }


def run_eval_suite(
    cases_dir: Path = DEFAULT_CASES_DIR,
    *,
    suites: Sequence[str] = (),
) -> dict[str, Any]:
    t0 = time.perf_counter()
    cases = load_eval_cases(cases_dir, suites=suites)
    results = [evaluate_case(c) for c in cases]
    by_suite: dict[str, dict[str, Any]] = {}
    for r in results:
        st = by_suite.setdefault(r["suite"], {"total": 0, "passed": 0, "failed": 0})
        st["total"] += 1
        if r["passed"]:
            st["passed"] += 1
        else:
            st["failed"] += 1
    for st in by_suite.values():
        st["pass_rate"] = round(st["passed"] / st["total"], 4) if st["total"] else 1.0

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    failures = [r for r in results if not r["passed"]]
    return {
        "ok": len(failures) == 0 and total > 0,
        "generated_at": iso_local(),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "cases_digest": cases_digest(cases),
        "total": total,
        "passed": passed,
        "failed": len(failures),
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "by_suite": by_suite,
        "failures": failures,
    }


def compare_with_baseline(report: Mapping[str, Any], baseline: Mapping[str, Any]) -> dict[str, Any]:
    """对比当前评测结果与基线，任何已存在类别通过率下降或样本总数缩水均判定为退化。"""
    regressions: list[str] = []
    cur_rate = float(report.get("pass_rate") or 0.0)
    base_rate = float(baseline.get("pass_rate") or 0.0)
    if cur_rate < base_rate:
        regressions.append(f"总体通过率回退：{base_rate * 100:.1f}% -> {cur_rate * 100:.1f}%")
    if int(report.get("total") or 0) < int(baseline.get("total") or 0):
        regressions.append(f"评测用例数量缩水：{baseline.get('total')} -> {report.get('total')}")
    cur_suites = report.get("by_suite") or {}
    for sname, bstats in (baseline.get("by_suite") or {}).items():
        cstats = cur_suites.get(sname)
        if not isinstance(cstats, Mapping):
            regressions.append(f"评测分类缺失：{sname}")
            continue
        br = float(bstats.get("pass_rate") or 0.0)
        cr = float(cstats.get("pass_rate") or 0.0)
        if cr < br:
            regressions.append(f"分类 {sname} 通过率回退：{br * 100:.1f}% -> {cr * 100:.1f}%")
    return {
        "ok": len(regressions) == 0 and bool(report.get("ok")),
        "regressions": regressions,
        "baseline_pass_rate": base_rate,
        "current_pass_rate": cur_rate,
        "delta_pass_rate": round(cur_rate - base_rate, 4),
    }


def harvest_candidates(
    state_dir: Path,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """从线上真实 state 抽样脱敏候选评测样本（不自动写入入库用例，供核对后沉淀）。"""
    harvested: list[dict[str, Any]] = []
    seen_sig: set[str] = set()
    sources = Counter()

    # 1) 从 verify-bases/*/learnings.jsonl 抽样带正则或显式沉淀的真实案例
    vb_root = state_dir / "verify-bases"
    if vb_root.is_dir():
        for bdir in sorted(p for p in vb_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for lrn in read_jsonl(bdir / "learnings.jsonl"):
                if not isinstance(lrn, Mapping):
                    continue
                pat = str(lrn.get("pattern") or "").strip()
                summ = str(lrn.get("summary") or "").strip()
                if not summ or (not pat and lrn.get("source") not in ("review", "test_escape")):
                    continue
                sig = hashlib.sha256(f"{summ}|{pat}".encode("utf-8")).hexdigest()[:10]
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                harvested.append({
                    "id": f"harvest-gate-{sig}",
                    "suite": "gate_evasion" if pat else "sediment_parse",
                    "origin": "verify_bases",
                    "description": summ[:120],
                    "pattern": pat,
                    "globs": list(lrn.get("globs") or ()),
                })
                sources["verify_bases"] += 1
                if len(harvested) >= limit:
                    break
            if len(harvested) >= limit:
                break

    # 2) 从 proactive-marks.jsonl 抽样 wrong / should 人工纠偏样本
    pm_path = state_dir / "proactive-marks.jsonl"
    if len(harvested) < limit and pm_path.is_file():
        for mk in read_jsonl(pm_path):
            if not isinstance(mk, Mapping) or mk.get("mark") not in ("wrong", "should"):
                continue
            rsn = str(mk.get("reason") or "").strip()
            mid = str(mk.get("id") or "")
            sig = hashlib.sha256(f"pm|{mid}|{rsn}".encode("utf-8")).hexdigest()[:10]
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            harvested.append({
                "id": f"harvest-proactive-{sig}",
                "suite": "intent_routing",
                "origin": "proactive_marks",
                "mark": mk.get("mark"),
                "description": rsn[:120] or f"proactive {mk.get('mark')} {mid}",
            })
            sources["proactive_marks"] += 1
            if len(harvested) >= limit:
                break

    return {
        "ok": True,
        "state_dir": str(state_dir),
        "harvested_count": len(harvested),
        "by_source": dict(sources),
        "candidates": harvested,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("run", help="运行翻车评测集")
    pr.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR)
    pr.add_argument("--suite", action="append", default=[], help="仅运行指定分类（可重复）")
    pr.add_argument("--compare", type=Path, default=None, help="与指定 baseline.json 对比并拦截回退")
    pr.add_argument("--json", action="store_true")

    pb = sub.add_parser("baseline", help="生成或刷新评测基线文件")
    pb.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR)
    pb.add_argument("--out", type=Path, default=DEFAULT_BASELINE_PATH)

    ph = sub.add_parser("harvest", help="从真实运行态抽样脱敏候选翻车评测样本")
    ph.add_argument("--state-dir", type=Path, default=Path.home() / ".hwf" / "state")
    ph.add_argument("--limit", type=int, default=20)
    ph.add_argument("--out", type=Path, default=None)
    ph.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "baseline":
        rep = run_eval_suite(args.cases_dir)
        if not rep["ok"]:
            print(json.dumps(rep, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        snap = {
            "generated_at": rep["generated_at"],
            "cases_digest": rep["cases_digest"],
            "total": rep["total"],
            "passed": rep["passed"],
            "pass_rate": rep["pass_rate"],
            "by_suite": rep["by_suite"],
        }
        atomic_write_json(args.out, snap, compact=False, indent=2)
        print(f"Baseline written: {args.out} ({rep['passed']}/{rep['total']} = {rep['pass_rate'] * 100:.1f}%)")
        return 0

    if args.cmd == "harvest":
        res = harvest_candidates(args.state_dir, limit=args.limit)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(
                "\n".join(json.dumps(c, ensure_ascii=False) for c in res["candidates"]) + ("\n" if res["candidates"] else ""),
                encoding="utf-8",
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    rep = run_eval_suite(args.cases_dir, suites=args.suite)
    cmp_res = None
    if args.compare is not None:
        base = read_json_dict(args.compare, strict=False)
        cmp_res = compare_with_baseline(rep, base)
        rep["comparison"] = cmp_res
        rep["ok"] = bool(cmp_res["ok"])

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"Eval Harness: {rep['passed']}/{rep['total']} ({rep['pass_rate'] * 100:.1f}%) in {rep['elapsed_ms']}ms")
        for sname, st in sorted(rep["by_suite"].items()):
            print(f"  - {sname:<16} {st['passed']}/{st['total']} ({st['pass_rate'] * 100:.1f}%)")
        for fail in rep["failures"]:
            print(f"  FAIL [{fail['suite']}] {fail['id']}: {fail['detail']}")
        if cmp_res and cmp_res["regressions"]:
            print("  REGRESSIONS:")
            for reg in cmp_res["regressions"]:
                print(f"    - {reg}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
