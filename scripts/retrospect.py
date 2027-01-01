#!/usr/bin/env python3
"""周期复盘（每周二、周五 12:00）：汇总交付链路与 Jev 关卡数据并产出图文报告。"""

from __future__ import annotations

import argparse, json, os, re, secrets, shutil, socket, statistics, subprocess, sys, threading, time, webbrowser
from collections import Counter
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import gitlab_projects as GP, jev_gates as JG, role_config as RC
from hwf_core.evidence import summarize_red_green_evidence
from hwf_core.html_page import esc, render_page, table as html_table, tag
from hwf_core.io import (
    append_jsonl, atomic_write_json, fmt_local, iso_local, load_script, norm_relpath, parse_iso_ts,
    read_json, read_jsonl,
)
from hwf_core.proc import find_executable as _find_exec
from hwf_core.state_docs import read_state_top

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
STATE_DIR, PROTOCOL_SIZE_WARN_BYTES = HWF_HOME / "state", 20480
DEFAULTS = dict(
    enabled=True, weekdays=[1, 4], hour=12, minute=0, catchup_max_hours=72,
    default_lookback_days=3.5, max_lookback_days=21.0, tool="agy",
    model="gemini-4-neon-high", thinking="high", reasoning_effort="high",
    fallbacks=[{"tool": "codex", "model": "gpt-6.2-astra", "thinking": "high", "timeout_s": 600}],
    model_timeout_s=600, max_attempts_per_slot=3, retry_backoff_s=900,
    feishu_notify=True,
    auto_evolve_gates=False, auto_synth_verify=True, git_sync_gates=False,
    team_role="", feishu_chat_id="", team_aggregate_delay_minutes=15,
    team_digest_retention_days=60, member_id="", team_aggregator_id="",
)
RETROSPECT_DIGESTS_DIR, RETROSPECT_TEAM_META = "retrospect-digests", "_team.json"
_SLOT_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{4}$")
_MEMBER_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCAL_PATH_RE = re.compile(r"(?:/Users|/home)/[A-Za-z0-9._-]+(?:/[^\s`'\"，。；）)\]]*)?")
BOUNCE_HINT_RE = re.compile(r"需修改|阻断|不通过|打回|退回|失败|违规|漏|critical|advisory", re.I)
_REVIEW_REJECT_VERDICT_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*\*)?(?:结论|评审结论|审查结论)(?:\*\*)?\s*[：:]\s*[^\n]*(?:需修改|不通过|打回|退回|驳回|阻断|needs[_\s-]?fix|reject)",
    re.I,
)
_REVIEW_PASS_VERDICT_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*\*)?(?:结论|评审结论|审查结论)(?:\*\*)?\s*[：:]\s*[^\n]*(?:通过|放行|approved|pass)",
    re.I,
)
_BOUNCE_FALSE_POSITIVE_RE = re.compile(
    r"无阻断|阻断\s*[/／]\s*高风险\s*[：:]\s*无|未发现.{0,10}(?:阻断|遗漏|回归|问题)|"
    r"(?:审查|结论|复审|全部|用例|均|已)\s*(?:已)?通过|可直接放行|无回归|无越界|"
    r"已(?:全部|准确)?(?:关闭|落地|修复|解决)|全绿|全通|"
    r"前置造数|单测真实有效|独立复跑验证|仅在缺失字段时|"
    r"^[|│].{0,160}\|\s*(?:部分)?通过",
    re.I,
)
_ENV_LIMITED_RE = re.compile(r"环境受限|沙盒上限|外部环境限制", re.I)
_B_TS_FAST = re.compile(rb'"timestamp":"([^"]+)"')
_B_TS_GEN = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
_B_HC_RE = re.compile(rb"hc\s+send\s+(?:--\S+\s+)*\S+\s+(['\"])(.*?)\1", re.S)
_B_HR_RE = re.compile(rb"herdr\s+agent\s+prompt\s+(?:--\S+\s+)*\S+\s+(['\"])(.*?)\1", re.S)
_CATCHUP_RE, _TAIL_RE = re.compile(r"catch-up skip chat (\S+):"), re.compile(r"-(\d+)$")
_MEM_LINK_RE = re.compile(r"\(([^)]+\.md)\)")
_MEM_WIKI_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MEM_REF_RE = re.compile(r"(?:\.agents/(?:team-)?memory/|MEMORY\.md|共用记忆|团队记忆|记忆库)", re.I)
_MEM_DREAM_RE = re.compile(r"dream|整理|consolidat", re.I)
# 与 scripts/task-record.py 保持同口径的结构化模式匹配，避免函数名/否定句误判红绿留证义务。
_STATE_FLOW_MODE_RE = re.compile(r"^\s*[-*]?\s*流程模式[：:]\s*([^\n]+)", re.M)
_STATE_DEBUG_FLOW_RE = re.compile(
    r"(?:^|[（(，,：:\s])(?:当前模式|流程模式|交付模式|当前阶段)?[：:\s]*debug\s*(?:模式|排查|交付|流程)|/go\s+debug\b",
    re.I,
)
_STATE_DEBUG_NEG_RE = re.compile(r"(?:不走|不要|禁止|严禁|非|并非|不是|不允许|不能|免|无需)[^。\n；;]{0,16}debug", re.I)
_STATE_DEBUG_CTX_RE = re.compile(r"切换|设置项|配置项|前端页面|页面|按钮|开关|查看日志|曾开启|历史", re.I)
_STATE_HIGH_RISK_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:是否)?(?:涉及|命中|触发|触及|属于|修改|改动)?高危(?:域|路径|模块|文件)?(?:\*\*)?[：:]\s*([^\n]+)",
    re.M | re.I,
)
_STATE_HIGH_RISK_NONE_RE = re.compile(
    r"^(?:(?:无|否|非|不是|并非|暂无|无改动|无修改|(?:已)?排除|false|none|no|n/a|na|0|-+)"
    r"|(?:没有|未(?:触发|命中|涉及|触及|修改|改动)|不(?:触发|命中|涉及|包含|含))(?:(?:任何|相关|到)?(?:改动|修改|命中|触发|涉及|触及|文件|路径|模块|域|代码))?)"
    r"(?:$|[，,。；;、：:\s（(）)])",
    re.I,
)
_STATE_HIGH_RISK_POS_RE = re.compile(r"(?:命中|触发|涉及|触及|属于|修改了?|改动了?)\s*高危(?:域|路径|模块|文件)", re.I)
_STATE_HIGH_RISK_COND_RE = re.compile(
    r"(?:^|[，,。；;：:\s（(])(?:若|如果|假如|倘若|如|一旦|凡是?|只要|当|例如|比如)"
    r"[^。\n；;]{0,10}(?:命中|触发|涉及|触及|属于|修改了?|改动了?)\s*高危"
    r"|(?:涉及|命中|触发|触及|修改|改动)\s*高危(?:域|路径|模块|文件)?[^。\n；;]{0,8}(?:时|的话|场景下|情况下|条件下)",
    re.I,
)
_STATE_HIGH_RISK_NEG_RE = re.compile(
    r"(?:未命中|未触发|未涉及|未触及|未改动|未修改|不涉及|不命中|不触发|非|并非|不是|无|没有|不包含|排除|清零|归零)[^。\n；;]{0,10}高危"
    r"|高危(?:告警|问题|漏洞|项|域|路径|模块|文件)[^。\n；;]{0,8}(?:清零|归零|为\s*0|无|已修)",
    re.I,
)
_MEM_VALID_TYPES = frozenset({"user", "feedback", "project", "reference"})
_MEM_BANNED_AUTHORS = {"agy": "antigravity"}
_MEM_MAX_INDEX_LINES, _MEM_WARN_PROJ, _MEM_WARN_GLOBAL = 200, 60, 15
_MEM_NEAR_PROJ, _MEM_NEAR_GLOBAL = 50, 13
_MEM_WARN_BYTES, _MEM_ERR_BYTES = 3072, 6144
_MEM_STALE_DAYS, _MEM_DREAM_WARN_DAYS = 30.0, 14.0
_VALID_AREAS = frozenset({"交付流程", "飞书桥", "收件箱", "Jev关卡", "记忆库", "验证沉淀"})
RECEIPT_NOTE_RE = re.compile(
    r"^(@\S+\s+)?(?:已收到(?:，已转交目标 issue|目标 issue)|开始跑交付流程"
    r"|已切到(?:免打扰|详尽)模式|已清空调度者上下文)"
)
_DAY_CACHE = {}
_FMAP = (
    "state:retrospect.json history:retrospect-history.jsonl reports_dir:retrospect-reports "
    "latest_report:retrospect-latest.html cwd:retrospect-cwd inbox_state:gitlab-inbox.json "
    "feishu_state:feishu-bridge.json members_state:members.json watch_guard_log:watch-guard.log "
    "inbox_events_log:gitlab-inbox-events.log feishu_events_log:feishu-bridge-events.log "
    "proactive_records:proactive-observe.jsonl proactive_marks:proactive-marks.jsonl"
).split()


class RetrospectError(RuntimeError):
    pass


def _req(c, m):
    if not c:
        raise RetrospectError(m)


def _try(fn, d=None):
    with suppress(Exception):
        return fn()
    return d


_isd = lambda x: isinstance(x, dict)
_s = lambda v: str(v or "").strip()
_rtxt = lambda p: _try(lambda: p.read_text(encoding="utf-8", errors="replace"), "")
_jd = lambda o: json.dumps(o, ensure_ascii=False)
_run = lambda fn, c, to=10, **kw: _try(lambda: fn(c, capture_output=True, text=True, timeout=to, **kw))
log = lambda m: print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} [retrospect] {m}", flush=True)
slot_id_for = lambda dt: dt.strftime("%Y-%m-%d-%H:%M")
digest_slot_dir = lambda sid: re.sub(r"[^0-9-]", "", str(sid or ""))
find_executable = lambda n, ex=(): _find_exec(n, extra_paths=tuple(str(p) for p in ex)) or n


def _sanitize_member_id(raw) -> str:
    s = _MEMBER_SLUG_RE.sub("-", _s(raw).lower()).strip(".-_")[:48]
    return s if s and s[0].isalnum() else "member"


def resolve_member_id(cfg) -> str:
    r_cfg = cfg.get("retrospect") if _isd(cfg.get("retrospect")) else {}
    if explicit := _s(r_cfg.get("member_id")):
        return _sanitize_member_id(explicit)
    for u in (cfg.get("allowed_users") or ()):
        if us := _s(u):
            return _sanitize_member_id(us)
    return _sanitize_member_id(os.environ.get("USER") or os.environ.get("USERNAME") or _try(socket.gethostname, "member"))


def _redact_text(text, cap: int = 200) -> str:
    cleaned = _LOCAL_PATH_RE.sub("<local-path>", _s(text))
    return " ".join(cleaned.split())[:cap]


def _detect_team_up_version(hwf_home: Path, run=subprocess.run) -> str:
    r = _run(run, ["git", "-C", str(hwf_home), "describe", "--tags", "--always"], 5)
    if r and r.returncode == 0 and (ver := _s(r.stdout)):
        return ver
    r2 = _run(run, ["git", "-C", str(hwf_home), "rev-parse", "--short", "HEAD"], 5)
    return _s(r2.stdout) if (r2 and r2.returncode == 0 and _s(r2.stdout)) else "unknown"


def _digests_root(state_dir: Path) -> Path:
    return Path(state_dir) / "verify-bases" / RETROSPECT_DIGESTS_DIR


def _verify_sync_ready(state_dir: Path) -> bool:
    return (Path(state_dir) / "verify-bases" / ".git").exists()


def read_team_meta(state_dir: Path) -> dict:
    fp = _digests_root(state_dir) / RETROSPECT_TEAM_META
    d = read_json(fp, {}) if fp.is_file() else {}
    return d if _isd(d) else {}


def write_team_meta(
    state_dir: Path, *, aggregator: str = "", aggregate_delay_minutes: int = 15,
    aggregator_id: str = "", enabled: bool = True,
) -> Path:
    fp = _digests_root(state_dir) / RETROSPECT_TEAM_META
    fp.parent.mkdir(parents=True, exist_ok=True)
    prev = read_team_meta(state_dir)
    prev_rev = int(prev.get("revision") or 0) if _isd(prev) else 0
    doc = {
        "schema_version": 1,
        "revision": prev_rev + 1,
        "enabled": bool(enabled),
        "aggregator": _sanitize_member_id(aggregator) if (enabled and _s(aggregator)) else "",
        "aggregator_id": _s(aggregator_id) if enabled else "",
        "aggregate_delay_minutes": max(0, int(aggregate_delay_minutes)),
        "updated_at": iso_local(),
    }
    atomic_write_json(fp, doc, compact=False, indent=2)
    return fp


def _verify_sync_pull(state_dir: Path, *, min_interval_s: float = 0.0, run=subprocess.run, allow_local_remote: bool = False):
    if not _verify_sync_ready(state_dir):
        return {"ok": True, "status": "unconfigured"}
    vs = load_script("verify-sync.py", module_name="hwf_verify_sync")
    return vs.pull_bases(
        state_root=state_dir, min_interval_s=min_interval_s,
        allow_local_remote=allow_local_remote, runner=run,
    )


def _verify_sync_push(state_dir: Path, *, message: str, run=subprocess.run, allow_local_remote: bool = False):
    if not _verify_sync_ready(state_dir):
        return {"ok": True, "status": "unconfigured"}
    vs = load_script("verify-sync.py", module_name="hwf_verify_sync")
    return vs.push_bases(
        state_root=state_dir, message=message,
        allow_local_remote=allow_local_remote, runner=run,
    )


def build_member_digest(full_digest, *, slot_id: str, member: str, team_up_version: str = "", collected_at: str = "") -> dict:
    """从本机全量复盘数据中提取严格脱敏的成员统计摘要（零本机路径、零私聊内容、零个人记忆正文）。"""
    win = full_digest.get("window") if _isd(full_digest.get("window")) else {}
    ms = full_digest.get("maintenance_signals") if _isd(full_digest.get("maintenance_signals")) else {}
    ms_rg = ms.get("red_green_proven") if _isd(ms.get("red_green_proven")) else {}
    ms_ic = ms.get("independent_catches") if _isd(ms.get("independent_catches")) else {}
    ms_fl = ms.get("flaky_or_env_instability") if _isd(ms.get("flaky_or_env_instability")) else {}
    ms_rc = ms.get("review_convergence_and_fp") if _isd(ms.get("review_convergence_and_fp")) else {}
    dlv = full_digest.get("delivery") if _isd(full_digest.get("delivery")) else {}
    hyg = dlv.get("hygiene") if _isd(dlv.get("hygiene")) else {}
    fb = full_digest.get("feishu_bridge") if _isd(full_digest.get("feishu_bridge")) else {}
    fbl = fb.get("log_summary") if _isd(fb.get("log_summary")) else {}
    inb = full_digest.get("gitlab_inbox") if _isd(full_digest.get("gitlab_inbox")) else {}
    inbl = inb.get("log_summary") if _isd(inb.get("log_summary")) else {}
    jev = full_digest.get("jev_gates") if _isd(full_digest.get("jev_gates")) else {}
    wf = full_digest.get("workflow_health") if _isd(full_digest.get("workflow_health")) else {}
    wfp = wf.get("protocol") if _isd(wf.get("protocol")) else {}
    wfa = wf.get("auto_clear") if _isd(wf.get("auto_clear")) else {}
    mh = full_digest.get("memory_health") if _isd(full_digest.get("memory_health")) else {}

    repo_counts: Counter = Counter()
    for t in (dlv.get("active_tasks") or ()):
        if not _isd(t):
            continue
        tid = _s(t.get("task_id"))
        key = re.sub(r"-\d+(?:-[A-Za-z0-9_.-]+)?$", "", tid) if tid else "unknown"
        repo_counts[key or "unknown"] += 1

    hfr = [
        {
            "rule_id": _s(r.get("rule_id")),
            "hits_30d": int(r.get("hits_30d") or 0),
            "exemptions_30d": int(r.get("exemptions_30d") or 0),
        }
        for r in (ms_rc.get("high_friction_rules") or ())
        if _isd(r) and _s(r.get("rule_id"))
    ][:8]

    return {
        "schema_version": 1,
        "slot": digest_slot_dir(slot_id),
        "slot_id": str(slot_id),
        "member": _sanitize_member_id(member),
        "collected_at": collected_at or iso_local(),
        "team_up_version": _s(team_up_version) or "unknown",
        "window": {k: win.get(k) for k in ("since", "until", "since_label", "until_label", "hours") if k in win},
        "maintenance_signals": {
            "red_green_proven": {
                "proven_tasks": int(ms_rg.get("proven_tasks") or 0),
                "required_tasks": int(ms_rg.get("required_tasks") or 0),
                "active_tasks": int(ms_rg.get("active_tasks") or dlv.get("active_tasks_count") or 0),
                "env_error_red_runs": int(ms_rg.get("env_error_red_runs") or 0),
                "invalid_evidence_runs": int(ms_rg.get("invalid_evidence_runs") or 0),
            },
            "independent_catches": {
                "gate_blocks": int(ms_ic.get("gate_blocks") or 0),
                "evolved_test_catches": int(ms_ic.get("evolved_test_catches") or 0),
                "evolved_test_independent_catches": int(ms_ic.get("evolved_test_independent_catches") or 0),
                "hotfix_7d_total": int(ms_ic.get("hotfix_7d_total") or 0),
            },
            "gate_duration_hotspots": [
                {
                    "repo_id": _s(hp.get("repo_id")),
                    "cmd_id": _s(hp.get("cmd_id")),
                    "runs": int(hp.get("runs") or 0),
                    "total_s": round(float(hp.get("total_s") or 0.0), 2),
                }
                for hp in (ms.get("gate_duration_hotspots") or ())
                if _isd(hp) and _s(hp.get("cmd_id"))
            ][:8],
            "flaky_or_env_instability": {
                "gate_env_errors": int(ms_fl.get("gate_env_errors") or 0),
                "flaky_shas": [
                    {"repo_id": _s(x.get("repo_id")), "sha": _s(x.get("sha"))[:12]}
                    for x in (ms_fl.get("flaky_shas") or ())
                    if _isd(x) and _s(x.get("sha"))
                ][:10],
                "top_cmd_env_errors": {
                    str(k): int(v or 0)
                    for k, v in (ms_fl.get("top_cmd_env_errors") or {}).items()
                    if int(v or 0) > 0
                } if _isd(ms_fl.get("top_cmd_env_errors")) else {},
            },
            "review_convergence_and_fp": {
                "pass_rounds": int(ms_rc.get("pass_rounds") or 0),
                "needs_fix_rounds": int(ms_rc.get("needs_fix_rounds") or 0),
                "escalate_rounds": int(ms_rc.get("escalate_rounds") or 0),
                "arch_unlocks": int(ms_rc.get("arch_unlocks") or 0),
                "user_unlocks": int(ms_rc.get("user_unlocks") or 0),
                "high_friction_rules": hfr,
            },
        },
        "delivery": {
            "active_tasks_count": int(dlv.get("active_tasks_count") or 0),
            "repos": dict(repo_counts),
            "watch_guard_events_count": int(dlv.get("watch_guard_events_count") or 0),
            "worktree_count": int(hyg.get("worktree_count") or 0),
            "idle_member_panes": int(hyg.get("idle_member_panes") or 0),
            "bounce_samples": [_redact_text(s, 180) for s in (dlv.get("review_test_bounce_samples") or ()) if _s(s)][:8],
            "env_limited_samples": [_redact_text(s, 180) for s in (dlv.get("env_limited_test_samples") or ()) if _s(s)][:5],
        },
        "feishu_bridge": {
            "created_issues": int(fbl.get("created_issues") or 0),
            "bound_issues": int(fbl.get("bound_issues") or 0),
            "intent_failed": int(fbl.get("intent_failed") or 0),
            "api_or_catchup_errors": int(fbl.get("api_or_catchup_errors") or 0),
            "poll_failed": int(fbl.get("poll_failed") or 0),
            "hot_reloads": int(fbl.get("hot_reloads") or 0),
            "held_unsent_notes_count": int(fb.get("held_unsent_notes_count") or 0),
        },
        "gitlab_inbox": {
            "launched_team_up": int(inbl.get("launched_team_up") or 0),
            "open_origins_count": int(inb.get("open_origins_count") or 0),
            "followed_issues_count": int(inb.get("followed_issues_count") or 0),
            "poll_failed": int(inbl.get("poll_failed") or 0),
            "poll_timeouts": int(inbl.get("poll_timeouts") or 0),
            "prompt_rejected": int(inbl.get("prompt_rejected") or 0),
            "hot_reloads": int(inbl.get("hot_reloads") or 0),
            "protocol_rev": _s(inb.get("protocol_rev"))[:12],
            "proactive_verdicts": dict(inb.get("proactive_verdicts_in_window") or {}),
        },
        "jev_gates": {
            "events_total": int(jev.get("total_events") or 0),
            "high_friction_rules": hfr,
        },
        "workflow_health": {
            "protocol_kb": float(wfp.get("kb") or 0.0),
            "auto_clear_cleared": int(wfa.get("cleared") or 0),
            "auto_clear_deferred": int(wfa.get("deferred") or 0),
            "warnings": [_redact_text(w, 160) for w in (wf.get("warnings") or ()) if _s(w)][:8],
        },
        "memory_health": {
            "available": bool(mh.get("available")),
            "total_entries": int(mh.get("total_entries") or 0),
            "broken_anchors_count": int(mh.get("broken_anchors_count") or 0),
            "structural_errors_count": int(mh.get("structural_errors_count") or 0),
            "memory_reference_rate": mh.get("memory_reference_rate"),
        },
    }


def write_member_digest(state_dir: Path, member_digest: dict) -> Path:
    slot = _s(member_digest.get("slot"))
    member = _sanitize_member_id(member_digest.get("member"))
    _req(bool(_SLOT_DIR_RE.fullmatch(slot)), f"illegal digest slot: {slot!r}")
    fp = _digests_root(state_dir) / slot / f"{member}.json"
    fp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(fp, member_digest, compact=False, indent=2)
    return fp


def load_slot_digests(state_dir: Path, slot_id: str) -> list[dict]:
    sdir = _digests_root(state_dir) / digest_slot_dir(slot_id)
    if not sdir.is_dir():
        return []
    out = []
    for jf in sorted(p for p in sdir.iterdir() if p.is_file() and p.suffix == ".json" and not p.name.startswith("_")):
        d = read_json(jf, None)
        if _isd(d) and _s(d.get("member")):
            out.append(d)
    return out


def prune_old_digests(state_dir: Path, *, now_ts: float, retention_days: float = 60.0) -> list[str]:
    rdir = _digests_root(state_dir)
    if not rdir.is_dir():
        return []
    cutoff = now_ts - max(1.0, float(retention_days)) * 86400.0
    removed = []
    for sd in sorted(p for p in rdir.iterdir() if p.is_dir() and _SLOT_DIR_RE.fullmatch(p.name)):
        dt = _try(lambda n=sd.name: datetime.strptime(n, "%Y-%m-%d-%H%M").timestamp())
        if dt is not None and dt < cutoff:
            shutil.rmtree(sd, ignore_errors=True)
            removed.append(sd.name)
    return removed


def aggregate_team_digests(base_digest: dict, member_digests, *, slot_id: str) -> dict:
    """将全队脱敏成员摘要与汇总机基座/规则体检做确定性聚合，并自动提炼跨人共性痛点。"""
    by_member: dict[str, dict] = {}
    for md in (member_digests or ()):
        if not _isd(md) or not (mb := _sanitize_member_id(md.get("member"))):
            continue
        prev = by_member.get(mb)
        if prev is None or (parse_any_ts(md.get("collected_at")) or 0.0) >= (parse_any_ts(prev.get("collected_at")) or 0.0):
            by_member[mb] = md
    digests = [by_member[k] for k in sorted(by_member)]
    if not digests:
        return dict(base_digest)

    out = json.loads(json.dumps(base_digest, ensure_ascii=False))
    versions: dict[str, list[str]] = {}
    per_member, repo_tasks = [], Counter()
    rg_proven = rg_req = rg_active = rg_env = rg_inv = 0
    ic_blocks = ic_catches = ic_indep = ic_hotfix = 0
    fl_env_errors = 0
    rc_pass = rc_fix = rc_esc = rc_arch = rc_user = 0
    dlv_tasks = dlv_wg = dlv_wt = dlv_idle = 0
    fb_created = fb_bound = fb_intent = fb_api = fb_poll = fb_reload = fb_held = 0
    inb_launch = inb_open = inb_fol = inb_poll = inb_to = inb_rej = inb_reload = 0
    pro_verdicts: Counter = Counter()
    hotspots: dict[tuple[str, str], dict] = {}
    flaky_seen: dict[tuple[str, str], dict] = {}
    cmd_env_counts: Counter = Counter()
    cmd_env_members: dict[str, set[str]] = {}
    hfr_map: dict[str, dict] = {}
    hfr_members: dict[str, set[str]] = {}
    infra_members: dict[str, set[str]] = {
        "feishu_api_errors": set(), "feishu_intent_failed": set(),
        "inbox_poll_failed": set(), "inbox_prompt_rejected": set(),
        "watch_guard_events": set(),
    }
    bounces, env_lims, team_warns = [], [], []
    for d in digests:
        mb = _sanitize_member_id(d.get("member"))
        ver = _s(d.get("team_up_version")) or "unknown"
        versions.setdefault(ver, []).append(mb)
        ms = d.get("maintenance_signals") if _isd(d.get("maintenance_signals")) else {}
        rg = ms.get("red_green_proven") if _isd(ms.get("red_green_proven")) else {}
        ic = ms.get("independent_catches") if _isd(ms.get("independent_catches")) else {}
        fl = ms.get("flaky_or_env_instability") if _isd(ms.get("flaky_or_env_instability")) else {}
        rc = ms.get("review_convergence_and_fp") if _isd(ms.get("review_convergence_and_fp")) else {}
        dlv = d.get("delivery") if _isd(d.get("delivery")) else {}
        fb = d.get("feishu_bridge") if _isd(d.get("feishu_bridge")) else {}
        inb = d.get("gitlab_inbox") if _isd(d.get("gitlab_inbox")) else {}
        wf = d.get("workflow_health") if _isd(d.get("workflow_health")) else {}

        rg_proven += int(rg.get("proven_tasks") or 0)
        rg_req += int(rg.get("required_tasks") or 0)
        rg_active += int(rg.get("active_tasks") or dlv.get("active_tasks_count") or 0)
        rg_env += int(rg.get("env_error_red_runs") or 0)
        rg_inv += int(rg.get("invalid_evidence_runs") or 0)

        ic_blocks += int(ic.get("gate_blocks") or 0)
        ic_catches += int(ic.get("evolved_test_catches") or 0)
        ic_indep += int(ic.get("evolved_test_independent_catches") or 0)
        ic_hotfix = max(ic_hotfix, int(ic.get("hotfix_7d_total") or 0))

        for hp in (ms.get("gate_duration_hotspots") or ()):
            if not _isd(hp) or not _s(hp.get("cmd_id")):
                continue
            hk = (_s(hp.get("repo_id")), _s(hp.get("cmd_id")))
            ent = hotspots.setdefault(hk, {"repo_id": hk[0], "cmd_id": hk[1], "runs": 0, "total_s": 0.0, "members": set()})
            ent["runs"] += int(hp.get("runs") or 0)
            ent["total_s"] = round(ent["total_s"] + float(hp.get("total_s") or 0.0), 2)
            ent["members"].add(mb)

        fl_env_errors += int(fl.get("gate_env_errors") or 0)
        for fx in (fl.get("flaky_shas") or ()):
            if _isd(fx) and _s(fx.get("sha")):
                fk = (_s(fx.get("repo_id")), _s(fx.get("sha"))[:12])
                flaky_seen.setdefault(fk, {"repo_id": fk[0], "sha": fk[1]})
        for ek, ev in (fl.get("top_cmd_env_errors") or {}).items() if _isd(fl.get("top_cmd_env_errors")) else ():
            if (cnt := int(ev or 0)) > 0:
                cmd_env_counts[str(ek)] += cnt
                cmd_env_members.setdefault(str(ek), set()).add(mb)

        rc_pass += int(rc.get("pass_rounds") or 0)
        rc_fix += int(rc.get("needs_fix_rounds") or 0)
        rc_esc += int(rc.get("escalate_rounds") or 0)
        rc_arch += int(rc.get("arch_unlocks") or 0)
        rc_user += int(rc.get("user_unlocks") or 0)
        for hr in (rc.get("high_friction_rules") or ()):
            if not _isd(hr) or not (rid := _s(hr.get("rule_id"))):
                continue
            he = hfr_map.setdefault(rid, {"rule_id": rid, "hits_30d": 0, "exemptions_30d": 0})
            he["hits_30d"] += int(hr.get("hits_30d") or 0)
            he["exemptions_30d"] += int(hr.get("exemptions_30d") or 0)
            hfr_members.setdefault(rid, set()).add(mb)

        dlv_tasks += int(dlv.get("active_tasks_count") or 0)
        dlv_wg += int(dlv.get("watch_guard_events_count") or 0)
        dlv_wt += int(dlv.get("worktree_count") or 0)
        dlv_idle += int(dlv.get("idle_member_panes") or 0)
        for rk, rv in (dlv.get("repos") or {}).items() if _isd(dlv.get("repos")) else ():
            repo_tasks[str(rk)] += int(rv or 0)
        for bs in (dlv.get("bounce_samples") or ()):
            len(bounces) < 20 and _s(bs) and bounces.append(f"[{mb}] {bs}")
        for es in (dlv.get("env_limited_samples") or ()):
            len(env_lims) < 12 and _s(es) and env_lims.append(f"[{mb}] {es}")

        fb_created += int(fb.get("created_issues") or 0)
        fb_bound += int(fb.get("bound_issues") or 0)
        fb_intent += int(fb.get("intent_failed") or 0)
        fb_api += int(fb.get("api_or_catchup_errors") or 0)
        fb_poll += int(fb.get("poll_failed") or 0)
        fb_reload += int(fb.get("hot_reloads") or 0)
        fb_held += int(fb.get("held_unsent_notes_count") or 0)

        inb_launch += int(inb.get("launched_team_up") or 0)
        inb_open += int(inb.get("open_origins_count") or 0)
        inb_fol += int(inb.get("followed_issues_count") or 0)
        inb_poll += int(inb.get("poll_failed") or 0)
        inb_to += int(inb.get("poll_timeouts") or 0)
        inb_rej += int(inb.get("prompt_rejected") or 0)
        inb_reload += int(inb.get("hot_reloads") or 0)
        for pk, pv in (inb.get("proactive_verdicts") or {}).items() if _isd(inb.get("proactive_verdicts")) else ():
            pro_verdicts[str(pk)] += int(pv or 0)

        int(fb.get("api_or_catchup_errors") or 0) > 0 and infra_members["feishu_api_errors"].add(mb)
        int(fb.get("intent_failed") or 0) > 0 and infra_members["feishu_intent_failed"].add(mb)
        int(inb.get("poll_failed") or 0) > 0 and infra_members["inbox_poll_failed"].add(mb)
        int(inb.get("prompt_rejected") or 0) > 0 and infra_members["inbox_prompt_rejected"].add(mb)
        int(dlv.get("watch_guard_events_count") or 0) > 0 and infra_members["watch_guard_events"].add(mb)

        wlist = [w for w in (wf.get("warnings") or ()) if _s(w)]
        per_member.append({
            "member": mb,
            "team_up_version": ver,
            "active_tasks": int(dlv.get("active_tasks_count") or 0),
            "red_green_proven": int(rg.get("proven_tasks") or 0),
            "gate_blocks": int(ic.get("gate_blocks") or 0),
            "gate_env_errors": int(fl.get("gate_env_errors") or 0),
            "review_pass": int(rc.get("pass_rounds") or 0),
            "review_needs_fix": int(rc.get("needs_fix_rounds") or 0),
            "inbox_launched": int(inb.get("launched_team_up") or 0),
            "inbox_errors": int(inb.get("poll_failed") or 0) + int(inb.get("prompt_rejected") or 0),
            "feishu_errors": int(fb.get("api_or_catchup_errors") or 0) + int(fb.get("intent_failed") or 0),
            "warnings_count": len(wlist),
            "collected_at": _s(d.get("collected_at")),
        })

    sorted_hotspots = sorted(
        ({**{k: v for k, v in h.items() if k != "members"}, "members": sorted(h["members"])} for h in hotspots.values()),
        key=lambda x: x["total_s"], reverse=True,
    )
    cross_patterns = []
    for ek, mset in sorted(cmd_env_members.items(), key=lambda kv: (-len(kv[1]), -cmd_env_counts[kv[0]], kv[0])):
        if len(mset) >= 2:
            cross_patterns.append({
                "kind": "门禁环境故障", "key": ek, "members": sorted(mset),
                "summary": f"{ek} 在 {len(mset)} 名成员机器上共报环境故障 {cmd_env_counts[ek]} 次",
            })
    for rid, mset in sorted(hfr_members.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(mset) >= 2:
            cross_patterns.append({
                "kind": "高豁免误伤规则", "key": rid, "members": sorted(mset),
                "summary": f"规则 {rid} 在 {len(mset)} 名成员机器上触发高频豁免",
            })
    for hp in sorted_hotspots:
        if len(hp["members"]) >= 2 and hp["total_s"] >= 30.0:
            cross_patterns.append({
                "kind": "门禁耗时热点", "key": f"{hp['repo_id']}:{hp['cmd_id']}", "members": hp["members"],
                "summary": f"{hp['cmd_id']} 在 {len(hp['members'])} 名成员机器累计耗时 {hp['total_s']}s（{hp['runs']} 次）",
            })
    infra_labels = {
        "feishu_api_errors": "飞书桥拉取/接口报错",
        "feishu_intent_failed": "飞书秘书意图解析失败",
        "inbox_poll_failed": "GitLab 收件箱轮询失败",
        "inbox_prompt_rejected": "收件箱消息投递被拒",
        "watch_guard_events": "调度者静默停滞守卫触发",
    }
    for ik, mset in infra_members.items():
        if len(mset) >= 2:
            cross_patterns.append({
                "kind": "运行链路异常", "key": ik, "members": sorted(mset),
                "summary": f"{infra_labels[ik]} 在 {len(mset)} 名成员机器上均有发生",
            })
    real_versions = {v: sorted(ms) for v, ms in versions.items() if v and v != "unknown"}
    if len(real_versions) >= 2:
        v_desc = "；".join(f"{v}（{','.join(ms)}）" for v, ms in sorted(real_versions.items()))
        cross_patterns.append({
            "kind": "版本不一致", "key": "team_up_version",
            "members": sorted({m for ms in real_versions.values() for m in ms}),
            "summary": f"成员运行中的 team-up 版本不统一：{v_desc}",
        })
        team_warns.append(f"成员 team-up 版本不统一：{v_desc}")

    out["maintenance_signals"] = {
        "red_green_proven": {
            "proven_tasks": rg_proven, "required_tasks": rg_req, "active_tasks": rg_active,
            "proven_task_ids": list((out.get("maintenance_signals") or {}).get("red_green_proven", {}).get("proven_task_ids") or ()),
            "env_error_red_runs": rg_env, "invalid_evidence_runs": rg_inv,
        },
        "independent_catches": {
            "gate_blocks": ic_blocks, "evolved_test_catches": ic_catches,
            "evolved_test_independent_catches": ic_indep, "hotfix_7d_total": ic_hotfix,
        },
        "gate_duration_hotspots": sorted_hotspots[:10],
        "flaky_or_env_instability": {
            "gate_env_errors": fl_env_errors,
            "flaky_shas": list(flaky_seen.values())[:15],
            "top_cmd_env_errors": dict(cmd_env_counts.most_common(8)),
        },
        "review_convergence_and_fp": {
            "pass_rounds": rc_pass, "needs_fix_rounds": rc_fix, "escalate_rounds": rc_esc,
            "arch_unlocks": rc_arch, "user_unlocks": rc_user,
            "high_friction_rules": sorted(hfr_map.values(), key=lambda x: -x["exemptions_30d"])[:8],
        },
    }
    if _isd(out.get("delivery")):
        out["delivery"]["active_tasks_count"] = dlv_tasks
        out["delivery"]["watch_guard_events_count"] = dlv_wg
        out["delivery"]["review_test_bounce_samples"] = bounces
        out["delivery"]["env_limited_test_samples"] = env_lims
        if _isd(out["delivery"].get("hygiene")):
            out["delivery"]["hygiene"]["worktree_count"] = dlv_wt
            out["delivery"]["hygiene"]["idle_member_panes"] = dlv_idle
    if _isd(out.get("feishu_bridge")):
        out["feishu_bridge"]["held_unsent_notes_count"] = fb_held
        if _isd(fbl_o := out["feishu_bridge"].get("log_summary")):
            fbl_o.update(
                created_issues=fb_created, bound_issues=fb_bound, intent_failed=fb_intent,
                api_or_catchup_errors=fb_api, poll_failed=fb_poll, hot_reloads=fb_reload,
            )
    if _isd(out.get("gitlab_inbox")):
        out["gitlab_inbox"]["open_origins_count"] = inb_open
        out["gitlab_inbox"]["followed_issues_count"] = inb_fol
        out["gitlab_inbox"]["proactive_verdicts_in_window"] = dict(pro_verdicts)
        if _isd(inbl_o := out["gitlab_inbox"].get("log_summary")):
            inbl_o.update(
                launched_team_up=inb_launch, poll_failed=inb_poll,
                poll_timeouts=inb_to, prompt_rejected=inb_rej, hot_reloads=inb_reload,
            )
    if _isd(out.get("workflow_health")):
        if _isd(wfr_o := out["workflow_health"].get("review_budget")):
            wfr_o.update(
                pass_rounds=rc_pass, needs_fix_rounds=rc_fix, escalate_rounds=rc_esc,
                arch_unlocks=rc_arch, user_unlocks=rc_user,
            )
        if team_warns:
            out["workflow_health"]["warnings"] = list(dict.fromkeys([
                *(out["workflow_health"].get("warnings") or ()), *team_warns,
            ]))
    out["team_summary"] = {
        "enabled": True,
        "slot": digest_slot_dir(slot_id),
        "slot_id": str(slot_id),
        "members_count": len(digests),
        "members": [m["member"] for m in per_member],
        "versions": {k: sorted(v) for k, v in sorted(versions.items())},
        "per_member": per_member,
        "cross_member_patterns": cross_patterns,
        "per_repo_tasks": dict(repo_tasks.most_common(12)),
    }
    return out


def _day_base(day, tz):
    if (b := _DAY_CACHE.get(k := day + tz)) is not None:
        return b
    t2 = "+00:00" if tz in ("Z", "z") else tz
    if (b := _try(lambda: datetime.fromisoformat(f"{day}T00:00:00{t2}").timestamp())) is not None:
        len(_DAY_CACHE) > 2048 and _DAY_CACHE.clear()
        _DAY_CACHE[k] = b
    return b


def parse_any_ts(val):
    s = _s(val)
    if len(s) >= 19 and s[4] == "-" == s[7] and s[13] == ":" == s[16]:
        if (b := _day_base(s[:10], s[19:].lstrip(".0123456789"))) is not None:
            with suppress(ValueError):
                return b + int(s[11:13]) * 3600 + int(s[14:16]) * 60 + int(s[17:19])
    return (parse_iso_ts(s) or parse_iso_ts(s[:19])) if s else None


class Files:
    append_jsonl, read_jsonl, read_json = map(staticmethod, (append_jsonl, read_jsonl, read_json))
    load_state = lambda self: json.loads(self.state.read_text()) if self.state.exists() else {}
    save_state = lambda self, d: atomic_write_json(self.state, d, compact=False, indent=1)

    def __init__(self, state_dir=None):
        self.dir = d = state_dir or STATE_DIR
        [setattr(self, kv.split(":")[0], d / kv.split(":")[1]) for kv in _FMAP]


def due_slots(now_ts, weekdays, hour, minute):
    _req(days := {int(d) for d in weekdays}, "weekdays 空")
    dt = datetime.fromtimestamp(now_ts)
    ms = [
        c for d in range(21) if (day := dt - timedelta(days=d)).weekday() in days
        and (c := day.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)) <= dt
    ]
    _req(len(ms) >= 2, "无法算槽位")
    return (slot_id_for(ms[0]), ms[0].timestamp()), (slot_id_for(ms[1]), ms[1].timestamp())


def _extract_real_bounce_lines(text, *, top, fn):
    """仅抽取存在真实未解决问题的打回/失败行，排除复审通过、无阻断项、已修复总结及环境受限说明。"""
    if not text:
        return [], []
    # 评审文档整体结论已明确通过且无打回结论时，整篇跳过不计入打回样本
    if top == "reviews":
        has_reject = bool(_REVIEW_REJECT_VERDICT_RE.search(text))
        has_pass = bool(_REVIEW_PASS_VERDICT_RE.search(text)) or (
            ("结论通过" in text or "审查通过" in text or "可直接放行" in text or "全部通过，未发现" in text)
            and not has_reject
        )
        if has_pass and not has_reject:
            return [], []

    bounces, env_limited = [], []
    seen = set()
    for ln in text.splitlines():
        s = ln.strip()
        if len(s) < 6 or s.startswith("<!--"):
            continue
        if top == "testing" and _ENV_LIMITED_RE.search(s):
            norm_e = re.sub(r"\s+", " ", s)[:120]
            if norm_e not in seen:
                seen.add(norm_e)
                env_limited.append(s[:200])
            continue
        if not BOUNCE_HINT_RE.search(s):
            continue
        if _BOUNCE_FALSE_POSITIVE_RE.search(s):
            continue
        # 跳过纯 commit 标题列表行（如 "3. `abc123` — `fix(...): 修复...失败...`"）
        if re.match(r"^(?:[-*]|\d+\.)\s*`[0-9a-f]{7,40}`", s):
            continue
        norm_b = re.sub(r"\s+", " ", s)[:120]
        if norm_b in seen:
            continue
        seen.add(norm_b)
        bounces.append(s[:200])
        if len(bounces) >= 2:
            break
    return bounces, env_limited[:2]


def _is_red_green_required(state_text: str, *, high_risk_touched: bool = False, total_ev_runs: int = 0) -> bool:
    """判定任务是否须具备红绿留证：仅认结构化 debug/高危声明、gate 实测高危触及或已产留证文件。"""
    if total_ev_runs > 0 or high_risk_touched:
        return True
    rs = state_text or ""
    if not rs:
        return False
    skip_debug_scan = False
    if m := _STATE_FLOW_MODE_RE.search(rs):
        mv = m.group(1).strip().lower()
        # 与 task-record.py 一致：常规/标准优先判定，避免「常规（由 debug 升级）」误判为 debug。
        if any(w in mv for w in ("常规", "标准", "standard")):
            skip_debug_scan = True
        elif "debug" in mv and not _STATE_DEBUG_NEG_RE.search(mv):
            return True
    for raw in rs.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if (
            not skip_debug_scan
            and _STATE_DEBUG_FLOW_RE.search(ln)
            and not _STATE_DEBUG_NEG_RE.search(ln)
            and not _STATE_DEBUG_CTX_RE.search(ln)
        ):
            return True
        if fm := _STATE_HIGH_RISK_FIELD_RE.match(ln):
            val = fm.group(1).strip()
            if val and not _STATE_HIGH_RISK_NONE_RE.match(val) and not _STATE_HIGH_RISK_NEG_RE.search(val):
                return True
            continue
        for clause in re.split(r"[。；;]", ln):
            cl = clause.strip()
            if (
                cl
                and _STATE_HIGH_RISK_POS_RE.search(cl)
                and not _STATE_HIGH_RISK_NEG_RE.search(cl)
                and not _STATE_HIGH_RISK_COND_RE.search(cl)
            ):
                return True
    return False


def _collect_task_dir(td, since, now):
    hrs, trs, bnc, envl, fail_arts, seen_bnc, hi, lo, mx, rev, dev = (
        set(), set(), [], [], [], set(), now + 60.0, float("inf"), -1.0, 0, 0,
    )
    high_risk_touched = False
    for rt, ds, fs in os.walk(td):
        ds[:] = [d for d in ds if not d.startswith(".")]
        rel = () if rt == str(td) else Path(rt).relative_to(td).parts
        top = rel[0] if rel else ""
        is_loop_dir = top.startswith("loop-")
        for fn in fs:
            mt = None if fn.startswith(".") else _try(lambda p=os.path.join(rt, fn): os.lstat(p).st_mtime)
            if mt is None or not (since <= mt <= hi):
                continue
            lo, mx, dev = min(lo, mt), max(mx, mt), dev + (top == "development")
            hrs.add(int(mt // 3600))
            if top in ("reviews", "testing") or (is_loop_dir and fn.lower().startswith("review-r") and fn.lower().endswith(".md")):
                eff_top = "reviews" if (top == "reviews" or is_loop_dir) else top
                rev += eff_top == "reviews"
                top == "testing" and trs.add(rel[1] if len(rel) >= 2 else fn)
                if fn.lower().endswith(".md") and (len(bnc) < 4 or len(envl) < 2):
                    fp = Path(rt, fn)
                    rb, re_lim = _extract_real_bounce_lines(_rtxt(fp), top=eff_top, fn=fn)
                    if rb and len(fail_arts) < 4:
                        fail_arts.append(str(fp))
                    rel_label = "/".join((*rel, fn)) if rel else fn
                    for item in rb:
                        key = re.sub(r"\s+", " ", item)[:100]
                        if key not in seen_bnc and len(bnc) < 4:
                            seen_bnc.add(key)
                            bnc.append(f"{td.name}/{rel_label}: {item}")
                    for item in re_lim:
                        if len(envl) < 2:
                            envl.append(f"{td.name}/{rel_label}: {item}")
            elif (top == "" or is_loop_dir) and fn.startswith("repo-gate") and fn.endswith(".json"):
                fp = Path(rt, fn)
                gj = _try(lambda p=fp: json.loads(_rtxt(p)), None)
                if _isd(gj):
                    if gj.get("high_risk_touched") or (
                        _isd(gj.get("report")) and gj["report"].get("high_risk_touched")
                    ):
                        high_risk_touched = True
                    if (
                        is_loop_dir
                        and fn.startswith("repo-gate-")
                        and len(fail_arts) < 4
                        and str(gj.get("status") or "") in ("violation", "env_error")
                    ):
                        fail_arts.append(str(fp))
    if mx < 0:
        return None
    ev_sum = summarize_red_green_evidence([td], since_ts=since, until_ts=hi)
    te_red = int(ev_sum["red_count"])
    te_green = int(ev_sum["green_count"])
    env_err_cnt = len(ev_sum.get("env_error_red_cases") or ())
    inv_cnt = len(ev_sum.get("invalid_runs") or ())
    total_ev_runs = te_red + te_green + inv_cnt
    sf = td / "STATE.md"
    rs = _rtxt(sf) if sf.is_file() else ""
    ti, sh, ah = (read_state_top(rs) if rs else {}), round((mx - lo) / 3600.0, 2), len(hrs)
    nbk = Counter(
        str(r.get("kind") or "unknown") for ln in _rtxt(td / "notes.jsonl").splitlines()
        if '"at"' in ln and _isd(r := _try(lambda s=ln: json.loads(s)))
        and (ts := parse_any_ts(r.get("at"))) is not None and since <= ts <= hi
    )
    ev_required = _is_red_green_required(rs, high_risk_touched=high_risk_touched, total_ev_runs=total_ev_runs)
    return dict(
        task_id=td.name, path=str(td), state_path=str(sf) if rs else "", active_hours=ah,
        window_span_hours=sh, idle_or_wait_hours_est=round(max(0.0, sh - ah), 2),
        state_kb=round(len(rs.encode()) / 1024.0, 1) if rs else 0.0,
        state_lines=rs.count("\n") + 1 if rs else 0, notify_mode=ti.get("通知模式", ""),
        stage=ti.get("当前阶段", ""), waiting_user=ti.get("待用户事项", ""),
        notes_in_window=sum(nbk.values()), notes_by_kind=dict(nbk), reviews_touched=rev,
        testing_rounds_touched=len(trs), dev_artifacts_touched=dev, bounce_samples=bnc[:4],
        env_limited_samples=envl[:2],
        failure_artifacts=fail_arts[:4],
        test_evidence_red=te_red, test_evidence_green=te_green,
        test_evidence_env_errors=env_err_cnt,
        test_evidence_invalid=inv_cnt,
        red_green_required=ev_required,
        red_green_proven=bool(ev_sum["proven"]),
    )


def _collect_omp_sessions(root, since):
    out = []
    for jf in (sorted(root.rglob("*.jsonl")) if root.exists() else ()):
        if not (st := _try(jf.stat)) or st.st_mtime < since or (raw := _try(jf.read_bytes)) is None:
            continue
        ln_n = raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))
        pl = [len(m.group(2).decode("utf-8", "replace"))
              for p, tk in ((_B_HC_RE, b"hc send"), (_B_HR_RE, b"herdr agent prompt"))
              if tk in raw for m in p.finditer(raw)]
        comp = (sum(b'"compaction"' in l or b"remote-compacted" in l for l in raw.splitlines())
                if b"remote-compacted" in raw else raw.count(b'"compaction"'))
        an = raw.count(b'"async":true') + (raw.count(b'"async": true') if b'"async": ' in raw else 0)
        tsl = _B_TS_FAST.findall(raw)
        if len(tsl) < ln_n and b'"timestamp"' in raw:
            tsl = _B_TS_GEN.findall(raw)
        gaps, prev, ld, ltz, ll, lb = 0, -1.0, b"!", b"!", -1, 0.0
        for s in tsl:
            if not (s.startswith(ld) and len(s) == ll and s.endswith(ltz)):
                if len(s) >= 19 and s[4] == 45 and s[13] == 58 == s[16]:
                    tz = s[19:]
                    b = _day_base(s[:10].decode("ascii"), tz.decode("ascii").lstrip(".0123456789"))
                    if b is None:
                        continue
                    ld, ltz, ll, lb = s[:10], tz, len(s), b - 1933008.0
                else:
                    co = parse_any_ts(s.decode("utf-8", "replace"))
                    if co is not None and co >= since:
                        gaps, prev = gaps + (prev >= 0.0 and 180.0 < co - prev < 900.0), co
                    continue
            cur = lb + s[11] * 36000 + s[12] * 3600 + s[14] * 600 + s[15] * 60 + s[17] * 10 + s[18]
            if cur >= since:
                gaps, prev = gaps + (prev >= 0.0 and 180.0 < cur - prev < 900.0), cur
        sf = str(jf)
        out.append(dict(
            session_file=sf, size_mb=round(st.st_size / 1048576, 2), lines=ln_n,
            compactions=comp, dispatched_prompts=len(pl), async_tool_calls=an,
            session_kind="member" if ".herdr-worktrees-" in sf else ("scheduler" if pl else "other"),
            prompt_chars_median=int(statistics.median(pl)) if pl else 0,
            prompt_chars_max=max(pl) if pl else 0, step_gaps_3m_to_15m=gaps))
    return sorted(out, key=lambda x: (x["size_mb"], x["dispatched_prompts"]), reverse=True)[:15]


def _filter_timed_lines(lines, since):
    dt = datetime.fromtimestamp(since)
    lo_t = (dt - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
    hi_t = (dt + timedelta(hours=2, seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
    lo_s, hi_s = lo_t.replace("T", " "), hi_t.replace("T", " ")
    kept, seen, cur, seps = [], set(), None, frozenset(("'", '"', "{", "}", "["))
    for raw in lines:
        if len(raw) >= 19 and raw[4] == "-" and raw[10] == "T" and raw[13] == ":" and "0" <= raw[0] <= "9":
            s, is_ts = raw.rstrip() if raw >= lo_t else "", True
        else:
            if not (s := raw.strip()):
                continue
            is_ts = (len(s) >= 19 and "0" <= s[0] <= "9" and s[4] == "-" == s[7]
                     and s[13] == ":" == s[16] and s[10] in ("T", " "))
        if is_ts:
            cur is not None and (k := cur[:180]) not in seen and (seen.add(k), kept.append(cur))
            lo, hi = (lo_t, hi_t) if s and s[10] == "T" else (lo_s, hi_s)
            cur = (None if not s or s < lo else s if s >= hi
                   else None if (ts := parse_any_ts(s[:19])) is not None and ts < since else s)
        elif cur is not None and len(cur) < 480:
            cur = (f"{cur} {s}" if s[0] in seps else f"{cur}{s}")[:500]
    cur is not None and cur[:180] not in seen and kept.append(cur)
    return kept


def _sum_logs(lines, rules, extras=()):
    c, smp = {k.rstrip("!"): 0 for _, k in rules}, []
    for ln in lines:
        for tk, k in rules:
            if tk in ln:
                c[k.rstrip("!")] += 1
                k.endswith("!") and len(smp) < 8 and smp.append(ln[:380])
                break
    return {"log_lines_in_window": len(lines), **c, **dict(extras), "error_samples": smp}


def _collect_gitlab_issues(host, projs, allowed, by_p, since, now, run):
    gl = find_executable("glab", (Path("/opt/homebrew/bin/glab"), Path("/usr/local/bin/glab")))
    def get(q):
        r = _run(run, [gl, "api", "--hostname", host, "-X", "GET", q], 20)
        return _try(lambda: json.loads(r.stdout)) if r and r.returncode == 0 else None
    out, me_cache = [], None
    def agent_me():
        nonlocal me_cache
        if me_cache is None:
            u = get("user")
            me_cache = str(u.get("username") or "").strip() if _isd(u) else ""
        return me_cache
    for proj in projs:
        pid = quote(proj, safe="")
        for iid in sorted(by_p.get(proj) or ())[-12:]:
            if not _isd(iss := get(f"projects/{pid}/issues/{iid}")):
                continue
            notes, seen = [], set()
            for pg in range(1, 6):
                q = f"projects/{pid}/issues/{iid}/notes?sort=desc&per_page=100"
                raw = get(q + (f"&page={pg}" if pg > 1 else ""))
                if not isinstance(raw, list) or not raw:
                    notes = None if raw is None and pg == 1 else notes
                    break
                b0, old = len(seen), None
                for n in raw:
                    if not _isd(n) or ((nid := int(n.get("id") or 0)) > 0 and nid in seen):
                        continue
                    nid > 0 and seen.add(nid)
                    ts = parse_any_ts(n.get("created_at"))
                    old = ts if ts is not None and (old is None or ts < old) else old
                    not n.get("system") and ts is not None and notes.append((ts, nid, n))
                if len(raw) < 100 or len(seen) == b0 or (old is not None and old < since):
                    break
            if notes is None:
                continue
            un = an = 0
            lats, pt, pn = [], None, None
            for ts, _, n in sorted(notes, key=lambda x: (x[0], x[1])):
                inw = ts >= since
                if str((n.get("author") or {}).get("username") or "") in allowed:
                    bd = _s(n.get("body"))
                    if "@" in bd and GP.is_addressed_to_others(bd, agent_me()):
                        continue
                    un += inw
                    if pt is None:
                        pt, pn = ts, n.get("id")
                elif not RECEIPT_NOTE_RE.match(_s(n.get("body"))):
                    an += inw
                    if pt is not None and ts >= pt:
                        inw and lats.append(round((ts - pt) / 60.0, 1))
                        pt = pn = None
            ua = round((now - pt) / 60.0, 1) if pt is not None and pt >= since and now - pt >= 1800 else None
            out.append(dict(
                project=proj, iid=iid, title=str(iss.get("title") or "")[:80],
                state=iss.get("state"), labels=iss.get("labels") or [],
                web_url=iss.get("web_url") or "", user_notes_in_window=un,
                agent_substantive_notes_in_window=an,
                reply_latency_median_min=round(statistics.median(lats), 1) if lats else None,
                reply_latency_max_min=max(lats) if lats else None,
                unanswered_user_note_id=pn if ua is not None else None, unanswered_minutes=ua))
    return out


def _parse_mem_frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n", text or "", re.S)
    if not m:
        return None, []
    data, anchors, in_anc = {}, [], False
    for ln in m.group(1).splitlines():
        if im := re.match(r"^\s*anchors:\s*\[(.*)\]\s*$", ln):
            anchors.extend(x.strip().strip("'\"") for x in im.group(1).split(",") if x.strip())
            in_anc = False
            continue
        if re.match(r"^\s*anchors:\s*$", ln):
            in_anc = True
            continue
        if in_anc:
            if bm := re.match(r"^\s*-\s+(.+?)\s*$", ln):
                anchors.append(bm.group(1).strip().strip("'\""))
                continue
            in_anc = False
        if kv := re.match(r"^\s*([a-zA-Z0-9_]+):\s*(.+?)\s*$", ln):
            data[kv.group(1)] = kv.group(2).strip().strip("'\"")
    return data, anchors


def _resolve_mem_repo(proj, projs, hwf_home, allow_home_code):
    if proj == "_global":
        return None
    if proj == "team-up":
        return hwf_home if hwf_home.is_dir() else None
    for pkey, rstr in (projs or {}).items():
        if not rstr:
            continue
        rp = Path(str(rstr)).expanduser()
        if not rp.is_dir():
            continue
        tail = str(pkey).rstrip("/").rsplit("/", 1)[-1]
        if proj in (tail, rp.name):
            return rp
    if allow_home_code:
        direct = Path.home() / "code" / proj
        if direct.is_dir():
            return direct
    return None


def _collect_memory_health(mem_root, projs, tasks, since_ts, now_ts, *, run=subprocess.run, hwf_home=HWF_HOME,
                           team_memory_root=None):
    """采集共用记忆库（支持团队项目记忆仓 + 个人记忆仓双层合并）的结构健康、锚点失真、陈旧膨胀、维护活性与交付引用信号。"""
    p_root = Path(mem_root).expanduser() if mem_root else None
    t_root = Path(team_memory_root).expanduser() if team_memory_root else None
    p_exists = bool(p_root and p_root.is_dir())
    t_exists = bool(t_root and t_root.is_dir())
    if not p_exists and not t_exists:
        return dict(
            available=False, memory_root=str(t_root or p_root or ""), total_projects=0, total_entries=0, total_kb=0.0,
            structural_errors_count=0, structural_errors_samples=[], broken_anchors_count=0,
            broken_anchors_samples=[], broken_wikilinks_count=0, bloat_entries_count=0,
            stale_30d_count=0, anchor_coverage_rate=None, near_limit_projects=[],
            commits_in_window=0, entries_added_in_window=0, entries_deleted_in_window=0,
            days_since_last_dream=None, tasks_referencing_memory=0, active_tasks_count=len(tasks or ()),
            memory_reference_rate=None, memory_reference_samples=[], uncovered_projects=[],
            projects=[], warnings=[],
        )
    allow_home = (
        (p_exists and os.path.realpath(p_root) == os.path.realpath(Path.home() / ".agents/memory"))
        or (t_exists and os.path.realpath(t_root) == os.path.realpath(Path.home() / ".agents/team-memory"))
    )
    # 合并项目目录：团队项目层优先（不扫团队仓内 _global），个人层补充 _global 与未共享项目
    proj_map: dict[str, tuple[Path, str]] = {}
    if p_exists and p_root is not None:
        for d in sorted(p_root.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.name != "skills" and (d / "MEMORY.md").is_file():
                proj_map[d.name] = (d, "personal")
    if t_exists and t_root is not None:
        for d in sorted(t_root.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.name not in ("skills", "_global") and (d / "MEMORY.md").is_file():
                proj_map[d.name] = (d, "team")
    pdirs = [proj_map[k][0] for k in sorted(proj_map)]
    gdir = (p_root / "_global") if (p_exists and p_root is not None) else None
    global_stems = {f.stem for f in gdir.glob("*.md") if f.name != "MEMORY.md"} if (gdir and gdir.is_dir()) else set()
    root = t_root if (t_exists and not p_exists) else (p_root or t_root)
    assert root is not None

    struct_errs, broken_ancs, broken_wikis, near_limits, proj_rows = [], [], [], [], []
    repo_main_trees = {}
    all_entry_stems = set()
    total_entries = total_bytes = bloat_cnt = stale_cnt = non_global_entries = non_global_anchored = 0

    for pdir in pdirs:
        pname = pdir.name
        mp = pdir / "MEMORY.md"
        idx_lines = [ln for ln in _rtxt(mp).splitlines() if ln.strip()]
        idx_files = [m.group(1) for ln in idx_lines if (m := _MEM_LINK_RE.search(ln))]
        p_errs = []
        if len(idx_lines) > _MEM_MAX_INDEX_LINES:
            p_errs.append(f"{pname}/MEMORY.md 超 {_MEM_MAX_INDEX_LINES} 行上限（{len(idx_lines)} 行）")
        disk_files = sorted(f.name for f in pdir.glob("*.md") if f.name != "MEMORY.md")
        disk_set, idx_set = set(disk_files), set(idx_files)
        stems = {f[:-3] for f in disk_files} | global_stems
        all_entry_stems.update(f[:-3] for f in disk_files)
        for miss in sorted(idx_set - disk_set):
            p_errs.append(f"{pname}/MEMORY.md 引用缺失文件：{miss}")
        for orph in sorted(disk_set - idx_set):
            p_errs.append(f"{pname}/{orph} 未登记在 MEMORY.md")
        if len(idx_files) != len(idx_set):
            dups = sorted({x for x in idx_files if idx_files.count(x) > 1})
            p_errs.append(f"{pname}/MEMORY.md 重复索引：{', '.join(dups)}")

        lim = _MEM_WARN_GLOBAL if pname == "_global" else _MEM_WARN_PROJ
        near = _MEM_NEAR_GLOBAL if pname == "_global" else _MEM_NEAR_PROJ
        if len(disk_files) >= near:
            near_limits.append(dict(project=pname, entries=len(disk_files), limit=lim, over=len(disk_files) > lim))

        repo_dir = _resolve_mem_repo(pname, projs, Path(hwf_home), allow_home)
        p_bytes = _try(lambda p=mp: p.stat().st_size, 0)
        p_anc_cov = p_anc_bad = p_bloat = p_stale = p_win_upd = 0
        by_type = Counter()

        for fn in disk_files:
            fp = pdir / fn
            st = _try(fp.stat)
            sz, mt = (st.st_size, st.st_mtime) if st else (0, 0.0)
            p_bytes += sz
            if mt >= since_ts:
                p_win_upd += 1
            if sz > _MEM_ERR_BYTES:
                p_errs.append(f"{pname}/{fn} 体积过大（{sz} B > {_MEM_ERR_BYTES} B）")
                p_bloat += 1
            elif sz > _MEM_WARN_BYTES:
                p_bloat += 1
            txt = _rtxt(fp)
            fm, anchors = _parse_mem_frontmatter(txt)
            tval = ""
            if fm is None:
                p_errs.append(f"{pname}/{fn} 缺 frontmatter")
            else:
                if not fm.get("name"):
                    p_errs.append(f"{pname}/{fn} 缺 name")
                if not fm.get("description"):
                    p_errs.append(f"{pname}/{fn} 缺 description")
                tval = str(fm.get("type") or "")
                if tval not in _MEM_VALID_TYPES:
                    p_errs.append(f"{pname}/{fn} type 非法：{tval!r}")
                else:
                    by_type[tval] += 1
                for k in ("created_by", "updated_by"):
                    av = str(fm.get(k) or "")
                    if not av:
                        p_errs.append(f"{pname}/{fn} 缺 {k}")
                    elif av in _MEM_BANNED_AUTHORS:
                        p_errs.append(f"{pname}/{fn} {k} 用非标别名 {av!r}")
            body = re.sub(r"^---\n.*?\n---\n", "", txt, count=1, flags=re.S)
            for wm in _MEM_WIKI_RE.finditer(body):
                if (tgt := wm.group(1)) not in stems:
                    broken_wikis.append(f"{pname}/{fn} -> [[{tgt}]]")
            if anchors:
                p_anc_cov += 1
                if repo_dir:
                    if repo_dir not in repo_main_trees:
                        tree_set = set()
                        if (repo_dir / ".git").exists():
                            for ref in ("origin/main", "origin/master", "main", "master"):
                                tr = _run(run, ["git", "-C", str(repo_dir), "ls-tree", "-r", "--name-only", ref], 10)
                                if tr and tr.returncode == 0 and tr.stdout.strip():
                                    tree_set = {ln.strip() for ln in tr.stdout.splitlines() if ln.strip()}
                                    break
                        repo_main_trees[repo_dir] = tree_set
                    mtree = repo_main_trees[repo_dir]
                    for anc in anchors:
                        norm_a = norm_relpath(anc)
                        if not (repo_dir / anc).exists() and norm_a not in mtree:
                            p_anc_bad += 1
                            broken_ancs.append(f"{pname}/{fn} -> {anc}（{repo_dir.name}）")
            age_d = (now_ts - mt) / 86400.0 if mt > 0 else 0.0
            if age_d >= _MEM_STALE_DAYS and tval in ("project", "reference"):
                p_stale += 1

        struct_errs.extend(p_errs)
        total_entries += len(disk_files)
        total_bytes += p_bytes
        bloat_cnt += p_bloat
        stale_cnt += p_stale
        if pname != "_global":
            non_global_entries += len(disk_files)
            non_global_anchored += p_anc_cov
        proj_rows.append(dict(
            project=pname, entries=len(disk_files), limit=lim, index_lines=len(idx_lines),
            total_kb=round(p_bytes / 1024.0, 1), by_type=dict(by_type),
            anchors_covered=p_anc_cov,
            anchor_coverage_rate=(round(p_anc_cov / len(disk_files), 3) if disk_files and pname != "_global" else None),
            broken_anchors=p_anc_bad, bloat_entries=p_bloat, stale_30d=p_stale,
            updated_in_window=p_win_upd, structural_errors=len(p_errs),
        ))

    # Git 维护活性（窗口提交数、增删条数、距上次 dream 整理天数；双层仓库分别汇总取最近整理日）
    commits_win = added_win = deleted_win = 0
    days_since_dream = None
    git_roots: list[Path] = []
    for cand in (t_root, p_root):
        if cand and cand.is_dir() and (cand / ".git").exists() and cand not in git_roots:
            git_roots.append(cand)
    for groot in git_roots:
        gl = _run(run, ["git", "-C", str(groot), "log", f"--since={iso_local(since_ts)}", "--name-status", "--format=@@@%H"])
        if gl and gl.returncode == 0:
            for ln in gl.stdout.splitlines():
                if ln.startswith("@@@"):
                    commits_win += 1
                elif ln.startswith("A\t") and ln.endswith(".md") and not ln.endswith("MEMORY.md"):
                    added_win += 1
                elif ln.startswith("D\t") and ln.endswith(".md") and not ln.endswith("MEMORY.md"):
                    deleted_win += 1
        gd = _run(run, ["git", "-C", str(groot), "log", "-n", "60", "--format=%at\t%s"])
        if gd and gd.returncode == 0:
            for ln in gd.stdout.splitlines():
                ts_s, _, subj = ln.partition("\t")
                if _MEM_DREAM_RE.search(subj) and (dts := _try(lambda s=ts_s: float(s))) is not None:
                    d_val = round(max(0.0, (now_ts - dts) / 86400.0), 1)
                    if days_since_dream is None or d_val < days_since_dream:
                        days_since_dream = d_val
                    break

    # 交付任务中记忆实际引用信号（只扫本周期活跃任务的文本交付记录，零额外开销）
    ref_tasks, ref_samples = 0, []
    stem_tokens = [s for s in all_entry_stems if len(s) >= 8]
    for t in (tasks or ()):
        td = Path(t["path"]) if _isd(t) and t.get("path") else None
        if not (td and td.is_dir()):
            continue
        hit_label = ""
        loop_files: list[Path] = []
        for lp in sorted(td.glob("loop-*")):
            if not lp.is_dir():
                continue
            for rp in sorted(lp.glob("run-*")):
                if not rp.is_dir():
                    continue
                loop_files.extend(sorted(rp.glob("prompt-*.md")))
                loop_files.extend(sorted(rp.glob("review-*.md")))
                if len(loop_files) >= 16:
                    loop_files = loop_files[:16]
                    break
            if len(loop_files) >= 16:
                break
        cand_files = [
            td / "STATE.md",
            *(sorted((td / "analysis").glob("*.md"))[:4] if (td / "analysis").is_dir() else ()),
            *(sorted((td / "reviews").glob("*.md"))[:4] if (td / "reviews").is_dir() else ()),
            *sorted(td.glob("dispatch-*.md"))[:4],
            *loop_files,
        ]
        for cf in cand_files:
            if not cf.is_file():
                continue
            txt = _rtxt(cf)
            if _MEM_REF_RE.search(txt):
                hit_label = f"{t['task_id']}/{cf.name}"
                break
            if any(f"{st}.md" in txt for st in stem_tokens):
                hit_label = f"{t['task_id']}/{cf.name}"
                break
        if hit_label:
            ref_tasks += 1
            len(ref_samples) < 5 and ref_samples.append(hit_label)

    # 活跃/配置仓库的记忆建库覆盖度
    mem_names = {r["project"] for r in proj_rows}
    uncovered_projs = []
    for pkey, rstr in sorted((projs or {}).items()):
        if not rstr or not Path(str(rstr)).expanduser().is_dir():
            continue
        tail = str(pkey).rstrip("/").rsplit("/", 1)[-1]
        rname = Path(str(rstr)).name
        if tail not in mem_names and rname not in mem_names:
            uncovered_projs.append(pkey)

    act_n = len(tasks or ())
    ref_rate = round(ref_tasks / act_n, 3) if act_n else None
    anc_rate = round(non_global_anchored / non_global_entries, 3) if non_global_entries else None
    warnings = []
    if struct_errs:
        warnings.append(f"记忆库结构错误 {len(struct_errs)} 项（{struct_errs[0]}）")
    if broken_ancs:
        warnings.append(f"{len(broken_ancs)} 处记忆代码锚点失效（{broken_ancs[0]}）")
    if near_limits:
        nl_s = "、".join(f"{x['project']} {x['entries']}/{x['limit']}" for x in near_limits[:3])
        warnings.append(f"记忆条目逼近/超限（{nl_s}）")
    if days_since_dream is not None and days_since_dream > _MEM_DREAM_WARN_DAYS:
        warnings.append(f"距上次 dream 记忆整理已 {days_since_dream:.0f} 天（建议 ≤14 天）")
    if stale_cnt >= 5:
        warnings.append(f"{stale_cnt} 条项目/参考记忆超 30 天未核对")
    if act_n >= 3 and ref_tasks == 0:
        warnings.append(f"本周期 {act_n} 个活跃任务中未观测到引用记忆库")

    return dict(
        available=True, memory_root=str(root), total_projects=len(proj_rows),
        total_entries=total_entries, total_kb=round(total_bytes / 1024.0, 1),
        structural_errors_count=len(struct_errs), structural_errors_samples=struct_errs[:8],
        broken_anchors_count=len(broken_ancs), broken_anchors_samples=broken_ancs[:10],
        broken_wikilinks_count=len(broken_wikis), bloat_entries_count=bloat_cnt,
        stale_30d_count=stale_cnt, anchor_coverage_rate=anc_rate,
        near_limit_projects=near_limits, commits_in_window=commits_win,
        entries_added_in_window=added_win, entries_deleted_in_window=deleted_win,
        days_since_last_dream=days_since_dream, tasks_referencing_memory=ref_tasks,
        active_tasks_count=act_n, memory_reference_rate=ref_rate,
        memory_reference_samples=ref_samples, uncovered_projects=uncovered_projs,
        projects=proj_rows, warnings=warnings,
    )


def _detect_low_usage_scripts(hwf_home: Path) -> list[str]:
    """真实扫描 hwf_home/scripts 顶层脚本，识别未被任何脚本/协议/技能/CI/文档引用的零引用脚本。"""
    sdir = hwf_home / "scripts"
    if not sdir.is_dir():
        return []
    py_files = sorted(p for p in sdir.glob("*.py") if not p.name.startswith("_"))
    if not py_files:
        return []
    corpus_parts: list[str] = []
    for rel in ("PROTOCOL.md", "README.md", ".gitlab-ci.yml", "install.sh", "AGENTS.md"):
        if (fp := hwf_home / rel).is_file():
            corpus_parts.append(_rtxt(fp))
    for sub in ("protocol", "skills", "docs", "omp-extensions", "templates"):
        if (sd := hwf_home / sub).is_dir():
            for fp in sd.rglob("*"):
                if fp.is_file() and fp.suffix in (".md", ".ts", ".js", ".mjs", ".yaml", ".yml", ".json"):
                    corpus_parts.append(_rtxt(fp))
    script_texts = {p.name: _rtxt(p) for p in py_files}
    ext_corpus = "\n".join(corpus_parts)
    unreferenced: list[str] = []
    for p in py_files:
        name, stem = p.name, p.stem
        mod_pat = re.compile(rf"\b(?:import|from)\s+{re.escape(stem)}\b") if stem.isidentifier() else None
        if name in ext_corpus:
            continue
        other_hit = any(
            (name in txt or (mod_pat is not None and mod_pat.search(txt)))
            for oname, txt in script_texts.items() if oname != name
        )
        if not other_hit:
            unreferenced.append(name)
    return unreferenced


def _collect_workflow_health(hwf_home, projs, inb, since, jsum, *, mem_health=None, vb_summary=None,
                             uncovered_gap=None, sweep_errors=()):
    rp = (hwf_home / "PROTOCOL.md").read_bytes() if (hwf_home / "PROTOCOL.md").is_file() else b""
    pb, pw, bt, ulk, esc_n, arch_ulk, user_ulk, vc = len(rp), len(rp) > PROTOCOL_SIZE_WARN_BYTES, 0, 0, 0, 0, 0, Counter()
    esc_files: list[str] = []
    low_scripts = _detect_low_usage_scripts(Path(hwf_home))
    ok = lambda v: (t := parse_any_ts(v)) is None or t >= since
    for tmp in {Path(r).expanduser().resolve() / ".hwf/tmp" for r in projs.values() if r}:
        for ch in (tmp.iterdir() if tmp.is_dir() else ()):
            rb_path = ch / "review-budget.json"
            wts = (read_json(rb_path, {}) or {}).get("worktrees") if ch.is_dir() else None
            ins = [v for v in wts.values() if _isd(v)] if _isd(wts) else ()
            hrows = [h for i in ins for h in (i.get("history") or ()) if _isd(h) and ok(h.get("at"))]
            hs = [str(h.get("verdict") or "") for h in hrows]
            es_here = sum(1 for h in hrows if bool(h.get("escalate")))
            urows = [u for i in ins for u in (i.get("arch_ruling_unlocks") or ())
                     if _isd(u) and bool(u.get("consumed")) and ok(u.get("consumed_at"))]
            uu_here = sum(
                1 for u in urows
                if str(u.get("kind") or "") == "user_ruling" or (not u.get("kind") and bool(u.get("url")))
            )
            au_here = len(urows) - uu_here
            us = len(urows)
            vc.update(hs)
            esc_n += es_here
            arch_ulk += au_here
            user_ulk += uu_here
            if (es_here > 0 or us > 0) and len(esc_files) < 8:
                esc_files.append(str(rb_path))
            ulk, bt = ulk + us, bt + bool(hs or us)
    acr = Counter(next((k for k in ("turns", "dispatches", "session_size", "age") if f"{k}=" in l), "other")
                  for l in inb if "auto-cleared long scheduler" in l)
    jev = jsum if _isd(jsum) else {}
    np = [(str(tn), r) for tn, rows in (jev.get("rules_30d") or {}).items()
          for r in (rows if isinstance(rows, list) else ()) if _isd(r) and not r.get("protected")]
    hfr = [
        dict(table=tn, rule_id=str(s.get("rule_id") or ""), title_zh=str(s.get("title_zh") or ""),
             evals_30d=v3, hits_30d=h3, exempts_30d=e3, exempt_rate=round(es, 2))
        for tn, s in np for h3, e3, v3 in ((
            int(s.get("hits_30d") or 0), int(s.get("exempts_30d") or 0), int(s.get("evals_30d") or 0)
        ),) for es in (e3 / max(1, h3 + e3),)
        if v3 >= 5 and e3 >= 2 and (es >= 0.35 or e3 / max(1, v3) >= 0.30)
    ]
    gap_warn = (
        f"复盘回看窗口被截断，遗漏 {uncovered_gap.get('from_label') or uncovered_gap.get('from', '')} ~ "
        f"{uncovered_gap.get('to_label') or uncovered_gap.get('to', '')}（约 {float(uncovered_gap.get('gap_hours') or 0):.0f} 小时）"
        if _isd(uncovered_gap) else ""
    )
    sweep_warn = f"验证演进/合成有 {len(sweep_errors)} 仓执行异常（{sweep_errors[0].get('repo', '')}）" if sweep_errors else ""
    return dict(
        protocol=dict(bytes=pb, kb=round(pb / 1024.0, 1), warn=pw,
                      lines=rp.count(b"\n") + int(bool(rp) and not rp.endswith(b"\n")),
                      warn_threshold_kb=round(PROTOCOL_SIZE_WARN_BYTES / 1024.0, 1)),
        low_usage_scripts=low_scripts,
        review_budget=dict(
            tasks=bt, pass_rounds=vc["pass"], needs_fix_rounds=vc["needs_fix"],
            unclear_rounds=vc["unclear"], escalate_rounds=esc_n,
            arch_unlocks=arch_ulk, user_unlocks=user_ulk, unlock_count=ulk,
            raw_verdicts=dict(vc), escalation_files=esc_files,
        ),
        auto_clear=dict(cleared=sum(acr.values()), by_reason=dict(acr),
                        deferred=sum("defer auto-clear" in l for l in inb),
                        idle_rotated=sum("rotated oversized idle scheduler" in l for l in inb)),
        soft_rules=dict(non_protected_total=len(np), retired_total=int(jev.get("retired_rules_count") or 0),
                        hits_30d=sum(int(r.get("hits_30d") or 0) for _, r in np),
                        retirement_candidates=len(jev.get("retirement_candidates") or ()),
                        high_friction_rules=hfr),
        warnings=[w for cond, w in (
            (pw, f"PROTOCOL.md {pb / 1024:.1f} KB（超 20 KB）"),
            (bool(low_scripts), f"零引用脚本 {len(low_scripts)} 个（{'、'.join(low_scripts[:3])}）"),
            (bool(hfr), f"高豁免软规则（{'、'.join(r['rule_id'] for r in hfr[:3])}）"),
            (vc["unclear"] >= 2, f"评审 {vc['unclear']} 次 unclear"),
            (acr["age"] > 0, f"{acr['age']} 次按 age 清脑"),
            (bool(gap_warn), gap_warn),
            (bool(sweep_warn), sweep_warn),
        ) if cond] + list((mem_health or {}).get("warnings") or ())[:3]
        + list(((vb_summary or {}).get("sedimentation") or {}).get("warnings") or ())[:3],
    )


def collect_digest(cfg, files, since_ts, now_ts, *, run=subprocess.run,
                   hwf_home=HWF_HOME, omp_root=None, worktrees_root=None, memory_root=None,
                   team_memory_root=None, uncovered_gap=None, sweep_errors=()):
    omp = omp_root if omp_root is not None else Path.home() / ".omp/agent/sessions"
    wtd = worktrees_root if worktrees_root is not None else Path.home() / ".herdr/worktrees"
    mroot = (
        memory_root if memory_root is not None
        else Path(os.environ.get("AGENTS_MEMORY_ROOT") or Path.home() / ".agents/memory")
    )
    if team_memory_root is not None:
        tmroot = Path(team_memory_root).expanduser() if str(team_memory_root).strip() else None
    elif memory_root is not None:
        # 测试或调用方显式指定隔离 memory_root 时不串读宿主机 team-memory
        tmroot = None
    else:
        raw_tm = os.environ.get("AGENTS_TEAM_MEMORY_ROOT")
        tmroot = (Path(raw_tm).expanduser() if raw_tm.strip() else None) if raw_tm is not None else (Path.home() / ".agents/team-memory")
        if tmroot and (tmroot / ".git").exists() and run is subprocess.run:
            _try(lambda: load_script("team_memory_sync.py", module_name="hwf_team_memory_sync").pull_team_memory(
                team_root=tmroot, min_interval_s=60.0, timeout_s=10,
            ))
    rp, ist = cfg.get("projects") or {}, files.read_json(files.inbox_state, {})
    projs = dict(rp) if _isd(rp) else {str(p): "" for p in rp}
    for p, r in (
        *((str(k), str(v)) for k, v in (cfg.get("local_projects") or {}).items()),
        *((str(o["project"]), str(o["repo"])) for bk in ("origins", "closed_origins")
          for o in (ist.get(bk) or {}).values() if _isd(o) and o.get("project") and o.get("repo")),
    ):
        p and r and not projs.get(p) and projs.__setitem__(p, r)
    tasks, by_p = [], {p: set() for p in projs}
    for proj, rstr in projs.items():
        if rstr and (tr := Path(rstr) / ".hwf/tmp").exists():
            for ch in sorted(tr.iterdir()):
                if ch.is_dir() and ch.name not in ("archive", "feishu-hub") and (ch / "STATE.md").is_file():
                    if it := _collect_task_dir(ch, since_ts, now_ts):
                        tasks.append(it)
                        (m := _TAIL_RE.search(ch.name)) and by_p.setdefault(proj, set()).add(int(m.group(1)))
    [by_p.setdefault(str(o["project"]), set()).add(int(o["iid"]))
     for o in (ist.get("origins") or {}).values() if o.get("project") and o.get("iid")]
    hc = find_executable("hc", (Path.home() / ".local/bin/hc",))
    hr = _run(run, [hc, "ls", "--json"])
    ts = (_try(lambda: json.loads(hr.stdout).get("terminals"), []) if hr and hr.returncode == 0 else []) or []
    pinb, pfb, live = [], [], {}
    for t in ts:
        if str(t.get("state") or "live") != "finished":
            live[str(t.get("address"))] = t
        if not t.get("name") and not t.get("status") and t.get("address"):
            r = _run(run, [hc, "read", "--json", "--lines", "400", str(t["address"])])
            raw = (r.stdout or "") if r else ""
            tx = str(json.loads(raw).get("text") or "") if raw.lstrip().startswith("{") else raw
            if any(k in tx for k in ("feishu-websocket", "lark:", "catch-up skip chat", "intent failed")):
                pfb.extend(tx.splitlines())
            elif any(k in tx for k in ("gitlab-inbox", "[proactive]", "launched team-up", "protocol ")):
                pinb.extend(tx.splitlines())
    fl = lambda p, ex=(): _filter_timed_lines([*_rtxt(p).splitlines(), *ex], since_ts)
    wg, inb, fb = fl(files.watch_guard_log), fl(files.inbox_events_log, pinb), fl(files.feishu_events_log, pfb)
    fbl = _sum_logs(fb, (
        (" created ", "created_issues"), (" bound ", "bound_issues"), ("intent failed", "intent_failed!"),
        ("catch-up skip chat", "api_or_catchup_errors!"), ("poll failed", "poll_failed!"),
        ("feishu-websocket: connected", "websocket_connect_events"),
        ("reloading", "hot_reloads"), ("hot-reload", "hot_reloads"),
    ), (("unreachable_chats_repeated", dict(Counter(
        m.group(1) for l in fb if "catch-up skip chat" in l and (m := _CATCHUP_RE.search(l))
    ))),))
    hs = [l[:380] for l in fb if "handle " in l and " failed:" in l]
    fbl["api_or_catchup_errors"] += len(hs)
    fbl["error_samples"] = (fbl["error_samples"] + hs)[:8]
    inbl = _sum_logs(inb, (
        ("poll failed:", "poll_failed!"),
        ("rejected:", "prompt_rejected!"), ("busy; retry next round", "reset_busy"),
        ("Status query failed", "status_query_failed!"), ("resume stage failed", "resume_stage_failed!"),
    ), (("launched_team_up", sum(
            any(k in l for k in ("launched team-up", "launched https://", "launched http://", "launched step "))
            for l in inb
        )),
        ("hot_reloads", sum(("reloading gitlab-inbox" in l or "reloading: " in l) for l in inb)),
        ("poll_timeouts", sum("poll failed:" in l and "timed out" in l for l in inb)),
        ("protocol_update_broadcasts", sum("protocol " in l and "notified" in l for l in inb))))
    mems = files.read_json(files.members_state, {})
    ir, ln, idl = Counter(), 0, 0
    for pid, m in mems.items():
        if t := live.get(pid):
            ln, rs = ln + 1, t.get("status")
            if str(rs.get("state") if _isd(rs) else (rs or "unknown")) in ("idle", "done", "unknown"):
                idl += 1
                ir[f"{m.get('scheduler', '?')}:{m.get('profile', '?')}"] += 1
    wts = [f"{p.name}/{w.name}" for p in (sorted(wtd.iterdir()) if wtd.exists() else ())
           if p.is_dir() for w in sorted(p.iterdir()) if w.is_dir()]
    fst, hi = files.read_json(files.feishu_state, {}), now_ts + 60.0
    sec, ths = fst.get("secretary") or {}, fst.get("threads") or {}
    inw = lambda r: (ts0 := parse_any_ts(r.get("at"))) is not None and since_ts <= ts0 <= hi
    pv = Counter(str(r.get("verdict") or "unknown") for r in read_jsonl(files.proactive_records) if inw(r))
    mw = [m for m in read_jsonl(files.proactive_marks) if inw(m)]
    gr = _run(run, ["git", "-C", str(hwf_home), "log", f"--since={iso_local(since_ts)}", "--oneline", "-n", "30"])
    cmts = [l.strip() for l in gr.stdout.splitlines() if l.strip()] if gr and gr.returncode == 0 else []
    jsum = JG.summarize_gate_telemetry(files.dir, hwf_home, since_ts, now_ts)
    vbsum = _try(
        lambda: load_script("verify-evolve.py", module_name="hwf_verify_evolve").summarize_all_bases(
            state_root=files.dir, known_repos=projs, since_ts=since_ts,
        ),
        {},
    ) or {}
    if _isd(vbsum.get("sedimentation")):
        vbsed = vbsum["sedimentation"]
        vbsed["active_tasks_in_window"] = len(tasks)
        vbsed["task_sedimentation_rate"] = (
            round(min(len(tasks), int(vbsed.get("tasks_with_learnings_in_window") or 0)) / len(tasks), 3)
            if tasks else None
        )
    if sweep_errors:
        vbsum["sweep_errors"] = list(sweep_errors)
    mhealth = _collect_memory_health(
        mroot, projs, tasks, since_ts, now_ts, run=run, hwf_home=hwf_home, team_memory_root=tmroot,
    )
    rule_audit = _try(
        lambda: load_script("repo_rule_audit.py", module_name="hwf_repo_rule_audit").audit_configured_repos(
            cfg, hwf_home=hwf_home, now_ts=now_ts, runner=run,
        ),
        {"enabled": False, "repos_configured": 0, "repos_scanned": 0, "repos_skipped": 0, "repos_failed": 0,
         "findings_total": 0, "by_kind": {}, "repos": [], "findings": []},
    ) or {"enabled": False, "repos_configured": 0, "repos_scanned": 0, "repos_skipped": 0, "repos_failed": 0,
          "findings_total": 0, "by_kind": {}, "repos": [], "findings": []}
    win_doc = dict(since=iso_local(since_ts), until=iso_local(now_ts), since_label=fmt_local(since_ts),
                   until_label=fmt_local(now_ts), hours=round((now_ts - since_ts) / 3600.0, 1))
    if _isd(uncovered_gap):
        win_doc["uncovered_gap"] = dict(uncovered_gap)
    wf_health = _collect_workflow_health(
        hwf_home, projs, inb, since_ts, jsum, mem_health=mhealth, vb_summary=vbsum,
        uncovered_gap=uncovered_gap, sweep_errors=sweep_errors,
    )
    if rule_audit.get("enabled"):
        rra_parts = []
        if int(rule_audit.get("findings_total") or 0) > 0:
            rra_parts.append(f"发现 {int(rule_audit['findings_total'])} 条只读线索")
        if int(rule_audit.get("repos_failed") or 0) > 0:
            rra_parts.append(f"失败 {int(rule_audit['repos_failed'])} 仓")
        if int(rule_audit.get("repos_skipped") or 0) > 0:
            rra_parts.append(f"跳过 {int(rule_audit['repos_skipped'])} 仓")
        if rra_parts:
            wf_health["warnings"].append(
                f"业务仓规则体检：{'，'.join(rra_parts)}（已扫 {int(rule_audit.get('repos_scanned') or 0)} 仓）"
            )
    # 最小可行 RSI · 5 项零人工打标高可信副产品信号 + 原始失败原件索引（供架构师直接按需读原文）
    proven_tids = [t["task_id"] for t in tasks if t.get("red_green_proven")]
    req_tids = [t["task_id"] for t in tasks if t.get("red_green_required")]
    env_red_runs = sum(int(t.get("test_evidence_env_errors") or 0) for t in tasks)
    inv_ev_runs = sum(int(t.get("test_evidence_invalid") or 0) for t in tasks)
    vbsed = vbsum.get("sedimentation") if _isd(vbsum.get("sedimentation")) else {}
    hotspots: list[dict[str, Any]] = []
    flaky_list: list[dict[str, str]] = []
    cmd_env_agg: Counter = Counter()
    indep_catches_total = 0
    for r in (vbsum.get("repos") or ()):
        if not _isd(r):
            continue
        rid = str(r.get("repo_id") or r.get("slug") or "")
        rs = r.get("sedimentation") if _isd(r.get("sedimentation")) else {}
        indep_catches_total += int(rs.get("evolved_test_independent_catches_in_window") or 0)
        for hp in (rs.get("cmd_hotspots") or ()):
            if _isd(hp) and float(hp.get("total_s") or 0.0) > 0:
                hotspots.append({
                    "repo_id": rid,
                    "cmd_id": str(hp.get("cmd_id") or ""),
                    "runs": int(hp.get("runs") or 0),
                    "total_s": float(hp.get("total_s") or 0.0),
                })
        for sha_f in (rs.get("flaky_shas_in_window") or ()):
            flaky_list.append({"repo_id": rid, "sha": str(sha_f)[:12]})
        for ecid, ecnt in (rs.get("cmd_env_errors") or {}).items() if _isd(rs.get("cmd_env_errors")) else ():
            cmd_env_agg[f"{rid}:{ecid}"] += int(ecnt or 0)
    hotspots.sort(key=lambda x: x["total_s"], reverse=True)
    wfr_m = wf_health.get("review_budget") if _isd(wf_health.get("review_budget")) else {}
    wfs_m = wf_health.get("soft_rules") if _isd(wf_health.get("soft_rules")) else {}
    failure_artifact_index = list(dict.fromkeys([
        *[p for t in tasks for p in (t.get("failure_artifacts") or ())],
        *list(wfr_m.get("escalation_files") or ()),
    ]))[:20]
    maintenance_signals = {
        "red_green_proven": {
            "proven_tasks": len(proven_tids),
            "required_tasks": len(req_tids),
            "active_tasks": len(tasks),
            "proven_task_ids": proven_tids[:10],
            "env_error_red_runs": env_red_runs,
            "invalid_evidence_runs": inv_ev_runs,
        },
        "independent_catches": {
            "gate_blocks": int(vbsed.get("gate_blocks_in_window") or 0),
            "evolved_test_catches": int(vbsed.get("evolved_test_catches_in_window") or 0),
            "evolved_test_independent_catches": indep_catches_total,
            "hotfix_7d_total": int(vbsed.get("hotfix_7d_total") or 0),
        },
        "gate_duration_hotspots": hotspots[:8],
        "flaky_or_env_instability": {
            "gate_env_errors": int(vbsed.get("gate_env_errors_in_window") or 0),
            "flaky_shas": flaky_list[:10],
            "top_cmd_env_errors": dict(cmd_env_agg.most_common(6)),
        },
        "review_convergence_and_fp": {
            "pass_rounds": int(wfr_m.get("pass_rounds") or 0),
            "needs_fix_rounds": int(wfr_m.get("needs_fix_rounds") or 0),
            "escalate_rounds": int(wfr_m.get("escalate_rounds") or 0),
            "arch_unlocks": int(wfr_m.get("arch_unlocks") or 0),
            "user_unlocks": int(wfr_m.get("user_unlocks") or 0),
            "high_friction_rules": list(wfs_m.get("high_friction_rules") or ())[:6],
        },
    }
    return dict(
        window=win_doc,
        hwf_home=str(hwf_home), jev_gates=jsum, verify_bases=vbsum, memory_health=mhealth,
        repo_rule_audit=rule_audit,
        maintenance_signals=maintenance_signals,
        failure_artifact_index=failure_artifact_index,
        workflow_health=wf_health, delivery=dict(
            active_tasks_count=len(tasks), active_tasks=tasks, watch_guard_events_count=len(wg),
            watch_guard_samples=wg[-10:], scheduler_omp_sessions=_collect_omp_sessions(omp, since_ts),
            hygiene=dict(registered_members_count=len(mems), live_member_panes=ln, idle_member_panes=idl,
                         duplicate_idle_same_role={k: v for k, v in ir.items() if v >= 2},
                         worktree_count=len(wts), worktree_samples=wts[:20], omp_sessions_dir=str(omp)),
            review_test_bounce_samples=[l for t in tasks for l in (t.get("bounce_samples") or ())][:15],
            env_limited_test_samples=[l for t in tasks for l in (t.get("env_limited_samples") or ())][:10],
            gitlab_issues_checked=_collect_gitlab_issues(
                str(cfg.get("host") or "git.bootingai.net"), projs,
                set(cfg.get("allowed_users") or ()), by_p, since_ts, now_ts, run)),
        feishu_bridge=dict(
            log_summary=fbl, secretary_chat_ready=bool(sec.get("chat_id")),
            active_threads_count=len(ths), pending_intents_count=len(fst.get("pending_intents") or {}),
            group_chats_count=len(fst.get("group_chats") or {}),
            history_cursors_count=len(fst.get("history_cursors") or {}),
            held_unsent_notes_count=sum(len(v) for v in (sec.get("held") or {}).values() if isinstance(v, list)),
            failing_threads=[{"issue": t.get("issue_url"), "fails": t.get("fails")}
                             for t in ths.values() if _isd(t) and int(t.get("fails") or 0) > 0]),
        gitlab_inbox=dict(
            log_summary=inbl, open_origins_count=len(ist.get("origins") or {}),
            followed_issues_count=len(ist.get("followed") or {}), protocol_rev=ist.get("protocol_rev") or "",
            proactive_verdicts_in_window=dict(pv),
            proactive_marks_in_window=dict(Counter(str(m.get("mark") or "unknown") for m in mw)),
            proactive_feedback_samples=[f"{m.get('id')}({m.get('mark')}): {m.get('reason')}"
                                        for m in mw if m.get("mark") in ("wrong", "should") and m.get("reason")][:6],
        ), dedup_context=dict(
            recent_hwf_commits_in_window=cmts,
            previous_review_item_titles=[it["title"] for row in read_jsonl(files.history)[-2:]
                                         for it in (row.get("items") or ()) if _isd(it) and it.get("title")]),
    )


ANALYSIS_PROMPT_TEMPLATE = """你是 team-up 研发交付体系的周期维护复盘架构师。请阅读当前目录下的 `digest-input.json`（周期：{since_label} 至 {until_label}），以「**最小可行 RSI（零人工打标副产品信号驱动的持续维护体检）**」为核心，对「5 项高可信维护信号（`maintenance_signals`）」「交付流程」「飞书桥（含秘书）」「收件箱（含主动接活）」「精简 Jev 安全关卡（`jev_gates`）」「通用验证基座与定向单测覆盖（`verify_bases`）」「共用记忆库有效性（`memory_health`）」与「流程健康度（`workflow_health`）」做深度体检，输出结构化复盘报告。

核心治理原则：**松绑但不放纵，反对只针对问题叠补丁，停止自动加规与盲目扩张**：
1. **围绕 5 项零打标副产品信号体检（`maintenance_signals`）**：
   - ① **红绿留证闭环（`red_green_proven`）**：高危/debug 修复是否留下真实先红后绿证据；
   - ② **演进门禁独立建功与逃逸（`independent_catches`）**：门禁真实拦虫（已剔除 `env_error`）、演进测试单独抓虫次数与 7 天热修逃逸；
   - ③ **门禁耗时热点（`gate_duration_hotspots`）**：找出累计耗时过高、触发路径过宽或重复执行的门禁命令，建议用 `verify-evolve.py prune` 退场或收窄路径；
   - ④ **抖动与环境故障（`flaky_or_env_instability`）**：同 SHA 忽绿忽红与 `cmd_env_errors` 高频故障项；
   - ⑤ **评审收敛与误报摩擦（`review_convergence_and_fp`）**：评审通过/打回/升级分布与高豁免误伤规则。
2. **主动做减法（松绑去摩擦）**：检查是否存在过紧/误伤约束、长期 0 使用脚本（`workflow_health.low_usage_scripts`）、超 20 KB 协议膨胀、冗余或宽路径演进测试与被塞进全局流程的单仓特例，优先提出「松绑 / 退场 / 删减 / 迁回业务仓」建议。
3. **死守硬底线（绝不放纵）**：核查四道核心底线有无松动或绕过（常规需求验收确认、写≠审≠测独立性、真实单测与 `develop` 真机录屏、安全与不可逆红线），发现脚本漏洞直接提修 Bug，不靠叠新规盖 Bug。
4. **记忆与验证沉淀有效性必审**：
   - 核查 `memory_health`（锚点失真可用 `self-improve.py heal-memory --apply` 确定性自愈、结构错误、逼近上限、整理间隔与任务引用率）；
   - 核查 `verify_bases.sedimentation`（已下线自动单行正则与自动晋升高危域，聚焦活跃/降级门禁实际覆盖与缺失单测缺口；严禁要求用户逐条核对代码细节，`test_gap_repos` 按仓汇总大白话业务影响即可）。

只读查证方式（按需深读，不设 3 次硬限，受 600 秒外层超时兜底）：
- 先读当前目录 `digest-input.json` 与 `~/.agents/team-memory/team-up/MEMORY.md`（若未接团队记忆仓则读 `~/.agents/memory/team-up/MEMORY.md`），再针对暴露的异常、耗时热点、原始失败原件索引（`failure_artifact_index`）或可疑条款按需只读查阅 `{hwf_home}/scripts/`、`{hwf_home}/PROTOCOL.md`、失败评审/门禁原件或相关任务 `STATE.md` 核实事实；聚焦相关文件，避免无目的全仓泛扫。

核查与去重铁律：
1. 对照 `dedup_context.recent_hwf_commits_in_window` 与 `previous_review_item_titles`：本周期已提交修复且未再复发的旧问题不重复列入；用户已拍板保留的人工把关不建议取消。
2. 每条优化点必须有本周期真实数字、issue 编号、日志样本或具体代码位置支撑；平稳无问题时 `items` 允许为空数组 `[]`。
3. 精选 0～7 条，按 `P1` → `P2` → `P3` 排序，准确标注 `category`（`"松绑减负"` / `"修缺陷提效"` / `"守底线加固"` / `"新增规则"`）。
4. 所有文字用通俗大白话写清问题、根因、具体改法与收益。
5. **停止自动造规则**：Jev 关卡已精简收缩且默认关闭自动增规与调阈值，`gate_updates` 一律输出空数组 `[]`（如确有极高把握的关卡退场/修 Bug 建议，写入 `items` 交人工决策）。
6. 严禁修改任何文件、严禁调用任务清单写入类工具；最终回复只输出一个合法 JSON 对象，不要包含任何额外解释文字。

JSON 结构要求：
{{
  "headline": "一两句话大白话总结本周期整体健康度、该守住的底线与该松绑的重点",
  "problem_plain": "遇到了什么问题（兼顾真实痛点与过紧/冗余摩擦，用日常大白话描述，供 HTML 报告开篇）",
  "solution_plain": "打算怎么解决（一句话说清「松绑什么、修什么、守什么」，供 HTML 报告开篇）",
  "why_plain": "为什么这样做（不松绑会继续造成什么卡顿/误伤，不守底线会有什么风险，供 HTML 报告开篇）",
  "balance_check": {{
    "keep_strict": "不放纵核查：本周期四道核心硬底线与人工把关有无松动、漏检或绕过（附具体数据或说明未见异常）",
    "loosen_or_prune": "可松绑/减法核查：本周期哪些规则、门禁热点、脚本或全局条款过紧/冗余/零使用，建议如何减负",
    "patch_guard": "反打补丁自检：本轮建议是否优先采用修 Bug、退场减负、归口业务仓而非堆叠新规"
  }},
  "effectiveness_check": {{
    "memory": "记忆有效性核查：附锚点失真/条目膨胀/整理周期/任务引用率等真实数字",
    "sedimentation": "验证基座与 5 项维护信号核查：附独立建功、门禁耗时热点、抖动/环境错、评审收敛与缺失单测缺口数据"
  }},
  "items": [
    {{
      "priority": "P1",
      "area": "交付流程",
      "category": "松绑减负",
      "title": "15字以内的直白标题",
      "symptom_and_evidence": "具体现象 + 本周期数据/issue/日志证据",
      "root_cause": "一句话根因（指明脚本/规则具体位置）",
      "action": "具体可执行改法（改哪里、怎么改、预期效果）",
      "verification": "可证伪验证法（怎么证明改完真的有效且没退化）",
      "side_effects": "潜在副作用或需要留意的边界风险（无则写无）",
      "effort": "小"
    }}
  ],
  "gate_updates": []
}}
其中 `priority` 只能是 `"P1"` / `"P2"` / `"P3"`，`area` 只能是 `"交付流程"` / `"飞书桥"` / `"收件箱"` / `"Jev关卡"` / `"记忆库"` / `"验证沉淀"`，`category` 只能是 `"松绑减负"` / `"修缺陷提效"` / `"守底线加固"` / `"新增规则"`，`effort` 只能是 `"小"` / `"中"` / `"大"`。
"""


def parse_analysis_json(raw):
    t = raw.strip()
    s, e = t.find("{"), t.rfind("}")
    _req(s != -1 and e > s, f"非 JSON：{raw[:240]}")
    d, rf = _try(lambda: json.loads(t[s:e + 1])), ("headline", "problem_plain", "solution_plain", "why_plain")
    _req(_isd(d) and isinstance(d.get("items"), list) and all(_s(d.get(k)) for k in rf), "结果非法")
    pk = lambda it, k, ok, df: v if (v := _s(it.get(k)) or df) in ok else df
    out = []
    for i, it in enumerate(d["items"][:10]):
        _req(_isd(it), f"items[{i}] 非对象")
        ti, sy, ac = (_s(it.get(k)) for k in ("title", "symptom_and_evidence", "action"))
        _req(ti and sy and ac, f"items[{i}] 缺字段")
        p = _s(it.get("priority") or "P2").upper()
        out.append(dict(
            priority=p if p in {"P1", "P2", "P3"} else "P2", title=ti, symptom_and_evidence=sy,
            area=pk(it, "area", _VALID_AREAS, "交付流程"), action=ac,
            category=pk(it, "category", {"松绑减负", "修缺陷提效", "守底线加固", "新增规则"}, "修缺陷提效"),
            root_cause=_s(it.get("root_cause")) or "见证据",
            verification=_s(it.get("verification")),
            side_effects=_s(it.get("side_effects")),
            effort=pk(it, "effort", {"小", "中", "大"}, "小")))
    out.sort(key=lambda x: {"P1": 0, "P2": 1, "P3": 2}.get(x["priority"], 9))
    rgu, rb, reff = d.get("gate_updates"), d.get("balance_check"), d.get("effectiveness_check")
    return {
        **{k: _s(d[k]) for k in rf}, "items": out,
        "balance_check": {k: _s(rb.get(k)) if _isd(rb) else "" for k in ("keep_strict", "loosen_or_prune", "patch_guard")},
        "effectiveness_check": {k: _s(reff.get(k)) if _isd(reff) else "" for k in ("memory", "sedimentation")},
        "gate_updates": [dict(u) for u in rgu[:8] if _isd(u)] if isinstance(rgu, list) else [],
    }


_CSS = (
    ".w{background:#fffbeb;border:1px solid #d97706;padding:8px}"
    ".pb.on{background:var(--pr);color:#fff}"
    ".gap-det{margin-top:6px;font-size:12px;color:var(--mu)}"
    ".gap-det summary{cursor:pointer}"
)
_JS = (
    'const D=__PICK__,K="hwf-r-"+D.p;let P=hwfUI.loadState(K,{});'
    'const mk=()=>{const ls=[];'
    '(D.i||[]).forEach(x=>{if(P[x.i]&&P[x.i]!=="skip")ls.push(`- #${x.i} [${P[x.i]}] ${x.t}`);});'
    '(D.g||[]).forEach(x=>{const a=P[x.k];if(a==="do"){'
    'const idFlags=(x.ids||[]).map(id=>`--id ${id}`).join(" ");'
    'const resCmd=idFlags?`python3 ~/.hwf/scripts/verify-evolve.py resolve --repo ${x.sl} ${idFlags} --decision promoted_to_repo_test --reason "已核实/补齐回归单测"`'
    ':`python3 ~/.hwf/scripts/verify-evolve.py resolve --repo ${x.sl} --all-gaps --decision promoted_to_repo_test --reason "已核实/补齐回归单测"`;'
    'ls.push(`- [按仓补齐缺失回归单测] ${x.r}（共 ${x.n} 处）：请核查最新 origin/main 代码与测试覆盖，对确实缺失的回归点补齐单测（参考：${(x.ids||[]).join("、")}）；完成后归档：${resCmd}`);}});'
    'return ls.length?`${D.h||"team-up 周期复盘"}（${D.p}）待办：\\n${ls.join("\\n")}`:"";};'
    'const sy=()=>{document.querySelectorAll(".pb").forEach('
    'b=>b.classList.toggle("on",b.dataset.act===P[b.dataset.idx]));pa.value=mk();};'
    'document.addEventListener("click",e=>{const b=e.target.closest(".pb");if(b){'
    'P[b.dataset.idx]=P[b.dataset.idx]===b.dataset.act?"":b.dataset.act;hwfUI.saveState(K,P);sy();}});'
    'bc.onclick=()=>{P={};hwfUI.saveState(K,P);sy();};bp.onclick=()=>hwfUI.togglePreview("pw");'
    'bo.onclick=()=>hwfUI.copyText(mk()||"无","已复制");sy();'
)
_GAP_STATUSES = frozenset({"needs_repo_test", "keep_manual"})


def _extract_test_gap_bundles(vb):
    """按仓库聚合经合成器确认缺失回归单测的真缺口（供报告高层拍板与飞书摘要共用，不甩逐条代码核对给人）。"""
    vbs = vb.get("sedimentation") if _isd(vb.get("sedimentation")) else {}
    raw_bundles = vbs.get("test_gap_repos") if isinstance(vbs.get("test_gap_repos"), list) else None
    bundles = []
    if raw_bundles:
        for b in raw_bundles:
            if not _isd(b) or int(b.get("count") or 0) <= 0:
                continue
            rid = str(b.get("repo_id") or b.get("slug") or "")
            short_r = str(b.get("short_repo") or ("/".join(rid.split("/")[-2:]) if "/" in rid else rid))
            bundles.append({
                "repo_id": rid,
                "short_repo": short_r,
                "slug": str(b.get("slug") or rid),
                "count": int(b.get("count") or 0),
                "learning_ids": [str(x) for x in (b.get("learning_ids") or ()) if str(x).strip()],
                "plain_highlights": [str(x) for x in (b.get("plain_highlights") or ()) if str(x).strip()],
                "items": [dict(it) for it in (b.get("items") or ()) if _isd(it)],
            })
        return bundles
    for r in (vb.get("repos") or ()):
        if not _isd(r):
            continue
        rid = str(r.get("repo_id") or r.get("slug") or "")
        short_r = "/".join(rid.split("/")[-2:]) if "/" in rid else rid
        slug_r = str(r.get("slug") or rid)
        gaps = [
            c for c in (r.get("pending_candidates") or ())
            if _isd(c) and str(c.get("learning_id") or "").strip() and str(c.get("synth_status") or "") in _GAP_STATUSES
        ]
        if not gaps:
            continue
        bundles.append({
            "repo_id": rid,
            "short_repo": short_r,
            "slug": slug_r,
            "count": len(gaps),
            "learning_ids": [str(c.get("learning_id") or "") for c in gaps],
            "plain_highlights": [
                _s(c.get("plain_impact") or c.get("summary") or c.get("learning_id"))[:120]
                for c in gaps[:4]
            ],
            "items": [
                {
                    "learning_id": str(c.get("learning_id") or ""),
                    "summary": _s(c.get("summary") or c.get("test_cmd") or c.get("learning_id")),
                    "plain_impact": _s(c.get("plain_impact")),
                    "suggested_test": _s(c.get("suggested_test")),
                    "globs": list(c.get("globs") or ()),
                    "reason": _s(c.get("synth_reason") or c.get("reason")),
                }
                for c in gaps
            ],
        })
    bundles.sort(key=lambda b: (-b["count"], b["short_repo"]))
    return bundles


def _retro_svg(fs, is_, ds, js):
    bx = ((10, "飞书桥", fs), (240, "GitLab", "任务"), (470, "收件箱", is_), (700, "交付", ds))
    b = "".join(
        f'<rect x="{x}" y="8" width="190" height="46" rx="8" fill="none" stroke="var(--bd)"/>'
        f'<text x="{x+95}" y="35" text-anchor="middle" fill="currentColor">{esc(t)}:{esc(s)}</text>'
        + (f'<line x1="{x+194}" y1="31" x2="{x+236}" y2="31" stroke="var(--mu)" '
           'marker-end="url(#arrow)"/>' if i < 3 else "") for i, (x, t, s) in enumerate(bx)
    )
    return (
        '<svg viewBox="0 0 900 90" style="width:100%;max-width:900px;color:var(--tx)"><defs>'
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" '
        'orient="auto"><path d="M0 1L10 5L0 9z" fill="currentColor"/></marker></defs>'
        f'{b}<text x="450" y="78" text-anchor="middle" fill="var(--mu)">'
        f'Jev:{esc(js.replace("#", ""))}</text></svg>'
    )


def render_html_report(digest, analysis, generated_at, *, gate_evolution=None, model_label=None):
    e, win, items, evo = esc, digest["window"], analysis["items"], gate_evolution or {}
    app, rej = list(evo.get("applied") or ()), list(evo.get("rejected") or ())
    cats = ("松绑减负", "修缺陷提效", "守底线加固", "新增规则")
    ac = Counter(it["area"] for it in items)
    cc = Counter(c if (c := str(it.get("category") or "")) in cats else "修缺陷提效" for it in items)
    jd = digest.get("jev_gates") or {}
    jc = sum(int(v.get("total") or 0) for v in (jd.get("window_by_gate") or {}).values() if _isd(v))
    csum, fb, inb, dlv = "·".join(f"{k}{cc[k]}" for k in cats), digest["feishu_bridge"], digest["gitlab_inbox"], digest["delivery"]
    wf = digest.get("workflow_health") or {}
    wfp, wfr, wfs = (wf.get(k) or {} for k in ("protocol", "review_budget", "soft_rules"))
    wfw = f" ⚠{e('；'.join(wf['warnings']))}" if wf.get("warnings") else ""
    bc = analysis.get("balance_check") if _isd(analysis.get("balance_check")) else {}
    eff = analysis.get("effectiveness_check") if _isd(analysis.get("effectiveness_check")) else {}
    period = f"{win['since_label']} ~ {win['until_label']}"
    cg = lambda t, ps: f"<h2>{t}</h2><div class='card-grid'>" + "".join(
        f"<div class='card'><b>{e(k)}</b><div>{e(v)}</div></div>" for k, v in ps
    ) + "</div>"
    ns = lambda a: f"待{ac[a]}" if ac[a] else "稳"
    js = f"更{len(app)}" if app else (f"待{ac['Jev关卡']}" if ac["Jev关卡"] else f"关{jc}")
    ban = ("<div class='w'>本轮只提出了「新增规则」而没有「松绑减负」项</div>"
           if cc["新增规则"] > 0 and cc["松绑减负"] == 0 else "")
    btns = lambda i: "".join(f"<button class='pb' data-idx='{i}' data-act='{a}'>{l}</button>"
                             for a, l in (("do", "做"), ("adjust", "调"), ("skip", "跳")))
    gbtns = lambda k: "".join(f"<button class='pb' data-idx='{k}' data-act='{a}'>{l}</button>"
                              for a, l in (("do", "派 Agent 补测"), ("skip", "暂不处理")))
    fbl, inbl, hyg = fb["log_summary"], inb["log_summary"], dlv["hygiene"]
    hfn = len(wfs.get("high_friction_rules") or ())
    vb = digest.get("verify_bases") if _isd(digest.get("verify_bases")) else {}
    vbs = vb.get("sedimentation") if _isd(vb.get("sedimentation")) else {}
    vbrepos = list(vb.get("repos") or ())
    _pct = lambda v: f"{v * 100:.0f}%" if v is not None else "—"
    vb_fp = _pct(vb.get("overall_first_pass_rate"))
    vb_conv = _pct(vbs.get("automation_conversion_rate"))
    pbk = vbs.get("pending_by_kind") if _isd(vbs.get("pending_by_kind")) else {}
    pbk_s = "、".join(f"{k}:{v}" for k, v in sorted(pbk.items())) if pbk else "无积压"
    gap_bundles = _extract_test_gap_bundles(vb)
    gap_total_n = sum(b["count"] for b in gap_bundles)
    unproc_n = int(
        vbs.get("pending_actionable_total")
        if vbs.get("pending_actionable_total") is not None
        else sum(
            1 for r in vbrepos if _isd(r)
            for c in (r.get("pending_candidates") or ())
            if _isd(c) and str(c.get("learning_id") or "").strip() and str(c.get("synth_status") or "") not in _GAP_STATUSES
        )
    )
    ts = digest.get("team_summary") if _isd(digest.get("team_summary")) else {}
    team_on = bool(ts.get("enabled"))
    page_title = "team-up 团队周期复盘" if team_on else "team-up 周期复盘"
    auto_arch_n = int(vbs.get("auto_archived_total") or 0)
    pjson = _jd({
        "h": page_title,
        "p": period,
        "i": [{"i": i, "t": it["title"]} for i, it in enumerate(items, 1)],
        "g": [
            {"k": f"g{idx}", "sl": b["slug"], "r": b["short_repo"], "n": b["count"], "ids": b["learning_ids"]}
            for idx, b in enumerate(gap_bundles, 1)
        ],
    })
    gap_rows = []
    for idx, b in enumerate(gap_bundles, 1):
        hl_lines = "".join(f"<li>{e(h)}</li>" for h in b["plain_highlights"][:4])
        more_s = f"<li>… 等共 {b['count']} 处</li>" if b["count"] > 4 else ""
        tech_lines = "".join(
            f"<li><code>{e(it.get('learning_id'))}</code>：{e(it.get('summary'))}"
            + (f"（路径：{e(', '.join(it.get('globs') or ()))}）" if it.get("globs") else "")
            + (f" — {e(it.get('reason'))}" if it.get("reason") else "")
            + "</li>"
            for it in b["items"]
        )
        tech_fold = (
            f"<details class='gap-det'><summary>展开技术备查明细（共 {b['count']} 条，供接单 Agent 查阅，无需人工核对）</summary>"
            f"<ul>{tech_lines}</ul></details>"
        ) if tech_lines else ""
        gap_cnt = b["count"]
        gap_rows.append([
            f"<b>{e(b['short_repo'])}</b><br>{tag(f'缺 {gap_cnt} 处单测', 'warn')}",
            f"<div>合成器核查主干后确认以下回归点尚缺单测覆盖，是否派该仓 Agent 统一核实并补齐？</div>"
            f"<ul style='margin:6px 0 0 18px'>{hl_lines}{more_s}</ul>{tech_fold}",
            gbtns(f"g{idx}"),
        ])
    if not gap_rows:
        empty_msg = (
            f"全部验证沉淀已由合成器自动核查消化（累计自动归档 {auto_arch_n} 项），当前无缺失回归单测缺口。"
            + (f" 另有 {unproc_n} 项正在后台排队消化中。" if unproc_n else "")
        )
        gap_rows = [["—", tag("无需拍板", "ok") + " " + e(empty_msg), ""]]
    vb_rows = [
        [
            e(r.get("repo_id")),
            e(",".join(r.get("detected_stacks") or ())),
            f"always {r.get('always_count', 0)} / path {r.get('on_paths_count', 0)} / "
            f"演进规则 {r.get('enforced_evolved_rules', 0)} · 绑测 {rs.get('bound_evolved_tests', 0)}",
            f"采集 {rs.get('learnings_total', 0)}（窗内 {rs.get('learnings_in_window', 0)}）→ "
            f"转化 {_pct(rs.get('automation_conversion_rate'))} · "
            f"自动归档 {rs.get('auto_archived_total', 0)} · 缺口 {rs.get('test_gap_total', rs.get('pending_keep_manual_total', 0))}",
            (f"{_pct(r.get('first_pass_rate'))} ({r.get('first_try_runs', 0)}次) · 拦{rs.get('gate_blocks_in_window', 0)}"
             f" · 演进拦{rs.get('evolved_test_catches_in_window', 0)}/{rs.get('evolved_rule_hits_in_window', 0)}"
             if r.get("first_pass_rate") is not None else f"拦{rs.get('gate_blocks_in_window', 0)} · 旧债{r.get('baseline_debt_total', 0)}"),
            f"旧债 {r.get('baseline_debt_total', 0)} · 沉睡规则 {rs.get('zero_hit_enforced_rules', 0)} · "
            f"7日热修 {(r.get('hotfix_7d') or {}).get('hotfix_count', 0)}",
        ]
        for r in vbrepos for rs in (r.get("sedimentation") if _isd(r.get("sedimentation")) else {},)
    ] or [["—", "—", "尚无活跃验证基座", "—", "—", "—"]]
    mh = digest.get("memory_health") if _isd(digest.get("memory_health")) else {}
    mh_projs = list(mh.get("projects") or ())
    mh_anc = _pct(mh.get("anchor_coverage_rate"))
    mh_ref = _pct(mh.get("memory_reference_rate"))
    mh_dream = f"{mh['days_since_last_dream']:.0f}天前" if mh.get("days_since_last_dream") is not None else "—"
    mh_rows = [
        [
            e(p.get("project")),
            f"{p.get('entries', 0)}/{p.get('limit', 60)} 条 · {p.get('total_kb', 0)} KB",
            (f"{p.get('anchors_covered', 0)}/{p.get('entries', 0)}（失真 {p.get('broken_anchors', 0)}）"
             if p.get("project") != "_global" else "全局免锚点"),
            f"窗内更新 {p.get('updated_in_window', 0)} · 30天陈旧 {p.get('stale_30d', 0)} · 偏大 {p.get('bloat_entries', 0)}",
            (tag("结构错", "warn") if p.get("structural_errors") else "")
            + (tag("锚点失效", "warn") if p.get("broken_anchors") else "")
            + (tag("逼近上限", "warn") if int(p.get("entries") or 0) >= (_MEM_NEAR_GLOBAL if p.get("project") == "_global" else _MEM_NEAR_PROJ) else "")
            + (tag("健康", "ok") if not (p.get("structural_errors") or p.get("broken_anchors") or int(p.get("entries") or 0) >= (_MEM_NEAR_GLOBAL if p.get("project") == "_global" else _MEM_NEAR_PROJ)) else ""),
        ]
        for p in mh_projs
    ] or [["—", "未检出共用记忆库", "—", "—", "—"]]
    mh_warn_box = (
        f"<div class='w'>记忆有效性预警：{e('；'.join(mh['warnings']))}"
        + (f"<br>失真锚点样本：{e(' ； '.join(mh['broken_anchors_samples'][:5]))}" if mh.get("broken_anchors_samples") else "")
        + "</div>"
        if mh.get("warnings") else ""
    )
    rra = digest.get("repo_rule_audit") if _isd(digest.get("repo_rule_audit")) else {}
    rra_findings = list(rra.get("findings") or ())
    rra_issues = [
        r for r in (rra.get("repos") or ())
        if _isd(r) and str(r.get("status") or "") in ("error", "skipped")
    ]
    rra_scanned = int(rra.get("repos_scanned") or 0)
    rra_skipped = int(rra.get("repos_skipped") or 0)
    rra_failed = int(rra.get("repos_failed") or 0)
    rra_rows = []
    if not rra.get("enabled"):
        rra_title = "业务仓规则文档只读体检（未配置 repo_rule_audit.repos）"
        rra_rows = [["—", "—", tag("未配置", "info"), "未配置本地仓库列表，已静默跳过"]]
    else:
        for rr in rra_issues:
            st_lbl = "扫描失败" if rr.get("status") == "error" else "已跳过"
            rra_rows.append([
                e(rr.get("repo")),
                "—",
                tag(st_lbl, "warn"),
                f"原因：{e(rr.get('reason') or '未知')}",
            ])
        for f in rra_findings[:20]:
            rra_rows.append([
                e(f.get("repo")),
                f"<code>{e(f.get('path'))}:{e(f.get('line'))}</code>",
                tag(str(f.get("kind") or ""), "warn" if f.get("severity") == "warn" else "info"),
                f"{e(f.get('summary'))}<div class='gap-det'>核查：{e(f.get('hint'))}</div>",
            ])
        if rra_scanned == 0 and (rra_failed > 0 or rra_skipped > 0):
            rra_title = f"业务仓规则文档只读体检（失败 {rra_failed} 仓 · 跳过 {rra_skipped} 仓 · 未完成扫描）"
        elif rra_findings:
            extra_s = (
                f" · 失败 {rra_failed} / 跳过 {rra_skipped}"
                if (rra_failed or rra_skipped) else ""
            )
            rra_title = f"业务仓规则文档只读体检（已扫 {rra_scanned} 仓 · {len(rra_findings)} 条只读线索{extra_s}）"
        elif rra_failed > 0 or rra_skipped > 0:
            rra_title = f"业务仓规则文档只读体检（部分完成：已扫 {rra_scanned} 仓 · 失败 {rra_failed} · 跳过 {rra_skipped}）"
        else:
            rra_title = f"业务仓规则文档只读体检（已扫 {rra_scanned} 仓 · 0 线索）"
            rra_rows = [["—", "—", tag("健康", "ok"), "所扫 origin/main 规则文档未见断链、滞后临时态或冲突线索"]]
    sed_warn_box = (
        f"<div class='w'>验证沉淀预警：{e('；'.join(vbs['warnings']))}</div>"
        if vbs.get("warnings") else ""
    )
    eff_mem_fb = (
        f"{mh.get('total_projects', 0)} 库 {mh.get('total_entries', 0)} 条（{mh.get('total_kb', 0)} KB），"
        f"锚点覆盖 {mh_anc}、失真 {mh.get('broken_anchors_count', 0)} 处，上次整理 {mh_dream}，"
        f"本周期任务引用率 {mh_ref}"
        if mh.get("available") else "当前环境未检出共用记忆库目录"
    )
    eff_sed_fb = (
        f"采集 {vbs.get('learnings_total', 0)} 条（窗内 {vbs.get('learnings_in_window', 0)}），"
        f"自动化转化率 {vb_conv}（生效规则 {vbs.get('enforced_evolved_rules_total', 0)} + 绑测 {vbs.get('bound_evolved_tests_total', 0)}，"
        f"自动归档 {auto_arch_n} · 缺失单测缺口 {gap_total_n}"
        + (f" · 排队消化 {unproc_n}" if unproc_n else "")
        + f"），窗内门禁拦截 {vbs.get('gate_blocks_in_window', 0)} 次"
        if vb.get("bases_count") else "尚无活跃验证基座数据"
    )
    ms = digest.get("maintenance_signals") if _isd(digest.get("maintenance_signals")) else {}
    ms_rg = ms.get("red_green_proven") if _isd(ms.get("red_green_proven")) else {}
    ms_ic = ms.get("independent_catches") if _isd(ms.get("independent_catches")) else {}
    ms_hp = list(ms.get("gate_duration_hotspots") or ())
    ms_fl = ms.get("flaky_or_env_instability") if _isd(ms.get("flaky_or_env_instability")) else {}
    ms_rc = ms.get("review_convergence_and_fp") if _isd(ms.get("review_convergence_and_fp")) else {}
    hp_txt = "；".join(f"{x.get('cmd_id')} {x.get('total_s')}s({x.get('runs')}次)" for x in ms_hp[:3]) or "无显著热点"
    fl_shas = ms_fl.get("flaky_shas") or ()
    fl_txt = (
        f"环境错 {ms_fl.get('gate_env_errors', 0)} 次 · 同SHA抖动 {len(fl_shas)} 处"
        + (f"（{', '.join(f'{k}:{v}' for k, v in list((ms_fl.get('top_cmd_env_errors') or {}).items())[:2])}）"
           if ms_fl.get("top_cmd_env_errors") else "")
    )
    team_tbls = ()
    if team_on:
        pm_rows = [
            [
                e(m.get("member")),
                f"<code>{e(m.get('team_up_version') or '—')}</code>",
                str(m.get("active_tasks", 0)),
                str(m.get("red_green_proven", 0)),
                f"拦{m.get('gate_blocks', 0)} / 错{m.get('gate_env_errors', 0)}",
                f"{m.get('review_pass', 0)} / {m.get('review_needs_fix', 0)}",
                f"收{m.get('inbox_errors', 0)} / 飞{m.get('feishu_errors', 0)}",
                e(_s(m.get("collected_at"))[:16] or "—"),
            ]
            for m in (ts.get("per_member") or ())
        ] or [["—", "—", "0", "0", "—", "—", "—", "—"]]
        cp_rows = [
            [tag(str(p.get("kind") or "共性"), "warn"), e("、".join(p.get("members") or ())), e(p.get("summary"))]
            for p in (ts.get("cross_member_patterns") or ())
        ] or [[tag("健康", "ok"), "—", "本周期未发现跨人复现的共性故障，全员运行平稳"]]
        team_tbls = (
            (f"团队成员上报与分布（共 {ts.get('members_count', 0)} 人）", "",
             ["成员", "team-up 版本", "活跃任务", "红绿留证", "门禁 拦/错", "评审 过/打回", "报错 收/飞", "上报时间"], pm_rows),
            (f"跨人共性痛点与版本一致性（{len(ts.get('cross_member_patterns') or ())} 项）", "",
             ["类型", "涉及成员", "现象与影响"], cp_rows),
        )
    tbls = (
        ("最小可行 RSI · 5 项零打标维护信号", "", ["信号", "本周期数据"], [
            ["1. 红绿留证闭环", f"{ms_rg.get('proven_tasks', 0)}/{ms_rg.get('active_tasks', dlv['active_tasks_count'])} 任务含先红后绿留证"],
            ["2. 门禁独立建功与逃逸", f"门禁拦 {ms_ic.get('gate_blocks', 0)} 次 · 演进单测真拦 {ms_ic.get('evolved_test_catches', 0)} 次（单独建功 {ms_ic.get('evolved_test_independent_catches', 0)} 次）· 7日热修 {ms_ic.get('hotfix_7d_total', 0)}"],
            ["3. 门禁耗时热点", e(hp_txt)],
            ["4. 抖动与环境故障", e(fl_txt)],
            ["5. 评审收敛与误伤", f"通过 {ms_rc.get('pass_rounds', wfr.get('pass_rounds', 0))} / 打回 {ms_rc.get('needs_fix_rounds', wfr.get('needs_fix_rounds', 0))} / 升级 {ms_rc.get('escalate_rounds', wfr.get('escalate_rounds', 0))} · 高豁免误伤 {len(ms_rc.get('high_friction_rules') or ())}"],
        ]),
        *team_tbls,
        (f"优化点（{len(items)}｜{e(csum)}）", ban, ["P", "环节", "问题", "建议", "拍板"], [
            [f"#{i}{tag(it['priority'])}", f"{tag(it['area'])} {e(it.get('category') or '修缺陷提效')}",
             f"<b>{e(it['title'])}</b> {e(it['symptom_and_evidence'])}",
             f"{e(it['action'])}"
             + (f"<div class='gap-det'>验证：{e(it['verification'])}</div>" if _s(it.get("verification")) else "")
             + (f"<div class='gap-det'>副作用：{e(it['side_effects'])}</div>" if _s(it.get("side_effects")) and _s(it.get("side_effects")) != "无" else ""),
             btns(i)]
            for i, it in enumerate(items, 1)
        ] or [["—", "—", "平稳", "", ""]]), ("Jev 关卡本轮演进记录", "", ["状态", "动作", "变更", "原因"], [
            *([tag("生效", "ok"), e(a.get("op")), e(a.get("summary")), e(a.get("reason") or "—")] for a in app),
            *([tag("护栏拦截", "warn"), e(r.get("op")), e(r.get("rule_id") or r.get("key")),
               e(r.get("reason"))] for r in rej),
        ] or [["—", "—", "稳", "—"]]),
        (f"通用验证基座与验证沉淀有效性看板（覆盖 {vb.get('bases_count', 0)} 仓 · 转化率 {vb_conv} · 首轮通过率 {vb_fp}）",
         sed_warn_box,
         ["项目", "技术栈", "基座与演进资产", "沉淀转化漏斗", "实战拦截成效", "旧债 / 沉睡 / 热修"], vb_rows),
        (f"按仓库打包 · 缺失回归单测提案（共 {len(gap_bundles)} 仓 {gap_total_n} 处，无需逐条核代码）",
         "",
         ["仓库", "缺失单测摘要（大白话影响）", "拍板"], gap_rows),
        (f"共用记忆库有效性看板（{mh.get('total_projects', 0)} 库 {mh.get('total_entries', 0)} 条 · 锚点覆盖 {mh_anc} · 失真 {mh.get('broken_anchors_count', 0)} · 引用率 {mh_ref}）",
         mh_warn_box,
         ["项目", "规模", "代码锚点", "活性与陈旧", "状态"], mh_rows),
        (rra_title, "", ["仓库", "位置", "类型", "只读线索与核查建议"], rra_rows),
        ("过程指标", "", ["环节", "指标"], [
            ["飞书桥", f"建{fbl['created_issues']}/关{fbl['bound_issues']} 错{fbl['api_or_catchup_errors']}"],
            ["收件箱", f"启{inbl['launched_team_up']}/在途{inb['open_origins_count']} 败{inbl['poll_failed']}"],
            ["调度", f"任务{dlv['active_tasks_count']} 窗{hyg['live_member_panes']}/wt{hyg['worktree_count']}"],
            ["验证沉淀有效性", f"覆盖{vb.get('bases_count', 0)}仓 · 自动化转化{vb_conv} · "
             f"规则{vb.get('total_enforced_evolved_rules', 0)}/绑测{vbs.get('bound_evolved_tests_total', 0)} · "
             f"窗内拦{vbs.get('gate_blocks_in_window', 0)}(演进测{vbs.get('evolved_test_catches_in_window', 0)}) · "
             f"积压{vb.get('total_pending_candidates', 0)}({pbk_s}) · 旧债{vb.get('total_baseline_debt', 0)}"],
            ["记忆有效性", f"{mh.get('total_projects', 0)}库{mh.get('total_entries', 0)}条({mh.get('total_kb', 0)}KB) · "
             f"锚点覆盖{mh_anc}/失真{mh.get('broken_anchors_count', 0)} · 结构错{mh.get('structural_errors_count', 0)} · "
             f"上次整理{mh_dream} · 任务引用{mh.get('tasks_referencing_memory', 0)}/{mh.get('active_tasks_count', 0)}({mh_ref})"],
            ["流程健康度体检", f"协议{wfp.get('kb',0)}KB·低用脚本：{('、'.join((wf.get('low_usage_scripts') or ())[:3]) if wf.get('low_usage_scripts') else '无')} 审{wfr.get('pass_rounds',0)}/"
             f"{wfr.get('needs_fix_rounds',0)} 软规则{wfs.get('non_protected_total',0)}"
             f"(高豁免误伤 {hfn}){wfw}"]]),
    )
    body = "".join([
        f"<div class='card'><b>结论</b><div>{e(analysis['headline'])}</div></div>",
        cg("先说人话", (("遇到了什么问题", analysis["problem_plain"]),
                        ("打算怎么解决", analysis["solution_plain"]), ("为什么这样做", analysis["why_plain"]))),
        cg("松绑但不放纵 · 双向体检", (
            ("不放纵 · 硬底线核查", _s(bc.get("keep_strict")) or "红线已锁死"),
            ("该松绑 · 减法与去摩擦", _s(bc.get("loosen_or_prune")) or "；".join(wf.get("warnings") or ()) or "无"),
            ("反打补丁自检", _s(bc.get("patch_guard")) or csum))),
        cg("记忆与验证沉淀 · 有效性体检", (
            ("记忆有效性", _s(eff.get("memory")) or eff_mem_fb),
            ("验证沉淀有效性", _s(eff.get("sedimentation")) or eff_sed_fb))),
        f"<h2>链路</h2><div class='card'>{_retro_svg(ns('飞书桥'), ns('收件箱'), ns('交付流程'), js)}</div>",
        *(f"<h2>{t}</h2>{ex}{html_table(h, r, raw_cells=True)}" for t, ex, h, r in tbls),
        cg("本周期核心四问自检", (
            ("1.做了什么", f"{dlv['active_tasks_count']}任务/{jc}把关"),
            ("2.为何取舍", analysis["solution_plain"]), ("3.何时会坏", f"拦{len(rej)}项"),
            ("4.踩坑收获", analysis["headline"]))),
        "<div class='preview-wrap' id='pw'><textarea id='pa' readonly></textarea></div>",
    ])
    dock = ('<button class="btn" id="bc">清空</button><button class="btn" id="bp">预览</button>'
            '<button class="btn primary" id="bo">复制待办指令给 Agent</button>')
    ml = model_label or "agy (gemini-4-neon-high, high)"
    sub_extra = f" · 共 {ts.get('members_count', 0)} 人上报" if team_on else ""
    return render_page(
        page_title, body, subtitle=f"{period}{sub_extra} · {fmt_local(generated_at)} · {ml}",
        dock_html=dock, extra_css=_CSS, extra_js=_JS.replace("__PICK__", pjson.replace("</", "<\\/")),
    )


def format_feishu_markdown(digest, analysis, report_path, *, gate_evolution=None, report_url=""):
    win, items, evo = digest["window"], analysis["items"], gate_evolution or {}
    app, rej = list(evo.get("applied") or ()), list(evo.get("rejected") or ())
    bc = analysis.get("balance_check") if _isd(analysis.get("balance_check")) else {}
    eff = analysis.get("effectiveness_check") if _isd(analysis.get("effectiveness_check")) else {}
    git, wfw = evo.get("git") or {}, list((digest.get("workflow_health") or {}).get("warnings") or ())
    vb = digest.get("verify_bases") if _isd(digest.get("verify_bases")) else {}
    vbs = vb.get("sedimentation") if _isd(vb.get("sedimentation")) else {}
    vb_conv = (f"{vbs['automation_conversion_rate'] * 100:.0f}%"
               if vbs.get("automation_conversion_rate") is not None else "—")
    gap_bundles = _extract_test_gap_bundles(vb)
    gap_total_n = sum(b["count"] for b in gap_bundles)
    ts = digest.get("team_summary") if _isd(digest.get("team_summary")) else {}
    team_on = bool(ts.get("enabled"))
    team_n = int(ts.get("members_count") or 0)
    team_members = "、".join(ts.get("members") or ())
    team_cross = list(ts.get("cross_member_patterns") or ())
    title_line = (
        f"**team-up 团队周期复盘（{win['since_label']} ~ {win['until_label']} · {team_n} 人上报）**"
        if team_on else f"**team-up 周期复盘（{win['since_label']} ~ {win['until_label']}）**"
    )
    # 已有在线 HTML 报告直链时，飞书只发极简 4 行摘要，避免长篇文字刷屏
    if report_url:
        stats = []
        if team_on and team_members:
            stats.append(f"覆盖成员：{team_members}")
        stats.append(f"优化点 {len(items)} 项")
        if team_cross:
            stats.append(f"跨人共性 {len(team_cross)} 项")
        if app:
            stats.append(f"Jev 自动演进 {len(app)} 项")
        if gap_bundles:
            stats.append(f"按仓补测提案 {len(gap_bundles)} 仓（{gap_total_n} 处）")
        if wfw:
            stats.append(f"提醒 {len(wfw)} 项")
        return "\n".join([
            title_line,
            analysis["headline"],
            f"- {' · '.join(stats)}",
            f"报告：{report_url}",
        ])
    auto_arch_n = int(vbs.get("auto_archived_total") or 0)
    unproc_n = int(vbs.get("pending_actionable_total") or 0)
    pend_parts = [f"自动归档 {auto_arch_n}"]
    if gap_total_n:
        pend_parts.append(f"缺失单测 {gap_total_n}")
    if unproc_n:
        pend_parts.append(f"排队消化 {unproc_n}")
    pend_detail_s = " · ".join(pend_parts)
    gap_preview = (
        "\n" + "\n".join(
            f"  - 补测提案：`{b['short_repo']}`（{b['count']} 处缺口：{'；'.join(b['plain_highlights'][:2])}，详见报告一键派 Agent）"
            for b in gap_bundles[:3]
        )
        + (f"\n  - 其余 {len(gap_bundles) - 3} 个仓库见下方报告" if len(gap_bundles) > 3 else "")
        if gap_bundles else ""
    )
    vb_line = (
        f"\n**验证沉淀有效性：** 已覆盖 {vb.get('bases_count', 0)} 仓 · 自动化转化 {vb_conv}"
        f"（演进规则 {vb.get('total_enforced_evolved_rules', 0)} + 绑测 {vbs.get('bound_evolved_tests_total', 0)} · "
        f"{pend_detail_s}）· 窗内门禁拦 {vbs.get('gate_blocks_in_window', 0)} 次 · "
        f"存量旧债 {vb.get('total_baseline_debt', 0)}"
        + gap_preview
        + (f"\n- 研判：{eff['sedimentation']}" if eff.get("sedimentation") else "")
        if vb.get("bases_count") or eff.get("sedimentation") else ""
    )
    mh = digest.get("memory_health") if _isd(digest.get("memory_health")) else {}
    mh_anc = f"{mh['anchor_coverage_rate'] * 100:.0f}%" if mh.get("anchor_coverage_rate") is not None else "—"
    mh_ref = f"{mh['memory_reference_rate'] * 100:.0f}%" if mh.get("memory_reference_rate") is not None else "—"
    mh_line = (
        f"\n**记忆有效性：** {mh.get('total_projects', 0)} 库 {mh.get('total_entries', 0)} 条（{mh.get('total_kb', 0)} KB）· "
        f"锚点覆盖 {mh_anc} / 失真 {mh.get('broken_anchors_count', 0)} · 结构错 {mh.get('structural_errors_count', 0)} · "
        f"任务引用率 {mh_ref}"
        + (f"\n- 研判：{eff['memory']}" if eff.get("memory") else "")
        if mh.get("available") or eff.get("memory") else ""
    )
    rra = digest.get("repo_rule_audit") if _isd(digest.get("repo_rule_audit")) else {}
    rra_findings = list(rra.get("findings") or ())
    rra_failed = int(rra.get("repos_failed") or 0)
    rra_skipped = int(rra.get("repos_skipped") or 0)
    rra_parts_md = []
    if rra.get("enabled") and (rra_findings or rra_failed or rra_skipped):
        rra_parts_md.append(
            f"\n**业务仓规则体检（只读提示）：** 已扫 {rra.get('repos_scanned', 0)} 仓"
            + (f" · 失败 {rra_failed} 仓" if rra_failed else "")
            + (f" · 跳过 {rra_skipped} 仓" if rra_skipped else "")
            + f" · 发现 {len(rra_findings)} 条线索"
        )
        for rr in (rra.get("repos") or ()):
            if _isd(rr) and rr.get("status") in ("error", "skipped"):
                tag_s = "失败" if rr.get("status") == "error" else "跳过"
                rra_parts_md.append(f"- [{tag_s}] `{rr.get('repo')}`：{rr.get('reason')}")
        for f in rra_findings[:3]:
            rra_parts_md.append(f"- `{f.get('repo')}` `{f.get('path')}:{f.get('line')}` {f.get('summary')}")
        if len(rra_findings) > 3:
            rra_parts_md.append(f"- 其余 {len(rra_findings) - 3} 条详见报告")
    rra_line = "\n".join(rra_parts_md)
    team_block = ""
    if team_on:
        cp_lines = [f"- [{p.get('kind')}] {p.get('summary')}" for p in team_cross[:4]]
        team_block = "\n".join([
            f"\n**团队汇总覆盖：** {team_n} 人（{team_members or '—'}）",
            *cp_lines,
        ])
    sha = f"（`{git.get('sha')}`）" if git.get("committed") else ""
    return "\n".join([
        title_line, analysis["headline"], "",
        *([team_block] if team_block else []),
        *([f"共 **{len(items)}** 项：", *(
            f"{i}. **[{it['priority']} · {it['area']} · {it.get('category') or '修缺陷提效'}] "
            f"{it['title']}**（{it['effort']}）"
            for i, it in enumerate(items, 1)
        )] if items else ["本周期平稳。"]),
        *(["\n**松绑但不放纵体检：**",
           *([f"- 守底线：{bc['keep_strict']}"] if bc.get("keep_strict") else []),
           *([f"- 可松绑：{bc['loosen_or_prune']}"] if bc.get("loosen_or_prune") else [])]
          if bc and (bc.get("keep_strict") or bc.get("loosen_or_prune")) else []),
        *([f"\n**Jev 关卡本轮已自动更新并过单测{sha}：**",
           *(f"- {a.get('summary')}：{a.get('reason')}" for a in app)] if app else []),
        *([f"- 护栏拦截 {len(rej)} 项。"] if rej else []),
        *([vb_line] if vb_line else []),
        *([mh_line] if mh_line else []),
        *([rra_line] if rra_line else []),
        *([f"\n**流程健康度提醒：** {'；'.join(wfw)}"] if wfw else []),
        f"\n报告：{report_path}",
    ])


class Retrospect:
    def effective_model_cfg(self):
        lp = self.hwf_home / "gitlab-inbox.local.json"
        lc = read_json(lp, {}) if lp.is_file() else {}
        loc_ov = lc.get("retrospect") if (_isd(lc) and _isd(lc.get("retrospect"))) else {}
        merged_ov = {**self._ov, **loc_ov}
        return {
            **self.cfg, **RC.resolve_service_role(
                "retrospect", overrides=merged_ov, defaults=DEFAULTS, hwf_home=self.hwf_home)
        }

    def _model_label(self, cfg=None):
        mc = cfg or getattr(self, "_last_model_cfg", None) or self.effective_model_cfg()
        th = _s(mc.get("thinking") or mc.get("reasoning_effort"))
        base = f"{mc.get('tool') or 'agy'} ({mc.get('model') or ''}{', ' + th if th else ''})"
        atts = getattr(self, "_last_attempts", None) or ()
        if len(atts) > 1 and atts[-1].get("ok"):
            return f"{base} [已自动降级]"
        return base

    def __init__(self, cfg, *, files=None, run=subprocess.run, now=time.time,
                 hwf_home=HWF_HOME, allow_local_remote=False):
        fls = files or Files()
        st = fls.load_state()
        [st.setdefault(k, d) for k, d in (
            ("last_slot", ""), ("last_run_at", 0.0), ("last_digest_slot", ""),
            ("attempts", {}), ("pending_notify", None), ("alerted_slots", []))]
        self.__dict__.update(
            raw_config=cfg, _ov=dict(cfg.get("retrospect") or {}), files=fls, run=run, now=now,
            hwf_home=Path(hwf_home), _allow_local_remote=bool(allow_local_remote), cfg={}, state=st,
            _last_model_cfg=None, _last_attempts=[],
            _thread=None, _lock=threading.Lock())
        self.cfg = self.effective_model_cfg()

    def _member_id(self) -> str:
        return resolve_member_id({**self.raw_config, "retrospect": self.cfg})

    def _resolve_team_role(self) -> tuple[str, str]:
        """以共享仓 _team.json 为全队汇总权单一真相；旧汇总机检测到换机或退场时自动让权防脑裂。"""
        explicit = _s(self.cfg.get("team_role")).lower()
        if explicit == "solo":
            return "solo", ""
        meta = read_team_meta(self.files.dir)
        my_mb = self._member_id()
        local_id = _s(self.cfg.get("team_aggregator_id"))
        local_is_agg = explicit == "aggregator" or (not explicit and bool(_s(self.cfg.get("feishu_chat_id"))))
        if meta:
            if meta.get("enabled") is False:
                if local_is_agg:
                    return "solo", "team mode disabled per _team.json; yielding aggregator role to solo"
                return "solo", ""
            agg = _s(meta.get("aggregator"))
            remote_id = _s(meta.get("aggregator_id"))
            if agg:
                is_me = (agg == my_mb) and (not remote_id or local_id == remote_id)
                if is_me:
                    return ("contributor", "") if explicit == "contributor" else ("aggregator", "")
                if local_is_agg:
                    return "contributor", f"yielding aggregator role to {agg} ({remote_id or 'legacy'}) per _team.json"
                return "contributor", ""
        if explicit in ("contributor", "aggregator"):
            return explicit, ""
        if _s(self.cfg.get("feishu_chat_id")):
            return "aggregator", ""
        return "solo", ""

    def _effective_team_role(self) -> str:
        return self._resolve_team_role()[0]

    def _target_report_chat_id(self) -> str:
        return _s(self.cfg.get("feishu_chat_id")) if self._effective_team_role() == "aggregator" else ""

    def publish_digest(
        self, since_ts, now_ts, *, slot_id: str, push: bool = True, allow_local_remote: bool | None = None,
    ) -> dict:
        """采集本机复盘数据、脱敏生成成员摘要，写入 verify-bases/retrospect-digests 并推送内网共享仓。"""
        f = self.files
        alr = self._allow_local_remote if allow_local_remote is None else bool(allow_local_remote)
        dg = collect_digest(self.raw_config, f, since_ts, now_ts, run=self.run, hwf_home=self.hwf_home)
        member = self._member_id()
        ver = _detect_team_up_version(self.hwf_home, run=self.run)
        md = build_member_digest(
            dg, slot_id=slot_id, member=member, team_up_version=ver, collected_at=iso_local(now_ts),
        )
        fp = write_member_digest(f.dir, md)
        sync_res = {"ok": True, "status": "skipped"}
        if push and _verify_sync_ready(f.dir):
            sync_res = _verify_sync_push(
                f.dir,
                message=f"chore(retrospect): upload sanitized digest {md['slot']}/{member}",
                run=self.run,
                allow_local_remote=alr,
            )
            if not sync_res.get("ok"):
                raise RetrospectError(f"publish digest sync failed: {sync_res.get('error') or sync_res.get('status')}")
        log(f"published member digest {md['slot']}/{member} (sync={sync_res.get('status')})")
        return {"ok": True, "member": member, "slot": md["slot"], "path": str(fp), "digest": md, "sync": sync_res}

    def tick_in_background(self):
        if not (self._thread and self._thread.is_alive()):
            self._thread = threading.Thread(target=lambda: _try(self.tick), name="retrospect", daemon=True)
            self._thread.start()

    def _queue_failure_alert(self, sid, err_text, attempts_count, max_attempts):
        alerted = self.state.setdefault("alerted_slots", [])
        if sid in alerted or not bool(self.cfg.get("feishu_notify", True)):
            return
        chain = RC.service_fallback_chain(
            "retrospect", overrides=self._ov, defaults=DEFAULTS, hwf_home=self.hwf_home
        )
        chain_desc = " → ".join(f"{c.get('tool')}/{c.get('model')}" for c in chain) or "默认模型"
        md = "\n".join([
            f"**⚠️ team-up 周期复盘执行失败告警（{sid}）**",
            f"本周期复盘已重试 **{attempts_count}/{max_attempts}** 次仍失败，为避免像过去一样静默停摆，已触发自动告警：",
            f"- 尝试链路：`{chain_desc}`",
            f"- 最后错误：`{str(err_text)[:260]}`",
            "- 排查建议：检查对应工具登录态/配额，或在 `~/.hwf/roles.local.yaml` 调整 `services.retrospect`（支持 `agy` / `codex` / `pi`）后手动补跑：`python3 ~/.hwf/scripts/retrospect.py run`",
        ])
        self.state["pending_notify"] = dict(
            key=f"retro-fail-{sid}", feishu_done=False, feishu_md=md,
        )
        self._flush_notify()
        alerted.append(sid)
        self.state["alerted_slots"] = alerted[-20:]

    def tick(self):
        with self._lock:
            self.cfg = self.effective_model_cfg()
            c, st = self.cfg, self.state
            if not c.get("enabled", True):
                return None
            now = self.now()
            st.get("pending_notify") and (self._flush_notify(), self.files.save_state(st))
            (sid, sts), (_, pts) = due_slots(now, c["weekdays"], int(c["hour"]), int(c["minute"]))
            last = str(st.get("last_slot") or "")
            if not last or (sid > last and now - sts > float(c["catchup_max_hours"]) * 3600):
                not last and (st.__setitem__("initialized_at", iso_local(now)),
                              log(f"initialized watermark at {sid}"))
                st["last_slot"] = sid
                return self.files.save_state(st)
            if sid <= last:
                return None
            atts = st.setdefault("attempts", {})
            att, ma = atts.setdefault(sid, {"count": 0, "last_at": 0.0}), int(c["max_attempts_per_slot"])
            cnt = int(att["count"])
            if cnt >= ma or (cnt and now - float(att.get("last_at") or 0) < float(c["retry_backoff_s"])):
                return None
            lr = float(st.get("last_run_at") or 0.0)
            max_span = float(c["max_lookback_days"]) * 86400.0
            uncovered_gap = None
            if 0 < lr < now:
                if now - lr <= max_span:
                    since = lr
                else:
                    # 超过单次最大回看跨度时按上限向前覆盖，不再回退 3.5 天悄悄丢弃中间事故数据，并显式报告缺口
                    since = now - max_span
                    uncovered_gap = {
                        "from": iso_local(lr),
                        "to": iso_local(since),
                        "from_label": fmt_local(lr),
                        "to_label": fmt_local(since),
                        "gap_hours": round((since - lr) / 3600.0, 1),
                    }
            else:
                since = pts
            # 多人模式下先静默拉取共享仓中的 _team.json（单机未配 verify-bases 或显式 solo 时跳过；仅在跨槽位触发时执行）
            if _verify_sync_ready(self.files.dir) and _s(c.get("team_role")).lower() != "solo":
                _try(lambda: _verify_sync_pull(
                    self.files.dir, min_interval_s=0.0, run=self.run,
                    allow_local_remote=self._allow_local_remote,
                ))
            role, yield_reason = self._resolve_team_role()
            if yield_reason:
                log(yield_reason)
            if role == "contributor":
                try:
                    res = self.publish_digest(
                        since, now, slot_id=sid, push=True, allow_local_remote=self._allow_local_remote,
                    )
                    st.update(last_slot=sid, last_run_at=now, last_digest_slot=sid)
                    atts.pop(sid, None)
                except Exception as err:
                    att.update(count=cnt + 1, last_at=now, error=str(err)[:300])
                    log(f"contributor digest publish {sid} failed ({att['count']}/{ma}): {str(err)[:160]}")
                    res = None
                self.files.save_state(st)
                return res
            if role == "aggregator":
                delay_m = max(0, int(c.get("team_aggregate_delay_minutes", 15)))
                if st.get("last_digest_slot") != sid:
                    if _verify_sync_ready(self.files.dir):
                        my_mb = self._member_id()
                        local_id = _s(c.get("team_aggregator_id"))
                        cur_tm = read_team_meta(self.files.dir)
                        if not cur_tm:
                            write_team_meta(
                                self.files.dir, aggregator=my_mb, aggregate_delay_minutes=delay_m,
                                aggregator_id=local_id, enabled=True,
                            )
                        elif (cur_tm.get("enabled", True) and _s(cur_tm.get("aggregator")) == my_mb
                              and int(cur_tm.get("aggregate_delay_minutes") or -1) != delay_m):
                            write_team_meta(
                                self.files.dir, aggregator=my_mb, aggregate_delay_minutes=delay_m,
                                aggregator_id=_s(cur_tm.get("aggregator_id")) or local_id, enabled=True,
                            )
                    _try(lambda: self.publish_digest(
                        since, now, slot_id=sid, push=True, allow_local_remote=self._allow_local_remote,
                    ))
                    st["last_digest_slot"] = sid
                    self.files.save_state(st)
                if now < sts + delay_m * 60.0:
                    return None
                try:
                    res = self.execute_team_review(
                        since, now, slot_id=sid, notify=True, uncovered_gap=uncovered_gap,
                        allow_local_remote=self._allow_local_remote,
                    )
                    st.update(last_slot=sid, last_run_at=now, last_digest_slot=sid)
                    atts.pop(sid, None)
                    if sid in (st.get("alerted_slots") or ()):
                        st["alerted_slots"] = [x for x in st["alerted_slots"] if x != sid]
                except Exception as err:
                    att.update(count=cnt + 1, last_at=now, error=str(err)[:300])
                    if att["count"] >= ma:
                        log(f"team retrospect {sid} failed {ma} times: {str(err)[:140]}")
                        self._queue_failure_alert(sid, err, att["count"], ma)
                    res = None
                self.files.save_state(st)
                return res
            try:
                res = self.execute_review(since, now, slot_id=sid, notify=True, uncovered_gap=uncovered_gap)
                st.update(last_slot=sid, last_run_at=now)
                atts.pop(sid, None)
                if sid in (st.get("alerted_slots") or ()):
                    st["alerted_slots"] = [x for x in st["alerted_slots"] if x != sid]
            except Exception as err:
                att.update(count=cnt + 1, last_at=now, error=str(err)[:300])
                if att["count"] >= ma:
                    log(f"retrospect {sid} failed {ma} times: {str(err)[:140]}")
                    self._queue_failure_alert(sid, err, att["count"], ma)
                res = None
            self.files.save_state(st)
            return res

    def execute_team_review(
        self, since_ts, now_ts, *, slot_id: str = "", notify: bool = True,
        apply_gates=None, verify_gates_fn=None, uncovered_gap=None, allow_local_remote: bool | None = None,
    ):
        """汇总全队脱敏成员摘要并执行一次团队级复盘，推送至配置群聊（或默认私聊）。"""
        f, c = self.files, self.cfg
        alr = self._allow_local_remote if allow_local_remote is None else bool(allow_local_remote)
        eff_slot = slot_id or slot_id_for(datetime.fromtimestamp(now_ts))
        if _verify_sync_ready(f.dir):
            _try(lambda: _verify_sync_pull(f.dir, min_interval_s=0.0, run=self.run, allow_local_remote=alr))
            removed = prune_old_digests(f.dir, now_ts=now_ts, retention_days=float(c.get("team_digest_retention_days", 60)))
            if removed:
                _try(lambda: _verify_sync_push(
                    f.dir, message=f"chore(retrospect): prune expired digests ({len(removed)})",
                    run=self.run, allow_local_remote=alr,
                ))
        member_digests = load_slot_digests(f.dir, eff_slot)
        return self.execute_review(
            since_ts, now_ts, slot_id=eff_slot, notify=notify,
            apply_gates=apply_gates, verify_gates_fn=verify_gates_fn,
            uncovered_gap=uncovered_gap, team_member_digests=member_digests,
        )

    def execute_review(self, since_ts, now_ts, *, slot_id="", notify=True,
                       apply_gates=None, verify_gates_fn=None, uncovered_gap=None,
                       team_member_digests=None):
        f, c = self.files, self.cfg
        do_e = bool(c.get("auto_evolve_gates", False)) if apply_gates is None else apply_gates
        do_synth = bool(c.get("auto_synth_verify", True))
        sweep_errors: list[dict[str, str]] = []
        # 先执行验证沉淀收敛与覆盖核查（异常显式记录，不再静默吞掉）
        if do_synth or do_e:
            try:
                ve = load_script("verify-evolve.py", module_name="hwf_verify_evolve")
                projs = self.raw_config.get("projects") if _isd(self.raw_config.get("projects")) else {}
                for pkey, rstr in projs.items():
                    if not (rstr and Path(str(rstr)).is_dir()):
                        continue
                    try:
                        ve.evolve_repository(str(rstr), state_root=f.dir)
                    except Exception as exc:
                        sweep_errors.append({"repo": str(pkey), "stage": "evolve", "error": str(exc)[:200]})
                    if do_synth:
                        try:
                            sres = ve.synthesize_pending_candidates(
                                str(rstr), state_root=f.dir, hwf_home=self.hwf_home, max_items=24,
                            )
                            if isinstance(sres, dict) and sres.get("ok") is False:
                                sweep_errors.append({
                                    "repo": str(pkey), "stage": "synthesize",
                                    "error": str(sres.get("error") or sres.get("diag") or "failed")[:200],
                                })
                        except Exception as exc:
                            sweep_errors.append({"repo": str(pkey), "stage": "synthesize", "error": str(exc)[:200]})
            except Exception as exc:
                sweep_errors.append({"repo": "*", "stage": "load", "error": str(exc)[:200]})
        dg = collect_digest(
            self.raw_config, f, since_ts, now_ts, run=self.run, hwf_home=self.hwf_home,
            uncovered_gap=uncovered_gap, sweep_errors=sweep_errors,
        )
        if team_member_digests is not None:
            eff_slot = slot_id or slot_id_for(datetime.fromtimestamp(now_ts))
            my_mb = self._member_id()
            all_mds = list(team_member_digests)
            if not any(_isd(m) and _sanitize_member_id(m.get("member")) == my_mb for m in all_mds):
                all_mds.append(build_member_digest(
                    dg, slot_id=eff_slot, member=my_mb,
                    team_up_version=_detect_team_up_version(self.hwf_home, run=self.run),
                    collected_at=iso_local(now_ts),
                ))
            dg = aggregate_team_digests(dg, all_mds, slot_id=eff_slot)
        f.cwd.mkdir(parents=True, exist_ok=True)
        (f.cwd / "digest-input.json").write_text(json.dumps(dg, ensure_ascii=False, indent=2))
        pp = f.cwd / "prompt.txt"
        prompt_text = ANALYSIS_PROMPT_TEMPLATE.format(
            since_label=dg["window"]["since_label"],
            until_label=dg["window"]["until_label"], hwf_home=self.hwf_home)
        if _isd(ts := dg.get("team_summary")) and ts.get("enabled"):
            prompt_text += (
                f"\n\n补充说明（team-up 多人团队汇总复盘）：本次 `digest-input.json` 已聚合 {ts.get('members_count', 0)} 名成员"
                f"（{'、'.join(ts.get('members') or ())}）的脱敏统计摘要，见 `team_summary`。"
                "请优先聚焦 `team_summary.cross_member_patterns`（≥2 名成员共同遇到的痛点、门禁环境错、版本漂移与共性返工），"
                "对流程与工具做系统性改进，不要针对个人追责。\n"
            )
        pp.write_text(prompt_text)
        an = parse_analysis_json(self.ask_model(pp))
        evo = (JG.apply_gate_updates(
            an["gate_updates"], dg["jev_gates"], hwf_home=self.hwf_home, state_dir=f.dir,
            now_ts=now_ts, verify_fn=verify_gates_fn,
            auto_git_sync=bool(notify and c.get("git_sync_gates", False)), git_runner=self.run,
        ) if do_e and an.get("gate_updates") else {
            "applied": [], "rejected": [], "verified": True, "git": {"committed": False},
            **({"skipped_unapplied": list(an["gate_updates"])} if (not do_e and an.get("gate_updates")) else {}),
        })
        if evo.get("applied"):
            dg["jev_gates"] = JG.summarize_gate_telemetry(f.dir, self.hwf_home, since_ts, now_ts)
        f.reports_dir.mkdir(parents=True, exist_ok=True)
        st = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d-%H%M")
        rp = f.reports_dir / f"retrospect-{st}.html"
        doc = render_html_report(dg, an, now_ts, gate_evolution=evo, model_label=self._model_label())
        [p.write_text(doc) for p in (rp, f.latest_report)]
        hr, sc = self.raw_config.get("html_reports"), self.hwf_home / "scripts/upload-html.py"
        r = _run(self.run, [sys.executable, str(sc), "create", "--file", str(rp)], 30) if (
            _isd(hr) and _s(hr.get("base_url")) and sc.is_file()) else None
        ud = _try(lambda: json.loads(_s(r.stdout) or "{}"), {}) if r and r.returncode == 0 else {}
        rurl = _s(ud.get("url")) if _isd(ud) and ud.get("ok") else ""
        f.append_jsonl(f.history, dict(
            slot=slot_id or f"manual-{st}", at=iso_local(now_ts), since=dg["window"]["since"],
            until=dg["window"]["until"], headline=an["headline"],
            balance_check=an.get("balance_check") or {},
            effectiveness_check=an.get("effectiveness_check") or {},
            model_used=self._model_label(),
            fallback_used=bool(len(self._last_attempts) > 1 and self._last_attempts[-1].get("ok")),
            item_count=len(an["items"]),
            items=an["items"], gate_applied_count=len(evo.get("applied") or ()),
            gate_evolution=evo, report_path=str(rp), report_url=rurl))
        if notify:
            target_chat = self._target_report_chat_id()
            self.state["pending_notify"] = dict(
                key=f"retro-{slot_id or st}", feishu_done=not bool(c.get("feishu_notify", True)),
                feishu_md=format_feishu_markdown(dg, an, f.latest_report, gate_evolution=evo, report_url=rurl),
                **({"chat_id": target_chat} if target_chat else {}),
            )
            self._flush_notify()
        return dict(digest=dg, analysis=an, gate_evolution=evo, report_path=str(rp), report_url=rurl)

    def ask_model(self, pp):
        mc = self.effective_model_cfg()
        txt, _, err, diag, used_cfg, attempts = RC.run_headless_with_fallback(
            "retrospect", prompt_file=pp, mode="retrospect", forbid_tools=False, cwd=self.files.cwd,
            overrides=mc, defaults=DEFAULTS, hwf_home=self.hwf_home,
            timeout_s=int(mc.get("model_timeout_s") or mc.get("timeout_s") or 600), run=self.run)
        self._last_model_cfg = used_cfg or mc
        self._last_attempts = attempts
        _req(not err and txt, f"{_s((used_cfg or mc).get('tool') or 'agy').lower()} 失败（{err or 'empty'}）：{diag}")
        return txt

    def _flush_notify(self):
        if not _isd(p := self.state.get("pending_notify")):
            self.state["pending_notify"] = None
            return
        if not p.get("feishu_done"):
            cid = _s(p.get("chat_id"))
            ok = self.send_feishu_private(p["feishu_md"], p["key"], chat_id=cid) if cid else self.send_feishu_private(p["feishu_md"], p["key"])
            p["feishu_done"] = ok
        p.get("feishu_done") and self.state.__setitem__("pending_notify", None)

    def send_feishu_private(self, md, ikey, *, chat_id=""):
        sec = self.files.read_json(self.files.feishu_state, {}).get("secretary") or {}
        if not (cid := _s(chat_id) or str(sec.get("chat_id") or "")):
            return True
        nvm = tuple(sorted((Path.home() / ".nvm/versions/node").glob("*/bin/lark-cli"), reverse=True))
        cmd = [find_executable("lark-cli", nvm), "im", "+messages-send", "--chat-id", cid,
               "--markdown", "-", "--idempotency-key", ikey[:50], "--as", "bot"]
        r = _run(self.run, cmd, 30, input=md)
        if not r or r.returncode != 0:
            log(f"feishu send failed rc={r.returncode if r else 'err'}")
            return False
        d = _try(lambda: json.loads(r.stdout) if r.stdout.strip() else {}, {})
        return not (_isd(d) and d.get("ok") is False)


def init_team_aggregator(
    *, chat_id: str, hwf_home: Path = HWF_HOME, state_dir: Path | None = None,
    member: str = "", delay_minutes: int = 15, run=subprocess.run, allow_local_remote: bool = False,
) -> dict:
    """将本机设为团队复盘汇总机，写入本机私有配置并向内网 verify-bases.git 发布 _team.json。"""
    cid = _s(chat_id)
    _req(bool(cid), "缺少 --chat-id（飞书目标群/会话 ID）")
    sdir = Path(state_dir) if state_dir is not None else (Path(hwf_home) / "state")
    _req(_verify_sync_ready(sdir), f"尚未初始化内网 verify-bases 同步仓（{sdir / 'verify-bases'}），请先执行 verify-sync.py init")
    lpath = Path(hwf_home) / "gitlab-inbox.local.json"
    cpath = Path(hwf_home) / "gitlab-inbox.config.json"
    sh = read_json(cpath, {}) if cpath.is_file() else {}
    lc = read_json(lpath, {}) if lpath.is_file() else {}
    if not _isd(lc):
        lc = {}
    eff_member = _sanitize_member_id(member) if _s(member) else resolve_member_id({**sh, **lc})
    delay = max(0, int(delay_minutes))
    agg_id = f"agg_{secrets.token_hex(6)}"
    rcfg = dict(lc.get("retrospect") or {}) if _isd(lc.get("retrospect")) else {}
    rcfg.update(
        team_role="aggregator",
        feishu_chat_id=cid,
        team_aggregate_delay_minutes=delay,
        team_aggregator_id=agg_id,
        **({"member_id": eff_member} if _s(member) else {}),
    )
    lc["retrospect"] = rcfg
    atomic_write_json(lpath, lc, compact=False, indent=2)

    _verify_sync_pull(sdir, min_interval_s=0.0, run=run, allow_local_remote=allow_local_remote)
    tm_path = write_team_meta(
        sdir, aggregator=eff_member, aggregate_delay_minutes=delay, aggregator_id=agg_id, enabled=True,
    )
    sync_res = _verify_sync_push(
        sdir, message=f"chore(retrospect): set team aggregator={eff_member} ({agg_id})",
        run=run, allow_local_remote=allow_local_remote,
    )
    _req(bool(sync_res.get("ok")), f"推送 _team.json 到 verify-bases.git 失败：{sync_res.get('error') or sync_res.get('status')}")
    return {
        "ok": True,
        "aggregator": eff_member,
        "aggregator_id": agg_id,
        "feishu_chat_id": cid,
        "aggregate_delay_minutes": delay,
        "local_config": str(lpath),
        "team_meta": str(tm_path),
        "sync": sync_res,
    }


def disable_team_retrospect(
    *, local_only: bool = False, hwf_home: Path = HWF_HOME, state_dir: Path | None = None,
    run=subprocess.run, allow_local_remote: bool = False,
) -> dict:
    """清理本机汇总角色配置；默认同步关闭共享仓团队模式（全员恢复单人私聊复盘），加 --local-only 时仅清本机。"""
    sdir = Path(state_dir) if state_dir is not None else (Path(hwf_home) / "state")
    lpath = Path(hwf_home) / "gitlab-inbox.local.json"
    lc = read_json(lpath, {}) if lpath.is_file() else {}
    removed_keys = []
    if _isd(lc) and _isd(lc.get("retrospect")):
        rcfg = dict(lc["retrospect"])
        for k in ("team_role", "feishu_chat_id", "team_aggregator_id", "team_aggregate_delay_minutes"):
            if k in rcfg:
                rcfg.pop(k, None)
                removed_keys.append(k)
        if rcfg:
            lc["retrospect"] = rcfg
        else:
            lc.pop("retrospect", None)
        atomic_write_json(lpath, lc, compact=False, indent=2)

    sync_res: dict = {"ok": True, "status": "local_only"}
    tm_path = ""
    if not local_only and _verify_sync_ready(sdir):
        _verify_sync_pull(sdir, min_interval_s=0.0, run=run, allow_local_remote=allow_local_remote)
        tp = write_team_meta(sdir, aggregator="", aggregator_id="", enabled=False)
        tm_path = str(tp)
        sync_res = _verify_sync_push(
            sdir, message="chore(retrospect): disable team retrospect mode",
            run=run, allow_local_remote=allow_local_remote,
        )
        _req(bool(sync_res.get("ok")), f"推送 _team.json 关闭团队模式失败：{sync_res.get('error') or sync_res.get('status')}")
    return {
        "ok": True,
        "local_only": bool(local_only),
        "removed_local_keys": removed_keys,
        "local_config": str(lpath),
        **({"team_meta": tm_path} if tm_path else {}),
        "sync": sync_res,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for nm in ("collect", "run"):
        p = sub.add_parser(nm)
        p.add_argument("--days", type=float, default=3.5)
        if nm == "run":
            [p.add_argument(f, action="store_true")
             for f in ("--no-notify", "--no-apply-gates", "--apply-gates", "--open", "--team")]
            p.add_argument("--slot", default="", help="指定团队复盘槽位（如 2026-12-31-12:00）")
    ppub = sub.add_parser("publish", help="采集本机脱敏摘要并上传至 verify-bases.git")
    ppub.add_argument("--days", type=float, default=3.5)
    ppub.add_argument("--slot", default="", help="目标槽位（默认当前最近槽位）")
    ppub.add_argument("--no-push", action="store_true", help="仅写本地不推送远端")
    pti = sub.add_parser("team-init", help="将本机设为团队复盘汇总机并配置飞书群推送（重复执行可更换汇总机或目标群）")
    pti.add_argument("--chat-id", required=True, help="目标飞书群/私聊 chat_id")
    pti.add_argument("--delay-minutes", type=int, default=15, help="等待各成员上传摘要的缓冲分钟数（默认 15）")
    pti.add_argument("--member", default="", help="显式指定本机汇总者用户名（默认取 allowed_users 首项）")
    pto = sub.add_parser("team-off", help="关闭团队复盘汇总（全员恢复单人私聊复盘；加 --local-only 仅清理本机汇总配置）")
    pto.add_argument("--local-only", action="store_true", help="仅清除本机汇总角色配置，不关闭共享仓团队模式")
    sub.add_parser("tick")
    args, now = ap.parse_args(argv), time.time()
    if args.cmd == "team-init":
        res = init_team_aggregator(
            chat_id=args.chat_id, hwf_home=HWF_HOME, member=args.member, delay_minutes=args.delay_minutes,
        )
        print(_jd(res))
        return 0
    if args.cmd == "team-off":
        res = disable_team_retrospect(local_only=bool(args.local_only), hwf_home=HWF_HOME)
        print(_jd(res))
        return 0
    cp = HWF_HOME / "gitlab-inbox.config.json"
    _req(cp.exists(), f"缺少配置 {cp}")
    sh, lc = read_json(cp, {}), read_json(HWF_HOME / "gitlab-inbox.local.json", {})
    sp, lpr = sh.get("projects") or [], lc.get("projects") or {}
    projs = ({**sp, **lpr} if _isd(sp)
             else {**{p: str(lpr.get(p) or "") for p in sp}, **{k: str(v) for k, v in lpr.items()}})
    ret_cfg = {
        **(sh.get("retrospect") if _isd(sh.get("retrospect")) else {}),
        **(lc.get("retrospect") if _isd(lc.get("retrospect")) else {}),
    }
    cfg = {
        **sh, **{k: v for k, v in lc.items() if k not in ("projects", "retrospect")},
        "projects": projs, **({"retrospect": ret_cfg} if ("retrospect" in sh or "retrospect" in lc) else {}),
    }
    retro = Retrospect(cfg)
    if args.cmd == "collect":
        dg = collect_digest(cfg, retro.files, now - float(args.days) * 86400.0, now)
        retro.files.cwd.mkdir(parents=True, exist_ok=True)
        (out := retro.files.cwd / "digest-input.json").write_text(json.dumps(dg, ensure_ascii=False, indent=2))
        print(_jd({"digest_path": str(out), "active_tasks": dg["delivery"]["active_tasks_count"]}))
    elif args.cmd == "publish":
        (cur_sid, _), _ = due_slots(now, retro.cfg["weekdays"], int(retro.cfg["hour"]), int(retro.cfg["minute"]))
        sid = _s(args.slot) or cur_sid
        res = retro.publish_digest(now - float(args.days) * 86400.0, now, slot_id=sid, push=not args.no_push)
        print(_jd({"ok": True, "slot": res["slot"], "member": res["member"], "path": res["path"], "sync": res["sync"]}))
    elif args.cmd == "run":
        use_team = bool(args.team) or retro._effective_team_role() == "aggregator"
        if use_team:
            (cur_sid, _), _ = due_slots(now, retro.cfg["weekdays"], int(retro.cfg["hour"]), int(retro.cfg["minute"]))
            sid = _s(args.slot) or cur_sid
            res = retro.execute_team_review(
                now - float(args.days) * 86400.0, now, slot_id=sid,
                notify=not args.no_notify,
                apply_gates=bool(args.apply_gates and not args.no_apply_gates))
        else:
            # 手动 run 与定时任务保持一致：默认禁止自动改写 Jev 规则（仅显式 --apply-gates 且未传 --no-apply-gates 时启用）
            res = retro.execute_review(
                now - float(args.days) * 86400.0, now,
                notify=not args.no_notify,
                apply_gates=bool(args.apply_gates and not args.no_apply_gates))
        retro.files.save_state(retro.state)
        args.open and webbrowser.open(Path(res["report_path"]).as_uri())
        dg_res = res.get("digest") if _isd(res.get("digest")) else {}
        ts = dg_res.get("team_summary") if _isd(dg_res.get("team_summary")) else {}
        print(_jd({
            "report_path": res["report_path"], "item_count": len(res["analysis"]["items"]),
            **({"team_members": ts.get("members_count", 0)} if ts.get("enabled") else {}),
        }))
    else:
        retro.tick()
    return 0


if __name__ == "__main__":
    sys.exit(main())
