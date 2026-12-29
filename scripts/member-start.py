#!/usr/bin/env python3
"""按角色领取 Herdr Desktop 侧边栏子 Agent（复用同角色空闲成员优先，参数取角色配置）。"""

import argparse, json, os, re, subprocess, sys, time
from contextlib import suppress
from pathlib import Path
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr_runtime as HR, role_config as _RC
from hwf_core.io import (
    append_jsonl, atomic_write_json, iso_local, load_script, locked_json, read_json_dict, state_dir,
)
from hwf_core.proc import git_main_repo, parse_git_remote, read_git_origin_url

START_TIMEOUT_S, NAME_RE = 90.0, re.compile(r"[a-z][a-z0-9_-]{0,31}")
_MODS = {"_START": ("start-scheduler.py", "hwf_start_scheduler"), "_TAB": ("name-tab.py", "hwf_name_tab")}


class ClaimError(RuntimeError):
    pass


def _req(cond, msg):
    if not cond:
        raise ClaimError(msg)


def __getattr__(name):
    if name in _MODS:
        globals()[name] = mod = load_script(_MODS[name][0], module_name=_MODS[name][1])
        return mod
    raise AttributeError(name)


_mod = lambda name: globals().get(name) or __getattr__(name)
handle = lambda pane: _mod("_START").handle(pane)
registry_path = lambda: state_dir() / "members.json"
read_registry = lambda: read_json_dict(registry_path(), strict=False)
global_config_path = lambda: Path(e) if (e := os.environ.get("HWF_GLOBAL_CONFIG")) else (
    r if (r := _RC.roles_path()).is_file() else Path.home() / ".hwf/herdr/config.yaml"
)


def main_repo(cwd):
    with suppress(OSError, RuntimeError, subprocess.SubprocessError):
        return git_main_repo(cwd)
    return None


def _profiles_from_layer(path):
    try:
        data = (_RC.load_roles(hwf_home=path.parent, include_local=True) if path.name == _RC.ROLES_FILENAME
                else (yaml.safe_load(path.read_text(encoding="utf-8")) or {}))
        if not isinstance(data, dict):
            return {}
        tm = data.get("team") if isinstance(data.get("team"), dict) else {}
        out = {str(rn): _RC.compile_team_profile(
            str(rn), sp, hwf_home=path.parent, write_settings=True, settings_subdir="state",
        ) for rn, sp in tm.items() if isinstance(sp, dict) and sp.get("tool")}
        return {**out, **(data["profiles"] if isinstance(data.get("profiles"), dict) else {})}
    except _RC.RoleConfigError as exc:
        raise ClaimError(str(exc)) from exc


def load_profile(name, layers):
    prof = {k: v for p in layers if p.is_file() for k, v in _profiles_from_layer(p).items()}.get(name)
    _req(isinstance(prof, dict) and prof.get("kind"), f"没有角色 {name}")
    _req(name != "scheduler", "调度者由 team-up 入口启动")
    args = [str(a) for a in prof.get("args") or []]
    _req(model_of(args), f"角色 {name} 没写模型")
    return {"kind": str(prof["kind"]), "args": args}


def _flag_val(args, flags):
    for i, a in enumerate(args):
        if a in flags and i + 1 < len(args):
            return args[i + 1]
        if any(fl.startswith("--") and a.startswith(f"{fl}=") for fl in flags):
            return a.split("=", 1)[1]
    return None


def model_of(args):
    if direct := _flag_val(args, ("--model", "-m")):
        return direct
    sp = _flag_val(args, ("--settings",))
    sess = read_json_dict(Path(sp).expanduser(), strict=False).get("sessionDefaultSettings") if sp else None
    return str(sess["model"]) if isinstance(sess, dict) and sess.get("model") else None


def override_model(args, model):
    out = list(args)
    for i, a in enumerate(out):
        if a in ("--model", "-m") and i + 1 < len(out):
            out[i + 1] = model
            return out
        if a.startswith("--model="):
            out[i] = f"--model={model}"
            return out
    raise ClaimError("模型在 --settings，不能替换" if _flag_val(out, ("--settings",)) else "无模型参数")


prepare_launch_args = lambda kind, args, cwd, repo=None: _RC.prepare_agy_trusted_args(
    kind, ["--no-daemon", *args] if kind == "codex" and "--no-daemon" not in args else list(args), cwd, repo,
)


def pane_label(profile, args, task, issue=""):
    model = (model_of(args) or "").rsplit("/", 1)[-1]
    if issue.startswith("#") and not re.search(rf"{re.escape(issue)}(?!\d)", task):
        task = f"{issue} {task}"
    return f"{profile}-{model}-{task}"


def record(pane, scheduler, profile, drop_panes=(), live_panes=None, issue="", name=""):
    gone, keep = set(drop_panes), pane["pane_id"]
    with locked_json(registry_path(), strict=False) as data:
        for pid in [k for k in data if k in gone or (live_panes is not None and k not in live_panes and k != keep)]:
            data.pop(pid, None)
        data[keep] = {
            "scheduler": scheduler, "profile": profile, "tab_id": pane.get("tab_id") or "", "at": iso_local(),
            **({"issue": issue} if issue else {}), **({"name": name} if name else {}),
        }


is_role = lambda ag, profile: bool(
    re.fullmatch(rf"(i\d+|new)-{re.escape(profile)}(-\d+)?", nm := str(ag.get("name") or ""))
    or nm == f"delivery-{profile}-{handle(str(ag.get('pane_id') or ''))}"
)
_owned = lambda ag, sched, reg, tabs: bool(
    (ro := (reg.get(str(ag.get("pane_id") or "")) or {}).get("scheduler")) == sched["name"]
    or (ag.get("labels") or {}).get("hwf.scheduler") == sched["name"]
    or (ag.get("parent") and ag.get("parent") == sched.get("pane_id"))
    or (ro is None and ag.get("tab_id") in tabs)
)


def eligible_idle(members, exclude, tag, cwd):
    real_cwd = os.path.realpath(cwd)

    def _mcwd(m):
        if c := str(m.get("foreground_cwd") or m.get("cwd") or ""):
            return c
        with suppress(HR.HerdrRuntimeError):
            inf = HR.get_terminal(str(m["pane_id"])) if m.get("pane_id") else {}
            return str(inf.get("foreground_cwd") or inf.get("cwd") or "")
        return ""

    out = [dict(m, _same_cwd=bool(mc := _mcwd(m)) and os.path.realpath(mc) == real_cwd)
           for m in members if m.get("agent_status") in ("idle", "done") and m.get("name") not in exclude
           and re.fullmatch(rf"({re.escape(tag)}|new)-.+", str(m.get("name") or ""))]
    out.sort(key=lambda m: (not m["_same_cwd"], not (n := str(m.get("name") or "")).startswith(f"{tag}-"),
                            int(suf.group(1)) if (suf := re.search(r"-(\d+)$", n)) else 1, n))
    return out


def running_args_match(member, args):
    if not (want := [str(a) for a in args]):
        return True
    fg = member.get("foreground")
    raws = (member.get("argv"), fg.get("argv") if isinstance(fg, dict) else None)
    cands = [[str(a) for a in s] for s in raws if isinstance(s, list)]
    return any(any(av[i : i + len(want)] == want for i in range(len(av) - len(want) + 1)) for av in cands)


def _sync_member_title(pane_id, name, sched, tab_label=""):
    HR.sync_pane_title(
        str(pane_id),
        str(name),
        parent_terminal_id=str(sched["pane_id"]),
        tab_id=str(sched.get("tab_id") or ""),
        space_id=str(sched.get("space_id") or (sched.get("labels") or {}).get("herdr.space") or ""),
        tab_label=str(tab_label or ""),
    )


def _start_member(name, sched, prof_name, prof, cwd, label, issue, repo, tab_label=""):
    _req(NAME_RE.fullmatch(name), f"登记名不合法：{name}")
    labels = {"hwf.role": prof_name, "hwf.issue": issue.lstrip("#") if issue.startswith("#") else "new",
              "hwf.scheduler": str(sched["name"]), "hwf.kind": str(prof["kind"]), "hwf.title": label,
              **({"hwf.repo": str(repo)} if repo else {})}
    created = HR.start_terminal(
        argv=[prof["kind"], *prof["args"]], cwd=cwd, name=name, parent=str(sched["pane_id"]), keep=False,
        no_notify=True, outlive_parent=True, labels=labels, terminal_env=HR.team_terminal_env(),
    )
    _req(tid := str(created.get("address") or ""), f"启动 {name} 失败")
    _sync_member_title(tid, name, sched, tab_label)
    try:
        return HR.wait_until_ready(tid, timeout_s=START_TIMEOUT_S, kind=str(prof["kind"]), ready_settle_s=6.0)
    except HR.HerdrRuntimeError:
        with suppress(HR.HerdrRuntimeError):
            HR.close_terminal(tid)
        raise


def claim(profile_name, task, cwd, exclude, keep_session, model_override=None, authorized_by=None):
    repo, tab_mod = main_repo(cwd), _mod("_TAB")
    layers = [global_config_path()] + ([repo / ".hwf/config.yaml", repo / ".hwf/config.local.yaml"] if repo else [])
    prof = load_profile(profile_name, layers)
    if model_override:
        _req(authorized_by, "换模型须附 --authorized-by")
        prof["args"] = override_model(prof["args"], model_override)
    prof["args"] = prepare_launch_args(prof["kind"], prof["args"], cwd, repo)
    all_a, tid = HR.list_agents(detailed=True), HR.current_terminal_id()
    _req(tid, "不在 Herdr 终端里")
    sched = next((a for a in all_a if a.get("pane_id") == tid), None)
    _req(sched and str(sched.get("name") or "").startswith("delivery-scheduler-"), f"{tid} 未登记调度者")
    reg = read_registry()
    tlabel = str(sched.get("tab_label") or (sched.get("labels") or {}).get("hwf.tab_label") or "")
    if not tlabel and sched.get("tab_id"):
        tlabel = HR.app_tab_labels().get(str(sched["tab_id"]), "")
    _req(issue := tab_mod.issue_of(tlabel), f"标签「{tlabel}」无 issue；先运行 name-tab.py")
    tag = "new" if issue == tab_mod.NO_ISSUE else f"i{issue.lstrip('#')}"
    tabs = ({str(sched["tab_id"])} if sched.get("tab_id") else set()) | {
        str(e["tab_id"]) for e in reg.values() if e.get("scheduler") == sched["name"] and e.get("tab_id")
    }
    members = [a for a in all_a if is_role(a, profile_name) and _owned(a, sched, reg, tabs)]
    idles = eligible_idle(members, exclude, tag, cwd)
    member, base = (idles[0] if idles else None), f"{tag}-{profile_name}"
    label, pp, pn, old_p = pane_label(profile_name, prof["args"], task, issue), [], [], None
    free_name = lambda skip: next(
        c for n in range(1, len(all_a) + 3)
        if (c := base if n == 1 else f"{base}-{n}") not in {a.get("name") for a in all_a if a.get("pane_id") != skip}
    )
    if member:
        old_p, old = str(member["pane_id"]), str(member["name"])
        name = old if re.fullmatch(rf"{re.escape(base)}(-\d+)?", old) else free_name(old_p)
        _req(NAME_RE.fullmatch(name), f"登记名不合法：{name}")
        if (member["_same_cwd"] and keep_session and name == old
                and member.get("agent") == prof["kind"] and running_args_match(member, prof["args"])):
            HR.set_labels(old_p, {"hwf.title": label, "hwf.issue": issue.lstrip("#") if issue.startswith("#") else "new"})
            _sync_member_title(old_p, name, sched, tlabel)
            action, agent = "kept", member
        else:
            HR.close_terminal(old_p)
            pp.append(old_p)
            action, agent = "restarted", _start_member(name, sched, profile_name, prof, cwd, label, issue, repo, tlabel)
    else:
        name, action = free_name(None), "created"
        agent = _start_member(name, sched, profile_name, prof, cwd, label, issue, repo, tlabel)
    pane = {"pane_id": str(agent["pane_id"]), "tab_id": str(agent.get("tab_id") or sched.get("tab_id") or "")}
    pgs = [(base, pane["pane_id"], idles[1:])] if (len(idles) > 1 and member is not None) else []
    by_r = {}
    for ag in all_a:
        an, ap = str(ag.get("name") or ""), str(ag.get("pane_id") or "")
        if (ap and an.startswith(f"{tag}-") and ag.get("agent_status") in ("idle", "done")
                and an not in exclude and _owned(ag, sched, reg, tabs)):
            role = str((reg.get(ap) or {}).get("profile") or "") or re.sub(r"-\d+$", "", an[len(tag) + 1 :])
            if role and role != profile_name and is_role(ag, role):
                by_r.setdefault(role, []).append(ag)
    pgs += [(f"{tag}-{r}", str(rk[0]["pane_id"]), rk[1:]) for r, ms in sorted(by_r.items())
            if len(ms) >= 2 and len(rk := eligible_idle(ms, exclude, tag, cwd)) >= 2]
    for gb, gk, extras in pgs:
        for ex in extras:
            en, ep = str(ex.get("name") or ""), str(ex.get("pane_id") or "")
            if ep and ep not in (gk, str(sched["pane_id"])) and re.fullmatch(rf"{re.escape(gb)}(?:-\d+)?", en):
                with suppress(HR.HerdrRuntimeError):
                    HR.close_terminal(ep)
                    pp.append(ep)
                    pn.append(en)
    live = None
    if pp or reg:
        with suppress(HR.HerdrRuntimeError):
            live = {str(t["pane_id"]) for t in HR.list_terminals(all_states=False, detailed=False) if t.get("pane_id")} - set(pp)
    record(pane, str(sched["name"]), profile_name, drop_panes=pp, live_panes=live, issue=issue, name=name)
    proj = iurl = ""
    with suppress(OSError, ValueError):
        if repo and (rem := read_git_origin_url(repo)):
            host, proj = parse_git_remote(rem)
            if host and proj and issue.startswith("#") and issue[1:].isdigit():
                iurl = f"https://{host}/{proj}/-/issues/{issue[1:]}"
    sval = (agent.get("agent_session") or {}).get("value")
    with suppress(OSError):
        extra = {k: v for k, v in (("repo", str(repo) if repo else ""), ("project", proj), ("issue_url", iurl)) if v}
        append_jsonl(state_dir() / "role-ledger.jsonl", {
            "ts": time.time(), "at": iso_local(), "issue": issue or "", "profile": profile_name, "name": name,
            "pane_id": pane["pane_id"], "session": sval or "", "scheduler": str(sched["name"]),
            "cwd": cwd, "task": task, **extra,
        })
        if (Path(cwd) / ".git").is_file():
            atomic_write_json(Path(cwd) / ".hwf-owner.json", {
                "issue": issue, "issue_url": iurl, "project": proj, "repo": str(repo or ""),
                "scheduler": str(sched["name"]), "task": task, "at": iso_local(),
            }, compact=True)
    busy = [m["name"] for m in members if m.get("pane_id") not in (old_p, pane["pane_id"], *pp)]
    return {
        "action": action, "name": name, "pane_id": pane["pane_id"], "tab_id": pane["tab_id"], "session": sval,
        "kind": prof["kind"], "args": prof["args"], "label": label, "created_by": sched["name"],
        "other_same_role": busy, "pruned_idle": pn,
        "model_override": {"model": model_override, "authorized_by": authorized_by} if model_override else None,
    }


def main(argv):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("profile", {}), ("--model-override", {}), ("--authorized-by", {}), ("--task", {"required": True}),
                   ("--cwd", {"default": os.getcwd()}), ("--exclude", {"action": "append", "default": []}),
                   ("--keep-session", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    o = p.parse_args(argv)
    try:
        print(json.dumps(claim(o.profile, o.task, o.cwd, o.exclude, o.keep_session,
                               o.model_override, o.authorized_by), ensure_ascii=False))
        return 0
    except (ClaimError, RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError, yaml.YAMLError) as err:
        print(f"member-start failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
