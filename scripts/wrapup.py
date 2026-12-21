#!/usr/bin/env python3
"""交付收尾一条命令版：按 PROTOCOL.md 门槛 4 顺序收尾，全部通过才改 INDEX 为终态。"""

from __future__ import annotations

import argparse, json, os, re, subprocess, sys, time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import herdr_runtime as HR
from hwf_core.io import atomic_write_json, atomic_write_text, file_lock, load_script, read_json_dict
from hwf_core.proc import run_cmd
from hwf_core.state_docs import (
    INDEX_STORE, ISSUE_URL_RE, TOP_CLOSE as _TOP_CLOSE, TOP_OPEN as _TOP_OPEN,
    read_state_top, resolve_scheduler_identity, task_id_candidates,
)

_FS = load_script("find-scheduler.py", module_name="find_scheduler")
_MS = load_script("member-start.py", module_name="member_start")
_GP = load_script("gitlab_projects.py", module_name="gitlab_projects")
CLOSE_WAIT_S, Issue = 15, namedtuple("Issue", "url host project iid")
_rc = re.compile
_RX = {
    "mem": _rc(r"(i\d+|new)-[a-z0-9_-]+|delivery-(?!scheduler-)[a-z0-9_-]+"),
    "num": _rc(r"#(\d+)(?!\d)"),
    "orph": _rc(r"^(?:arch(?:-lite)?|precheck|code-review|test(?:-writer|-herdr)?|dev(?:-[a-z0-9]+)?)-.+?#(\d+)(?!\d)"),
    "wt": _rc(r"^(?:[A-Za-z][A-Za-z0-9]*[-_])*(?:issue-|i)?(\d+)(?:$|[-_])", re.I),
    "sub": _rc(r"<!--\s*hwf-kind:(answer|todo|risk|delivery-done|step-done)\s*-->"),
    "uf": _rc(r"<!--\s*hwf-kind:(answer|todo|risk|delivery-done)\s*-->"),
    "any": _rc(r"<!--\s*hwf-kind:([a-z-]+)\s*-->"),
    "top": _rc(r"(<!--\s*hwf:top[^>]*-->)\n?(.*?)\n?(<!--\s*/hwf:top\s*-->)", re.S),
    "btop": _rc(r"^-\s*(通知模式|当前阶段|下一动作|待用户事项|最近用户通知)[：:](.*)$"),
    "pline": _rc(r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:关联)?父单(?:\*\*)?\s*[：:]\s*(.+)$", re.M),
    "pref": _rc(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)(?!\d)"),
    "tp": _rc(r"\[\s*父\s*(?:([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)\s*)?#(\d+)(?!\d)"),
    "trel": _rc(r"[（(]\s*关联\s+([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)\s*[）)]"),
}
_C = {
    "cmds": frozenset("/status /new /clear /免打扰 /quiet /详尽 /verbose".split()),
    "pfx": ("已收到，已转交目标 issue", "已收到目标 issue", "开始跑交付流程", "**收尾回执**"),
    "snip": ("已切到免打扰模式", "已切到详尽模式", "已清空调度者上下文", "这个 issue 已经在交付流程中了", "现在没有对应的交付"),
    "fields": ("通知模式", "当前阶段", "下一动作", "待用户事项", "最近用户通知"),
}


class WrapupError(RuntimeError):
    pass


def _req(cond, msg: str) -> None:
    if not cond:
        raise WrapupError(msg)


_s = lambda d, k, fb="": str(d.get(k) or fb)
_q = lambda s: quote(str(s), safe="")
_ep = lambda iss, tail="": f"projects/{_q(iss.project)}/issues/{iss.iid}{tail}"
worktree_root = lambda: Path(os.environ.get("HWF_WORKTREE_ROOT") or Path.home() / ".herdr/worktrees").resolve()
_hc = lambda: os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"
get_terminal = lambda t: HR.get_terminal(t, binary=_hc(), timeout=30)
list_agents = lambda: HR.list_agents(binary=_hc(), detailed=True, timeout=30)
list_terminals = lambda *, all_states=False: HR.list_terminals(
    all_states=all_states, detailed=True, binary=_hc(), timeout=30)
app_tab_labels = HR.app_tab_labels
close_terminal = lambda t: HR.close_terminal(t, remove=True, binary=_hc(), timeout=30)
run = lambda argv, cwd=None, timeout=120: run_cmd(argv, cwd=cwd, timeout=timeout)
git = lambda path, *args: run(["git", "-C", path, *args])
run_script = lambda fn, *args: run([sys.executable, str(SCRIPTS / fn), *args], timeout=300)
pane_users = lambda panes, p: [
    pn.get("pane_id") for pn in panes
    if any((v := _s(pn, k)) and ((rp := os.path.realpath(v)) == p or rp.startswith(p + os.sep))
           for k in ("cwd", "foreground_cwd"))]
_path_hit = lambda txt, ndl: bool(
    ndl and txt and re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(ndl)}(?![A-Za-z0-9_.-])", txt))
_is_sub = lambda body, inc=True: bool((_RX["sub"] if inc else _RX["uf"]).search(body)) or (
    not _RX["any"].search(body) and bool(s := body.strip())
    and not (p := re.sub(r"^@\S+\s+", "", s)).startswith(_C["pfx"])
    and not any(sn in s for sn in _C["snip"])
    and not (p.startswith("目标 issue ") and ("会话状态：" in p or "的状态查询失败" in p)))


def _try(fn, fb=None, exc=Exception):
    try:
        return fn()
    except exc:
        return fb


_load_tab_labels = lambda: _try(app_tab_labels, {}, (RuntimeError, KeyError, TypeError, AssertionError, OSError))


def glab_api(host: str, method: str, path: str, *fields: str):
    argv = ["glab", "api", "--hostname", host, "-X", method, path, *(x for f in fields for x in ("--raw-field", f))]
    r = _GP.run_glab_api(
        argv, method=method, run=lambda c, **kw: run(c, timeout=int(kw.get("timeout", 60))), timeout=60)
    _req(r.returncode == 0, f"glab api {method} {path} 失败：{r.stderr.strip() or r.stdout.strip()}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def parse_issue(url: str):
    _req(m := ISSUE_URL_RE.match(url or ""), f"--issue 不是 GitLab issue 链接：{url}")
    return Issue(url.split("#", 1)[0], m["host"], m["project"], m["iid"])


def current_scheduler(explicit) -> str:
    try:
        name, _ = resolve_scheduler_identity(
            explicit, pane_id=HR.current_terminal_id(), list_agents_fn=list_agents,
        )
    except ValueError as exc:
        raise WrapupError(str(exc)) from exc
    if explicit is not None and str(explicit).strip().strip("`").strip() not in ("", name):
        print(f"规范化调度者：{str(explicit).strip()} -> {name}", file=sys.stderr)
    return name


def resolve_task_id(repo: str, task: str, issue_url: str) -> str:
    ex = {r.task for r in _FS.read_index(repo)}
    if task not in ex and (iid := _FS.bare_issue_iid(task)) and (
        c := next((x for x in task_id_candidates(issue_url) if x.endswith(f"-{iid}") and x in ex), "")
    ):
        print(f"任务标识已规范化：{task} -> {c}", file=sys.stderr)
        return c
    return task


def latest_note_watermark(issue, *, exclude_note_ids=(), extra_cmds=(), max_pages=5):
    if not (me := _s(glab_api(issue.host, "GET", "user") or {}, "username")):
        return None
    excl, cmds = {int(n) for n in exclude_note_ids}, (_C["cmds"] | frozenset(extra_cmds) if extra_cmds else _C["cmds"])
    base, seen, lu, aid, ufid, ufat = _ep(issue, "/notes"), set(), None, 0, 0, ""
    for pg in range(1, max_pages + 1):
        q = f"{base}?sort=desc&per_page=100" + (f"&page={pg}" if pg > 1 else "")
        if not isinstance(notes := glab_api(issue.host, "GET", q), list) or not notes:
            break
        prev = len(seen)
        for it in sorted(notes, key=lambda n: int(n.get("id") or 0), reverse=True):
            if (nid := int(it.get("id") or 0)) <= 0 or nid in seen:
                continue
            seen.add(nid)
            if it.get("system") or not (au := _s(it.get("author") or {}, "username")):
                continue
            bd = _s(it, "body")
            if au == me:
                aid = max(aid, nid if _is_sub(bd) else 0)
                if _is_sub(bd, False) and nid > ufid:
                    ufid, ufat = nid, _s(it, "created_at")
            elif nid not in excl:
                if _GP.is_addressed_to_others(bd, me):
                    continue
                ps = bd.rstrip().rsplit("\n", 1)
                core = ps[0] if len(ps) == 2 and ps[-1].strip() in ("_（来自飞书）_", "_（来自飞书秘书）_") else bd
                ws = [w for w in core.split() if w.lower() != f"@{me}".lower()]
                if not (len(ws) == 1 and ws[0].lower() in cmds) and (lu is None or nid > int(lu.get("id") or 0)):
                    lu = it
        if lu is not None or ufid > 0 or len(notes) < 100 or len(seen) == prev:
            break
    return {
        "latest_user": lu,
        "latest_agent_id": aid,
        "latest_user_facing_agent_id": ufid,
        "latest_user_facing_agent_at": ufat,
    }


unanswered_user_note = lambda issue, *, exclude_note_ids=(): (
    wm["latest_user"]
    if (wm := latest_note_watermark(issue, exclude_note_ids=exclude_note_ids))
    and wm["latest_user"] and int(wm["latest_user"]["id"]) > int(wm["latest_agent_id"]) else None)


def check_close_request(issue, link: str) -> str:
    _req(m := re.fullmatch(r"(?P<issue>.+)#note_(?P<note>\d+)", link.strip()), f"--close-request 格式错：{link}")
    t = parse_issue(m["issue"])
    _req((t.host, t.project, t.iid) == (issue.host, issue.project, issue.iid), f"--close-request 不在 {issue.url}")
    me, note = _s(glab_api(issue.host, "GET", "user"), "username"), glab_api(issue.host, "GET", _ep(issue, f"/notes/{m['note']}"))
    au = _s(note.get("author") or {}, "username")
    _req(not note.get("system") and au and au != me, f"--close-request 须为用户评论（{au or '系统'}）：{link}")
    return au


def _child_key(project: str, iid: str | int, parent_project: str) -> str:
    p, pp, n = str(project or "").strip().strip("/"), str(parent_project or "").strip().strip("/"), str(int(iid))
    return n if (not p or p.lower() == pp.lower()) else f"{p}#{n}"


def _child_key_sort(key: str) -> tuple[int, str, int]:
    if "#" in key:
        p, n = key.rsplit("#", 1)
        return (1, p.lower(), int(n) if n.isdigit() else 0)
    return (0, "", int(key) if key.isdigit() else 0)


def _child_label(key_or_item) -> str:
    k = key_or_item["key"] if isinstance(key_or_item, dict) and key_or_item.get("key") else (
        key_or_item["iid"] if isinstance(key_or_item, dict) else str(key_or_item))
    return f"#{k}" if "#" not in k else k


def _parse_child_iids(raw_values, flag_name: str, *, default_project: str = "", host: str = "") -> set[str]:
    out: set[str] = set()
    for raw in raw_values or ():
        for tok in re.split(r"[\s,，]+", str(raw or "").strip()):
            if not tok:
                continue
            if um := ISSUE_URL_RE.fullmatch(tok):
                if host:
                    _req(um["host"].lower() == host.lower(), f"{flag_name} 域名不匹配：{tok}")
                out.add(_child_key(um["project"], um["iid"], default_project))
                continue
            if pm := re.fullmatch(r"([A-Za-z0-9_.\-/]+)#(\d+)", tok):
                _req(int(pm[2]) > 0, f"{flag_name} 编号格式错：{tok}")
                out.add(_child_key(pm[1], pm[2], default_project))
                continue
            iid = tok.lstrip("#")
            _req(iid.isdigit() and int(iid) > 0, f"{flag_name} 编号格式错：{tok}")
            out.add(str(int(iid)))
    return out


def _child_belongs_to_parent(item: dict, parent) -> bool:
    """判断 /links 返回的子任务（同仓或跨仓）是否明确归属当前父单，避免误拦仅作前置依赖的其他父单子任务。"""
    key = (parent.host.lower(), parent.project.lower(), str(parent.iid))
    declared: set[tuple[str, str, str]] = set()
    for m in _RX["pline"].finditer(_s(item, "description")):
        rhs = m[1].strip()
        if um := ISSUE_URL_RE.search(rhs):
            declared.add((um["host"].lower(), um["project"].lower(), um["iid"]))
        elif pm := _RX["pref"].search(rhs):
            declared.add((parent.host.lower(), pm[1].lower(), pm[2]))
        elif nm := _RX["num"].search(rhs):
            declared.add((parent.host.lower(), parent.project.lower(), nm[1]))
    if declared:
        return key in declared
    title = _s(item, "title")
    for tm in _RX["tp"].finditer(title):
        if (parent.host.lower(), (tm[1] or parent.project).lower(), tm[2]) == key:
            return True
    return any((parent.host.lower(), rm[1].lower(), rm[2]) == key for rm in _RX["trel"].finditer(title))


def fetch_parent_child_issues(issue, *, repo: str = "", task: str = "") -> list[dict]:
    """查询显式归属本父单的关联子任务（覆盖同仓与跨仓，先读 /links 再用 progress.json 兜底；子任务自身跳过）。"""
    cur = glab_api(issue.host, "GET", _ep(issue))
    _req(isinstance(cur, dict), f"读取 issue 详情失败：{issue.url}")
    cur_lbs = {str(lb).strip() for lb in (cur.get("labels") or ()) if str(lb).strip()}
    if _GP.SUBTASK_LABEL in cur_lbs:
        return []
    links = glab_api(issue.host, "GET", _ep(issue, "/links"))
    _req(isinstance(links, list), f"读取关联子单失败（/links 返回非列表）：{issue.url}")
    cur_pid = cur.get("project_id")
    children: dict[str, dict] = {}
    for li in links:
        if not isinstance(li, dict):
            continue
        lbs = {str(lb).strip() for lb in (li.get("labels") or ()) if str(lb).strip()}
        if _GP.SUBTASK_LABEL not in lbs:
            continue
        if wu := _s(li, "web_url"):
            m = ISSUE_URL_RE.match(wu)
            if not m or m["host"].lower() != issue.host.lower():
                continue
            cproj, ciid = m["project"].strip("/"), str(int(m["iid"]))
        else:
            if cur_pid is not None and li.get("project_id") is not None and li.get("project_id") != cur_pid:
                continue
            raw_i = li.get("iid")
            if not (isinstance(raw_i, int) or (isinstance(raw_i, str) and raw_i.isdigit())):
                continue
            cproj, ciid = issue.project, str(int(raw_i))
        same = cproj.lower() == issue.project.lower()
        if (same and ciid == str(issue.iid)) or not _child_belongs_to_parent(li, issue):
            continue
        ckey = _child_key(cproj, ciid, issue.project)
        children[ckey] = {
            "key": ckey, "iid": ciid, "project": cproj, "same_project": same,
            "state": _s(li, "state").lower() or "opened", "title": _s(li, "title"),
        }
    # 兜底补充 progress.json 登记但尚未建立 /links 的同仓或跨仓子单，避免 /links 缺失时漏关子单。
    if repo and task:
        plan = read_json_dict(Path(repo) / ".hwf/tmp" / task / "progress.json", strict=False)
        for sp in plan.get("steps") or ():
            if not isinstance(sp, dict):
                continue
            cproj, ciid = "", ""
            if scu := _s(sp, "child_url"):
                if um := ISSUE_URL_RE.match(scu):
                    if um["host"].lower() != issue.host.lower():
                        continue
                    cproj, ciid = um["project"].strip("/"), str(int(um["iid"]))
            if not ciid:
                ch = sp.get("child")
                if not (isinstance(ch, int) or (isinstance(ch, str) and ch.isdigit())):
                    continue
                ciid = str(int(ch))
                cproj = _s(sp, "project").strip("/") or issue.project
            same = cproj.lower() == issue.project.lower()
            if same and ciid == str(issue.iid):
                continue
            ckey = _child_key(cproj, ciid, issue.project)
            if ckey in children:
                continue
            try:
                det = glab_api(issue.host, "GET", f"projects/{_q(cproj)}/issues/{ciid}")
            except WrapupError as err:
                if _GP.is_gitlab_not_found_error(err):
                    continue
                raise
            if isinstance(det, dict):
                children[ckey] = {
                    "key": ckey, "iid": ciid, "project": cproj, "same_project": same,
                    "state": _s(det, "state").lower() or "opened", "title": _s(det, "title") or _s(sp, "title"),
                }
    return [children[k] for k in sorted(children, key=_child_key_sort)]


def _done_child_keys(repo: str, task: str, issue) -> set[str]:
    """返回 progress.json 中已完成（shared 已合 release / independent 已合 main）的子单键，关闭父单时默认随关。"""
    plan = read_json_dict(Path(repo) / ".hwf/tmp" / task / "progress.json", strict=False)
    if _s(plan, "release_mode").lower() not in ("shared", "independent"):
        return set()
    out: set[str] = set()
    for sp in plan.get("steps") or ():
        if not isinstance(sp, dict) or _s(sp, "state").lower() != "done":
            continue
        cproj, ciid = "", ""
        if scu := _s(sp, "child_url"):
            if um := ISSUE_URL_RE.match(scu):
                cproj, ciid = um["project"].strip("/"), str(int(um["iid"]))
        if not ciid:
            ch = sp.get("child")
            if isinstance(ch, int) or (isinstance(ch, str) and ch.isdigit()):
                ciid = str(int(ch))
                cproj = _s(sp, "project").strip("/") or issue.project
        if ciid:
            out.add(_child_key(cproj, ciid, issue.project))
    return out


_shared_done_child_iids = _done_child_keys


def plan_child_disposition(
    children: list[dict], close_ids: set[str], keep_ids: set[str], auto_close_ids: set[str] = frozenset(),
) -> tuple[list[dict], list[dict]]:
    if both := sorted(close_ids & keep_ids, key=_child_key_sort):
        raise WrapupError(f"子单不能同时指定关闭和保留：{'、'.join(_child_label(i) for i in both)}")
    by_id = {c.get("key") or c["iid"]: c for c in children}
    if unknown := sorted((close_ids | keep_ids) - set(by_id), key=_child_key_sort):
        raise WrapupError(f"以下编号不是当前父单的关联子单，拒绝处置：{'、'.join(_child_label(i) for i in unknown)}")
    open_ids = {k for k, c in by_id.items() if c.get("state") == "opened"}
    to_keep = open_ids & keep_ids
    to_close = (open_ids & close_ids) | ((open_ids & auto_close_ids) - keep_ids)
    if unresolved := sorted(open_ids - to_close - to_keep, key=_child_key_sort):
        lines = [f"  - {_child_label(i)} {by_id[i].get('title') or ''}".rstrip() for i in unresolved]
        sample_c = " ".join(f"--close-child {i}" for i in unresolved)
        sample_k = " ".join(f"--keep-child {i}" for i in unresolved)
        raise WrapupError(
            "父单下仍有未处置的打开子单，关闭前须显式表态：\n"
            + "\n".join(lines)
            + f"\n请按各子单实际去向补充参数后重跑：已随父单完成/取消用 {sample_c}；需暂缓保留用 {sample_k}"
        )
    return ([by_id[i] for i in sorted(to_close, key=_child_key_sort)],
            [by_id[i] for i in sorted(to_keep, key=_child_key_sort)])


def _close_single_issue(host: str, project: str, iid: str) -> None:
    ip = f"projects/{_q(project)}/issues/{iid}"
    glab_api(host, "PUT", ip, "state_event=close")
    det = glab_api(host, "GET", ip)
    _req((st_s := det.get("state")) == "closed", f"#{iid} 关闭后回读 state={st_s}")
    stale = [str(lb) for lb in (det.get("labels") or []) if str(lb).startswith(_GP.STAGE_PREFIX)]
    stale and glab_api(host, "PUT", ip, f"remove_labels={','.join(stale)}")


def _stop_svcs(wts, ports, dry: bool):
    if not wts and not ports:
        return True, "无 worktree，无需关闭", ""
    r = run_script("stop-test-services.py", *wts, *(f"--port={p}" for p in ports), *(["--dry-run"] if dry else []))
    out = r.stdout + r.stderr
    if dry:
        return True, "将执行 stop-test-services.py", out
    if r.returncode != 0:
        tail = "；".join(re.findall(r"^RESIDUE: (.+)$", out, re.M)) or out.strip()[-300:]
        return False, f"仍有残留：{tail}（退出码 {r.returncode}）", out
    cl = "、".join(f"pid {p}（端口 {pt or '无'}）"
                  for p, pt in re.findall(r"^stop: pid=(\d+) ports=\[([^\]]*)\]", out, re.M)) or "无在跑的服务"
    free = re.findall(r"^port (\d+) free", out, re.M)
    return True, f"已关闭 {cl}；{'端口回读 ' + '、'.join(free) + ' 全部空闲' if free else '无监听进程'}（退出码 0）", out


def pick_members(scheduler: str, iid: str, only_issue: bool, agents, registry, skip_panes, panes=None, problems=None):
    mine = [a for a in agents if a.get("name") == scheduler]
    tabs = {str(t) for t in ([a.get("tab_id") for a in mine] + [
        e.get("tab_id") for e in registry.values() if isinstance(e, dict) and e.get("scheduler") == scheduler]) if t}
    sp, sw = ({str(a[k]) for a in mine if a.get(k)} for k in ("pane_id", "workspace_id"))
    live = {str(p["pane_id"]): dict(p) for p in (panes if panes is not None else agents)}
    live.update({_s(a, "pane_id"): {**live.get(_s(a, "pane_id"), {}), **a} for a in agents})
    tl, picked = None, []
    for pane, m in live.items():
        if not pane or pane in skip_panes or (name := _s(m, "name")).startswith(_FS.NAME_PREFIX):
            continue
        ent, lbs = registry.get(pane) or {}, m.get("labels") if isinstance(m.get("labels"), dict) else {}
        own = ent.get("scheduler") or lbs.get("hwf.scheduler") or (scheduler if m.get("parent") in sp else None)
        named, lbl = bool(_RX["mem"].fullmatch(name)), _s(m, "label") or _s(lbs, "hwf.title")
        piid = ((im[1] if (im := _RX["num"].search(_s(ent, "issue"))) else None)
                or (hi if (hi := _s(lbs, "hwf.issue")).isdigit() else None)
                or (lm[1] if (lm := _RX["num"].search(lbl)) else None))
        if not named and piid is None and (own == scheduler or (own is None and lbl)):
            tl = _load_tab_labels() if tl is None else tl
            piid = tm[1] if (tm := _RX["num"].search(_s(tl, _s(m, "tab_id")))) else None
        this_i = name.startswith(f"i{iid}-") if named else (piid == iid)
        if own != scheduler and not (own is None and named and this_i and m.get("tab_id") in tabs):
            ws, tid = _s(m, "workspace_id"), _s(m, "tab_id")
            if (own is None and not name and not m.get("agent") and (not sw or not ws or ws in sw)
                and (om := _RX["orph"].match(lbl)) and om[1] == iid and (
                    not tid or tid in tabs or (tl := _load_tab_labels() if tl is None else tl).get(tid, "").strip() == f"#{iid} 成员")):
                picked.append({**m, "name": lbl})
            continue
        if only_issue and not this_i and (named or piid is not None):
            continue
        prof = _s(ent, "profile") or _s(lbs, "hwf.role")
        why = (
            "" if named else "登记终端身份无法确认" if (name or not prof or not lbl.startswith(f"{prof}-") or piid is None)
            else "无名 Agent 未结束或状态不明" if (m.get("agent") and m.get("agent_status") not in ("idle", "done", "finished"))
            else "无法确定属于本次 issue" if (only_issue and not this_i) else "")
        if why:
            _req(problems is not None, f"{pane}：{why}")
            problems.append(f"{pane}：{why}，保留并核实后重跑")
        else:
            picked.append({**m, "name": name or lbl})
    return picked


def close_members(members, dry_run: bool):
    stid = HR.current_terminal_id()
    is_s = lambda m: not (p := _s(m, "pane_id")) or p == stid or _s(m, "name").startswith(_FS.NAME_PREFIX)
    res = SimpleNamespace(
        closed=[], problems=[],
        kept=[f"{_s(m, 'name')} / {_s(m, 'pane_id')}（调度者自身，保留）" for m in members if is_s(m)])
    tc = [m for m in members if not is_s(m)]
    if dry_run:
        res.closed = [f"{m.get('name')} / {m['pane_id']}" for m in tc]
        return res
    for m in tc:
        try:
            close_terminal(str(m["pane_id"]))
        except RuntimeError as err:
            res.problems.append(f"{m.get('name')} / {m['pane_id']} 关闭失败：{err}")
    tgts, dl, still = {str(m["pane_id"]) for m in tc}, time.time() + CLOSE_WAIT_S, set()
    while tgts and (still := tgts & {_s(t, "pane_id") for t in list_terminals(all_states=False)}) and time.time() < dl:
        time.sleep(0.5)
    for m in tc:
        pid, lbl = str(m["pane_id"]), f"{m.get('name')} / {m['pane_id']}"
        res.closed.append(lbl) if pid not in still else (
            not any(lbl in p for p in res.problems) and res.problems.append(f"{lbl} 关闭后回读仍在"))
    forget(str(m["pane_id"]) for m in tc if str(m["pane_id"]) not in still)
    return res


def forget(panes) -> None:
    if gone := set(panes):
        with file_lock((path := _MS.registry_path()).with_suffix(".lock")):
            data = _MS.read_registry()
            kept = {p: e for p, e in data.items() if p not in gone}
            len(kept) != len(data) and atomic_write_json(path, kept, indent=1)


def list_worktrees(repo: str):
    r = git(repo, "worktree", "list", "--porcelain")
    _req(r.returncode == 0, f"git worktree list 失败（{repo}）：{r.stderr.strip()}")
    return [
        (os.path.realpath(p), kv.get("HEAD", ""),
         br.removeprefix("refs/heads/") if (br := kv.get("branch")) else None, "bare" in lns)
        for blk in r.stdout.strip().split("\n\n")
        if (lns := blk.splitlines())
        and (p := (kv := dict(ln.split(" ", 1) for ln in lns if " " in ln)).get("worktree"))]


def task_worktrees(task: str, main_repo=None, iid=None):
    root, rmain = worktree_root(), os.path.realpath(main_repo) if main_repo else ""
    st = "\n".join(fp.read_text(encoding="utf-8", errors="replace") for fn in ("STATE.md", "STATE-history.md")
                   if main_repo and (fp := Path(main_repo) / ".hwf/tmp" / task / fn).is_file())
    oact = {r.task for r in (_FS.latest_rows(main_repo) if main_repo else ()) if r.task != task and r.open}
    found, seen = {}, set()
    for rdir, sub in ((d, s) for d in (sorted(root.iterdir()) if root.is_dir() else ()) if d.is_dir()
                      for s in sorted(d.iterdir()) if s.is_dir()):
        if (top := os.path.realpath(sub)) in seen:
            continue
        ot = _s(read_json_dict(sub / ".hwf-owner.json", strict=False), "task").strip()
        if (ot and ot != task) or any(sub.name == o or sub.name.startswith(f"{o}-") for o in oact):
            continue
        hit = any(_path_hit(st, n) for n in (top, str(sub), f"{rdir.name}/{sub.name}"))
        direct = ot == task or sub.name == task or sub.name.startswith(f"{task}-") or hit
        if not (direct or (iid and (m := _RX["wt"].match(sub.name)) and m[1] == iid)):
            continue
        seen.add(top)
        try:
            ents = list_worktrees(top)
        except WrapupError as err:
            print(f"跳过非 git worktree {top}：{err}")
            continue
        wr, rwt = ents[0][0], os.path.realpath(ents[0][0])
        se = [e for e in ents if e[0] == top or e[0].startswith(top + os.sep)]
        if (direct or (rmain and (rwt == rmain or rwt.startswith(rmain + os.sep)))
            or (any(_path_hit(st, rn) for rn in {Path(wr).name, rdir.name} if rn)
                and (_path_hit(st, sub.name) or any(_path_hit(st, e[2]) for e in se if e[2])))):
            found.update({p: SimpleNamespace(repo=wr, path=p, branch=br, head=h, keep=None, note="", bare=ba)
                          for p, h, br, ba in se})
    return sorted(found.values(), key=lambda w: w.path.count(os.sep), reverse=True)


def saved_ref(path: str, release):
    return next((
        full for ref in dict.fromkeys(([release] if release else []) + ["main", "develop", "master"])
        if git(path, "merge-base", "--is-ancestor", "HEAD", full := f"origin/{ref}").returncode == 0
        or ((ch := git(path, "cherry", full, "HEAD")).returncode == 0
            and not any(ln.startswith("+") for ln in ch.stdout.splitlines()))
    ), None) or next((
        r for r in git(path, "branch", "-r", "--contains", "HEAD", "--format=%(refname:short)").stdout.split()
        if r.startswith("origin/") and not r.endswith("/HEAD")
    ), None)


def unsaved_reason(path: str):
    if (tr := git(path, "diff", "--quiet", "HEAD")).returncode != 0:
        return "有未提交改动" if tr.returncode == 1 else f"git diff 失败：{tr.stderr.strip()}"
    if git(path, "ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory").stdout.strip():
        return "有未跟踪文件"
    return "暂存区有未提交的内容" if any(
        (blob := ps[3] if len(ps := ln.partition("\t")[0].split()) > 3 else "") and set(blob) != {"0"}
        and blob not in git(path, "log", "--raw", "--no-abbrev", "--format=", "--", ln.partition("\t")[2]).stdout
        for ln in git(path, "diff", "--cached", "--raw", "--no-abbrev").stdout.splitlines()
    ) else None


def _judge_wts(wts, release: str, panes, svc_ok: bool, dry: bool):
    probs, fetched, refs = [], {}, f"origin/{release}、origin/main" if release else "origin/main"
    for w in wts:
        if w.repo not in fetched:
            fetched[w.repo] = ok = git(w.repo, "fetch", "--quiet", "origin").returncode == 0
            not ok and probs.append(f"git fetch origin 失败（{w.repo}）")
        if w.bare:
            w.keep = "是裸仓库，不是 worktree，脚本不处理"
            continue
        p, br = w.path, w.branch
        if not br:
            w.note = f"{p}：游离 HEAD {w.head[:10]}"
        elif (up := git(p, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")).returncode != 0:
            rem = git(p, "branch", "-r", "--contains", "HEAD", "--format=%(refname:short)").stdout.split()
            w.note = f"{br}：未设上游，HEAD 已在 {'、'.join(rem[:3])}" if rem else f"{br}：未推送（远端分支里都没有当前 HEAD）"
        else:
            ah, u = git(p, "rev-list", "--count", "@{u}..HEAD").stdout.strip() or "?", up.stdout.strip()
            w.note = f"{br}：已推送 {u}" if ah == "0" else f"{br}：有 {ah} 个提交未推送到 {u}"
        users = pane_users(panes, p)
        w.keep = (
            "测试服务没关干净，先不删" if not svc_ok else "取不到远端分支，无法核对" if not fetched[w.repo]
            else (rsn if (rsn := unsaved_reason(p)) else (
                f"HEAD {w.head[:10]} 不在远端（{refs} 也没有）" if not saved_ref(p, release)
                else f"还有 pane 在用：{', '.join(map(str, users))}" if users else None)))
        if not dry and not w.keep and (r := git(w.repo, "worktree", "remove", "--force", p)).returncode != 0:
            probs.append(f"{p} 删除失败：{r.stderr.strip()}")
            w.keep = "删除失败"
    if dry:
        return [w.path for w in wts if not w.keep], probs
    rem_p = []
    for rp in {w.repo for w in wts}:
        git(rp, "worktree", "prune")
        listed = {e[0] for e in list_worktrees(rp)}
        for w in (x for x in wts if x.repo == rp and not x.keep):
            if w.path in listed or Path(w.path).exists():
                probs.append(f"{w.path} 删除后回读仍在")
                w.keep = "删除后回读仍在"
            else:
                rem_p.append(w.path)
    return rem_p, probs


def post_note(issue, body: str) -> str:
    base = _ep(issue, "/notes")
    _req(nid := glab_api(issue.host, "POST", base, f"body={body}").get("id"), "发评论后没拿到编号")
    _req(_s(glab_api(issue.host, "GET", f"{base}/{nid}"), "body").strip() == body.strip(),
         f"评论回读内容不一致：{issue.url}#note_{nid}")
    return f"{issue.url}#note_{nid}"


def migrate_top_fields(text: str) -> dict[str, str]:
    out = {}
    for ln in (text or "").splitlines():
        if (s := ln.strip()).startswith("## ") or "hwf:top" in s:
            break
        if (m := _RX["btop"].match(s)) and m[1] not in out:
            out[m[1]] = m[2].strip()
    return out


def update_state_top_closed(repo: str, task: str, status: str) -> bool:
    if not (path := Path(repo) / ".hwf/tmp" / task / "STATE.md").is_file():
        return False
    sv = raw[:79] + "…" if len(raw := f"已收尾：{' '.join(status.split())}") > 80 else raw
    with file_lock(path.with_name("STATE.lock")):
        txt = path.read_text(encoding="utf-8")
        m = _RX["top"].search(txt)
        fl = {**(read_state_top(txt) if m else {"通知模式": "免打扰（默认）", **migrate_top_fields(txt)}),
              "当前阶段": sv, "下一动作": "无", "待用户事项": "无"}
        om, cm = (m[1], m[3]) if m else (_TOP_OPEN, _TOP_CLOSE)
        ks = (*_C["fields"], *(k for k in fl if k not in _C["fields"]))
        blk = "\n".join([om, *(f"- {k}：{fl.get(k, '')}" for k in ks), cm])
        lns = txt.splitlines(keepends=True)
        at = 1 if lns and lns[0].startswith("# ") else 0
        out = (txt[: m.start()] + blk + txt[m.end() :]) if m else "".join([*lns[:at], "\n", blk + "\n\n", *lns[at:]])
        atomic_write_text(path, out)
    return True


def write_index_status(repo: str, task: str, scheduler: str, status: str) -> None:
    try:
        INDEX_STORE.update_status(repo, task, scheduler, status)
    except (LookupError, PermissionError) as err:
        raise WrapupError(str(err)) from err


def _try_prob(fn, label: str, probs: list[str]):
    try:
        return fn()
    except (WrapupError, ValueError) as err:
        probs.append(f"{label}：{err}")
        return None


def wrapup(o) -> int:
    t0, repo, iss = time.time(), os.path.realpath(o.repo), parse_issue(o.issue)
    _req(o.status.strip().lower().startswith(_FS.TERMINAL_STATUS), f"--status 须为终态：{o.status}")
    sched, o.task = current_scheduler(o.scheduler), resolve_task_id(repo, o.task, o.issue)
    rows = [r for r in _FS.read_index(repo) if r.task == o.task]
    _req(rows and rows[-1].scheduler == sched, f"{o.task} 不存在或非本人任务（只能收尾自己的任务）")
    tag, probs = ("【预演】" if o.dry_run else ""), []
    req_close_kids = _parse_child_iids(getattr(o, "close_child", ()), "--close-child", default_project=iss.project, host=iss.host)
    req_keep_kids = _parse_child_iids(getattr(o, "keep_child", ()), "--keep-child", default_project=iss.project, host=iss.host)
    _req(o.close_request or not (req_close_kids or req_keep_kids), "--close-child / --keep-child 仅支持与 --close-request 一同使用")
    req_u = check_close_request(iss, o.close_request) if o.close_request else ""
    silent = bool(getattr(o, "no_issue_note", False) and o.status.strip().lower().startswith("cancelled"))
    if not silent and (ua := unanswered_user_note(
        iss, exclude_note_ids=[int(m[1])] if (o.close_request and (m := re.search(r"#note_(\d+)$", o.close_request.strip()))) else ()
    )):
        raise WrapupError(f"未回复用户留言：{iss.url}#note_{ua['id']}（@{_s(ua.get('author') or {}, 'username', 'user')}）")
    close_kids, keep_kids = (
        plan_child_disposition(
            fetch_parent_child_issues(iss, repo=repo, task=o.task), req_close_kids, req_keep_kids,
            _done_child_keys(repo, o.task, iss),
        ) if req_u else ([], [])
    )
    wts = task_worktrees(o.task, repo, iss.iid)
    paths = [w.path for w in wts if not w.bare]
    svc_ok, svc_sum, svc_out = _stop_svcs(paths, o.port, o.dry_run)
    print(f"{tag}worktree：{', '.join(paths) or '无'}\n{svc_out.rstrip()}\n{tag}1. 测试服务：{svc_sum}")
    not svc_ok and probs.append(f"测试服务：{svc_sum}")
    ags, reg, sel_p = list_agents(), _MS.read_registry(), []
    sibs = [r for r in _FS.latest_rows(repo) if r.scheduler == sched and r.task != o.task and r.open]
    skip = {p for p in (HR.current_terminal_id(),) if p} | {str(a.get("pane_id")) for a in ags if a.get("name") == sched}
    picked = pick_members(sched, iss.iid, bool(sibs), ags, reg, skip, list_terminals(all_states=True), sel_p)
    mem = close_members(picked, o.dry_run)
    mem.problems += sel_p
    if not o.dry_run:
        pa, pp = list_agents(), list_terminals(all_states=False)
        forget(pid for pid in _MS.read_registry() if pid not in {str(p.get("pane_id")) for p in (*pp, *pa)})
        mem.problems += [
            f"{m['pane_id']}：复核残留成员"
            for m in pick_members(sched, iss.iid, bool(sibs), pa, _MS.read_registry(), skip, pp, mem.problems)
            if not any(m["pane_id"] in k for k in mem.kept)]
    km = f"；保留 {'、'.join(mem.kept)}" if mem.kept else ""
    print(f"{tag}2. 成员：{'将关闭' if o.dry_run else '已关闭'} {'、'.join(mem.closed) or '无'}{km}")
    probs += [f"成员：{p}" for p in mem.problems]
    if mem.closed and not o.dry_run and (paths or o.port):
        ok2, sum2, out2 = _stop_svcs(paths, o.port, False)
        print(out2.rstrip())
        if not ok2:
            svc_ok, svc_sum = ok2, sum2
            probs.append(f"成员退出后测试服务：{sum2}")
    pset = {m["pane_id"] for m in picked}
    panes = [p for p in list_terminals(all_states=False) if not o.dry_run or p.get("pane_id") not in pset]
    rem_w, wt_p = _judge_wts(wts, o.release, panes, svc_ok, o.dry_run)
    probs += wt_p
    kept_w = "、".join(f"{w.path}（{w.keep}）" for w in wts if w.keep) or "无"
    wt_ln = f"{'将删除' if o.dry_run else '已删除'} {'、'.join(rem_w) or '无'}；保留 {kept_w}"
    accts = "将执行 test-account.py release"
    if not o.dry_run:
        rel = run_script("test-account.py", "release", "--task", o.task)
        cnt = _try(lambda: len(json.loads(rel.stdout).get("released") or []), None, (ValueError, AttributeError))
        accts = f"已释放 {cnt} 个" if (rel.returncode == 0 and cnt is not None) else f"释放失败（退出码 {rel.returncode}）"
        (rel.returncode != 0 or cnt is None) and probs.append(f"测试账号：{accts}")
    mln = (("将关闭 {}" if o.dry_run else "已关闭 {}；回读已无").format("、".join(mem.closed))
           if mem.closed else "无运行中成员") + km + (f"；**残留**：{'；'.join(mem.problems)}" if mem.problems else "")
    iln = (f"- issue：{'收尾未完成，先不关闭' if probs else f'按 @{req_u} 的要求关闭'}（{o.close_request.strip()}）"
           if req_u else "")
    ck_ids = "、".join(_child_label(c) for c in close_kids)
    kk_ids = "、".join(_child_label(c) for c in keep_kids)
    kid_parts = [
        *([f"{'将关闭' if o.dry_run else '随父单关闭'} {ck_ids}"] if ck_ids else []),
        *([f"保留打开 {kk_ids}（如需取消请告知）"] if kk_ids else []),
    ]
    kln = (f"- 子单：{'收尾未完成，先不关闭（计划：' + '；'.join(kid_parts) + '）' if probs else '；'.join(kid_parts)}"
           if kid_parts else "")
    body = "\n".join([
        "**收尾回执**（wrapup.py 生成）", f"- 测试服务：{svc_sum}", f"- 成员：{mln}", f"- worktree：{wt_ln}",
        f"- 分支：{'；'.join(w.note for w in wts if w.note) or '无'}", f"- 测试账号：{accts}",
        *([iln] if iln else []), *([kln] if kln else []), *(["- **收尾未完成**：" + "；".join(probs)] if probs else [])])
    print(f"{tag}3. worktree：{wt_ln}\n{tag}4. 测试账号：{accts}\n{tag}5. 收尾回执：\n{body}")
    if o.dry_run:
        return print(f"{tag}将改 INDEX {o.task} 为：{o.status}") or 0
    link = ("（对话模式未开工取消，免发评论）" if (silent and not req_u and not probs)
            else _try_prob(lambda: (print(f"回执评论：{(lk := post_note(iss, body))}"), lk)[1], "回执", probs))
    if link:
        (sp := Path(repo) / ".hwf/tmp" / o.task / "STATE.md").parent.mkdir(parents=True, exist_ok=True)
        with file_lock(sp.with_name("STATE.lock")), sp.open("a", encoding="utf-8") as fh:
            fh.write(f"\n## 收尾回执（{time.strftime('%Y-%m-%d %H:%M:%S')}）\n\n{body}\n\n- 回执评论：{link}\n")
    def _close_iss():
        _close_single_issue(iss.host, iss.project, iss.iid)
    req_u and not probs and _try_prob(_close_iss, "关闭 issue", probs)
    if req_u and not probs and close_kids:
        for ck in close_kids:
            cpj = ck.get("project") or iss.project
            _try_prob(lambda p=cpj, ci=ck["iid"]: _close_single_issue(iss.host, p, ci), f"关闭子单 {_child_label(ck)}", probs)
    if probs:
        return print("收尾未完成，INDEX 未改：\n- " + "\n- ".join(probs)) or 1
    write_index_status(repo, o.task, sched, o.status)
    synced = update_state_top_closed(repo, o.task, o.status)
    [_try(lambda s=sp: _FS.release_claim(s, only_before=t0), None, OSError) for sp in (skip if not sibs else ())]
    if not silent and not o.status.strip().lower().startswith("cancelled"):
        def _evolve_after_wrapup():
            ve = load_script("verify-evolve.py", module_name="hwf_verify_evolve")
            ve.capture_learnings(repo, task=o.task)
            ev = ve.evolve_repository(repo)
            parts = [
                *([f"生效规则 +{len(ev['activated_rules'])}"] if ev.get("activated_rules") else []),
                *([f"绑定回归测试 +{len(ev['bound_tests'])}"] if ev.get("bound_tests") else []),
                *([f"晋升高危域 +{len(ev['promoted_domains'])}"] if ev.get("promoted_domains") else []),
                *([f"退场规则 -{len(ev['retired_rules'])}"] if ev.get("retired_rules") else []),
            ]
            if parts:
                print("8. 验证基座自动迭代：" + "，".join(parts))
        _try(_evolve_after_wrapup, None, Exception)
    return print(f"7. INDEX 已改为：{o.status}{'（已同步 STATE 顶部）' if synced else ''}") or 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    req, flag = {"required": True}, {"action": "store_true"}
    for fl, kw in (("--repo", req), ("--task", req), ("--issue", req), ("--release", {"default": ""}),
                   ("--status", req), ("--port", {"type": int, "action": "append", "default": []}),
                   ("--scheduler", {"help": "可选；默认从 HC_TERMINAL_ID 自动识别，显式指定须传 delivery-scheduler-* 名称（传终端号会自动反查）"}),
                   ("--close-request", {}),
                   ("--close-child", {"action": "append", "default": []}),
                   ("--keep-child", {"action": "append", "default": []}),
                   ("--no-issue-note", flag), ("--dry-run", flag)):
        p.add_argument(fl, **kw)
    try:
        return wrapup(p.parse_args(argv))
    except (WrapupError, RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as err:
        return print(f"wrapup failed: {err}", file=sys.stderr) or 1


if __name__ == "__main__":
    sys.exit(main())
