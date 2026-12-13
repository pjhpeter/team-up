#!/usr/bin/env python3
"""关闭交付 worktree 内仍在监听端口的本地测试服务，并回读端口确认空闲。"""

import argparse, os, signal, sys, time
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.proc import pid_alive, run_cmd

AGENT_NAMES = frozenset({
    "omp", "codex", "claude", "pi", "herdr", "herdr-core", "herdr-app",
    "hc", "agy", "antigravity", "antigravity-cli", "droid",
})
LAUNCHER_NAMES = frozenset({"node", "bun", "deno", "env", "python", "python3"})
WRAPPER_NAMES = frozenset({"node", "bun", "pnpm", "npm", "npx", "yarn", "corepack"})
run = lambda argv: run_cmd(argv, timeout=15).stdout
under = lambda path, roots: any(path == r or path.startswith(r + os.sep) for r in roots)
def process_table():
    table = {}
    for ln in run(["ps", "-Ao", "pid=,ppid=,comm="]).splitlines():
        parts = ln.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), os.path.basename(parts[2].strip()), "")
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
    argv = ["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, uniq)), "-Fpn"]
    return {pid: os.path.realpath(p) for pid, p in _lsof_pairs(argv)}


def registered_port(worktree):
    gd = run(["git", "-C", worktree, "rev-parse", "--absolute-git-dir"]).strip()
    pf = Path(gd) / "dev-server-port" if gd else None
    return int(t) if (pf and pf.is_file() and (t := pf.read_text().strip()).isdigit()) else None


def is_agent_process(pid, table):
    if (e := table.get(pid)) is None:
        return False
    toks = e[2].split()
    if e[1].lower() in AGENT_NAMES or (toks and os.path.basename(toks[0]).lower() in AGENT_NAMES):
        return True
    i = 0
    while i < len(toks) and (head := os.path.basename(toks[i]).lower()) in LAUNCHER_NAMES:
        i += 1
        while i < len(toks) and (toks[i].startswith("-") or (head == "env" and "=" in toks[i])):
            i += 1
        if i < len(toks) and os.path.basename(toks[i]).lower() in AGENT_NAMES:
            return True
    return False


def ancestors(start_pid, table):
    chain, cur = set(), start_pid
    while cur > 1 and cur not in chain and (e := table.get(cur)) is not None:
        chain.add(cur)
        cur = e[0]
    return chain | ({cur} if cur > 1 else set())


def select(roots):
    listeners, table = listening(), process_table()
    cwd_of, prot = cwds(listeners), ancestors(os.getpid(), table)
    targets = {pid: pts for pid, pts in listeners.items()
               if pid in cwd_of and under(cwd_of[pid], roots) and pid not in prot and not is_agent_process(pid, table)}
    tops = set()
    for pid in targets:
        top = pid
        while True:
            pp = table.get(top, (0, "", ""))[0]
            par = table.get(pp)
            if (pp <= 1 or par is None or pp in prot or is_agent_process(pp, table)
                    or par[1].lower() not in WRAPPER_NAMES or not under(cwds([pp]).get(pp, ""), roots)):
                break
            top = pp
        tops.add(top)
    found = set(tops)
    while added := {p for p, (pp, _, _) in table.items() if pp in found and p not in found}:
        found |= added
    return targets, {p for p in found if p not in prot and not is_agent_process(p, table)}, table


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("worktrees", {"nargs": "*"}), ("--port", {"type": int, "action": "append", "default": []}),
                   ("--dry-run", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    p.add_argument("--repo", "--worktree", dest="extra", action="append", default=[])
    a = p.parse_args(argv)
    if not (raws := [*a.worktrees, *a.extra]) and not a.port:
        p.error("至少提供一个 worktree 路径或 --port 端口")
    roots = [rp for raw in raws if os.path.isdir(rp := os.path.realpath(raw)) or print(f"skip: {raw} not a dir")]
    ports = set(a.port) | {pt for r in roots if (pt := registered_port(r))}
    targets, victims, table = select(roots) if roots else ({}, set(), {})
    for pid in sorted(targets):
        verb, cmd = ("would stop" if a.dry_run else "stop"), table.get(pid, (0, "", ""))[2][:160]
        print(f"{verb}: pid={pid} ports={sorted(targets[pid])} cmd={cmd}")
        ports.update(targets[pid])
    if a.dry_run:
        print(f"dry-run: {len(victims)} process(es) in {len(targets)} service tree(s)")
        return 0
    for pid in victims:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    dl = time.time() + 5.0
    while any(pid_alive(v) for v in victims) and time.time() < dl:
        time.sleep(0.2)
    if stub := {v for v in victims if pid_alive(v)}:
        print(f"SIGKILL: {sorted(stub)}")
        for pid in stub:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    left = select(roots)[0] if roots else {}
    busy = {pt: pid for pid, owned in listening().items() for pt in owned if pt in ports}
    out = [f"RESIDUE: pid={pid} ports={sorted(owned)} still listening" for pid, owned in sorted(left.items())]
    out += [f"RESIDUE: port {pt} busy (pid={busy[pt]})" if pt in busy else f"port {pt} free" for pt in sorted(ports)]
    print("\n".join(out) if out else "no listening service inside worktree(s)")
    return 1 if left or busy else 0


if __name__ == "__main__":
    sys.exit(main())
