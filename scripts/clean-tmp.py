#!/usr/bin/env python3
"""清理仓库 `.hwf/tmp/` 过期已收尾目录，并回收安全过期 worktree、残留/孤儿 worktree 进程与孤儿临时依赖目录。"""

from __future__ import annotations

import argparse, os, re, shutil, sys, time
from collections import Counter
from pathlib import Path

if (_sd := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _sd)

from hwf_core.io import atomic_write_text, load_script, read_json_dict

_ISSUE_TOKEN_RE = re.compile(r"(?:^|(?<=[-_]))(?:issue-|i)?(\d{1,6})(?=$|[-_])", re.I)
_fs = lambda s: frozenset(s.split())
_SKIP = _fs("node_modules .git .nuxt .output .pnpm-store dist .cache .turbo .vite .next "
            "swift-cache __pycache__ .pytest_cache .mypy_cache .ruff_cache build out coverage")
_CD = _fs(".cache .vite .nuxt .output .next .turbo __pycache__ .pytest_cache .mypy_cache "
          ".ruff_cache coverage .nyc_output")
_CF = _fs(".eslintcache .stylelintcache .DS_Store Thumbs.db")


_LAZY_MODS = {
    "DISCOVERY": ("find-scheduler.py", "find_scheduler"),
    "_WR": ("wrapup.py", "wrapup"),
    "_STS": ("stop-test-services.py", "stop_test_services"),
}


def __getattr__(name: str):
    if name in _LAZY_MODS:
        fn, mn = _LAZY_MODS[name]
        return globals().setdefault(name, load_script(fn, module_name=mn))
    raise AttributeError(name)


_mod = lambda n: globals()[n] if n in globals() else __getattr__(n)
_is_orphan = lambda p: p.is_dir() and not p.is_symlink() and p.name.startswith(".node-modules-") and not (p / ".git").exists()
_is_known_cache_relpath = lambda rel: bool(p := Path(c).parts if (c := rel.strip().strip("/")) else ()) and (
    any(x in _CD for x in p) or p[-1] in _CF or p[-1].endswith(".tsbuildinfo"))
_matches_active_task = lambda dn, ts, ids: (
    any(dn == t or dn.startswith(f"{t}-") for t in ts) or any(m[1] in ids for m in _ISSUE_TOKEN_RE.finditer(dn)))
_matches_closed_issue = _matches_active_task
_pane_uses = lambda panes, rp: bool(_mod("_WR").pane_users(panes, rp))
_wt_subs = lambda root: sorted(
    s for d in root.iterdir() if d.is_dir() and not d.is_symlink()
    for s in d.iterdir() if s.is_dir() and not s.is_symlink())


def _try(fn, fb=None):
    try:
        return fn()
    except Exception:
        return fb


def _load_panes(wr, root: Path, panes=None):
    if panes is not None:
        return panes, None
    try:
        return wr.list_terminals(all_states=False), None
    except Exception as exc:
        return None, [(root, "pane_list_failed", str(exc))]


def _strip_known_cache_paths(wt_p: str, relpaths: list[str]) -> bool:
    root, ps = Path(wt_p).resolve(), set()
    try:
        for clean in (c for r in relpaths if (c := r.strip().strip("/"))):
            tgt = root / clean
            if (pr := tgt.parent.resolve()) != root and root not in pr.parents:
                return False
            shutil.rmtree(tgt) if (tgt.is_dir() and not tgt.is_symlink()) else tgt.unlink(missing_ok=True)
            ch, cur = [], tgt.parent
            while cur != root and root in cur.parents:
                ch.append(cur)
                cur.name in _CD and ps.update(ch)
                cur = cur.parent
    except OSError:
        return False
    [_try(lambda d=d: d.is_dir() and not any(d.iterdir()) and d.rmdir())
     for d in sorted(ps, key=lambda p: len(p.parts), reverse=True)]
    return _mod("_WR").unsaved_reason(wt_p) is None


def latest_mtime(path: Path, max_files: int = 50_000, *, fail_safe_on_cap: bool = False) -> float:
    lat, n = path.stat().st_mtime, 0
    for rt, ds, fs in os.walk(path):
        ds[:] = [d for d in ds if d not in _SKIP
                 and not d.endswith((".app", ".asar.unpacked", ".framework", ".dSYM"))
                 and not d.startswith(("asar-", "unpacked-", "hwf-inspect-"))]
        lat = max((_try(lambda p=Path(rt) / nm: p.lstat().st_mtime, lat) for nm in (*ds, *fs)), default=lat)
        if (n := n + len(fs)) >= max_files:
            return max(lat, time.time()) if fail_safe_on_cap else lat
    return lat


def find_nested_git_dirs(path: Path, *, max_depth: int = 4) -> list[Path]:
    """检测 .hwf/tmp 过期目录内是否误建了嵌套 Git worktree 或克隆，防止直接 rmtree 造成代码丢失。"""
    found: list[Path] = []
    for rt, ds, fs in os.walk(path):
        rel = Path(rt).relative_to(path)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if ".git" in fs or ".git" in ds:
            found.append(Path(rt) / ".git")
            ds[:] = [d for d in ds if d != ".git"]
        ds[:] = (
            [d for d in ds if d not in _SKIP
             and not d.endswith((".app", ".asar.unpacked", ".framework", ".dSYM"))]
            if depth < max_depth else []
        )
    return sorted(found)


def inspect_expired_dirs(repo: str, days: int, now: float) -> tuple[list[Path], list[tuple[Path, str, str]]]:
    disc = _mod("DISCOVERY")
    if not (tmp := Path(repo) / disc.INDEX_RELATIVE.parent).is_dir():
        return [], []
    keep, cut = {r.task for r in disc.active_rows(repo)} | {"archive"}, now - days * 86400
    rem, skipped = [], []
    for e in sorted(tmp.iterdir()):
        if not (e.is_dir() and not e.is_symlink() and e.name not in keep and latest_mtime(e) < cut):
            continue
        if nested := find_nested_git_dirs(e):
            sample = ", ".join(p.relative_to(e).as_posix() for p in nested[:3])
            more = f" 等 {len(nested)} 处" if len(nested) > 3 else ""
            skipped.append((e, "nested_git", f"含嵌套 .git（{sample}{more}），禁止直接 rmtree，请先核实推送并用 git worktree remove 清理"))
            continue
        rem.append(e)
    return rem, skipped


def expired_dirs(repo: str, days: int, now: float) -> list[Path]:
    return inspect_expired_dirs(repo, days, now)[0]


def _repo_sets(rp: str):
    disc = _mod("DISCOVERY")
    at, ct = _try(lambda: (a := {r.task for r in disc.active_rows(rp)},
                           {r.task for r in disc.latest_rows(rp) if not r.open and r.task not in a}), (set(), set()))
    ai = {m[1] for t in at if (m := re.search(r"-(\d+)$", t))}
    return at, ai, ct, {m[1] for t in ct if (m := re.search(r"-(\d+)$", t)) and m[1] not in ai}


def inspect_orphan_temp_dirs(days: int, now: float, *, panes=None):
    wr = _mod("_WR")
    if not (root := wr.worktree_root()).is_dir():
        return [], []
    panes, err = _load_panes(wr, root, panes)
    if err is not None:
        return [], err
    cut, rem, skip = now - days * 86400, [], []
    for sub in (s for s in _wt_subs(root) if _is_orphan(s)):
        blk = (("recent", f"未满 {days} 天") if latest_mtime(sub, fail_safe_on_cap=True) >= cut
               else ("pane_busy", "窗格占用") if _pane_uses(panes, os.path.realpath(sub)) else None)
        skip.append((sub, *blk)) if blk else rem.append(sub)
    return rem, skip


def _arch_wt(wr, wp: str, ar: str, base: str) -> bool:
    if (hr := wr.git(wp, "rev-parse", "HEAD")).returncode != 0 or not (head := hr.stdout.strip()):
        return False
    fmt = wr.git(wp, "format-patch", "--binary", "--stdout", f"{base}..HEAD")
    body = (fmt.stdout if (fmt.returncode == 0 and fmt.stdout.strip())
            else ((dr.stdout or f"# empty net diff vs {base} ({head})\n")
                  if (fmt.returncode == 0 and (dr := wr.git(wp, "diff", "--binary", f"{base}..HEAD")).returncode == 0)
                  else None))
    if not body:
        return False
    slug = lambda s, fb: re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-") or fb
    fn = f"{slug(Path(ar).name, 'repo')}--{slug(Path(wp).name, 'wt')}--{head[:10]}.patch"
    atomic_write_text(out := Path(ar) / ".hwf/tmp/archive/worktree-patches" / fn, body)
    return out.is_file() and out.stat().st_size > 0


def inspect_worktrees(repo: str, days: int, now: float, *, strip_caches: bool = False):
    wr, rrepo = _mod("_WR"), os.path.realpath(repo)
    if not (root := wr.worktree_root()).is_dir() or not (Path(rrepo) / ".git").exists():
        return [], []
    panes, err = _load_panes(wr, root)
    if err is not None:
        return [], err
    ps, fetched, rem, skip = _repo_sets(rrepo), {}, {}, []
    sc, cut = {rrepo: ps}, now - days * 86400
    acut, ucut = now - max(days, 14) * 86400, now - max(days, 30) * 86400
    is_act = lambda s, at, ai: (
        str((m := read_json_dict(s / ".hwf-owner.json", strict=False)).get("task") or "").strip() in at
        or str(m.get("issue") or "").lstrip("#").strip() in ai or _matches_active_task(s.name, at, ai))

    def _eval(sub: Path):
        if is_act(sub, ps[0], ps[1]):
            return "active_task", "INDEX 在途"
        if (sm := latest_mtime(sub, fail_safe_on_cap=True)) >= cut:
            return "recent", f"未满 {days} 天"
        if (rsub := os.path.realpath(sub)) == rrepo:
            return None
        try:
            ents = wr.list_worktrees(rsub)
        except Exception as exc:
            return "not_git_worktree", str(exc)[:120]
        if not ents or rsub == (wm := os.path.realpath(ents[0][0])) or not (Path(wm) / ".git").exists():
            return ("not_git_worktree", "非有效 worktree") if not ents else ("standalone_clone", "独立克隆")
        wm not in sc and sc.__setitem__(wm, tuple(a | b for a, b in zip(_repo_sets(wm), ps)))
        rat, rai, rct, rci = sc[wm]
        if is_act(sub, rat, rai):
            return "active_task", "主仓 INDEX 在途"
        se = [(p, b) for p, _, _, b in ents if (p == rsub or p.startswith(rsub + os.sep)) and p != wm]
        if not se or any(b for _, b in se):
            return ("bare_worktree", "含 bare") if se else ("not_git_worktree", "未登记 worktree")
        wm not in fetched and fetched.__setitem__(wm, wr.git(wm, "fetch", "--quiet", "origin").returncode == 0)
        if not fetched[wm]:
            return "fetch_failed", f"fetch 失败 ({wm})"
        can_a, caches, archs = (sm < acut and _matches_closed_issue(sub.name, rct, rci)) or sm < ucut, [], []
        for wp, _ in se:
            wt_t, mt = Path(wp) / ".hwf/tmp", Path(wm) / ".hwf/tmp"
            if _pane_uses(panes, wp):
                return "pane_busy", "窗格占用"
            if wt_t.is_dir() and any(
                not (dst := mt / (src := Path(rt) / fn).relative_to(wt_t)).is_file()
                or dst.stat().st_size != src.stat().st_size or dst.read_bytes() != src.read_bytes()
                for rt, _, fns in os.walk(wt_t) for fn in fns
            ):
                return "unique_hwf_tmp", "含独有 .hwf/tmp"
            if (why := wr.unsaved_reason(wp)) is not None:
                res = (wr.git(wp, "ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory", "-z")
                       if why == "有未跟踪文件" else None)
                ut = [x for x in res.stdout.split("\0") if x] if (res and res.returncode == 0) else []
                if why != "有未跟踪文件" or not ut or (nc := [p for p in ut if not _is_known_cache_relpath(p)]):
                    return "unsaved", f"{why} ({', '.join(nc[:5])})" if (why == "有未跟踪文件" and ut and nc) else why
                caches.append((wp, ut))
            if wr.saved_ref(wp, "") is None:
                base = next((
                    s for ref in ("origin/develop", "origin/main", "origin/master")
                    if (r := wr.git(wp, "merge-base", "HEAD", ref)).returncode == 0 and (s := r.stdout.strip())
                ), None)
                if not (can_a and base):
                    return "head_not_in_remote", "HEAD 未推 origin/*"
                archs.append((wp, wm, base))
        if strip_caches and any(not _arch_wt(wr, wp, ar, b) for wp, ar, b in archs):
            return "archive_patch_failed", "归档 patch 失败"
        if strip_caches and any(not _strip_known_cache_paths(wp, cp) for wp, cp in caches):
            return "cache_strip_failed", "剥离缓存后仍不干净"
        rem.update((Path(wp), wm) for wp, _ in se)
        return None

    for sub in (s for s in _wt_subs(root) if not _is_orphan(s)):
        (blk := _eval(sub)) and skip.append((sub, blk[0], blk[1]))
    return sorted(rem.items(), key=lambda it: str(it[0]).count(os.sep), reverse=True), skip


expired_worktrees_with_repos = lambda repo, days, now: inspect_worktrees(repo, days, now, strip_caches=False)[0]
expired_worktrees = lambda repo, days, now: [p for p, _ in expired_worktrees_with_repos(repo, days, now)]


def format_skipped_summary(skipped, *, max_details: int = 20) -> list[str]:
    if not skipped:
        return []
    cnts, nr = Counter(c for _, c, _ in skipped), [it for it in skipped if it[1] != "recent"]
    more = [f"... and {len(nr) - max_details} more expired kept worktree(s)"] if len(nr) > max_details else []
    return [f"skipped worktrees (total={len(skipped)}): " + ", ".join(f"{k}={cnts[k]}" for k in sorted(cnts)),
            *(f"kept worktree {p}: {c} ({d})" for p, c, d in nr[:max_details]), *more]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    for fl, kw in (("repo", {"nargs": "?", "default": os.getcwd()}), ("--days", {"type": int, "default": 10}),
                   ("--no-worktrees", {"action": "store_true"}), ("--dry-run", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    args, now, fail, skip = p.parse_args(argv), time.time(), False, []
    exp_dirs, skip_dirs = inspect_expired_dirs(args.repo, args.days, now)
    tgts = [(pt, "") for pt in exp_dirs]
    if not args.no_worktrees:
        wr = _mod("_WR")
        wts, skip = inspect_worktrees(args.repo, args.days, now, strip_caches=not args.dry_run)
        orph, osk = inspect_orphan_temp_dirs(args.days, now)
        skip += osk
        pruned = set()
        sts = _mod("_STS") if (wts or wr.worktree_root().is_dir()) else None
        for wp, wrp in wts:
            if args.dry_run:
                _, stop_lns = sts.stop_roots([str(wp)], dry_run=True, quiet_empty=True)
                [print(ln) for ln in stop_lns]
                print(f"would remove worktree {wp}")
                continue
            ok_s, stop_lns = sts.stop_roots([str(wp)], dry_run=False, quiet_empty=True)
            [print(ln) for ln in stop_lns]
            if not ok_s:
                fail = True
                print(f"failed worktree {wp}: 残留进程未退出，暂不删除", file=sys.stderr)
            elif (res := wr.git(wrp, "worktree", "remove", "--force", str(wp))).returncode == 0:
                pruned.add(wrp)
                print(f"removed worktree {wp}")
            else:
                fail = True
                print(f"failed worktree {wp}: {res.stderr.strip()}", file=sys.stderr)
        [wr.git(wrp, "worktree", "prune") for wrp in sorted(pruned)]
        if sts is not None and (wt_root := wr.worktree_root()).is_dir():
            ok_o, orph_lns = sts.prune_orphan_worktrees(str(wt_root), dry_run=args.dry_run)
            [print(ln) for ln in orph_lns]
            if not ok_o:
                fail = True
        tgts += [(op, "orphan dir ") for op in orph]
    for path, tag in tgts:
        if args.dry_run:
            print(f"would remove {tag}{path}")
        else:
            try:
                shutil.rmtree(path)
                print(f"removed {tag}{path}")
            except OSError as err:
                fail = bool(print(f"failed {tag}{path}: {err}", file=sys.stderr) or True)
    [print(f"kept tmp dir {p}: {c} ({d})") for p, c, d in skip_dirs]
    [print(ln) for ln in format_skipped_summary(skip)]
    return int(fail)


if __name__ == "__main__":
    sys.exit(main())
