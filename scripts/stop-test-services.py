#!/usr/bin/env python3
"""关闭交付 worktree 内仍在监听端口的本地测试服务与脱离编码 Agent 的残留进程，并支持回收已删除 worktree 的孤儿进程。"""

import argparse, os, signal, sys, time
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.proc import pid_alive, run_cmd

CODING_AGENT_NAMES = frozenset({
    "omp", "codex", "claude", "pi", "agy", "antigravity", "antigravity-cli", "droid",
})
AGENT_NAMES = CODING_AGENT_NAMES | frozenset({"herdr", "herdr-core", "herdr-app", "hc"})
LAUNCHER_NAMES = frozenset({"node", "bun", "deno", "env", "python", "python3"})
WRAPPER_NAMES = frozenset({"node", "bun", "pnpm", "pnpm-native", "npm", "npx", "yarn", "corepack"})
SHELL_NAMES = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh", "login", "tmux", "screen"})
# 带单参数值的常见运行时选项（跳过其参数值，避免误把 --require 后面的路径当成入口脚本）
_LAUNCHER_VAL_FLAGS = frozenset({"-r", "--require", "--import", "--loader", "--conditions", "-C"})
# 排除 macOS 系统服务与用户桌面 App，防止误杀编辑器/浏览器本体或 Agent 内置桌面助手
_SYSTEM_APP_PREFIXES = ("/Applications/", "/System/", "/usr/libexec/", "/Library/Apple/")
_SCRIPTS_DIR = os.path.realpath(str(Path(__file__).resolve().parent))


def run(argv):
    try:
        return run_cmd(argv, timeout=15).stdout
    except OSError:
        return ""


under = lambda path, roots: bool(path) and any(path == r or path.startswith(r + os.sep) for r in roots)
_norm = lambda path: os.path.realpath(path) if path else ""
_matches_roots = lambda path, raw_roots, real_roots: under(path, raw_roots) or under(_norm(path), real_roots)


def process_table():
    table = {}
    for ln in run(["ps", "-Ao", "pid=,ppid=,stat=,comm="]).splitlines():
        parts = ln.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit() and not parts[2].startswith("Z"):
            table[int(parts[0])] = (int(parts[1]), os.path.basename(parts[3].strip()), "")
    for ln in run(["ps", "-Ao", "pid=,command="]).splitlines():
        parts = ln.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and (pid := int(parts[0])) in table:
            ppid, name, _ = table[pid]
            table[pid] = (ppid, name, parts[1])
    return table


def _lsof_pairs(argv):
    out, pid = [], 0
    for ln in run(argv).splitlines():
        if ln.startswith("p"):
            pid = int(ln[1:])
        elif ln.startswith("n") and pid:
            out.append((pid, ln[1:]))
    return out


def listening():
    res = {}
    for pid, name in _lsof_pairs(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"]):
        if (pt := name.rsplit(":", 1)[-1]).isdigit():
            res.setdefault(pid, set()).add(int(pt))
    return res


def cwds(pids):
    if not (uniq := sorted(set(pids))):
        return {}
    if Path("/proc").is_dir():
        res = {}
        for pid in uniq:
            with suppress(OSError):
                raw = os.readlink(f"/proc/{pid}/cwd")
                res[pid] = os.path.realpath(raw[:-10] if raw.endswith(" (deleted)") else raw)
        return res
    res = {}
    for i in range(0, len(uniq), 200):
        argv = ["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, uniq[i : i + 200])), "-Fpn"]
        res.update({pid: os.path.realpath(p) for pid, p in _lsof_pairs(argv)})
    return res


def registered_port(worktree):
    gd = run(["git", "-C", worktree, "rev-parse", "--absolute-git-dir"]).strip()
    pf = Path(gd) / "dev-server-port" if gd else None
    return int(t) if (pf and pf.is_file() and (t := pf.read_text().strip()).isdigit()) else None


def _matches_agent_names(pid, table, names):
    if (e := table.get(pid)) is None:
        return False
    toks = e[2].split()
    if e[1].lower() in names or (toks and os.path.basename(toks[0]).lower() in names):
        return True
    i = 0
    while i < len(toks) and (head := os.path.basename(toks[i]).lower()) in LAUNCHER_NAMES:
        i += 1
        while i < len(toks) and (toks[i].startswith("-") or (head == "env" and "=" in toks[i])):
            i += 1
        if i < len(toks) and os.path.basename(toks[i]).lower() in names:
            return True
    return False


def is_agent_process(pid, table):
    return _matches_agent_names(pid, table, AGENT_NAMES)


def is_coding_agent_process(pid, table):
    return _matches_agent_names(pid, table, CODING_AGENT_NAMES)


def _exec_paths(cmd):
    """仅提取进程自身可执行文件与经 launcher 调起的入口脚本绝对路径，不扫普通命令行参数。"""
    toks = (cmd or "").split()
    if not toks:
        return ()
    paths = [toks[0]] if toks[0].startswith("/") else []
    i = 0
    while i < len(toks) and (head := os.path.basename(toks[i]).lower()) in LAUNCHER_NAMES:
        i += 1
        while i < len(toks):
            t = toks[i]
            if head == "env" and "=" in t and not t.startswith("/"):
                i += 1
            elif t in _LAUNCHER_VAL_FLAGS:
                i += 2
            elif t.startswith("-"):
                i += 1
            else:
                break
        if i < len(toks) and toks[i].startswith("/"):
            paths.append(toks[i])
    return tuple(paths)


def _is_hwf_script(pid, table):
    if (e := table.get(pid)) is None:
        return False
    return any(_matches_roots(p, (_SCRIPTS_DIR,), (_SCRIPTS_DIR,)) for p in _exec_paths(e[2]))


def _is_system_or_desktop_app(cmd):
    s = (cmd or "").lstrip()
    if s.startswith("/Applications/Xcode.app/Contents/Developer/"):
        return False
    return s.startswith(_SYSTEM_APP_PREFIXES)


def ancestors(start_pid, table):
    chain, cur = set(), start_pid
    while cur > 1 and cur not in chain and (e := table.get(cur)) is not None:
        chain.add(cur)
        cur = e[0]
    return chain | ({cur} if cur > 1 else set())


def _expand_descendants(seeds, table, exclude=()):
    found = set(seeds) - set(exclude)
    while added := {p for p, (pp, _, _) in table.items() if pp in found and p not in found and p not in exclude}:
        found |= added
    return found


def _protection_sets(table):
    prot = ancestors(os.getpid(), table)
    agent_pids = {p for p in table if is_agent_process(p, table)}
    agent_anc = set().union(*(ancestors(p, table) for p in agent_pids)) if agent_pids else set()
    hwf_pids = {p for p in table if _is_hwf_script(p, table)}
    hard_prot = prot | agent_pids | agent_anc | hwf_pids
    coding_pids = {p for p in table if is_coding_agent_process(p, table)}
    # 保护活着的编码 Agent 及其非监听子进程（如 node_repl、codex-code-mode-host、正在跑的 lint/type-check）
    coding_desc = _expand_descendants(coding_pids, table)
    return hard_prot, coding_desc


def _non_listening_candidates(table, hard_prot, coding_desc):
    return {
        pid for pid, (_, comm, cmd) in table.items()
        if pid not in hard_prot
        and pid not in coding_desc
        and comm.lower().lstrip("-") not in SHELL_NAMES
        and not _is_system_or_desktop_app(cmd)
    }


def _cwd_for(pid, cwd_of):
    if pid not in cwd_of:
        cwd_of.update(cwds([pid]))
    return cwd_of.get(pid, "")


def select(roots):
    raw_roots, real_roots = list(roots), [_norm(r) for r in roots]
    listeners, table = listening(), process_table()
    hard_prot, coding_desc = _protection_sets(table)
    nl_cands = _non_listening_candidates(table, hard_prot, coding_desc)
    cwd_of = cwds(set(listeners) | nl_cands)

    # 1. 监听端口的服务：保留原有逻辑（即便是活跃 Agent 起的本地 dev server 也可显式停服）
    listen_targets = {
        pid: pts for pid, pts in listeners.items()
        if pid not in hard_prot and _matches_roots(cwd_of.get(pid, ""), raw_roots, real_roots)
    }
    listen_tops = set()
    for pid in listen_targets:
        top = pid
        while True:
            pp = table.get(top, (0, "", ""))[0]
            par = table.get(pp)
            if (pp <= 1 or par is None or pp in hard_prot
                    or par[1].lower() not in WRAPPER_NAMES
                    or not _matches_roots(_cwd_for(pp, cwd_of), raw_roots, real_roots)):
                break
            top = pp
        listen_tops.add(top)
    listen_victims = _expand_descendants(listen_tops, table, exclude=hard_prot)

    # 2. 不监听端口但已脱离编码 Agent 的残留 worktree 进程（单测、esbuild、Electron、构建器等）
    extra_hits = {
        pid for pid in nl_cands
        if pid not in listen_victims and (
            _matches_roots(cwd_of.get(pid, ""), raw_roots, real_roots)
            or any(_matches_roots(ep, raw_roots, real_roots) for ep in _exec_paths(table[pid][2]))
        )
    }
    extra_tops = set()
    for pid in extra_hits:
        top = pid
        while True:
            pp = table.get(top, (0, "", ""))[0]
            par = table.get(pp)
            if pp <= 1 or par is None or pp in hard_prot or pp in coding_desc:
                break
            if pp in extra_hits or (
                par[1].lower() in WRAPPER_NAMES and _matches_roots(_cwd_for(pp, cwd_of), raw_roots, real_roots)
            ):
                top = pp
            else:
                break
        extra_tops.add(top)
    extra_victims = _expand_descendants(extra_tops, table, exclude=hard_prot | coding_desc)

    targets = {**listen_targets, **{pid: set() for pid in extra_tops if pid not in listen_targets}}
    return targets, listen_victims | extra_victims, table


def _missing_worktree_dir(path, root_raw, root_real):
    """若路径位于 <wt_root>/<repo>/<wt> 下且该二级 worktree 目录已不存在，则返回该缺失目录路径。"""
    if not path:
        return None
    for base, cand in ((root_raw, path), (root_real, _norm(path))):
        if not base or not cand.startswith(base + os.sep):
            continue
        parts = cand[len(base) + 1 :].split(os.sep)
        if len(parts) >= 2 and parts[0] and parts[1]:
            wt_dir = os.path.join(root_real, parts[0], parts[1])
            return None if os.path.exists(wt_dir) else wt_dir
    return None


def select_orphan_worktrees(wt_root):
    root_raw, root_real = str(wt_root).rstrip(os.sep), _norm(str(wt_root)).rstrip(os.sep)
    if not root_real or not os.path.isdir(root_real):
        return {}, set(), {}
    table = process_table()
    hard_prot, coding_desc = _protection_sets(table)
    cands = _non_listening_candidates(table, hard_prot, coding_desc)
    cwd_of = cwds(cands)

    hit_wt = {}
    for pid in cands:
        missing = _missing_worktree_dir(cwd_of.get(pid, ""), root_raw, root_real)
        if missing is None:
            for ep in _exec_paths(table[pid][2]):
                if (missing := _missing_worktree_dir(ep, root_raw, root_real)) is not None:
                    break
        if missing is not None:
            hit_wt[pid] = missing

    tops = set()
    for pid in hit_wt:
        top = pid
        while True:
            pp = table.get(top, (0, "", ""))[0]
            if pp <= 1 or pp in hard_prot or pp in coding_desc or pp not in hit_wt:
                break
            top = pp
        tops.add(top)
    victims = _expand_descendants(tops, table, exclude=hard_prot | coding_desc)
    return {pid: hit_wt[pid] for pid in tops}, victims, table


def _terminate(victims):
    logs = []
    if not victims:
        return logs
    for pid in victims:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    dl = time.time() + 5.0
    while any(pid_alive(v) for v in victims) and time.time() < dl:
        time.sleep(0.2)
    if stub := {v for v in victims if pid_alive(v)}:
        logs.append(f"SIGKILL: {sorted(stub)}")
        for pid in stub:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    return logs


def stop_roots(roots, ports=(), *, dry_run=False, quiet_empty=False):
    ports = set(ports) | {pt for r in roots if (pt := registered_port(r))}
    targets, victims, table = select(roots) if roots else ({}, set(), {})
    lines = []
    for pid in sorted(targets):
        verb, cmd = ("would stop" if dry_run else "stop"), table.get(pid, (0, "", ""))[2][:160]
        lines.append(f"{verb}: pid={pid} ports={sorted(targets[pid])} cmd={cmd}")
        ports.update(targets[pid])
    if dry_run:
        if not quiet_empty or victims or targets:
            lines.append(f"dry-run: {len(victims)} process(es) in {len(targets)} service tree(s)")
        return True, lines
    lines.extend(_terminate(victims))
    left = select(roots)[0] if roots else {}
    busy = {pt: pid for pid, owned in listening().items() for pt in owned if pt in ports}
    out = [
        f"RESIDUE: pid={pid} ports={sorted(owned)} still {'listening' if owned else 'running'}"
        for pid, owned in sorted(left.items())
    ]
    out += [f"RESIDUE: port {pt} busy (pid={busy[pt]})" if pt in busy else f"port {pt} free" for pt in sorted(ports)]
    if out:
        lines.extend(out)
    elif not quiet_empty and not lines:
        lines.append("no listening service inside worktree(s)")
    return not (left or busy), lines


def prune_orphan_worktrees(wt_root, *, dry_run=False):
    orphans, victims, table = select_orphan_worktrees(wt_root)
    if not orphans:
        return True, []
    lines = []
    for pid, wt_dir in sorted(orphans.items()):
        verb, cmd = ("would stop orphan" if dry_run else "stop orphan"), table.get(pid, (0, "", ""))[2][:160]
        lines.append(f"{verb}: pid={pid} missing_worktree={wt_dir} cmd={cmd}")
    if dry_run:
        lines.append(f"dry-run: {len(victims)} orphan process(es) in {len(orphans)} missing worktree(s)")
        return True, lines
    lines.extend(_terminate(victims))
    left, _, _ = select_orphan_worktrees(wt_root)
    lines.extend(
        f"RESIDUE: orphan pid={pid} missing_worktree={wt_dir} still running"
        for pid, wt_dir in sorted(left.items())
    )
    return not left, lines


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("worktrees", {"nargs": "*"}), ("--port", {"type": int, "action": "append", "default": []}),
                   ("--prune-orphan-worktrees", {"default": ""}), ("--dry-run", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    p.add_argument("--repo", "--worktree", dest="extra", action="append", default=[])
    a = p.parse_args(argv)
    if not (raws := [*a.worktrees, *a.extra]) and not a.port and not a.prune_orphan_worktrees:
        p.error("至少提供一个 worktree 路径、--port 端口或 --prune-orphan-worktrees 目录")
    ok = True
    if raws or a.port:
        roots = [rp for raw in raws if os.path.isdir(rp := os.path.realpath(raw)) or print(f"skip: {raw} not a dir")]
        ok_r, lines = stop_roots(roots, a.port, dry_run=a.dry_run)
        for ln in lines:
            print(ln)
        ok = ok and ok_r
    if a.prune_orphan_worktrees:
        ok_o, olines = prune_orphan_worktrees(a.prune_orphan_worktrees, dry_run=a.dry_run)
        for ln in olines:
            print(ln)
        ok = ok and ok_o
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
