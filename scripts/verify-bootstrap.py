#!/usr/bin/env python3
"""自动创建、实跑定标与升格入仓项目验证基座（对任意技术栈仓库零配置开箱即用）。"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Optional

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import verify_base as VB
from hwf_core.io import atomic_write_json, file_lock, iso_local, read_json_dict

_PLACEHOLDER_RE = re.compile(r"\{[a-z_]+\}")


def _run_shell(cmd: str, cwd: Path, timeout_s: float) -> tuple[int, str, float, bool]:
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
        return r.returncode, out, round(time.perf_counter() - t0, 2), False
    except subprocess.TimeoutExpired as exc:
        out = (str(exc.stdout or "") + "\n" + str(exc.stderr or "")).strip()
        return 124, f"timeout after {timeout_s}s\n{out}".strip(), round(time.perf_counter() - t0, 2), True


def _current_head(repo: Path) -> str:
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def _calibrate_candidate(
    repo: Path,
    cand: Mapping[str, Any],
    *,
    is_always: bool,
    run_fn: Callable[[str, Path, float], tuple[int, str, float, bool]],
    skip_dry_run: bool = False,
    explicit_timeout_s: Optional[float] = None,
) -> tuple[str, dict[str, Any], Optional[dict[str, Any]], bool, bool]:
    """
    在干净基线上试跑单条候选检查并分类：
      - 'always': 绿灯且 <= ALWAYS_BUDGET_S（或套用单向棘轮且耗时达标）
      - 'on_paths': 含路径占位符，或试跑耗时 > ALWAYS_BUDGET_S，或本就属于路径门禁
      - 'degraded': 缺环境依赖 / CI 专用凭据缺失 / 超时无法在基线完成
    返回 (bucket, gate_entry, ratchet_baseline_or_None, env_failed, ci_only_env)
    """
    entry = dict(cand)
    cmd = str(entry.get("cmd") or "")
    has_placeholder = bool(_PLACEHOLDER_RE.search(cmd))
    if skip_dry_run or has_placeholder:
        bucket = "on_paths" if (not is_always or has_placeholder) else "always"
        if bucket == "on_paths" and not entry.get("paths"):
            entry["paths"] = ["**/*"]
        entry["calibrated"] = "placeholder-deferred" if has_placeholder else "skipped"
        return bucket, entry, None, False, False

    budget = VB.ALWAYS_BUDGET_S if is_always else VB.ON_PATHS_BUDGET_S
    run_timeout = (
        float(explicit_timeout_s)
        if (explicit_timeout_s is not None and explicit_timeout_s > 0)
        else min(float(entry.get("timeout_s") or budget), budget)
    )
    rc, out, dur_s, timed_out = run_fn(cmd, repo, run_timeout)
    entry["baseline_duration_s"] = dur_s
    if timed_out:
        return "degraded", {**entry, "reason": f"基线试跑超时（>{run_timeout:.0f}s）"}, None, False, False
    if rc == 0:
        entry["calibrated"] = "clean"
        if is_always and dur_s <= VB.ALWAYS_BUDGET_S:
            return "always", entry, None, False, False
        if not entry.get("paths"):
            entry["paths"] = ["**/*"]
        return "on_paths", entry, None, False, False

    if VB.is_environment_error(rc, out):
        snippet = next((ln.strip() for ln in out.splitlines() if ln.strip()), f"exit={rc}")[:200]
        if VB.is_ci_only_environment_error(rc, out):
            return "degraded", {**entry, "reason": f"依赖 CI 专用环境变量（仅在 CI 流水线执行）：{snippet}"}, None, True, True
        return "degraded", {**entry, "reason": f"环境/依赖缺失：{snippet}"}, None, True, False

    # Baseline already has legacy issues -> engage single-direction ratchet (Decision 3A)!
    fps = VB.extract_issue_fingerprints(out, returncode=rc)
    baseline_record = {
        "baseline_sha": _current_head(repo),
        "baseline_exit_code": rc,
        "issue_count": sum(fps.values()),
        "fingerprints": dict(fps),
        "captured_at": iso_local(),
        "mode": "ratchet",
    }
    entry["ratchet"] = True
    entry["calibrated"] = "ratchet"
    if is_always and dur_s <= VB.ALWAYS_BUDGET_S:
        return "always", entry, baseline_record, False, False
    if not entry.get("paths"):
        entry["paths"] = ["**/*"]
    return "on_paths", entry, baseline_record, False, False


def bootstrap_repository(
    repo: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    force: bool = False,
    dry_run: bool = False,
    skip_calibration: bool = False,
    run_fn: Callable[[str, Path, float], tuple[int, str, float, bool]] = _run_shell,
) -> dict[str, Any]:
    """自动为任意项目创建或增量刷新确定性验证基座（幂等、防覆盖已有演进项）。"""
    root = Path(repo).expanduser().resolve()
    probe = VB.probe_repository(root)
    bdir = VB.bases_root(state_root) / probe["slug"]
    manifest_p = bdir / "manifest.yaml"
    rules_p = bdir / "rules.yaml"
    baselines_p = bdir / "baselines.json"

    existing_manifest = VB.load_yaml(manifest_p, default={}) if manifest_p.is_file() else {}
    existing_rules = VB.load_yaml(rules_p, default={}) if rules_p.is_file() else {}
    existing_baselines = read_json_dict(baselines_p, strict=False) if baselines_p.is_file() else {}

    if (
        not force
        and existing_manifest
        and existing_manifest.get("stack_fingerprint") == probe["stack_fingerprint"]
    ):
        return {
            "status": "up_to_date",
            "changed": False,
            "repo_id": probe["repo_id"],
            "slug": probe["slug"],
            "base_dir": str(bdir),
            "detected_stacks": existing_manifest.get("detected_stacks") or probe["detected_stacks"],
            "always_count": len(existing_manifest.get("always") or ()),
            "on_paths_count": len(existing_manifest.get("on_paths") or ()),
            "degraded_count": len(existing_manifest.get("degraded") or ()),
        }

    always_final: list[dict[str, Any]] = []
    on_paths_final: list[dict[str, Any]] = []
    degraded_final: list[dict[str, Any]] = []
    cmd_baselines: dict[str, Any] = dict(existing_baselines.get("commands") or {})

    # 刷新时保留此前已验证有效（clean 或带有效指纹的 ratchet）的门禁，避免子进程瞬时缺 PATH 把有效门禁误打进 degraded。
    prev_verified: dict[str, tuple[str, dict[str, Any]]] = {}
    prev_cmd_baselines = existing_baselines.get("commands") if isinstance(existing_baselines.get("commands"), Mapping) else {}
    for b_name in ("always", "on_paths"):
        for prev_g in existing_manifest.get(b_name) or ():
            if not (isinstance(prev_g, Mapping) and (gid := str(prev_g.get("id") or ""))):
                continue
            cal = str(prev_g.get("calibrated") or "")
            pb = prev_cmd_baselines.get(gid) if isinstance(prev_cmd_baselines.get(gid), Mapping) else {}
            valid_ratchet = (
                cal == "ratchet"
                and not VB.is_env_error_baseline(pb)
                and (
                    int(pb.get("issue_count") or 0) > 0
                    or bool(isinstance(pb.get("fingerprints"), Mapping) and pb.get("fingerprints"))
                    or bool(pb.get("tightened_at"))
                )
            )
            if cal == "clean" or valid_ratchet:
                prev_verified[gid] = (b_name, dict(prev_g))

    env_degraded_count = 0
    runnable_calibrated = 0
    preserved_prev_count = 0

    # Preserve retired tombstones and gate_overrides so refreshes never resurrect retired items or drop manual overrides
    retired_gates: dict[str, Any] = (
        dict(existing_manifest.get("retired_gates"))
        if isinstance(existing_manifest.get("retired_gates"), Mapping)
        else {}
    )
    retired_domains: dict[str, Any] = (
        dict(existing_manifest.get("retired_high_risk_domains"))
        if isinstance(existing_manifest.get("retired_high_risk_domains"), Mapping)
        else {}
    )
    gate_overrides: dict[str, dict[str, Any]] = (
        {
            str(k): dict(v)
            for k, v in (existing_manifest.get("gate_overrides") or {}).items()
            if str(k).strip() and isinstance(v, Mapping) and str(k).strip() not in retired_gates
        }
        if isinstance(existing_manifest.get("gate_overrides"), Mapping)
        else {}
    )

    def _apply_gate_override(gate: dict[str, Any]) -> dict[str, Any]:
        return VB.apply_gate_overrides(gate, gate_overrides)

    def _collect(cands: list[dict[str, Any]], *, is_always: bool) -> None:
        nonlocal env_degraded_count, runnable_calibrated, preserved_prev_count
        for raw_cand in cands:
            cand = _apply_gate_override(dict(raw_cand))
            gid = str(cand.get("id") or "")
            raw_ov_t = (gate_overrides.get(gid) or {}).get("timeout_s")
            ov_timeout = (
                float(raw_ov_t)
                if isinstance(raw_ov_t, (int, float)) and not isinstance(raw_ov_t, bool) and int(raw_ov_t) > 0
                else None
            )
            ran_live = not skip_calibration and not bool(_PLACEHOLDER_RE.search(str(cand.get("cmd") or "")))
            if ran_live:
                runnable_calibrated += 1
            eff_is_always = is_always and not VB.has_path_override(gid, gate_overrides)
            bucket, entry, b_rec, env_failed, ci_only_env = _calibrate_candidate(
                root,
                cand,
                is_always=eff_is_always,
                run_fn=run_fn,
                skip_dry_run=skip_calibration,
                explicit_timeout_s=ov_timeout,
            )
            if ci_only_env:
                # 确定性 CI 专用门禁（缺 CI_JOB_TOKEN 等）直接降级，不走 prev_verified 复活保护也不中止整次刷新。
                degraded_final.append(entry)
                cmd_baselines.pop(entry["id"], None)
                continue
            if env_failed:
                env_degraded_count += 1
                gid = str(cand.get("id") or "")
                if existing_manifest and gid in prev_verified and prev_verified[gid][1].get("cmd") == cand.get("cmd"):
                    prev_bucket, prev_entry = prev_verified[gid]
                    (always_final if prev_bucket == "always" else on_paths_final).append(prev_entry)
                    preserved_prev_count += 1
                    continue
            if bucket == "always":
                always_final.append(entry)
            elif bucket == "on_paths":
                on_paths_final.append(entry)
            else:
                degraded_final.append(entry)
            if b_rec is not None:
                cmd_baselines[entry["id"]] = b_rec
            else:
                cmd_baselines.pop(entry["id"], None)

    _collect(probe["always_candidates"], is_always=True)
    _collect(probe["on_paths_candidates"], is_always=False)

    # 若自动刷新时全部实跑候选都因环境缺失失败，或因环境缺失导致有效门禁萎缩，拒绝覆盖原基座。
    prev_active_count = len(existing_manifest.get("always") or ()) + len(existing_manifest.get("on_paths") or ())
    new_active_count = len(always_final) + len(on_paths_final)
    if (
        not force
        and existing_manifest
        and env_degraded_count > 0
        and (
            (runnable_calibrated > 0 and env_degraded_count == runnable_calibrated)
            or new_active_count < prev_active_count
        )
    ):
        return {
            "status": "refresh_skipped_env_error",
            "changed": False,
            "repo_id": probe["repo_id"],
            "slug": probe["slug"],
            "base_dir": str(bdir),
            "detected_stacks": existing_manifest.get("detected_stacks") or probe["detected_stacks"],
            "always_count": len(existing_manifest.get("always") or ()),
            "on_paths_count": len(existing_manifest.get("on_paths") or ()),
            "degraded_count": len(existing_manifest.get("degraded") or ()),
            "env_errors": env_degraded_count,
        }

    if retired_gates:
        always_final = [g for g in always_final if str(g.get("id") or "") not in retired_gates]
        on_paths_final = [g for g in on_paths_final if str(g.get("id") or "") not in retired_gates]

    # Preserve previously auto-evolved / migrated on_paths / high_risk_domains across incremental refreshes!
    seen_ids = {g["id"] for g in (*always_final, *on_paths_final)}
    for prev in existing_manifest.get("on_paths") or ():
        if isinstance(prev, Mapping) and str(prev.get("source") or "").startswith(("auto-evolved", "migrated")):
            pid = str(prev.get("id") or "")
            if pid and pid not in seen_ids and pid not in retired_gates:
                on_paths_final.append(dict(prev))
                seen_ids.add(pid)
    for prev in existing_manifest.get("always") or ():
        if isinstance(prev, Mapping) and str(prev.get("source") or "").startswith(("auto-evolved", "migrated")):
            pid = str(prev.get("id") or "")
            if pid and pid not in seen_ids and pid not in retired_gates:
                always_final.append(dict(prev))
                seen_ids.add(pid)

    # 统一回放持久化门禁覆盖（含 paths 与 timeout_s），并确保显式设置 paths 覆盖的门禁留在 on_paths。
    always_final, on_paths_final = VB.reconcile_gate_overrides(always_final, on_paths_final, gate_overrides)

    # 清理不再处于活跃棘轮状态的孤儿/已清零/已降级历史基线，避免陈旧脏指纹长期滞留 baselines.json。
    active_ratchet_ids = {
        str(g.get("id") or "")
        for g in (*always_final, *on_paths_final)
        if isinstance(g, Mapping) and g.get("ratchet")
    }
    cmd_baselines = {gid: rec for gid, rec in cmd_baselines.items() if gid in active_ratchet_ids}

    high_risk = [
        g for g in dict.fromkeys([
            *(probe["high_risk_domains"]),
            *(g for g in (existing_manifest.get("high_risk_domains") or ()) if VB.is_valid_glob(str(g))),
        ])
        if g not in retired_domains
    ]
    now_s = iso_local()
    new_manifest: dict[str, Any] = {
        "schema_version": VB.SCHEMA_VERSION,
        "repo_id": probe["repo_id"],
        "slug": probe["slug"],
        "stack_fingerprint": probe["stack_fingerprint"],
        "detected_stacks": probe["detected_stacks"],
        "packs": probe["packs"],
        "always": always_final,
        "on_paths": on_paths_final,
        "high_risk_domains": high_risk,
        "degraded": degraded_final,
        "created_at": existing_manifest.get("created_at") or now_s,
        "updated_at": now_s,
    }
    if retired_gates:
        new_manifest["retired_gates"] = retired_gates
    if retired_domains:
        new_manifest["retired_high_risk_domains"] = retired_domains
    if gate_overrides:
        new_manifest["gate_overrides"] = gate_overrides
    new_rules = existing_rules if isinstance(existing_rules, Mapping) and existing_rules.get("rules") is not None else {
        "schema_version": VB.SCHEMA_VERSION,
        "rules": [],
        "pending_candidates": [],
        "updated_at": now_s,
    }
    new_baselines = {
        "schema_version": VB.SCHEMA_VERSION,
        "updated_at": now_s,
        "commands": cmd_baselines,
    }

    action = "refresh" if existing_manifest else "bootstrap"
    if not dry_run:
        bdir.mkdir(parents=True, exist_ok=True)
        with file_lock(bdir / "base.lock"):
            VB.dump_yaml(manifest_p, new_manifest)
            VB.save_local_meta(bdir, main_root=probe["main_root"])
            if not rules_p.is_file():
                VB.dump_yaml(rules_p, new_rules)
            atomic_write_json(baselines_p, new_baselines)
            VB.record_changelog(
                bdir,
                action=action,
                summary=f"{'刷新' if action == 'refresh' else '自动创建'}验证基座（栈：{'/'.join(probe['detected_stacks'])}，always={len(always_final)}，on_paths={len(on_paths_final)}，棘轮={len(cmd_baselines)}）",
                before_manifest=existing_manifest or None,
                before_rules=existing_rules or None,
                meta={"fingerprint": probe["stack_fingerprint"]},
            )
        VB.try_sync_push(state_root=state_root, reason=f"{action}: {probe['repo_id']}")

    return {
        "status": f"dry_run_{action}" if dry_run else action,
        "changed": True,
        "repo_id": probe["repo_id"],
        "slug": probe["slug"],
        "base_dir": str(bdir),
        "detected_stacks": probe["detected_stacks"],
        "packs": probe["packs"],
        "always_count": len(always_final),
        "on_paths_count": len(on_paths_final),
        "ratchet_count": len(cmd_baselines),
        "degraded_count": len(degraded_final),
        "high_risk_domains": high_risk,
        "manifest": new_manifest,
    }


def promote_base_to_repo(
    repo: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    out_path: Optional[str | Path] = None,
    apply: bool = False,
    min_hits: int = 1,
) -> dict[str, Any]:
    """将跑稳的托管层验证基座导出为仓库契约文件（.team-up/verify.yaml），便于独立 MR 入仓与团队/CI 共享。"""
    root = Path(repo).expanduser().resolve()
    bdir = VB.base_dir_for(root, state_root=state_root)
    manifest = VB.load_yaml(bdir / "manifest.yaml", default={})
    if not manifest:
        raise RuntimeError(f"尚未为 {root} 建立验证基座，请先运行 verify-bootstrap.py")
    rules_doc = VB.load_yaml(bdir / "rules.yaml", default={})

    stable_rules = [
        {
            "id": r["id"],
            "scope": r.get("scope", "prod_code"),
            "globs": r.get("globs") or [],
            "exclude_globs": r.get("exclude_globs") or [],
            "added_only": bool(r.get("added_only", True)),
            "pattern": r["pattern"],
            **({"ignore_pattern": r["ignore_pattern"]} if r.get("ignore_pattern") else {}),
            "message": r.get("message") or r["id"],
            "fix_hint": r.get("fix_hint") or "",
            "origin": r.get("origin") or "promoted",
        }
        for r in (rules_doc.get("rules") or ())
        if isinstance(r, Mapping)
        and str(r.get("status") or "") == "enforced"
        and int((r.get("stats") or {}).get("false_positives") or 0) == 0
        and int((r.get("stats") or {}).get("hits") or 0) >= min_hits
    ]
    clean_gate = lambda g: {
        k: g[k] for k in ("id", "cmd", "paths", "timeout_s", "fix_hint") if g.get(k) not in (None, "", [])
    }
    promoted = {
        "schema_version": VB.SCHEMA_VERSION,
        "packs": manifest.get("packs") or ["universal"],
        "always": [clean_gate(g) for g in (manifest.get("always") or ()) if isinstance(g, Mapping) and not g.get("ratchet")],
        "on_paths": [clean_gate(g) for g in (manifest.get("on_paths") or ()) if isinstance(g, Mapping) and not g.get("ratchet")],
        "high_risk_domains": manifest.get("high_risk_domains") or [],
        "rules": stable_rules,
    }
    target = Path(out_path).expanduser().resolve() if out_path else (root / ".team-up/verify.yaml")
    if apply:
        VB.dump_yaml(target, promoted)
        with file_lock(bdir / "base.lock"):
            manifest["promoted_at"] = iso_local()
            VB.dump_yaml(bdir / "manifest.yaml", manifest)
            VB.record_changelog(
                bdir,
                action="promote",
                summary=f"导出稳定基座至 {target}（always={len(promoted['always'])}，on_paths={len(promoted['on_paths'])}，rules={len(stable_rules)}）",
                meta={"target": str(target)},
            )
    return {
        "status": "promoted" if apply else "dry_run_promote",
        "target": str(target),
        "always_count": len(promoted["always"]),
        "on_paths_count": len(promoted["on_paths"]),
        "rules_count": len(stable_rules),
        "content": promoted,
    }


def _format_human(res: Mapping[str, Any]) -> str:
    if "target" in res:
        return (
            f"verify-bootstrap promote ({res['status']}): {res['target']} "
            f"(always={res['always_count']}, on_paths={res['on_paths_count']}, rules={res['rules_count']})"
        )
    return (
        f"verify-bootstrap: {res['status']} | repo={res['repo_id']} | stacks={','.join(res.get('detected_stacks') or ())} | "
        f"always={res.get('always_count', 0)} on_paths={res.get('on_paths_count', 0)} "
        f"ratchet={res.get('ratchet_count', 0)} degraded={res.get('degraded_count', 0)}\n"
        f"  base_dir: {res['base_dir']}"
    )


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", default=".", help="目标仓库路径")
    p.add_argument("--state-dir", default=None, help="覆盖 HWF state 目录")
    p.add_argument("--force", action="store_true", help="忽略指纹缓存强制重新探测与校准")
    p.add_argument("--dry-run", action="store_true", help="仅预览探测与校准结果，不落盘")
    p.add_argument("--skip-calibration", action="store_true", help="跳过基线实跑（仅探测结构）")
    p.add_argument("--promote", action="store_true", help="将跑稳基座导出为仓库内 .team-up/verify.yaml")
    p.add_argument("--apply", action="store_true", help="配合 --promote 写入目标文件")
    p.add_argument("--out", default=None, help="配合 --promote 指定导出路径")
    p.add_argument("--min-hits", type=int, default=1, help="升格演进规则所需的最低命中次数")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    a = p.parse_args(argv)
    try:
        if a.promote:
            res = promote_base_to_repo(a.repo, state_root=a.state_dir, out_path=a.out, apply=a.apply, min_hits=a.min_hits)
        else:
            res = bootstrap_repository(
                a.repo,
                state_root=a.state_dir,
                force=a.force,
                dry_run=a.dry_run,
                skip_calibration=a.skip_calibration,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"verify-bootstrap error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2) if a.json else _format_human(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
