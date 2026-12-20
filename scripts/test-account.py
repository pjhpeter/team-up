#!/usr/bin/env python3
"""跨调度者分配自动化测试登录账号：同一账号同一时间只给一个任务（issue）使用。"""

import argparse, json, os, re, sys, time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.accounts import (
    is_non_login_fingerprint, normalize_tag as _ntag, normalize_tags as _ntags, parse_account_entries,
)
from hwf_core.io import atomic_write_json, file_lock, hwf_home, locked_json, mask_secret, read_json_dict
from hwf_core.state_docs import INDEX_STORE

HWF_HOME = hwf_home()
CLAIMS_PATH, META_PATH = HWF_HOME / "state/test-accounts.json", HWF_HOME / "state/test-account-meta.json"
DEFAULT_POOL_PATH = Path(
    os.environ.get("HWF_TEST_ACCOUNTS_FILE", Path.home() / ".agents/secrets/look-ai-test-accounts.md")
)
EXIT_OK, EXIT_ERROR, EXIT_ALL_BUSY = 0, 1, 3
_PLAN_PAID = frozenset({"paid", "plus", "pro"})
_ISSUE_RE = re.compile(r"(?:^#?|/(?:issues|work_items)/)(\d+)/?(?:[#?].*)?$")
holder_of = lambda task, issue: f"{task}#{ni}" if (ni := normalize_issue(issue)) else task
mask_account = lambda a: "***" if not (c := a.strip()) else (
    f"{c[:1]}***" if ("@" not in c and len(c) <= 4) else (mask_secret(c, keep=2) or "***")
)
normalize_issue = lambda raw: (
    None if raw is None or not (t := raw.strip().strip("`'\"")) else (m.group(1) if (m := _ISSUE_RE.search(t)) else t)
)
task_closed = lambda repo, task: (
    bool(rows := [r for r in INDEX_STORE.read_index(repo) if r.task == task]) and not rows[-1].open
)


def _req(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def _reconcile_plan_tags(base, over, rem=frozenset()):
    if "free" in over and (over & _PLAN_PAID):
        raise ValueError("互斥套餐标签：free 与 paid/plus/pro")
    m = set(base) - set(rem)
    m = m - {"free"} if (over & _PLAN_PAID) else (m - _PLAN_PAID if "free" in over else m)
    m = (m | over) - set(rem)
    return m - {"free"} if ("free" in m and (m & _PLAN_PAID)) else m


def normalize_account(raw):
    _req(acc := raw.strip().strip("`'\"“”‘’").strip(), f"无效账号：{raw!r}")
    return acc


def load_account_meta_full(meta_path=None):
    out = {}
    for k, v in read_json_dict(META_PATH if meta_path is None else meta_path).items():
        if not (acc := str(k).strip().strip("`'\"“”‘’").strip()):
            continue
        note = str(v.get("note") or "") if isinstance(v, dict) else ""
        if is_non_login_fingerprint(acc, note):
            continue
        tags = _ntags(v.get("tags", []) if isinstance(v, dict) else (v if isinstance(v, list) else []))
        rem = _ntags(v.get("removed_tags", []) if isinstance(v, dict) else ())
        out[acc] = (tags, rem)
    return out


def update_account_tags(account, *, add_tags=(), remove_tags=(), note="", meta_path=None):
    acc, path = normalize_account(account), (META_PATH if meta_path is None else meta_path)
    add, rem = _ntags(add_tags), _ntags(remove_tags)
    _reconcile_plan_tags(set(), add)
    rem |= {"free"} if (add & _PLAN_PAID) else (_PLAN_PAID if "free" in add else set())
    with locked_json(path, lock_path=path.with_suffix(".lock")) as loaded:
        e = loaded.get(acc) if isinstance(loaded.get(acc), dict) else {}
        all_r = (_ntags(e.get("removed_tags")) | rem) - add
        tags = sorted(_reconcile_plan_tags(_ntags(e.get("tags")), add, all_r))
        n = note.strip()[:200] or e.get("note")
        loaded[acc] = {"tags": tags, "removed_tags": sorted(all_r),
                       "updated_at": int(time.time()), **({"note": n} if n else {})}
    return tags


def parse_accounts_pool(pool_path=None, meta_path=None):
    path = DEFAULT_POOL_PATH if pool_path is None else pool_path
    ordered = {e["account"]: set(e["tags"]) for e in parse_account_entries(path)}
    for acc, (ex, rem) in load_account_meta_full(meta_path).items():
        ordered[acc] = _reconcile_plan_tags(ordered.get(acc, set()), ex, rem)
    return [{"account": a, "masked": mask_account(a), "tags": sorted(t)} for a, t in ordered.items()]


def canonicalize_claims(raw_claims):
    _req(isinstance(raw_claims, dict), f"占用表须为 JSON 对象：{CLAIMS_PATH}")
    cleaned = {}
    for rk, rv in raw_claims.items():
        _req(isinstance(rv, dict), f"条目格式异常({rk!r})")
        acc, e = normalize_account(str(rk)), dict(rv)
        ni = normalize_issue(e.get("issue"))
        if "task" in e:
            e["issue"], e["holder"] = ni, holder_of(e["task"], ni)
        if acc in cleaned:
            p = cleaned[acc]
            pc = bool(p.get("repo") and task_closed(p["repo"], p["task"]))
            cc = bool(e.get("repo") and task_closed(e["repo"], e["task"]))
            if not ((pc and not cc) or (pc == cc and int(e.get("at", 0)) < int(p.get("at", 0)))):
                continue
        cleaned[acc] = e
    return cleaned


@contextmanager
def claims_locked():
    CLAIMS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(CLAIMS_PATH.with_suffix(".lock")):
        try:
            loaded = read_json_dict(CLAIMS_PATH, strict=True)
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"占用表无法解析：{exc}") from exc
        claims = canonicalize_claims(loaded)
        yield claims
        atomic_write_json(CLAIMS_PATH, claims)


def drop_finished(claims):
    freed = [a for a, c in claims.items() if c.get("repo") and task_closed(c["repo"], c["task"])]
    return [claims.pop(a) and a for a in freed]


def claim(repo, task, issue, candidates):
    ni, holder = normalize_issue(issue), holder_of(task, issue)
    norm = list(dict.fromkeys(normalize_account(c) for c in candidates))
    with claims_locked() as claims:
        for a in drop_finished(claims):
            print(f"已收尾释放：{a}", file=sys.stderr)
        if reuse := next((a for a in norm if claims.get(a, {}).get("holder") == holder), None):
            return reuse
        if free := next((a for a in norm if a not in claims), None):
            others = [k for k, c in claims.items() if c.get("holder") == holder]
            claims[free] = {"holder": holder, "task": task, "issue": ni,
                            "repo": str(Path(repo).resolve()), "at": int(time.time())}
            if others:
                print(f"提示：{holder} 同时还持有 {', '.join(others)}", file=sys.stderr)
            return free
        for a in norm:
            print(f"{a} 被占用：{claims[a]['holder']}", file=sys.stderr)
        return None


def release(task, issue, accounts=None):
    ni = normalize_issue(issue)
    targets = list(dict.fromkeys(normalize_account(a) for a in accounts)) if accounts else None
    _req(task is not None or targets is not None, "release 需 --task 或 --account")
    with claims_locked() as claims:
        if targets is not None:
            bad = [f"{a}({claims[a]['holder']})" for a in targets if a in claims and (
                (task is not None and claims[a].get("task") != task)
                or (ni is not None and claims[a].get("issue") != ni)
            )]
            _req(not bad, f"非本任务账号：{', '.join(bad)}")
            freed = [a for a in targets if a in claims]
            if task is None and ni is None:
                for a in freed:
                    print(f"释放 {a}（原归属 {claims[a].get('holder', '未知')}）", file=sys.stderr)
        else:
            freed = [a for a, c in claims.items() if c.get("task") == task and (ni is None or c.get("issue") == ni)]
        for a in freed:
            del claims[a]
    return freed


def filter_candidates_by_tags(candidates, *, pool_path=None, meta_path=None, require_tags=(), exclude_tags=()):
    req, exc, pool = _ntags(require_tags), _ntags(exclude_tags), parse_accounts_pool(pool_path, meta_path)
    tby = {it["account"]: set(it["tags"]) for it in pool}
    src = [normalize_account(c) for c in candidates] if candidates else [it["account"] for it in pool]
    uniq = list(dict.fromkeys(src))
    if not req and not exc:
        return uniq
    return [a for a in uniq if req <= tby.get(a, set()) and not (exc & tby.get(a, set()))]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub, app = p.add_subparsers(dest="cmd", required=True), {"action": "append", "default": []}
    for nm, spec in (
        ("claim", (("--repo", {"required": True}), ("--task", {"required": True}), ("--issue", {}),
                   ("--candidates", {"nargs": "+"}), ("--pool-file", {"type": Path}),
                   ("--require-tag", app), ("--exclude-tag", app))),
        ("release", (("--task", {}), ("--issue", {}),
                     ("--account", {"dest": "accounts", "action": "extend", "nargs": "+"}))),
        ("tag", (("--account", {"required": True}), ("--add", app), ("--remove", app), ("--note", {"default": ""}))),
        ("pool", (("--pool-file", {"type": Path}), ("--require-tag", app), ("--exclude-tag", app))), ("list", ()),
    ):
        sp = sub.add_parser(nm)
        for fl, kw in spec:
            sp.add_argument(*(("--account", "--accounts") if nm == "release" and fl == "--account" else (fl,)), **kw)
    o = p.parse_args(argv)
    try:
        if o.cmd == "claim":
            _req(o.candidates or o.pool_file or o.require_tag or o.exclude_tag, "claim 需指定候选源")
            flt = filter_candidates_by_tags(o.candidates, pool_path=o.pool_file,
                                            require_tags=o.require_tag, exclude_tags=o.exclude_tag)
            if not flt or (acc := claim(o.repo, o.task, o.issue, flt)) is None:
                print("无可用候选账号" if not flt else "候选账号全忙", file=sys.stderr)
                return EXIT_ALL_BUSY
            print(acc)
        elif o.cmd == "release":
            if not o.task and not o.accounts:
                p.error("release 需 --task 或 --account")
            print(json.dumps({"released": release(o.task, o.issue, o.accounts)}, ensure_ascii=False))
        elif o.cmd == "tag":
            upd = update_account_tags(o.account, add_tags=o.add, remove_tags=o.remove, note=o.note)
            print(json.dumps({"account": mask_account(normalize_account(o.account)), "tags": upd}, ensure_ascii=False))
        else:
            with claims_locked() as claims:
                drop_finished(claims)
                snap = dict(claims)
            ok = set(filter_candidates_by_tags(None, pool_path=o.pool_file, require_tags=o.require_tag,
                                               exclude_tags=o.exclude_tag)) if o.cmd == "pool" else set()
            out = snap if o.cmd == "list" else [
                {"account": i["masked"], "tags": i["tags"], "busy": i["account"] in snap,
                 "holder": snap.get(i["account"], {}).get("holder")}
                for i in parse_accounts_pool(o.pool_file) if i["account"] in ok
            ]
            print(json.dumps(out, ensure_ascii=False, indent=2))
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
