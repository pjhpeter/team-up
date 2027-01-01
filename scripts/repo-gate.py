#!/usr/bin/env python3
"""统一确定性硬门禁执行器：缺基座自动创建、全路径一致校验、单向棘轮防新增、落盘 SHA 凭证。"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import shlex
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
    read_json_dict,
    read_jsonl,
)
from hwf_core.state_docs import resolve_task_id

_BOOTSTRAP = None


def _bootstrap_mod():
    global _BOOTSTRAP
    if _BOOTSTRAP is None:
        _BOOTSTRAP = load_script("verify-bootstrap.py", module_name="hwf_verify_bootstrap")
    return _BOOTSTRAP


def _run_cmd(cmd: str, cwd: Path, timeout_s: float) -> tuple[int, str, float, bool]:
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
        return r.returncode, out, round((time.perf_counter() - t0) * 1000.0, 2), False
    except subprocess.TimeoutExpired as exc:
        out = (str(exc.stdout or "") + "\n" + str(exc.stderr or "")).strip()
        return 124, f"timeout after {timeout_s}s\n{out}".strip(), round((time.perf_counter() - t0) * 1000.0, 2), True


def _git_rev(repo: Path, ref: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", ref], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


_JSONC_EXACT_NAMES = frozenset({
    "tsconfig.json",
    "jsconfig.json",
    "turbo.json",
    "biome.json",
    "devcontainer.json",
    ".oxlintrc.json",
    ".eslintrc.json",
})
_JSONC_DIRS = frozenset({".vscode", ".devcontainer"})


def _is_jsonc_config(path: str) -> bool:
    """识别常见允许注释与尾逗号的 JSONC 工具配置，避免严格 json.load 误报。"""
    norm = path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    if name in _JSONC_EXACT_NAMES:
        return True
    if (name.startswith("tsconfig.") or name.startswith("jsconfig.")) and name.endswith(".json"):
        return True
    return any(seg in _JSONC_DIRS for seg in parts[:-1])


def _render_cmd(
    template: str,
    *,
    repo: Path,
    base: str,
    head_sha: str,
    changed_files: Sequence[str],
) -> Optional[str]:
    """展开命令中的安全占位符；若依赖的改动文件集合为空则返回 None 跳过执行。"""
    existing = [f for f in changed_files if (repo / f).is_file()]
    cmd = template
    if "{base}" in cmd:
        cmd = cmd.replace("{base}", shlex.quote(base))
    if "{head}" in cmd:
        cmd = cmd.replace("{head}", shlex.quote(head_sha or "HEAD"))
    if "{changed_files}" in cmd:
        if not existing:
            return None
        cmd = cmd.replace("{changed_files}", " ".join(shlex.quote(f) for f in existing))
    if "{changed_py_files}" in cmd:
        py_files = [f for f in existing if f.endswith(".py")]
        if not py_files:
            return None
        cmd = cmd.replace("{changed_py_files}", " ".join(shlex.quote(f) for f in py_files))
    if "{changed_js_files}" in cmd:
        js_files = [f for f in existing if f.endswith((".ts", ".tsx", ".js", ".jsx", ".vue"))]
        if not js_files:
            return None
        cmd = cmd.replace("{changed_js_files}", " ".join(shlex.quote(f) for f in js_files))
    if "{changed_json_files}" in cmd:
        json_files = [f for f in existing if f.endswith(".json") and not _is_jsonc_config(f)]
        if not json_files:
            return None
        cmd = cmd.replace("{changed_json_files}", " ".join(shlex.quote(f) for f in json_files))
    if "{changed_go_pkgs}" in cmd:
        pkgs: list[str] = []
        seen: set[str] = set()
        for f in changed_files:
            if not f.endswith(".go"):
                continue
            parent = Path(f).parent.as_posix()
            pkg_dir = repo if parent in ("", ".") else (repo / parent)
            if pkg_dir.is_dir() and any(pkg_dir.glob("*.go")):
                pkg = "./" if parent in ("", ".") else f"./{parent}"
                if pkg not in seen:
                    seen.add(pkg)
                    pkgs.append(pkg)
        if not pkgs:
            return None
        cmd = cmd.replace("{changed_go_pkgs}", " ".join(shlex.quote(p) for p in pkgs))
    return cmd


def _evaluate_command_gate(
    gate: Mapping[str, Any],
    *,
    repo: Path,
    base: str,
    head_sha: str,
    changed_files: Sequence[str],
    cmd_baselines: dict[str, Any],
    run_fn: Callable[[str, Path, float], tuple[int, str, float, bool]],
) -> tuple[Optional[dict[str, Any]], bool]:
    """执行单条命令门禁并处理单向棘轮（返回 (result_dict_or_None_if_skipped, baseline_tightened)）。"""
    gid = str(gate.get("id") or "gate")
    raw_cmd = str(gate.get("cmd") or "").strip()
    if not raw_cmd:
        return None, False
    cmd = _render_cmd(raw_cmd, repo=repo, base=base, head_sha=head_sha, changed_files=changed_files)
    if cmd is None:
        return None, False

    timeout_s = float(gate.get("timeout_s") or 120)
    rc, out, dur_ms, timed_out = run_fn(cmd, repo, timeout_s)
    baseline = cmd_baselines.get(gid) if isinstance(cmd_baselines.get(gid), Mapping) else None
    tightened = False

    if timed_out:
        return {
            "id": gid,
            "cmd": cmd,
            "exit_code": rc,
            "passed": False,
            "env_error": True,
            "duration_ms": dur_ms,
            "fix_hint": str(gate.get("fix_hint") or ""),
            "output_tail": out[-1200:],
        }, False

    if rc == 0:
        ratchet_note = ""
        if baseline and int(baseline.get("issue_count") or 0) > 0:
            old_n = int(baseline["issue_count"])
            cmd_baselines[gid] = {
                **dict(baseline),
                "issue_count": 0,
                "fingerprints": {},
                "tightened_at": iso_local(),
            }
            tightened = True
            ratchet_note = f"顺手清零历史旧债 {old_n} 项，基线已自动收紧"
        return {
            "id": gid,
            "cmd": cmd,
            "exit_code": 0,
            "passed": True,
            "env_error": False,
            "duration_ms": dur_ms,
            "ratchet_note": ratchet_note,
            "new_issues": [],
        }, tightened

    if VB.is_environment_error(rc, out):
        return {
            "id": gid,
            "cmd": cmd,
            "exit_code": rc,
            "passed": False,
            "env_error": True,
            "duration_ms": dur_ms,
            "fix_hint": str(gate.get("fix_hint") or "检查本机命令或依赖环境"),
            "output_tail": out[-1200:],
        }, False

    # Check single-direction ratchet (Decision 3A)
    cur_fps = VB.extract_issue_fingerprints(out, returncode=rc)
    if baseline and baseline.get("mode") == "ratchet":
        base_fps = Counter({str(k): int(v) for k, v in (baseline.get("fingerprints") or {}).items()})
        base_total = int(baseline.get("issue_count") or sum(base_fps.values()))
        cur_total = sum(cur_fps.values())
        net_new = cur_fps - base_fps
        if not net_new and cur_total <= base_total and (cur_total > 0 or base_total > 0):
            note = f"存量旧债 {cur_total} 项已冻结，本次零新增"
            if cur_total < base_total:
                cmd_baselines[gid] = {
                    **dict(baseline),
                    "issue_count": cur_total,
                    "fingerprints": dict(cur_fps),
                    "tightened_at": iso_local(),
                }
                tightened = True
                note = f"存量旧债由 {base_total} 降至 {cur_total}，基线已自动收紧"
            return {
                "id": gid,
                "cmd": cmd,
                "exit_code": rc,
                "passed": True,
                "env_error": False,
                "duration_ms": dur_ms,
                "ratchet_note": note,
                "new_issues": [],
            }, tightened
        new_issues = list(net_new.elements())[:20] if net_new else [
            ln.strip()[:180] for ln in out.splitlines() if ln.strip()
        ][-10:]
        return {
            "id": gid,
            "cmd": cmd,
            "exit_code": rc,
            "passed": False,
            "env_error": False,
            "duration_ms": dur_ms,
            "ratchet_note": f"突破存量基线（基线 {base_total}，当前 {cur_total}，新增 {len(new_issues)}）",
            "fix_hint": str(gate.get("fix_hint") or ""),
            "new_issues": new_issues,
            "output_tail": out[-1200:],
        }, False

    issues = list(cur_fps.elements())[:20] if cur_fps else [
        ln.strip()[:180] for ln in out.splitlines() if ln.strip()
    ][-10:]
    return {
        "id": gid,
        "cmd": cmd,
        "exit_code": rc,
        "passed": False,
        "env_error": False,
        "duration_ms": dur_ms,
        "fix_hint": str(gate.get("fix_hint") or ""),
        "new_issues": issues,
        "output_tail": out[-1200:],
    }, False


def _update_evolved_rule_stats(
    bdir: Path,
    *,
    evaluated_ids: set[str],
    hits_by_rule: Mapping[str, int],
) -> None:
    rules_p = bdir / "rules.yaml"
    if not rules_p.is_file():
        return
    with file_lock(bdir / "base.lock"):
        doc = VB.load_yaml(rules_p, default={})
        rules = doc.get("rules") if isinstance(doc, Mapping) else None
        if not isinstance(rules, list) or not rules:
            return
        changed = False
        now_s = iso_local()
        for r in rules:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or "")
            if rid not in evaluated_ids:
                continue
            st = r.setdefault("stats", {"evals": 0, "hits": 0, "false_positives": 0, "last_hit_at": ""})
            st["evals"] = int(st.get("evals") or 0) + 1
            if h := int(hits_by_rule.get(rid) or 0):
                st["hits"] = int(st.get("hits") or 0) + h
                st["last_hit_at"] = now_s
            changed = True
        if changed:
            doc["updated_at"] = now_s
            VB.dump_yaml(rules_p, doc)


def record_rule_override(
    repo: str | Path,
    rule_id: str,
    reason: str,
    *,
    state_root: Optional[str | Path] = None,
) -> dict[str, Any]:
    """登记规则误报/合法豁免；若某自动演进规则累计误报 >= MAX_FALSE_POSITIVES 则自动退场。"""
    bdir = VB.base_dir_for(repo, state_root=state_root)
    rules_p = bdir / "rules.yaml"
    retired = False
    fp_total = 0
    with file_lock(bdir / "base.lock"):
        doc = VB.load_yaml(rules_p, default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": []})
        before = VB.clone_plain(doc)
        now_s = iso_local()
        found = False
        for r in doc.get("rules") or ():
            if isinstance(r, dict) and str(r.get("id") or "") == rule_id:
                found = True
                st = r.setdefault("stats", {"evals": 0, "hits": 0, "false_positives": 0, "last_hit_at": ""})
                st["false_positives"] = int(st.get("false_positives") or 0) + 1
                fp_total = st["false_positives"]
                if not r.get("protected") and fp_total >= VB.MAX_FALSE_POSITIVES and r.get("status") != "retired":
                    r["status"] = "retired"
                    r["retired_at"] = now_s
                    r["retired_reason"] = f"auto_retired_false_positive({fp_total}): {reason[:120]}"
                    retired = True
                break
        if found:
            doc["updated_at"] = now_s
            VB.dump_yaml(rules_p, doc)
            if retired:
                VB.record_changelog(
                    bdir,
                    action="auto_retire",
                    summary=f"规则 {rule_id} 连续误报 {fp_total} 次，已自动退场",
                    before_rules=before,
                    meta={"rule_id": rule_id, "reason": reason},
                )
        append_jsonl(
            bdir / "telemetry.jsonl",
            {
                "at": now_s,
                "event": "override",
                "rule_id": rule_id,
                "reason": reason[:200],
                "auto_retired": retired,
            },
        )
    if found:
        VB.try_sync_push(state_root=state_root, reason=f"override: {rule_id}")
    return {"ok": True, "rule_id": rule_id, "found_evolved": found, "false_positives": fp_total, "auto_retired": retired}


def run_repo_gate(
    repo: str | Path,
    base: str,
    *,
    head: str = "HEAD",
    task: str = "",
    state_root: Optional[str | Path] = None,
    auto_bootstrap: bool = True,
    skip_calibration: bool = False,
    overrides: Optional[Sequence[str]] = None,
    run_fn: Callable[[str, Path, float], tuple[int, str, float, bool]] = _run_cmd,
    bootstrap_run_fn: Optional[Callable[[str, Path, float], tuple[int, str, float, bool]]] = None,
) -> dict[str, Any]:
    """对任意项目执行完整确定性硬门禁（缺基座先自建，全路径跑 always + 命中 on_paths + 声明式规则）。"""
    t0 = time.perf_counter()
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    if task:
        task = resolve_task_id(ident["main_root"], task)
    bdir = VB.bases_root(state_root) / ident["slug"]
    bootstrapped = False

    if auto_bootstrap:
        VB.try_sync_pull(state_root=state_root, min_interval_s=300.0)
        # 共享基座统一以主仓为定标锚点，避免不同分支 worktree 交替刷新指纹或在缺依赖 worktree 上劣化基座。
        main_p = Path(ident["main_root"])
        probe_root = main_p if main_p.is_dir() else root
        cur_fp = VB.compute_stack_fingerprint(probe_root)
        manifest_p = bdir / "manifest.yaml"
        baselines_p = bdir / "baselines.json"
        existing = VB.load_yaml(manifest_p, default={}) if manifest_p.is_file() else {}
        existing_baselines = read_json_dict(baselines_p) if baselines_p.is_file() else {}
        broken_ratchet = (
            bool(existing) and not skip_calibration and VB.has_broken_ratchet_baseline(existing_baselines)
        )
        if not existing or existing.get("stack_fingerprint") != cur_fp or broken_ratchet:
            b_mod = _bootstrap_mod()
            b_kw: dict[str, Any] = {
                "state_root": state_root,
                "skip_calibration": skip_calibration,
                "force": broken_ratchet,
            }
            if bootstrap_run_fn is not None:
                b_kw["run_fn"] = bootstrap_run_fn
            bres = b_mod.bootstrap_repository(probe_root, **b_kw)
            bootstrapped = bool(bres.get("changed"))

    head_sha = _git_rev(root, head)
    tree_sha = _git_rev(root, f"{head}^{{tree}}")
    base_sha = _git_rev(root, base)
    if not head_sha:
        return {
            "exit_code": VB.EXIT_ENV_ERROR,
            "status": "env_error",
            "reason": f"无法解析 Git 提交：{head}",
            "repo_id": ident["repo_id"],
            "base_dir": str(bdir),
            "bootstrapped": bootstrapped,
        }

    try:
        changed_files = VB.collect_changed_files(root, base, head)
        diff_text = VB.collect_diff_text(root, base, head) if changed_files else ""
    except RuntimeError as exc:
        return {
            "exit_code": VB.EXIT_ENV_ERROR,
            "status": "env_error",
            "reason": str(exc),
            "repo_id": ident["repo_id"],
            "head_sha": head_sha,
            "base_dir": str(bdir),
            "bootstrapped": bootstrapped,
        }

    eff = VB.load_effective_base(root, state_root=state_root)
    high_risk_touched = [
        dom for dom in eff["high_risk_domains"]
        if any(VB.match_glob(fp, dom) for fp in changed_files)
    ]

    if not changed_files:
        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rep = {
            "exit_code": VB.EXIT_OK,
            "status": "passed",
            "repo_id": ident["repo_id"],
            "base": base,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "tree_sha": tree_sha,
            "base_dir": str(bdir),
            "bootstrapped": bootstrapped,
            "empty_diff": True,
            "complete": False,
            "changed_files": [],
            "changed_files_digest": "",
            "rules_digest": "",
            "high_risk_touched": [],
            "commands": [],
            "declarative": {"violations": [], "hits_by_rule": {}, "lines_scanned": 0, "rules_evaluated": 0, "duration_ms": 0.0},
            "duration_ms": dur_ms,
        }
        _persist_result(root, ident, bdir, rep, task=task)
        return rep

    # 1. Select command gates: always + matched on_paths (Decision 4A: full coverage for all paths)
    selected: list[dict[str, Any]] = list(eff["always"])
    for gate in eff["on_paths"]:
        paths = gate.get("paths") or ()
        if not paths or any(VB.match_any_glob(fp, paths) for fp in changed_files):
            selected.append(gate)

    baselines = dict(eff["baselines"])
    cmd_baselines = dict(baselines.get("commands") or {})
    cmd_results: list[dict[str, Any]] = []
    any_tightened = False
    for gate in selected:
        res, tightened = _evaluate_command_gate(
            gate,
            repo=root,
            base=base,
            head_sha=head_sha,
            changed_files=changed_files,
            cmd_baselines=cmd_baselines,
            run_fn=run_fn,
        )
        if res is not None:
            cmd_results.append(res)
        if tightened:
            any_tightened = True

    if any_tightened and bdir.is_dir():
        with file_lock(bdir / "base.lock"):
            baselines["commands"] = cmd_baselines
            baselines["updated_at"] = iso_local()
            atomic_write_json(bdir / "baselines.json", baselines)
        VB.try_sync_push(state_root=state_root, reason=f"tighten: {ident['repo_id']}")

    # 2. Declarative anti-slop rules (builtin + repo contract + evolved)
    decl = VB.evaluate_declarative_rules(
        diff_text,
        eff["rules"],
        overrides=set(overrides or ()),
    )
    eval_ids = {str(r.get("id") or "") for r in eff["rules"] if isinstance(r, Mapping)}
    _update_evolved_rule_stats(bdir, evaluated_ids=eval_ids, hits_by_rule=decl["hits_by_rule"])

    has_env_err = any(c.get("env_error") for c in cmd_results)
    has_cmd_fail = any(not c.get("passed") and not c.get("env_error") for c in cmd_results)
    has_rule_fail = bool(decl["violations"])

    if has_cmd_fail or has_rule_fail:
        exit_code, status = VB.EXIT_VIOLATION, "violation"
    elif has_env_err:
        exit_code, status = VB.EXIT_ENV_ERROR, "env_error"
    else:
        exit_code, status = VB.EXIT_OK, "passed"

    dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    sorted_files = sorted(str(f) for f in changed_files if str(f))
    changed_files_digest = hashlib.sha256("\n".join(sorted_files).encode("utf-8")).hexdigest()[:16]
    rules_sig_src = "\n".join(
        sorted(f"{r.get('id') or ''}:{r.get('pattern') or ''}" for r in (eff["rules"] or ()) if isinstance(r, Mapping))
    )
    rules_digest = hashlib.sha256(rules_sig_src.encode("utf-8")).hexdigest()[:16]
    rep = {
        "exit_code": exit_code,
        "status": status,
        "repo_id": ident["repo_id"],
        "slug": ident["slug"],
        "base": base,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "tree_sha": tree_sha,
        "base_dir": str(bdir),
        "bootstrapped": bootstrapped,
        "empty_diff": False,
        "complete": exit_code == VB.EXIT_OK,
        "changed_files": sorted_files,
        "changed_files_digest": changed_files_digest,
        "rules_digest": rules_digest,
        "high_risk_touched": high_risk_touched,
        "commands": cmd_results,
        "declarative": decl,
        "degraded": eff["degraded"],
        "duration_ms": dur_ms,
        "at": iso_local(),
    }
    _persist_result(root, ident, bdir, rep, task=task)
    return rep


def _persist_result(root: Path, ident: Mapping[str, str], bdir: Path, rep: Mapping[str, Any], *, task: str) -> None:
    bdir.mkdir(parents=True, exist_ok=True)
    VB.save_local_meta(bdir, main_root=ident["main_root"])
    # Detect whether this is the first attempt for this task (for first-pass trust KPI)
    tel_path = bdir / "telemetry.jsonl"
    first_try = True
    if task and tel_path.is_file():
        for row in read_jsonl(tel_path)[-200:]:
            if row.get("event") == "gate_run" and row.get("task") == task:
                first_try = False
                break
    cmds_list = [c for c in (rep.get("commands") or ()) if isinstance(c, Mapping)]
    append_jsonl(
        tel_path,
        {
            "at": rep.get("at") or iso_local(),
            "event": "gate_run",
            "task": task,
            "head_sha": str(rep.get("head_sha") or "")[:12],
            "exit_code": rep.get("exit_code"),
            "status": rep.get("status"),
            "first_try": first_try,
            "commands_count": len(cmds_list),
            "cmd_failures": [c["id"] for c in cmds_list if not c.get("passed") and not c.get("env_error")],
            "cmd_env_errors": [c["id"] for c in cmds_list if c.get("env_error")],
            "cmd_durations_ms": {
                str(c["id"]): round(float(c.get("duration_ms") or 0.0), 1)
                for c in cmds_list if c.get("id")
            },
            "rule_hits": (rep.get("declarative") or {}).get("hits_by_rule") or {},
            "high_risk_touched": rep.get("high_risk_touched") or [],
            "duration_ms": rep.get("duration_ms", 0.0),
        },
    )

    receipt = {
        "schema_version": VB.SCHEMA_VERSION,
        "repo_id": ident["repo_id"],
        "base": rep.get("base"),
        "base_sha": rep.get("base_sha") or "",
        "head_sha": rep.get("head_sha"),
        "tree_sha": rep.get("tree_sha"),
        "task": task,
        "exit_code": rep.get("exit_code"),
        "status": rep.get("status"),
        "empty_diff": bool(rep.get("empty_diff")),
        "complete": bool(rep.get("complete", rep.get("exit_code") == VB.EXIT_OK and not rep.get("empty_diff"))),
        "changed_files": list(rep.get("changed_files") or ()),
        "changed_files_digest": str(rep.get("changed_files_digest") or ""),
        "commands_ids": [str(c.get("id") or "") for c in cmds_list if c.get("id")],
        "commands_count": len(cmds_list),
        "rules_evaluated": (rep.get("declarative") or {}).get("rules_evaluated", 0),
        "rules_digest": str(rep.get("rules_digest") or ""),
        "high_risk_touched": rep.get("high_risk_touched") or [],
        "duration_ms": rep.get("duration_ms", 0.0),
        "at": rep.get("at") or iso_local(),
    }
    # 空差异零检查绝不落盘到共享 receipts/ 缓存，防止换基线后伪凭证放行实际非空改动。
    if rep.get("exit_code") == VB.EXIT_OK and rep.get("head_sha") and not rep.get("empty_diff"):
        rpath = bdir / "receipts" / f"{str(rep['head_sha']).lower()}.json"
        atomic_write_json(rpath, receipt)
    if task:
        main_root = Path(ident["main_root"])
        tdir = main_root / ".hwf/tmp" / task
        if tdir.is_dir():
            atomic_write_json(tdir / "repo-gate-latest.json", {**receipt, "report": rep})


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", default=".", help="待检查仓库或 worktree 路径")
    p.add_argument("--base", default="origin/main", help="对比基准 ref")
    p.add_argument("--head", default="HEAD", help="目标提交 ref")
    p.add_argument("--task", default="", help="关联任务标识（落盘任务凭证与首轮统计）")
    p.add_argument("--state-dir", default=None, help="覆盖 HWF state 目录")
    p.add_argument("--no-bootstrap", action="store_true", help="缺失基座时不自动创建")
    p.add_argument("--skip-calibration", action="store_true", help="自动建基座时跳过基线实跑")
    p.add_argument("--override", action="append", default=[], help="本次临时跳过指定规则 ID")
    p.add_argument("--record-override", default="", help="登记指定规则的误报/豁免（累计 >=2 次自动退场）")
    p.add_argument("--reason", default="", help="配合 --record-override 的豁免/误报说明")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    a = p.parse_args(argv)

    if a.record_override:
        res = record_rule_override(a.repo, a.record_override, a.reason or "manual override", state_root=a.state_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.json else f"override recorded: {res}")
        return 0

    try:
        rep = run_repo_gate(
            a.repo,
            a.base,
            head=a.head,
            task=a.task,
            state_root=a.state_dir,
            auto_bootstrap=not a.no_bootstrap,
            skip_calibration=a.skip_calibration,
            overrides=a.override,
        )
    except ValueError as exc:
        print(f"repo-gate error: {exc}", file=sys.stderr)
        return VB.EXIT_ENV_ERROR
    print(json.dumps(rep, ensure_ascii=False, indent=2) if a.json else VB.format_repo_gate_summary(rep))
    return int(rep.get("exit_code", VB.EXIT_ENV_ERROR))


if __name__ == "__main__":
    sys.exit(main())
