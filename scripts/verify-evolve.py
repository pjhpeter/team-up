#!/usr/bin/env python3
"""验证基座自动迭代引擎：采集评审/真机/debug/热修教训 → 四道沙盒校验 → 自动生效、退场与跨仓升格。"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Optional, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import verify_base as VB
from hwf_core.io import (
    append_jsonl,
    atomic_write_json,
    file_lock,
    iso_local,
    load_script,
    parse_iso_ts,
    read_json_dict,
    read_jsonl,
)

_SEDIMENT_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:验证沉淀|护栏建议)(?:\*\*)?\s*[：:]\s*(.+)$", re.M)
_REGEX_INLINE_RE = re.compile(r"(?:regex|pattern)\s*[:：]\s*`([^`]+)`", re.I)
_REVERT_RE = re.compile(r"^(?:revert\b|hotfix\b|fix\(hotfix\)|回滚)", re.I)


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout, check=False)


def _run_cmd(cmd: str, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, float]:
    t0 = time.perf_counter()
    try:
        r = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            env=VB.build_command_env(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        return r.returncode, out, round(time.perf_counter() - t0, 2)
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout_s}s", round(time.perf_counter() - t0, 2)


def _slug_id(prefix: str, text: str) -> str:
    core = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:32]
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
    return f"{prefix}_{core}_{h}" if core else f"{prefix}_{h}"


def _dir_prefix(path: str, depth: int = 2) -> str:
    parts = [p for p in path.replace("\\", "/").lstrip("./").split("/") if p]
    if len(parts) <= 1:
        return ""
    return "/".join(parts[: min(depth, len(parts) - 1)])


def _parse_sediment_lines(text: str) -> list[dict[str, Any]]:
    """解析评审/测试报告中的「验证沉淀：模式 ｜ 机械化方式 ｜ 路径 [｜ regex:`...`]」行。"""
    out: list[dict[str, Any]] = []
    for m in _SEDIMENT_RE.finditer(text or ""):
        raw = m.group(1).strip()
        if not raw:
            continue
        parts = [p.strip() for p in re.split(r"\s*[|｜]\s*", raw) if p.strip()]
        summary = parts[0] if parts else raw
        kind = parts[1] if len(parts) >= 2 else "未分类"
        globs_raw = parts[2] if len(parts) >= 3 else ""
        globs = [g.strip().strip("`") for g in re.split(r"[,，\s]+", globs_raw) if g.strip() and ("/" in g or "*" in g or "." in g)]
        rx_m = _REGEX_INLINE_RE.search(raw)
        out.append({
            "raw": raw,
            "summary": summary[:200],
            "kind": kind[:60],
            "globs": globs,
            "pattern": rx_m.group(1).strip() if rx_m else "",
        })
    return out


def _commit_diff(repo: Path, sha: str) -> str:
    if not sha:
        return ""
    r = _git(repo, "-c", "core.quotePath=false", "show", "--format=", "--unified=0", sha)
    return r.stdout[: VB.MAX_DIFF_BYTES] if r.returncode == 0 else ""


def _range_diff(repo: Path, base_sha: str, head_sha: str) -> str:
    if not (base_sha and head_sha):
        return ""
    r = _git(repo, "-c", "core.quotePath=false", "diff", "--unified=0", f"{base_sha}..{head_sha}")
    return r.stdout[: VB.MAX_DIFF_BYTES] if r.returncode == 0 else ""


def _commit_files(repo: Path, sha: str) -> list[str]:
    if not sha:
        return []
    r = _git(repo, "-c", "core.quotePath=false", "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []


def capture_learnings(
    repo: str | Path,
    *,
    task: str = "",
    source: str = "task_wrapup",
    review_files: Sequence[str | Path] = (),
    bad_sha: str = "",
    good_sha: str = "",
    bad_diff: str = "",
    good_diff: str = "",
    test_cmd: str = "",
    pattern: str = "",
    rule_id: str = "",
    globs: Sequence[str] = (),
    message: str = "",
    fix_hint: str = "",
    scope: str = "prod_code",
    state_root: Optional[str | Path] = None,
) -> dict[str, Any]:
    """从任务记录、评审报告、test-evidence 红绿留证或显式样本采集结构化验证学习条目。"""
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    bdir = VB.bases_root(state_root) / ident["slug"]
    bdir.mkdir(parents=True, exist_ok=True)
    learnings_p = bdir / "learnings.jsonl"
    existing_ids = {str(r.get("learning_id") or "") for r in read_jsonl(learnings_p)}

    new_entries: list[dict[str, Any]] = []
    now_s = iso_local()

    def _queue(entry: dict[str, Any]) -> None:
        sig = hashlib.sha256(
            json.dumps(
                {
                    "task": entry.get("task"),
                    "source": entry.get("source"),
                    "summary": entry.get("summary"),
                    "pattern": entry.get("pattern"),
                    "test_cmd": entry.get("test_cmd"),
                    "bad_sha": entry.get("bad_sha"),
                    "good_sha": entry.get("good_sha"),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:12]
        lid = f"lrn-{sig}"
        if lid in existing_ids:
            return
        existing_ids.add(lid)
        new_entries.append({"learning_id": lid, "at": now_s, "repo_id": ident["repo_id"], **entry})

    # 1. Explicit rule / test / diff sample passed via CLI or API
    if pattern or test_cmd or (bad_sha and good_sha) or (bad_diff and good_diff):
        touched_files = _commit_files(root, good_sha) if good_sha else []
        prod_dirs = sorted({d for f in touched_files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
        _queue({
            "task": task,
            "source": source,
            "summary": message or f"显式验证沉淀（{source}）",
            "rule_id": rule_id,
            "pattern": pattern,
            "scope": scope,
            "globs": list(globs),
            "fix_hint": fix_hint,
            "test_cmd": test_cmd,
            "bad_sha": bad_sha,
            "good_sha": good_sha,
            "bad_diff": bad_diff,
            "good_diff": good_diff,
            "prod_dirs": prod_dirs,
            "status": "pending",
        })

    # 2. Scan task directory artifacts automatically (reviews, dev-review-loop bounces, test-evidence, testing reports)
    main_root = Path(ident["main_root"])
    tdir = (main_root / ".hwf/tmp" / task) if task else None
    md_files: list[tuple[str, Path]] = [(source, Path(p).expanduser().resolve()) for p in review_files if Path(p).is_file()]
    bounce_pairs: list[tuple[str, str, str]] = []

    if tdir and tdir.is_dir():
        for rf in sorted(tdir.glob("reviews/*.md")):
            md_files.append(("review", rf))
        for rf in sorted(tdir.glob("loop-*/**/review-r*.md")):
            md_files.append(("review", rf))
        for tf in sorted(tdir.glob("testing/**/*.md")):
            md_files.append(("test_escape", tf))

        # Extract dev-review-loop reject -> pass SHA pairs from review-budget.json
        rb = read_json_dict(tdir / "review-budget.json", strict=False)
        for wt_info in (rb.get("worktrees") or {}).values() if isinstance(rb.get("worktrees"), Mapping) else ():
            hist = wt_info.get("history") if isinstance(wt_info, Mapping) else None
            if not isinstance(hist, list):
                continue
            last_bad = ""
            for h in hist:
                if not isinstance(h, Mapping):
                    continue
                v, sha = str(h.get("verdict") or ""), str(h.get("head_sha") or "")
                if v == "needs_fix" and sha:
                    last_bad = sha
                elif v == "pass" and sha and last_bad and last_bad != sha:
                    bounce_pairs.append((last_bad, sha, str(h.get("run_dir") or "")))
                    last_bad = ""

        # Extract green test-evidence.py runs (especially debug / high-risk fixes!)
        for run_f in sorted(tdir.rglob("run.json")):
            rj = read_json_dict(run_f, strict=False)
            if rj.get("phase") == "green" and rj.get("test_exit_code") == 0 and rj.get("source_unchanged") is True:
                cmd_val = rj.get("command") or rj.get("cmd")
                cmd_str = " ".join(cmd_val) if isinstance(cmd_val, list) else str(cmd_val or "").strip()
                head_s = str(rj.get("head") or "").strip()
                files = _commit_files(root, head_s) if head_s else []
                prod_dirs = sorted({d for f in files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
                if cmd_str and prod_dirs:
                    _queue({
                        "task": task,
                        "source": "debug_fix",
                        "summary": f"回归留证单测绑定（{task}）",
                        "test_cmd": cmd_str,
                        "good_sha": head_s,
                        "prod_dirs": prod_dirs,
                        "globs": [f"{d}/**" for d in prod_dirs],
                        "status": "pending",
                    })

    # Parse 「验证沉淀：...」 lines from review/test markdown reports
    default_bad, default_good = (bounce_pairs[-1][0], bounce_pairs[-1][1]) if bounce_pairs else (bad_sha, good_sha)
    for src_kind, fp in md_files:
        txt = fp.read_text(encoding="utf-8", errors="replace")
        for item in _parse_sediment_lines(txt):
            _queue({
                "task": task,
                "source": src_kind,
                "summary": item["summary"],
                "kind": item["kind"],
                "globs": item["globs"],
                "pattern": item["pattern"],
                "bad_sha": default_bad,
                "good_sha": default_good,
                "report_file": VB.portable_report_path(fp, main_root),
                "prod_dirs": sorted({d for g in item["globs"] if (d := _dir_prefix(g.replace("*", "x")))}),
                "status": "pending",
            })

    # Record directory escape pressure from review bounces even if no explicit sediment line was written
    for b_sha, g_sha, _ in bounce_pairs:
        files = _commit_files(root, g_sha)
        prod_dirs = sorted({d for f in files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
        if prod_dirs:
            _queue({
                "task": task,
                "source": "review_bounce",
                "summary": f"评审打回返修（{b_sha[:8]} -> {g_sha[:8]}）",
                "bad_sha": b_sha,
                "good_sha": g_sha,
                "prod_dirs": prod_dirs,
                "status": "pending",
            })

    if new_entries:
        with file_lock(bdir / "base.lock"):
            VB.save_local_meta(bdir, main_root=str(main_root))
            for e in new_entries:
                append_jsonl(learnings_p, e)
        VB.try_sync_push(state_root=state_root, reason=f"capture: {ident['repo_id']} (+{len(new_entries)})")

    return {
        "ok": True,
        "repo_id": ident["repo_id"],
        "base_dir": str(bdir),
        "captured_count": len(new_entries),
        "entries": new_entries,
    }


def scan_recent_hotfixes(repo: Path, *, days: int = 7) -> dict[str, Any]:
    """扫描主分支近 N 天的回滚/热修提交，输出 7 天逃逸率与目录热点。"""
    ref = "HEAD"
    for cand in ("origin/main", "main", "origin/master", "master", "HEAD"):
        if _git(repo, "rev-parse", "--verify", cand).returncode == 0:
            ref = cand
            break
    r = _git(repo, "log", f"--since={days} days ago", "--no-merges", "--format=%H|%s", ref)
    if r.returncode != 0:
        return {"total_commits": 0, "hotfix_count": 0, "rate": 0.0, "samples": [], "hot_dirs": []}
    lines = [ln for ln in r.stdout.splitlines() if "|" in ln]
    samples: list[dict[str, str]] = []
    dir_hits: Counter[str] = Counter()
    for ln in lines:
        sha, subj = ln.split("|", 1)
        if _REVERT_RE.search(subj.strip()):
            samples.append({"sha": sha[:12], "subject": subj.strip()[:120]})
            for fp in _commit_files(repo, sha):
                if not VB.classify_file(fp)[1] and (d := _dir_prefix(fp)):
                    dir_hits[d] += 1
    total = len(lines)
    return {
        "total_commits": total,
        "hotfix_count": len(samples),
        "rate": round(len(samples) / total, 4) if total else 0.0,
        "samples": samples[:10],
        "hot_dirs": [d for d, _ in dir_hits.most_common(5)],
    }


def evolve_repository(
    repo: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    backtest_limit: int = VB.BACKTEST_COMMITS,
    run_fn: Callable[[str, Path, float], tuple[int, str, float]] = _run_cmd,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """
    执行单仓库自动迭代（决策 2A）：
      1. 绑定验证通过的回归/不变量测试到 on_paths；
      2. 把高频打回/逃逸目录（>=2 次不同任务）晋升为 high_risk_domains；
      3. 对含正则模式的候选规则执行四道沙盒校验：全过即自动生效，未过退回 pending_candidates 待周复盘拍板；
      4. 自动退场误报 >=2 次或满 30 天零命中的旧演进规则。
    """
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    bdir = VB.bases_root(state_root) / ident["slug"]
    manifest_p = bdir / "manifest.yaml"
    if not manifest_p.is_file():
        b_mod = load_script("verify-bootstrap.py", module_name="hwf_verify_bootstrap")
        b_mod.bootstrap_repository(root, state_root=state_root, skip_calibration=True)

    now = now_ts if now_ts is not None else time.time()
    now_s = iso_local(now)
    learnings_p = bdir / "learnings.jsonl"
    rules_p = bdir / "rules.yaml"

    activated_rules: list[dict[str, Any]] = []
    pending_review_rules: list[dict[str, Any]] = []
    bound_tests: list[dict[str, Any]] = []
    promoted_domains: list[str] = []
    retired_rules: list[dict[str, Any]] = []

    with file_lock(bdir / "base.lock"):
        manifest = VB.load_yaml(manifest_p, default={})
        rules_doc = VB.load_yaml(
            rules_p,
            default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": []},
        )
        before_m = VB.clone_plain(manifest)
        before_r = VB.clone_plain(rules_doc)
        rules_list: list[dict[str, Any]] = list(rules_doc.get("rules") or ())
        pending_list: list[dict[str, Any]] = list(rules_doc.get("pending_candidates") or ())
        on_paths: list[dict[str, Any]] = list(manifest.get("on_paths") or ())
        high_risk: list[str] = list(manifest.get("high_risk_domains") or ())

        existing_rule_ids = {str(r.get("id") or "") for r in rules_list if isinstance(r, Mapping)}
        existing_rule_pats = {str(r.get("pattern") or "") for r in rules_list if isinstance(r, Mapping) and r.get("status") == "enforced"}
        existing_pending_ids = {str(r.get("learning_id") or "") for r in pending_list if isinstance(r, Mapping)}
        existing_cmds = {" ".join(str(g.get("cmd") or "").split()) for g in (*on_paths, *(manifest.get("always") or ())) if isinstance(g, Mapping)}

        learnings = read_jsonl(learnings_p)
        processed_ids: set[str] = set()
        dir_tasks: dict[str, set[str]] = {}

        for lrn in learnings:
            if not isinstance(lrn, Mapping):
                continue
            lid = str(lrn.get("learning_id") or "")
            # Track directory failure pressure across distinct tasks
            if lrn.get("source") in ("review", "review_bounce", "test_escape", "debug_fix", "hotfix"):
                tkey = str(lrn.get("task") or lid)
                for d in lrn.get("prod_dirs") or ():
                    if d and not VB.classify_file(f"{d}/x")[1]:
                        dir_tasks.setdefault(str(d), set()).add(tkey)

            if str(lrn.get("status") or "pending") != "pending":
                continue

            # 1. Bind proven targeted regression test command into on_paths
            tcmd = " ".join(str(lrn.get("test_cmd") or "").split())
            if tcmd and tcmd not in existing_cmds:
                rc, out, dur_s = run_fn(tcmd, root, 60.0)
                if rc == 0 and dur_s <= 60.0:
                    globs = list(lrn.get("globs") or ()) or [f"{d}/**" for d in (lrn.get("prod_dirs") or ()) if d] or ["**/*"]
                    gid = _slug_id("evolved_test", f"{lrn.get('task') or ''}_{tcmd}")
                    gate_entry = {
                        "id": gid,
                        "paths": globs,
                        "cmd": tcmd,
                        "timeout_s": 90,
                        "source": f"auto-evolved:{lrn.get('task') or lid}",
                        "fix_hint": f"回归测试失败（来源：{lrn.get('summary') or lid}）",
                        "baseline_duration_s": dur_s,
                    }
                    on_paths.append(gate_entry)
                    existing_cmds.add(tcmd)
                    bound_tests.append(gate_entry)
                    processed_ids.add(lid)
                elif rc != 0:
                    if lid not in existing_pending_ids:
                        pending_list.append({
                            "learning_id": lid,
                            "kind": "test_bind_failed",
                            "summary": lrn.get("summary") or tcmd,
                            "test_cmd": tcmd,
                            "reason": f"回归命令试跑失败（rc={rc}，耗时 {dur_s}s）",
                            "at": now_s,
                        })
                        existing_pending_ids.add(lid)
                    processed_ids.add(lid)

            # 2. Candidate declarative rule -> 4-gate sandbox verify (Decision 2A)
            pat = str(lrn.get("pattern") or "").strip()
            if pat and pat not in existing_rule_pats:
                rid = str(lrn.get("rule_id") or "").strip() or _slug_id("evolved", str(lrn.get("summary") or pat))
                if rid in existing_rule_ids:
                    rid = _slug_id("evolved", f"{rid}_{lid}")
                b_diff = str(lrn.get("bad_diff") or "") or _commit_diff(root, str(lrn.get("bad_sha") or ""))
                g_diff = str(lrn.get("good_diff") or "") or (
                    _range_diff(root, str(lrn.get("bad_sha") or ""), str(lrn.get("good_sha") or ""))
                    if (lrn.get("bad_sha") and lrn.get("good_sha"))
                    else _commit_diff(root, str(lrn.get("good_sha") or ""))
                )
                cand_rule = {
                    "id": rid,
                    "origin": f"{lrn.get('task') or lrn.get('source')}/{lid}",
                    "scope": str(lrn.get("scope") or "prod_code"),
                    "globs": list(lrn.get("globs") or ()),
                    "added_only": True,
                    "pattern": pat,
                    "message": str(lrn.get("summary") or rid),
                    "fix_hint": str(lrn.get("fix_hint") or "按规则说明修复该反模式"),
                    "severity": "error",
                    "protected": False,
                    "created_at": now_s,
                }
                excl = [s for s in (str(lrn.get("bad_sha") or ""),) if s]
                sb = VB.sandbox_verify_rule(
                    root,
                    cand_rule,
                    bad_diff=b_diff,
                    good_diff=g_diff,
                    exclude_shas=excl,
                    backtest_limit=backtest_limit,
                )
                if sb["passed"]:
                    enforced = {
                        **cand_rule,
                        "status": "enforced",
                        "sandbox_verified": {
                            "positive_hit": sb["positive_hit"],
                            "negative_pass": sb["negative_pass"],
                            "backtest_commits": sb["backtest_commits"],
                            "backtest_false_positives": sb["backtest_false_positives"],
                            "latency_ms": sb["latency_ms"],
                            "verified_at": now_s,
                        },
                        "stats": {"evals": 0, "hits": 0, "false_positives": 0, "last_hit_at": ""},
                    }
                    rules_list.append(enforced)
                    existing_rule_ids.add(rid)
                    existing_rule_pats.add(pat)
                    activated_rules.append(enforced)
                else:
                    if lid not in existing_pending_ids:
                        pending_list.append({
                            "learning_id": lid,
                            "kind": "rule_sandbox_rejected",
                            "rule_id": rid,
                            "summary": cand_rule["message"],
                            "pattern": pat,
                            "globs": cand_rule["globs"],
                            "reject_reasons": sb["reject_reasons"],
                            "backtest_samples": sb["backtest_samples"],
                            "at": now_s,
                        })
                        existing_pending_ids.add(lid)
                        pending_review_rules.append(pending_list[-1])
                processed_ids.add(lid)
            elif not tcmd and not pat and lrn.get("source") in ("review", "test_escape"):
                # Prose-only 「验证沉淀」 clue without regex/test_cmd -> surface in retrospect candidates!
                if lid not in existing_pending_ids:
                    pending_list.append({
                        "learning_id": lid,
                        "kind": "manual_guard_candidate",
                        "summary": lrn.get("summary") or "",
                        "suggested_kind": lrn.get("kind") or "",
                        "globs": lrn.get("globs") or [],
                        "task": lrn.get("task") or "",
                        "at": now_s,
                    })
                    existing_pending_ids.add(lid)
                    pending_review_rules.append(pending_list[-1])
                processed_ids.add(lid)

        # 3. Promote hot failure directories (>=2 distinct tasks) into high_risk_domains
        for d, tset in sorted(dir_tasks.items()):
            glob = f"{d}/**"
            if len(tset) >= 2 and glob not in high_risk:
                high_risk.append(glob)
                promoted_domains.append(glob)

        # 4. Auto-retire stale (30d zero-hit) or noisy (>=2 false positives) evolved rules
        for r in rules_list:
            if not isinstance(r, dict) or r.get("status") != "enforced" or r.get("protected"):
                continue
            st = r.get("stats") if isinstance(r.get("stats"), Mapping) else {}
            fps = int(st.get("false_positives") or 0)
            ev = int(st.get("evals") or 0)
            hits = int(st.get("hits") or 0)
            created_ts = parse_iso_ts(str(r.get("created_at") or "")) or now
            age_days = (now - created_ts) / 86400.0
            if fps >= VB.MAX_FALSE_POSITIVES:
                r["status"] = "retired"
                r["retired_at"] = now_s
                r["retired_reason"] = f"auto_retired_false_positive({fps})"
                retired_rules.append({"id": r["id"], "reason": r["retired_reason"]})
            elif age_days >= VB.RETIRE_DAYS and ev >= VB.RETIRE_MIN_EVALS and hits == 0:
                r["status"] = "retired"
                r["retired_at"] = now_s
                r["retired_reason"] = f"auto_retired_zero_hits({ev} evals in {age_days:.0f}d)"
                retired_rules.append({"id": r["id"], "reason": r["retired_reason"]})

        mutated = bool(activated_rules or bound_tests or promoted_domains or retired_rules or pending_review_rules)
        if mutated:
            manifest["on_paths"] = on_paths
            manifest["high_risk_domains"] = high_risk
            manifest["updated_at"] = now_s
            rules_doc["rules"] = rules_list
            rules_doc["pending_candidates"] = pending_list[-50:]
            rules_doc["updated_at"] = now_s
            VB.dump_yaml(manifest_p, manifest)
            VB.dump_yaml(rules_p, rules_doc)
            if activated_rules or bound_tests or promoted_domains or retired_rules:
                VB.record_changelog(
                    bdir,
                    action="auto_evolve",
                    summary=(
                        f"自动迭代：生效规则 +{len(activated_rules)}，绑定回归测试 +{len(bound_tests)}，"
                        f"晋升高危域 +{len(promoted_domains)}，退场 -{len(retired_rules)}"
                    ),
                    before_manifest=before_m,
                    before_rules=before_r,
                    meta={
                        "activated_rules": [r["id"] for r in activated_rules],
                        "bound_tests": [g["id"] for g in bound_tests],
                        "promoted_domains": promoted_domains,
                        "retired_rules": retired_rules,
                    },
                )

        # Mark processed learnings cleanly so they don't re-run every evolution cycle
        if processed_ids and learnings:
            updated_lines = []
            for lrn in learnings:
                if isinstance(lrn, dict) and str(lrn.get("learning_id") or "") in processed_ids:
                    lrn = {**lrn, "status": "processed", "processed_at": now_s}
                updated_lines.append(json.dumps(lrn, ensure_ascii=False))
            from hwf_core.io import atomic_write_text
            atomic_write_text(learnings_p, "\n".join(updated_lines) + "\n")

    if activated_rules or bound_tests or promoted_domains or retired_rules or pending_review_rules or processed_ids:
        VB.try_sync_push(state_root=state_root, reason=f"evolve: {ident['repo_id']}")

    return {
        "ok": True,
        "repo_id": ident["repo_id"],
        "base_dir": str(bdir),
        "activated_rules": [{"id": r["id"], "message": r["message"]} for r in activated_rules],
        "bound_tests": [{"id": g["id"], "cmd": g["cmd"], "paths": g["paths"]} for g in bound_tests],
        "promoted_domains": promoted_domains,
        "retired_rules": retired_rules,
        "pending_for_review": pending_review_rules,
    }


def summarize_repo_base(repo: str | Path, *, state_root: Optional[str | Path] = None, since_ts: float = 0.0) -> dict[str, Any]:
    """生成单个仓库验证基座的信任度与健康摘要（供 CLI status 与 retrospect 看板使用）。"""
    root = Path(repo).expanduser().resolve()
    bdir = VB.base_dir_for(root, state_root=state_root)
    return _summarize_base_dir(bdir, repo_path=root, since_ts=since_ts)


def _summarize_base_dir(bdir: Path, *, repo_path: Optional[Path] = None, since_ts: float = 0.0) -> dict[str, Any]:
    manifest = VB.load_yaml(bdir / "manifest.yaml", default={})
    rules_doc = VB.load_yaml(bdir / "rules.yaml", default={})
    baselines = read_json_dict(bdir / "baselines.json", strict=False)
    tel_rows = read_jsonl(bdir / "telemetry.jsonl")

    in_win = [
        r for r in tel_rows
        if r.get("event") == "gate_run" and (not since_ts or (parse_iso_ts(str(r.get("at") or "")) or 0.0) >= since_ts)
    ]
    first_runs = [r for r in in_win if r.get("first_try")]
    first_pass = sum(1 for r in first_runs if r.get("exit_code") == 0)
    rule_hits: Counter[str] = Counter()
    for r in in_win:
        for rid, cnt in (r.get("rule_hits") or {}).items() if isinstance(r.get("rule_hits"), Mapping) else ():
            rule_hits[str(rid)] += int(cnt or 0)

    rules = [r for r in (rules_doc.get("rules") or ()) if isinstance(r, Mapping)]
    enforced = [r for r in rules if r.get("status") == "enforced"]
    retired = [r for r in rules if r.get("status") == "retired"]
    total_hits = sum(int((r.get("stats") or {}).get("hits") or 0) for r in rules)
    total_fp = sum(int((r.get("stats") or {}).get("false_positives") or 0) for r in rules)

    # Top 3 baseline debt items for bi-weekly weeding list
    debt_items = sorted(
        (
            {"gate_id": gid, "issue_count": int(info.get("issue_count") or 0)}
            for gid, info in (baselines.get("commands") or {}).items()
            if isinstance(info, Mapping) and int(info.get("issue_count") or 0) > 0
        ),
        key=lambda x: x["issue_count"],
        reverse=True,
    )

    mroot = repo_path or VB.load_local_main_root(bdir, manifest)
    hotfix = scan_recent_hotfixes(mroot, days=7) if (mroot and mroot.is_dir()) else {"total_commits": 0, "hotfix_count": 0, "rate": 0.0}

    return {
        "repo_id": str(manifest.get("repo_id") or bdir.name),
        "slug": bdir.name,
        "exists": bool(manifest),
        "detected_stacks": manifest.get("detected_stacks") or [],
        "always_count": len(manifest.get("always") or ()),
        "on_paths_count": len(manifest.get("on_paths") or ()),
        "degraded_count": len(manifest.get("degraded") or ()),
        "high_risk_domains": manifest.get("high_risk_domains") or [],
        "runs_in_window": len(in_win),
        "first_try_runs": len(first_runs),
        "first_pass_rate": round(first_pass / len(first_runs), 3) if first_runs else None,
        "enforced_evolved_rules": len(enforced),
        "retired_evolved_rules": len(retired),
        "pending_candidates": list(rules_doc.get("pending_candidates") or ())[-10:],
        "evolved_hits_total": total_hits,
        "evolved_false_positives_total": total_fp,
        "false_positive_rate": round(total_fp / max(1, total_hits + total_fp), 3) if (total_hits + total_fp) else 0.0,
        "window_rule_hits": dict(rule_hits.most_common(8)),
        "baseline_debt_total": sum(d["issue_count"] for d in debt_items),
        "baseline_debt_top3": debt_items[:3],
        "hotfix_7d": hotfix,
    }


def summarize_all_bases(
    *,
    state_root: Optional[str | Path] = None,
    known_repos: Optional[Mapping[str, str]] = None,
    since_ts: float = 0.0,
) -> dict[str, Any]:
    """汇总全部项目的验证基座健康度、跨仓升格候选与全局信任度看板（供 retrospect.py 调用）。"""
    broot = VB.bases_root(state_root)
    per_repo: list[dict[str, Any]] = []
    pattern_repos: dict[str, set[str]] = {}
    pattern_meta: dict[str, dict[str, Any]] = {}
    covered_slugs: set[str] = set()

    if broot.is_dir():
        for bdir in sorted(p for p in broot.iterdir() if p.is_dir() and not p.name.startswith(".")):
            if not (bdir / "manifest.yaml").is_file():
                continue
            covered_slugs.add(bdir.name)
            summary = _summarize_base_dir(bdir, since_ts=since_ts)
            per_repo.append(summary)
            rules_doc = VB.load_yaml(bdir / "rules.yaml", default={})
            for r in rules_doc.get("rules") or ():
                if isinstance(r, Mapping) and r.get("status") == "enforced" and (pat := str(r.get("pattern") or "").strip()):
                    pattern_repos.setdefault(pat, set()).add(summary["repo_id"])
                    pattern_meta.setdefault(pat, {"id": r.get("id"), "message": r.get("message"), "scope": r.get("scope")})

    uncovered: list[str] = []
    for proj, rstr in (known_repos or {}).items():
        if not rstr or not Path(rstr).is_dir():
            continue
        slug = VB.repo_identity(rstr)["slug"]
        if slug not in covered_slugs:
            uncovered.append(proj)

    cross_repo_candidates = [
        {"pattern": pat, "repos": sorted(rset), **pattern_meta[pat]}
        for pat, rset in pattern_repos.items()
        if len(rset) >= 2
    ]

    first_runs = sum(x["first_try_runs"] for x in per_repo)
    first_passes = sum(round((x["first_pass_rate"] or 0.0) * x["first_try_runs"]) for x in per_repo)
    total_active = len(per_repo) + len(uncovered)
    return {
        "bases_count": len(per_repo),
        "uncovered_repos": uncovered,
        "coverage_rate": round(len(per_repo) / total_active, 3) if total_active else 1.0,
        "overall_first_pass_rate": round(first_passes / first_runs, 3) if first_runs else None,
        "total_enforced_evolved_rules": sum(x["enforced_evolved_rules"] for x in per_repo),
        "total_pending_candidates": sum(len(x["pending_candidates"]) for x in per_repo),
        "total_baseline_debt": sum(x["baseline_debt_total"] for x in per_repo),
        "cross_repo_promotion_candidates": cross_repo_candidates,
        "repos": per_repo,
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("capture", help="采集任务/评审/真机/debug 验证学习线索")
    for fl, kw in (
        ("--repo", {"default": "."}), ("--task", {"default": ""}), ("--source", {"default": "task_wrapup"}),
        ("--review-file", {"action": "append", "default": []}), ("--bad-sha", {"default": ""}),
        ("--good-sha", {"default": ""}), ("--test-cmd", {"default": ""}), ("--pattern", {"default": ""}),
        ("--rule-id", {"default": ""}), ("--glob", {"action": "append", "default": []}),
        ("--message", {"default": ""}), ("--fix-hint", {"default": ""}), ("--scope", {"default": "prod_code"}),
        ("--state-dir", {"default": None}), ("--json", {"action": "store_true"}),
    ):
        pc.add_argument(fl, **kw)

    pe = sub.add_parser("evolve", help="对指定仓库执行自动迭代与四道沙盒校验")
    for fl, kw in (
        ("--repo", {"default": "."}), ("--state-dir", {"default": None}),
        ("--backtest-commits", {"type": int, "default": VB.BACKTEST_COMMITS}),
        ("--json", {"action": "store_true"}),
    ):
        pe.add_argument(fl, **kw)

    ps = sub.add_parser("status", help="查看仓库或全局验证基座信任度看板")
    ps.add_argument("--repo", default="", help="留空则汇总全部仓库")
    ps.add_argument("--state-dir", default=None)
    ps.add_argument("--json", action="store_true")

    pr = sub.add_parser("rollback", help="一键回滚验证基座到上一快照")
    pr.add_argument("--repo", default=".")
    pr.add_argument("--steps", type=int, default=1)
    pr.add_argument("--state-dir", default=None)
    pr.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "capture":
            res = capture_learnings(
                a.repo,
                task=a.task,
                source=a.source,
                review_files=a.review_file,
                bad_sha=a.bad_sha,
                good_sha=a.good_sha,
                test_cmd=a.test_cmd,
                pattern=a.pattern,
                rule_id=a.rule_id,
                globs=a.glob,
                message=a.message,
                fix_hint=a.fix_hint,
                scope=a.scope,
                state_root=a.state_dir,
            )
        elif a.cmd == "evolve":
            res = evolve_repository(a.repo, state_root=a.state_dir, backtest_limit=a.backtest_commits)
        elif a.cmd == "status":
            res = (
                summarize_repo_base(a.repo, state_root=a.state_dir)
                if a.repo
                else summarize_all_bases(state_root=a.state_dir)
            )
        else:
            res = VB.rollback_base(a.repo, steps=a.steps, state_root=a.state_dir)
            VB.try_sync_push(state_root=a.state_dir, reason=f"rollback: {Path(a.repo).name}")
    except Exception as exc:  # noqa: BLE001
        print(f"verify-evolve error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
