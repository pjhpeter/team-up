#!/usr/bin/env python3
"""周期复盘（每周二、周五 12:00）：汇总交付链路与 Jev 关卡数据并产出图文报告。"""

import argparse, json, os, re, statistics, subprocess, sys, threading, time, webbrowser
from collections import Counter
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import gitlab_projects as GP, jev_gates as JG, role_config as RC
from hwf_core.html_page import esc, render_page, table as html_table, tag
from hwf_core.io import (
    append_jsonl, atomic_write_json, fmt_local, iso_local, load_script, parse_iso_ts,
    read_json, read_jsonl,
)
from hwf_core.proc import find_executable as _find_exec
from hwf_core.state_docs import read_state_top

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
STATE_DIR, PROTOCOL_SIZE_WARN_BYTES = HWF_HOME / "state", 20480
DEFAULTS = dict(
    enabled=True, weekdays=[1, 4], hour=12, minute=0, catchup_max_hours=72,
    default_lookback_days=3.5, max_lookback_days=14.0, tool="agy",
    model="gemini-4-neon-high", thinking="high", reasoning_effort="high",
    fallbacks=[{"tool": "codex", "model": "gpt-6.2-astra", "thinking": "high", "timeout_s": 600}],
    model_timeout_s=600, max_attempts_per_slot=3, retry_backoff_s=900,
    feishu_notify=True,
    auto_evolve_gates=True, auto_synth_verify=True, git_sync_gates=False,
)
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
_MEM_REF_RE = re.compile(r"(?:\.agents/memory/|MEMORY\.md|共用记忆|记忆库)", re.I)
_MEM_DREAM_RE = re.compile(r"dream|整理|consolidat", re.I)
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
find_executable = lambda n, ex=(): _find_exec(n, extra_paths=tuple(str(p) for p in ex)) or n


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


def _collect_task_dir(td, since, now):
    hrs, trs, bnc, envl, seen_bnc, hi, lo, mx, rev, dev = set(), set(), [], [], set(), now + 60.0, float("inf"), -1.0, 0, 0
    for rt, ds, fs in os.walk(td):
        ds[:] = [d for d in ds if not d.startswith(".")]
        rel = () if rt == str(td) else Path(rt).relative_to(td).parts
        top = rel[0] if rel else ""
        for fn in fs:
            mt = None if fn.startswith(".") else _try(lambda p=os.path.join(rt, fn): os.lstat(p).st_mtime)
            if mt is None or not (since <= mt <= hi):
                continue
            lo, mx, dev = min(lo, mt), max(mx, mt), dev + (top == "development")
            hrs.add(int(mt // 3600))
            if top in ("reviews", "testing"):
                rev += top == "reviews"
                top == "testing" and trs.add(rel[1] if len(rel) >= 2 else fn)
                if fn.lower().endswith(".md") and (len(bnc) < 4 or len(envl) < 2):
                    rb, re_lim = _extract_real_bounce_lines(_rtxt(Path(rt, fn)), top=top, fn=fn)
                    for item in rb:
                        key = re.sub(r"\s+", " ", item)[:100]
                        if key not in seen_bnc and len(bnc) < 4:
                            seen_bnc.add(key)
                            bnc.append(f"{td.name}/{top}/{fn}: {item}")
                    for item in re_lim:
                        if len(envl) < 2:
                            envl.append(f"{td.name}/{top}/{fn}: {item}")
    if mx < 0:
        return None
    sf = td / "STATE.md"
    rs = _rtxt(sf) if sf.is_file() else ""
    ti, sh, ah = (read_state_top(rs) if rs else {}), round((mx - lo) / 3600.0, 2), len(hrs)
    nbk = Counter(
        str(r.get("kind") or "unknown") for ln in _rtxt(td / "notes.jsonl").splitlines()
        if '"at"' in ln and _isd(r := _try(lambda s=ln: json.loads(s)))
        and (ts := parse_any_ts(r.get("at"))) is not None and since <= ts <= hi
    )
    return dict(
        task_id=td.name, path=str(td), state_path=str(sf) if rs else "", active_hours=ah,
        window_span_hours=sh, idle_or_wait_hours_est=round(max(0.0, sh - ah), 2),
        state_kb=round(len(rs.encode()) / 1024.0, 1) if rs else 0.0,
        state_lines=rs.count("\n") + 1 if rs else 0, notify_mode=ti.get("通知模式", ""),
        stage=ti.get("当前阶段", ""), waiting_user=ti.get("待用户事项", ""),
        notes_in_window=sum(nbk.values()), notes_by_kind=dict(nbk), reviews_touched=rev,
        testing_rounds_touched=len(trs), dev_artifacts_touched=dev, bounce_samples=bnc[:4],
        env_limited_samples=envl[:2],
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


def _collect_memory_health(mem_root, projs, tasks, since_ts, now_ts, *, run=subprocess.run, hwf_home=HWF_HOME):
    """采集共用记忆库的结构健康、锚点失真、陈旧膨胀、维护活性与交付引用信号。"""
    root = Path(mem_root).expanduser() if mem_root else None
    if not root or not root.is_dir():
        return dict(
            available=False, memory_root=str(root or ""), total_projects=0, total_entries=0, total_kb=0.0,
            structural_errors_count=0, structural_errors_samples=[], broken_anchors_count=0,
            broken_anchors_samples=[], broken_wikilinks_count=0, bloat_entries_count=0,
            stale_30d_count=0, anchor_coverage_rate=None, near_limit_projects=[],
            commits_in_window=0, entries_added_in_window=0, entries_deleted_in_window=0,
            days_since_last_dream=None, tasks_referencing_memory=0, active_tasks_count=len(tasks or ()),
            memory_reference_rate=None, memory_reference_samples=[], uncovered_projects=[],
            projects=[], warnings=[],
        )
    allow_home = os.path.realpath(root) == os.path.realpath(Path.home() / ".agents/memory")
    pdirs = sorted(
        d for d in root.iterdir()
        if d.is_dir() and not d.name.startswith(".") and d.name != "skills" and (d / "MEMORY.md").is_file()
    )
    gdir = root / "_global"
    global_stems = {f.stem for f in gdir.glob("*.md") if f.name != "MEMORY.md"} if gdir.is_dir() else set()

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
                        norm_a = anc.replace("\\", "/").lstrip("./")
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

    # Git 维护活性（窗口提交数、增删条数、距上次 dream 整理天数）
    commits_win = added_win = deleted_win = 0
    days_since_dream = None
    if (root / ".git").exists():
        gl = _run(run, ["git", "-C", str(root), "log", f"--since={iso_local(since_ts)}", "--name-status", "--format=@@@%H"])
        if gl and gl.returncode == 0:
            for ln in gl.stdout.splitlines():
                if ln.startswith("@@@"):
                    commits_win += 1
                elif ln.startswith("A\t") and ln.endswith(".md") and not ln.endswith("MEMORY.md"):
                    added_win += 1
                elif ln.startswith("D\t") and ln.endswith(".md") and not ln.endswith("MEMORY.md"):
                    deleted_win += 1
        gd = _run(run, ["git", "-C", str(root), "log", "-n", "60", "--format=%at\t%s"])
        if gd and gd.returncode == 0:
            for ln in gd.stdout.splitlines():
                ts_s, _, subj = ln.partition("\t")
                if _MEM_DREAM_RE.search(subj) and (dts := _try(lambda s=ts_s: float(s))) is not None:
                    days_since_dream = round(max(0.0, (now_ts - dts) / 86400.0), 1)
                    break

    # 交付任务中记忆实际引用信号（只扫本周期活跃任务的文本交付记录，零额外开销）
    ref_tasks, ref_samples = 0, []
    stem_tokens = [s for s in all_entry_stems if len(s) >= 8]
    for t in (tasks or ()):
        td = Path(t["path"]) if _isd(t) and t.get("path") else None
        if not (td and td.is_dir()):
            continue
        hit_label = ""
        cand_files = [td / "STATE.md", *(sorted((td / "analysis").glob("*.md"))[:4] if (td / "analysis").is_dir() else ()),
                      *(sorted((td / "reviews").glob("*.md"))[:4] if (td / "reviews").is_dir() else ()),
                      *sorted(td.glob("dispatch-*.md"))[:4]]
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


def _collect_workflow_health(hwf_home, projs, inb, since, jsum, *, mem_health=None, vb_summary=None):
    rp = (hwf_home / "PROTOCOL.md").read_bytes() if (hwf_home / "PROTOCOL.md").is_file() else b""
    pb, pw, bt, ulk, vc = len(rp), len(rp) > PROTOCOL_SIZE_WARN_BYTES, 0, 0, Counter()
    ok = lambda v: (t := parse_any_ts(v)) is None or t >= since
    for tmp in {Path(r).expanduser().resolve() / ".hwf/tmp" for r in projs.values() if r}:
        for ch in (tmp.iterdir() if tmp.is_dir() else ()):
            wts = (read_json(ch / "review-budget.json", {}) or {}).get("worktrees") if ch.is_dir() else None
            ins = [v for v in wts.values() if _isd(v)] if _isd(wts) else ()
            hs = [str(h.get("verdict") or "") for i in ins for h in (i.get("history") or ())
                  if _isd(h) and ok(h.get("at"))]
            us = sum(_isd(u) and bool(u.get("consumed")) and ok(u.get("consumed_at"))
                     for i in ins for u in (i.get("arch_ruling_unlocks") or ()))
            vc.update(hs)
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
    return dict(
        protocol=dict(bytes=pb, kb=round(pb / 1024.0, 1), warn=pw,
                      lines=rp.count(b"\n") + int(bool(rp) and not rp.endswith(b"\n")),
                      warn_threshold_kb=round(PROTOCOL_SIZE_WARN_BYTES / 1024.0, 1)),
        low_usage_scripts=[],
        review_budget=dict(tasks=bt, pass_rounds=vc["pass"], needs_fix_rounds=vc["needs_fix"],
                           unclear_rounds=vc["unclear"], unlock_count=ulk),
        auto_clear=dict(cleared=sum(acr.values()), by_reason=dict(acr),
                        deferred=sum("defer auto-clear" in l for l in inb),
                        idle_rotated=sum("rotated oversized idle scheduler" in l for l in inb)),
        soft_rules=dict(non_protected_total=len(np), retired_total=int(jev.get("retired_rules_count") or 0),
                        hits_30d=sum(int(r.get("hits_30d") or 0) for _, r in np),
                        retirement_candidates=len(jev.get("retirement_candidates") or ()),
                        high_friction_rules=hfr),
        warnings=[w for cond, w in (
            (pw, f"PROTOCOL.md {pb / 1024:.1f} KB（超 20 KB）"),
            (bool(hfr), f"高豁免软规则（{'、'.join(r['rule_id'] for r in hfr[:3])}）"),
            (vc["unclear"] >= 2, f"评审 {vc['unclear']} 次 unclear"),
            (acr["age"] > 0, f"{acr['age']} 次按 age 清脑"),
        ) if cond] + list((mem_health or {}).get("warnings") or ())[:3]
        + list(((vb_summary or {}).get("sedimentation") or {}).get("warnings") or ())[:3],
    )


def collect_digest(cfg, files, since_ts, now_ts, *, run=subprocess.run,
                   hwf_home=HWF_HOME, omp_root=None, worktrees_root=None, memory_root=None):
    omp = omp_root if omp_root is not None else Path.home() / ".omp/agent/sessions"
    wtd = worktrees_root if worktrees_root is not None else Path.home() / ".herdr/worktrees"
    mroot = (
        memory_root if memory_root is not None
        else Path(os.environ.get("AGENTS_MEMORY_ROOT") or Path.home() / ".agents/memory")
    )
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
                if ch.is_dir() and ch.name not in ("archive", "feishu-hub"):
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
    mhealth = _collect_memory_health(mroot, projs, tasks, since_ts, now_ts, run=run, hwf_home=hwf_home)
    return dict(
        window=dict(since=iso_local(since_ts), until=iso_local(now_ts), since_label=fmt_local(since_ts),
                    until_label=fmt_local(now_ts), hours=round((now_ts - since_ts) / 3600.0, 1)),
        hwf_home=str(hwf_home), jev_gates=jsum, verify_bases=vbsum, memory_health=mhealth,
        workflow_health=_collect_workflow_health(
            hwf_home, projs, inb, since_ts, jsum, mem_health=mhealth, vb_summary=vbsum,
        ), delivery=dict(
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


ANALYSIS_PROMPT_TEMPLATE = """你是研发交付体系的周期复盘架构师。请阅读当前目录下的 `digest-input.json`（周期：{since_label} 至 {until_label}），对「交付流程」「飞书桥（含秘书）」「收件箱（含主动接活）」「Jev关卡（`jev_gates`）」「通用验证基座与验证沉淀有效性（`verify_bases` / `verify_bases.sedimentation`）」「共用记忆库有效性（`memory_health`）」与「流程健康度（`workflow_health`）」做深度体检，输出结构化复盘报告，并在数据达标时给出可自动生效的 `gate_updates` 关卡演进指令。

核心治理原则：**松绑但不放纵，反对只针对问题叠补丁**（本周期每一条结论都必须对照这三条标尺）：
1. **主动做减法（松绑去摩擦）**：不能只盯着报错找补丁。必须同时检查本周期是否存在**过紧/误伤的硬锁或软规则**（例如 `workflow_health.soft_rules.high_friction_rules`、零命中待淘汰规则）、**长期 0 使用的脚本或条款**（如 `workflow_health.low_usage_scripts`）、**超 20 KB 的协议膨胀/重复长文**、**被塞进全局流程的单个业务仓规则**，以及**高频误触发的自动化机制**。凡是制造无谓摩擦或已过时的约束，优先提出「松绑 / 降级 / 删减 / 迁回业务仓」建议。
2. **死守硬底线（绝不放纵）**：松绑绝不等于放松真正保命的硬门槛。必须核查四道核心底线有无松动、绕过或漏检：① 常规/复杂需求验收清单本人确认（极简模式/`debug` 免开工前确认，保留交付后逐条对账验收）；② 角色独立（写代码 ≠ 审代码 ≠ 真机验收）；③ 真实单测与 `develop` 真机录屏证据；④ 安全与不可逆红线（以及用户已拍板保留的人工把关：默认对话模式等 `/go`、常规/复杂需求编码前验收卡确认、手动关单与手动合 `main`）。核心底线若出现漏检或脚本漏洞，直接修复漏洞本身。
3. **反打补丁审查（禁止叠床架屋）**：每次想建议「新增规则/新增校验/加硬锁」前，先自问能不能通过**修脚本 Bug、删提示词歧义、合并既有规则、或写回单个业务仓 `AGENTS.md`** 根治。能用修 Bug 或做减法解决的，绝不往上再叠一层全局规则；确需新增全局规则或硬锁（`category: "新增规则"`），必须在 `action` 中写清为何不能靠修 Bug/归业务仓解决、正常路径如何自动清零/放行、以及退场条件。
4. **记忆与验证沉淀有效性必审（拒绝「只写不用 / 只积不转」）**：
   - **记忆有效性（`memory_health`）**：逐项核对代码锚点失真（`broken_anchors_samples`）、结构错误（`structural_errors_samples`）、逼近/超过条目上限的项目（`near_limit_projects`）、距上次 `dream` 整理天数（`days_since_last_dream`）、30 天陈旧易变条目（`stale_30d_count`）、锚点覆盖率（`anchor_coverage_rate`）及本周期任务实际引用率（`memory_reference_rate`）。明确指出哪些失效/臃肿记忆应立即清理或跑 `memory-dream`，哪些反复踩坑的硬约束不应停留在文字记忆里而应升格进验证基座硬门禁。
   - **验证沉淀有效性（`verify_bases.sedimentation`）**：沿着「任务沉淀产出 → 自动生效规则/回归单测/主干核实自动归档（`auto_archived_total`）→ 经核实的缺失单测缺口（`test_gap_repos`）→ 门禁真实拦截/演进规则命中与沉睡/7 日热修逃逸」四级漏斗核查实效。重点查清自动化转化率、是否存在未校准门禁或全量测试超时降级盲区、以及生效规则是否长期 0 命中沉睡。**重要人机分工**：业务仓代码全由 Agent 编写，**严禁在建议里要求用户逐条核对代码级验证沉淀或人工判断单测细节**；若 `test_gap_repos` 存在真缺口，只需按仓库汇总成一句大白话业务影响提醒用户是否派 Agent 补测即可。

硬性工具预算（必须严格遵守，防止超时）：
- 整个会话**最多只允许调用 3 次只读查询**（总文件读取不超过 10 个片段），必须在 3 分钟内收口输出最终 JSON！
- 第 1 轮只读查询：只读当前目录 `digest-input.json` 与 `~/.agents/memory/team-up/MEMORY.md`（了解长期决策与人工把关红线）。禁止读取 `retrospect.py` 自身，禁止通读整个记忆库或状态大文件！
- 第 2～3 轮只读查询（按需）：只针对 `digest-input.json` 暴露的 Top 异常或疑似过紧/冗余条款，先搜索定位行号，再分片（每次 ≤120 行）抽查 `{hwf_home}/scripts/`、`{hwf_home}/PROTOCOL.md`、`{hwf_home}/protocol/` 或对应任务 `STATE.md` 关键段落，核实最新代码/规则是否仍有缺口或冗余。禁止从头到尾整本通读千行脚本！
- 第 3 轮只读查询结束后，**严禁再调用任何工具**，立即输出最终 JSON。

核查与去重铁律：
1. 对照 `dedup_context.recent_hwf_commits_in_window` 与 `previous_review_item_titles`：本周期已提交修复且未再复发的旧问题，不要重复列入；用户已拍板保留的三道人工把关不要建议取消。
2. 每条优化点必须有本周期真实数字、issue 编号、日志样本或具体代码行号/条款位置支撑；没有把握的猜测不写。必须逐项审视 `workflow_health`（协议体积、0 使用脚本、高豁免软规则、评审熔断/unclear、自动清脑分布），有实质冗余或误伤即列入 `"松绑减负"` 项；若本周期整体平稳且无冗余，`items` 允许为空数组 `[]`。
3. 精选最有价值的 0～7 条，按优先级 `P1`（硬底线漏洞 / 高频报错 / 明显卡死或误伤正常交付）→ `P2`（中等摩擦 / 过紧规则松绑 / 资源残留）→ `P3`（顺手减负或改进）排序，并为每条准确标注 `category`：
   - `"松绑减负"`：删冗余条款、下线 0 使用脚本/僵尸规则、调松误伤硬锁、把业务仓特例迁回业务仓 `AGENTS.md`；
   - `"修缺陷提效"`：直接修脚本 Bug、解析缺陷、超时、假告警（不靠堆新规矩盖 Bug）；
   - `"守底线加固"`：修补四道核心硬底线或安全红线的漏检/绕过缺口；
   - `"新增规则"`：仅在通过反打补丁审查后确需新增跨仓通用规则时使用。
4. 所有文字必须说通俗大白话（普通人一眼能懂，不堆砌黑话）：说清发生了什么、为什么卡/误伤或有风险、具体改哪个文件/哪条规则怎么改、改完有什么好处。
5. Jev 关卡受保护自动演进规则（写入顶层 `gate_updates`，由外层引擎核验单测后自动落盘至 `state/jev-gates.override.json` 运行态覆盖，不改脏只读代码区；数据不足时填 `[]`）：
   - **安全铁锁**：严禁淘汰任何 `protected: true` 的规则，严禁调松 `protected: true` 的授权/安全门槛！
   - **做减法与调松优先**：每次复盘必须先核查 `jev_gates.retirement_candidates` 与 `workflow_health.soft_rules.high_friction_rules`，能用 `retire_rule` 清理僵尸/高误伤软规则、或用 `tune_threshold` 调松误伤阈值时优先处理，不要只想着加规则。
   - `tune_threshold`：当 `jev_gates.window_by_gate` 擦边 `near_miss_counts`、`high_friction_rules` 高豁免误伤或 `proactive_marks_in_window`（`wrong` 误报 / `should` 漏报）有明确量化证据时微调（单步 0.02～0.08）：`{{"op": "tune_threshold", "target": "thresholds"|"gate4_semantic_lint"|"gate5_media_guard"|"gate5_note_guard", "rule_id": "<阈值名或rule_id>", "new_threshold": 0.84, "reason": "大白话数据理由"}}`。
   - `add_rule`：仅当**跨全部仓库通用的低级工程缺陷**在 `delivery.review_test_bounce_samples` 或本周期任务记录中重复出现 ≥2 次（`evidence_count >= 2`）、且 `jev_gates.rules_30d` 尚未覆盖、且不在 `recent_retired_rule_ids` 内时新增（每轮最多 2 条，阈值 0.78～0.88，英文判定词必须精准区分正反例）。**严禁把单个业务仓特有的框架/文案/业务规则塞进全局 `jev-gates.json`**（这类应作为 `items` 建议写回对应业务仓 `AGENTS.md`）：`{{"op": "add_rule", "target": "gate4_semantic_lint"|"gate5_media_guard"|"gate5_note_guard", "rule_id": "snake_case_id", "threshold": 0.82, "evidence_count": 2, "title_zh": "...", "fix_hint_zh": "gate4必填", "error_zh": "gate5必填(可用{{prob:.0%}}/{{file_name}})", "instructions_en": "...", "true_en": "...", "false_en": "...", "reason": "具体哪2次跨仓通用的评审/验收踩坑"}}`。
   - `retire_rule`：仅对 `protected: false` 规则，且满足以下任一客观标准时淘汰：(a) `jev_gates.retirement_candidates` 已列出（满 30 天、评估 ≥30 次且 0 命中）；(b) 30 天评估 ≥10 次且豁免占比 ≥50%；(c) 上线满 14 天且已被确定性脚本完全替代（填 `"superseded_by_script": "scripts/xxx.py"`）：`{{"op": "retire_rule", "target": "gate4_semantic_lint"|..., "rule_id": "...", "superseded_by_script": "", "reason": "大白话淘汰依据"}}`。
6. 严禁修改任何文件、严禁调用任务清单写入类工具；最终回复只输出一个合法 JSON 对象，不要包含任何额外解释文字。

JSON 结构要求：
{{
  "headline": "一两句话大白话总结本周期整体健康度、该守住的底线与该松绑的重点",
  "problem_plain": "遇到了什么问题（兼顾真实痛点与过紧/冗余摩擦，用日常大白话描述，供 HTML 报告开篇）",
  "solution_plain": "打算怎么解决（一句话说清「松绑什么、修什么、守什么」，供 HTML 报告开篇）",
  "why_plain": "为什么这样做（不松绑会继续造成什么卡顿/误伤，不守底线会有什么风险，供 HTML 报告开篇）",
  "balance_check": {{
    "keep_strict": "不放纵核查：本周期四道核心硬底线与人工把关有无松动、漏检或绕过（附具体数据或说明未见异常）",
    "loosen_or_prune": "可松绑/减法核查：本周期哪些规则、硬锁、脚本或全局条款过紧/误伤/零使用/越权污染，建议如何减负（若确无冗余，说明核查了哪些指标且保持清爽）",
    "patch_guard": "反打补丁自检：本轮建议是否优先采用修 Bug、删歧义、归口业务仓而非堆叠新规；如有新增规则，简述不可替代原因"
  }},
  "effectiveness_check": {{
    "memory": "记忆有效性核查：附锚点失真/条目膨胀/整理周期/任务引用率等真实数字，说明哪些记忆有效、哪些失效需清理或该升格成硬门禁",
    "sedimentation": "验证沉淀有效性核查：附沉淀产出、自动化转化率、积压归因（缺正则/沙盒拒/绑测败）与门禁真实拦截/热修逃逸数据，说明沉淀是否真起作用及卡点在哪"
  }},
  "items": [
    {{
      "priority": "P1",
      "area": "交付流程",
      "category": "松绑减负",
      "title": "15字以内的直白标题",
      "symptom_and_evidence": "具体现象 + 本周期数据/issue/日志证据",
      "root_cause": "一句话根因（指明脚本/规则具体位置）",
      "action": "具体可执行改法（改哪里、怎么改、预期效果；若为新增规则须附不可替代理由与放行/退场条件）",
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
            root_cause=_s(it.get("root_cause")) or "见证据", effort=pk(it, "effort", {"小", "中", "大"}, "小")))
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
    'return ls.join("\\n");};'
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
    auto_arch_n = int(vbs.get("auto_archived_total") or 0)
    pjson = _jd({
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
    tbls = (
        (f"优化点（{len(items)}｜{e(csum)}）", ban, ["P", "环节", "问题", "建议（含 L3 受控 MR 入口）", "拍板"], [
            [f"#{i}{tag(it['priority'])}", f"{tag(it['area'])} {e(it.get('category') or '修缺陷提效')}",
             f"<b>{e(it['title'])}</b> {e(it['symptom_and_evidence'])}",
             f"{e(it['action'])}<br><small><code>python3 ~/.hwf/scripts/self-improve.py propose --from-retrospect latest --item {i} --patch-file &lt;diff&gt; --push --create-mr</code></small>",
             btns(i)]
            for i, it in enumerate(items, 1)
        ] or [["—", "—", "平稳", "", ""]]), ("Jev 关卡本轮自动演进记录", "", ["状态", "动作", "变更", "原因"], [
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
            ["流程健康度体检", f"协议{wfp.get('kb',0)}KB·低用脚本：无 审{wfr.get('pass_rounds',0)}/"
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
    return render_page(
        "Herdr 周期复盘", body, subtitle=f"{period} · {fmt_local(generated_at)} · {ml}",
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
    # 已有在线 HTML 报告直链时，飞书只发极简 4 行摘要，避免长篇文字刷屏
    if report_url:
        stats = [f"优化点 {len(items)} 项"]
        if app:
            stats.append(f"Jev 自动演进 {len(app)} 项")
        if gap_bundles:
            stats.append(f"按仓补测提案 {len(gap_bundles)} 仓（{gap_total_n} 处）")
        if wfw:
            stats.append(f"提醒 {len(wfw)} 项")
        return "\n".join([
            f"**周期复盘（{win['since_label']} ~ {win['until_label']}）**",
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
    sha = f"（`{git.get('sha')}`）" if git.get("committed") else ""
    return "\n".join([
        f"**周期复盘（{win['since_label']} ~ {win['until_label']}）**", analysis["headline"], "",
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
        *([f"\n**流程健康度提醒：** {'；'.join(wfw)}"] if wfw else []),
        f"\n报告：{report_path}",
    ])


class Retrospect:
    effective_model_cfg = lambda self: {
        **self.cfg, **RC.resolve_service_role(
            "retrospect", overrides=self._ov, defaults=DEFAULTS, hwf_home=self.hwf_home)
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
                 hwf_home=HWF_HOME):
        fls = files or Files()
        st = fls.load_state()
        [st.setdefault(k, d) for k, d in (
            ("last_slot", ""), ("last_run_at", 0.0), ("attempts", {}),
            ("pending_notify", None), ("alerted_slots", []))]
        self.__dict__.update(
            raw_config=cfg, _ov=dict(cfg.get("retrospect") or {}), files=fls, run=run, now=now,
            hwf_home=Path(hwf_home), cfg={}, state=st,
            _last_model_cfg=None, _last_attempts=[],
            _thread=None, _lock=threading.Lock())
        self.cfg = self.effective_model_cfg()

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
            f"**⚠️ 周期复盘执行失败告警（{sid}）**",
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
            since = lr if 0 < lr < now and now - lr <= float(c["max_lookback_days"]) * 86400 else pts
            try:
                res = self.execute_review(since, now, slot_id=sid, notify=True)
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

    def execute_review(self, since_ts, now_ts, *, slot_id="", notify=True,
                       apply_gates=None, verify_gates_fn=None):
        f, c = self.files, self.cfg
        do_e = bool(c.get("auto_evolve_gates", True)) if apply_gates is None else apply_gates
        # 先自动演进与主干核查合成，让复盘分析模型与最终报告看到最新已消化的沉淀状态
        if do_e:
            def _sweep_verify_bases():
                ve = load_script("verify-evolve.py", module_name="hwf_verify_evolve")
                projs = self.raw_config.get("projects") if _isd(self.raw_config.get("projects")) else {}
                do_synth = bool(c.get("auto_synth_verify", True))
                for rstr in projs.values():
                    if rstr and Path(str(rstr)).is_dir():
                        _try(lambda rp=str(rstr): ve.evolve_repository(rp, state_root=f.dir))
                        if do_synth:
                            _try(lambda rp=str(rstr): ve.synthesize_pending_candidates(
                                rp, state_root=f.dir, hwf_home=self.hwf_home, max_items=24,
                            ))
            _try(_sweep_verify_bases)
        dg = collect_digest(self.raw_config, f, since_ts, now_ts, run=self.run, hwf_home=self.hwf_home)
        f.cwd.mkdir(parents=True, exist_ok=True)
        (f.cwd / "digest-input.json").write_text(json.dumps(dg, ensure_ascii=False, indent=2))
        pp = f.cwd / "prompt.txt"
        pp.write_text(ANALYSIS_PROMPT_TEMPLATE.format(
            since_label=dg["window"]["since_label"],
            until_label=dg["window"]["until_label"], hwf_home=self.hwf_home))
        an = parse_analysis_json(self.ask_model(pp))
        evo = (JG.apply_gate_updates(
            an["gate_updates"], dg["jev_gates"], hwf_home=self.hwf_home, state_dir=f.dir,
            now_ts=now_ts, verify_fn=verify_gates_fn,
            auto_git_sync=bool(notify and c.get("git_sync_gates", False)), git_runner=self.run,
        ) if do_e and an.get("gate_updates") else {
            "applied": [], "rejected": [], "verified": True, "git": {"committed": False}})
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
            self.state["pending_notify"] = dict(
                key=f"retro-{slot_id or st}", feishu_done=not bool(c.get("feishu_notify", True)),
                feishu_md=format_feishu_markdown(dg, an, f.latest_report, gate_evolution=evo, report_url=rurl),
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
        not p.get("feishu_done") and p.__setitem__(
            "feishu_done", self.send_feishu_private(p["feishu_md"], p["key"]))
        p.get("feishu_done") and self.state.__setitem__("pending_notify", None)

    def send_feishu_private(self, md, ikey):
        sec = self.files.read_json(self.files.feishu_state, {}).get("secretary") or {}
        if not (cid := str(sec.get("chat_id") or "")):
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


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for nm in ("collect", "run"):
        p = sub.add_parser(nm)
        p.add_argument("--days", type=float, default=3.5)
        nm == "run" and [p.add_argument(f, action="store_true")
                         for f in ("--no-notify", "--no-apply-gates", "--open")]
    sub.add_parser("tick")
    args, now = ap.parse_args(argv), time.time()
    cp = HWF_HOME / "gitlab-inbox.config.json"
    _req(cp.exists(), f"缺少配置 {cp}")
    sh, lc = read_json(cp, {}), read_json(HWF_HOME / "gitlab-inbox.local.json", {})
    sp, lpr = sh.get("projects") or [], lc.get("projects") or {}
    projs = ({**sp, **lpr} if _isd(sp)
             else {**{p: str(lpr.get(p) or "") for p in sp}, **{k: str(v) for k, v in lpr.items()}})
    cfg = {**sh, **{k: v for k, v in lc.items() if k != "projects"}, "projects": projs}
    retro = Retrospect(cfg)
    if args.cmd == "collect":
        dg = collect_digest(cfg, retro.files, now - float(args.days) * 86400.0, now)
        retro.files.cwd.mkdir(parents=True, exist_ok=True)
        (out := retro.files.cwd / "digest-input.json").write_text(json.dumps(dg, ensure_ascii=False, indent=2))
        print(_jd({"digest_path": str(out), "active_tasks": dg["delivery"]["active_tasks_count"]}))
    elif args.cmd == "run":
        res = retro.execute_review(
            now - float(args.days) * 86400.0, now,
            notify=not args.no_notify, apply_gates=not args.no_apply_gates)
        retro.files.save_state(retro.state)
        args.open and webbrowser.open(Path(res["report_path"]).as_uri())
        print(_jd({"report_path": res["report_path"], "item_count": len(res["analysis"]["items"])}))
    else:
        retro.tick()
    return 0


if __name__ == "__main__":
    sys.exit(main())
