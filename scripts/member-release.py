#!/usr/bin/env python3
"""阶段中安全释放已交接成员（支持 --pane+--session / --name / --all-idle）。"""

import argparse, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr_runtime as HR
from hwf_core.io import load_script


def __getattr__(name):
    if name == "_WR":
        globals()["_WR"] = mod = load_script("wrapup.py", module_name="hwf_wrapup_for_release")
        return mod
    raise AttributeError(name)


_wr = lambda: globals().get("_WR") or __getattr__("_WR")
_is_issue_member = lambda nm, iid, prof: bool(prof and re.fullmatch(rf"i{iid}-{re.escape(prof)}(?:-\d+)?", nm))


def _owner_prof(item, reg):
    e, lb = (reg.get(str(item.get("pane_id") or "")) or {}), (item.get("labels") or {})
    return e.get("scheduler") or lb.get("hwf.scheduler"), str(e.get("profile") or lb.get("hwf.role") or "")


def _verified_member_for_issue(owner, iid, pane, reg, expected_session=None):
    info = _wr().get_terminal(pane)
    eo, prof = _owner_prof(info, reg)
    if not (eo == owner and info.get("pane_id") == pane and _is_issue_member(str(info.get("name") or ""), iid, prof)):
        raise ValueError("当前终端与本任务的成员登记不一致，保留")
    if expected_session is not None:
        actual = (info.get("agent_session") or {}).get("value") or (f[0] if (f := HR.discover_session(info)) else None)
        if not expected_session or actual != expected_session:
            agy = not actual and str(info.get("agent") or "").lower() == "agy"
            raise ValueError("该成员（agy）无会话标识，改用 --name 释放" if agy else "成员会话已变化或无法确认，保留")
    busy = info.get("agent_status") not in ("idle", "done") or not info.get("interactive_ready")
    if info.get("state") != "finished" and busy:
        raise ValueError("成员未空闲或尚未就绪，保留")
    return info


def _finish(wr, targets, notes, dry_run, need_closed):
    res = wr.close_members(targets, dry_run)
    probs, extra = (notes + list(res.problems), []) if need_closed else (list(res.problems), notes)
    print("\n".join([*res.closed, *res.kept, *extra, *probs]))
    return 0 if (not probs and (not need_closed or res.closed)) else 1


def release(iid, pane, session, scheduler=None, dry_run=False):
    wr = _wr()
    info = _verified_member_for_issue(wr.current_scheduler(scheduler), iid, pane, wr._MS.read_registry(), session)
    return _finish(wr, [info], [], dry_run, True)


def _release_batch(iid, *, names=None, session=None, scheduler=None, dry_run=False):
    wr = _wr()
    owner, reg, self_p = wr.current_scheduler(scheduler), wr._MS.read_registry(), HR.current_terminal_id()
    agents, targets, notes = wr.list_agents(), [], []

    def try_add(pn, nm, sess=None):
        try:
            targets.append(_verified_member_for_issue(owner, iid, pn, reg, sess))
        except (RuntimeError, KeyError, ValueError) as exc:
            notes.append(f"{nm} / {pn}（{exc}）")

    if names is not None:
        for nm in dict.fromkeys(x.strip() for x in names if x and x.strip()):
            ms = [a for a in agents if str(a.get("name") or "") == nm]
            if len(ms) != 1:
                notes.append(f"未找到成员：{nm}" if not ms else f"成员名不唯一：{nm}，用 --pane")
            elif not (pn := str(ms[0].get("pane_id") or "")) or pn == self_p or nm == owner:
                notes.append(f"{nm} 是当前调度者自身，保留")
            else:
                try_add(pn, nm, session)
        if not targets:
            print("\n".join(notes or ["未指定可释放的成员"]))
            return 1
        return _finish(wr, targets, notes, dry_run, True)
    panes = wr.list_terminals(all_states=True)
    live_a = {str(a.get("pane_id") or "") for a in agents}
    live = live_a | {str(p.get("pane_id") or "") for p in panes}
    dead = [p for p, e in reg.items() if isinstance(e, dict) and e.get("scheduler") == owner and p not in live]
    if not dry_run and dead:
        wr.forget(sorted(dead))
    for it in agents:
        pn, nm = str(it.get("pane_id") or ""), str(it.get("name") or "")
        eo, prof = _owner_prof(it, reg)
        if not pn or pn == self_p or nm == owner or eo != owner or not _is_issue_member(nm, iid, prof):
            continue
        if it.get("agent_status") not in ("idle", "done"):
            notes.append(f"{nm} / {pn}（状态 {it.get('agent_status')}，保留）")
        else:
            try_add(pn, nm)
    if shells := [p for p in panes if str(p.get("pane_id") or "") not in live_a]:
        skip = ({self_p} if self_p else set()) | {
            str(a.get("pane_id") or "") for a in agents if str(a.get("name") or "").startswith(wr._FS.NAME_PREFIX)
        }
        own_a = [a for a in agents if a.get("name") == owner]
        targets.extend(wr.pick_members(owner, str(iid), True, own_a, reg, skip, shells, notes))
    if not targets:
        print("\n".join(["没有空闲可释放的成员"] + notes))
        return 0
    return _finish(wr, targets, notes, dry_run, False)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("--issue", {"type": int, "required": True}), ("--pane", {}), ("--session", {}),
                   ("--scheduler", {"help": "可选；默认从 HC_TERMINAL_ID 自动识别，显式指定须传 delivery-scheduler-* 名称（传终端号会自动反查）"}),
                   ("--name", {"action": "append", "default": []}),
                   ("--all-idle", {"action": "store_true"}), ("--dry-run", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    a = p.parse_args(argv)
    if a.all_idle:
        if a.pane or a.session or a.name:
            p.error("--all-idle 不能与 --pane / --name / --session 同用")
        return _release_batch(a.issue, scheduler=a.scheduler, dry_run=a.dry_run)
    if a.name:
        if a.pane or (a.session and len(a.name) > 1):
            p.error("--name 不能与 --pane 或多 --name + --session 同用")
        return _release_batch(a.issue, names=a.name, session=a.session, scheduler=a.scheduler, dry_run=a.dry_run)
    if not a.pane or not a.session:
        p.error("需同时提供 --pane 与 --session（或用 --name / --all-idle）")
    return release(a.issue, a.pane, a.session, scheduler=a.scheduler, dry_run=a.dry_run)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, KeyError, ValueError, OSError) as err:
        sys.exit(str(err))
