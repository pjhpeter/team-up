#!/usr/bin/env python3
"""Antigravity (agy) 调度者守卫 Hook：记录守卫、监听守卫及禁弹框/禁子代理约束。"""

from __future__ import annotations

from itertools import groupby
import json, os, re, shlex, sys, tempfile, time
from pathlib import Path

if (_sd := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _sd)

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
STATE_DIR = Path(os.environ.get("HWF_STATE_DIR", HWF_HOME / "state"))
SCRIPT = "python3 ~/.hwf/scripts/task-record.py"
_fs, _rc = (lambda s: frozenset(s.split())), (lambda p, f=0: re.compile(p, f))
NO_USER_TODO_RE = _rc(
    r"^(?:(?:当前|目前|暂|暂时)?(?:无|暂无|没有)(?:待用户(?:事项|处理))?"
    r"|(?:当前|目前|暂|暂时)?(?:无需|暂无需|不需要|不用)(?:用户|你|人工)?(?:处理|操作|介入|确认|拍板|动作)"
    r"|none|n/?a|[-—–]+)(?:[。.;；\s]|（[^）]*）|\([^)]*\))*$",
    re.I,
)
WAITING_STAGE_RE = _rc(r"等(?:待)?用户|待用户|待确认|待拍板|待授权|待上线|待收尾|待合并")
_T = {
    "sep": _fs("; | || & &&") | {"\n"}, "allow": _fs("task-record.py wrapup.py"),
    "ask": _fs("ask_question ask_user_question ask_user"), "sh": _fs("run_command bash execute_command"),
    "sub": _fs("invoke_subagent define_subagent browser_subagent manage_subagents run_workflow"),
    "ed": _fs("write_to_file write_file edit_file replace_file_content "
              "multi_replace_file_content sed_file write edit"),
    "pk": _fs("path file_path filepath targetfile target_file absolutepath absolute_path"),
    "git_arg": _fs("-C -c --git-dir --work-tree --namespace --super-prefix --config-env"),
    "wt_arg": _fs("-b -B --reason"),
}
_RX = {
    "env": _rc(r"^[A-Za-z_][A-Za-z0-9_]*="), "idx_f": _rc(r"(?:^|/)\.hwf/tmp/INDEX\.md$"),
    "tmp": _rc(r"(?:^|/)\.hwf/tmp/"), "hwf_tmp": _rc(r"(?:^|/)\.hwf/tmp(?:/|$)"),
    "sys_tmp": _rc(r"^(?:/private)?/tmp(?:/|$)|^\$\{?TMPDIR\}?(?:/|$)"),
    "note": _rc(r"\bglab\s+issue\s+(note|comment)\b"),
    "idx_w": _rc(r"(>>?\s*[\"']?[^\s\"'|;&]*\.hwf/tmp/INDEX\.md)|"
                 r"(\b(sed\s+-i|tee|perl\s+-[a-z]*i)\b[^|;&]*\.hwf/tmp/INDEX\.md)"),
    "api_n": _rc(r"\bglab\s+api\b[^|;&]*/issues/[^/\s]+/notes(?![/\w])"),
    "api_w": _rc(r"(-X|--method)[=\s]+[\"']?POST|\s(-f|-F|--field|--raw-field)[=\s]", re.I),
    "wait": _rc(r"(?:\b(?:herdr\s+agent\s+wait|hc\s+wait)\s+(?!--help)\S)|(?:\bhc\s+send\b[^\n;|&]*--wait\b)"),
    "prompt": _rc(r"\b(?:herdr\s+agent\s+prompt|hc\s+send)\s+(?!--help)\S"),
}
_M_IDX = f"INDEX.md 不手改。用 {SCRIPT} index-add/set。"
_hc = lambda: os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"
_read = lambda p: p.read_text(encoding="utf-8") if p.is_file() else ""
_s = lambda d, k: str(d.get(k) or "") if isinstance(d, dict) else ""


def __getattr__(name: str):
    if name == "HR":
        return globals().setdefault("HR", __import__("herdr_runtime"))
    raise AttributeError(name)


def _allowed_cmd(toks, joined: str) -> bool:
    if _RX["idx_w"].search(joined) or "$(" in joined or "`" in joined:
        return False
    it = iter(toks)
    t = next((x for x in it if not _RX["env"].match(x)), "")
    if os.path.basename(t).lower() == "env":
        t = next((x for x in it if not (_RX["env"].match(x) or x.startswith("-"))), "")
    if (b := os.path.basename(t).lower()) in _T["allow"] or not b.startswith("python"):
        return b in _T["allow"]
    for x in it:
        if x in ("-W", "-X", "-Q"):
            next(it, None)
        elif x in ("-c", "-m") or not x.startswith("-"):
            return x not in ("-c", "-m") and os.path.basename(x).lower() in _T["allow"]
    return False


def _unsafe_worktree_add_reason(toks) -> str | None:
    """拦截把 git worktree add 目标指向 .hwf/tmp 或系统 /tmp，防止被清理强删或重启丢代码。"""
    i, n = 0, len(toks)
    while i < n and _RX["env"].match(toks[i]):
        i += 1
    if i < n and os.path.basename(toks[i]).lower() == "env":
        i += 1
        while i < n and (_RX["env"].match(toks[i]) or toks[i].startswith("-")):
            i += 1
    if i >= n or os.path.basename(toks[i]).lower() != "git":
        return None
    i += 1
    while i < n and toks[i].startswith("-"):
        tok = toks[i]
        i += 2 if tok in _T["git_arg"] else 1
    if i + 1 >= n or toks[i] != "worktree" or toks[i + 1] != "add":
        return None
    i += 2
    target = ""
    while i < n:
        tok = toks[i]
        if tok in ("-h", "--help"):
            return None
        if tok == "--":
            target = toks[i + 1] if i + 1 < n else ""
            break
        if tok in _T["wt_arg"]:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        target = tok
        break
    if not target:
        return None
    raw = target.strip("\"'")
    exp = os.path.expanduser(raw) if raw == "~" or raw.startswith("~/") else raw
    norm = os.path.normpath(exp.replace("\\", "/")).replace("\\", "/")
    tmp_base = os.path.normpath(tempfile.gettempdir().replace("\\", "/")).replace("\\", "/").rstrip("/")
    tmp_real = os.path.normpath(os.path.realpath(tmp_base).replace("\\", "/")).replace("\\", "/").rstrip("/")
    in_sys_tmp = (
        bool(_RX["sys_tmp"].search(raw))
        or bool(_RX["sys_tmp"].search(norm))
        or norm == tmp_base or norm.startswith(tmp_base + "/")
        or norm == tmp_real or norm.startswith(tmp_real + "/")
    )
    if _RX["hwf_tmp"].search(norm) or in_sys_tmp:
        return (
            f"禁止在 .hwf/tmp 或 /tmp 下创建 git worktree（目标：{raw}；会被清理强删或重启丢失）。"
            "跨仓或本仓 worktree 统一建在 ~/.herdr/worktrees/<仓库名>/<任务标识>-<用途>/。"
        )
    return None


def pre_tool_violation(tool_name: str, args):
    lo = (name := (tool_name or "").strip()).lower()
    if lo in _T["ask"]:
        return "禁交互提问框；用 task-record.py note --kind todo。"
    if lo in _T["sub"]:
        if lo == "invoke_subagent" and isinstance(args, dict):
            tn = str(args.get("TypeName") or args.get("typeName") or args.get("type_name") or "").strip().lower()
            if tn == "research":
                return None
        return f"禁写/通用内置子代理 `{name}`（仅允许 invoke_subagent TypeName=research 只读探索）；派发成员用 member-start.py。"
    if lo in _T["sh"]:
        cmd = next((v for k in ("CommandLine", "commandLine", "command", "cmd")
                    if isinstance(v := args.get(k), str) and v), "")
        try:
            lx = shlex.shlex(cmd, posix=True, punctuation_chars=";|&")
            lx.whitespace, lx.whitespace_split = " \t\r", True
            segs = [list(g) for sep, g in groupby(lx, _T["sep"].__contains__) if not sep]
        except ValueError:
            segs = [cmd.split()] if cmd.strip() else []
        return next((
            msg for ts in segs if not _allowed_cmd(ts, sg := " ".join(ts)) and (msg := (
                _M_IDX if _RX["idx_w"].search(sg)
                else _unsafe_worktree_add_reason(ts)
                or (f"禁直调 glab 评论，用 {SCRIPT} note。" if (
                    _RX["note"].search(sg) or (_RX["api_n"].search(sg) and _RX["api_w"].search(sg)))
                    else "等成员用后台 member-wait.py。" if _RX["wait"].search(sg)
                    else (f"派活 {len(sg)} 字超 2500 字，落盘 dispatch-<角色>.md。"
                          if (_RX["prompt"].search(sg) and len(sg) > 2500) else None))))), None)
    if lo in _T["ed"]:
        tmp = tempfile.gettempdir()
        mem = os.path.expanduser("~/.agents/memory")
        tmem = os.path.expanduser("~/.agents/team-memory")
        np = lambda x: os.path.normpath(x.replace("\\", "/")).replace("\\", "/")
        bs = tuple(np(b).rstrip("/") + "/" for b in (
            "/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
            tmp, os.path.realpath(tmp), mem, os.path.realpath(mem), tmem, os.path.realpath(tmem)))
        return next((
            _M_IDX if _RX["idx_f"].search(nm) else f"禁止直接修改业务代码（{raw}），用 member-start.py。"
            for k, val in args.items()
            if str(k).lower() in _T["pk"] and isinstance(val, str) and (raw := val.strip())
            and (nm := np(os.path.expanduser(s) if (s := raw.strip("\"'")).startswith("~/") else s))
            and (_RX["idx_f"].search(nm) or (not _RX["tmp"].search(nm) and not nm.startswith(bs)))), None)
    return None


def parse_index_last_rows(text: str) -> list[dict[str, str]]:
    from hwf_core.state_docs import parse_index_row
    return list({
        r.task: {"task": r.task, "scheduler": r.scheduler, "status": r.status}
        for ln in (text or "").split("\n")
        if (r := parse_index_row(ln.rstrip("\r"), allow_legacy_5col=True))}.values())


def parse_state_top(text: str) -> dict[str, str]:
    from hwf_core.state_docs import read_state_top
    return read_state_top(text or "", allow_legacy_agy_marker=True)


find_unwatched_members = lambda fully_idle, agents, self_pane, registry, self_scheduler: [
    {"name": _s(ag, "name") or p, "status": st} for ag in (agents or () if fully_idle else ())
    if ag and (p := _s(ag, "pane_id")) != self_pane and (st := _s(ag, "agent_status")) in ("working", "blocked", "error")
    and isinstance(e := registry.get(p), dict) and (not self_scheduler or e.get("scheduler") == self_scheduler)]


def find_silent_stall(fully_idle, agents, self_pane, registry, self_scheduler, repo_dir, read_file=_read):
    if not (fully_idle and self_scheduler and repo_dir) or find_unwatched_members(
        True, agents, self_pane, registry, self_scheduler
    ):
        return None
    from hwf_core.state_docs import is_active_delivery_status, is_no_user_todo, parent_subtask_wait
    st, rd, sdir = None, Path(repo_dir) / ".hwf/tmp", Path(os.environ.get("HWF_STATE_DIR", STATE_DIR))
    for r in parse_index_last_rows(read_file(rd / "INDEX.md")):
        if r["scheduler"] == self_scheduler and is_active_delivery_status(r["status"]):
            if top := parse_state_top(read_file(rd / r["task"] / "STATE.md")):
                if not is_no_user_todo(top.get("待用户事项")) or WAITING_STAGE_RE.search(top.get("当前阶段") or ""):
                    return None
                if parent_subtask_wait(
                    repo=str(repo_dir), task=r["task"], state_dir=sdir, read_file=read_file,
                ).get("waiting"):
                    return None
                st = {"task": r["task"], "stage": top.get("当前阶段", ""), "nextAction": top.get("下一动作", "")}
    return st


def evaluate_stop(pl, *, agents, self_pane, self_scheduler, registry, repo_dir, read_file=_read):
    if pl.get("continuationActive") or ((rc := _s(pl, "terminationReason")) and rc != "NO_TOOL_CALL"):
        return None, ""
    idle = pl.get("fullyIdle") is not False
    if unw := find_unwatched_members(idle, agents, self_pane, registry, self_scheduler):
        its = "、".join(f"{u['name']}（{u['status']}）" for u in unw)
        return f"[hwf] 成员在跑：{its}，挂 member-wait.py。", "unwatched:" + ",".join(
            sorted(f"{u['name']}:{u['status']}" for u in unw))
    if st := find_silent_stall(idle, agents, self_pane, registry, self_scheduler, repo_dir, read_file=read_file):
        return f"[hwf] `{st['task']}` 静默停止（{st.get('stage') or '未写明'}）。", f"stall:{st['task']}"
    return None, ""


def install_hooks(hooks_file=None, *, script_path=None) -> Path:
    from hwf_core.io import atomic_write_json, read_json_dict
    tgt, s = hooks_file or (Path.home() / ".gemini/config/hooks.json"), str(script_path or Path(__file__).resolve())
    mat = "|".join(sorted(_T["ask"] | _T["sub"] | {"run_command"} | (_T["ed"] - {"write", "edit"})))
    mk = lambda sub: {"type": "command", "command": f"python3 '{s}' {sub}", "timeout": 10}
    atomic_write_json(tgt, {
        **read_json_dict(tgt, strict=False),
        "hwf-scheduler": {"PreToolUse": [{"matcher": mat, "hooks": [mk("pre-tool-use")]}], "Stop": [mk("stop")]}})
    return tgt


def _try(fn, fb=None):
    try:
        return fn()
    except Exception:
        return fb


_self_term = lambda p: _try(lambda: __getattr__("HR").get_terminal(p, binary=_hc(), timeout=5), {})
_self_scheduler_name = lambda p: n if (n := _s(_self_term(p), "name")).startswith("delivery-scheduler-") else ""


def handle_pre_tool_use(raw_stdin: str, env=os.environ) -> dict:
    pl = _try(lambda: json.loads(raw_stdin) if raw_stdin.strip() else {}, None)
    if not (pane := env.get("HC_TERMINAL_ID") or "") or not isinstance(pl, dict):
        return {"decision": "allow"}
    tc = pl.get("toolCall") if isinstance(pl.get("toolCall"), dict) else {}
    ra = tc.get("args") if isinstance(tc.get("args"), dict) else pl.get("toolInput")
    rsn = pre_tool_violation(
        _s(tc, "name") or _s(pl, "toolName") or _s(pl, "tool_name"), ra if isinstance(ra, dict) else {})
    return {"decision": "deny", "reason": rsn} if (rsn and _self_scheduler_name(pane)) else {"decision": "allow"}


def main(argv) -> int:
    cmd = argv[0] if argv else ""
    try:
        if cmd == "install-hooks":
            return print(str(install_hooks())) or 0
        if cmd not in ("pre-tool-use", "stop"):
            return print("usage: agy-scheduler-guard.py <pre-tool-use|stop|install-hooks>", file=sys.stderr) or 2
        raw, out = sys.stdin.read(), {"decision": "stop"}
        if cmd == "pre-tool-use":
            out = handle_pre_tool_use(raw)
        elif (pane := os.environ.get("HC_TERMINAL_ID") or "") and isinstance(
            pl := (json.loads(raw) if raw.strip() else {}), dict
        ) and (sn := _s(me := _self_term(pane), "name")).startswith("delivery-scheduler-"):
            from hwf_core.io import append_event_log, atomic_write_json, read_json_dict
            ags = _try(lambda: __getattr__("HR").list_agents(binary=_hc(), detailed=False, timeout=5), [])
            cs = list(dict.fromkeys(r for r in (
                me.get("cwd"), me.get("foreground_cwd"), pl.get("cwd"),
                *(pl.get("workspacePaths") or ()), os.getcwd()) if isinstance(r, str) and r))
            rd = next((d for d in cs if (Path(d) / ".hwf/tmp/INDEX.md").is_file()), cs[0] if cs else "")
            rsn, sig = evaluate_stop(
                pl, agents=ags, self_pane=pane, self_scheduler=sn,
                registry=read_json_dict(STATE_DIR / "members.json", strict=False), repo_dir=rd)
            st = read_json_dict(sf := STATE_DIR / "agy-watch-guard-state.json", strict=False)
            if not rsn:
                st.pop(pane, None) is not None and atomic_write_json(sf, st)
            else:
                pr = st.get(pane) if isinstance(st.get(pane), dict) else {}
                cnt = int(pr.get("count", 0)) + 1 if pr.get("sig") == sig else 1
                st[pane] = {"sig": sig, "count": cnt, "at": int(time.time())}
                atomic_write_json(sf, st)
                m = f"allow after 2: {sig}" if cnt > 2 else f"block #{cnt}: {sig}"
                append_event_log(STATE_DIR / "agy-watch-guard.log", f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {sn} {m}")
                out = {"decision": "stop"} if cnt > 2 else {"decision": "continue", "reason": rsn}
        return json.dump(out, sys.stdout, ensure_ascii=False) or 0
    except Exception:
        return json.dump({"decision": "stop"} if cmd == "stop" else {"decision": "allow"}, sys.stdout, ensure_ascii=False) or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
