#!/usr/bin/env python3
"""Jev 五道关卡规则库、增量遥测账本与受保护自动演进引擎。"""

from __future__ import annotations

import argparse, json, os, re
from datetime import datetime, timezone
from pathlib import Path
import subprocess, sys, time
from typing import Any, Mapping, Sequence

if (p := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, p)

from hwf_core.io import (
    IncrementalJsonlIndex, append_jsonl, atomic_write_text, clone_plain,
    file_cache_key, iso_local, parse_iso_ts, read_jsonl, register_cache_clearer,
)
from hwf_core.proc import git as run_git

REPO_ROOT = Path(__file__).resolve().parents[1]
HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
DEFAULT_GATES_FILENAME, OVERRIDE_GATES_FILENAME = "jev-gates.json", "jev-gates.override.json"
TELEMETRY_FILENAME = "jev-gates.jsonl"
CHANGELOG_FILENAME, MAX_TELEMETRY_BYTES = "jev-gates-changelog.jsonl", 4 * 1024 * 1024
RULE_TABLES = ("gate4_semantic_lint", "gate5_media_guard", "gate5_note_guard")
MAX_ACTIVE_RULES = {"gate4_semantic_lint": 20, "gate5_media_guard": 8, "gate5_note_guard": 8}
MAX_ADDS_PER_RUN, MAX_THRESHOLD_STEP, MIN_THRESHOLD_STEP = 2, 0.08, 0.02
RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
_AT_PREFIX_RE = re.compile(r'"at"\s*:\s*"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})')
_REQ_FIELDS = ("title_zh", "instructions_en", "true_en", "false_en")

_CONFIG_CACHE: dict[Path, Any] = {}
_TELEMETRY_IDX = IncrementalJsonlIndex()
_TELEMETRY_ROWS: dict[Path, Any] = {}


class JevGatesError(RuntimeError):
    """规则库格式非法或校验失败。"""


def clear_cache() -> None:
    _CONFIG_CACHE.clear()
    _TELEMETRY_IDX.clear()
    _TELEMETRY_ROWS.clear()


register_cache_clearer(clear_cache)


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise JevGatesError(msg)


def gates_config_path(hwf_home: Path = HWF_HOME) -> Path:
    return hwf_home / DEFAULT_GATES_FILENAME


def gates_override_path(hwf_home: Path = HWF_HOME, state_dir: Any = None) -> Path:
    base_state = Path(state_dir) if state_dir is not None else (Path(hwf_home) / "state")
    return base_state / OVERRIDE_GATES_FILENAME


def _empty_override() -> dict[str, Any]:
    return {"version": 1, "thresholds": {}, "rules": {t: {"tuned": {}, "added": [], "retired": []} for t in RULE_TABLES}, "retired_rules": []}


def _normalize_override(raw: Any) -> dict[str, Any]:
    _req(isinstance(raw, Mapping), "override must be an object")
    out = _empty_override()
    if raw.get("updated_at"):
        out["updated_at"] = str(raw["updated_at"])
    th = raw.get("thresholds")
    if th is not None:
        _req(isinstance(th, Mapping), "override.thresholds must be an object")
        out["thresholds"] = {str(k): v for k, v in th.items()}
    rm = raw.get("rules")
    if rm is not None:
        _req(isinstance(rm, Mapping), "override.rules must be an object")
        for t in RULE_TABLES:
            tb = rm.get(t)
            if tb is None:
                continue
            _req(isinstance(tb, Mapping), f"override.rules.{t} must be an object")
            tuned = tb.get("tuned") or {}
            added = tb.get("added") or []
            retired = tb.get("retired") or []
            _req(isinstance(tuned, Mapping) and isinstance(added, list) and isinstance(retired, list), f"invalid override.rules.{t}")
            out["rules"][t] = {
                "tuned": {str(k): v for k, v in tuned.items()},
                "added": [clone_plain(r) for r in added if isinstance(r, Mapping)],
                "retired": [str(x) for x in retired if str(x)],
            }
    rr = raw.get("retired_rules")
    if rr is not None:
        _req(isinstance(rr, list), "override.retired_rules must be a list")
        out["retired_rules"] = [clone_plain(r) for r in rr if isinstance(r, Mapping)]
    return out


def _merge_gates_override(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """将 state/jev-gates.override.json 叠加到只读基线 jev-gates.json，二次兜底红线不可放宽/淘汰。"""
    merged = clone_plain(dict(base))
    ov = _normalize_override(override)
    if ov.get("updated_at"):
        merged["updated_at"] = ov["updated_at"]
    for key, val in ov["thresholds"].items():
        spec = (merged.get("thresholds") or {}).get(key)
        if not isinstance(spec, dict) or not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        fv, base_v = float(val), float(spec["value"])
        if spec.get("protected") and fv < base_v:
            continue
        if float(spec["min"]) <= fv <= float(spec["max"]):
            spec["value"] = round(fv, 4)
    for table in RULE_TABLES:
        ov_t = ov["rules"][table]
        ret_set = set(ov_t["retired"])
        tuned = ov_t["tuned"]
        kept: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for r in merged.get(table) or ():
            rid = str(r.get("rule_id") or "")
            if rid in ret_set and not r.get("protected"):
                continue
            item = dict(r)
            if rid in tuned and isinstance(tuned[rid], (int, float)) and not isinstance(tuned[rid], bool):
                fv, base_t = float(tuned[rid]), float(item["threshold"])
                if not (item.get("protected") and fv > base_t) and 0.50 <= fv <= 0.98:
                    item["threshold"] = round(fv, 4)
            kept.append(item)
            seen_ids.add(rid)
        for r in ov_t["added"]:
            rid = str(r.get("rule_id") or "")
            if not rid or rid in seen_ids or rid in ret_set:
                continue
            item = clone_plain(r)
            item["protected"] = False
            if table == "gate4_semantic_lint":
                item["severity"] = "advisory"
            if rid in tuned and isinstance(tuned[rid], (int, float)) and not isinstance(tuned[rid], bool):
                fv = float(tuned[rid])
                if 0.50 <= fv <= 0.98:
                    item["threshold"] = round(fv, 4)
            kept.append(item)
            seen_ids.add(rid)
        merged[table] = kept
    merged_ret = list(merged.get("retired_rules") or ())
    seen_ret = {(r.get("target"), r.get("rule_id"), r.get("retired_at")) for r in merged_ret if isinstance(r, Mapping)}
    for r in ov["retired_rules"]:
        sig_r = (r.get("target"), r.get("rule_id"), r.get("retired_at"))
        if sig_r not in seen_ret:
            merged_ret.append(r)
            seen_ret.add(sig_r)
    merged["retired_rules"] = merged_ret
    validate_gates_schema(merged)
    return merged


def validate_gates_schema(data: Mapping[str, Any]) -> None:
    _req(isinstance(data, Mapping) and isinstance(data.get("thresholds"), Mapping), "missing 'thresholds'")
    for key, spec in data["thresholds"].items():
        _req(isinstance(spec, Mapping), f"threshold {key!r} must be an object")
        val, lo, hi = spec.get("value"), spec.get("min"), spec.get("max")
        ok = all(isinstance(x, (int, float)) for x in (val, lo, hi))
        _req(ok and 0.0 < float(lo) <= float(val) <= float(hi) < 1.0, f"threshold {key!r} invalid")
    for table in RULE_TABLES:
        _req(isinstance(rules := data.get(table), list), f"missing list {table!r}")
        seen = set()
        for idx, r in enumerate(rules):
            _req(isinstance(r, Mapping), f"{table}[{idx}] must be an object")
            rid, thr = str(r.get("rule_id") or ""), r.get("threshold")
            _req(bool(RULE_ID_RE.match(rid)) and rid not in seen, f"{table}[{idx}] bad rule_id {rid!r}")
            seen.add(rid)
            _req(isinstance(thr, (int, float)) and 0.50 <= float(thr) <= 0.98, f"{table}.{rid} bad threshold")
            _req(all(str(r.get(f) or "").strip() for f in _REQ_FIELDS), f"{table}.{rid} missing fields")
            ok_ext = (
                r.get("severity") in ("critical", "advisory")
                and bool(str(r.get("fix_hint_zh") or "").strip())
                and ("scope" not in r or r.get("scope") in ("all", "non_test", "prod_code", "tests"))
                and ("added_only" not in r or isinstance(r.get("added_only"), bool))
            ) if table == "gate4_semantic_lint" else bool(str(r.get("error_zh") or "").strip())
            _req(ok_ext, f"{table}.{rid} invalid table fields")


def _load_base_readonly(hwf_home: Path = HWF_HOME) -> tuple[Path, Any, dict[str, Any]]:
    path = hwf_home / DEFAULT_GATES_FILENAME
    if (sig := file_cache_key(path)) is None:
        path = REPO_ROOT / DEFAULT_GATES_FILENAME
        if (sig := file_cache_key(path)) is None:
            raise FileNotFoundError(path)
    parsed = json.loads(path.read_text(encoding="utf-8"))
    validate_gates_schema(parsed)
    return path, sig, parsed


def _load_gates_readonly(hwf_home: Path = HWF_HOME, state_dir: Any = None) -> dict[str, Any]:
    base_path = hwf_home / DEFAULT_GATES_FILENAME
    if (base_sig := file_cache_key(base_path)) is None:
        base_path = REPO_ROOT / DEFAULT_GATES_FILENAME
        if (base_sig := file_cache_key(base_path)) is None:
            raise FileNotFoundError(base_path)
    ov_path = gates_override_path(hwf_home, state_dir)
    ov_sig = file_cache_key(ov_path)
    ckey: Any = (base_path, ov_path)
    sig = (base_sig, ov_sig)
    if (hit := _CONFIG_CACHE.get(ckey)) is not None and hit[0] == sig:
        return hit[1]
    parsed = json.loads(base_path.read_text(encoding="utf-8"))
    validate_gates_schema(parsed)
    if ov_sig is not None:
        parsed = _merge_gates_override(parsed, json.loads(ov_path.read_text(encoding="utf-8")))
    _CONFIG_CACHE[ckey] = (sig, parsed)
    return parsed


def load_gates_config(hwf_home: Path = HWF_HOME, state_dir: Any = None) -> dict[str, Any]:
    return clone_plain(_load_gates_readonly(hwf_home, state_dir=state_dir))


def threshold_of(key: str, default: float, hwf_home: Path = HWF_HOME, state_dir: Any = None) -> float:
    try:
        spec = (_load_gates_readonly(hwf_home, state_dir=state_dir).get("thresholds") or {}).get(key)
        if isinstance(spec, dict) and isinstance(spec.get("value"), (int, float)):
            return float(spec["value"])
    except (OSError, ValueError, JevGatesError):
        pass
    return default


def active_rules(table: str, hwf_home: Path = HWF_HOME, state_dir: Any = None) -> list[dict[str, Any]]:
    rows = _load_gates_readonly(hwf_home, state_dir=state_dir).get(table) or ()
    return [dict(r) for r in rows if isinstance(r, dict) and r.get("enabled", True)]


def eval_jev_rules(
    table: str, state: Any, *, jev: Any, rules: Any = None, hwf_home: Path = HWF_HOME,
    state_dir: Any = None, images: Sequence[Any] = (), skip_invalid_images: bool = False,
    timeout_s: Any = None, near_miss_margin: float = 0.12, meta: Any = None, record: bool = True,
) -> dict[str, Any]:
    import jev_client as JC
    if not (eff := list(active_rules(table, hwf_home, state_dir=state_dir) if rules is None else rules)):
        return {"ok": True, "scores": {}, "triggered": {}, "near_misses": {}, "input_tokens": 0}
    qs = {str(r["rule_id"]): JC.Noul(r["instructions_en"], {"true": r["true_en"], "false": r["false_en"]}) for r in eff}
    res = jev.decide(state, qs, images=images, skip_invalid_images=skip_invalid_images, timeout_s=timeout_s)
    scores, thrs = {rid: round(res.noul(rid), 4) for rid in qs}, {str(r["rule_id"]): float(r["threshold"]) for r in eff}
    trig = {k: v for k, v in scores.items() if v >= thrs[k]}
    near = {k: v for k, v in scores.items() if k not in trig and v >= max(0.0, thrs[k] - near_miss_margin)}
    if record:
        record_gate_event(
            table, "blocked" if trig else "clean", rules_evaluated=list(qs),
            rules_triggered=trig, near_misses=near, meta=meta, state_dir=state_dir,
        )
    return {
        "ok": not trig, "scores": scores, "triggered": trig,
        "near_misses": near, "input_tokens": int(getattr(res, "input_tokens", 0)),
    }


def record_gate_event(
    gate: str, outcome: str, *, rules_evaluated: Sequence[str] = (), rules_triggered: Any = None,
    near_misses: Any = None, meta: Any = None, state_dir: Any = None, now_ts: Any = None,
) -> None:
    if state_dir is None and "unittest" in sys.modules:
        return
    log_path = (state_dir or (HWF_HOME / "state")) / TELEMETRY_FILENAME
    try:
        append_jsonl(log_path, {
            "at": iso_local(now_ts), "gate": gate, "outcome": outcome,
            **({"eval": list(rules_evaluated)} if rules_evaluated else {}),
            **({"trig": {str(k): round(float(v), 4) for k, v in rules_triggered.items()}} if rules_triggered else {}),
            **({"near": {str(k): round(float(v), 4) for k, v in near_misses.items()}} if near_misses else {}),
            **({"meta": dict(meta)} if meta else {}),
        })
        if log_path.stat().st_size > MAX_TELEMETRY_BYTES:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            atomic_write_text(log_path, "\n".join(lines[len(lines) // 2:]) + "\n")
            _TELEMETRY_ROWS.pop(log_path, None)
    except OSError:
        return


def _load_telemetry(log_path: Path, min_ts: float) -> list[tuple[Any, ...]]:
    safe_floor = min_ts - 86400.0
    cutoff = datetime.fromtimestamp(safe_floor, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if safe_floor > 0 else ""
    if (prev := _TELEMETRY_ROWS.get(log_path)) is not None and min_ts < prev[0]:
        _TELEMETRY_IDX.clear()
        _TELEMETRY_ROWS.clear()
        prev = None
    floor, rows = prev if prev is not None else _TELEMETRY_ROWS.setdefault(log_path, (min_ts, []))
    search, keep_floor = _AT_PREFIX_RE.search, floor - 86400.0

    def _on_rec(row: dict[str, Any], _raw: str) -> None:
        if (ts := parse_iso_ts(at_s := row.get("at"))) is None or ts < keep_floor:
            return
        trig, near = row.get("trig"), row.get("near")
        rows.append((
            ts, str(at_s or ""), row.get("gate") or "unknown", row.get("outcome") or "unknown", row.get("eval") or (),
            tuple(trig) if isinstance(trig, dict) and trig else (),
            tuple(near) if isinstance(near, dict) and near else (),
        ))

    _TELEMETRY_IDX.sync(
        log_path, _on_rec, on_reset=rows.clear,
        line_filter=(lambda s: (m := search(s)) is None or m.group(1) >= cutoff) if cutoff else None,
    )
    return rows


def summarize_gate_telemetry(
    state_dir: Path, hwf_home: Path, since_ts: float, now_ts: float, *, lifecycle_days: float = 30.0,
) -> dict[str, Any]:
    cfg, lc_since, hi_ts = _load_gates_readonly(hwf_home, state_dir=state_dir), now_ts - lifecycle_days * 86400.0, now_ts + 60.0
    win: dict[str, Any] = {}
    rstats = {
        (t, str(r["rule_id"])): {
            "rule_id": str(r["rule_id"]), "protected": bool(r.get("protected")), "severity": r.get("severity", "guard"),
            "threshold": float(r["threshold"]), "title_zh": r["title_zh"], "created_at": r.get("created_at", ""),
            "age_days": max(0.0, round((now_ts - (parse_iso_ts(r.get("created_at")) or now_ts)) / 86400.0, 1)),
            "evals_30d": 0, "hits_30d": 0, "exempts_30d": 0, "near_misses_30d": 0,
            "last_hit_at": "", "retirement_eligible": False,
        }
        for t in RULE_TABLES for r in (cfg.get(t) or ()) if r.get("enabled", True)
    }
    rows = _load_telemetry(state_dir / TELEMETRY_FILENAME, min(since_ts, lc_since))
    for ts, at_s, gate, outc, evals, trigs, nears in rows:
        if ts > hi_ts:
            continue
        if ts >= since_ts:
            gb = win.setdefault(gate, {"total": 0, "outcomes": {}, "triggered_counts": {}, "near_miss_counts": {}})
            gb["total"] += 1
            gb["outcomes"][outc] = gb["outcomes"].get(outc, 0) + 1
            for bucket, keys in ((gb["triggered_counts"], trigs), (gb["near_miss_counts"], nears)):
                for rid in keys:
                    bucket[rid] = bucket.get(rid, 0) + 1
        if gate in RULE_TABLES and ts >= lc_since:
            for field, keys in (("evals_30d", evals), ("near_misses_30d", nears)):
                for rid in keys:
                    if (st := rstats.get((gate, rid))) is not None:
                        st[field] += 1
            for rid in trigs:
                if (st := rstats.get((gate, rid))) is not None:
                    st["exempts_30d" if outc == "exempted" else "hits_30d"] += 1
                    if outc != "exempted":
                        st["last_hit_at"] = at_s
    by_table: dict[str, list[Any]] = {t: [] for t in RULE_TABLES}
    cands = []
    for (t, _), st in rstats.items():
        if not st["protected"] and st["age_days"] >= 30.0 and st["evals_30d"] >= 30 and st["hits_30d"] == 0:
            st["retirement_eligible"] = True
            cands.append({"target": t, "rule_id": st["rule_id"], "title_zh": st["title_zh"]})
        by_table[t].append(st)
    retired = cfg.get("retired_rules") or ()
    return {
        "thresholds": {k: dict(v) for k, v in (cfg.get("thresholds") or {}).items()},
        "window_by_gate": win, "rules_30d": by_table, "retirement_candidates": cands,
        "retired_rules_count": len(retired), "recent_retired_rule_ids": [str(r.get("rule_id")) for r in retired[-10:]],
        "recent_gate_changelog": read_jsonl(state_dir / CHANGELOG_FILENAME)[-10:],
    }


def _default_verify_suite(hwf_home: Path) -> tuple[bool, str]:
    files = ("test_jev_gates.py", "test_semantic_lint.py", "test_upload_media.py", "test_task_record.py")
    mods = [f"tests.{Path(n).stem}" for n in files if (hwf_home / "tests" / n).is_file()]
    if not mods:
        return True, "no target test files found"
    p = subprocess.run(
        [sys.executable, "-m", "unittest", *mods], cwd=str(hwf_home), capture_output=True, text=True, timeout=60,
    )
    return p.returncode == 0, (p.stderr or p.stdout or "").strip()[-400:]


def _try_git_commit_and_push(hwf_home: Path, summaries: Sequence[str], run: Any = None) -> dict[str, Any]:
    g = lambda *a, t=10: run_git(hwf_home, *a, timeout=t, runner=(subprocess.run if run is None else run))
    if (st := g("diff", "--cached", "--name-only")).returncode != 0 or st.stdout.strip():
        return {"committed": False, "reason": "index has pre-existing staged files"}
    msg = (
        "chore(jev-gates): 周期复盘自动演进关卡清单\n\n" + "\n".join(f"- {s}" for s in summaries)
        + "\n\nCo-authored-by: factory-droid[bot] <138933559+factory-droid[bot]@users.noreply.github.com>"
    )
    if g("add", DEFAULT_GATES_FILENAME).returncode != 0 or (
        cr := g("commit", "-m", msg, "--", DEFAULT_GATES_FILENAME)
    ).returncode != 0:
        return {"committed": False, "reason": "git add/commit failed"}
    return {
        "committed": True, "sha": g("rev-parse", "--short", "HEAD").stdout.strip(),
        "pushed_remotes": [r for r in ("origin", "github") if g("push", r, "main", t=30).returncode == 0],
    }


def _valid_script(hwf_home: Path, rel: str) -> bool:
    if not rel or (p := Path(rel)).is_absolute() or ".." in p.parts or p.parts[0] not in ("scripts", "tests"):
        return False
    try:
        res = (hwf_home / p).resolve()
        return res.is_file() and (res.relative_to(hwf_home.resolve()) is not None)
    except (OSError, ValueError):
        return False


def apply_gate_updates(
    raw_updates: Sequence[Mapping[str, Any]], telemetry_summary: Mapping[str, Any], *, hwf_home: Path = HWF_HOME,
    state_dir: Any = None, now_ts: Any = None, verify_fn: Any = None,
    auto_git_sync: bool = False, git_runner: Any = None,
) -> dict[str, Any]:
    ov_path = gates_override_path(hwf_home, state_dir)
    mk = lambda ap, rj, v=True, g=None: {
        "applied": ap, "rejected": rj, "verified": v,
        "git": g or {"committed": False}, "override_path": str(ov_path),
    }
    if not raw_updates:
        return mk([], [])
    ts = time.time() if now_ts is None else now_ts
    today = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    _, _, base_cfg = _load_base_readonly(hwf_home)
    ov_existed = ov_path.is_file()
    orig_ov_text = ov_path.read_text(encoding="utf-8") if ov_existed else ""
    ov = _normalize_override(json.loads(orig_ov_text)) if ov_existed else _empty_override()
    cfg = _merge_gates_override(base_cfg, ov)
    base_ids = {t: {str(r["rule_id"]) for r in (base_cfg.get(t) or ())} for t in RULE_TABLES}
    stats_idx = {
        (t, str(s.get("rule_id"))): s for t, rows in (telemetry_summary.get("rules_30d") or {}).items() for s in rows
    }
    ret_ts = {
        str(r["rule_id"]): rts for r in (cfg.get("retired_rules") or [])
        if r.get("rule_id") and (rts := parse_iso_ts(r.get("retired_at"))) is not None
    }
    applied, rejected, tuned, adds_done = [], [], set(), 0
    for item in raw_updates[:8]:
        if not isinstance(item, Mapping):
            continue
        op, tgt, reason = (str(item.get(k) or "").strip() for k in ("op", "target", "reason"))
        rid = str(item.get("rule_id") or item.get("key") or "").strip()
        rej = lambda msg, k="rule_id": rejected.append(
            {"op": op, "target": tgt, **({k: rid} if k and rid else {}), "reason": msg}
        )
        ok = lambda summ, **kw: applied.append({"op": op, "target": tgt, **kw, "summary": summ, "reason": reason})
        if op == "add_rule":
            ext_k = "fix_hint_zh" if tgt == "gate4_semantic_lint" else "error_zh"
            req_v = {k: str(item.get(k) or "").strip() for k in _REQ_FIELDS}
            ext_v = str(item.get(ext_k) or "").strip()
            act_n = sum(1 for r in cfg.get(tgt, ()) if r.get("enabled", True)) if tgt in RULE_TABLES else 0
            checks = (
                (adds_done >= MAX_ADDS_PER_RUN, "exceeded max 2 new rules"),
                (tgt not in RULE_TABLES, f"invalid table {tgt!r}"),
                (tgt in RULE_TABLES and act_n >= MAX_ACTIVE_RULES[tgt], "active limit reached"),
                (not RULE_ID_RE.match(rid), "invalid rule_id"),
                (any(r.get("rule_id") == rid for r in cfg.get(tgt, ())), "rule_id already exists"),
                (rid in ret_ts and ts - ret_ts[rid] < 14 * 86400, "retired within last 14 days"),
                (int(item.get("evidence_count") or 0) < 2 or not reason, "requires evidence_count >= 2"),
                (not all(req_v.values()) or not ext_v, "missing required fields"),
            )
            if err := next((m for bad, m in checks if bad), None):
                rej(err)
                continue
            thr = round(min(0.92, max(0.75, float(item.get("threshold") or 0.82))), 2)
            extra = (
                {"severity": "advisory"} if tgt == "gate4_semantic_lint"
                else {"allow_on_error_alt": bool(item.get("allow_on_error_alt", True))} if tgt == "gate5_media_guard"
                else {"min_outer_chars": max(0, int(item.get("min_outer_chars") or 0)),
                      "kinds": [str(k) for k in (item.get("kinds") or ["todo", "risk", "answer", "delivery-done"])]}
            )
            new_rule = {
                "rule_id": rid, "enabled": True, "protected": False, "threshold": thr,
                "created_at": today, **req_v, "added_reason": reason[:240], ext_k: ext_v, **extra,
            }
            cfg[tgt].append(new_rule)
            ov_t = ov["rules"][tgt]
            ov_t["retired"] = [x for x in ov_t["retired"] if x != rid]
            ov_t["added"] = [r for r in ov_t["added"] if r.get("rule_id") != rid] + [clone_plain(new_rule)]
            adds_done += 1
            ok(f"新增 {tgt}.{rid}", rule_id=rid, title_zh=req_v["title_zh"], threshold=thr)
        elif op == "retire_rule":
            idx = next((i for i, r in enumerate(cfg.get(tgt, ())) if r.get("rule_id") == rid), None)
            if tgt not in RULE_TABLES or idx is None:
                rej("rule_id not found")
                continue
            rule, st = cfg[tgt][idx], stats_idx.get((tgt, rid)) or {}
            ev, ex = int(st.get("evals_30d") or 0), int(st.get("exempts_30d") or 0)
            sup = str(item.get("superseded_by_script") or "").strip()
            ok_ret = (
                bool(st.get("retirement_eligible")) or (ev >= 10 and ex / max(1, ev) >= 0.50)
                or (float(st.get("age_days") or 0.0) >= 14.0 and _valid_script(hwf_home, sup))
            )
            if rule.get("protected") or not ok_ret:
                rej("protected rule" if rule.get("protected") else "retirement criteria not met")
                continue
            rem = cfg[tgt].pop(idx)
            ret_ts[rid] = ts
            ret_entry = {
                "target": tgt, "rule_id": rid, "title_zh": rem.get("title_zh", ""), "retired_at": iso_local(ts),
                "reason": reason or "auto-retired", "evals_30d": ev, "hits_30d": int(st.get("hits_30d") or 0),
            }
            cfg.setdefault("retired_rules", []).append(ret_entry)
            ov_t = ov["rules"][tgt]
            ov_t["added"] = [r for r in ov_t["added"] if r.get("rule_id") != rid]
            ov_t["tuned"].pop(rid, None)
            if rid in base_ids[tgt] and rid not in ov_t["retired"]:
                ov_t["retired"].append(rid)
            ov["retired_rules"].append(ret_entry)
            ok(f"淘汰 {tgt}.{rid}", rule_id=rid, title_zh=rem.get("title_zh", ""))
        elif op == "tune_threshold":
            id_f = "key" if tgt == "thresholds" else "rule_id"
            try:
                prop = float(item["new_threshold"])
            except (KeyError, TypeError, ValueError):
                rej("missing numeric new_threshold", id_f)
                continue
            holder = (
                (cfg.get("thresholds") or {}).get(rid) if tgt == "thresholds"
                else next((r for r in cfg[tgt] if r.get("rule_id") == rid), None) if tgt in RULE_TABLES else None
            )
            if (tgt, rid) in tuned or not isinstance(holder, dict):
                rej("already tuned or not found", id_f)
                continue
            val_k, lo, hi, up = (
                ("value", float(holder["min"]), float(holder["max"]), False) if tgt == "thresholds"
                else ("threshold", 0.65, 0.95, True)
            )
            old_v, prot = float(holder[val_k]), bool(holder.get("protected"))
            delta = prop - old_v
            new_v = round(min(hi, max(lo, old_v + max(-MAX_THRESHOLD_STEP, min(MAX_THRESHOLD_STEP, delta)))), 2)
            loosen = (prop > old_v or new_v > old_v) if up else (prop < old_v or new_v < old_v)
            err = (
                "protected threshold cannot be loosened" if (prot and loosen)
                else "change smaller than 0.02" if abs(delta) < MIN_THRESHOLD_STEP
                else "already at boundary" if new_v == old_v else None
            )
            if err:
                rej(err, id_f)
                continue
            holder[val_k] = new_v
            if tgt == "thresholds":
                ov["thresholds"][rid] = new_v
            else:
                ov["rules"][tgt]["tuned"][rid] = new_v
                for ar in ov["rules"][tgt]["added"]:
                    if ar.get("rule_id") == rid:
                        ar["threshold"] = new_v
            tuned.add((tgt, rid))
            ok(f"调优 {tgt}.{rid}: {old_v}->{new_v}", **{id_f: rid, "old": old_v, "new": new_v})
        else:
            rej(f"unsupported op {op!r}", "")
    if not applied:
        return mk([], rejected)
    ov["updated_at"] = iso_local(ts)
    try:
        _merge_gates_override(base_cfg, ov)
        atomic_write_text(ov_path, json.dumps(ov, ensure_ascii=False, indent=2) + "\n")
        clear_cache()
        ok_v, detail = (verify_fn or _default_verify_suite)(hwf_home)
        _req(ok_v, f"regression suite failed: {detail}")
    except Exception as exc:
        if ov_existed:
            atomic_write_text(ov_path, orig_ov_text)
        else:
            ov_path.unlink(missing_ok=True)
        clear_cache()
        return mk([], [*rejected, {"op": "rollback", "reason": str(exc)}], False)
    append_jsonl(
        (state_dir or (hwf_home / "state")) / CHANGELOG_FILENAME,
        {"at": iso_local(ts), "applied": applied, "rejected": rejected, "override_path": str(ov_path)},
    )
    # 自动演进落盘至不入库的 state/jev-gates.override.json，保持运行目录代码区只读，不再对其执行 git commit/push。
    git_info = {"committed": False, "reason": "runtime override stored in state/"} if auto_git_sync else None
    return mk(applied, rejected, True, git_info)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect Jev gates config and telemetry.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate")
    ps = sub.add_parser("stats")
    ps.add_argument("--days", type=float, default=3.5)
    ps.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "validate":
        cfg = load_gates_config(HWF_HOME)
        ov_p = gates_override_path(HWF_HOME)
        print(json.dumps({
            "ok": True, "override_active": ov_p.is_file(),
            "rule_counts": {t: len(cfg[t]) for t in RULE_TABLES},
        }))
        return 0
    now = time.time()
    s = summarize_gate_telemetry(HWF_HOME / "state", HWF_HOME, now - float(args.days) * 86400.0, now)
    out = json.dumps(s, ensure_ascii=False, indent=2) if args.json else "\n".join([
        f"Jev Gates Summary (last {args.days:g}d / 30d)",
        *(f"  - {g}: total={i['total']} outcomes={i['outcomes']}" for g, i in sorted(s["window_by_gate"].items())),
        *(f"  * [{t}] {r['rule_id']} thr={r['threshold']} evals={r['evals_30d']} hits={r['hits_30d']}"
          for t in RULE_TABLES for r in s["rules_30d"][t]),
    ])
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
