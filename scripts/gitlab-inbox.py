#!/usr/bin/env python3
"""GitLab 收件箱：轮询 glab 待办与跟踪 issue 评论，路由至 Herdr 调度者并编排拆单与巡检。"""

from __future__ import annotations

import argparse, hashlib, json, os, re, subprocess, sys, tempfile, time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

if (_sd := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _sd)

import active_locks as AL, gitlab_projects as GP, herdr_runtime as HR
import jev_client as JC, jev_gates as JG, poll_backoff as PB, role_config as RC
from hwf_core.io import (
    BoundedListIndex, JSON_CACHE, append_event_log as _core_log, atomic_write_json,
    file_lock, iso_utc, load_script, locked_json, parse_iso_ts, read_json, read_json_dict, read_jsonl,
    reloadable_changes as _core_reloadable_changes, snapshot_mtimes,
)
from hwf_core.state_docs import (
    ISSUE_URL_RE, IndexRow, ROLE_LEDGER_INDEX, is_cancelled_status, is_no_user_todo, is_terminal_status,
    normalize_step_commits, normalize_wait_for_packages, parent_subtask_wait, read_state_top, step_child_key,
    strip_kind_tag, task_id_candidates,
)

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
CONFIG_PATH, LOCAL_CONFIG_PATH = HWF_HOME / "gitlab-inbox.config.json", HWF_HOME / "gitlab-inbox.local.json"
STATE_PATH, _HERE = HWF_HOME / "state" / "gitlab-inbox.json", Path(__file__).resolve().parent
START_SCHEDULER, CLEAN_TMP, TASK_RECORD = (
    _HERE / "start-scheduler.py", _HERE / "clean-tmp.py", _HERE / "task-record.py",
)
DEFAULT_MAX_IDLE_SCHEDULERS_PER_REPO, SCHEDULER_MAX_DISPATCHES = 0, 8
SUBTASK_DEAD_PANE_GRACE_S, SUBTASK_BOOT_IDLE_GRACE_S, SUBTASK_LEGACY_BOOT_GRACE_S = 60, 300, 600
SCHED_AUTO_RESUME_PROMPT, SCHED_AUTO_RESUME_MAX, SCHED_AUTO_RESUME_WINDOW_S = "继续", 2, 900
_BOOT_ERR_RE = re.compile(
    r"Verification Required|VALIDATION_REQUIRED|Eligibility check failed|Verify your account|"
    r"plan model not specified", re.I,
)
_SCHED_USER_ERR_RE = re.compile(
    r"local proxy failed|\b401\b|Unauthorized|token (?:has )?expired|"
    r"not logged in|please (?:re-?)?log ?in|/login|usage limit|quota|rate limit exceeded", re.I,
)
_SCHED_TRANSIENT_ERR_RE = re.compile(
    r"There was a network issue connecting to the server|Verification Required|VALIDATION_REQUIRED|"
    r"503 Service Unavailable|Reconnecting|waiting for network|Connection failed|error sending request|"
    r"stream disconnected|connection (?:reset|refused|closed)|"
    r"plan model not specified; you must specify a valid model|failed to construct executor:|"
    r"net/http: TLS handshake timeout", re.I,
)
_SCHED_TAIL_AFTER_ERR_RE = re.compile(
    r"^(?:Error ID:|Verify your account|https?://|[─━═\s-]+$|[>❯]\s*$|Tip:|\? for shortcuts|esc to cancel|"
    r"accept-edits|bypass-permissions|⚠?\s*(?:There was a network issue|Verification Required)\b)", re.I,
)
READY_TO_SHIP_LABEL, TODO_STAGE_LABEL = GP.READY_TO_SHIP_LABEL, GP.TODO_STAGE_LABEL
DEMAND_LABEL, SUBTASK_LABEL, MEMO_LABEL = GP.DEMAND_LABEL, GP.SUBTASK_LABEL, GP.MEMO_LABEL
STAGE_PREFIX, WAITING_LABEL = GP.STAGE_PREFIX, GP.WAITING_LABEL
CMD_TIMEOUT_S, TRACKED_ISSUE_BATCH_SIZE, CLEAN_TMP_INTERVAL_S = 30, 60, 86400
REOPEN_FAST_WINDOW_S, REOPEN_SLOW_POLL_INTERVAL_S, CLOSED_ORIGIN_RETENTION_S = 86400, 300, 14 * 86400
DEFAULT_AUTO_ANALYZE_ASSIGNED_DELAY_S = 180
AUTO_ANALYZE_MAX_PER_POLL, AUTO_ANALYZE_MAX_ATTEMPTS = 2, 2
PROACTIVE_MARKER = "<!-- hwf-proactive:auto"
MAX_IDLE_SCHEDULER_SESSION_BYTES = 30 * 1024 * 1024
QUIET, VERBOSE, CHAT, DELIVER, CHAT_TAG = "quiet", "verbose", "chat", "deliver", "【对话模式】"
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
MAX_POLL_BACKOFF_S, FAILURE_HEARTBEAT_EVERY = PB.MAX_POLL_BACKOFF_S, PB.FAILURE_HEARTBEAT_EVERY
compute_poll_backoff, PollFailureTracker = PB.compute_poll_backoff, PB.PollFailureTracker
task_in_delivery_mode, _canon, _proj_of = (
    GP.task_in_delivery_mode, GP.canon_issue_url, GP.extract_project_from_web_url,
)
NOTIFY_REMINDER = "\n[通知] 评论只用 task-record.py note；答复新提问发一次 --kind answer，免打扰禁无新留言播报。"
_GO_PRE = "免等待用户确认验收条件与整项代码评审，自动推进——按 ~/.hwf/PROTOCOL.md "
_GO_TAIL = "短路径领 dev/dev-fe/dev-be，留单测；develop 自动化验收后开 release-<根编号> MR"
_C = {
    "sched": "delivery-scheduler-",
    "proto": ("PROTOCOL.md", "protocol/", "skills/", "roles.yaml", "herdr/"),
    "feishu": frozenset({"_（来自飞书）_", "_（来自飞书秘书）_", "_（来自飞书撤回同步）_"}),
    "feishu_retract": "_（来自飞书撤回同步）_",
    "ncmd": {"/免打扰": QUIET, "/quiet": QUIET, "/详尽": VERBOSE, "/verbose": VERBOSE},
    "ntxt": {QUIET: ("免打扰", "只在需决定/答复/完成时通知"), VERBOSE: ("详尽", "每阶段都通知")},
    "min": frozenset({"极简", "极简模式", "minimal"}),
    "dbg": frozenset({"debug", "debug模式", "改bug", "修bug", "极简", "极简模式", "minimal"}),
    "stw": {"working": "正在干活", "idle": "空闲", "done": "空闲", "blocked": "卡在确认界面", "unknown": "状态不明"},
    "rcpt": (
        "已收到，已转交目标 issue", "已收到目标 issue", "开始跑交付流程", "已切到免打扰模式",
        "已切到详尽模式", "已清空调度者上下文", "这个 issue 已经在交付流程中了", "现在没有对应的交付",
        "已将消息转交父单调度者", "**收尾回执**",
    ),
    "go": {
        "debug": f"用户明确要求 debug 模式：{_GO_PRE}debug {_GO_TAIL}",
        "minimal": f"用户明确要求极简模式：{_GO_PRE}极简{_GO_TAIL}；超界升常规评审",
        "standard": "按 ~/.hwf/PROTOCOL.md 进入自由交付（既有约束内可自主只读深读分析与起草验收卡，局部简单单走极简短路径免等确认自动推进；命中升级边界再请 arch 裁决）",
    },
    "ghint": {
        "debug": "（debug 模式：免确认验收条件，保留单测，develop 自动化验收后开 release MR）",
        "minimal": "（极简模式：免确认验收条件，自动推进开发单测，develop 自动化验收后开 release MR）",
        "standard": "",
    },
    "skeys": (
        ("origins", {}), ("forwarded", []), ("launched_at", {}), ("launch_targets", {}),
        ("closed_origins", {}), ("closed_watched", {}),
        ("bad_params_notified", []), ("followed", {}), ("proactive_followed", []), ("watched_issues", {}),
        ("user_todo_watermark", None), ("user_assigned_since", ""), ("subtasks", {}),
        ("split_step_failures", {}), ("scheduler_sessions", {}), ("scheduler_recoveries", {}),
        ("untracked_applied", {}),
    ),
}
_RX = {
    "opt": re.compile(r"^(?P<cursor>[❯›▸➤>]\s*)?(?:(?P<num>\d{1,2})[.)]|[○●◯◉])\s+(?P<label>\S.*?)\s*$"),
    "chk": re.compile(r"^(?:[❯›▸➤>]\s*)?(?:\d{1,2}[.)]\s*)?(?:[☐☑☒]|\[[ xX✓✔]\])\s"),
    "rule": re.compile(r"^[─━═├┤╭╮╰╯┌┐└┘]"),
    "type": re.compile(r"type your own|type something|tell claude what to do|自己输入|其他.*输入", re.I),
    "kind": re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*"),
    "parent_line": re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:关联)?父单(?:\*\*)?\s*[：:]\s*(.+)$", re.M),
    "proj_ref": re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)(?!\d)"),
    "title_parent": re.compile(r"[（(]\s*关联\s+([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)\s*[）)]"),
    "standalone": re.compile(r"^(?:独立(?:开工|调度|拉起)?|单独(?:开工|调度|拉起)?|--standalone)$", re.I),
}
_EVENT_LOG_PATH, _FIND_SCHEDULER = None, None


class InboxError(RuntimeError):
    pass


class DuplicateSubtaskError(InboxError):
    pass


_isd, _isl, _isi, _rp = (
    lambda x: isinstance(x, dict)), (lambda x: isinstance(x, list)), (lambda x: isinstance(x, int)), os.path.realpath
_d = lambda x: x if _isd(x) else {}
_num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
_s = lambda d, k, fb="": str(d.get(k) or fb)
_sdir = lambda: Path(d) if (d := os.environ.get("HWF_STATE_DIR")) else STATE_PATH.parent
_norm = lambda t: " ".join(str(t or "").split())
_q = lambda s: quote(str(s), safe="")


def _parse_nonneg_int(val, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


_fmt_delay = GP.format_delay_zh
_ep = lambda w: f"projects/{_q(w['project_id']) if '/' in str(w['project_id']) else w['project_id']}/issues/{w['iid']}"
_ubase = lambda u, h, p: u.split("/-/issues/")[0] if "/-/issues/" in u else f"https://{h}/{p}"
_is_sc, _idle = (lambda a: _s(a, "name").startswith(_C["sched"])), (lambda a: _s(a, "agent_status") in ("idle", "done"))
_iso_q = lambda ts: quote(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(0.0, float(ts)))))
_str_list = lambda v: (
    [] if v is None else [
        s for x in (v.splitlines() if isinstance(v, str) else (v if isinstance(v, (list, tuple)) else [v]))
        if (s := str(x).strip())])
_def_tid = lambda o: (
    f"{p.replace('/', '-')}-{o['iid']}"
    if (p := _s(o, "project").strip().strip("/")) and o.get("iid") is not None else None)
_cget = lambda mp, cp: (
    v if _isd(v := mp.get(cp)) else next((v for k, v in mp.items() if _isd(v) and _canon(str(k)) == cp), None))
_trim = lambda d, lim: [d.pop(k, None) for k in list(d)[:-lim]]
_dlg_txt = lambda d: "\n".join(
    ([f"**{d['question']}**", ""] if d["question"] else []) + [
        x for i, o in enumerate(d["options"], 1) for x in (
            f"{i}. {o['label']}{'（要打字，只能到电脑上选）' if o['typing'] else ''}",
            *([f"   {o['detail']}"] if o["detail"] else []))
    ] + ["", "直接回复编号（如 `1`）会替你选上。"])
_mk_origin = lambda proj, pid, iid, repo, init, **ex: {
    "project": proj, "project_id": pid, "iid": iid, "repo": repo, "initiator": init,
    "last_note_id": 0, "model": "", "thinking": "", **ex}
_in_grace = lambda b, now: any(_num(t) and 0 <= now - float(t) < 120 for t in _d(b.state.get("launched_at")).values())
_reply = lambda b, w, body, *, save=False, ret=True: (save and save_state(b.state), b.comment(w, body), ret)[2]
_log_ret = lambda m, val=False: (log(m), val)[1]
_done = lambda b, td: b.api(f"todos/{td['id']}/mark_as_done", "POST")
_py = lambda b, sc, *a, **kw: b._exec([sys.executable, str(sc), *a], **kw)
_mode = lambda b, u: str(o.get("mode", DELIVER)) if (o := b.state["origins"].get(u)) is not None else CHAT
_drop_urls = lambda b, u, *bs: any([
    _isd(d := b.state.get(k)) and any([d.pop(x, None) is not None for x in list(d) if x == u or _canon(x) == _canon(u)])
    for k in bs
])
def _clear_fails(b, pu, idx=None, *, keep_stages=()):
    ks = ([f"{_canon(pu)}#{idx}"] if idx is not None
          else [k for k in b.state["split_step_failures"] if k.startswith(f"{_canon(pu)}#")])
    return any([
        b.state["split_step_failures"].pop(k, None) is not None
        for k in ks
        if not keep_stages or _d(b.state["split_step_failures"].get(k)).get("stage") not in keep_stages
    ])


def _launch_target_fields(meta) -> dict[str, str]:
    m, out = _d(meta), {}
    if pn := _s(m, "pane_id"):
        out["pane_id"] = pn
    if tg := _s(m, "target"):
        out["launch_target"] = tg
        if tg.startswith(_C["sched"]):
            out["scheduler"] = tg
        elif not out.get("pane_id"):
            out["pane_id"] = tg
    return out


def _subtask_prompt(
    po, plan, pp: Path, sp: dict, idx: int, ci: int, cu: str, *, step_project: str = "", main_branch: str = ""
) -> tuple[str, str]:
    pu, rm = _s(plan, "issue"), _s(plan, "release_mode", "shared")
    mb = main_branch or _s(sp, "main_branch") or _s(plan, "main_branch", "main")
    pi, p_proj = po["iid"], _s(po, "project")
    eff_proj = step_project or _s(sp, "project") or p_proj
    xrepo = bool(eff_proj and p_proj and eff_proj.lower() != p_proj.lower())
    ctk = _def_tid({"project": eff_proj, "iid": ci}) or str(ci)
    rl = (f"共用 release-{pi}，合回更新 {pp} 并 --kind step-done。"
          + ("单独进 develop 录屏。" if sp.get("deploy_develop", rm == "independent")
             else "免单独合 develop 录屏，由父单全链路真机录屏验收。")
          if (rm == "shared" and not xrepo) else
          f"分开上线（独立 release-{ci}），基于 origin/{mb} 开 MR；验收对账表、真机录屏与待合 MR 经 --kind delivery-done 留档在本子单后，由父单统一向用户汇总验收（不要求用户单独来子单查结果），完工后向父单回报。")
    xnote = (f"\n跨仓接力：目标仓库 {eff_proj}，前置上游已就绪，免重复走门槛 1，直接按父单已确认范围推进。"
             if xrepo else "")
    pt = (f"[子任务自动派单] {cu}（父单 {pu} #{pi} 子{idx}，已批：{plan.get('approved_by')}，免重复走门槛 1）\n"
          f"任务标识：{ctk}（登记 INDEX.md、STATE.md 与收尾时 --task 固定传此值）\n目标：{sp.get('title')}\n"
          f"可写：{', '.join(_str_list(sp.get('writable_files'))) or '按范围'}\n"
          f"验收条目：{'; '.join(_str_list(sp.get('acceptance'))) or '见父单'}\n角色经 member-start.py 领取。\n{rl}{xnote}")
    return ctk, pt
_watch_iss = lambda b, iss, u, pj, kd, ac, ek, st, **kw: b.register_watched_issue(
    url=u, project=pj, project_id=iss.get("project_id", ""), iid=iss["iid"],
    title=_s(iss, "title"), kind=kd, actor=ac, event_key=ek, status=st,
    linked_parents=GP.extract_prerequisite_urls(iss, host=b.host, project=pj, include_title=True), **kw)
_try = lambda fn, fb="": _guard(fn, "", fb, Exception)
append_event_log = lambda path, line: path is not None and _try(lambda: _core_log(path, " ".join(line.splitlines())), None)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
    print(line, flush=True)
    append_event_log(_EVENT_LOG_PATH, line)


def _guard(fn, err="", fb=None, exc=InboxError):
    try:
        return fn()
    except exc as e:
        err and log(f"{err}: {e}")
        return fb


def _try_api(b, path: str, default=None, *, method="GET", polling=False, env=None, err=""):
    fn = lambda: (b.poll_api(path, env=env) if (polling and method == "GET")
                  else b.api(path, method, env=env, polling=polling))
    return default if (r := _guard(fn, err, default)) is None else r


def _put_labels(b, base: str, *, add=(), remove=(), add_first=False):
    a, r = ([f"add_labels={quote(','.join(add))}"] if add else []), ([f"remove_labels={quote(','.join(remove))}"] if remove else [])
    return (ps := (a + r) if add_first else (r + a)) and b.api(f"{base}?{'&'.join(ps)}", "PUT")


def _poll_iids(b, proj: str, iids, query: str, *, batch=100) -> list[dict]:
    out, pid = [], _q(proj)
    for i in range(0, len(iids), batch):
        q = f"projects/{pid}/issues?{query}&per_page=100" + "".join(f"&iids[]={x}" for x in iids[i : i + batch])
        _isl(rows := b.poll_api(q)) and out.extend(r for r in rows if _isd(r))
    return out


def _group_bucket(bucket, *, skip=frozenset()):
    by_p = {}
    for ru, m in list(bucket.items()):
        if (cu := _canon(ru)) not in skip and _isd(m) and _isi(iid := m.get("iid")):
            (p := _s(m, "project") or _proj_of(cu)) and by_p.setdefault(p, {}).setdefault(iid, []).append(ru)
    return by_p


def _clear_reopen_meta(orig) -> bool:
    return _isd(orig) and any([orig.pop(k, None) is not None for k in ("reopened_at", "reopen_actor", "reopen_excerpt")])


def _pop_canon(mp: dict, cu: str):
    if (v := mp.pop(cu, None)) is not None:
        return v
    for k in list(mp):
        if _canon(str(k)) == cu:
            return mp.pop(k, None)
    return None


def _archive_origin(b, u: str, co: dict, *, key=None) -> None:
    archived = {k: v for k, v in co.items() if k not in ("reopened_at", "reopen_actor", "reopen_excerpt")}
    archived["closed_at"] = time.time()
    b.state["closed_origins"][key or u] = archived
    _drop_urls(b, u, "watched_issues", "subtasks", "closed_watched")
    _trim(b.state["closed_origins"], 200)


def _archive_watched(
    b, url: str, meta: dict | None, *, issue: dict | None = None, now: float | None = None, source: str = "watched",
) -> bool:
    """将 24 小时内关闭的非 origin 跟踪单收入重开缓冲池，供重开后自动恢复与推送提醒。"""
    cu = _canon(url)
    if not cu:
        return False
    st = b.state
    if _cget(st["origins"], cu) is not None or _cget(st["closed_origins"], cu) is not None:
        return False
    if cu in {_canon(k) for k in b._untracked_map()}:
        return False
    cur_now = float(time.time() if now is None else now)
    cat = parse_iso_ts(_d(issue).get("closed_at")) if _isd(issue) else None
    closed_at = float(cat) if cat is not None else cur_now
    if cur_now - closed_at >= REOPEN_FAST_WINDOW_S:
        return False
    m, iss = _d(meta), _d(issue)
    proj = _s(m, "project") or _proj_of(cu)
    iid = m.get("iid") if _isi(m.get("iid")) else iss.get("iid")
    if not (proj and _isi(iid)):
        return False
    pid = m.get("project_id") or iss.get("project_id") or _q(proj)
    cw = st.setdefault("closed_watched", {})
    prev = _d(cw.get(cu))
    cw[cu] = {
        "url": cu,
        "project": proj,
        "project_id": pid,
        "iid": int(iid),
        "title": _s(iss, "title") or _s(m, "title") or _s(prev, "title"),
        "kind": _s(m, "kind") or _s(prev, "kind") or ("mentioned_agent" if source == "followed" else "assigned_user"),
        "actor": _s(m, "actor") or _s(prev, "actor"),
        "status": _s(m, "status") or _s(prev, "status") or "standby",
        "source": source,
        "closed_at": closed_at,
    }
    _trim(cw, 200)
    return True


def _reopen_context(b, cu: str, issue: dict | None, meta: dict | None, *, now: float) -> dict:
    """提取重开事件的操作人、最新非系统评论（如验收不通过原因）及是否存在白名单用户的待处理新评论。"""
    iss, m = _d(issue), _d(meta)
    proj = _s(m, "project") or _proj_of(cu)
    iid = iss.get("iid") if _isi(iss.get("iid")) else m.get("iid")
    pid = iss.get("project_id") or m.get("project_id") or (_q(proj) if proj else "")
    title = _s(iss, "title") or _s(m, "title")
    prev_nid = int(m.get("last_note_id") or 0)
    closed_at = float(m.get("closed_at") or 0.0) if _num(m.get("closed_at")) else 0.0
    ep = f"projects/{_q(pid) if '/' in str(pid) else pid}/issues/{iid}" if (pid and _isi(iid)) else ""
    notes = _try_api(b, f"{ep}/notes?sort=desc&per_page=10", [], polling=True) if ep else []

    def _post_close(n: dict) -> bool:
        nid = n.get("id")
        if not _isi(nid):
            return False
        if prev_nid > 0:
            return nid > prev_nid
        if closed_at > 0:
            nts = parse_iso_ts(n.get("created_at"))
            return nts is not None and nts >= closed_at
        return False

    post_notes = [
        n for n in (notes if _isl(notes) else ())
        if _isd(n) and not n.get("system") and _post_close(n) and _s(_d(n.get("author")), "username") != b.me
    ]
    has_allowed_pending = any(
        _s(_d(n.get("author")), "username") in b.allowed
        and not b._fwd_idx.contains(b.state["forwarded"], int(n["id"]))
        and not b.is_addressed_to_others(_s(n, "body"))
        for n in post_notes
    )
    actor, note_url, excerpt, anchor = "", "", "", ""
    reopen_ts = parse_iso_ts(iss.get("updated_at")) or now
    if post_notes:
        top = post_notes[0]
        nid = int(top["id"])
        actor = _s(_d(top.get("author")), "username")
        note_url, excerpt, anchor = f"{cu}#note_{nid}", _s(top, "body"), f"note:{nid}"
        reopen_ts = parse_iso_ts(top.get("created_at")) or reopen_ts
    else:
        evs = _try_api(b, f"{ep}/resource_state_events?per_page=10", [], polling=True) if ep else []
        revs = [ev for ev in (evs if _isl(evs) else ()) if _isd(ev) and ev.get("state") == "reopened"]
        if revs:
            ev = max(revs, key=lambda e: (str(e.get("created_at") or ""), int(e.get("id") or 0)))
            actor = _s(_d(ev.get("user")), "username")
            reopen_ts = parse_iso_ts(ev.get("created_at")) or reopen_ts
            ev_id = ev.get("id")
            anchor = f"ev:{ev_id}" if _isi(ev_id) else f"ts:{int(reopen_ts)}"
        else:
            anchor = f"ts:{int(reopen_ts)}"
    return {
        "proj": proj, "pid": pid, "iid": iid, "title": title, "actor": actor,
        "note_url": note_url, "excerpt": excerpt, "anchor": anchor,
        "reopen_ts": float(reopen_ts), "has_allowed_pending": has_allowed_pending,
    }


def _register_reopened_watch(b, cu: str, ctx: dict, *, status: str, announce: bool = True) -> None:
    if not (ctx["proj"] and _isi(ctx["iid"])):
        return
    ek = f"reopened:{cu}:{ctx['anchor']}" if announce else ""
    b.register_watched_issue(
        url=cu, project=ctx["proj"], project_id=ctx["pid"], iid=ctx["iid"], title=ctx["title"],
        kind="reopened", actor=ctx["actor"], event_key=ek, status=status,
        note_url=ctx["note_url"], excerpt=ctx["excerpt"],
    )


def _restore_reopened(b, url: str, *, issue: dict | None = None, now: float | None = None, notify: bool = True) -> bool:
    st, cu = b.state, _canon(url)
    if not cu or _cget(st["origins"], cu) is not None:
        return False
    if not _isd(o := _pop_canon(st["closed_origins"], cu)):
        return False
    _drop_urls(b, cu, "closed_watched")
    cur_now = float(time.time() if now is None else now)
    ctx = _reopen_context(b, cu, issue, o, now=cur_now) if notify else None
    o.pop("closed_at", None)
    if ctx is not None:
        o["reopened_at"] = ctx["reopen_ts"]
        o["reopen_actor"] = ctx["actor"] if ctx["actor"] else o.pop("reopen_actor", None)
        if not o.get("reopen_actor"):
            o.pop("reopen_actor", None)
        if ctx["excerpt"]:
            o["reopen_excerpt"] = ctx["excerpt"][:200]
        else:
            o.pop("reopen_excerpt", None)
    st["origins"][cu] = o
    if ctx is not None and not ctx["has_allowed_pending"]:
        _register_reopened_watch(b, cu, ctx, status="active", announce=True)
    save_state(st)
    log(f"origin reopened: {cu}")
    return True


def _restore_reopened_watched(
    b, url: str, *, issue: dict | None = None, now: float | None = None, meta: dict | None = None,
) -> bool:
    st, cu = b.state, _canon(url)
    if not cu or _cget(st["origins"], cu) is not None:
        _drop_urls(b, cu, "closed_watched")
        return False
    cw_meta = _pop_canon(st["closed_watched"], cu)
    src_meta = cw_meta if _isd(cw_meta) else (meta if _isd(meta) else None)
    if src_meta is None:
        return False
    if cu in {_canon(k) for k in b._untracked_map()}:
        save_state(st)
        return False
    cur_now = float(time.time() if now is None else now)
    ctx = _reopen_context(b, cu, issue, src_meta, now=cur_now)
    if _isd(fe := _cget(st["followed"], cu)):
        fe.pop("closed_notified", None)
        fe.pop("closed_since", None)
    source = _s(src_meta, "source", "watched")
    if source == "followed" and _cget(st["followed"], cu) is None and ctx["proj"] and _isi(ctx["iid"]):
        b.follow(cu, ctx["proj"], ctx["iid"])
    # standby 单不会被 poll_followed 处理评论，一律推送重开提醒；followed 单若有白名单用户待处理评论则静默挂回 active。
    announce = True if source != "followed" else (not ctx["has_allowed_pending"])
    w_status = "active" if (source == "followed" and ctx["has_allowed_pending"]) else "standby"
    _register_reopened_watch(b, cu, ctx, status=w_status, announce=announce)
    save_state(st)
    log(f"watched reopened: {cu}")
    return True


def _sess_size(ag) -> tuple[str, int]:
    so = _d(ag.get("agent_session"))
    sk, sv = _s(so, "kind"), _s(so, "value")
    sf = sv if (sv and (sk == "path" or (not sk and Path(sv).is_absolute()))) else (
        str(d[1]) if (
            _s(ag, "agent").lower() in ("omp", "codex", "droid", "pi") and ag.get("cwd") and ag.get("created_ms")
            and (d := HR.discover_session(ag, use_lsof=False)) and d[1] and Path(d[1]).is_absolute()
        ) else "")
    return (sf, _try(lambda: Path(sf).stat().st_size, -1)) if sf else ("", 0)


def _unreg_split(parent_url: str) -> bool:
    reg, cp = _sdir() / "split-plans.json", _canon(parent_url)
    if not reg.is_file():
        return False
    with locked_json(reg, lock_path=reg.with_suffix(".lock")) as data:
        return bool([data.pop(k, None) for k in [k for k in data if _canon(str(k)) == cp]])


def _hc_get(b, pane: str):
    r = b._exec(["hc", "get", "--json", pane])
    ok = r.returncode == 0 and (r.stdout or "").strip()
    return _try(lambda: HR.parse_hc_get_payload(r.stdout), None) if ok else None


def _hc_list(b, *, detailed=True, agents_only=False):
    r = b._exec(["hc", "ls", "--json"])
    raw = r.stdout if (r.returncode == 0 and (r.stdout or "").strip()) else ""
    if (items := _try(lambda: HR.parse_hc_list_payload(raw), None) if raw else None) is None:
        return None
    out = [(det if (detailed and (pid := _s(it, "pane_id")) and (det := _hc_get(b, pid))) else it)
           for it in items if it.get("state") != "finished"]
    return [t for t in out if HR.is_agent_terminal(t)] if agents_only else out


def _tail_panes(b, agents_only=False):
    if b._snap is None:
        return b._hc_list_agents(detailed=True) if agents_only else _hc_list(b, detailed=True)
    if "panes" not in b._snap:
        if (ps := _hc_list(b, detailed=True)) is None:
            return None
        b._snap["panes"], b._snap["agents"] = ps, [t for t in ps if HR.is_agent_terminal(t)]
    return b._snap["agents" if agents_only else "panes"]


def _touch_sess(b, pane: str, *, inc=False, reset=False, needs_act=False, clear_task=False, **fields):
    ss, now = b.state.setdefault("scheduler_sessions", {}), float(b.now())
    cur = _d(ss.get(pane))
    if reset:
        e = {**cur, "started_at": now, "turns": 0, "last_activity_at": now, "needs_real_activity": bool(needs_act)}
        clear_task and [e.pop(k, None) for k in ("task", "repo", "url", "kind", "closed_notified")]
    else:
        e = cur or {"started_at": now, "turns": 0, "last_activity_at": now}
        inc and e.update(turns=int(e.get("turns") or 0) + 1, last_activity_at=now, needs_real_activity=False)
    e.update((k, v) for k, v in fields.items() if v)
    ss[pane] = e
    return e


def _blocking(b, name: str, pane: str, *, agents=None, task="", ps_output=None):
    ps_rd = None if ps_output is not None else (
        lambda: _try(lambda: r.stdout if (r := b._exec(["ps", "-axo", "pid,command"])).returncode == 0 else ""))
    return AL.blocking_reason(
        name, pane, agents=agents, task=task, now=float(b.now()), ps_output=ps_output,
        ps_reader=ps_rd, state_root=_sdir(), screen_reader=lambda p: _try(lambda: b.read_screen(p, lines=24)))


def _reset_sched(b, pane: str, label: str, *, clear_task=False, needs_act=False, msg="", **tkw):
    if (res := _py(b, HWF_HOME / "scripts/reset-session.py", pane)).returncode != 0:
        return _log_ret(f"{label} failed ({pane}): {res.stderr.strip()}", None)
    _touch_sess(b, pane, reset=True, clear_task=clear_task, needs_act=needs_act, **tkw)
    save_state(b.state)
    msg and b.prompt(pane, msg, count_turn=False)
    return res.stdout


def _ensure_delivery_labels(b, url: str, where, *, repo="", labels=None, keep_waiting=True) -> None:
    base = _ep(where)
    cur = labels if labels is not None else (where["labels"] if where.get("labels") is not None else b.labels_seen.get(url))
    if cur is None:
        det = _try_api(b, base, err=f"labels {url}")
        if not _isd(det) or det.get("state") == "closed" or not isinstance(det.get("labels"), list):
            return
        cur = det["labels"]
    if where.get("state") == "closed":
        return
    tids = task_id_candidates(url)
    tid = next((t for t in tids if repo and (Path(repo) / ".hwf/tmp" / t / "STATE.md").exists()),
               _def_tid(where) or (tids[0] if tids else None))
    fb = (GP.infer_delivery_stage_from_task(repo, tid) if repo and tid else None) or TODO_STAGE_LABEL
    add, rm, nxt = GP.plan_stage_label_update(
        cur, fb, ensure_type=True, remove_memo=True, keep_existing_stage=True, keep_waiting_stage=keep_waiting)
    if (add or rm) and not _guard(lambda: (_put_labels(b, base, add=add, remove=rm), True)[1], f"labels {url}", False):
        return
    b.labels_seen[url] = list(nxt)


def _resume_stage(b, url: str, where) -> str:
    lbs = where["labels"] if where.get("labels") is not None else b.labels_seen.get(url)
    if lbs is not None and WAITING_LABEL not in lbs:
        return ""
    base = _ep(where)
    def _go():
        cur = lbs if lbs is not None else _d(b.api(base)).get("labels", [])
        if WAITING_LABEL not in cur or (st := previous_stage(b.api(f"{base}/resource_label_events?per_page=100") or [])) is None:
            return ""
        _put_labels(b, base, add=[st], remove=[WAITING_LABEL], add_first=True)
        b.labels_seen[url] = [x for x in cur if x != WAITING_LABEL] + [st]
        return f"\n[标签] 已改回「{st}」；仍需要用户处理，改回「{WAITING_LABEL}」。"
    return _guard(_go, f"resume {url}", "")


def _task_has_user_todo(repo: str, url: str, where) -> bool:
    if not repo:
        return False
    tids = [*task_id_candidates(url), *([t] if (t := _def_tid(where)) else [])]
    for tid in dict.fromkeys(tids):
        p = Path(repo) / ".hwf/tmp" / tid / "STATE.md"
        if p.is_file():
            top = read_state_top(_try(lambda fp=p: fp.read_text(encoding="utf-8"), ""))
            val = str(top.get("待用户事项") or "").strip()
            return bool(val and not is_no_user_todo(val))
    return False


# 自然语言开工统一收口到带完整上下文的主模型/调度者判断，不再由无上下文单点 Jev 擅自切换交付模式。
def _detect_natural_go(b, clean: str, where, before_id: int, recent_notes):
    return None


def _handle_choice(b, url: str, orig: dict, user: str, num: int) -> bool:
    _, pane = b.owner(orig["repo"], url)
    if not pane or b.agent_state(pane) != "blocked":
        orig.pop("blocked_dialog", None)
        return _reply(b, orig, f"@{user} 调度者已经不在选择界面，未按键。", save=True)
    dlg, known = parse_dialog(b.read_screen(pane)), orig.get("blocked_dialog") or {}
    if dlg is None or dlg["fingerprint"] != known.get("fingerprint"):
        orig["blocked_notified"] = True
        orig.pop("blocked_dialog", None) if dlg is None else orig.__setitem__("blocked_dialog", dlg)
        msg = "界面变了，请到电脑处理。" if dlg is None else f"题目已经换了，未按键：\n\n{_dlg_txt(dlg)}"
        return _reply(b, orig, f"@{user} {msg}", save=True)
    if not 1 <= num <= len(opts := dlg["options"]):
        return _reply(b, orig, f"@{user} 没有第 {num} 项（1..{len(opts)}）。")
    if (opt := opts[num - 1])["typing"]:
        return _reply(b, orig, f"@{user} 「{opt['label']}」要打字回答，请到电脑选。")
    st = num - 1 - dlg["cursor"]
    res = b._exec(["hc", "keys", "--json", pane, *(["down"] * st if st > 0 else ["up"] * -st), "enter"])
    if res.returncode != 0:
        return _reply(b, orig, f"@{user} 按键失败（{res.stderr.strip()[:80]}）。")
    b.sleep(3)
    same = b.agent_state(pane) == "blocked" and _d(parse_dialog(b.read_screen(pane))).get("fingerprint") == dlg["fingerprint"]
    if same:
        return _reply(b, orig, f"@{user} 已按第 {num} 项，界面未变，可能没生效。")
    orig.pop("blocked_dialog", None)
    return _reply(b, orig, f"@{user} 已替你选了第 {num} 项：{opt['label']}。", save=True)


def _status_reply(b, url: str, repo: str, where) -> str:
    try:
        iss = b.api(_ep(where))
        if (st := iss.get("state")) not in ("closed", "opened"):
            raise InboxError(f"state err {url}")
        lbs = [lb for lb in iss.get("labels", []) if lb.startswith("状态:")]
        prog = "已关闭（不代表已验收）" if st == "closed" else ("打开中；" + ("、".join(lbs) or "无状态标签"))
        area = re.search(r"<!-- hwf:start.*?<!-- hwf:end -->", iss.get("description") or "", re.S)
        fl = re.findall(r"^\*\*(现在|下一步|等你处理)\*\*：(.+?)\s*$", area[0], re.M) if area else []
        txt = f"目标 issue {url}：{prog}。" + (("\n" + "\n".join(f"- {n}：{v}" for n, v in fl) + "\n") if fl else "")
        info = b.owner_info(repo, url)
        if info["task"] is None:
            return txt + "会话状态：无调度者记录。"
        if (pn := info["live_pane"]) is None:
            return txt + f"会话状态：调度者 `{info['scheduler']}` 已退出。"
        ast = b.agent_state(pn)
        bg = _blocking(b, _s(info, "scheduler"), pn, task=_s(info, "task")) if ast in ("idle", "done") else None
        sw = (
            parent_subtask_wait(
                url,
                repo=repo,
                task=_s(info, "task"),
                project=str(where.get("project") or _proj_of(url)),
                iid=where.get("iid") if type(where.get("iid")) is int else None,
                host=str(getattr(b, "host", "") or ""),
                inbox=b.state,
                state_dir=_sdir(),
            )
            if not bg and ast in ("idle", "done") and not is_terminal_status(info.get("status"))
            else None
        )
        word = (
            AL.describe_background_work(bg) if bg
            else sw["summary"] if sw and sw.get("waiting") and sw.get("summary")
            else _C["stw"].get(ast, ast)
        )
        return txt + f"会话状态：调度者 `{info['scheduler']}` {word}{'（忙他单）' if info['pane'] is None else ''}。"
    except InboxError as exc:
        return _log_ret(f"status {url}: {exc}", f"目标 issue {url} 查询失败，请重试。")


def _start_origin(b, todo, *, body_mention: bool) -> None:
    st, iss, url = b.state, todo["target"], _canon(todo["target_url"])
    if url in st["origins"] or iss.get("state") != "opened":
        return _done(b, todo)
    if body_mention and b.is_addressed_to_others(_s(iss, "description")):
        log(f"skip body mention addressed to others: {url}")
        return _done(b, todo)
    if not body_mention and not b.dynamic_projects and b.label not in iss.get("labels", []):
        return
    if not (repo := b.resolve_issue_repo(url, proj := todo["project"]["path_with_namespace"])):
        return log(f"skip start {url}: no repo {proj}")
    actor = todo["author"]["username"]
    init = actor if actor in b.allowed else (sorted(b.allowed)[0] if b.allowed else "pengjh")
    model, thinking, err = b.scheduler_params(iss.get("description", ""))
    if err:
        if url not in st["bad_params_notified"]:
            st["bad_params_notified"].append(url)
            _reply(b, iss, f"@{init} {err}改好 `/model`、`/thinking` 后再试。", save=True)
        return
    notes = b.api(f"{_ep(iss)}/notes?sort=desc&per_page=1")
    st["origins"][url] = _mk_origin(
        proj, iss["project_id"], iss["iid"], repo, init,
        mode=CHAT, model=model, thinking=thinking, last_note_id=notes[0]["id"] if notes else 0)
    why = f"@{actor} 正文@机器人" if body_mention else f"@{actor} 指派"
    task = f"{CHAT_TAG}{url}（{why}，@{init}；只读，自主只读分析、按边界按需升级 arch）"
    try:
        ok = b.launch(repo, task, url, url)
    except InboxError:
        st["origins"].pop(url, None)
        raise
    if body_mention or b.dynamic_projects:
        _watch_iss(b, iss, url, proj, "mentioned_agent" if body_mention else "assigned_agent",
                   actor, f"todo:{todo['id']}", "active")
    else:
        b.promote_watched_active(url)
    save_state(st)
    _done(b, todo)
    ok and log(f"launched {url}")


def _stale_fol(b, url: str, iss, now: float) -> bool:
    if not _isd(e := b.state["followed"].get(url)):
        return False
    if iss.get("state") != "closed":
        e.pop("closed_since", None)
        e.pop("closed_notified", None)
        return False
    ts = parse_iso_ts(iss.get("closed_at") or iss.get("updated_at"))
    return (now - (float(e.setdefault("closed_since", now)) if ts is None else ts)) >= 7 * 86400


def _linked_parent_urls(issue: dict, *, host: str = "") -> list[str]:
    """提取 issue 正文显式「(关联)父单：...」或标题「（关联 group/proj#N）」指向的规范父单 URL。"""
    out, seen = [], set()
    def _add(raw: str) -> None:
        if (cu := _canon(raw)) and cu not in seen:
            seen.add(cu)
            out.append(cu)
    for m in _RX["parent_line"].finditer(_s(issue, "description")):
        rhs = m[1]
        if um := ISSUE_URL_RE.search(rhs):
            _add(um.group(0))
        elif host and (pm := _RX["proj_ref"].search(rhs)):
            _add(f"https://{host}/{pm[1]}/-/issues/{pm[2]}")
    if host:
        for tm in _RX["title_parent"].finditer(_s(issue, "title")):
            _add(f"https://{host}/{tm[1]}/-/issues/{tm[2]}")
    return out


def _active_delivery_parent(b, url: str, issue: dict, *, actor: str = "") -> tuple[str, dict] | None:
    """识别机器人自建或标记「子任务」且归属当前在途交付父单的关联单，防止重复弹 standby 或拉起双调度。"""
    cu, st = _canon(url), b.state
    if not cu or _cget(st["origins"], cu) is not None or _cget(st["subtasks"], cu) is not None:
        return None
    lbs = {str(x).strip() for x in (issue.get("labels") or ()) if str(x).strip()}
    iss_author = _s(_d(issue.get("author")), "username").strip() or actor
    if not ((bool(b.me) and iss_author == b.me) or SUBTASK_LABEL in lbs):
        return None
    for pu in _linked_parent_urls(issue, host=b.host):
        if pu == cu or not _isd(po := _cget(st["origins"], pu)):
            continue
        if str(po.get("mode", DELIVER)) == DELIVER or bool(po.get("repo") and task_in_delivery_mode(po["repo"], _def_tid(po))):
            return pu, po
    return None


def _watch_standby(
    b, skip_u, iss, url, proj, kind, actor, ekey, *, note_url="", excerpt="", skip_ex=False, assigned_ts=None,
) -> bool:
    w = b.state["watched_issues"]
    lbs = {str(x).strip() for x in (iss.get("labels") or ()) if str(x).strip()}
    # 本机机器人新建并指派给白名单本人的正式议题应正常登记 standby 提醒（跳过「备忘」轻单、编排「子任务」
    # 以及归属当前在途交付父单的跨仓联动单）；机器人自己发评论 @本人 仍保持跳过，避免和正常回执/提问重复弹卡。
    self_blocked = actor == b.me and (
        kind != "assigned_user"
        or bool(lbs & {MEMO_LABEL, SUBTASK_LABEL})
        or _active_delivery_parent(b, url, iss, actor=actor) is not None
    )
    if (not url or url in skip_u or self_blocked or not _isi(iss.get("iid")) or not b.is_project_allowed(proj)
            or (url in w if skip_ex else _d(w.get(url)).get("status") == "active")):
        return False
    auto_eligible = (
        kind == "assigned_user"
        and not bool(lbs & {MEMO_LABEL, SUBTASK_LABEL})
        and _active_delivery_parent(b, url, iss, actor=actor) is None
    )
    now = float(b.now())
    prev = _d(w.get(_canon(url)))
    # 同一张仍在等待自动分析的指派单若再次被登记，保留更早的计时起点，避免倒计时被反复重置。
    since_ts = (
        min(float(prev["standby_since_ts"]), now)
        if (auto_eligible and prev.get("status") == "standby" and prev.get("kind") == "assigned_user"
            and _num(prev.get("standby_since_ts")) and not prev.get("auto_analyze_done"))
        else (now if auto_eligible else None)
    )
    eff_ats = (min(float(assigned_ts), now) if _num(assigned_ts) else since_ts) if auto_eligible else None
    _watch_iss(
        b, iss, url, proj, kind, actor, ekey, "standby",
        note_url=note_url, excerpt=excerpt,
        standby_since_ts=since_ts, assigned_ts=eff_ats,
        auto_analyze_delay_s=(b.auto_analyze_delay_s() if auto_eligible else None),
    )
    return True


def _record_step_fail(b, po, plan, pp: Path, sp, idx: int, stg: str, err: str) -> bool:
    pu, pr, pi = _s(plan, "issue"), _s(plan, "repo") or _s(po, "repo"), po["iid"]
    key, now, br = f"{_canon(pu)}#{idx}", float(b.now()), _norm(err or "unknown error")[:300]
    pv = _d(b.state["split_step_failures"].get(key))
    same = pv.get("stage") == stg
    cnt = int(pv.get("count") or 0) + 1 if same else 1
    fat, eat = (float(pv.get("first_at") or now), pv.get("escalated_at")) if same else (now, None)
    e = b.state["split_step_failures"][key] = {
        "parent_url": _canon(pu), "parent_iid": pi, "step_index": idx, "child_iid": sp.get("child"),
        "stage": stg, "count": cnt, "error": br, "first_at": fat, "last_at": now, "escalated_at": eat}
    if cnt < (1 if stg == "duplicate" else 2) or eat or not (pr and pu):
        return False
    cid = sp.get("child")
    why = ("命中已有同标题子单，已阻止重复建单" if stg == "duplicate"
           else f"启动子单 #{cid} 后连续 {cnt} 次未建档开工（已自动重试并熔断）" if stg == "boot"
           else f"连续 {cnt} 次{'创建子单' if stg == 'create' else f'拉起子单 #{cid} 独立调度者'}失败")
    msg = (f"[子任务编排阻塞] 父单 #{pi} 第 {idx} 号子单「{_s(sp, 'title', f'子任务 {idx}')}」{why}：\n"
           f"- 失败阶段：{stg}\n- 错误：{br}\n- 进度：{pp}")
    if _guard(lambda: b.deliver(pr, pu, msg, DELIVER), f"escalate #{pi}#{idx}") is None:
        return False
    e["escalated_at"] = now
    return True


class Inbox:
    def __init__(self, config, state: dict, run=subprocess.run, *, jev=None):
        self.host, self.allowed = str(config["host"]), set(config["allowed_users"])
        self.ignored_actors = {u for x in (config.get("ignored_actors") or ()) if (u := str(x).strip().lower())}
        self.label, self.projects = str(config.get("label", "herdr-auto")), dict(config.get("projects") or {})
        self.dynamic_projects = bool(config["dynamic_projects"]) if "dynamic_projects" in config else not self.projects
        self.state, self.run, self.sleep, self.now = state, run, time.sleep, time.time
        self.me, self.me_id, self._snap, self._last_launch, self._last_child_meta = "", None, None, {}, {}
        self._deferred_notes: set[int] | None = None
        for k, v in _C["skeys"]:
            state.setdefault(k, dict(v) if isinstance(v, dict) else (list(v) if isinstance(v, list) else v))
        for a, lo, df in (
            ("max_active_subtasks", 1, 2), ("max_idle_schedulers_per_repo", 0, DEFAULT_MAX_IDLE_SCHEDULERS_PER_REPO),
            ("scheduler_max_turns", 1, 12), ("scheduler_max_dispatches", 1, SCHEDULER_MAX_DISPATCHES),
            ("scheduler_max_age_s", 60, 14400),
        ):
            setattr(self, a, max(lo, int(config.get(a, df))))
        self.labels_seen, self.project_cache = {}, GP.ProjectActivityCache()
        self._platform_ready_projects: set[str] = set()
        self._local_config_path = Path(config.get("local_config_path") or LOCAL_CONFIG_PATH)
        self._local_config_explicit = "local_config_path" in config
        self.auto_analyze_assigned_delay_s = _parse_nonneg_int(
            config.get("auto_analyze_assigned_delay_seconds"), DEFAULT_AUTO_ANALYZE_ASSIGNED_DELAY_S,
        )
        self.repo_resolver = GP.RepoResolver(
            self.host, self.projects, code_root=Path(config.get("code_root") or (Path.home() / "code")),
            hwf_home=HWF_HOME, local_config_path=self._local_config_path,
            run=run, log_fn=log)
        self.auto_clone = bool(config.get("auto_clone", self.dynamic_projects))
        self._user_token_spec, self._user_token_loaded, self._user_token_value = config.get("user_token"), False, ""
        self.jev = jev if jev is not None else JC.JevClient(config.get("typesafe") if "typesafe" in config else None)
        self._fwd_idx = BoundedListIndex(state["forwarded"], 1000)
        self._pro_idx = BoundedListIndex(state["proactive_followed"], 500)
        self._pro_obs_sig = None

    is_ignored_actor = lambda self, a: (
        _isd(a) and (bool(a.get("bot")) or _s(a, "username").strip().lower() in self.ignored_actors))
    is_project_allowed = lambda self, p: (
        bool(p) and (self.project_cache.is_active(p, self.api) if self.dynamic_projects else p in self.projects))
    poll_api = lambda self, path, *, env=None: self.api(path, env=env, polling=True)
    owner = lambda self, repo, url: (lambda i: (i["task"], i["pane"]))(self.owner_info(repo, url))
    _hc_list_agents = lambda self, *, detailed=True: _hc_list(self, detailed=detailed, agents_only=True)

    def agent_state(self, pane: str) -> str:
        info = _hc_get(self, pane) or {}
        if HR.is_agy_approve_plan_status(info):
            return HR.resolve_effective_status(info, screen_text=self.read_screen(pane))
        return _s(info, "agent_status", "unknown")

    _as_str_list = staticmethod(_str_list)

    def _busy_scheduler_names(self, ags, fs) -> set[str]:
        busy = {r.scheduler for rp in self._repos(ags) for r in fs.active_rows(rp) if r.scheduler}
        for u, o in self.state["origins"].items():
            if o.get("repo") and not (o.get("is_subtask") and _s(o, "release_mode").lower() == "shared"):
                info = _d(_try(lambda u=u, rp=o["repo"]: fs.owner_of(u, rp, ags), None))
                if (s := _s(info, "scheduler")) and not is_cancelled_status(info.get("status")):
                    busy.add(s)
        return busy

    @staticmethod
    def _active_claimed_panes(fs, now: float) -> set[str]:
        cp = fn() if callable(fn := getattr(fs, "claims_path", None)) else getattr(fs, "CLAIMS_PATH", None)
        ttl = float(getattr(fs, "CLAIM_TTL_S", 600))
        return {str(p) for p, at in (read_json_dict(Path(cp)) if cp else {}).items() if _num(at) and now - float(at) < ttl}
    comment = lambda self, w, b: self.api(f"{_ep(w)}/notes", "POST", payload={"body": b})
    is_command = lambda self, b, cmds: len(w := self.words(b)) == 1 and w[0].lower() in cmds
    is_addressed_to_others = lambda self, body: GP.is_addressed_to_others(body, self.me)
    is_from_feishu = staticmethod(lambda b: (lns := b.rstrip().rsplit("\n", 1))[-1].strip() in _C["feishu"])
    is_feishu_retraction = staticmethod(lambda b: (lns := b.rstrip().rsplit("\n", 1))[-1].strip() == _C["feishu_retract"])
    ensure_type_label = lambda self, u, o, lbs: (
        o.get("mode", DELIVER) != CHAT
        and _ensure_delivery_labels(self, u, o, repo=_s(o, "repo"), labels=list(lbs or ())))
    protocol_rev = lambda self: (
        r.stdout.strip() if (r := self._exec([
            "git", "-C", str(HWF_HOME), "log", "-1", "--format=%H", "--", *_C["proto"]])).returncode == 0 else "")
    _gitlab_commit_in_branch = lambda self, pid, c, br: (
        _isd(r := _try_api(self, f"projects/{pid}/repository/merge_base?refs[]={quote(c)}&refs[]={quote(br)}"))
        and _s(r, "id").startswith(c))
    _repos = lambda self, ag=(): (
        set(self.projects.values())
        | {str(o["repo"]) for o in self.state["origins"].values() if o.get("repo")}
        | {str(a["cwd"]) for a in ag if _s(a, "name").startswith(_C["sched"]) and a.get("cwd")})
    _exec = lambda self, argv, *, cwd=None, timeout=CMD_TIMEOUT_S, env=None: self.run(
        list(argv), capture_output=True, text=True, timeout=timeout, cwd=cwd, check=False,
        **({"env": dict(env)} if env is not None else {}))

    def api(self, path: str, method="GET", *, env=None, payload=None, polling=False):
        argv = ["glab", "api", "--hostname", self.host, "-X", method, path]
        kw = dict(method=method, run=self.run, timeout=CMD_TIMEOUT_S, env=env, sleep_fn=self.sleep, log_fn=log)
        if payload is not None:
            with tempfile.TemporaryDirectory(prefix="hwf-inbox-api-") as tmp:
                (bf := Path(tmp) / "p.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                res = GP.run_glab_api([*argv, "--input", str(bf), "-H", "Content-Type: application/json"], **kw)
        else:
            res = GP.run_glab_api(argv, polling=polling, **kw)
        if res.returncode != 0:
            raise InboxError(f"glab api {method} {path} failed: {(res.stderr or res.stdout).strip()}")
        return json.loads(res.stdout) if res.stdout.strip() else None

    def _user_token(self) -> str:
        if not self._user_token_loaded:
            self._user_token_loaded = True
            self._user_token_value = (
                str(self._user_token_spec).strip() if self._user_token_spec is not None else (
                    GP.read_keychain_token(GP.default_user_token_spec(HWF_HOME))
                    if self.dynamic_projects and self.run is subprocess.run else ""))
        return self._user_token_value

    def ensure_repo(self, project: str, *, clone=True) -> str:
        if not self.dynamic_projects:
            return self.projects.get(project, "")
        if (repo := self.projects.get(project, "")) and Path(repo).exists():
            return repo
        found = self.repo_resolver.find_existing(project) or (
            self.repo_resolver.ensure(project) if (clone and not repo and self.auto_clone) else "")
        found and self.projects.__setitem__(project, found)
        return found

    def _repo_exists(self, repo: str) -> bool:
        return bool(repo) and (not self.dynamic_projects or Path(repo).exists())

    def _session_repos_for(self, cu: str) -> list[str]:
        out, seen = [], set()
        for meta in sorted(
            (m for m in _d(self.state.get("scheduler_sessions")).values() if _isd(m) and _canon(_s(m, "url")) == cu),
            key=lambda m: float(m.get("last_activity_at") or 0.0), reverse=True,
        ):
            srp = _s(meta, "repo")
            if self._repo_exists(srp) and (k := _rp(srp)) not in seen:
                seen.add(k)
                out.append(srp)
        return out

    def _bound_issue_repo(self, url: str) -> str:
        """若 issue 已绑定 origin 或有存活调度会话记录，返回其当前可用的本地仓库目录。"""
        cu = _canon(url)
        if not cu:
            return ""
        orig = _cget(self.state["origins"], cu)
        if _isd(orig) and self._repo_exists(rp := _s(orig, "repo")):
            return rp
        for srp in self._session_repos_for(cu):
            if _try(lambda r=srp: bool(self.owner(r, cu)[1]), False):
                if _isd(orig) and _s(orig, "repo") != srp:
                    orig["repo"] = srp
                return srp
        return ""

    def resolve_issue_repo(self, url: str, project: str = "", *, clone: bool = True) -> str:
        """优先复用已绑定 origin 或存活会话的本地目录，避免切换配置路径后同单分裂出双调度。"""
        if bound := self._bound_issue_repo(url):
            return bound
        cu = _canon(url)
        orig = _cget(self.state["origins"], cu) if cu else None
        proj = project or (_s(orig, "project") if _isd(orig) else "") or _proj_of(cu)
        rp = self.ensure_repo(proj, clone=clone) if proj else ""
        if rp and _isd(orig) and _s(orig, "repo") != rp:
            orig["repo"] = rp
        return rp

    def _alt_live_owner(self, repo: str, url: str, cs: set[str], exp, sfn) -> tuple[str, str, str] | None:
        """当前目录无在线调度者时，回查同 issue 在其他克隆目录中的存活调度者，防止跨目录重拉。"""
        cu, cur_rp = _canon(url), _rp(repo) if repo else ""
        cands, seen = [], ({cur_rp} if cur_rp else set())
        def _add(p: str) -> None:
            if self._repo_exists(p) and (k := _rp(p)) not in seen:
                seen.add(k)
                cands.append(p)
        if _isd(orig := _cget(self.state["origins"], cu)):
            _add(_s(orig, "repo"))
        for srp in self._session_repos_for(cu):
            _add(srp)
        ags = _try(lambda: self._hc_list_agents(detailed=False), None)
        for a in (ags or ()):
            if _is_sc(a):
                _add(_s(a, "cwd"))
        fs = find_scheduler_module()
        for alt in cands:
            info = _try(
                lambda r=alt: fs.owner_of(url, r, ags) if (self.run is subprocess.run and ags is not None) else self.owner_info(r, url),
                None,
            )
            if not _isd(info):
                continue
            tk, pn = info.get("task"), info.get("pane")
            if not pn:
                continue
            if tk and cs and not (tk in cs or (exp and callable(sfn) and sfn(tk, exp))):
                continue
            return alt, str(tk or ""), str(pn)
        return None

    def auto_analyze_delay_s(self) -> int:
        """返回指派给本人的新单自动拉起只读调度者的等待秒数，支持修改 gitlab-inbox.local.json 免重启热生效。"""
        if self.run is subprocess.run or self._local_config_explicit:
            raw = JSON_CACHE.get(self._local_config_path, default={}, copy=False)
            if _isd(raw) and "auto_analyze_assigned_delay_seconds" in raw:
                return _parse_nonneg_int(
                    raw.get("auto_analyze_assigned_delay_seconds"), self.auto_analyze_assigned_delay_s,
                )
        return self.auto_analyze_assigned_delay_s

    def register_watched_issue(self, *, url: str, project: str, project_id, iid: int, title: str, kind: str,
                               actor: str, event_key: str, status: str, note_url="", excerpt="",
                               linked_parents=(), parent_url="", standby_since_ts=None, assigned_ts=None,
                               auto_analyze_delay_s=None) -> None:
        cu, w = _canon(url), self.state["watched_issues"]
        lps = list(dict.fromkeys(_canon(x) for x in (linked_parents or ()) if _canon(x)))
        entry = {"url": cu, "project": project, "project_id": project_id, "iid": iid, "title": title, "kind": kind,
                 "actor": actor, "event_key": event_key, "status": status, "note_url": note_url,
                 "excerpt": excerpt[:200], "updated_at": iso_utc()}
        if lps:
            entry["linked_parents"] = lps
        if pc := _canon(parent_url):
            entry["parent_url"] = pc
        if _num(standby_since_ts):
            entry["standby_since_ts"] = float(standby_since_ts)
        if _num(assigned_ts):
            entry["assigned_ts"] = float(assigned_ts)
        if isinstance(auto_analyze_delay_s, int) and not isinstance(auto_analyze_delay_s, bool) and auto_analyze_delay_s >= 0:
            entry["auto_analyze_delay_s"] = auto_analyze_delay_s
        w[cu] = entry
        _trim(w, 200)

    def promote_watched_active(self, url: str) -> bool:
        if (it := _d(self.state["watched_issues"].get(_canon(url)))).get("status") == "standby":
            return it.update(status="active", updated_at=iso_utc()) or True
        return False

    def owner_info(self, repo: str, url: str) -> dict:
        if self.run is subprocess.run and (hit := _try(
            lambda: find_scheduler_module().owner_of(url, repo, ag)
            if (ag := self._hc_list_agents(detailed=False)) is not None else None, None,
        )) is not None:
            return hit
        if (res := _py(self, HWF_HOME / "scripts/find-scheduler.py", repo, "--owner-of", url)).returncode != 0:
            raise InboxError(f"find-scheduler exited {res.returncode}: {res.stderr.strip()}")
        try:
            return json.loads(res.stdout)
        except ValueError as exc:
            raise InboxError(f"find-scheduler invalid json: {exc}") from exc

    def read_screen(self, pane: str, lines=0) -> str:
        r = self._exec(["hc", "read", "--json", "--lines", str(lines), pane])
        return HR.extract_read_text(r.stdout or "") if r.returncode == 0 else ""

    def _count_scheduler_dispatches_since(self, name: str, since_ts: float, *, task="") -> int:
        if not name or not (lg := _sdir() / "role-ledger.jsonl").is_file():
            return 0
        find_scheduler_module().sync_role_ledger(lg)
        tag = f"#{m[1]}" if (task and (m := re.search(r"-(\d+)$", task))) else ""
        return sum(
            1 for it in ROLE_LEDGER_INDEX.by_scheduler(lg, name)
            if (not task or not (et := _s(it, "task")) or task in et or (tag and _s(it, "issue") == tag))
            and (ts := (it["_ts_epoch"] if it.get("_ts_epoch") is not None
                        else parse_iso_ts(it.get("at") or it.get("ts")))) is not None and ts >= since_ts)

    def _scheduler_has_active_members(self, name: str, pane: str, agents, *, task="", ps_output=None) -> bool:
        if _blocking(self, name, pane, agents=agents, task=task, ps_output=ps_output):
            return True
        reg = _d(JSON_CACHE.get(_sdir() / "members.json", default={}, copy=False))
        return any((pid := _s(a, "pane_id")) and pid != pane and _s(a, "agent_status") in ("working", "blocked")
                   and _s(_d(reg.get(pid)), "scheduler") == name for a in agents)

    def reap_idle_schedulers(self) -> list[str]:
        st, now = self.state, float(self.now())
        if _in_grace(self, now) or (panes := _tail_panes(self)) is None:
            return []
        ags, fs, subs = [t for t in panes if HR.is_agent_terminal(t)], find_scheduler_module(), _d(st.get("subtasks"))
        tab_c = Counter(str(p["tab_id"]) for p in panes if p.get("tab_id"))
        ch_c = Counter(str(p["parent"]) for p in panes if p.get("parent"))
        busy, cl = self._busy_scheduler_names(ags, fs), self._active_claimed_panes(fs, now)
        sub_t = ({x for b in ("origins", "closed_origins") for u, o in _d(st.get(b)).items()
                  if _d(o).get("is_subtask") for x in (_def_tid(o), fs.task_id_for(str(u))) if x}
                 | {t for cu in subs if (t := fs.task_id_for(str(cu)))}
                 | {f"{p.replace('/', '-')}-{m['child_iid']}" for cu, m in subs.items()
                    if _d(m).get("child_iid") is not None
                    and (p := _s(m, "project") or _proj_of(cu) or _proj_of(_s(m, "parent_url")))})
        lfn = getattr(fs, "latest_rows", None) or getattr(fs, "read_index", None)
        rset = {str(a["cwd"]) for a in ags if _is_sc(a) and a.get("cwd")} if lfn else ()
        lmap = {(_rp(rp), r.scheduler): r for rp in rset for r in lfn(rp) if r.scheduler}
        sub_l, by_r = [], {}
        for a in ags:
            nm, pn, rc = _s(a, "name"), _s(a, "pane_id"), _rp(str(a["cwd"])) if a.get("cwd") else ""
            lr = lmap.get((rc, nm)) if rc else None
            if (not _is_sc(a) or not pn or not _idle(a) or pn in cl or nm in busy or ch_c[pn] > 0
                    or ((tid := _s(a, "tab_id")) and tab_c[tid] > 1)
                    or (lr and lr.open) or self._scheduler_has_active_members(nm, pn, ags)):
                continue
            (sub_l if (lt := str(lr.task) if lr else "") and lt in sub_t else by_r.setdefault(rc, [])).append((a, lt))
        ss, keep, closed = _d(st.get("scheduler_sessions")), self.max_idle_schedulers_per_repo, []
        sk = lambda it: (float(_d(ss.get(_s(it[0], "pane_id"))).get("last_activity_at") or 0.0), _s(it[0], "pane_id"))
        plan = sub_l + [it for xs in by_r.values() if len(xs) > keep
                        for it in (sorted(xs, key=sk)[:-keep] if keep else sorted(xs, key=sk))]
        for a, _ in plan:
            nm, pn = str(a["name"]), str(a["pane_id"])
            if (r := self._exec(["hc", "kill", "--json", pn])).returncode == 0:
                self._exec(["hc", "rm", "--json", pn])
                ss.pop(pn, None)
                self._snap and [self._snap.__setitem__(k, [x for x in self._snap[k] if _s(x, "pane_id") != pn])
                                for k in ("panes", "agents") if k in self._snap]
                closed.append(nm)
            else:
                log(f"close {nm}: {(r.stderr or r.stdout).strip()[:80]}")
        closed and save_state(st)
        return closed

    def rotate_oversized_idle_schedulers(self) -> list[str]:
        if not (ags := _tail_panes(self, agents_only=True)):
            return []
        now, ss, cands = float(self.now()), _d(self.state.get("scheduler_sessions")), []
        for a in (x for x in ags if _is_sc(x) and x.get("pane_id")):
            nm, pn, ast = str(a["name"]), str(a["pane_id"]), _s(a, "agent_status")
            if ast == "working":
                e = _touch_sess(self, pn, name=nm)
                (not e.get("needs_real_activity") and not int(e.get("turns") or 0)) and e.__setitem__("turns", 1)
            elif _idle(a):
                sf, sz = _sess_size(a)
                if sf:
                    sz > MAX_IDLE_SCHEDULER_SESSION_BYTES and cands.append((a, f"{sz / (1 << 20):.1f}MB"))
                else:
                    m = _d(ss.get(pn))
                    t, sa = int(m.get("turns") or 0), float(m.get("started_at") or now)
                    d = self._count_scheduler_dispatches_since(nm, sa)
                    (not m.get("needs_real_activity") and (t > 0 or d > 0)) and cands.append((a, f"t={t},d={d}"))
        busy, cl = (self._busy_scheduler_names(ags, fs := find_scheduler_module()),
                    self._active_claimed_panes(fs, now)) if cands else ((), ())
        return [nm for a, _ in cands if (pn := str(a["pane_id"])) not in cl and (nm := str(a["name"])) not in busy
                and not self._scheduler_has_active_members(nm, pn, ags)
                and _reset_sched(self, pn, f"rotate {nm}", clear_task=True) is not None]

    @staticmethod
    def _scheduler_tail_error(screen: str) -> tuple[str, str, str]:
        """仅检测终端屏尾的有效错误块（忽略滚屏上方历史旧报错），返回 (kind, reason, digest)。"""
        raw = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()]
        if not raw:
            return "", "", ""
        tail = raw[-12:]
        for idx in range(len(tail) - 1, -1, -1):
            line = tail[idx]
            after = tail[idx + 1 :]
            if not all(_SCHED_TAIL_AFTER_ERR_RE.match(a) for a in after):
                continue
            is_verify = bool(re.search(r"Verification Required|VALIDATION_REQUIRED", line, re.I))
            if not is_verify and _SCHED_USER_ERR_RE.search(line):
                digest = hashlib.sha256("\n".join(tail[max(0, idx - 1) : idx + 3]).encode("utf-8")).hexdigest()[:16]
                return "user", f"终端报登录/代理/额度异常（{line[:100]}）", digest
            if _SCHED_TRANSIENT_ERR_RE.search(line):
                digest = hashlib.sha256("\n".join(tail[max(0, idx - 1) : idx + 3]).encode("utf-8")).hexdigest()[:16]
                reason = (
                    "屏幕报「Verification Required」（账号风控验证中断）"
                    if is_verify else f"终端报网络/连接中断（{line[:100]}）"
                )
                return "transient", reason, digest
        return "", "", ""

    def auto_clear_long_schedulers(self) -> list[str]:
        st, ss = self.state, _d(self.state.get("scheduler_sessions"))
        if not ss or not (ags := _tail_panes(self, agents_only=True)):
            return []
        now, fs = float(self.now()), find_scheduler_module()
        by_p = {str(a["pane_id"]): a for a in ags if a.get("pane_id")}
        u_rt = {(_rp(str(o["repo"])), t): str(u) for u, o in st["origins"].items()
                if _isd(o) and o.get("repo") and (t := _def_tid(o))}
        act = {str(r.scheduler): (rp, str(rt), u_rt.get((_rp(rp), str(rt)), ""))
               for rp in self._repos() for r in fs.active_rows(rp)
               if getattr(r, "scheduler", "") and (rt := getattr(r, "task", ""))}
        clr, dirty = [], False
        for pn, meta in list(ss.items()):
            if not (_isd(meta) and (a := by_p.get(pn)) and _is_sc(a)):
                continue
            rp, tk, nm = _s(meta, "repo"), _s(meta, "task"), _s(a, "name")
            if nm in act:
                ar, at, au = act[nm]
                if rp != ar or tk != at or (au and _s(meta, "url") != au):
                    meta.update(repo=ar, task=at, **({"url": au} if au else {}))
                    (not au and tk != at) and meta.pop("url", None)
                    dirty = True
                rp, tk = ar, at
            if not _idle(a):
                continue
            ts, dp = int(meta.get("turns") or 0), self._count_scheduler_dispatches_since(nm, float(meta.get("started_at") or now), task=tk)
            if meta.get("needs_real_activity"):
                if dp <= 0:
                    continue
                meta["needs_real_activity"], dirty = False, True
            sz = _sess_size(a)[1]
            why = (f"turns={ts}" if ts >= self.scheduler_max_turns
                   else f"dispatches={dp}" if dp >= self.scheduler_max_dispatches
                   else f"size={sz / (1 << 20):.1f}MB" if sz > MAX_IDLE_SCHEDULER_SESSION_BYTES else "")
            if (not (why and rp and tk) or not (sfp := Path(rp) / ".hwf/tmp" / tk / "STATE.md").is_file()
                    or self._scheduler_has_active_members(nm, pn, ags, task=tk)):
                continue
            _py(self, TASK_RECORD, "state-compact", "--repo", rp, "--task", tk)
            msg = f"[GitLab 收件箱] 自动清脑续跑（{why}）。任务 {tk}：读 ~/.hwf/PROTOCOL.md 与 {sfp} 继续。"
            _reset_sched(self, pn, f"clear {nm}", needs_act=True, msg=msg,
                         task=tk, repo=rp, url=_s(meta, "url"), name=nm) is not None and clr.append(nm)
        dirty and not clr and save_state(st)
        return clr

    def recover_errored_schedulers(self) -> list[str]:
        """自动续跑因瞬时网络/风控报错中断的在途调度者（15 分钟最多 2 次且屏尾不变即熔断），失败则登记升级告警并通知父单。"""
        ags = _tail_panes(self, agents_only=True)
        if not ags:
            return []
        st, now, fs = self.state, float(self.now()), find_scheduler_module()
        recs = st.setdefault("scheduler_recoveries", {})
        by_p = {str(a["pane_id"]): a for a in ags if a.get("pane_id")}
        dirty, resumed = False, []
        for stale_p in [k for k in recs if k not in by_p]:
            recs.pop(stale_p, None)
            dirty = True
        u_rt = {(_rp(str(o["repo"])), t): str(u) for u, o in st["origins"].items()
                if _isd(o) and o.get("repo") and (t := _def_tid(o))}
        act = {str(r.scheduler): (rp, str(rt), u_rt.get((_rp(rp), str(rt)), ""))
               for rp in self._repos() for r in fs.active_rows(rp)
               if getattr(r, "scheduler", "") and (rt := getattr(r, "task", ""))}
        ss = _d(st.get("scheduler_sessions"))
        lt_by_p, lt_by_n = {}, {}
        for lk, lrec in _d(st.get("launch_targets")).items():
            if not _isd(lrec):
                continue
            lu = _canon(lk) if str(lk).startswith("http") else ""
            ltk = "" if lu else str(lk)
            if lpn := _s(lrec, "pane_id"):
                lt_by_p[lpn] = (ltk, lu)
            if lnm := _s(lrec, "scheduler"):
                lt_by_n[lnm] = (ltk, lu)
        for pn, a in by_p.items():
            if not _is_sc(a):
                continue
            nm, ast = _s(a, "name"), _s(a, "agent_status")
            meta = _d(ss.get(pn))
            rp, tk, url = act.get(nm) or (_s(meta, "repo"), _s(meta, "task"), _s(meta, "url"))
            if not (tk or url):
                ltk, lu = lt_by_p.get(pn) or lt_by_n.get(nm) or ("", "")
                if ltk or lu:
                    rp, tk, url = rp or _s(a, "cwd"), ltk, lu
            if not (tk or url):
                if pn in recs:
                    recs.pop(pn, None)
                    dirty = True
                continue
            if ast == "working":
                if pn in recs:
                    recs.pop(pn, None)
                    dirty = True
                continue
            if ast == "blocked":
                continue
            if ast != "error" and self._scheduler_has_active_members(nm, pn, ags, task=tk):
                continue
            scr = _try(lambda p=pn: self.read_screen(p, lines=25), "")
            err_kind, err_reason, digest = self._scheduler_tail_error(scr)
            if ast == "error" and not err_kind:
                err_kind = "transient"
                err_reason = "调度者进入 error 状态停住"
                digest = hashlib.sha256((scr[-1000:] or f"error:{pn}").encode("utf-8")).hexdigest()[:16]
            if not err_kind:
                if pn in recs:
                    recs.pop(pn, None)
                    dirty = True
                continue
            rec = dict(_d(recs.get(pn)))
            recent = [float(t) for t in (rec.get("auto_resumes") or ())
                      if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 <= now - float(t) < SCHED_AUTO_RESUME_WINDOW_S]
            escalate_reason = ""
            if err_kind == "user":
                escalate_reason = err_reason
            elif rec.get("last_resume_digest") == digest:
                escalate_reason = f"{err_reason}；已自动发「{SCHED_AUTO_RESUME_PROMPT}」但终端仍停在原处"
            elif len(recent) >= SCHED_AUTO_RESUME_MAX:
                mins = max(int(SCHED_AUTO_RESUME_WINDOW_S // 60), 1)
                escalate_reason = f"{err_reason}；{mins} 分钟内已自动续跑 {SCHED_AUTO_RESUME_MAX} 次仍反复中断"
            if escalate_reason:
                if rec.get("escalated_digest") != digest:
                    rec.update(
                        auto_resumes=recent, escalated_at=now, escalated_digest=digest,
                        reason=escalate_reason, task=tk, url=url, name=nm,
                    )
                    recs[pn] = rec
                    dirty = True
                    log(f"scheduler {nm} ({pn}, task={tk or '-'}) recovery escalated: {escalate_reason}")
                    co = _cget(st["origins"], url) if url else None
                    if _isd(co) and co.get("is_subtask") and (pu := _canon(_s(co, "parent_url"))):
                        po = _cget(st["origins"], pu)
                        if _isd(po) and (prepo := _s(po, "repo")):
                            cref = f"{_s(co, 'project')}#{co.get('iid')}" if co.get("iid") is not None else url
                            msg = (f"[子单调度者异常中断] 子单 {cref}（{nm} / {pn}）报错中断且自动续跑未恢复："
                                   f"{escalate_reason}。请核查或提醒用户排查。")
                            _guard(lambda r=prepo, u=pu, m=msg: self.deliver(r, u, m, DELIVER),
                                   f"escalate-parent {cref}")
                continue
            try:
                HR.send_text(pn, SCHED_AUTO_RESUME_PROMPT, timeout=CMD_TIMEOUT_S, runner=self.run, sleep_fn=self.sleep)
                send_err = ""
            except HR.HerdrRuntimeError as exc:
                send_err = str(exc)
            if not send_err:
                rec.update(
                    auto_resumes=[*recent, now], last_resume_digest=digest, last_resume_at=now,
                    reason=err_reason, task=tk, url=url, name=nm,
                )
                rec.pop("escalated_at", None)
                rec.pop("escalated_digest", None)
                recs[pn] = rec
                dirty = True
                resumed.append(nm)
                log(f"auto-resumed scheduler {nm} ({pn}, task={tk or '-'}) "
                    f"attempt {len(recent) + 1}/{SCHED_AUTO_RESUME_MAX} reason={err_reason}")
            else:
                sfail = f"{err_reason}；自动发「{SCHED_AUTO_RESUME_PROMPT}」失败：{send_err.strip()[:120]}"
                if rec.get("escalated_digest") != digest:
                    rec.update(
                        auto_resumes=recent, escalated_at=now, escalated_digest=digest,
                        reason=sfail, task=tk, url=url, name=nm,
                    )
                    recs[pn] = rec
                    dirty = True
                    log(f"scheduler {nm} ({pn}, task={tk or '-'}) auto-resume send failed: {sfail}")
        dirty and save_state(st)
        return resumed

    def _launch_target_for(self, key: str, url=None) -> dict[str, str]:
        st = self.state
        lt_map = _d(st.get("launch_targets"))
        if _isd(rec := lt_map.get(key)):
            if out := {k: v for k in ("pane_id", "scheduler", "launch_target") if (v := _s(rec, k))}:
                return out
        if url:
            cu = _canon(url)
            if cu and _isd(rec := _cget(lt_map, cu)):
                if out := {k: v for k in ("pane_id", "scheduler", "launch_target") if (v := _s(rec, k))}:
                    return out
            if _isd(orig := _cget(_d(st.get("origins")), cu)):
                out = {
                    **({"pane_id": lp} if (lp := _s(orig, "launch_pane")) else {}),
                    **({"launch_target": lt} if (lt := _s(orig, "launch_target")) else {}),
                }
                if out:
                    return out
            if _isd(sub := _cget(_d(st.get("subtasks")), cu)):
                if out := {k: v for k in ("pane_id", "scheduler", "launch_target") if (v := _s(sub, k))}:
                    return out
        return {}

    def _term_owns_issue_launch(self, term: dict, repo: str, url, iid: str) -> bool:
        """判断上次拉起的存活调度窗格是否仍归属当前 issue，排除已退出、跨仓或改接他单的窗格。"""
        if not _isd(term) or term.get("state") == "finished":
            return False
        pid, nm, lbl = _s(term, "pane_id"), _s(term, "name"), _d(term.get("labels"))
        if iid and (liid := _s(lbl, "hwf.issue")) and liid != iid:
            return False
        if repo and (lrp := _s(lbl, "hwf.repo") or _s(term, "cwd")) and _rp(lrp) != _rp(repo):
            return False
        cu = _canon(url) if url else ""
        if pid and cu:
            smeta = _d(_d(self.state.get("scheduler_sessions")).get(pid))
            if (su := _canon(_s(smeta, "url"))) and su != cu:
                return False
        if repo and nm:
            fs = find_scheduler_module()
            if rows := _try(lambda: fs.latest_rows(repo), ()):
                exp = (fn(cu) if cu and callable(fn := getattr(fs, "task_id_for", None)) else None) or ""
                cs = (set(task_id_candidates(cu)) if cu else set()) | ({str(exp)} if exp else set())
                sfn = getattr(fs, "is_same_issue_task", None)
                def _same(rt: str) -> bool:
                    return (
                        (bool(cs) and rt in cs)
                        or bool(exp and callable(sfn) and sfn(rt, exp))
                        or (bool(iid) and bool(re.search(rf"(?:^|-){re.escape(iid)}$", rt)))
                    )
                mine = [r for r in rows if r.scheduler == nm]
                if any(r.open and not _same(r.task) for r in mine):
                    return False
                if any((not r.open) and _same(r.task) for r in mine) and not any(r.open and _same(r.task) for r in mine):
                    return False
        return True

    def _find_live_launch_owner(self, key: str, repo: str, url=None) -> tuple[str, dict | None]:
        """核对上次拉起的目标（或同仓同 issue 挂标调度者）当前是否仍存活且归属本单。

        返回 ("live", term) / ("dead", None) / ("unknown", None)。
        """
        tgt = self._launch_target_for(key, url)
        lp_id, lp_nm, lp_tg = _s(tgt, "pane_id"), _s(tgt, "scheduler"), _s(tgt, "launch_target")
        if not (lp_id or lp_nm or lp_tg):
            return "unknown", None
        if (live := _hc_list(self, detailed=False, agents_only=False)) is None:
            return "unknown", None
        iid = ""
        if (m := ISSUE_URL_RE.search(url or "")) or (m := ISSUE_URL_RE.search(key or "")):
            iid = m.group("iid")
        elif m := re.search(r"-(\d+)$", key or ""):
            iid = m.group(1)
        matched = next((
            t for t in live
            if (lp_id and _s(t, "pane_id") == lp_id)
            or (lp_nm and _s(t, "name") == lp_nm)
            or (lp_tg and lp_tg in (_s(t, "pane_id"), _s(t, "name")))
        ), None)
        if matched is not None and self._term_owns_issue_launch(matched, repo, url, iid):
            return "live", matched
        if iid:
            trp = _rp(repo) if repo else ""
            for t in live:
                if not _is_sc(t):
                    continue
                det = t
                if not _d(t.get("labels")) and (pid := _s(t, "pane_id")):
                    r = self._exec(["hc", "get", "--json", pid])
                    if r.returncode != 0:
                        kind, msg = HR.parse_hc_error(r.stdout or "", r.stderr or "")
                        if kind == "not_found" or r.returncode == HR.HC_NOT_FOUND_EXIT or HR.is_not_found_error(msg):
                            continue
                        return "unknown", None
                    if not (det := _try(lambda: HR.parse_hc_get_payload(r.stdout), None)):
                        return "unknown", None
                    if det.get("state") == "finished":
                        continue
                lbl = _d(det.get("labels"))
                if _s(lbl, "hwf.issue") == iid:
                    lrp = _s(lbl, "hwf.repo") or _s(det, "cwd")
                    if not trp or not lrp or _rp(lrp) == trp:
                        return "live", det
        return "dead", None

    def _can_clear_recent_launch(self, key: str, repo: str, url=None) -> str:
        """600 秒防重拉冷却期内，仅确认上次拉起窗格已退出且无其他在线调度者接手同单时才放行重拉（fail-closed）。"""
        lstatus, _ = self._find_live_launch_owner(key, repo, url)
        if lstatus != "dead":
            return ""
        tgt = self._launch_target_for(key, url)
        lp_id, lp_nm, lp_tg = _s(tgt, "pane_id"), _s(tgt, "scheduler"), _s(tgt, "launch_target")
        if lp_id and self.run is subprocess.run:
            _try(lambda: find_scheduler_module().release_claim(lp_id), None)
        return lp_nm or lp_tg or lp_id

    def launch(self, repo: str, task: str, key: str, url=None) -> bool:
        st, now = self.state, float(self.now())
        self._last_launch = {}
        in_cooldown = now - st["launched_at"].get(key, 0) < 600
        lstatus, lterm = self._find_live_launch_owner(key, repo, url)
        if in_cooldown:
            if lstatus != "dead":
                return _log_ret(f"{key}: recent", False)
            tgt = self._launch_target_for(key, url)
            lp_id = _s(tgt, "pane_id")
            if lp_id and self.run is subprocess.run:
                _try(lambda: find_scheduler_module().release_claim(lp_id), None)
            dead = _s(tgt, "scheduler") or _s(tgt, "launch_target") or lp_id
            log(f"{key}: previous target {dead} exited, bypassing launch cooldown")
        elif lstatus == "live" and _isd(lterm):
            # 超过 600 秒冷却期后，只要原窗格仍存活且仍归属本单（如首轮断网尚未登记 INDEX），绝不盲目双开。
            live_ref = _s(lterm, "name") or _s(lterm, "pane_id")
            return _log_ret(f"{key}: launch target {live_ref} still live", False)
        self.rotate_oversized_idle_schedulers()
        o = st["origins"].get(url or "") or {}
        args = ("--launch", "--repo", repo, "--task", f"{task}{NOTIFY_REMINDER}",
                *(x for k in ("model", "thinking") if o.get(k) for x in (f"--{k}", str(o[k]))))
        if (res := _py(self, START_SCHEDULER, *args, cwd=repo, timeout=60)).returncode != 0:
            raise InboxError(f"start-scheduler: {res.stderr.strip() or res.stdout.strip()}")
        meta = _d(_try(lambda: json.loads(res.stdout), None))
        self._last_launch = _launch_target_fields(meta)
        if url and _isd(orig := _cget(st["origins"], _canon(url))):
            _clear_reopen_meta(orig)
            if self._last_launch:
                if lt := self._last_launch.get("launch_target"):
                    orig["launch_target"] = lt
                if lp := self._last_launch.get("pane_id"):
                    orig["launch_pane"] = lp
        st["launched_at"][key] = now
        lt_map = st.setdefault("launch_targets", {})
        if self._last_launch:
            lt_map[key] = dict(self._last_launch)
            _trim(lt_map, 200)
            if lp := self._last_launch.get("pane_id"):
                cu = _canon(url) if url else ""
                m_u = ISSUE_URL_RE.search(cu) if cu else None
                tk_hint = (
                    key if (key and not str(key).startswith("http"))
                    else (_def_tid({"project": m_u["project"], "iid": m_u["iid"]}) if m_u else "")
                )
                _touch_sess(
                    self, lp, reset=True, clear_task=True,
                    name=self._last_launch.get("scheduler", ""), repo=repo, url=cu, task=tk_hint,
                )
        else:
            lt_map.pop(key, None)
        save_state(st)
        tgt = self._last_launch.get("launch_target") or self._last_launch.get("pane_id") or "ok"
        log(f"launched team-up {key} -> {tgt}")
        return True

    def scheduler_params(self, description: str) -> tuple[str, str, str]:
        f = {m[1].lower(): m[2] for ln in (description or "").splitlines()
             if (m := re.match(r"^\s*/(model|thinking)\s+(\S+)\s*$", ln, re.I))}
        model, thk, lvls = f.get("model", ""), f.get("thinking", "").lower(), THINKING_LEVELS
        role = _d(RC.resolve_team_role("scheduler", hwf_home=HWF_HOME))
        if model and _s(role, "tool", "omp").strip().lower() == "omp":
            if (res := self._exec(["omp", "models", "find", model, "--json"])).returncode != 0:
                raise InboxError(f"omp models: {res.stderr.strip()}")
            cs = json.loads(res.stdout)["models"]
            if len(ex := [c for c in cs if model in (c["selector"], c["id"])]) != 1:
                h = "、".join(f"`{c['selector']}`" for c in cs[:5])
                return "", "", f"找不到唯一模型 `{model}`。" + (f"相近：{h}。" if h else "")
            model, lvls = ex[0]["selector"], ex[0].get("thinking") or THINKING_LEVELS
        if thk and thk not in lvls:
            return "", "", f"思考强度 `{thk}` 不可用，可选：{'、'.join(lvls)}。"
        return model, thk, ""

    def prompt(self, pane: str, text: str, *, count_turn=True) -> bool:
        try:
            HR.send_text(pane, text + NOTIFY_REMINDER, timeout=CMD_TIMEOUT_S, runner=self.run, sleep_fn=self.sleep)
        except HR.HerdrRuntimeError as exc:
            return _log_ret(f"prompt {pane}: {exc}", False)
        count_turn and (_touch_sess(self, pane, inc=True), save_state(self.state))
        return True

    reset = lambda self, pane, task: _reset_sched(
        self, pane, f"reset {task}",
        msg=f"[GitLab 收件箱] 清空上下文。任务 {task}：读 ~/.hwf/PROTOCOL.md 与 STATE.md，按门槛 3–4 核验。")

    def deliver(self, repo: str, url: str, text: str, mode=CHAT):
        task, pane, fs, origs = *self.owner(repo, url), find_scheduler_module(), self.state["origins"]
        exp = (fn(url) if callable(fn := getattr(fs, "task_id_for", None)) else None) or (
            _def_tid(o) if _isd(o := origs.get(url)) else None)
        cs = set(task_id_candidates(url)) | ({str(exp)} if exp else set())
        sfn = getattr(fs, "is_same_issue_task", None)
        bor = bool(task and cs and not (task in cs or (exp and callable(sfn) and sfn(task, exp))))
        if bor and url in origs:
            task, pane, bor = None, None, False
        if not pane and (alt := self._alt_live_owner(repo, url, cs, exp, sfn)) is not None:
            repo, task, pane = alt
            bor = False
            if _isd(orig := _cget(origs, _canon(url))) and _s(orig, "repo") != repo:
                orig["repo"] = repo
        lkey = url if bor else (task or url)
        if not pane:
            # 刚拉起尚未写入 INDEX.md 的存活调度者直接接管追问；若正处于 error/blocked 则先等自愈或人工处理，不双开也不吞消息。
            lstatus, lterm = self._find_live_launch_owner(lkey, repo, url)
            if lstatus == "live" and _isd(lterm) and (lp := _s(lterm, "pane_id")):
                ast = _s(lterm, "agent_status")
                if ast in ("blocked", "error"):
                    return _log_ret(f"{lkey}: launch target {lp} is {ast}, waiting for recovery", None)
                pane = lp
                bor = False
        if pane:
            if not self.prompt(pane, text):
                return None
            _touch_sess(self, pane, task=task or "", repo=repo, url=url).pop("closed_notified", None)
            self.promote_watched_active(url)
            _clear_reopen_meta(_cget(origs, _canon(url)))
            save_state(self.state)
            return f"已收到，已转交目标 issue {url} 的消息，等待回复。"
        if not self.launch(repo, f"{CHAT_TAG}{text}" if mode == CHAT else text, lkey, url):
            return None
        (self.promote_watched_active(url) | _clear_reopen_meta(_cget(origs, _canon(url)))) and save_state(self.state)
        return f"已收到目标 issue {url} 的消息。目前没有在线负责人，已转交调度入口。"

    def words(self, body: str) -> list[str]:
        lns = body.rstrip().rsplit("\n", 1)
        s = lns[0] if len(lns) == 2 and lns[-1].strip() in _C["feishu"] else body
        return [w for w in s.split() if w.lower() != f"@{self.me}".lower()]
    choice_of = lambda self, body: (
        int(m[1]) if (m := re.match(
            r"^(?:选(?:择)?\s*)?(?:第\s*)?(\d{1,2})\s*(?:项|个)?$", " ".join(self.words(body)).strip())) else None)
    clear_stage_labels = lambda self, url, where, labels=None: (
        (stale := [lb for lb in (labels or ()) if lb.startswith(STAGE_PREFIX)])
        and _guard(lambda: (_put_labels(self, _ep(where), remove=stale), True)[1], f"clear {url}", False)
        and self.labels_seen.__setitem__(url, [lb for lb in (labels or ()) if not lb.startswith(STAGE_PREFIX)]))
    _should_trigger_memo_note = lambda self, note: (
        f"@{self.me}".lower() in (b := _s(note, "body")).lower()
        or (len(ws := self.words(b)) == 1 and ws[0].lower() == "/status")
        or bool(ws and (ws[0].lower() == "/go" or (len(ws) <= 2 and "".join(ws).lower() in _C["dbg"]))))

    def _forward_to_live_delivery_parent(self, url: str, where: dict, note: dict, *, trig: str = "") -> bool | None:
        if not (hit := _active_delivery_parent(self, url, where)):
            return None
        pu, po = hit
        if not (prp := _s(po, "repo")):
            return None
        pinfo = _d(_try(lambda: self.owner_info(prp, pu), None))
        ppane, pstat = _s(pinfo, "pane"), _s(pinfo, "status")
        if not (ppane and (not pstat or not is_terminal_status(pstat))):
            return None
        user, me = note["author"]["username"], self.me or "机器人"
        kind_s = f"的 {trig}" if trig else "的新评论"
        fwd = (
            f"[GitLab 收件箱] 跨仓关联单 {url}#note_{note['id']} 收到 @{user} {kind_s}：\n{note['body']}\n"
            f"[防重拉提示] 本单声明归属当前在途交付父单 {pu}，已拦截重复建调度并转交给你统筹推进；"
            f"若本单应改由独立调度者执行，请告知用户回复 `@{me} /go 独立`。"
        )
        if not self.prompt(ppane, fwd):
            return False
        psched = _s(pinfo, "scheduler") or ppane
        return _reply(
            self, where,
            f"@{user} 本单归属正在交付中的父单 {pu}（在线调度者 `{psched}`），"
            f"为避免双调度撞车，已将消息转交父单调度者，未另起新调度；若确需单独拉起，请回复 `@{me} /go 独立`。",
        )

    def _deliver_go_wake_reason(self, url: str, repo: str, where) -> str:
        """交付模式下收到纯 /go 时，仅在调度者离线或彻底空闲干等时放行唤醒，避免打断在忙调度者。"""
        info = _guard(lambda: self.owner_info(repo, url), f"go-owner {url}", None)
        if not _isd(info):
            return ""
        tk, pn = _s(info, "task"), _s(info, "pane")
        fs = find_scheduler_module()
        exp = (fn(url) if callable(fn := getattr(fs, "task_id_for", None)) else None) or _def_tid(where)
        cs = set(task_id_candidates(url)) | ({str(exp)} if exp else set())
        sfn = getattr(fs, "is_same_issue_task", None)
        if tk and cs and not (tk in cs or (exp and callable(sfn) and sfn(tk, exp))):
            pn = ""
        if not pn:
            return "offline"
        ast = _try(lambda: self.agent_state(pn), "")
        if ast not in ("idle", "done", "error"):
            return ""
        if _blocking(self, _s(info, "scheduler"), pn, task=tk):
            return ""
        sw = parent_subtask_wait(
            url,
            repo=repo,
            task=tk,
            project=str(where.get("project") or _proj_of(url)),
            iid=where.get("iid") if type(where.get("iid")) is int else None,
            host=str(getattr(self, "host", "") or ""),
            inbox=self.state,
            state_dir=_sdir(),
        )
        return "" if (sw and sw.get("waiting")) else "idle"

    def handle_go(self, url: str, repo: str, note, where, *, natural_flow=None, resumed="") -> bool:
        user, ws, origs = note["author"]["username"], self.words(note["body"]), self.state["origins"]
        first_ws = self.words((note["body"] or "").splitlines()[0] if note.get("body") else "")
        standalone = any(_RX["standalone"].fullmatch(w) for w in first_ws)
        if natural_flow in _C["go"]:
            fmode, rest, extra, trig = natural_flow, ws, " ".join(ws), "明确开工指令"
        else:
            raw_rest = ws[1:] if ws[0].lower() == "/go" else ws
            n_first = max(0, len(first_ws) - (1 if first_ws and first_ws[0].lower() == "/go" else 0))
            rest = [w for w in raw_rest[:n_first] if not _RX["standalone"].fullmatch(w)] + raw_rest[n_first:]
            t2 = "".join(rest[:2]).lower() if len(rest) >= 2 else ""
            u = 2 if t2 in _C["dbg"] else (1 if rest and rest[0].lower() in _C["dbg"] else 0)
            tok = t2 if u == 2 else (rest[0].lower() if u == 1 else "")
            fmode, extra = ("minimal" if tok in _C["min"] else ("debug" if u else "standard")), " ".join(rest[u:])
            trig = "/go" if ws[0].lower() == "/go" else "独立模式指令"
        origin = origs.get(url)
        if origin is not None and _mode(self, url) == DELIVER:
            mn = (f"\n[模式切换] 用户已显式切入{'极简模式' if fmode == 'minimal' else 'debug 模式'}："
                  "免等用户确认验收条件，记 STATE 自动推进。") if fmode in ("debug", "minimal") else ""
            has_extra = bool(mn or rest)
            cur_lbs = where["labels"] if where.get("labels") is not None else self.labels_seen.get(url)
            waiting_user = (
                bool(resumed)
                or WAITING_LABEL in (cur_lbs or ())
                or _task_has_user_todo(repo, url, where)
                or origin.get("waiting_go_note_id") == note["id"]
            )
            wake = "waiting" if waiting_user else ("" if has_extra else self._deliver_go_wake_reason(url, repo, where))
            eff_lbs = self.labels_seen.get(url) if (resumed and self.labels_seen.get(url) is not None) else None
            if not (has_extra or wake):
                cleared = origin.pop("waiting_go_note_id", None) is not None
                _ensure_delivery_labels(self, url, where, repo=repo, labels=eff_lbs, keep_waiting=False)
                return _reply(self, where, f"@{user} 这个 issue 已经在交付流程中了。", save=cleared)
            wake_note = (
                "" if has_extra else
                "\n[用户确认] 用户在等待处理期间回复 /go，确认继续推进；请按待拍板事项继续执行。" if wake == "waiting" else
                "\n[接续] 调度者当前不在线，用户回复 /go 要求继续交付；请读 STATE.md 接续推进。" if wake == "offline" else
                "\n[用户确认] 调度者当前空闲且无后台子任务，用户回复 /go 确认继续推进；请结合最近评论与 STATE.md 继续执行。"
            )
            rcpt = self.deliver(repo, url, self.message(url, note, True) + resumed + mn + wake_note, DELIVER)
            if rcpt is None:
                # 首次已先摘掉「状态:等你处理」时保留等待标记，防止下轮重试把同一条 /go 误判成普通重复指令。
                if waiting_user and origin.get("waiting_go_note_id") != note["id"]:
                    origin["waiting_go_note_id"] = note["id"]
                    save_state(self.state)
                return False
            cleared_retry = origin.pop("waiting_go_note_id", None) is not None
            self.promote_watched_active(url)
            _ensure_delivery_labels(self, url, where, repo=repo, labels=eff_lbs, keep_waiting=False)
            if wake == "waiting":
                ht = _C["ghint"][fmode]
                rh = f"（已切回「{m[1]}」）" if (m := re.search(r"已改回「([^」]+)」", resumed)) else ""
                msg = f"@{user} 已收到确认，已转交调度者继续推进{ht}{rh}。\n\n<!-- hwf-kind:record -->"
            elif has_extra:
                msg = f"@{user} 这个 issue 已经在交付流程中了。补充已转交。"
            else:
                msg = f"@{user} {rcpt}"
            return _reply(self, where, msg, save=cleared_retry)
        if origin is None and where.get("state", "opened") != "opened":
            return _reply(self, where, f"@{user} 已关闭，重开后再发 /go。")
        if origin is None and not standalone:
            if (routed := self._forward_to_live_delivery_parent(url, where, note, trig=trig)) is not None:
                return routed
        if created := (origin is None):
            model, thk, err = self.scheduler_params(where.get("description", ""))
            if err:
                return _reply(self, where, f"@{user} {err}改好后再发 /go。")
            proj = where.get("project") or _proj_of(url) or next((p for p, r in self.projects.items() if r == repo), "")
            origin = origs[url] = _mk_origin(
                proj, where["project_id"], where["iid"], repo, user, last_note_id=note["id"], model=model, thinking=thk)
        go = (f"[GitLab 收件箱] {url}#note_{note['id']} 发出 {trig}：从对话模式切换到交付流程，"
              f"{_C['go'][fmode]}（@{user}）。" + (f"\n用户补充：{extra}" if extra else ""))
        try:
            rcpt = self.deliver(repo, url, go, DELIVER)
        except InboxError:
            created and origs.pop(url, None)
            raise
        if rcpt is None:
            created and origs.pop(url, None)
            return False
        origin["mode"] = DELIVER
        self.promote_watched_active(url)
        _ensure_delivery_labels(self, url, where, repo=repo, keep_waiting=False)
        ht = _C["ghint"][fmode]
        rh = f"（已切回「{m[1]}」）" if (m := re.search(r"已改回「([^」]+)」", resumed)) else ""
        msg = (f"@{user} 已收到确认，开始跑交付流程{ht}{rh}。\n\n<!-- hwf-kind:record -->"
               if resumed else f"@{user} 开始跑交付流程{ht}。{rcpt}")
        return _reply(self, where, msg, save=True)

    def handle_note(self, url: str, repo: str, note, where, *, recent_notes=None) -> bool:
        orig, au, body = _cget(self.state["origins"], _canon(url)), note["author"]["username"], _s(note, "body")
        if _isd(orig) and self._repo_exists(orp := _s(orig, "repo")):
            repo = orp
        auth, ws = au in self.allowed, self.words(body)
        if self.is_feishu_retraction(body):
            _, pane = self.owner(repo, url)
            if pane and not self.prompt(pane, self.message(url, note, orig is not None, authorized=auth), count_turn=False):
                return False
            return True
        if len(ws) == 1 and ws[0].lower() == "/status":
            return _reply(self, where, f"@{au} {_status_reply(self, url, repo, where)}")
        if auth and orig and orig.get("blocked_dialog") and au == orig["initiator"] and (num := self.choice_of(body)) is not None:
            _resume_stage(self, url, where)
            return _handle_choice(self, url, orig, au, num)
        if auth and ws:
            c0 = ws[0].lower()
            if c0 == "/go" or (len(ws) <= 2 and "".join(ws).lower() in _C["dbg"]):
                return self.handle_go(url, repo, note, where, resumed=_resume_stage(self, url, where))
            if orig is not None and len(ws) == 1 and c0 in ("/new", "/clear"):
                tk, pn = self.owner(repo, url)
                if tk is None:
                    return _reply(self, orig, f"@{au} 现在没有对应的交付记录。")
                if pn is None:
                    t = f"{url}（清上下文接续，note_{note['id']}）"
                    return self.launch(repo, f"{CHAT_TAG}{t}" if _mode(self, url) == CHAT else t, tk, url)
                s = self.reset(pn, tk)
                if s is None:
                    return False
                return _reply(self, orig, f"@{au} 已清空调度者上下文（`{Path(s).stem}`）。", save=_clear_reopen_meta(orig))
            if len(ws) == 1 and c0 in _C["ncmd"]:
                md, (lb, ef) = (m := _C["ncmd"][c0]), _C["ntxt"][m]
                if self.owner(repo, url)[0] is None:
                    return _reply(self, where, f"@{au} 现在没有对应的交付，开工后再发 {c0}。")
                nt = f"[GitLab 收件箱] {url}#note_{note['id']} {c0}：通知切为「{lb}」，写 STATE，不要再发确认评论。"
                if (rc := self.deliver(repo, url, nt, _mode(self, url))) is None:
                    return False
                orig is not None and orig.__setitem__("notify", md)
                return _reply(self, where, f"@{au} 已切到{lb}模式，{ef}。{rc}", save=orig is not None)
            if not c0.startswith("/") and _mode(self, url) == CHAT and (
                nf := _detect_natural_go(self, " ".join(ws), where, int(note.get("id") or 0), recent_notes)
            ) is not None:
                return self.handle_go(url, repo, note, where, natural_flow=nf, resumed=_resume_stage(self, url, where))
        resumed = _resume_stage(self, url, where) if auth else ""
        if (orig is None and _active_delivery_parent(self, url, where) is not None
                and not self.owner(repo, url)[1]
                and (routed := self._forward_to_live_delivery_parent(url, where, note)) is not None):
            return routed
        msg = self.message(url, note, orig is not None, authorized=auth) + resumed
        if (rcpt := self.deliver(repo, url, msg, _mode(self, url))) is None:
            return False
        has_q = any(c in re.sub(r"https?://\S+", "", " ".join(ws)) for c in "?？")
        rh = f"（已切回「{m[1]}」）" if (m := re.search(r"已改回「([^」]+)」", resumed)) else ""
        return _reply(self, where, f"@{au} 已收到确认并开始执行{rh}。\n\n<!-- hwf-kind:record -->"
                      if (resumed and not has_q) else rcpt)

    message = lambda self, url, note, origin, *, authorized=True: (
        f"[GitLab 收件箱] {'发起 issue 的回复' if origin else ('@提及' if f'@{self.me}'.lower() in note['body'].lower() else '本账号参与的 issue 下的回复')}"
        f"（{'交付模式' if _mode(self, url) == DELIVER else '对话模式（只读，自主只读分析、按边界按需升级 arch；/go 或明确开工才交付）'}）："
        f"@{note['author']['username']} 在 {url}#note_{note['id']}：\n{note['body']}"
        + ("" if authorized else "\n[权限] 非本人，仅只读分析，禁止视作 /go 或合并授权。"))
    remember = lambda self, note_id: self._fwd_idx.add(self.state["forwarded"], note_id) and None

    def handle_mention(self, todo) -> None:
        if not (m := re.search(r"#note_(\d+)$", todo["target_url"])):
            return _start_origin(self, todo, body_mention=True) if self.dynamic_projects else _done(self, todo)
        st, nid, iss, url = self.state, int(m[1]), todo["target"], _canon(todo["target_url"])
        proj, actor = todo["project"]["path_with_namespace"], todo["author"]["username"]
        closed, st_c = iss.get("state") == "closed", frozenset({"/status"})
        skip = closed and url not in st["origins"] and not self.is_command(_s(todo, "body"), st_c)
        if not skip and not self._fwd_idx.contains(st["forwarded"], nid):
            try:
                note = self.api(f"{_ep(iss)}/notes/{nid}")
            except InboxError as exc:
                if GP.is_gitlab_not_found_error(exc):
                    log(f"skip deleted note: {url}#note_{nid}")
                    self.remember(nid)
                    save_state(st)
                    return _done(self, todo)
                raise
            nb, is_st = _s(note, "body"), self.is_command(_s(note, "body"), st_c)
            is_ret = self.is_feishu_retraction(nb)
            if closed and url not in st["origins"] and not is_st:
                skip = True
            elif self.is_addressed_to_others(nb):
                log(f"skip mention addressed to others: {url}#note_{nid}")
                self.remember(nid)
                save_state(st)
            elif not (repo := self.resolve_issue_repo(url, proj)):
                return log(f"skip mention {url}#note_{nid}: no repo")
            elif not self.handle_note(url, repo, note, {**iss, "project": iss.get("project", proj)}):
                self._deferred_notes is not None and self._deferred_notes.add(nid)
                return
            else:
                was = (url in st["origins"] or url in st["followed"]
                       or _d(st["watched_issues"].get(url)).get("status") == "active")
                self.remember(nid)
                if not closed and not is_ret:
                    self.follow(url, proj, iss["iid"])
                    if self.dynamic_projects and not is_st and not was and not self.is_from_feishu(nb):
                        _watch_iss(self, iss, url, proj, "mentioned_agent", actor, f"todo:{todo['id']}",
                                   "active", note_url=f"{url}#note_{nid}", excerpt=nb)
                    elif not is_st:
                        self.promote_watched_active(url)
                save_state(st)
        if skip:
            st["watched_issues"].pop(url, None)
            self.remember(nid)
            save_state(st)
        _done(self, todo)

    def follow(self, url: str, project: str, iid: int, **extra) -> None:
        f = self.state["followed"]
        f.pop(url, None)
        f[url] = {"project": project, "iid": iid, **{k: v for k, v in extra.items() if v is not None}}
        _trim(f, 100)

    def sync_proactive_followed(self) -> list[str]:
        """将 proactive.py 已自动评论的 GitLab issue 纳入 followed，使直接回复裸 /go 无需 @机器人 即可接住。"""
        obs_path = _sdir() / "proactive-observe.jsonl"
        try:
            st_stat = obs_path.stat()
        except OSError:
            return []
        sig = (st_stat.st_mtime_ns, st_stat.st_size)
        if sig == self._pro_obs_sig:
            return []
        st, now, added, dirty, complete = self.state, float(self.now()), [], False, True
        seen_ids = st["proactive_followed"]
        for rec in read_jsonl(obs_path):
            rid = _s(rec, "id").strip()
            if not rid or self._pro_idx.contains(seen_ids, rid):
                continue
            act = _d(rec.get("auto_action"))
            if rec.get("kind") != "gitlab_issue" or rec.get("verdict") != "accepted" or act.get("status") != "commented":
                continue
            cu = _canon(_s(rec, "url") or _s(act, "comment_url"))
            rec_ts = parse_iso_ts(rec.get("at"))
            if not cu:
                self._pro_idx.add(seen_ids, rid)
                dirty = True
                continue
            try:
                proj, iid = GP.parse_issue_url(self.host, cu)
            except ValueError:
                self._pro_idx.add(seen_ids, rid)
                dirty = True
                continue
            if rec_ts is not None and now - rec_ts >= 7 * 86400:
                self._pro_idx.add(seen_ids, rid)
                dirty = True
                continue
            co = _cget(st["closed_origins"], cu)
            closed_after = bool(
                co is not None and (not _num(co.get("closed_at")) or rec_ts is None or float(co["closed_at"]) >= rec_ts)
            )
            if _cget(st["origins"], cu) is not None or closed_after or _cget(st["followed"], cu) is not None:
                self._pro_idx.add(seen_ids, rid)
                dirty = True
                continue
            try:
                allowed = (
                    self.project_cache.is_active(proj, self.poll_api, raise_transient=True)
                    if self.dynamic_projects else proj in self.projects
                )
            except (InboxError, subprocess.TimeoutExpired) as exc:
                log(f"sync proactive {cu} skipped: {exc}")
                complete = False
                continue
            if not allowed:
                self._pro_idx.add(seen_ids, rid)
                dirty = True
                continue
            m_note = re.search(r"#note_(\d+)$", _s(act, "comment_url"))
            anid = int(m_note[1]) if m_note else 0
            ps = float(rec_ts) if rec_ts is not None else now
            extra = {"proactive_since": ps, **({"after_note_id": anid} if anid > 0 else {})}
            self.follow(cu, proj, iid, **extra)
            self._pro_idx.add(seen_ids, rid)
            added.append(cu)
            dirty = True
            log(f"proactive followed: {cu} ({rid})")
        if complete:
            self._pro_obs_sig = sig
        dirty and save_state(st)
        return added

    def _notify_closed_issue(
        self, url: str, repo: str, where: dict, issue: dict, *,
        mode: str = CHAT, orig: dict | None = None, strict_owner: bool = False,
    ) -> bool:
        st, sig = self.state, str(issue.get("closed_at") or "closed")
        fe = _cget(st["followed"], url) if strict_owner else None
        if strict_owner and _isd(fe) and fe.get("closed_notified") == sig:
            return False
        iid = where.get("iid") if where.get("iid") is not None else issue.get("iid")
        ep_w = (where if where.get("project_id") is not None and where.get("iid") is not None
                else issue if issue.get("project_id") is not None and issue.get("iid") is not None
                else ({"project_id": _q(pj), "iid": iid}
                      if (pj := _s(where, "project") or _proj_of(url)) and iid is not None else None))
        ep_w and self.clear_stage_labels(url, ep_w, issue.get("labels"))
        if not repo:
            return False
        ow = (_guard(lambda: self.owner_info(repo, url), f"owner {url}", None)
              if strict_owner else self.owner_info(repo, url))
        if ow is None:
            return False
        def _mark_closed() -> None:
            if _isd(fe) and fe.get("closed_notified") != sig:
                fe["closed_notified"] = sig
                save_state(st)
        pn, ist = ow.get("pane"), ow.get("status")
        if not (pn and (not ist or IndexRow("", "", str(ist)).open)):
            if strict_owner:
                # 刚启动尚在 120s 建档宽限期内且未建档时先不固化标记，留待下轮建档后补通知。
                launched = float(_d(st.get("launched_at")).get(url) or 0.0)
                if not (ow.get("task") is None and launched > 0 and float(self.now()) - launched < 120):
                    _mark_closed()
            return False
        if strict_owner:
            fs, task = find_scheduler_module(), ow.get("task")
            exp = (fn(url) if callable(fn := getattr(fs, "task_id_for", None)) else None) or _def_tid(where)
            cs = set(task_id_candidates(url)) | ({str(exp)} if exp else set())
            sfn = getattr(fs, "is_same_issue_task", None)
            # 非 origin 关单只通知真正归属本 issue 的调度者，防止借壳/顺带提及关系误关他单。
            if task and cs and not (task in cs or (exp and callable(sfn) and sfn(task, exp))):
                _mark_closed()
                return False
            if _d(_d(st.get("scheduler_sessions")).get(pn)).get("closed_notified") == f"{url}|{sig}":
                _mark_closed()
                return False
        eff = DELIVER if (mode == CHAT and task_in_delivery_mode(repo, ow.get("task"))) else mode
        orig is not None and eff != mode and orig.__setitem__("mode", DELIVER)
        txt = (
            f'[GitLab 收件箱] {url} 已关闭（对话模式）。未开工直接 wrapup.py --status '
            '"cancelled（对话模式未开工，用户已关闭 issue）" --no-issue-note，禁止在 issue 发追问评论；已交付按门槛 3–4 核验。'
        ) if eff == CHAT else (
            f"[GitLab 收件箱] {url} 已关闭。按门槛 3–4 核验证据；缺项请用户重开继续或明确取消，确认后按门槛 4 wrapup.py。"
        )
        ok = self.prompt(pn, txt)
        if ok and strict_owner:
            _isd(fe) and fe.__setitem__("closed_notified", sig)
            _touch_sess(self, pn, closed_notified=f"{url}|{sig}")
            save_state(st)
            log(f"followed closed: {url} -> {pn}")
        return ok

    def _handle_closed_followed(self, url: str, repo: str, project: str, issue: dict) -> bool:
        pj = project or _proj_of(url)
        rp = self._bound_issue_repo(url) or repo or (self.resolve_issue_repo(url, pj, clone=False) if pj else "")
        where = {**issue, **({"project": issue.get("project", pj)} if pj else {})}
        return self._notify_closed_issue(url, rp, where, issue, mode=CHAT, strict_owner=True)

    def poll_followed(self, shared=None) -> None:
        st, now = self.state, time.time()
        if (since := st.get("follow_since")) is None:
            st["follow_since"] = now
            return save_state(st)
        floor, q, cands = since - 90, f"scope=all&updated_after={_iso_q(since - 90)}", []
        origin_urls = {_canon(u) for u in st["origins"]}
        # 主动巡检刚纳入 followed 的单首次走无 updated_after 限制的补扫，防止漏接先于 follow_since 发出的裸 /go。
        catchup = {
            cu: m for ru, m in st["followed"].items()
            if _isd(m) and (_num(m.get("proactive_since")) or int(m.get("after_note_id") or 0) > 0)
            and (cu := _canon(ru)) not in origin_urls
        }
        sh_by_url = {
            u: iss for sr in (shared or {}).values() for iss in sr
            if _isd(iss) and (u := _canon(_s(iss, "web_url")))
        }
        if not self.dynamic_projects:
            for pj, rp in self.projects.items():
                iids, cu_iids = [], []
                for ru, f in st["followed"].items():
                    if _isd(f) and f.get("project") == pj and _isi(f.get("iid")):
                        (cu_iids if _canon(ru) in catchup else iids).append(f["iid"])
                rows = list(self.poll_api(f"projects/{_q(pj)}/issues?{q}&per_page=100&author_username={self.me}"))
                iids and rows.extend(_poll_iids(self, pj, iids, q))
                cu_iids and rows.extend(_poll_iids(self, pj, sorted(set(cu_iids)), "scope=all"))
                cands += [(iss["web_url"], rp, "", iss) for iss in rows]
        else:
            sh = shared or {}
            rows = list(self.poll_api(f"issues?{q}&author_username={self.me}&per_page=100") or []) + [
                iss for sr in sh.values() for iss in sr
                if (_canon(_s(iss, "web_url")) in catchup)
                or (iss.get("updated_at") and parse_time(iss["updated_at"]) >= floor)
            ]
            for pj, imap in _group_bucket(st["followed"]).items():
                if not self.is_project_allowed(pj):
                    continue
                cu_iids = sorted(iid for iid, rks in imap.items()
                                 if any(_canon(rk) in catchup and _canon(rk) not in sh_by_url for rk in rks))
                if pj not in sh:
                    norm_iids = sorted(iid for iid in imap if iid not in set(cu_iids))
                    norm_iids and rows.extend(_poll_iids(self, pj, norm_iids, q))
                cu_iids and rows.extend(_poll_iids(self, pj, cu_iids, "scope=all"))
            cands = [(u, "", p, iss) for iss in rows if (u := _canon(_s(iss, "web_url"))) and self.is_project_allowed(p := _proj_of(u))]
        seen, seen_issues, closed_checked = set(), {}, set()
        for url, repo, pj, iss in cands:
            cu = _canon(url)
            if cu in seen or cu in origin_urls:
                continue
            seen.add(cu)
            seen_issues[cu] = iss
            fe_cu = catchup.get(cu)
            anid = int(fe_cu.get("after_note_id") or 0) if _isd(fe_cu) else 0
            ps = float(fe_cu["proactive_since"]) if (_isd(fe_cu) and _num(fe_cu.get("proactive_since"))) else None
            eff_floor = min(floor, ps - 5.0) if ps is not None else floor
            if not self.poll_followed_issue(url, repo, iss, eff_floor, project=pj, after_note_id=anid, catchup=_isd(fe_cu)):
                return
            if _isd(fe_cu):
                fe_cu.pop("proactive_since", None)
                fe_cu.pop("after_note_id", None)
            if iss.get("state") == "closed":
                _archive_watched(
                    self, cu, _cget(st["watched_issues"], cu) or _cget(st["followed"], cu),
                    issue=iss, now=now, source="followed",
                )
                if _isd(fe := _cget(st["followed"], cu)) and "closed_since" not in fe:
                    fe["closed_since"] = float(parse_iso_ts(iss.get("closed_at")) or now)
                _drop_urls(self, url, "watched_issues")
                self._handle_closed_followed(cu, repo, pj, iss)
                closed_checked.add(cu)
            elif _isd(fe := _cget(st["followed"], cu)):
                was_closed = bool(
                    fe.get("closed_notified") or fe.get("closed_since") or _cget(st["closed_watched"], cu) is not None
                )
                fe.pop("closed_notified", None)
                fe.pop("closed_since", None)
                if was_closed and cu not in origin_urls and _cget(st["watched_issues"], cu) is None:
                    _restore_reopened_watched(self, cu, issue=iss, now=now, meta={**fe, "source": "followed"})
            url in st["followed"] and _stale_fol(self, url, iss, now) and _drop_urls(self, url, "followed", "watched_issues")
        for cu, fe_cu in catchup.items():
            if cu not in seen and _isd(fe_cu):
                fe_cu.pop("proactive_since", None)
                fe_cu.pop("after_note_id", None)
        self.prune_closed_followed(now)
        fs = find_scheduler_module()
        for ru, m in list(st["followed"].items()):
            url, pj, iid = _canon(ru), (_s(m, "project") or _proj_of(_canon(ru)) if _isd(m) else ""), _d(m).get("iid")
            if (url in origin_urls or url in closed_checked or not pj or iid is None or not self.is_project_allowed(pj)
                    or not (rp := self.resolve_issue_repo(url, pj, clone=False))):
                continue
            tids = set(task_id_candidates(url)) | {f"{pj.replace('/', '-')}-{iid}"}
            ft = fn(url) if callable(fn := getattr(fs, "task_id_for", None)) else None
            if ft:
                tids.add(str(ft))
            ir = _try(lambda r=rp, cs=tids: [x for x in fs.read_index(r) if x.task in cs], [])
            tid = ir[-1].task if ir else (str(ft) if ft else f"{pj.replace('/', '-')}-{iid}")
            is_open = bool(ir and ir[-1].open)
            in_deliv = task_in_delivery_mode(rp, tid) and (not ir or ir[-1].open)
            if not is_open and not in_deliv:
                continue
            iss = seen_issues.get(url) or sh_by_url.get(url)
            if iss is None:
                if not in_deliv and _d(m).get("closed_notified"):
                    continue
                iss = _try_api(self, f"projects/{_q(pj)}/issues/{iid}", polling=True, err=f"inspect {url}")
            if not _isd(iss):
                continue
            if iss.get("state") == "closed":
                _archive_watched(
                    self, url, _cget(st["watched_issues"], url) or m, issue=iss, now=now, source="followed",
                )
                if _isd(m) and "closed_since" not in m:
                    m["closed_since"] = float(parse_iso_ts(iss.get("closed_at")) or now)
                _drop_urls(self, url, "watched_issues")
                self._handle_closed_followed(url, rp, pj, iss)
            elif iss.get("state") == "opened":
                was_closed = bool(
                    _isd(m) and (m.get("closed_notified") or m.get("closed_since") or _cget(st["closed_watched"], url) is not None)
                )
                if _isd(m):
                    m.pop("closed_notified", None)
                    m.pop("closed_since", None)
                if in_deliv and iss.get("project_id") is not None:
                    _drop_urls(self, url, "closed_watched")
                    lat = _try_api(self, f"{_ep(iss)}/notes?sort=desc&per_page=1", [], polling=True)
                    orig = st["origins"][url] = _mk_origin(
                        pj, iss["project_id"], int(iid), rp, sorted(self.allowed)[0] if self.allowed else "pengjh",
                        last_note_id=int(lat[0]["id"]) if lat and _isd(lat[0]) else 0,
                        mode=DELIVER, note_stamp=GP.issue_stamp(iss, with_state=False))
                    self.promote_watched_active(url)
                    self.ensure_type_label(url, orig, iss.get("labels"))
                elif was_closed and _cget(st["watched_issues"], url) is None:
                    _restore_reopened_watched(self, url, issue=iss, now=now, meta={**_d(m), "source": "followed"})
        st["follow_since"] = now
        save_state(st)

    def prune_closed_followed(self, now: float) -> list[str]:
        st = self.state
        if not st["followed"] or (last := st.get("followed_pruned_at")) is None or now - float(last) < 3600:
            st["followed"] and st.setdefault("followed_pruned_at", now)
            return []
        ev, by_p = [], _group_bucket(st["followed"])
        for pj in (sorted(by_p) if self.dynamic_projects else list(self.projects)):
            for iss in (_poll_iids(self, pj, sorted(imap), "state=closed") if (imap := by_p.get(pj) or {}) else ()):
                u = _canon(iss["web_url"]) if iss.get("web_url") else (imap.get(int(iss.get("iid") or -1)) or [""])[0]
                if iss.get("state") == "closed" and u:
                    _archive_watched(
                        self, u, _cget(st["watched_issues"], u) or _cget(st["followed"], u),
                        issue=iss, now=now, source="followed",
                    )
                    _drop_urls(self, u, "watched_issues")
                    self._handle_closed_followed(u, self.projects.get(pj, ""), pj, iss)
                    u in st["followed"] and _stale_fol(self, u, iss, now) and (st["followed"].pop(u, None), ev.append(u))
        st["followed_pruned_at"] = now
        return ev

    def prune_closed_watched(self, now: float) -> list[str]:
        st, w = self.state, self.state["watched_issues"]
        if (not w or ((last := float(st.get("watched_pruned_at") or 0.0)) > 0 and now - last < 600)
                or not (by_p := _group_bucket(w, skip={_canon(u) for u in st["origins"]}))):
            return []
        ev_l, ok = [], True
        ev = lambda rks, fb, df=False: (
            any([_drop_urls(self, k, "watched_issues", *(["followed", "closed_watched"] if df else [])) for k in rks])
            and ev_l.append(_canon(rks[0]) if rks else fb))
        for pj, imap in sorted(by_p.items()):
            pid, iids = _q(pj), sorted(imap)
            for i in range(0, len(iids), 100):
                bt = iids[i : i + 100]
                try:
                    found = _poll_iids(self, pj, bt, "state=all")
                except InboxError as exc:
                    if GP.is_gitlab_not_found_error(exc):
                        [ev(imap.get(x, ()), f"{pj}#{x}", True) for x in bt]
                        continue
                    ok = _log_ret(f"prune watched {pj}: {exc}", False)
                    break
                its = [(int(r["iid"]), r) for r in found if _isi(r.get("iid"))]
                for mi in (x for x in bt if x not in {k for k, _ in its}):
                    try:
                        its.append((mi, self.poll_api(f"projects/{pid}/issues/{mi}")))
                    except InboxError as exc:
                        ev(imap.get(mi, ()), f"{pj}#{mi}", True) if GP.is_gitlab_not_found_error(exc) else (
                            ok := _log_ret(f"verify {pj}#{mi}: {exc}", False))
                for iid, info in its:
                    if _d(info).get("state") != "closed":
                        continue
                    rks = [*imap.get(iid, ()), *([wu] if (wu := _canon(_s(info, "web_url"))) else [])]
                    cu = _canon(rks[0]) if rks else ""
                    if cu:
                        src = "followed" if _cget(st["followed"], cu) is not None else "watched"
                        _archive_watched(
                            self, cu, _cget(w, cu) or _cget(st["followed"], cu), issue=info, now=now, source=src,
                        )
                    ev(rks, cu or f"{pj}#{iid}")
        ok and st.__setitem__("watched_pruned_at", now)
        (ev_l or ok) and save_state(st)
        return ev_l

    def poll_followed_issue(
        self, url: str, repo: str, issue, floor: float, *, project="", after_note_id: int = 0, catchup: bool = False,
    ) -> bool:
        st, proc = self.state, self.state.setdefault("follow_processed", {})
        upd, ncnt = issue.get("updated_at"), issue.get("user_notes_count")
        stamp = f"{upd}|{ncnt}" if (upd and ncnt is not None) else upd
        stable = (uts := parse_iso_ts(upd) if upd else None) is not None and (float(self.now()) - uts) > 2.0
        if not catchup and stamp and stable and proc.get(url) == stamp:
            return True
        notes = self.poll_api(f"{_ep(issue)}/notes?sort=desc&per_page=100")
        fresh = sorted(
            (n for n in notes if not n.get("system") and n["author"]["username"] in self.allowed
             and not self._fwd_idx.contains(st["forwarded"], n["id"])
             and (int(n["id"]) > after_note_id if after_note_id > 0 else parse_time(n["created_at"]) >= floor)),
            key=lambda n: n["id"])
        for cond, pred in (
            (issue.get("state") == "closed" and url not in st["origins"],
             lambda n: self.is_command(_s(n, "body"), frozenset({"/status"}))),
            (MEMO_LABEL in (issue.get("labels") or ()), self._should_trigger_memo_note),
            (True, lambda n: (
                not self.is_addressed_to_others(_s(n, "body"))
                or _log_ret(f"skip note addressed to others: {url}#note_{n['id']}", False)
            )),
        ):
            if cond and fresh:
                kept = [n for n in fresh if pred(n) or (self.remember(n["id"]) and False)]
                len(kept) != len(fresh) and save_state(st)
                fresh = kept
        if fresh:
            repo = self._bound_issue_repo(url) or repo
            if not repo and project and not (repo := self.resolve_issue_repo(url, project)):
                return _log_ret(f"skip followed {url}: no repo", False)
        where = {**issue, **({"project": issue.get("project", project)} if project else {})}
        for n in fresh:
            nid = int(n["id"])
            if self._deferred_notes is not None and nid in self._deferred_notes:
                return False
            if not self.handle_note(url, repo, n, where, recent_notes=notes):
                self._deferred_notes is not None and self._deferred_notes.add(nid)
                return False
            self.remember(n["id"])
            save_state(st)
        if stamp and stable:
            proc.pop(url, None)
            proc[url] = stamp
            _trim(proc, 1000)
        return True

    def prune_closed_watched_buffer(self, now: float, *, untrack_urls: set[str] | None = None) -> bool:
        st, cw = self.state, self.state["closed_watched"]
        if not cw:
            return False
        ut = untrack_urls if untrack_urls is not None else {_canon(k) for k in self._untracked_map()}
        skip = {_canon(u) for b in ("origins", "closed_origins", "watched_issues") for u in st[b]} | ut
        chg = False
        for u, m in list(cw.items()):
            cu = _canon(u)
            if (not _isd(m) or not cu or cu in skip or not _num(cat := m.get("closed_at"))
                    or now - float(cat) >= REOPEN_FAST_WINDOW_S):
                cw.pop(u, None)
                chg = True
        return chg

    def prune_closed_origins(self, now: float) -> None:
        st, closed, chg, miss = self.state, self.state["closed_origins"], False, {}
        active = {_canon(u) for u in st["origins"]}
        for u, o in list(closed.items()):
            if not _isd(o) or _canon(u) in active:
                closed.pop(u)
                chg = True
            elif "closed_at" not in o:
                pj, iid = o.get("project") or _proj_of(u), o.get("iid")
                (miss.setdefault(pj, {}).setdefault(iid, []).append(u)
                 if (self.dynamic_projects and pj and _isi(iid) and self.is_project_allowed(pj))
                 else (o.__setitem__("closed_at", now), (chg := True)))
        for pj, imap in miss.items():
            rows = _guard(lambda p=pj, m=imap: _poll_iids(self, p, sorted(m), "state=closed", batch=GP.ISSUE_BATCH_SIZE),
                          f"backfill {pj}", [])
            tm = {int(r["iid"]): (parse_iso_ts(r.get("closed_at") or r.get("updated_at")) or now)
                  for r in rows if _isi(r.get("iid")) and r["iid"] in imap}
            for i, us in imap.items():
                for u in (x for x in us if x in closed and (i in tm or "closed_at" not in closed[x])):
                    closed[u]["closed_at"], chg = tm.get(i, now), True
        for u, o in list(closed.items()):
            if not _num(cat := o.get("closed_at")):
                cat, chg = (o.__setitem__("closed_at", now) or now), True
            if now - float(cat) >= CLOSED_ORIGIN_RETENTION_S:
                closed.pop(u)
                chg = True
        chg and save_state(st)

    def track_reopened(self) -> None:
        st, now = self.state, time.time()
        ut_urls = {_canon(k) for k in self._untracked_map()}
        cw_chg = self.prune_closed_watched_buffer(now, untrack_urls=ut_urls)
        skip_fast = {_canon(u) for u in st["origins"]} | ut_urls

        # 1. 24 小时高频重开缓冲池（覆盖 origins、followed 与待处理 watched_issues）：每轮（60s）即时检测重开。
        fast_origins = {
            u: o for u, o in st["closed_origins"].items()
            if _isd(o) and _num(o.get("closed_at")) and now - float(o["closed_at"]) < REOPEN_FAST_WINDOW_S
        }
        fast_watched = {
            u: w for u, w in st["closed_watched"].items()
            if _isd(w) and _num(w.get("closed_at")) and now - float(w["closed_at"]) < REOPEN_FAST_WINDOW_S
        }
        fast_merged = {**fast_watched, **fast_origins}
        fast_urls = {_canon(u) for u in fast_merged}
        if by_p_fast := _group_bucket(fast_merged, skip=skip_fast):
            for pj, imap in by_p_fast.items():
                if not (self.is_project_allowed(pj) if self.dynamic_projects else pj in self.projects):
                    continue
                for iss in _poll_iids(self, pj, sorted(imap), "state=opened", batch=TRACKED_ISSUE_BATCH_SIZE):
                    cu = _canon(_s(iss, "web_url"))
                    if not cu or cu in ut_urls:
                        continue
                    if _cget(st["closed_origins"], cu) is not None:
                        _restore_reopened(self, cu, issue=iss, now=now)
                    elif _cget(st["closed_watched"], cu) is not None:
                        _restore_reopened_watched(self, cu, issue=iss, now=now)

        # 2. 24 小时～14 天历史交付单兜底：每 5 分钟低频增量轮询，仅在查询成功后推进水位以防瞬时报错白等 5 分钟。
        if (last := st.get("last_reopen_poll")) is not None and now - float(last) < REOPEN_SLOW_POLL_INTERVAL_S:
            cw_chg and save_state(st)
            return
        self.prune_closed_origins(now)
        if not self.dynamic_projects:
            for pj in self.projects:
                q = f"projects/{_q(pj)}/issues?state=opened&assignee_username={self.me}&labels={quote(self.label)}&per_page=100"
                for iss in self.poll_api(q):
                    cu = _canon(_s(iss, "web_url"))
                    if cu and cu not in ut_urls:
                        _restore_reopened(self, cu, issue=iss, now=now)
            st["last_reopen_poll"] = now
            save_state(st)
            return
        slow_skip = {_canon(u) for u in st["origins"]} | fast_urls | ut_urls
        if not (by_p := _group_bucket(st["closed_origins"], skip=slow_skip)):
            st["last_reopen_poll"] = now
            "reopen_since" not in st and st.__setitem__("reopen_since", now)
            save_state(st)
            return
        since = st.get("reopen_since")
        after = f"&updated_after={_iso_q(float(since) - REOPEN_SLOW_POLL_INTERVAL_S)}" if _num(since) and since > 0 else ""
        for pj, imap in by_p.items():
            if not self.is_project_allowed(pj):
                continue
            for iss in _poll_iids(self, pj, sorted(imap), f"state=opened{after}", batch=TRACKED_ISSUE_BATCH_SIZE):
                cu = _canon(_s(iss, "web_url"))
                if cu and cu not in ut_urls:
                    _restore_reopened(self, cu, issue=iss, now=now)
        st["last_reopen_poll"] = now
        st["reopen_since"] = now
        save_state(st)

    def poll_origins(self) -> dict[str, list[dict]]:
        st, origins, sh = self.state, list(self.state["origins"].items()), {}
        if self.dynamic_projects and st.get("follow_since") is not None:
            pids = {o.get("project") or _proj_of(u): str(o["project_id"]) for u, o in origins}
            for m in st["followed"].values():
                if isinstance(m, dict) and m.get("iid") is not None and (p := _s(m, "project")) in pids and self.is_project_allowed(p):
                    sh.setdefault(p, set()).add((pids[p], int(m["iid"])))
        refs = [(str(o["project_id"]), o["iid"]) for _, o in origins] + [r for rs in sh.values() for r in rs]
        issues = GP.batch_issues(self.poll_api, refs, batch_size=TRACKED_ISSUE_BATCH_SIZE if sh else GP.ISSUE_BATCH_SIZE)
        [self.poll_origin(u, o, issues.get((str(o["project_id"]), o["iid"]))) for u, o in origins if u in st["origins"]]
        return {p: [issues[r] for r in sorted(rs) if r in issues] for p, rs in sh.items()}

    def poll_origin(self, url: str, orig: dict, issue=None) -> None:
        st, base = self.state, _ep(orig)
        try:
            issue = self.poll_api(base) if issue is None else issue
        except InboxError as exc:
            if GP.is_gitlab_not_found_error(exc):
                _drop_urls(self, url, "origins", "watched_issues", "subtasks")
                return save_state(st) or log(f"404 evicted: {url}")
            raise
        if issue is None:
            raise InboxError(f"empty issue: {base}")
        self.labels_seen[url] = list(issue.get("labels") or [])
        old_repo = _s(orig, "repo")
        repo = self.resolve_issue_repo(url, _s(orig, "project") or _proj_of(url)) or old_repo
        if _s(orig, "repo") != old_repo:
            save_state(st)
        orig.get("mode") == CHAT and task_in_delivery_mode(repo, _def_tid(orig)) and (
            orig.__setitem__("mode", DELIVER), save_state(st))
        stamp = GP.issue_stamp(issue, with_state=False)
        notes = GP.notes_since(self.poll_api, base, orig["last_note_id"]) if (
            orig.get("note_stamp") != stamp or orig.get("note_retry")) else []
        for n in sorted((x for x in notes if x["id"] > orig["last_note_id"]), key=lambda x: x["id"]):
            if (not n.get("system") and n["author"]["username"] in self.allowed
                    and not self._fwd_idx.contains(st["forwarded"], n["id"])):
                if self.is_addressed_to_others(_s(n, "body")):
                    log(f"skip note addressed to others: {url}#note_{n['id']}")
                    self.remember(n["id"])
                else:
                    orig["note_retry"] = True
                    nid = int(n["id"])
                    if self._deferred_notes is not None and nid in self._deferred_notes:
                        return
                    if not self.handle_note(url, repo, n, orig, recent_notes=notes):
                        self._deferred_notes is not None and self._deferred_notes.add(nid)
                        return
                    self.remember(n["id"])
            orig["last_note_id"] = n["id"]
            save_state(st)
        orig["note_stamp"] = stamp
        orig.pop("note_retry", None)
        if issue.get("state") != "opened":
            self._notify_closed_issue(
                url, repo, orig, issue, mode=orig.get("mode", DELIVER), orig=orig, strict_owner=False)
            co = st["origins"].pop(url)
            _archive_origin(self, url, co)
            if not co.get("is_subtask"):
                self._close_shared_subtasks_for_parent(url, co)[1] and (_unreg_split(url), _clear_fails(self, url))
                self._notify_linked_standby_on_parent_close(url, co)
            return save_state(st) or log(f"origin closed: {url}")
        self.ensure_type_label(url, orig, issue.get("labels"))
        _, pn = self.owner(repo, url)
        if (self.agent_state(pn) if pn else "") != "blocked":
            if orig.get("blocked_notified") or orig.get("blocked_dialog"):
                orig["blocked_notified"] = False
                orig.pop("blocked_dialog", None)
                save_state(st)
        elif pn and (dlg := parse_dialog(self.read_screen(pn))) is not None:
            if _d(orig.get("blocked_dialog")).get("fingerprint") != dlg["fingerprint"]:
                orig["blocked_dialog"], orig["blocked_notified"] = dlg, True
                _reply(self, orig, f"@{orig['initiator']} ⚠️ 调度者在等你选择：\n\n{_dlg_txt(dlg)}", save=True)
        elif not orig.get("blocked_notified"):
            orig["blocked_notified"] = True
            _reply(self, orig, f"@{orig['initiator']} ⚠️ 调度者停在确认界面，请到电脑上打开它的窗口处理。", save=True)

    def notify_protocol_change(self) -> None:
        st, rev, old = self.state, self.protocol_rev(), self.state.get("protocol_rev")
        if not rev or rev == old:
            return
        if old:
            def _panes():
                ns = {r.scheduler for rp in self._repos() for r in find_scheduler_module().active_rows(rp) if r.scheduler}
                ags = self._hc_list_agents(detailed=True) if ns else []
                if ns and ags is None:
                    raise InboxError("hc ls failed")
                return sorted(a["pane_id"] for a in (ags or ()) if a.get("name") in ns and a.get("pane_id"))
            txt = f"[GitLab 收件箱] 协议更新（{old[:8]}→{rev[:8]}）：`git -C ~/.hwf diff {old} {rev} -- {' '.join(_C['proto'])}`"
            if (pns := _guard(_panes, "proto notice skipped", None, Exception)) is None or not all([self.prompt(p, txt) for p in pns]):
                return
        st["protocol_rev"] = rev
        save_state(st)

    def poll_user_items(self) -> None:
        if not (token := self._user_token()):
            return
        st, env, chg = self.state, {**os.environ, "GITLAB_TOKEN": token}, False
        wm, todos, sids, trunc = st.get("user_todo_watermark"), [], set(), False
        try:
            for pg in range(1, 21):
                bt = self.poll_api("todos?state=pending&type=Issue&per_page=100" + (f"&page={pg}" if pg > 1 else ""), env=env) or []
                val = [t for t in bt if _isd(t) and _isi(t.get("id"))]
                if not (nr := [t for t in val if int(t["id"]) not in sids]):
                    trunc = trunc or (pg > 1 and bool(val))
                    break
                todos += nr
                sids.update(int(t["id"]) for t in nr)
                if wm is None or len(bt) < 100 or min(int(t["id"]) for t in val) <= int(wm):
                    break
                trunc = trunc or (pg == 20)
        except InboxError as exc:
            if PB.is_transient_network_error(exc):
                raise
            log(f"user todos: {exc}")
        skip_u = {_canon(u) for b in ("origins", "followed") for u in st[b]}
        for u in [k for k, v in st["watched_issues"].items()
                  if _isd(v) and v.get("status") == "standby" and v.get("kind") == "mentioned_user"
                  and _canon(k) not in skip_u and self.is_ignored_actor({"username": v.get("actor")})]:
            st["watched_issues"].pop(u, None)
            chg = True
        if wm is None:
            st["user_todo_watermark"], chg = max(sids, default=0), True
        else:
            mx = int(wm)
            for it in sorted((t for t in todos if int(t["id"]) > wm), key=lambda t: int(t["id"])):
                mx, act, tgt = max(mx, tid := int(it["id"])), it.get("action_name", ""), _d(it.get("target"))
                au = _d(it.get("author"))
                u = _canon(_s(tgt, "web_url") or _s(it, "target_url"))
                pj = _d(it.get("project")).get("path_with_namespace") or _proj_of(u)
                # 忽略自动化账号/原生 bot 的纯提及待办（如被动登记单原样复制正文带出 @本人），但保留其指派给本人的正式登记单。
                if (act in ("assigned", "mentioned", "directly_addressed")
                        and (act == "assigned" or not self.is_ignored_actor(au))
                        and tgt.get("state", "opened") in ("", "opened")):
                    chg = _watch_standby(
                        self, skip_u, tgt, u, pj, "assigned_user" if act == "assigned" else "mentioned_user",
                        _s(au, "username").strip(), f"user-todo:{tid}",
                        note_url=_s(it, "target_url", u) if act != "assigned" else "", excerpt=_s(it, "body"),
                        assigned_ts=(parse_iso_ts(it.get("created_at") or tgt.get("updated_at") or tgt.get("created_at"))
                                     if act == "assigned" else None)) or chg
            if not trunc and mx != wm:
                st["user_todo_watermark"], chg = mx, True
        now, s_s, lc = self.now(), _s(st, "user_assigned_since"), st.get("user_assigned_checked_at")
        n_iso = iso_utc(now)
        if not s_s:
            st["user_assigned_since"], st["user_assigned_checked_at"], chg = n_iso, now, True
        elif lc is None or now - lc >= 300:
            st["user_assigned_checked_at"], chg, ok = now, True, True
            ut_urls = {_canon(k) for k in self._untracked_map()}
            for user in sorted(self.allowed):
                q = f"issues?scope=all&state=opened&assignee_username={quote(user)}&updated_after={quote(s_s)}&per_page=100"
                if (iss_l := _try_api(self, q, None, polling=True, env=env, err=f"assigned {user}")) is None:
                    ok = False
                else:
                    for iss in (x for x in iss_l if _isd(x) and x.get("state") == "opened"):
                        u = _canon(_s(iss, "web_url"))
                        if u in ut_urls:
                            continue
                        chg = _watch_standby(
                            self, skip_u, iss, u, _proj_of(u), "assigned_user",
                            _s(_d(iss.get("author")), "username").strip() or user, f"user-assigned:{u}", skip_ex=True,
                            assigned_ts=parse_iso_ts(iss.get("updated_at") or iss.get("created_at"))) or chg
            ok and st.__setitem__("user_assigned_since", n_iso)
        chg and save_state(st)

    def _open_prerequisite_urls(self, cu: str, iss: dict, *, proj: str = "") -> list[str]:
        """检查 issue 显式声明的前置依赖/上游单中仍处于 opened 状态的规范 URL。"""
        purls = GP.extract_prerequisite_urls(iss, host=self.host, project=proj, include_title=True)
        if not purls:
            return []
        st_origins = {_canon(u) for u in self.state["origins"]}
        open_p: list[str] = []
        for pu in purls:
            if pu == cu:
                continue
            if pu in st_origins:
                open_p.append(pu)
                continue
            try:
                pp, pi = GP.parse_issue_url(self.host, pu)
            except ValueError:
                continue
            try:
                piss = self.poll_api(f"projects/{_q(pp)}/issues/{pi}")
            except InboxError as exc:
                if PB.is_transient_network_error(exc):
                    raise
                continue
            if _isd(piss) and piss.get("state") == "opened":
                open_p.append(pu)
        return open_p

    def auto_analyze_standby(self) -> list[str]:
        """指派给白名单本人的正式新单满延迟仍无人处理时，自动以对话模式拉起只读调度者。"""
        st, w, now = self.state, self.state["watched_issues"], float(self.now())
        delay_s = self.auto_analyze_delay_s()
        skip_u = {_canon(u) for b in ("origins", "followed", "subtasks") for u in st[b]}
        ut_u = {_canon(k) for k in self._untracked_map()}
        due: list[tuple[float, str, dict]] = []
        chg = False
        for ru, it in list(w.items()):
            if not _isd(it) or it.get("status") != "standby" or it.get("kind") != "assigned_user":
                continue
            # 仅对升级后新登记带 standby_since_ts 的指派单计时，避免旧遗留 standby 单突然批量拉起。
            if it.get("auto_analyze_done") or not _num(since_ts := it.get("standby_since_ts")):
                continue
            cu = _canon(ru)
            if not cu or cu in ut_u:
                continue
            if cu in skip_u:
                it["auto_analyze_done"] = True
                chg = True
                continue
            if now - float(since_ts) >= delay_s:
                due.append((float(since_ts), cu, it))
        due.sort(key=lambda x: x[0])
        launched: list[str] = []
        for since_ts, cu, it in due:
            if len(launched) >= AUTO_ANALYZE_MAX_PER_POLL:
                break
            proj, iid = _s(it, "project") or _proj_of(cu), it.get("iid")
            if not proj or not _isi(iid) or not self.is_project_allowed(proj):
                it["auto_analyze_done"] = True
                chg = True
                continue
            pid = it.get("project_id") or _q(proj)
            ep = f"projects/{_q(pid) if '/' in str(pid) else pid}/issues/{iid}"
            try:
                iss = self.poll_api(ep)
            except InboxError as exc:
                if GP.is_gitlab_not_found_error(exc):
                    _drop_urls(self, cu, "watched_issues", "closed_watched")
                    chg = True
                    continue
                if PB.is_transient_network_error(exc):
                    chg and save_state(st)
                    raise
                log(f"auto-analyze inspect {cu}: {exc}")
                continue
            if not _isd(iss):
                continue
            if iss.get("state") != "opened":
                _archive_watched(self, cu, it, issue=iss, now=now, source="watched")
                _drop_urls(self, cu, "watched_issues")
                chg = True
                continue
            asgs = [_s(_d(a), "username").strip() for a in (iss.get("assignees") or ()) if _s(_d(a), "username").strip()]
            matched_users = [u for u in asgs if u in self.allowed]
            if not matched_users:
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: no longer assigned to allowed user")
                continue
            lbs = {str(x).strip() for x in (iss.get("labels") or ()) if str(x).strip()}
            if lbs & {MEMO_LABEL, SUBTASK_LABEL}:
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: excluded label")
                continue
            if _active_delivery_parent(self, cu, iss, actor=_s(it, "actor")) is not None:
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: belongs to active delivery parent")
                continue
            open_prereqs = self._open_prerequisite_urls(cu, iss, proj=proj)
            if open_prereqs:
                it["linked_parents"] = list(dict.fromkeys([*(it.get("linked_parents") or ()), *open_prereqs]))
                it["waiting_prerequisites"] = open_prereqs
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: waiting on open prerequisite(s) {', '.join(open_prereqs)}")
                continue
            ep_iss = _ep(iss) if iss.get("project_id") is not None and iss.get("iid") is not None else ep
            try:
                notes = self.poll_api(f"{ep_iss}/notes?sort=desc&per_page=20") or []
            except InboxError as exc:
                if PB.is_transient_network_error(exc):
                    chg and save_state(st)
                    raise
                log(f"auto-analyze notes {cu}: {exc}")
                continue
            ats = float(it["assigned_ts"]) if _num(it.get("assigned_ts")) else since_ts
            note_floor = min(ats, since_ts) - 5.0
            if any(
                _isd(n) and not n.get("system") and (
                    PROACTIVE_MARKER in _s(n, "body")
                    or (
                        ((au := _s(_d(n.get("author")), "username").strip()) in self.allowed
                         or (bool(self.me) and au == self.me))
                        and (nts := parse_iso_ts(n.get("created_at"))) is not None
                        and nts >= note_floor
                    )
                )
                for n in notes
            ):
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: already handled by user or agent")
                continue
            if not (repo := self.resolve_issue_repo(cu, proj)):
                it["auto_analyze_done"] = True
                chg = True
                log(f"skip auto-analyze {cu}: no repo {proj}")
                continue
            init = matched_users[0]
            iss_ref = {**iss, "project_id": iss.get("project_id", pid), "iid": iss.get("iid", iid)}
            model, thinking, err = self.scheduler_params(iss.get("description", ""))
            if err:
                if cu not in st["bad_params_notified"]:
                    st["bad_params_notified"].append(cu)
                    _reply(self, iss_ref, f"@{init} {err}改好 `/model`、`/thinking` 后再试。", save=True)
                it["auto_analyze_done"] = True
                chg = True
                continue
            last_nid = max((int(n["id"]) for n in notes if _isd(n) and _isi(n.get("id"))), default=0)
            st["origins"][cu] = _mk_origin(
                proj, iss_ref["project_id"], iss_ref["iid"], repo, init,
                mode=CHAT, model=model, thinking=thinking, last_note_id=last_nid,
                note_stamp=GP.issue_stamp(iss, with_state=False),
            )
            actor = _s(it, "actor") or init
            why = (
                f"@{actor} 指派给 @{init}，自动只读分析"
                if delay_s <= 0 else
                f"@{actor} 指派给 @{init} 满 {_fmt_delay(delay_s)}未处理，自动只读分析"
            )
            task = f"{CHAT_TAG}{cu}（{why}；只读，自主只读分析、按边界按需升级 arch）"
            try:
                ok = self.launch(repo, task, cu, cu)
            except InboxError as exc:
                st["origins"].pop(cu, None)
                att = int(it.get("auto_analyze_attempts") or 0) + 1
                it["auto_analyze_attempts"] = att
                if att >= AUTO_ANALYZE_MAX_ATTEMPTS:
                    it["auto_analyze_done"] = True
                chg = True
                log(f"auto-analyze launch failed ({att}/{AUTO_ANALYZE_MAX_ATTEMPTS}) {cu}: {exc}")
                continue
            if not ok:
                st["origins"].pop(cu, None)
                att = int(it.get("auto_analyze_attempts") or 0) + 1
                it["auto_analyze_attempts"] = att
                if att >= AUTO_ANALYZE_MAX_ATTEMPTS:
                    it["auto_analyze_done"] = True
                chg = True
                continue
            it["auto_analyze_done"] = True
            it["auto_analyzed_at"] = now
            it.pop("auto_analyze_attempts", None)
            self.promote_watched_active(cu)
            save_state(st)
            launched.append(cu)
            chg = False
            log(f"auto-analyzed standby {cu}")
        chg and save_state(st)
        return launched

    def maybe_clean_tmp(self, now: float) -> None:
        st = self.state
        if (last := st.get("clean_tmp_last_run")) is not None and now - float(last) < CLEAN_TMP_INTERVAL_S:
            return
        st["clean_tmp_last_run"] = now
        save_state(st)
        if last is None or not CLEAN_TMP.is_file():
            return
        for i, rp in enumerate(sorted({_rp(p) for r in self._repos() if (p := Path(r)) and (p / ".git").exists()})):
            _guard(lambda r=rp, i=i: _py(self, CLEAN_TMP, r, *(["--no-worktrees"] if i > 0 else []), timeout=120),
                   f"clean-tmp {rp}", None, Exception)

    def _notify_linked_standby_on_parent_close(self, parent_url: str, parent_orig: dict) -> int:
        """上游交付父单正常关闭后，将声明关联它的打开跨仓单标为 parent_ready，推飞书提醒用户回复 /go 开工。"""
        st, p_cu = self.state, _canon(parent_url)
        if not p_cu or str(parent_orig.get("mode", DELIVER)) != DELIVER:
            return 0
        fs, prp, ptid = find_scheduler_module(), _s(parent_orig, "repo"), _def_tid(parent_orig) or ""
        if prp and ptid:
            tids = set(task_id_candidates(p_cu)) | {ptid}
            rows = _try(lambda: [r for r in fs.read_index(prp) if r.task in tids], [])
            if rows and is_cancelled_status(rows[-1].status):
                return 0
        p_proj = _s(parent_orig, "project") or _proj_of(p_cu)
        p_pid = parent_orig.get("project_id") or (_q(p_proj) if p_proj else "")
        p_iid = parent_orig.get("iid")
        p_ref = f"{p_proj}#{p_iid}" if p_proj and p_iid is not None else (f"#{p_iid}" if p_iid is not None else p_cu)
        ek = f"parent-closed:{p_cu}"
        skip = {_canon(u) for b in ("origins", "closed_origins", "subtasks") for u in _d(st.get(b))} | {p_cu}
        cands = {}
        for ru, it in list(_d(st.get("watched_issues")).items()):
            cu = _canon(ru)
            if not _isd(it) or cu in skip or it.get("status") != "standby" or it.get("event_key") == ek:
                continue
            lps = ({_canon(x) for x in (it.get("linked_parents") or ()) if _canon(x)}
                   | set(_linked_parent_urls({"title": _s(it, "title")}, host=self.host)))
            if p_cu not in lps:
                continue
            lproj, liid = _s(it, "project") or _proj_of(cu), it.get("iid")
            lpid = it.get("project_id") or (_q(lproj) if lproj else "")
            if not (lproj and _isi(liid) and self.is_project_allowed(lproj)):
                continue
            iss = _try_api(self, f"projects/{lpid}/issues/{liid}", None)
            if not _isd(iss) or iss.get("state") != "opened":
                continue
            lbs = {str(x).strip() for x in (iss.get("labels") or ()) if str(x).strip()}
            if lbs & {SUBTASK_LABEL, MEMO_LABEL}:
                continue
            cands[cu] = (lproj, iss.get("project_id") or lpid, int(liid), _s(iss, "title") or _s(it, "title"))
        if p_pid and p_iid is not None:
            links = _try_api(self, f"projects/{p_pid}/issues/{p_iid}/links", [])
            for li in (links if _isl(links) else ()):
                if not _isd(li) or li.get("state") != "opened":
                    continue
                lu = _canon(_s(li, "web_url"))
                if not lu or lu in skip or lu in cands:
                    continue
                lproj, liid = _proj_of(lu), li.get("iid")
                if not (lproj and _isi(liid) and self.is_project_allowed(lproj)):
                    continue
                lbs = {str(x).strip() for x in (li.get("labels") or ()) if str(x).strip()}
                if lbs & {SUBTASK_LABEL, MEMO_LABEL}:
                    continue
                if p_cu not in GP.extract_prerequisite_urls(li, host=self.host, project=lproj, include_title=True):
                    continue
                ex = _d(st["watched_issues"].get(lu))
                if ex.get("event_key") == ek or ex.get("status") == "active":
                    continue
                cands[lu] = (lproj, li.get("project_id") or _q(lproj), int(liid), _s(li, "title"))
        for lu, (lproj, lpid, liid, ltitle) in cands.items():
            self.register_watched_issue(
                url=lu, project=lproj, project_id=lpid, iid=liid, title=ltitle,
                kind="parent_ready", actor=p_ref, event_key=ek, status="standby", note_url="",
                excerpt=f"上游 {p_ref} 已关闭",
                linked_parents=[p_cu], parent_url=p_cu,
            )
            log(f"linked standby ready: {lu} (parent closed {p_ref})")
        return len(cands)

    def _known_project_id(self, project: str, issue_url: str = ""):
        p_low = str(project or "").strip().strip("/").lower()
        if cu := _canon(issue_url):
            if _isi(pid := _d(self.state.get("watched_issues", {}).get(cu)).get("project_id")):
                return pid
        for bucket in ("origins", "closed_origins", "watched_issues"):
            for it in _d(self.state.get(bucket)).values():
                if _isd(it) and _s(it, "project").strip("/").lower() == p_low and _isi(pid := it.get("project_id")):
                    return pid
        return None

    def _step_child_iid(self, sp: dict):
        if (ei := sp.get("child")) is not None and not isinstance(ei, bool):
            try:
                if int(ei) > 0:
                    return int(ei)
            except (TypeError, ValueError):
                pass
        if (cu_raw := _canon(_s(sp, "child_url"))) and (m := ISSUE_URL_RE.fullmatch(cu_raw)):
            return int(m.group("iid"))
        return None

    def _step_target(self, po: dict, plan: dict, sp: dict) -> dict:
        p_proj = _s(po, "project") or _proj_of(_s(plan, "issue"))
        cu_raw = _canon(_s(sp, "child_url"))
        proj = _s(sp, "project").strip().strip("/") or (_proj_of(cu_raw) if cu_raw else "") or p_proj
        same = (proj.lower() == p_proj.lower()) if (proj and p_proj) else True
        pid = ((po.get("project_id") or _q(proj)) if same
               else (sp.get("project_id") or self._known_project_id(proj, cu_raw) or _q(proj)))
        mb = _s(sp, "main_branch").strip() or _s(plan, "main_branch", "main").strip() or "main"
        ul = _s(sp, "unlock_on", "merged").strip().lower() or "merged"
        base = _ubase(cu_raw or _s(plan, "issue"), self.host, proj) if same else f"https://{self.host}/{proj}"
        return {"project": proj, "project_id": pid, "same_project": same, "main_branch": mb, "unlock_on": ul, "base": base}

    def _step_repo(self, po: dict, tgt: dict, *, clone: bool = True) -> str:
        if tgt["same_project"]:
            return _s(po, "repo")
        return self.ensure_repo(tgt["project"], clone=clone)

    def _step_packages_ready(self, po: dict, plan: dict, sp: dict, pkg_c: dict) -> bool:
        try:
            wfp = normalize_wait_for_packages(sp.get("wait_for_package"))
        except ValueError:
            return False
        if not wfp:
            return True
        steps, p_proj = plan.get("steps") or (), _s(po, "project") or _proj_of(_s(plan, "issue"))
        deps = [int(d) for d in (sp.get("blocked_by") or ()) if isinstance(d, int) and 1 <= d <= len(steps)]
        def_proj = self._step_target(po, plan, steps[deps[0] - 1])["project"] if deps else p_proj
        for pkg in wfp:
            name, ver = pkg["name"], _s(pkg, "version")
            pkg_proj = _s(pkg, "project") or def_proj
            if not pkg_proj:
                return False
            ck = (pkg_proj.lower(), name)
            if ck not in pkg_c:
                q = f"projects/{_q(pkg_proj)}/packages?package_name={_q(name)}&per_page=50"
                rows = _try_api(self, q, None)
                pkg_c[ck] = [r for r in rows if _isd(r)] if _isl(rows) else None
            if not _isl(rows := pkg_c[ck]):
                return False
            matched = any(
                _s(r, "name") == name
                and _s(r, "status", "default").lower() not in ("error", "pending_destruction", "processing")
                and (not ver or _s(r, "version") == ver)
                for r in rows
            )
            if not matched:
                return False
        return True

    def _save_progress_plan(
        self, pp: Path, plan, *, orig_raw, step_updates, set_parent_notified_at=None, set_parent_acceptance_key=None,
    ):
        """持锁写回 progress.json；mark_done 带 child 时严禁标题回退（INV-TASK-03）。"""
        with file_lock(pp.with_suffix(".lock")):
            lraw = pp.read_text("utf-8") if pp.is_file() else None
            lat = read_json_dict(pp) if lraw is not None else None
            if orig_raw is None or lraw == orig_raw or not _isl(_d(lat).get("steps")):
                atomic_write_json(pp, plan)
                return dict(plan)
            steps, dproj = lat["steps"], _proj_of(_s(lat, "issue") or _s(plan, "issue"))
            for u in step_updates:
                kd, ch, ti, ix = _s(u, "kind"), u.get("child"), _norm(u.get("title")), int(u.get("step_index") or 0)
                uk = step_child_key(u, dproj)
                if kd in ("mark_done", "status") and (ch or uk):
                    tgt = (next((s for s in steps if uk and step_child_key(s, dproj) == uk), None)
                           or (next((s for s in steps if _d(s).get("child") == ch and not _d(s).get("project")), None)
                               if (ch and not u.get("project") and not u.get("child_url")) else None))
                else:
                    tgt = (next((s for s in steps if ti and _norm(_d(s).get("title")) == ti), None)
                           or (c if 1 <= ix <= len(steps) and _isd(c := steps[ix - 1])
                               and (not ti or _norm(c.get("title")) == ti) else None))
                if tgt is None:
                    continue
                if kd == "mark_done":
                    tgt.update(state="done", status="已完成",
                               **{k: u[k] for k in ("merged_to_release", "merged_to_main") if k in u})
                elif kd == "status" and _s(tgt, "state", "pending") == "running" and u.get("status"):
                    tgt["status"] = str(u["status"])
                elif kd in ("created", "launched") and _s(tgt, "state", "pending") != "done" and (
                    not tgt.get("child") or not ch or tgt.get("child") == ch
                ):
                    tgt.update(**({"child": ch} if ch else {}),
                               **({"child_url": u["child_url"]} if u.get("child_url") else {}),
                               **({"project": u["project"]} if u.get("project") else {}),
                               **({"state": "running", "status": "进行中"} if kd == "launched" else {}))
            if set_parent_notified_at and steps and all(_s(_d(s), "state") == "done" for s in steps):
                lat["parent_notified_at"] = set_parent_notified_at
            if set_parent_acceptance_key:
                lat["parent_acceptance_notified_key"] = set_parent_acceptance_key
            atomic_write_json(pp, lat)
            return lat

    def _close_shared_subtasks_for_parent(self, parent_url: str, porig=None, plan=None) -> tuple[int, bool]:
        st, cp, po = self.state, _canon(parent_url), _d(porig)
        if plan is None and po.get("repo") and (tid := _def_tid(po)):
            plan = read_json_dict(Path(str(po["repo"])) / ".hwf/tmp" / tid / "progress.json") or None
        dp = _s(po, "project") or _proj_of(cp)
        dpid, base = po.get("project_id") or (_q(dp) if dp else ""), _ubase(cp, self.host, dp)
        sh = lambda m: _s(_d(m), "release_mode").lower() == "shared" and _canon(_s(_d(m), "parent_url")) == cp
        kids = {}
        for cu, pid, iid, sk in (
            [(cu, o.get("project_id"), o.get("iid"), "") for cu, o in st["origins"].items() if o.get("is_subtask") and sh(o)]
            + [(cu, dpid, m.get("child_iid"), cu) for cu, m in st["subtasks"].items() if sh(m)]
            + [(rc, dpid, sp.get("child"), "") for sp in (_d(plan).get("steps") or ())
               if _s(_d(plan), "release_mode").lower() == "shared"
               and (rc := _s(_d(sp), "child_url") or (f"{base}/-/issues/{sp['child']}" if _d(sp).get("child") else ""))]
        ):
            e = kids.setdefault(_canon(cu), {"ok": cu, "pid": pid or dpid, "iid": iid})
            e.update(iid=e.get("iid") or iid, **({"sk": sk} if sk else {}))
        cn, ok = 0, True
        for cc, info in kids.items():
            if (pid := info.get("pid")) and (ci := info.get("iid")):
                if (iss := _try_api(self, f"projects/{pid}/issues/{ci}", False, err=f"sub #{ci}")) is False:
                    ok = False
                    continue
                if _isd(iss):
                    self.clear_stage_labels(cc, {"project_id": pid, "iid": ci}, iss.get("labels"))
                    if iss.get("state") == "opened":
                        if _try_api(self, f"projects/{pid}/issues/{ci}?state_event=close", False, method="PUT",
                                    err=f"close #{ci}") is False:
                            ok = False
                            continue
                        cn += 1
            [_archive_origin(self, k, st["origins"].pop(k), key=cc) for k in (info.get("ok"), cc) if k in st["origins"]]
            [_drop_urls(self, k, "watched_issues", "subtasks") for k in (info.get("sk"), info.get("ok"), cc) if k]
        return cn, ok

    def _step_merged_in_gitlab(self, po, plan, sp, mr_c) -> bool:
        rm, tgt = _s(plan, "release_mode", "shared"), self._step_target(po, plan, sp)
        pid, same, eff_rm = tgt["project_id"], tgt["same_project"], ("shared" if (rm == "shared" and tgt["same_project"]) else "independent")
        tbr = f"release-{po.get('iid')}" if eff_rm == "shared" else tgt["main_branch"]
        ci = self._step_child_iid(sp)
        cs = normalize_step_commits(sp.get("commits"), default_project=tgt["project"])
        merged = bool(sp.get("merged_to_release" if eff_rm == "shared" else "merged_to_main")) or (
            bool(cs) and all(
                self._gitlab_commit_in_branch(
                    pid if c["project"].lower() == tgt["project"].lower() else _q(c["project"]),
                    c["sha"], tbr,
                )
                for c in cs if c.get("sha")
            )
        )
        if not merged and ci:
            if (ck := (str(pid), tbr)) not in mr_c:
                q = f"projects/{pid}/merge_requests?state=merged&target_branch={quote(tbr)}&per_page=100"
                mr_c[ck] = [m for m in (_try_api(self, q, []) or ()) if _isd(m)]
            s = str(ci)
            bre = re.compile(rf"(?:^|[/\-_])(?:release|issue|subtask|child)-{re.escape(s)}(?!\d)")
            is_br = (lambda b: b == f"release-{s}") if eff_rm == "independent" else (lambda b: bool(bre.search(b)))
            # 只认来源分支名或 GitLab 关联 MR（严禁按 MR 正文/标题扫 #编号，避免「未混入 #734」被误判为已合入 main）。
            if any(is_br(_s(m, "source_branch")) for m in mr_c[ck]):
                merged = True
            else:
                rel = _try_api(self, f"projects/{pid}/issues/{ci}/related_merge_requests?per_page=100", [])
                merged = any(_isd(m) and m.get("state") == "merged" and _s(m, "target_branch") == tbr
                             and is_br(_s(m, "source_branch")) for m in (rel if _isl(rel) else ()))
        if not merged:
            return False
        if tgt["unlock_on"] == "closed" and ci:
            iss = _try_api(self, f"projects/{pid}/issues/{ci}", None)
            return bool(_isd(iss) and iss.get("state") == "closed")
        return True

    def _link_parent_child_issue(self, po: dict, child_pid, child_iid: int) -> None:
        """尽力在 GitLab 上建立父子 issue 关联（/links），让 wrapup.py 与平台侧均可直接查到子单（同仓/跨仓通用）。"""
        ppid = po.get("project_id") or (_q(_s(po, "project")) if _s(po, "project") else "")
        pi = po.get("iid")
        if not (ppid and pi and child_pid and child_iid):
            return
        try:
            self.api(
                f"projects/{ppid}/issues/{pi}/links",
                "POST",
                payload={"target_project_id": child_pid, "target_issue_iid": int(child_iid)},
            )
        except InboxError as exc:
            msg = str(exc)
            if "409" not in msg and "already" not in msg.lower():
                log(f"link parent #{pi} -> child #{child_iid} skipped: {msg[:140]}")

    def _ensure_cross_repo_platform_ready(self, project: str, pid, repo: str = "") -> None:
        """跨仓拆单首次触达目标项目时，免脏仓自动补齐 GitLab 标准标签/需求看板与本地 .git/info/exclude。"""
        pkey = (project or "").strip().lower()
        if not pkey:
            return
        init_mod = _try(lambda: load_script("init-project.py", module_name="hwf_init_project"), None)
        if init_mod is None:
            return
        if pkey not in self._platform_ready_projects:
            def _run_platform():
                _, _, created = init_mod.ensure_gitlab_labels_and_board(
                    lambda p, m="GET", f=None: self.api(p, m, payload=f),
                    str(pid), me=self.me or "agent", apply=True,
                )
                self._platform_ready_projects.add(pkey)
                if created:
                    log(f"auto-initialized GitLab labels/board for cross-repo {project} (created={created})")
                return created
            _guard(_run_platform, f"auto-init {project}")
        if repo and Path(repo).is_dir():
            _try(lambda: init_mod.ensure_local_exclude(Path(repo), apply=True, run=self.run), None)

    def _ensure_child_issue(self, po, plan, sp: dict, idx: int, existing_subtasks_cache=None) -> tuple[int, str]:
        pi, pu = po["iid"], _s(plan, "issue")
        rm, ca = _s(plan, "release_mode", "shared"), existing_subtasks_cache
        tgt = self._step_target(po, plan, sp)
        proj, pid, same, base = tgt["project"], tgt["project_id"], tgt["same_project"], tgt["base"]
        self._last_child_meta = {"project_id": pid, "last_note_id": 0, "existed": False}
        if (ci := self._step_child_iid(sp)) is not None:
            sp["child"], sp["child_url"] = ci, (eu := _canon(_s(sp, "child_url") or f"{base}/-/issues/{ci}"))
            if not same:
                sp["project"] = proj
            eff_pid, lni = pid, 0
            if not same and not _isi(eff_pid):
                if _isd(iss := _try_api(self, f"projects/{eff_pid}/issues/{ci}", None)) and _isi(iss.get("project_id")):
                    eff_pid = iss["project_id"]
            if eu not in self.state.get("origins", {}):
                notes = _try_api(self, f"projects/{eff_pid}/issues/{ci}/notes?sort=desc&per_page=1", [])
                if _isl(notes) and notes and _isd(notes[0]) and _isi(notes[0].get("id")):
                    lni = int(notes[0]["id"])
                self._link_parent_child_issue(po, eff_pid, ci)
            self._last_child_meta = {"project_id": eff_pid, "last_note_id": lni, "existed": True}
            return ci, eu
        pfx = f"[父#{pi}" if same else f"[父 {po['project']}#{pi}"
        if not sp.get("allow_duplicate") and (tgt_ti := _norm(sp.get("title"))):
            ck = (pid, int(pi), same)
            if (rows := ca.get(ck) if ca is not None else None) is None:
                q = f"projects/{pid}/issues?state=all&labels={_q(SUBTASK_LABEL)}&search={_q(pfx)}&in=title&per_page=100"
                rows = [it for it in (self.api(q) or ()) if _isd(it)]
                ca is not None and ca.__setitem__(ck, rows)
            dre = (re.compile(rf"^\[父#{int(pi)}\s*[·・\-]\s*子\d+\]\s*(.+)$") if same
                   else re.compile(rf"^\[父\s+{re.escape(str(po['project']))}#{int(pi)}\s*[·・\-]\s*子\d+\]\s*(.+)$"))
            if (dup := next((it for it in rows if (m := dre.match(_norm(it.get("title")))) and _norm(m[1]) == tgt_ti), None)) and dup.get("iid"):
                di = int(dup["iid"])
                raise DuplicateSubtaskError(
                    f"父单 #{pi} 已存在同标题子单 #{di}（state={dup.get('state') or 'unknown'}，"
                    f"{_canon(_s(dup, 'web_url', f'{base}/-/issues/{di}'))}），已阻止重复建单；allow_duplicate=true。")
        ti = (f"[父#{pi} · 子{idx}] {sp.get('title') or f'子任务 {idx}'}" if same
              else f"[父 {po['project']}#{pi} · 子{idx}] {sp.get('title') or f'子任务 {idx}'}")
        acc = "\n".join(f"- {a}" for a in _str_list(sp.get("acceptance"))) or "- 见父单"
        wf = "、".join(f"`{f}`" for f in _str_list(sp.get("writable_files"))) or "由子单自定"
        deps = "、".join(f"子{d}" for d in (sp.get("blocked_by") or ())) or "无"
        eff_rm = "shared" if (rm == "shared" and same) else "independent"
        ddev = bool(sp.get("deploy_develop", eff_rm == "independent"))
        xline = f"目标仓库：{proj}\n" if not same else ""
        body = (f"父单：{pu}\n{xline}发布模式：{'分开上线' if eff_rm == 'independent' else f'合入 release-{pi}'}\n"
                f"批准：{plan.get('approved_by')}\n前置：{deps}\n可写：{wf}\n"
                f"单独录屏：{'是' if ddev else '否'}\n\n## 验收条目\n{acc}\n")
        pl = {"title": ti, "description": body, "labels": f"{SUBTASK_LABEL},状态:待开始",
              **({"assignee_ids": [self.me_id]} if self.me_id else {})}
        if not _isd(cr := self.api(f"projects/{pid}/issues", "POST", payload=pl)) or not cr.get("iid"):
            raise InboxError(f"create child failed: {str(cr)[:160]}")
        ci, cu = int(cr["iid"]), _canon(_s(cr, "web_url", f"{base}/-/issues/{int(cr['iid'])}"))
        sp["child"], sp["child_url"] = ci, cu
        if not same:
            sp["project"] = proj
        cpid = cr.get("project_id") or pid
        self._last_child_meta = {"project_id": cpid, "last_note_id": 0, "existed": False}
        self._link_parent_child_issue(po, cpid, ci)
        ca is not None and ca.setdefault((pid, int(pi), same), []).append(
            {"iid": ci, "state": _s(cr, "state", "opened"), "title": _s(cr, "title", ti), "web_url": cu})
        return ci, cu

    def _subtask_booted(self, repo: str, ctk: str, fs) -> bool:
        if not (repo and ctk):
            return False
        if (Path(repo) / ".hwf/tmp" / ctk / "STATE.md").is_file():
            return True
        return any(fs.is_same_issue_task(r.task, ctk) for r in _try(lambda: fs.read_index(repo), ()))

    def _boot_screen_hint(self, pane: str) -> str:
        if not pane or not (txt := _try(lambda: self.read_screen(pane, lines=20))):
            return ""
        hit = next((ln.strip() for ln in reversed(txt.splitlines()) if _BOOT_ERR_RE.search(ln)), "")
        return f" ({hit[:120]})" if hit else ""

    def _subtask_boot_issue(self, po, sp: dict, sm, ctk: str, ci, ags, fs, now: float, *, step_repo: str = "") -> tuple[str, dict | None]:
        repo = step_repo or _s(po, "repo")
        if ags is None or self._subtask_booted(repo, ctk, fs):
            return "", None
        lt = float(_d(sm).get("launched_at") or self.state["launched_at"].get(ctk) or 0.0)
        if lt <= 0 or (age := now - lt) < SUBTASK_DEAD_PANE_GRACE_S:
            return "", None
        cis = str(ci)
        # 调度者若已通过 name-tab.py 标出 hwf.issue 且仍在运行或阻塞交互，说明已在推进，不误判。
        for a in ags:
            if (_is_sc(a) and _s(_d(a.get("labels")), "hwf.issue") == cis
                    and _s(a, "agent_status") in ("working", "blocked")):
                return "", None
        lp_id, lp_nm, lp_tg = _s(_d(sm), "pane_id"), _s(_d(sm), "scheduler"), _s(_d(sm), "launch_target")
        if lp_id or lp_nm or lp_tg:
            lp = next((
                a for a in ags
                if (lp_id and _s(a, "pane_id") == lp_id)
                or (lp_nm and _s(a, "name") == lp_nm)
                or (lp_tg and lp_tg in (_s(a, "pane_id"), _s(a, "name")))
            ), None)
            if lp is None:
                return f"scheduler {lp_nm or lp_tg or lp_id} exited before registering {ctk} ({int(age)}s)", None
            ast, pn, nm = _s(lp, "agent_status"), _s(lp, "pane_id"), _s(lp, "name")
            if ast == "error":
                return f"scheduler {nm or pn} entered error before registering {ctk}{self._boot_screen_hint(pn)}", lp
            if (ast in ("idle", "done") and age >= SUBTASK_BOOT_IDLE_GRACE_S
                    and not self._scheduler_has_active_members(nm, pn, ags, task=ctk)):
                return (f"scheduler {nm or pn} stayed {ast} for {int(age)}s without registering {ctk}"
                        f"{self._boot_screen_hint(pn)}"), lp
            return "", None
        if age >= SUBTASK_LEGACY_BOOT_GRACE_S:
            return f"subtask #{ci} ({ctk}) still unregistered {int(age)}s after launch", None
        return "", None

    def _close_unbooted_pane(self, pane_info: dict, ags, fs) -> None:
        pn, nm, rp = _s(pane_info, "pane_id"), _s(pane_info, "name"), _s(pane_info, "cwd")
        if (not pn or not _is_sc(pane_info) or int(pane_info.get("turn") or 0) > 0
                or _s(pane_info, "agent_status") not in ("idle", "done", "error")):
            return
        if rp and any(r.open and r.scheduler == nm for r in _try(lambda: fs.latest_rows(rp), ())):
            return
        if self._scheduler_has_active_members(nm, pn, ags):
            return
        if self._exec(["hc", "kill", "--json", pn]).returncode == 0:
            self._exec(["hc", "rm", "--json", pn])
            _try(lambda: fs.release_claim(pn), None)
            self._snap and [self._snap.__setitem__(k, [x for x in self._snap[k] if _s(x, "pane_id") != pn])
                            for k in ("panes", "agents") if k in self._snap]

    def _sync_shared_done_child_label(self, cu: str, pid, ci: int, sm=None, *, force_check: bool = False) -> bool:
        """shared 子单合入父单发布分支完成后，将仍打开的子单标签切为「状态:待上线」（保留「子任务」，不覆写人工「等你处理」）。"""
        if _cget(_d(self.state.get("closed_origins")), cu) is not None:
            return False
        cur = self.labels_seen.get(cu) if _cget(_d(self.state.get("origins")), cu) is not None else None
        if cur is None:
            if not force_check and _isd(sm) and sm.get("ship_label_synced"):
                return False
            det = _try_api(self, f"projects/{pid}/issues/{ci}", None, err=f"shared child labels #{ci}")
            if not _isd(det):
                return False
            if det.get("state") != "opened":
                if _isd(sm) and not sm.get("ship_label_synced"):
                    sm["ship_label_synced"] = True
                    return True
                return False
            cur = det.get("labels") if isinstance(det.get("labels"), list) else []
        if WAITING_LABEL in cur:
            return False
        add, rm, nxt = GP.plan_stage_label_update(
            cur, READY_TO_SHIP_LABEL, ensure_type=False, remove_memo=False, keep_existing_stage=False)
        if not (add or rm):
            if _isd(sm) and not sm.get("ship_label_synced"):
                sm["ship_label_synced"] = True
                return True
            return False
        if _guard(lambda: (_put_labels(self, f"projects/{pid}/issues/{ci}", add=add, remove=rm), True)[1],
                  f"shared child labels #{ci}", False):
            self.labels_seen[cu] = list(nxt)
            _isd(sm) and sm.__setitem__("ship_label_synced", True)
            return True
        return False

    def _sync_parent_running_stage(self, parent_url: str, po: dict, repo: str, task: str) -> None:
        if po.get("state") == "closed":
            return
        if repo and task:
            st_txt = _try(lambda: (Path(repo) / ".hwf/tmp" / task / "STATE.md").read_text("utf-8"), "")
            if st_txt and not is_no_user_todo(read_state_top(st_txt).get("待用户事项", "")):
                return
        base = _ep(po)
        cur = po["labels"] if po.get("labels") is not None else self.labels_seen.get(parent_url)
        if cur is None:
            det = _try_api(self, base, err=f"parent labels {parent_url}")
            if not _isd(det) or det.get("state") == "closed" or not isinstance(det.get("labels"), list):
                return
            cur = det["labels"]
        add, rm, nxt = GP.plan_stage_label_update(
            cur, GP.DEV_STAGE_LABEL, ensure_type=True, remove_memo=True, keep_existing_stage=False)
        if (add or rm) and _guard(lambda: (_put_labels(self, base, add=add, remove=rm), True)[1],
                                  f"parent labels {parent_url}", False):
            self.labels_seen[parent_url] = list(nxt)

    def _child_delivery_info(self, cu: str, o: dict | None, iss: dict | None, *, fallback_repo: str = "") -> dict:
        """读取子单最新 delivery-done 记录（链接、MR、锚点），用于父单统一验收汇总唤醒。"""
        crepo = _s(_d(o), "repo") or fallback_repo
        tids = list(task_id_candidates(cu)) if cu else []
        if o and (dt := _def_tid(o)) and dt not in tids:
            tids.append(dt)
        latest = None
        if crepo:
            for tid in tids:
                nf = Path(crepo) / ".hwf/tmp" / tid / "notes.jsonl"
                if not nf.is_file():
                    continue
                for row in read_jsonl(nf):
                    if row.get("kind") == "delivery-done":
                        latest = row
                if latest is not None:
                    break
        if _isd(latest):
            lnk = _s(latest, "link") or cu
            dm = _d(latest.get("delivery_meta"))
            mrs = [str(u) for u in (dm.get("mr_urls") or ()) if str(u).strip()]
            anchor = _s(latest, "link") or _s(latest, "at") or _s(latest, "delivery_key")
            return {"link": lnk, "mr_urls": mrs, "anchor": anchor}
        lni = _d(o).get("last_note_id") if o else None
        upd = _s(_d(iss), "updated_at")
        anchor = f"note:{lni}" if lni else (f"upd:{upd}" if upd else "ship")
        return {"link": cu, "mr_urls": [], "anchor": anchor}

    def orchestrate_split_plans(self) -> int:
        st, og, subs, raw_c = self.state, self.state["origins"], self.state["subtasks"], []
        if (rp := _sdir() / "split-plans.json").is_file():
            for pu, it in read_json_dict(rp).items():
                if _isd(it):
                    rp_s = (_s(it, "progress_file") or _s(it, "progress_path")).strip()
                    raw_c.append((p, str(pu), _s(it, "repo"), _s(it, "task"))) if (
                        rp_s and (p := Path(rp_s)).is_file()) else _unreg_split(str(pu))
        raw_c += [(p, u, str(o["repo"]), tid) for u, o in og.items()
                  if _isd(o) and not o.get("is_subtask") and o.get("repo") and (tid := _def_tid(o))
                  and (p := Path(str(o["repo"])) / ".hwf/tmp" / tid / "progress.json").is_file()]
        plans, chg, act, mr_c, ex_c, pkg_c, unbooted = [], False, 0, {}, {}, {}, []
        fs, now = find_scheduler_module(), float(self.now())
        for path, pu, repo, tk in list({str(c[0]): c for c in reversed(raw_c)}.values())[::-1]:
            rt = _try(lambda p=path: p.read_text("utf-8"), "")
            pl = _try(lambda r=rt: json.loads(r), None) if rt else None
            if not _isd(pl) or not pl.get("approved_by") or len(pl.get("steps") or ()) < 2:
                continue
            cp = _canon(_s(pl, "issue", pu))
            if (o := _cget(og, cp)) is None:
                if (co := _cget(_d(st.get("closed_origins")), cp)) is not None:
                    bo, bs = len(og), len(subs)
                    cn, ok = self._close_shared_subtasks_for_parent(cp, co, pl)
                    if cn or len(og) != bo or len(subs) != bs:
                        chg, act = True, act + max(1, cn)
                    if ok:
                        chg, act = (_clear_fails(self, cp) or chg), act + int(_unreg_split(cp))
                    continue
                if not ((pj := _proj_of(cp)) and (m := re.search(r"/-/(?:issues|work_items)/(\d+)", cp)) and repo):
                    continue
                o = _mk_origin(pj, _q(pj), int(m[1]), repo, next(iter(self.allowed), ""), mode=DELIVER, notify=QUIET)
            for k, v in (("issue", cp), ("repo", repo or _s(o, "repo")), ("task", tk or _def_tid(o) or "")):
                pl.setdefault(k, v)
            dirty, upds = False, []
            for idx, sp in enumerate(pl["steps"], 1):
                sv, rc, ci = _s(sp, "state", "pending"), _s(sp, "child_url").strip(), self._step_child_iid(sp)
                tgt = self._step_target(o, pl, sp)
                eff_rm = "shared" if (_s(pl, "release_mode", "shared") == "shared" and tgt["same_project"]) else "independent"
                sk = next((k for k in (rc, _canon(rc) if rc else "") if k and k in subs), "") or next(
                    (k for k, m in subs.items() if ci is not None and _canon(_s(_d(m), "parent_url")) == cp
                     and str(_d(m).get("child_iid")) == str(ci)
                     and (not _s(_d(m), "project") or _s(_d(m), "project").lower() == tgt["project"].lower())), "")
                sm = subs.get(sk) if sk else None
                cu_step = _canon(rc or sk or (f"{tgt['base']}/-/issues/{ci}" if ci is not None else ""))
                if sv == "done":
                    chg = _clear_fails(self, cp, idx) or chg
                    was_not_done = _isd(sm) and sm.get("status") != "done"
                    if was_not_done:
                        sm["status"], chg, act = "done", True, act + 1
                    if eff_rm == "shared" and ci is not None and cu_step:
                        if self._sync_shared_done_child_label(cu_step, tgt["project_id"], ci, sm, force_check=was_not_done):
                            chg, act = True, act + 1
                elif sv == "running" and self._step_merged_in_gitlab(o, pl, sp, mr_c):
                    fk = "merged_to_release" if eff_rm == "shared" else "merged_to_main"
                    sp.update({"state": "done", "status": "已完成", fk: True})
                    upds.append({
                        "kind": "mark_done", "step_index": idx, "title": sp.get("title"), "child": ci,
                        **({"child_url": cu_step} if cu_step else {}),
                        **({"project": tgt["project"]} if not tgt["same_project"] else {}),
                        fk: True,
                    })
                    _isd(sm) and sm.__setitem__("status", "done")
                    if eff_rm == "shared" and ci is not None and cu_step:
                        self._sync_shared_done_child_label(cu_step, tgt["project_id"], ci, sm, force_check=True)
                    _clear_fails(self, cp, idx)
                    cref = f"#{ci}" if tgt["same_project"] else f"{tgt['project']}#{ci}"
                    log(f"split-plan parent #{o['iid']} step {idx} ({cref}) marked done ({fk})")
                    chg = dirty = True
                    act += 1
                elif sv == "running":
                    ctk = _def_tid({"project": tgt["project"], "iid": ci}) if ci is not None else ""
                    srepo = self._step_repo(o, tgt, clone=False)
                    if ctk and srepo and self._subtask_booted(srepo, ctk, fs):
                        chg = _clear_fails(self, cp, idx) or chg
                    else:
                        chg = _clear_fails(self, cp, idx, keep_stages=("boot",)) or chg
                        lt = float(_d(sm).get("launched_at") or st["launched_at"].get(ctk) or 0.0) if ctk else 0.0
                        if ci is not None and ctk and lt > 0 and now - lt >= SUBTASK_DEAD_PANE_GRACE_S:
                            cu = _canon(rc or sk or f"{tgt['base']}/-/issues/{ci}")
                            unbooted.append((path, pl, o, sp, sm, idx, int(ci), cu, ctk, tgt, srepo))
            plans.append((path, pl, o, rt, dirty, upds))
        if not plans:
            chg and save_state(st)
            return act
        if unbooted and (ags := _tail_panes(self, agents_only=True)) is not None:
            for pp, pl, po, sp, sm, idx, ci, cu, ctk, tgt, srepo in unbooted:
                reason, bad_pane = self._subtask_boot_issue(po, sp, sm, ctk, ci, ags, fs, now, step_repo=srepo)
                if not reason:
                    continue
                cp, fkey = _canon(_s(pl, "issue")), f"{_canon(_s(pl, 'issue'))}#{idx}"
                pv = _d(st["split_step_failures"].get(fkey))
                if pv.get("stage") == "boot" and pv.get("escalated_at"):
                    continue
                if pv.get("stage") == "boot" and int(pv.get("count") or 0) >= 1:
                    # 自动重试 1 次后仍未建档开工，直接熔断并升级父调度者，避免在账号/网络故障期无限刷窗格。
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx, "boot", reason))
                    chg = True
                    continue
                pid = tgt["project_id"]
                if _isd(ciss := _try_api(self, f"projects/{pid}/issues/{ci}")) and ciss.get("state") == "closed":
                    continue
                _record_step_fail(self, po, pl, pp, sp, idx, "boot", reason)
                bad_pane and self._close_unbooted_pane(bad_pane, ags, fs)
                rm, pi = ("shared" if (_s(pl, "release_mode", "shared") == "shared" and tgt["same_project"]) else "independent"), po["iid"]
                lrepo = srepo or self._step_repo(po, tgt, clone=True)
                if not lrepo:
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx, "boot",
                                                 f"{reason}; no local repo for {tgt['project']}"))
                    chg = True
                    continue
                co = og.setdefault(cu, _mk_origin(
                    tgt["project"], pid, ci, str(lrepo),
                    po.get("initiator") or next(iter(self.allowed), ""), mode=DELIVER, notify=po.get("notify", QUIET),
                    model=po.get("model", ""), thinking=po.get("thinking", ""), is_subtask=True, parent_url=cp,
                    parent_iid=pi, parent_task=_s(pl, "task"), release_mode=rm, step_index=idx, step_title=_s(sp, "title")))
                _, pt = _subtask_prompt(po, pl, pp, sp, idx, ci, cu, step_project=tgt["project"], main_branch=tgt["main_branch"])
                st["launched_at"].pop(ctk, None)
                st.setdefault("launch_targets", {}).pop(ctk, None)
                self._last_launch = {}
                try:
                    ok, lerr = self.launch(str(lrepo), pt, _def_tid(co) or cu, cu), ""
                except InboxError as exc:
                    ok, lerr = _log_ret(f"relaunch child #{ci}: {exc}", False), str(exc)
                if ok:
                    rec = subs.get(cu) if _isd(subs.get(cu)) else {
                        "parent_url": cp, "parent_iid": pi, "child_iid": ci, "step_index": idx, "release_mode": rm,
                        "project": tgt["project"],
                    }
                    for k in ("pane_id", "scheduler", "launch_target"):
                        rec.pop(k, None)
                    rec.update(status="running", launched_at=float(self.now()), project=tgt["project"], **self._last_launch)
                    subs[cu] = rec
                    log(f"relaunched unbooted child #{ci} (parent #{pi} step {idx}): {reason}")
                    chg, act = True, act + 1
                else:
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx, "boot",
                                                 f"{reason}; relaunch failed: {lerr or f'launch #{ci} False'}"))
                    chg = True
        global_slots, plan_slots, child_iss_c = 0, {}, {}
        for cu, m in list(subs.items()):
            if _d(m).get("status") != "running" or not (o := og.get(cu)):
                continue
            iss = _try_api(self, _ep(o))
            if _isd(iss):
                child_iss_c[_canon(cu)] = iss
            lbs = set(iss.get("labels") or ()) if _isd(iss) else set()
            if (not _isd(iss)) or (iss.get("state") != "closed" and not (lbs & {READY_TO_SHIP_LABEL, WAITING_LABEL})):
                global_slots += 1
                if cpu := _canon(_s(_d(m), "parent_url") or _s(o, "parent_url")):
                    plan_slots[cpu] = plan_slots.get(cpu, 0) + 1
        for pp, pl, po, rt, dirty, upds in plans:
            nat, pak, steps = None, None, pl["steps"]
            plan_cap = max(1, int(pl.get("max_concurrency") or self.max_active_subtasks))
            done_s = {i for i, s in enumerate(steps, 1) if _s(s, "state") == "done"}
            pu, rm, mb, pi = _s(pl, "issue"), _s(pl, "release_mode", "shared"), _s(pl, "main_branch", "main"), po["iid"]
            p_key = _canon(pu)
            p_slots, launched_any = plan_slots.get(p_key, 0), False
            for idx, sp in enumerate(steps, 1):
                if _s(sp, "state", "pending") != "pending" or not all(int(d) in done_s for d in (sp.get("blocked_by") or ())):
                    continue
                if not self._step_packages_ready(po, pl, sp, pkg_c):
                    continue
                if global_slots >= self.max_active_subtasks or p_slots >= plan_cap:
                    break
                tgt = self._step_target(po, pl, sp)
                eff_rm = "shared" if (rm == "shared" and tgt["same_project"]) else "independent"
                if not tgt["same_project"]:
                    self._ensure_cross_repo_platform_ready(tgt["project"], tgt["project_id"])
                try:
                    ci, cu = self._ensure_child_issue(po, pl, sp, idx, existing_subtasks_cache=ex_c)
                except (DuplicateSubtaskError, InboxError) as exc:
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx,
                                                 "duplicate" if isinstance(exc, DuplicateSubtaskError) else "create", str(exc)))
                    chg = True
                    continue
                lrepo = self._step_repo(po, tgt, clone=True)
                if lrepo and not tgt["same_project"]:
                    self._ensure_cross_repo_platform_ready(tgt["project"], tgt["project_id"], str(lrepo))
                if not lrepo:
                    upds.append({"kind": "created", "step_index": idx, "title": sp.get("title"), "child": ci,
                                 "child_url": cu, **({"project": tgt["project"]} if not tgt["same_project"] else {})})
                    dirty = chg = True
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx, "launch",
                                                 f"no local repo for {tgt['project']}"))
                    continue
                cmeta = _d(self._last_child_meta)
                cpid = cmeta.get("project_id") or tgt["project_id"]
                clni = int(cmeta.get("last_note_id") or 0)
                co = og.setdefault(cu, _mk_origin(
                    tgt["project"], cpid, ci, str(lrepo),
                    po.get("initiator") or next(iter(self.allowed), ""), last_note_id=clni,
                    mode=DELIVER, notify=po.get("notify", QUIET),
                    model=po.get("model", ""), thinking=po.get("thinking", ""), is_subtask=True, parent_url=pu,
                    parent_iid=pi, parent_task=_s(pl, "task"), release_mode=eff_rm, step_index=idx, step_title=_s(sp, "title")))
                _, pt = _subtask_prompt(po, pl, pp, sp, idx, ci, cu, step_project=tgt["project"], main_branch=tgt["main_branch"])
                self._last_launch = {}
                try:
                    ok, lerr = self.launch(str(lrepo), pt, _def_tid(co) or cu, cu), ""
                except InboxError as exc:
                    ok, lerr = _log_ret(f"launch child #{ci}: {exc}", False), str(exc)
                upds.append({"kind": "launched" if ok else "created", "step_index": idx,
                             "title": sp.get("title"), "child": ci, "child_url": cu,
                             **({"project": tgt["project"]} if not tgt["same_project"] else {})})
                dirty = chg = True
                if ok:
                    sp.update(state="running", status="进行中")
                    subs[cu] = {"parent_url": pu, "parent_iid": pi, "child_iid": ci, "step_index": idx,
                                "release_mode": eff_rm, "project": tgt["project"], "status": "running",
                                "launched_at": float(self.now()), **self._last_launch}
                    self.promote_watched_active(cu)
                    _clear_fails(self, pu, idx)
                    global_slots, p_slots, act = global_slots + 1, p_slots + 1, act + 1
                    plan_slots[p_key] = p_slots
                    launched_any = True
                    cref = f"#{ci}" if tgt["same_project"] else f"{tgt['project']}#{ci}"
                    log(f"split-plan parent #{pi} launched step {idx} ({cref}, {eff_rm}, slots={p_slots}/{plan_cap})")
                else:
                    act += int(_record_step_fail(self, po, pl, pp, sp, idx, "launch", lerr or f"launch #{ci} False"))
            for idx, sp in enumerate(steps, 1):
                if _s(sp, "state") != "running" or (ci := self._step_child_iid(sp)) is None:
                    continue
                tgt = self._step_target(po, pl, sp)
                cu = _canon(_s(sp, "child_url") or f"{tgt['base']}/-/issues/{ci}")
                ciss = child_iss_c.get(cu)
                if ciss is None:
                    ciss = _try_api(self, f"projects/{tgt['project_id']}/issues/{ci}", None)
                    if _isd(ciss):
                        child_iss_c[cu] = ciss
                if not (_isd(ciss) and ciss.get("state") == "opened"):
                    continue
                lbs, cur_st = set(ciss.get("labels") or ()), _s(sp, "status").strip()
                live_st = (
                    "等你处理" if WAITING_LABEL in lbs
                    else ("待上线" if READY_TO_SHIP_LABEL in lbs else "进行中")
                )
                if live_st != cur_st and (live_st in ("待上线", "等你处理") or cur_st in ("", "未开始", "待上线", "等你处理")):
                    sp["status"] = live_st
                    upds.append({
                        "kind": "status", "step_index": idx, "title": sp.get("title"), "child": ci,
                        **({"child_url": cu} if cu else {}),
                        **({"project": tgt["project"]} if not tgt["same_project"] else {}),
                        "status": live_st,
                    })
                    cref = f"#{ci}" if tgt["same_project"] else f"{tgt['project']}#{ci}"
                    log(f"split-plan parent #{pi} step {idx} ({cref}) status -> {live_st}")
                    dirty, act = True, act + 1
            if steps and all(_s(s, "state") == "done" for s in steps) and not pl.get("parent_notified_at"):
                def _step_ref(s: dict) -> str:
                    stgt = self._step_target(po, pl, s)
                    return f"#{s.get('child')}" if stgt["same_project"] else f"{stgt['project']}#{s.get('child')}"
                sm = "\n".join(f"- 子{i}（{_step_ref(s)}）{s.get('title')}：已完成" for i, s in enumerate(steps, 1))
                wk = (f"[子任务全部就绪] 父单 #{pi} 全部 {len(steps)} 个子单已合入 release-{pi}：\n{sm}\n"
                      f"请合入 develop 全链路真机录屏验收、release-check 与跨子单独立性校验，开 release-{pi} → {mb} MR。"
                      if rm == "shared" else
                      f"[子任务全部上线] 父单 #{pi} 全部 {len(steps)} 个独立子单均已合入 {mb}：\n{sm}\n"
                      f"请汇总结果并请用户确认关闭父单（收到确认后在父单执行 wrapup.py --close-request 将自动联动关闭全部已完成子单）。")
                if _guard(lambda: self.deliver(_s(pl, "repo") or _s(po, "repo"), pu, wk, DELIVER), f"wake #{pi}") is not None:
                    nat = pl["parent_notified_at"] = iso_utc(self.now())
                    log(f"split-plan parent #{pi} woken ({rm}, all {len(steps)} steps done)")
                    dirty, act = True, act + 1
            elif steps and not launched_any:
                # 当前批次全部可运行 independent 子单均已交卷进入「状态:待上线」且无未阻塞待拉起步骤时，唤醒父单统一向用户汇总验收。
                run_steps = [(i, s) for i, s in enumerate(steps, 1) if _s(s, "state") == "running"]
                has_unblocked_pending = any(
                    _s(s, "state", "pending") == "pending"
                    and all(int(d) in done_s for d in (s.get("blocked_by") or ()))
                    for s in steps
                )
                if run_steps and not has_unblocked_pending:
                    delivered_rows, wave_parts, all_ready = [], [], True
                    for idx, sp in run_steps:
                        tgt = self._step_target(po, pl, sp)
                        eff_rm = "shared" if (rm == "shared" and tgt["same_project"]) else "independent"
                        ci = self._step_child_iid(sp)
                        if eff_rm != "independent" or ci is None:
                            all_ready = False
                            break
                        cu = _canon(_s(sp, "child_url") or f"{tgt['base']}/-/issues/{ci}")
                        co = _cget(og, cu)
                        ciss = child_iss_c.get(cu)
                        if ciss is None:
                            ciss = _try_api(self, f"projects/{tgt['project_id']}/issues/{ci}", None)
                            if _isd(ciss):
                                child_iss_c[cu] = ciss
                        lbs = set(ciss.get("labels") or ()) if _isd(ciss) else set()
                        if not _isd(ciss) or ciss.get("state") != "opened" or READY_TO_SHIP_LABEL not in lbs or WAITING_LABEL in lbs:
                            all_ready = False
                            break
                        srepo = _s(_d(co), "repo") or self._step_repo(po, tgt, clone=False) or ""
                        dinfo = self._child_delivery_info(cu, co, ciss, fallback_repo=srepo)
                        ref = f"#{ci}" if tgt["same_project"] else f"{tgt['project']}#{ci}"
                        mr_hint = (f" | MR: {', '.join(dinfo['mr_urls'])}" if dinfo["mr_urls"] else "")
                        delivered_rows.append(f"- 子{idx}（{ref}）{sp.get('title')}：{dinfo['link']}{mr_hint}")
                        wave_parts.append(f"{idx}:{ref}:{dinfo['anchor']}")
                    if all_ready and wave_parts:
                        wkey = "|".join(wave_parts)
                        if wkey != _s(pl, "parent_acceptance_notified_key"):
                            pending_blocked = [i for i, s in enumerate(steps, 1) if _s(s, "state", "pending") == "pending"]
                            stage_note = (
                                f"\n（后续尚有依赖本批合入主分支后自动解锁的子单：{', '.join(f'子{i}' for i in pending_blocked)}，请在父单写明合并顺序。）"
                                if pending_blocked else ""
                            )
                            wk = (
                                f"[子任务待父单统一验收] 父单 #{pi} 当前批次全部 {len(delivered_rows)} 个子单已交卷待上线：\n"
                                + "\n".join(delivered_rows)
                                + stage_note
                                + "\n请立即读取上述子单交卷评论，将各子单的验收标准对账表、真机录屏/测试链接与待合 main MR 合并汇总为一条父单评论"
                                "（用 task-record.py note --kind answer），让用户只在父单即可完成全部验收并决定合并，无需逐个打开子单查看。"
                            )
                            if _guard(lambda: self.deliver(_s(pl, "repo") or _s(po, "repo"), pu, wk, DELIVER),
                                      f"wake-accept #{pi}") is not None:
                                pak = pl["parent_acceptance_notified_key"] = wkey
                                log(f"split-plan parent #{pi} woken for batch acceptance ({len(delivered_rows)} child(ren): {wkey})")
                                dirty, act = True, act + 1
            if dirty:
                sv = self._save_progress_plan(
                    pp, pl, orig_raw=rt, step_updates=upds,
                    set_parent_notified_at=nat, set_parent_acceptance_key=pak,
                )
                if (sr := _s(sv, "repo")) and (st_t := _s(sv, "task")) and (si := _s(sv, "issue")):
                    _py(self, TASK_RECORD, "progress", "--repo", sr, "--task", st_t, "--issue", si)
                if launched_any:
                    self._sync_parent_running_stage(p_key, po, _s(sv, "repo") or _s(po, "repo"), _s(sv, "task") or _def_tid(po))
        chg and save_state(st)
        return act

    def _untracked_map(self) -> dict[str, Any]:
        raw = JSON_CACHE.get(STATE_PATH.with_name("untracked-issues.json"), default={}, copy=False)
        return raw if _isd(raw) else {}

    def sync_untracked(self) -> list[str]:
        st, raw = self.state, self._untracked_map()
        applied = st.setdefault("untracked_applied", {})
        chg, dropped = False, []
        active_canon: set[str] = set()
        for ru, meta in raw.items():
            if not _isd(meta):
                continue
            cu = _canon(ru)
            if not cu:
                continue
            active_canon.add(cu)
            uat = float(meta.get("untracked_at") or 0.0)
            if uat <= float(applied.get(cu) or 0.0):
                continue
            if _drop_urls(
                self, cu, "origins", "watched_issues", "followed", "subtasks", "launch_targets",
                "closed_origins", "closed_watched",
            ):
                dropped.append(cu)
                log(f"untracked: {cu}")
            applied[cu] = uat
            chg = True
        for k in [k for k in list(applied) if _canon(k) not in active_canon]:
            applied.pop(k, None)
            chg = True
        chg and save_state(st)
        return dropped

    def poll(self) -> None:
        if not self.me:
            u = self.api("user")
            self.me, self.me_id = u["username"], (u["id"] if _isi(u.get("id")) else self.me_id)
        self.notify_protocol_change()
        self.sync_untracked()
        self._deferred_notes = set()
        err = None
        try:
            self.track_reopened()
            for td in self.poll_api("todos?state=pending&type=Issue&per_page=100"):
                au, pj = _d(td.get("author")), td["project"]["path_with_namespace"]
                ac = _s(au, "username")
                ok = (ac != self.me and self.is_project_allowed(pj)) if self.dynamic_projects else (
                    ac in self.allowed and pj in self.projects)
                if self.is_ignored_actor(au) or not ok:
                    continue
                _d(td.get("target")).get("state") == "opened" and _restore_reopened(
                    self, _canon(td["target_url"]), issue=_d(td.get("target")), notify=False,
                )
                act = td["action_name"]
                act == "assigned" and _start_origin(self, td, body_mention=False)
                act in ("mentioned", "directly_addressed") and self.handle_mention(td)
            self.sync_proactive_followed()
            self.poll_followed((self.poll_origins(), self.orchestrate_split_plans())[0])
        except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            err = exc
        finally:
            self._deferred_notes = None
        if err is None or not PB.is_server_overload_error(err):
            try:
                self.poll_user_items()
            except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                err = err or exc
        if err is not None:
            raise err
        self.prune_closed_watched(time.time())
        self.auto_analyze_standby()
        self._snap = {}
        try:
            self.reap_idle_schedulers()
            if not (self.max_idle_schedulers_per_repo == 0 and _in_grace(self, float(self.now()))):
                self.rotate_oversized_idle_schedulers()
            self.auto_clear_long_schedulers()
            self.recover_errored_schedulers()
        finally:
            self._snap = None
        self.maybe_clean_tmp(time.time())


def parse_dialog(screen: str):
    lns = [ln.strip().strip("│┃").strip() for ln in screen.splitlines()]
    if (last := next((i for i in range(len(lns) - 1, -1, -1) if _RX["opt"].match(lns[i])), None)) is None:
        return None
    st = next((i + 1 for i in range(last - 1, -1, -1) if not lns[i] or _RX["rule"].match(lns[i])), 0)
    blk = lns[st : last + 1]
    if any(_RX["chk"].match(ln) for ln in blk):
        return None
    f = next(i for i, ln in enumerate(blk) if _RX["opt"].match(ln))
    q = blk[:f]
    if not q:
        t = next((i for i in range(st - 1, -1, -1) if not (lns[i] and _RX["rule"].match(lns[i]))), -1)
        while t >= 0 and lns[t] and not _RX["rule"].match(lns[t]) and len(q) < 4:
            q.insert(0, lns[t])
            t -= 1
    opts, cur, nums = [], 0, []
    for ln in blk[f:]:
        if m := _RX["opt"].match(ln):
            cur = len(opts) if m["cursor"] else cur
            m["num"] and nums.append(int(m["num"]))
            opts.append({"label": (lb := m["label"]), "detail": "", "typing": bool(_RX["type"].search(lb))})
        else:
            opts[-1]["detail"] = f"{opts[-1]['detail']} {ln}".strip()
    if len(opts) < 2 or (nums and nums != list(range(1, len(opts) + 1))):
        return None
    txt = " ".join(q)
    return {"question": txt, "options": opts, "cursor": cur,
            "fingerprint": json.dumps([txt, [o["label"] for o in opts]], ensure_ascii=False)}


def previous_stage(events):
    lo = bw = None
    for ev in sorted(events, key=lambda e: (e.get("created_at") or "", e.get("id") or 0)):
        if (nm := _s(_d(ev.get("label")), "name")).startswith(STAGE_PREFIX) and ev.get("action") == "add":
            bw, lo = (lo, lo) if nm == WAITING_LABEL else (bw, nm)
    return bw


def find_scheduler_module():
    global _FIND_SCHEDULER
    if _FIND_SCHEDULER is None:
        _FIND_SCHEDULER = load_script("find-scheduler.py", module_name="find_scheduler")
    return _FIND_SCHEDULER


parse_time = lambda text: float(parse_iso_ts(text) or 0.0)
load_json = lambda path, default: read_json(path, default=default, strict=True)
save_state = lambda state: atomic_write_json(STATE_PATH, state, compact=True)


def load_config(shared_path=CONFIG_PATH, local_path=LOCAL_CONFIG_PATH):
    if (sh := load_json(shared_path, None)) is None:
        return None
    loc = load_json(local_path, {})
    ps = dict(loc.get("projects", {}))
    ig = sorted({str(u).strip() for src in (sh.get("ignored_actors") or (), loc.get("ignored_actors") or ())
                 if isinstance(src, list) for u in src if str(u).strip()})
    ret_cfg = {
        **(sh.get("retrospect") if isinstance(sh.get("retrospect"), dict) else {}),
        **(loc.get("retrospect") if isinstance(loc.get("retrospect"), dict) else {}),
    }
    mg = {**sh, **{k: v for k, v in loc.items() if k not in ("projects", "retrospect")}, "local_projects": dict(ps),
          **({"retrospect": ret_cfg} if ("retrospect" in sh or "retrospect" in loc) else {}),
          **({"ignored_actors": ig} if ("ignored_actors" in sh or "ignored_actors" in loc) else {})}
    if "projects" not in sh or sh.get("projects") in (None, []):
        return {**mg, "dynamic_projects": True, "projects": dict(ps)}
    w = sh.get("projects", [])
    ps, w = ({**w, **ps}, list(w)) if isinstance(w, dict) else (ps, w)
    [log(f"skip {p}: no local repo in {local_path.name}") for p in w if p not in ps]
    return {**mg, "dynamic_projects": False, "projects": {p: ps[p] for p in w if p in ps}}


def watched_scripts(base_dir=None) -> tuple[Path, ...]:
    root = base_dir or Path(__file__).resolve().parent
    core = tuple(sorted((root / "hwf_core").glob("*.py"))) if (root / "hwf_core").is_dir() else ()
    return tuple(root / n for n in (
        "gitlab-inbox.py", "herdr_runtime.py", "start-scheduler.py", "active_locks.py", "gitlab_projects.py",
        "find-scheduler.py", "proactive.py", "retrospect.py", "jev_client.py", "jev_gates.py",
        "poll_backoff.py", "role_config.py", "update-runtime.py", "verify-sync.py", "team_memory_sync.py",
        "init-project.py")) + core


def reload_targets(base_dir=None) -> tuple[tuple[Path, tuple[str, ...]], ...]:
    root = base_dir or Path(__file__).resolve().parent
    return (
        (root / "gitlab-inbox.py", ("Inbox.poll", "main", "load_config", "watched_scripts")),
        (root / "find-scheduler.py", ("owner_of",)),
        (root / "proactive.py", ("Scout.tick_in_background",)),
        (root / "retrospect.py", ("Retrospect.tick_in_background",)),
        (root / "start-scheduler.py", ("main",)),
        (root / "update-runtime.py", ("AutoUpdater.tick_in_background", "auto_update_tick")),
        (root / "verify-sync.py", ("VerifyBaseSyncer.tick_in_background", "pull_bases", "push_bases")),
        (root / "team_memory_sync.py", ("TeamMemorySyncer.tick_in_background", "pull_team_memory", "push_team_memory")),
    )


def reloadable_changes(baseline, paths, *, verify=(), lock_path=None) -> list[Path]:
    return _core_reloadable_changes(baseline, paths, verify=verify, logger=log, lock_path=lock_path)


def main(argv=None) -> int:
    global _EVENT_LOG_PATH
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--once", action="store_true", help="run a single polling round")
    args, watched = p.parse_args(argv), watched_scripts()
    base = snapshot_mtimes(watched)
    if (cfg := load_config()) is None:
        return print(f"missing config {CONFIG_PATH}", file=sys.stderr) or 1
    if not args.once:
        _EVENT_LOG_PATH = STATE_PATH.parent / "gitlab-inbox-events.log"
    try:
        with file_lock(STATE_PATH.with_name("gitlab-inbox.lock"), nonblocking=True):
            inbox, pls = Inbox(cfg, load_json(STATE_PATH, {})), []
            for k in (() if args.once else ("proactive", "retrospect", "update-runtime", "verify-sync", "team_memory_sync")):
                try:
                    mod = load_script(f"{k}.py", module_name=k.replace("-", "_"))
                    pl = ((mod.Scout({**cfg, **({"projects": [], "local_projects": dict(cfg.get("projects") or {})}
                                                if cfg.get("dynamic_projects") else {})})
                           if mod.RULES_PATH.exists() else log(f"proactive off: no {mod.RULES_PATH.name}"))
                          if k == "proactive" else
                          (mod.Retrospect(cfg) if _d(cfg.get("retrospect")).get("enabled", True) else log("retrospect off"))
                          if k == "retrospect" else
                          (mod.AutoUpdater(cfg, runtime=HWF_HOME, logger=log)
                           if _d(cfg.get("auto_update")).get("enabled", True) else log("auto-update off"))
                          if k == "update-runtime" else
                          (mod.VerifyBaseSyncer(cfg, logger=log)
                           if _d(cfg.get("verify_bases_sync")).get("enabled", True) else log("verify-sync off"))
                          if k == "verify-sync" else
                          mod.TeamMemorySyncer(cfg, logger=log))
                    pl is not None and pls.append(pl)
                except Exception as err:
                    log(f"{k} off: {err!r}")
            tr, biv = PollFailureTracker(), int(cfg.get("interval_seconds", 60))
            while True:
                t0, ok = time.monotonic(), False
                try:
                    inbox.poll()
                    ok = True
                    (rec := tr.record_success()) and log(rec)
                except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as err:
                    (n := tr.record_failure(err)) and log(n)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                if not any((t := getattr(pl, "_thread", None)) is not None and t.is_alive() for pl in pls) and (
                    chg := reloadable_changes(
                        base, watched, verify=reload_targets(), lock_path=STATE_PATH.with_name("updating.lock"),
                    )
                ):
                    log(f"reloading: {', '.join(x.name for x in chg)}")
                    os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
                [pl.tick_in_background() for pl in (pls if ok else ())]
                time.sleep(max(0.0, compute_poll_backoff(biv, tr.consecutive_failures) - (
                    time.monotonic() - t0 if ok else 0.0)))
    except BlockingIOError:
        log("gitlab-inbox already running, exiting")
        return 0


if __name__ == "__main__":
    sys.exit(main())
