#!/usr/bin/env python3
"""验证基座内网 GitLab 私有仓多机同步器：零入侵业务仓、严禁同步 GitHub、多机语义合并。

用法：
  python3 ~/.hwf/scripts/verify-sync.py init <gitlab-remote-url> [--host <gitlab-host>]
  python3 ~/.hwf/scripts/verify-sync.py pull [--min-interval 300]
  python3 ~/.hwf/scripts/verify-sync.py push [-m "说明"]
  python3 ~/.hwf/scripts/verify-sync.py status [--json]
  python3 ~/.hwf/scripts/verify-sync.py auto-init [--runtime ~/.hwf]
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import verify_base as VB
from hwf_core.io import (
    atomic_write_json,
    atomic_write_text,
    file_lock,
    hwf_home,
    iso_local,
    parse_iso_ts,
    read_json_dict,
    read_jsonl,
)
from hwf_core.proc import parse_git_remote

SYNC_META_FILENAME = ".verify-sync.json"
SYNC_LOCK_FILENAME = ".verify-sync.lock"
DEFAULT_BRANCH = "main"
DEFAULT_SYNC_INTERVAL_S = 900
MAX_PUSH_ATTEMPTS = 2
SHAREABLE_FILES = frozenset({
    "manifest.yaml",
    "rules.yaml",
    "baselines.json",
    "learnings.jsonl",
    "changelog.jsonl",
})
RETROSPECT_DIGESTS_DIR = "retrospect-digests"
RETROSPECT_TEAM_META = "_team.json"
_RETROSPECT_SLOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{4}$")
_RETROSPECT_MEMBER_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$")
ROOT_TRACKED_FILES = frozenset({".gitignore", "README.md"})
README_TEMPLATE = """# team-up 验证基座共享仓（仅内网 GitLab）

本仓库由 `team-up` 的 `scripts/verify-sync.py` 自动维护，用于在多台机器之间共享各内网 GitLab 项目的确定性验证基座（`manifest.yaml`、`rules.yaml`、`baselines.json`、`learnings.jsonl`、`changelog.jsonl`）。

- 零入侵业务仓库：不往任何业务仓写入配置文件。
- 仅同步内网 GitLab 项目：`.gitignore` 与脚本双重白名单拦截 GitHub 与纯本地项目，且严禁将本仓库推送至 GitHub。
- 本机路径（`local.json`）、提交凭证（`receipts/`）与高频统计（`telemetry.jsonl`）仅留每台机器本地，不入库。
"""


class SyncError(RuntimeError):
    """验证基座同步一般错误（网络/命令异常）。"""


class SyncSecurityError(SyncError):
    """安全红线拦截（如目标远端指向 GitHub 或非白名单域名）。"""


def is_forbidden_host(host: str) -> bool:
    """硬拦截 GitHub 及其子域名，确保验证基座绝不共享到 GitHub。"""
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return True
    return h == "github.com" or h.endswith(".github.com") or h.startswith("github.")


def _slug_prefix_for_host(host: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", str(host or "").strip().lower()).strip("_.") + "__"


def _normalize_hosts(hosts: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in hosts:
        h = str(raw or "").strip().lower().rstrip(".")
        if not h:
            continue
        if is_forbidden_host(h):
            raise SyncSecurityError(f"禁止将 {h} 加入验证基座同步白名单（严禁同步 GitHub）")
        if h not in out:
            out.append(h)
    return out


def validate_sync_remote(
    remote_url: str,
    *,
    allowed_hosts: Optional[Sequence[str]] = None,
    allow_local_remote: bool = False,
) -> tuple[str, str]:
    """校验同步远端 URL：严禁 GitHub，必须命中白名单内网 GitLab 域名。返回 (host, project)。"""
    raw = str(remote_url or "").strip()
    if not raw:
        raise SyncSecurityError("同步远端地址不能为空")
    if "github.com" in raw.lower():
        raise SyncSecurityError(f"安全拦截：禁止将验证基座同步到 GitHub（{raw}）")
    if allow_local_remote and (raw.startswith("/") or raw.startswith("file://")):
        hosts = _normalize_hosts(allowed_hosts or ())
        if not hosts:
            raise SyncSecurityError("本地测试远端必须显式提供 allowed_hosts")
        return hosts[0], Path(raw.removeprefix("file://")).stem
    parsed = parse_git_remote(raw)
    if not parsed:
        raise SyncSecurityError(f"无法解析同步远端 Git 地址（仅支持标准 SSH/HTTPS GitLab 地址）：{raw}")
    host, project = parsed[0].lower(), parsed[1].strip("/")
    if is_forbidden_host(host):
        raise SyncSecurityError(f"安全拦截：禁止将验证基座同步到 {host}")
    if allowed_hosts:
        allow_set = set(_normalize_hosts(allowed_hosts))
        if host not in allow_set:
            raise SyncSecurityError(f"安全拦截：远端域名 {host} 不在允许的 GitLab 白名单中（允许：{', '.join(sorted(allow_set))}）")
    return host, project


def render_gitignore(allowed_hosts: Sequence[str]) -> str:
    """生成白名单式 .gitignore：默认全忽略，仅放行白名单 GitLab 项目的共享文件。"""
    hosts = _normalize_hosts(allowed_hosts)
    lines = [
        "# 由 team-up verify-sync.py 自动生成：默认全忽略，仅白名单放行内网 GitLab 项目的可共享基座文件与脱敏复盘摘要",
        "*",
        "!.gitignore",
        "!README.md",
        f"!{RETROSPECT_DIGESTS_DIR}/",
        f"!{RETROSPECT_DIGESTS_DIR}/{RETROSPECT_TEAM_META}",
        f"!{RETROSPECT_DIGESTS_DIR}/*/",
        f"!{RETROSPECT_DIGESTS_DIR}/*/*.json",
        "",
    ]
    for h in hosts:
        pfx = _slug_prefix_for_host(h)
        lines.append(f"!{pfx}*/")
        for fname in sorted(SHAREABLE_FILES):
            lines.append(f"!{pfx}*/{fname}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def is_shareable_relpath(relpath: str, allowed_hosts: Sequence[str]) -> bool:
    """代码层二次校验：确认待暂存/跟踪文件严格符合白名单，杜绝本机隐私或 GitHub 项目泄露。"""
    norm = str(relpath or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm or ".." in norm.split("/"):
        return False
    if norm in ROOT_TRACKED_FILES:
        return True
    parts = norm.split("/")
    if parts[0] == RETROSPECT_DIGESTS_DIR:
        if len(parts) == 2 and parts[1] == RETROSPECT_TEAM_META:
            return True
        return (
            len(parts) == 3
            and bool(_RETROSPECT_SLOT_RE.fullmatch(parts[1]))
            and bool(_RETROSPECT_MEMBER_FILE_RE.fullmatch(parts[2]))
        )
    if len(parts) != 2:
        return False
    slug, fname = parts
    if fname not in SHAREABLE_FILES:
        return False
    low = slug.lower()
    if low.startswith(("github.com__", "local__")) or ".github.com__" in low:
        return False
    prefixes = tuple(_slug_prefix_for_host(h) for h in _normalize_hosts(allowed_hosts))
    return any(low.startswith(p) for p in prefixes)


def _git(
    repo: Path,
    *args: str,
    timeout: int = 30,
    runner: Callable[..., Any] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    return runner(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _must_git(
    repo: Path,
    *args: str,
    timeout: int = 30,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    r = _git(repo, *args, timeout=timeout, runner=runner)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        raise SyncError(f"git {' '.join(args)} 失败：{detail}")
    return (r.stdout or "").strip()


def _ensure_git_identity(broot: Path, *, runner: Callable[..., Any] = subprocess.run) -> None:
    if not _git(broot, "config", "user.name", runner=runner).stdout.strip():
        _git(broot, "config", "user.name", "team-up-verify-sync", runner=runner)
    if not _git(broot, "config", "user.email", runner=runner).stdout.strip():
        _git(broot, "config", "user.email", "verify-sync@team-up.local", runner=runner)


def _verify_repo_remotes(
    broot: Path,
    *,
    allowed_hosts: Sequence[str],
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """每次拉取/推送前核对仓库全部 remote，阻断任何指向 GitHub 或非白名单域名的远端。"""
    r = _git(broot, "remote", runner=runner)
    if r.returncode != 0:
        raise SyncError("无法读取共享仓 remote 列表")
    remotes = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    origin_url = ""
    for name in remotes:
        if name.lower() == "github" or "github" in name.lower():
            raise SyncSecurityError(f"安全拦截：共享仓存在禁止的远端名 {name!r}")
        u = _must_git(broot, "remote", "get-url", name, runner=runner)
        validate_sync_remote(u, allowed_hosts=allowed_hosts, allow_local_remote=allow_local_remote)
        if name == "origin":
            origin_url = u
    if not origin_url:
        raise SyncError("共享仓缺少 origin 远端，请先执行 verify-sync.py init <url>")
    return origin_url


def _meta_path(broot: Path) -> Path:
    return broot / SYNC_META_FILENAME


def _load_meta(broot: Path) -> dict[str, Any]:
    return read_json_dict(_meta_path(broot)) if _meta_path(broot).is_file() else {}


def _save_meta(broot: Path, meta: Mapping[str, Any]) -> None:
    atomic_write_json(_meta_path(broot), dict(meta))


def _default_config_hosts(runtime: Optional[Path] = None) -> list[str]:
    cfg_p = (runtime or hwf_home()) / "gitlab-inbox.config.json"
    if not cfg_p.is_file():
        return []
    host = str(read_json_dict(cfg_p).get("host") or "").strip().lower()
    if host and not is_forbidden_host(host):
        return [host]
    return []


def _effective_allowed_hosts(broot: Path, explicit: Optional[Sequence[str]] = None) -> list[str]:
    if explicit:
        return _normalize_hosts(explicit)
    meta = _load_meta(broot)
    if isinstance(meta.get("allowed_hosts"), list) and meta["allowed_hosts"]:
        return _normalize_hosts(meta["allowed_hosts"])
    r = _git(broot, "remote", "get-url", "origin")
    if r.returncode == 0 and r.stdout.strip():
        parsed = parse_git_remote(r.stdout.strip())
        if parsed and not is_forbidden_host(parsed[0]):
            return [parsed[0].lower()]
    return _default_config_hosts()


def sanitize_shareable_base(bdir: Path) -> bool:
    """剥离本机绝对路径与用户名（main_root 迁入 local.json，report_file 改相对路径），幂等返回是否改动。"""
    changed = False
    mp = bdir / "manifest.yaml"
    if mp.is_file():
        m = VB.load_yaml(mp, default={})
        if isinstance(m, dict) and "main_root" in m:
            mr = str(m.pop("main_root") or "").strip()
            if mr:
                VB.save_local_meta(bdir, main_root=mr)
            VB.dump_yaml(mp, m)
            changed = True

    mroot = VB.load_local_main_root(bdir)
    lp = bdir / "learnings.jsonl"
    if lp.is_file():
        rows = read_jsonl(lp)
        dirty_l = False
        new_rows: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict) and (rf := str(row.get("report_file") or "")):
                nr = VB.portable_report_path(rf, mroot)
                if nr != rf:
                    row = {**row, "report_file": nr}
                    dirty_l = True
            new_rows.append(row)
        if dirty_l:
            atomic_write_text(lp, "\n".join(json.dumps(x, ensure_ascii=False) for x in new_rows) + "\n")
            changed = True

    cp = bdir / "changelog.jsonl"
    if cp.is_file():
        rows = read_jsonl(cp)
        dirty_c = False
        new_rows = []
        for row in rows:
            if isinstance(row, dict) and isinstance(bm := row.get("before_manifest"), dict) and "main_root" in bm:
                row = {**row, "before_manifest": VB.strip_local_manifest_fields(bm)}
                dirty_c = True
            new_rows.append(row)
        if dirty_c:
            atomic_write_text(cp, "\n".join(json.dumps(x, ensure_ascii=False) for x in new_rows) + "\n")
            changed = True
    return changed


def _ts_key(val: Any) -> float:
    return float(parse_iso_ts(str(val or "")) or 0.0)


def _merge_tombstone_map(
    remote_map: Any, local_map: Any,
) -> dict[str, dict[str, Any]]:
    """合并两端退场墓碑字典（id/domain -> {retired_at, reason}），同键取较新记录。"""
    merged: dict[str, dict[str, Any]] = {}
    for src in (remote_map, local_map):
        if isinstance(src, Mapping):
            for k, v in src.items():
                key = str(k or "").strip()
                if not key:
                    continue
                rec = dict(v) if isinstance(v, Mapping) else {"retired_at": str(v or "")}
                if key not in merged or _ts_key(rec.get("retired_at")) >= _ts_key(merged[key].get("retired_at")):
                    merged[key] = rec
        elif isinstance(src, list):
            for item in src:
                if isinstance(item, Mapping):
                    key = str(item.get("id") or item.get("domain") or "").strip()
                    if not key:
                        continue
                    rec = {k: v for k, v in item.items() if k not in ("id", "domain")}
                    if key not in merged or _ts_key(rec.get("retired_at")) >= _ts_key(merged[key].get("retired_at")):
                        merged[key] = rec
                elif key := str(item or "").strip():
                    merged.setdefault(key, {"retired_at": ""})
    return merged


def _merge_manifest_docs(remote_doc: Mapping[str, Any], local_doc: Mapping[str, Any]) -> dict[str, Any]:
    """合并两端 manifest.yaml：按更新时间选基座标量，保留双方演进门禁，并用退场墓碑防止已删项复活。"""
    r_ts = _ts_key(remote_doc.get("updated_at"))
    l_ts = _ts_key(local_doc.get("updated_at"))
    primary, secondary = (dict(local_doc), dict(remote_doc)) if l_ts >= r_ts else (dict(remote_doc), dict(local_doc))
    merged = VB.strip_local_manifest_fields(primary) or {}

    retired_gates = _merge_tombstone_map(remote_doc.get("retired_gates"), local_doc.get("retired_gates"))
    retired_domains = _merge_tombstone_map(
        remote_doc.get("retired_high_risk_domains"), local_doc.get("retired_high_risk_domains")
    )

    def _gate_is_retired(item: Mapping[str, Any]) -> bool:
        gid = str(item.get("id") or "").strip()
        if not gid or gid not in retired_gates:
            return False
        ret_ts = _ts_key(retired_gates[gid].get("retired_at"))
        item_ts = max(_ts_key(item.get("re_enabled_at")), _ts_key(item.get("created_at")), _ts_key(item.get("migrated_at")))
        return ret_ts <= 0 or ret_ts >= item_ts

    for bucket in ("always", "on_paths"):
        items = [dict(x) for x in (merged.get(bucket) or ()) if isinstance(x, Mapping) and not _gate_is_retired(x)]
        seen_ids = {str(x.get("id") or "") for x in items if x.get("id")}
        for sec_item in secondary.get(bucket) or ():
            if not isinstance(sec_item, Mapping) or _gate_is_retired(sec_item):
                continue
            sid = str(sec_item.get("id") or "")
            if sid and sid not in seen_ids and str(sec_item.get("source") or "").startswith("auto-evolved"):
                items.append(dict(sec_item))
                seen_ids.add(sid)
        merged[bucket] = items

    merged["high_risk_domains"] = [
        d for d in dict.fromkeys([
            *(str(x).strip() for x in (primary.get("high_risk_domains") or ()) if str(x).strip()),
            *(str(x).strip() for x in (secondary.get("high_risk_domains") or ()) if str(x).strip()),
        ])
        if d not in retired_domains
    ]
    if retired_gates:
        merged["retired_gates"] = retired_gates
    else:
        merged.pop("retired_gates", None)
    if retired_domains:
        merged["retired_high_risk_domains"] = retired_domains
    else:
        merged.pop("retired_high_risk_domains", None)
    merged_overrides: dict[str, dict[str, Any]] = {}
    for src in (secondary, primary):
        raw_ov = src.get("gate_overrides")
        if isinstance(raw_ov, Mapping):
            for gid, val in raw_ov.items():
                gs = str(gid).strip()
                if gs and gs not in retired_gates and isinstance(val, Mapping):
                    merged_overrides[gs] = {**merged_overrides.get(gs, {}), **VB.clone_plain(dict(val))}
    if merged_overrides:
        merged["gate_overrides"] = merged_overrides
        merged["always"], merged["on_paths"] = VB.reconcile_gate_overrides(
            merged.get("always") or (),
            merged.get("on_paths") or (),
            merged_overrides,
        )
    else:
        merged.pop("gate_overrides", None)
    c_times = [t for t in (str(remote_doc.get("created_at") or ""), str(local_doc.get("created_at") or "")) if t]
    if c_times:
        merged["created_at"] = min(c_times, key=_ts_key)
    u_times = [t for t in (str(remote_doc.get("updated_at") or ""), str(local_doc.get("updated_at") or "")) if t]
    if u_times:
        merged["updated_at"] = max(u_times, key=_ts_key)
    return merged


def _merge_rules_docs(remote_doc: Mapping[str, Any], local_doc: Mapping[str, Any]) -> dict[str, Any]:
    """合并两端 rules.yaml：规则按 ID 合并统计与退场态，待拍板候选按 learning_id 去重并集。"""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _ingest_rule(r: Mapping[str, Any]) -> None:
        rid = str(r.get("id") or "").strip()
        if not rid:
            return
        if rid not in by_id:
            by_id[rid] = VB.clone_plain(dict(r))
            order.append(rid)
            return
        cur = by_id[rid]
        c_st = cur.get("stats") if isinstance(cur.get("stats"), Mapping) else {}
        n_st = r.get("stats") if isinstance(r.get("stats"), Mapping) else {}
        merged_stats = {
            "evals": max(int(c_st.get("evals") or 0), int(n_st.get("evals") or 0)),
            "hits": max(int(c_st.get("hits") or 0), int(n_st.get("hits") or 0)),
            "false_positives": max(int(c_st.get("false_positives") or 0), int(n_st.get("false_positives") or 0)),
            "last_hit_at": max(
                (str(c_st.get("last_hit_at") or ""), str(n_st.get("last_hit_at") or "")),
                key=_ts_key,
            ),
        }
        # 若任一方已退场，保留退场态避免已证伪规则复活
        if r.get("status") == "retired" and cur.get("status") != "retired":
            winner = VB.clone_plain(dict(r))
        elif cur.get("status") == "retired" and r.get("status") != "retired":
            winner = cur
        else:
            winner = VB.clone_plain(dict(r)) if _ts_key(r.get("updated_at")) >= _ts_key(cur.get("updated_at")) else cur
        winner["stats"] = merged_stats
        by_id[rid] = winner

    for src in (remote_doc, local_doc):
        for r in src.get("rules") or ():
            if isinstance(r, Mapping):
                _ingest_rule(r)

    res_by_key: dict[str, dict[str, Any]] = {}
    res_order: list[str] = []
    for src in (remote_doc, local_doc):
        for r in src.get("resolved_candidates") or ():
            if not isinstance(r, Mapping):
                continue
            key = str(r.get("learning_id") or "") or f"{r.get('decision', '')}:{r.get('summary', '')}"
            if key not in res_by_key:
                res_order.append(key)
                res_by_key[key] = VB.clone_plain(dict(r))
            elif _ts_key(r.get("resolved_at")) >= _ts_key(res_by_key[key].get("resolved_at")):
                res_by_key[key] = VB.clone_plain(dict(r))

    # 任一端已归档出队的 learning_id 不再复活到 pending_candidates
    resolved_ids = {str(v.get("learning_id") or "") for v in res_by_key.values() if v.get("learning_id")}

    cand_by_key: dict[str, dict[str, Any]] = {}
    cand_order: list[str] = []
    for src in (remote_doc, local_doc):
        for c in src.get("pending_candidates") or ():
            if not isinstance(c, Mapping):
                continue
            lid = str(c.get("learning_id") or "")
            if lid and lid in resolved_ids:
                continue
            key = lid or f"{c.get('kind', '')}:{c.get('summary', '')}"
            if key not in cand_by_key:
                cand_order.append(key)
                cand_by_key[key] = VB.clone_plain(dict(c))
            else:
                cur = cand_by_key[key]
                new_score = (int(c.get("synth_attempts") or 0), _ts_key(c.get("synth_at") or c.get("at")))
                cur_score = (int(cur.get("synth_attempts") or 0), _ts_key(cur.get("synth_at") or cur.get("at")))
                if new_score >= cur_score:
                    cand_by_key[key] = VB.clone_plain(dict(c))

    u_times = [t for t in (str(remote_doc.get("updated_at") or ""), str(local_doc.get("updated_at") or "")) if t]
    merged_doc: dict[str, Any] = {
        "schema_version": VB.SCHEMA_VERSION,
        "rules": [by_id[k] for k in order],
        "pending_candidates": [cand_by_key[k] for k in cand_order[-100:]],
        "updated_at": max(u_times, key=_ts_key) if u_times else iso_local(),
    }
    if res_order:
        merged_doc["resolved_candidates"] = [res_by_key[k] for k in res_order[-200:]]
    return merged_doc


def _merge_baselines_docs(remote_doc: Mapping[str, Any], local_doc: Mapping[str, Any]) -> dict[str, Any]:
    """合并两端 baselines.json：同基线提交取更紧棘轮，不同提交取较新定标/收紧记录。"""
    r_cmds = remote_doc.get("commands") if isinstance(remote_doc.get("commands"), Mapping) else {}
    l_cmds = local_doc.get("commands") if isinstance(local_doc.get("commands"), Mapping) else {}
    merged: dict[str, Any] = {}
    for gid in sorted(set(r_cmds) | set(l_cmds)):
        rc = r_cmds.get(gid) if isinstance(r_cmds.get(gid), Mapping) else None
        lc = l_cmds.get(gid) if isinstance(l_cmds.get(gid), Mapping) else None
        if rc and not lc:
            merged[gid] = VB.clone_plain(dict(rc))
        elif lc and not rc:
            merged[gid] = VB.clone_plain(dict(lc))
        elif rc and lc:
            r_sha = str(rc.get("baseline_sha") or "")
            l_sha = str(lc.get("baseline_sha") or "")
            if r_sha and r_sha == l_sha:
                rn, ln = int(rc.get("issue_count") or 0), int(lc.get("issue_count") or 0)
                if ln < rn:
                    merged[gid] = VB.clone_plain(dict(lc))
                elif rn < ln:
                    merged[gid] = VB.clone_plain(dict(rc))
                else:
                    r_t = max(_ts_key(rc.get("tightened_at")), _ts_key(rc.get("captured_at")))
                    l_t = max(_ts_key(lc.get("tightened_at")), _ts_key(lc.get("captured_at")))
                    merged[gid] = VB.clone_plain(dict(lc if l_t >= r_t else rc))
            else:
                r_t = max(_ts_key(rc.get("tightened_at")), _ts_key(rc.get("captured_at")))
                l_t = max(_ts_key(lc.get("tightened_at")), _ts_key(lc.get("captured_at")))
                merged[gid] = VB.clone_plain(dict(lc if l_t >= r_t else rc))
    u_times = [t for t in (str(remote_doc.get("updated_at") or ""), str(local_doc.get("updated_at") or "")) if t]
    return {
        "schema_version": VB.SCHEMA_VERSION,
        "updated_at": max(u_times, key=_ts_key) if u_times else iso_local(),
        "commands": merged,
    }


def _parse_jsonl_text(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        with suppress(ValueError):
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _merge_learnings_rows(remote_rows: Sequence[Mapping[str, Any]], local_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in (*remote_rows, *local_rows):
        if not isinstance(row, Mapping):
            continue
        d = VB.clone_plain(dict(row))
        if rf := str(d.get("report_file") or ""):
            d["report_file"] = VB.portable_report_path(rf)
        lid = str(d.get("learning_id") or "") or f"{d.get('at', '')}:{d.get('summary', '')}"
        prev = by_id.get(lid)
        if prev is None:
            by_id[lid] = d
        elif d.get("status") == "processed" and prev.get("status") != "processed":
            by_id[lid] = d
        elif prev.get("status") == "processed" and d.get("status") != "processed":
            pass
        elif _ts_key(d.get("processed_at") or d.get("at")) >= _ts_key(prev.get("processed_at") or prev.get("at")):
            by_id[lid] = d
    return sorted(by_id.values(), key=lambda x: (_ts_key(x.get("at")), str(x.get("learning_id") or "")))


def _merge_changelog_rows(remote_rows: Sequence[Mapping[str, Any]], local_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    for row in (*remote_rows, *local_rows):
        if not isinstance(row, Mapping):
            continue
        d = VB.clone_plain(dict(row))
        if isinstance(d.get("before_manifest"), Mapping):
            d["before_manifest"] = VB.strip_local_manifest_fields(d["before_manifest"])
        key = str(d.get("id") or "") or f"{d.get('at', '')}|{d.get('action', '')}|{d.get('summary', '')}"
        by_key[key] = d
    return sorted(by_key.values(), key=lambda x: (_ts_key(x.get("at")), str(x.get("id") or "")))


def merge_shareable_content(filename: str, remote_text: Optional[str], local_text: Optional[str]) -> str:
    """对单个可共享文件做确定性语义合并，彻底消除 YAML/JSON/JSONL 文本合并冲突。"""
    if remote_text is None:
        return local_text or ""
    if local_text is None:
        return remote_text
    if remote_text == local_text:
        return local_text
    if filename == "manifest.yaml":
        import yaml
        r_doc = yaml.safe_load(remote_text) or {}
        l_doc = yaml.safe_load(local_text) or {}
        merged = _merge_manifest_docs(r_doc if isinstance(r_doc, Mapping) else {}, l_doc if isinstance(l_doc, Mapping) else {})
        return yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, width=120)
    if filename == "rules.yaml":
        import yaml
        r_doc = yaml.safe_load(remote_text) or {}
        l_doc = yaml.safe_load(local_text) or {}
        merged = _merge_rules_docs(r_doc if isinstance(r_doc, Mapping) else {}, l_doc if isinstance(l_doc, Mapping) else {})
        return yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, width=120)
    if filename == "baselines.json":
        try:
            r_doc = json.loads(remote_text)
        except ValueError:
            r_doc = {}
        try:
            l_doc = json.loads(local_text)
        except ValueError:
            l_doc = {}
        merged = _merge_baselines_docs(r_doc if isinstance(r_doc, Mapping) else {}, l_doc if isinstance(l_doc, Mapping) else {})
        return json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    if filename == "learnings.jsonl":
        rows = _merge_learnings_rows(_parse_jsonl_text(remote_text), _parse_jsonl_text(local_text))
        return ("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n") if rows else ""
    if filename == "changelog.jsonl":
        rows = _merge_changelog_rows(_parse_jsonl_text(remote_text), _parse_jsonl_text(local_text))
        return ("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n") if rows else ""
    if filename == RETROSPECT_TEAM_META or filename.endswith(".json"):
        try:
            r_doc = json.loads(remote_text)
        except ValueError:
            r_doc = None
        try:
            l_doc = json.loads(local_text)
        except ValueError:
            l_doc = None
        if isinstance(r_doc, Mapping) and isinstance(l_doc, Mapping):
            if filename == RETROSPECT_TEAM_META:
                r_key = (int(r_doc.get("revision") or 0), _ts_key(r_doc.get("updated_at")))
                l_key = (int(l_doc.get("revision") or 0), _ts_key(l_doc.get("updated_at")))
                chosen = l_doc if l_key > r_key else r_doc
            else:
                rt = _ts_key(r_doc.get("collected_at") or r_doc.get("updated_at"))
                lt = _ts_key(l_doc.get("collected_at") or l_doc.get("updated_at"))
                chosen = l_doc if lt >= rt else r_doc
            return json.dumps(chosen, ensure_ascii=False, indent=2) + "\n"
        if isinstance(l_doc, Mapping):
            return json.dumps(l_doc, ensure_ascii=False, indent=2) + "\n"
        if isinstance(r_doc, Mapping):
            return json.dumps(r_doc, ensure_ascii=False, indent=2) + "\n"
    return local_text


def _iter_retrospect_relpaths(broot: Path) -> list[str]:
    out: list[str] = []
    rdir = broot / RETROSPECT_DIGESTS_DIR
    if not rdir.is_dir():
        return out
    if (rdir / RETROSPECT_TEAM_META).is_file():
        out.append(f"{RETROSPECT_DIGESTS_DIR}/{RETROSPECT_TEAM_META}")
    for slot_dir in sorted(p for p in rdir.iterdir() if p.is_dir() and _RETROSPECT_SLOT_RE.fullmatch(p.name)):
        for jf in sorted(p for p in slot_dir.iterdir() if p.is_file() and _RETROSPECT_MEMBER_FILE_RE.fullmatch(p.name)):
            out.append(f"{RETROSPECT_DIGESTS_DIR}/{slot_dir.name}/{jf.name}")
    return out


def _collect_local_shareable(broot: Path, allowed_hosts: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    if not broot.is_dir():
        return out
    for sub in sorted(p for p in broot.iterdir() if p.is_dir() and not p.name.startswith(".")):
        probe_rel = f"{sub.name}/manifest.yaml"
        if not is_shareable_relpath(probe_rel, allowed_hosts):
            continue
        sanitize_shareable_base(sub)
        for fname in sorted(SHAREABLE_FILES):
            fp = sub / fname
            if fp.is_file():
                out[f"{sub.name}/{fname}"] = fp.read_text(encoding="utf-8", errors="replace")
    for rel in _iter_retrospect_relpaths(broot):
        fp = broot / rel
        if fp.is_file():
            out[rel] = fp.read_text(encoding="utf-8", errors="replace")
    return out


def _collect_remote_shareable(
    broot: Path,
    ref: str,
    allowed_hosts: Sequence[str],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, str]:
    ls = _git(broot, "ls-tree", "-r", "--name-only", ref, runner=runner)
    if ls.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for rel in (ln.strip() for ln in ls.stdout.splitlines() if ln.strip()):
        if rel in ROOT_TRACKED_FILES or not is_shareable_relpath(rel, allowed_hosts):
            continue
        show = _git(broot, "show", f"{ref}:{rel}", runner=runner)
        if show.returncode == 0:
            out[rel] = show.stdout
    return out


def _ensure_root_files(broot: Path, allowed_hosts: Sequence[str]) -> None:
    gi = broot / ".gitignore"
    want_gi = render_gitignore(allowed_hosts)
    if not gi.is_file() or gi.read_text(encoding="utf-8", errors="replace") != want_gi:
        atomic_write_text(gi, want_gi)
    rm = broot / "README.md"
    if not rm.is_file():
        atomic_write_text(rm, README_TEMPLATE)


def _stage_allowlisted(
    broot: Path,
    allowed_hosts: Sequence[str],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> list[str]:
    """仅暂存严格通过白名单校验的文件，并自动将任何误跟踪的非白名单文件移出索引。"""
    tracked = _git(broot, "ls-files", runner=runner).stdout.splitlines()
    for rel in tracked:
        rel_s = rel.strip()
        if not rel_s:
            continue
        if not is_shareable_relpath(rel_s, allowed_hosts) or (
            rel_s.startswith(f"{RETROSPECT_DIGESTS_DIR}/") and not (broot / rel_s).is_file()
        ):
            _git(broot, "rm", "--cached", "--ignore-unmatch", "--", rel_s, runner=runner)

    to_add: list[str] = []
    for root_f in sorted(ROOT_TRACKED_FILES):
        if (broot / root_f).is_file():
            to_add.append(root_f)
    for sub in sorted(p for p in broot.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if not is_shareable_relpath(f"{sub.name}/manifest.yaml", allowed_hosts):
            continue
        sanitize_shareable_base(sub)
        for fname in sorted(SHAREABLE_FILES):
            if (sub / fname).is_file():
                to_add.append(f"{sub.name}/{fname}")
    to_add.extend(_iter_retrospect_relpaths(broot))

    if to_add:
        _must_git(broot, "add", "--", *to_add, runner=runner)
    # 最终二次把关：检查整个暂存区无任何越界路径
    staged = [ln.strip() for ln in _git(broot, "diff", "--cached", "--name-only", runner=runner).stdout.splitlines() if ln.strip()]
    bad = [p for p in staged if not is_shareable_relpath(p, allowed_hosts)]
    if bad:
        _git(broot, "reset", "HEAD", "--", *bad, runner=runner)
        raise SyncSecurityError(f"安全拦截：检测到非白名单文件企图入库：{bad}")
    return staged


def _remote_ref_exists(broot: Path, branch: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    return _git(broot, "rev-parse", "--verify", f"refs/remotes/origin/{branch}", runner=runner).returncode == 0


def _local_head_exists(broot: Path, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    return _git(broot, "rev-parse", "--verify", "HEAD", runner=runner).returncode == 0


def _merge_remote_into_local(
    broot: Path,
    branch: str,
    allowed_hosts: Sequence[str],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> bool:
    """将 origin/<branch> 语义合并到本地工作区，不触碰任何未跟踪本机文件，返回是否有合并变动。"""
    remote_ref = f"refs/remotes/origin/{branch}"
    if not _remote_ref_exists(broot, branch, runner=runner):
        return False
    local_files = _collect_local_shareable(broot, allowed_hosts)
    remote_files = _collect_remote_shareable(broot, remote_ref, allowed_hosts, runner=runner)

    # 若本地尚无 HEAD，强制检出远端分支为起点（本地可共享文件已完整快照在 local_files 中，稍后语义回填，不伤未跟踪本机态）。
    head_tracked: set[str] = set()
    if not _local_head_exists(broot, runner=runner):
        _must_git(broot, "checkout", "-f", "-B", branch, remote_ref, runner=runner)
    else:
        r_sha = _must_git(broot, "rev-parse", remote_ref, runner=runner)
        l_sha = _must_git(broot, "rev-parse", "HEAD", runner=runner)
        # 远端与本地 HEAD 一致，或远端已是本地祖先时，本地修改严格基于最新远端，
        # 绝不能拿远端旧快照反向并集合并，否则会把本地刚删除的过期基线/门禁复活。
        if r_sha == l_sha:
            return False
        if _git(broot, "merge-base", "--is-ancestor", r_sha, l_sha, runner=runner).returncode == 0:
            return False
        ls_head = _git(broot, "ls-tree", "-r", "--name-only", "HEAD", runner=runner)
        if ls_head.returncode == 0:
            head_tracked = {ln.strip() for ln in ls_head.stdout.splitlines() if ln.strip()}
        _must_git(broot, "reset", "--hard", remote_ref, runner=runner)

    all_rels = sorted(set(local_files) | set(remote_files))
    changed = False
    for rel in all_rels:
        l_txt = local_files.get(rel)
        r_txt = remote_files.get(rel)
        # 远端已清理的旧复盘摘要（原本就在本地 HEAD 中跟踪，非本次新建）不得从 local_files 复活
        if r_txt is None and rel.startswith(f"{RETROSPECT_DIGESTS_DIR}/") and rel in head_tracked:
            changed = True
            continue
        merged = merge_shareable_content(Path(rel).name, r_txt, l_txt)
        target = broot / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        cur_disk = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        if cur_disk != merged:
            atomic_write_text(target, merged)
        if l_txt != merged:
            changed = True
    _ensure_root_files(broot, allowed_hosts)
    return changed


def _classify_dirs(broot: Path, allowed_hosts: Sequence[str]) -> tuple[list[str], list[str]]:
    shared, skipped = [], []
    if not broot.is_dir():
        return shared, skipped
    for sub in sorted(p for p in broot.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if sub.name == RETROSPECT_DIGESTS_DIR:
            continue
        if is_shareable_relpath(f"{sub.name}/manifest.yaml", allowed_hosts):
            shared.append(sub.name)
        else:
            skipped.append(sub.name)
    return shared, skipped


def init_sync(
    remote_url: str,
    *,
    state_root: Optional[str | Path] = None,
    allowed_hosts: Optional[Sequence[str]] = None,
    branch: str = DEFAULT_BRANCH,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """将本机 verify-bases 目录安全绑定到内网 GitLab 私有共享仓并完成首次双向同步。"""
    host, _ = validate_sync_remote(remote_url, allowed_hosts=allowed_hosts, allow_local_remote=allow_local_remote)
    hosts = _normalize_hosts([*(allowed_hosts or ()), host])
    broot = VB.bases_root(state_root)
    broot.mkdir(parents=True, exist_ok=True)

    with file_lock(broot / SYNC_LOCK_FILENAME):
        if not (broot / ".git").exists():
            r = _git(broot, "init", "-b", branch, runner=runner)
            if r.returncode != 0:
                _must_git(broot, "init", runner=runner)
                _git(broot, "checkout", "-B", branch, runner=runner)
        _ensure_git_identity(broot, runner=runner)
        _git(broot, "config", "push.default", "simple", runner=runner)

        if _git(broot, "remote", "get-url", "origin", runner=runner).returncode == 0:
            _must_git(broot, "remote", "set-url", "origin", remote_url, runner=runner)
        else:
            _must_git(broot, "remote", "add", "origin", remote_url, runner=runner)

        _verify_repo_remotes(broot, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner)
        _ensure_root_files(broot, hosts)
        meta = {
            **_load_meta(broot),
            "remote": remote_url,
            "branch": branch,
            "allowed_hosts": hosts,
            "initialized_at": _load_meta(broot).get("initialized_at") or iso_local(),
        }
        _save_meta(broot, meta)

        # 拉取远端（容忍全新空仓）
        fetch_r = _git(broot, "fetch", "origin", branch, timeout=30, runner=runner)
        if fetch_r.returncode == 0 and _remote_ref_exists(broot, branch, runner=runner):
            _merge_remote_into_local(broot, branch, hosts, runner=runner)

        staged = _stage_allowlisted(broot, hosts, runner=runner)
        committed = ""
        if staged:
            _must_git(broot, "commit", "-m", "chore(verify-bases): 初始化并同步内网验证基座", runner=runner)
            committed = _must_git(broot, "rev-parse", "--short", "HEAD", runner=runner)

        pushed = False
        if _local_head_exists(broot, runner=runner):
            push_r = _git(broot, "push", "-u", "origin", branch, timeout=30, runner=runner)
            if push_r.returncode != 0:
                detail = (push_r.stderr or push_r.stdout).strip()
                raise SyncError(f"首次推送共享仓失败：{detail}")
            pushed = True

        now_s = iso_local()
        meta.update(last_pull_at=now_s, last_push_at=now_s if pushed else meta.get("last_push_at", ""), last_error="")
        _save_meta(broot, meta)
        shared, skipped = _classify_dirs(broot, hosts)

    return {
        "ok": True,
        "status": "initialized",
        "base_root": str(broot),
        "remote": remote_url,
        "branch": branch,
        "allowed_hosts": hosts,
        "shared_repos": shared,
        "skipped_local_repos": skipped,
        "committed": committed,
        "pushed": pushed,
    }


def pull_bases(
    *,
    state_root: Optional[str | Path] = None,
    min_interval_s: float = 0.0,
    timeout_s: int = 20,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """从内网 GitLab 共享仓拉取最新验证基座并与本地语义合并。"""
    broot = VB.bases_root(state_root)
    if not (broot / ".git").exists():
        return {"ok": True, "status": "unconfigured"}
    meta = _load_meta(broot)
    if min_interval_s > 0:
        last_ts = _ts_key(meta.get("last_pull_at"))
        if last_ts > 0 and (time.time() - last_ts) < min_interval_s:
            return {"ok": True, "status": "cooldown"}

    hosts = _effective_allowed_hosts(broot)
    branch = str(meta.get("branch") or DEFAULT_BRANCH)
    with file_lock(broot / SYNC_LOCK_FILENAME):
        meta = _load_meta(broot)
        if min_interval_s > 0:
            last_ts = _ts_key(meta.get("last_pull_at"))
            if last_ts > 0 and (time.time() - last_ts) < min_interval_s:
                return {"ok": True, "status": "cooldown"}
        remote_url = _verify_repo_remotes(broot, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner)
        fr = _git(broot, "fetch", "origin", branch, timeout=timeout_s, runner=runner)
        if fr.returncode != 0:
            err = (fr.stderr or fr.stdout or f"exit {fr.returncode}").strip()
            meta["last_error"] = f"pull: {err[:200]}"
            _save_meta(broot, meta)
            return {"ok": False, "status": "fetch_failed", "error": err, "remote": remote_url}
        if not _remote_ref_exists(broot, branch, runner=runner):
            meta.update(last_pull_at=iso_local(), last_error="")
            _save_meta(broot, meta)
            return {"ok": True, "status": "remote_empty", "remote": remote_url}

        changed = _merge_remote_into_local(broot, branch, hosts, runner=runner)
        meta.update(last_pull_at=iso_local(), last_error="")
        _save_meta(broot, meta)
        return {"ok": True, "status": "updated" if changed else "up_to_date", "changed": changed, "remote": remote_url}


def push_bases(
    *,
    state_root: Optional[str | Path] = None,
    message: str = "",
    timeout_s: int = 30,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """并发安全提交并推送本地白名单共享基座，遇多机并发分叉自动语义合并并重试。"""
    broot = VB.bases_root(state_root)
    if not (broot / ".git").exists():
        return {"ok": True, "status": "unconfigured"}
    meta = _load_meta(broot)
    hosts = _effective_allowed_hosts(broot)
    branch = str(meta.get("branch") or DEFAULT_BRANCH)
    commit_msg = (message or "").strip() or f"chore(verify-bases): 自动同步验证基座 ({iso_local()[:16]})"

    with file_lock(broot / SYNC_LOCK_FILENAME):
        meta = _load_meta(broot)
        remote_url = _verify_repo_remotes(broot, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner)
        _ensure_git_identity(broot, runner=runner)
        _ensure_root_files(broot, hosts)

        last_err = ""
        committed = ""
        for _attempt in range(1, MAX_PUSH_ATTEMPTS + 1):
            fr = _git(broot, "fetch", "origin", branch, timeout=timeout_s, runner=runner)
            if fr.returncode == 0 and _remote_ref_exists(broot, branch, runner=runner):
                _merge_remote_into_local(broot, branch, hosts, runner=runner)

            staged = _stage_allowlisted(broot, hosts, runner=runner)
            if staged:
                _must_git(broot, "commit", "-m", commit_msg, runner=runner)
                committed = _must_git(broot, "rev-parse", "--short", "HEAD", runner=runner)

            if not _local_head_exists(broot, runner=runner):
                return {"ok": True, "status": "clean", "pushed": False, "remote": remote_url}

            # 若远端已存在且与本地 HEAD 一致，无需多余 push
            if _remote_ref_exists(broot, branch, runner=runner):
                l_sha = _must_git(broot, "rev-parse", "HEAD", runner=runner)
                r_sha = _must_git(broot, "rev-parse", f"refs/remotes/origin/{branch}", runner=runner)
                if l_sha == r_sha:
                    meta.update(last_pull_at=iso_local(), last_error="")
                    _save_meta(broot, meta)
                    return {"ok": True, "status": "clean", "pushed": False, "committed": committed, "remote": remote_url}

            pr = _git(broot, "push", "-u", "origin", branch, timeout=timeout_s, runner=runner)
            if pr.returncode == 0:
                now_s = iso_local()
                meta.update(last_pull_at=now_s, last_push_at=now_s, last_error="")
                _save_meta(broot, meta)
                return {
                    "ok": True,
                    "status": "pushed",
                    "pushed": True,
                    "committed": committed or _must_git(broot, "rev-parse", "--short", "HEAD", runner=runner),
                    "remote": remote_url,
                }
            last_err = (pr.stderr or pr.stdout or f"exit {pr.returncode}").strip()

        meta["last_error"] = f"push: {last_err[:200]}"
        _save_meta(broot, meta)
        return {"ok": False, "status": "push_failed", "pushed": False, "error": last_err, "remote": remote_url}


def derive_sibling_remote(runtime_origin_url: str, *, repo_name: str = "verify-bases") -> Optional[str]:
    """根据本机 team-up 克隆来源推导同组内网 GitLab verify-bases 仓地址；遇 GitHub 严格返回 None。"""
    raw = str(runtime_origin_url or "").strip()
    if not raw or "github.com" in raw.lower():
        return None
    parsed = parse_git_remote(raw)
    if not parsed:
        return None
    host, project = parsed[0].lower(), parsed[1].strip("/")
    if is_forbidden_host(host) or "/" not in project:
        return None
    parent_group = project.rsplit("/", 1)[0]
    if raw.startswith(("https://", "http://")):
        scheme = "https" if raw.startswith("https://") else "http"
        return f"{scheme}://{host}/{parent_group}/{repo_name}.git"
    if raw.startswith("ssh://"):
        m = re.match(r"^(ssh://[^/]+)", raw)
        if m:
            return f"{m.group(1)}/{parent_group}/{repo_name}.git"
    return f"git@{host}:{parent_group}/{repo_name}.git"


def auto_init_from_runtime(
    runtime: Optional[str | Path] = None,
    *,
    state_root: Optional[str | Path] = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """安装时按本机 team-up 来源自动探测并绑定内网共享仓（GitHub 克隆严格跳过，不可达静默跳过）。"""
    rt = Path(runtime).expanduser().resolve() if runtime else hwf_home()
    broot = VB.bases_root(state_root)
    if (broot / ".git").exists():
        return {"ok": True, "status": "already_initialized", "base_root": str(broot)}

    # 优先尊重本机 gitlab-inbox.local.json 显式配置
    loc_cfg = read_json_dict(rt / "gitlab-inbox.local.json") if (rt / "gitlab-inbox.local.json").is_file() else {}
    sync_cfg = loc_cfg.get("verify_bases_sync") if isinstance(loc_cfg.get("verify_bases_sync"), Mapping) else {}
    candidate = str(sync_cfg.get("remote") or "").strip()
    if not candidate:
        r = _git(rt, "remote", "get-url", "origin", runner=runner)
        if r.returncode != 0 or not r.stdout.strip():
            return {"ok": True, "status": "no_runtime_origin"}
        candidate = derive_sibling_remote(r.stdout.strip()) or ""
        if not candidate:
            return {"ok": True, "status": "skipped_non_gitlab_origin"}

    try:
        host, _ = validate_sync_remote(candidate)
    except SyncSecurityError as exc:
        return {"ok": True, "status": "blocked_security", "reason": str(exc)}

    probe = runner(
        ["git", "ls-remote", "--exit-code", candidate],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    # exit=0 有提交；exit=2 空仓但可连通；其他为无权限或不可达
    if probe.returncode not in (0, 2):
        return {"ok": True, "status": "remote_unreachable", "candidate": candidate}

    return init_sync(candidate, state_root=state_root, allowed_hosts=[host], runner=runner)


def sync_status(*, state_root: Optional[str | Path] = None) -> dict[str, Any]:
    broot = VB.bases_root(state_root)
    configured = (broot / ".git").exists()
    meta = _load_meta(broot)
    hosts = _effective_allowed_hosts(broot) if configured else []
    shared, skipped = _classify_dirs(broot, hosts) if configured else ([], [])
    remote = ""
    head = ""
    if configured:
        r = _git(broot, "remote", "get-url", "origin")
        remote = r.stdout.strip() if r.returncode == 0 else ""
        h = _git(broot, "rev-parse", "--short", "HEAD")
        head = h.stdout.strip() if h.returncode == 0 else ""
    return {
        "configured": configured,
        "base_root": str(broot),
        "remote": remote,
        "branch": str(meta.get("branch") or DEFAULT_BRANCH),
        "head": head,
        "allowed_hosts": hosts,
        "shared_repos": shared,
        "skipped_local_repos": skipped,
        "last_pull_at": meta.get("last_pull_at", ""),
        "last_push_at": meta.get("last_push_at", ""),
        "last_error": meta.get("last_error", ""),
    }


class VerifyBaseSyncer:
    """挂接在 gitlab-inbox.py 的后台定时同步器：每 15 分钟自动拉取并补推内网共享基座。"""

    def __init__(
        self,
        cfg: Optional[Mapping[str, Any]] = None,
        *,
        state_root: Optional[str | Path] = None,
        logger: Optional[Callable[[str], None]] = None,
    ) -> None:
        sc = cfg.get("verify_bases_sync") if isinstance(cfg, Mapping) and isinstance(cfg.get("verify_bases_sync"), Mapping) else {}
        self.enabled = bool(sc.get("enabled", True))
        self.interval_s = max(60, int(sc.get("interval_seconds", DEFAULT_SYNC_INTERVAL_S)))
        self.state_root = state_root
        self.logger = logger or (lambda m: None)
        self._thread: Optional[threading.Thread] = None
        self._last_run = 0.0

    def tick(self) -> Optional[dict[str, Any]]:
        if not self.enabled:
            return None
        broot = VB.bases_root(self.state_root)
        if not (broot / ".git").exists():
            return None
        now = time.monotonic()
        if self._last_run > 0 and (now - self._last_run) < self.interval_s:
            return None
        self._last_run = now
        pr = pull_bases(state_root=self.state_root, min_interval_s=0.0)
        if not pr.get("ok"):
            self.logger(f"verify-sync pull failed: {pr.get('error', '')[:160]}")
            return pr
        if pr.get("changed"):
            self.logger("verify-sync pulled updates from GitLab")
        psr = push_bases(state_root=self.state_root, message="chore(verify-bases): 定时同步本地基座变更")
        if psr.get("pushed"):
            self.logger(f"verify-sync pushed {psr.get('committed', '')}")
        elif not psr.get("ok"):
            self.logger(f"verify-sync push failed: {psr.get('error', '')[:160]}")
        return psr

    def tick_in_background(self) -> None:
        if not self.enabled:
            return
        broot = VB.bases_root(self.state_root)
        if not (broot / ".git").exists():
            return
        if self._thread is not None and self._thread.is_alive():
            return
        now = time.monotonic()
        if self._last_run > 0 and (now - self._last_run) < self.interval_s:
            return
        self._thread = threading.Thread(target=self._run_bg, name="verify-sync", daemon=True)
        self._thread.start()

    def _run_bg(self) -> None:
        try:
            self.tick()
        except Exception as exc:  # noqa: BLE001
            self.logger(f"verify-sync error: {exc}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="初始化并绑定内网 GitLab 共享仓（严禁 GitHub）")
    pi.add_argument("remote", help="内网 GitLab 共享仓 SSH/HTTPS 地址")
    pi.add_argument("--host", action="append", default=[], help="额外允许同步的内网 GitLab 域名")
    pi.add_argument("--branch", default=DEFAULT_BRANCH)
    pi.add_argument("--state-dir", default=None)
    pi.add_argument("--json", action="store_true")

    pl = sub.add_parser("pull", help="从共享仓拉取最新验证基座")
    pl.add_argument("--min-interval", type=float, default=0.0)
    pl.add_argument("--state-dir", default=None)
    pl.add_argument("--json", action="store_true")

    pp = sub.add_parser("push", help="提交并推送本机共享基座变更")
    pp.add_argument("-m", "--message", default="")
    pp.add_argument("--state-dir", default=None)
    pp.add_argument("--json", action="store_true")

    ps = sub.add_parser("status", help="查看验证基座共享同步状态")
    ps.add_argument("--state-dir", default=None)
    ps.add_argument("--json", action="store_true")

    pa = sub.add_parser("auto-init", help="按本机 team-up 克隆来源自动探测并接入内网共享仓（GitHub 自动跳过）")
    pa.add_argument("--runtime", default=None)
    pa.add_argument("--state-dir", default=None)
    pa.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "init":
            res = init_sync(a.remote, state_root=a.state_dir, allowed_hosts=a.host or None, branch=a.branch)
        elif a.cmd == "pull":
            res = pull_bases(state_root=a.state_dir, min_interval_s=a.min_interval)
        elif a.cmd == "push":
            res = push_bases(state_root=a.state_dir, message=a.message)
        elif a.cmd == "auto-init":
            res = auto_init_from_runtime(a.runtime, state_root=a.state_dir)
        else:
            res = sync_status(state_root=a.state_dir)
    except SyncError as exc:
        print(f"verify-sync error: {exc}", file=sys.stderr)
        return 1

    if getattr(a, "json", False) or a.cmd == "status":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
