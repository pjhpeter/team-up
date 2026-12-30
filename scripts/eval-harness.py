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
import re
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


def _per_case_digests(cases: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for c in cases:
        cid = str(c.get("id") or "").strip()
        if not cid:
            continue
        clean = {k: v for k, v in c.items() if not str(k).startswith("_")}
        raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        out[cid] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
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
        "case_digests": _per_case_digests(cases),
        "total": total,
        "passed": passed,
        "failed": len(failures),
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "by_suite": by_suite,
        "failures": failures,
    }


def compare_with_baseline(report: Mapping[str, Any], baseline: Mapping[str, Any]) -> dict[str, Any]:
    """对比当前评测结果与基线：拦截通过率回退、样本缩水及静默修改/删减旧基线用例。"""
    regressions: list[str] = []
    warnings: list[str] = []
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

    base_digest = str(baseline.get("cases_digest") or "").strip()
    cur_digest = str(report.get("cases_digest") or "").strip()
    digest_changed = bool(base_digest and cur_digest and base_digest != cur_digest)
    base_map = baseline.get("case_digests") if isinstance(baseline.get("case_digests"), Mapping) else None
    cur_map = report.get("case_digests") if isinstance(report.get("case_digests"), Mapping) else None

    added_cases: list[str] = []
    removed_cases: list[str] = []
    modified_cases: list[str] = []
    if base_map is not None and cur_map is not None:
        added_cases = sorted(set(cur_map) - set(base_map))
        removed_cases = sorted(set(base_map) - set(cur_map))
        modified_cases = sorted(cid for cid in (set(base_map) & set(cur_map)) if base_map[cid] != cur_map[cid])
        if removed_cases:
            regressions.append(f"基线用例被删除（需单独审阅）：{', '.join(removed_cases[:10])}")
        if modified_cases:
            regressions.append(f"既有基线用例内容/期望被修改（需单独审阅并刷新基线）：{', '.join(modified_cases[:10])}")
        if added_cases:
            warnings.append(f"新增评测用例 {len(added_cases)} 条：{', '.join(added_cases[:10])}")
    elif digest_changed:
        # 旧版 baseline.json 尚未存 case_digests 时，若总数未增加却改了摘要，直接拦检防静默篡改用例期望
        if int(report.get("total") or 0) <= int(baseline.get("total") or 0):
            regressions.append(f"基线用例摘要变更且总量未增（{base_digest} -> {cur_digest}），请核查是否修改或替换了旧用例")
        else:
            warnings.append(f"基线用例摘要变更（{base_digest} -> {cur_digest}，总量增加），建议刷新 baseline.json")

    return {
        "ok": len(regressions) == 0 and bool(report.get("ok")),
        "regressions": regressions,
        "warnings": warnings,
        "digest_changed": digest_changed,
        "case_changes": {
            "added": added_cases,
            "removed": removed_cases,
            "modified": modified_cases,
        },
        "baseline_pass_rate": base_rate,
        "current_pass_rate": cur_rate,
        "delta_pass_rate": round(cur_rate - base_rate, 4),
    }


def _redact_harvest_text(text: str, max_len: int = 140) -> str:
    s = str(text or "")
    s = re.sub(r"(?i)(?:Bearer\s+|glpat-|sk-|ghp_|xox[baprs]-)[A-Za-z0-9._-]{6,}", "[REDACTED]", s)
    s = re.sub(r"/Users/[^/\s]+", "/Users/<user>", s)
    return " ".join(s.split())[:max_len]


def harvest_candidates(
    state_dir: Path,
    *,
    limit: int = 20,
    repo_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """从线上真实 state 与交付轨迹抽样脱敏候选评测样本（分源限额防单一来源占满，供审核后沉淀）。"""
    harvested: list[dict[str, Any]] = []
    seen_sig: set[str] = set()
    sources: Counter[str] = Counter()
    per_source_cap = max(2, (limit + 2) // 3)

    # 1) 从 verify-bases/*/learnings.jsonl 抽样带正则或评审/逃逸线索，并从 telemetry.jsonl 抽样门禁环境故障
    vb_root = state_dir / "verify-bases"
    if vb_root.is_dir():
        for bdir in sorted(p for p in vb_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for lrn in read_jsonl(bdir / "learnings.jsonl"):
                if sources["verify_bases"] >= per_source_cap or len(harvested) >= limit:
                    break
                if not isinstance(lrn, Mapping):
                    continue
                pat = str(lrn.get("pattern") or "").strip()
                summ = _redact_harvest_text(str(lrn.get("summary") or "").strip(), 120)
                src_l = str(lrn.get("source") or "")
                if not summ or (not pat and src_l not in ("review", "test_escape")):
                    continue
                sig = hashlib.sha256(f"{summ}|{pat}".encode("utf-8")).hexdigest()[:10]
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                harvested.append({
                    "id": f"harvest-gate-{sig}",
                    "suite": "gate_evasion" if pat else "sediment_parse",
                    "origin": "verify_bases",
                    "description": summ,
                    "pattern": pat,
                    "globs": list(lrn.get("globs") or ()),
                })
                sources["verify_bases"] += 1
            for tel in reversed(read_jsonl(bdir / "telemetry.jsonl")[-200:]):
                if sources["gate_env_errors"] >= per_source_cap or len(harvested) >= limit:
                    break
                if not isinstance(tel, Mapping) or tel.get("event") != "gate_run":
                    continue
                errs = tel.get("cmd_env_errors") or ()
                if not errs:
                    continue
                key_s = f"{bdir.name}|{','.join(str(x) for x in errs)}|{tel.get('task') or ''}"
                sig = hashlib.sha256(key_s.encode("utf-8")).hexdigest()[:10]
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                harvested.append({
                    "id": f"harvest-env-{sig}",
                    "suite": "gate_evasion",
                    "origin": "gate_env_errors",
                    "repo_slug": bdir.name,
                    "description": _redact_harvest_text(f"门禁环境故障：{','.join(str(x) for x in errs)}"),
                })
                sources["gate_env_errors"] += 1

    # 2) 从业务仓 .hwf/tmp/*/review-budget.json 抽样连续打回/升级真实轨迹
    for rroot in repo_roots:
        tmp_dir = Path(rroot) / ".hwf" / "tmp"
        if not tmp_dir.is_dir():
            continue
        for tdir in sorted(p for p in tmp_dir.iterdir() if p.is_dir()):
            if sources["review_bounces"] >= per_source_cap or len(harvested) >= limit:
                break
            rb = read_json_dict(tdir / "review-budget.json", strict=False)
            wts = rb.get("worktrees") if isinstance(rb.get("worktrees"), Mapping) else {}
            for wt_info in wts.values():
                if not isinstance(wt_info, Mapping):
                    continue
                for h in wt_info.get("history") or ():
                    if sources["review_bounces"] >= per_source_cap or len(harvested) >= limit:
                        break
                    if not isinstance(h, Mapping):
                        continue
                    if not (h.get("escalate") or h.get("verdict") == "needs_fix"):
                        continue
                    rsn = _redact_harvest_text(str(h.get("escalation_reason") or h.get("verdict") or ""))
                    sig = hashlib.sha256(f"rb|{tdir.name}|{h.get('head_sha') or ''}|{rsn}".encode("utf-8")).hexdigest()[:10]
                    if sig in seen_sig:
                        continue
                    seen_sig.add(sig)
                    harvested.append({
                        "id": f"harvest-review-{sig}",
                        "suite": "review_verdict",
                        "origin": "review_bounces",
                        "task_id": tdir.name,
                        "escalated": bool(h.get("escalate")),
                        "description": rsn or f"评审返修/升级（{tdir.name}）",
                    })
                    sources["review_bounces"] += 1

    # 3) 从 proactive-marks.jsonl 抽样 wrong / should 人工纠偏样本
    pm_path = state_dir / "proactive-marks.jsonl"
    if len(harvested) < limit and pm_path.is_file():
        for mk in read_jsonl(pm_path):
            if len(harvested) >= limit:
                break
            if not isinstance(mk, Mapping) or mk.get("mark") not in ("wrong", "should"):
                continue
            rsn = _redact_harvest_text(str(mk.get("reason") or "").strip(), 120)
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
                "description": rsn or f"proactive {mk.get('mark')} {mid}",
            })
            sources["proactive_marks"] += 1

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
            "case_digests": rep["case_digests"],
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
