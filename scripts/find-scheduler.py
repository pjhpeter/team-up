#!/usr/bin/env python3
"""只读发现本仓库可复用的 Herdr 调度者与 issue 归属路由（fail closed）。"""

from __future__ import annotations

import argparse, hashlib, json, os, re, subprocess, sys, time
from collections import namedtuple
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

if (_sd := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _sd)

import herdr_runtime as HR
from hwf_core.io import atomic_write_json, file_lock, file_stat_key, read_json, register_cache_clearer
from hwf_core.state_docs import (
    BARE_ISSUE_TASK_RE, CELL_SPLIT_RE as CELL_SPLIT, INDEX_RELATIVE, INDEX_STORE,
    ISSUE_URL_RE as ISSUE_URL, IndexRow, NAME_PREFIX, ROLE_LEDGER_INDEX,
    SCHEDULER_NAME_RE as SCHEDULER_NAME, TASK_ID_RE as TASK_ID, TERMINAL_STATUS,
    extract_scheduler_names as scheduler_names, parse_issue_triple, task_id_for,
)

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
INBOX_STATE = HWF_HOME / "state" / "gitlab-inbox.json"
CLAIMS_PATH = _DEFAULT_CLAIMS_PATH = INBOX_STATE.parent / "scheduler-claims.json"
CLAIM_TTL_S, EXIT_OK, EXIT_ERROR = 600, 0, 1
_ROW_RE = re.compile(r"^\|[ \t]*`*([A-Za-z0-9][A-Za-z0-9._-]*)`*[ \t]*\|[^|\n]*\|([^|\n]*)\|([^|\n]*)", re.M)
_IDX_C, _ORG_C, _ST_C, _LEDGER_G, Selection = {}, {}, {}, {}, namedtuple("Selection", "candidates skipped")


@lru_cache(maxsize=256)
def _rp(p: str) -> str:
    return os.path.realpath(p)


@lru_cache(maxsize=128)
def _pids(proj: str) -> tuple[str, str]:
    enc = proj.replace("/", "--")
    np = f"{enc}-{hashlib.sha256(proj.encode()).hexdigest()[:6]}" if "--" in proj else enc
    return f"{np}-", f"{proj.replace('/', '-')}-"


register_cache_clearer(lambda: (
    _IDX_C.clear(), _ORG_C.clear(), _ST_C.clear(), _LEDGER_G.clear(), _rp.cache_clear(), _pids.cache_clear()
))
bare_issue_iid = lambda t: m[1] if (m := BARE_ISSUE_TASK_RE.fullmatch(t.strip())) else None
task_of = lambda c: c[1].strip().strip("`")
index_cells = lambda ln: (
    c if ln.startswith("|") and len(c := CELL_SPLIT.split(ln)) > 1 and TASK_ID.fullmatch(task_of(c)) else None
)
claims_path = lambda: (
    Path(d) / "scheduler-claims.json"
    if CLAIMS_PATH == _DEFAULT_CLAIMS_PATH and (d := os.environ.get("HWF_STATE_DIR")) else CLAIMS_PATH
)


def sync_role_ledger(ledger: Path) -> None:
    """检测小文件原位覆写并重置 ROLE_LEDGER_INDEX（供收件箱与任务记录共用）。"""
    key, skey = os.path.abspath(str(ledger)), file_stat_key(ledger)
    if skey is None:
        _LEDGER_G.pop(key, None) is not None and ROLE_LEDGER_INDEX.clear()
        return
    if (prev := _LEDGER_G.get(key)) and prev[0] == skey:
        return
    head = b""
    if 0 < skey[2] <= 32768:
        try:
            with ledger.open("rb") as fh:
                head = fh.read(min(skey[2], 4096))
        except OSError:
            pass
    if prev and (
        prev[0][:2] != skey[:2] or skey[2] <= prev[0][2] or (prev[1] and not head.startswith(prev[1]))
    ):
        ROLE_LEDGER_INDEX.clear()
    _LEDGER_G[key] = (skey, head)


def _stat(p: str):
    try:
        st = os.stat(p)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _load_idx(repo: str):
    if (skey := _stat(p := f"{repo}/.hwf/tmp/INDEX.md")) is None:
        _IDX_C.pop(p, None)
        return (), {}
    if (hit := _IDX_C.get(p)) is not None and hit[0] == skey:
        return hit[1], hit[2]
    with open(p, "rb") as fh:
        raw = fh.read().decode("utf-8").replace("\r", "")
    if "\\|" in raw:
        rows, by_task = INDEX_STORE._load(repo)
    else:
        rows = tuple(
            IndexRow(m[1], sm[0] if (NAME_PREFIX in m[2] and (sm := SCHEDULER_NAME.search(m[2]))) else "", m[3].strip())
            for m in _ROW_RE.finditer(raw)
        )
        by_task = {r.task: r for r in rows}
    len(_IDX_C) >= 32 and _IDX_C.clear()
    _IDX_C[p] = (skey, rows, by_task)
    return rows, by_task


read_index, latest_rows = (lambda repo: list(_load_idx(repo)[0])), (lambda repo: list(_load_idx(repo)[1].values()))


def _parse_issue(url: str) -> tuple[str, str]:
    if (sep := url.find("/-/")) > 0 and 0 < (s := url.find("/", url.find("://") + 3)) < sep:
        t = url[sep + 3 :]
        rest = t[7:] if t.startswith("issues/") else (t[11:] if t.startswith("work_items/") else "")
        if rest and rest.isdigit():
            return url[s + 1 : sep].strip("/"), rest
    return (m["project"].strip("/"), m["iid"]) if (m := ISSUE_URL.search(url)) else ("", "")


def is_same_issue_task(task, expected_task) -> bool:
    if not (task and expected_task):
        return False
    sa, sb = str(task).strip(), str(expected_task).strip()
    norm = lambda s: re.sub(r"-[0-9a-f]{6}-(?=\d+$)", "-", s.replace("--", "-"))
    return (
        sa == sb or bool((iid := bare_issue_iid(sa)) and sb.endswith(f"-{iid}")) or norm(sa) == norm(sb)
    )


def open_origin_tasks(repo: str) -> frozenset[str]:
    if (skey := file_stat_key(p := Path(INBOX_STATE))) is None:
        _ORG_C.pop(str(p), None)
        return frozenset()
    if (hit := _ORG_C.get(str(p))) is None or hit[0] != skey:
        raw = json.loads(p.read_bytes())
        if not isinstance(raw, dict) or not isinstance(origins := (raw.get("origins") or {}), dict):
            raise ValueError("Invalid inbox state JSON")
        tmp = {}
        for url, o in origins.items():
            if (
                isinstance(o, dict) and (rr := o.get("repo"))
                and not (o.get("is_subtask") and str(o.get("release_mode") or "").lower() == "shared")
                and (pi := _parse_issue(str(url)))[1]
            ):
                b = tmp.setdefault(rp := _rp(rstr := str(rr)), set())
                np, op = _pids(pi[0])
                b.update((np + pi[1], op + pi[1]))
                rstr != rp and tmp.__setitem__(rstr, b)
        _ORG_C[str(p)] = hit = (skey, {k: frozenset(v) for k, v in tmp.items()})
    return hit[1][repo] if repo in hit[1] else hit[1].get(_rp(repo), frozenset())


def active_rows(repo: str) -> list[IndexRow]:
    bound = open_origin_tasks(repo)
    return [r for r in _load_idx(repo)[1].values() if r.open or r.task in bound]


def select_scheduler(agents, cwd: str, owners=frozenset(), claimed=frozenset()):
    target, cands, skipped = _rp(cwd), [], []
    for ag in agents:
        if not isinstance(name := ag.get("name"), str) or not name.startswith(NAME_PREFIX):
            continue
        if target not in (dirs := [_rp(v) for k in ("cwd", "foreground_cwd") if isinstance(v := ag.get(k), str) and v]):
            continue
        pane, st = ag.get("pane_id"), ag.get("agent_status")
        why = (
            "missing pane id" if not isinstance(pane, str) or not pane
            else f"status {st}" if st not in ("idle", "done")
            else "owns an open delivery in INDEX" if name in owners
            else "just picked by another entry" if pane in claimed
            else f"directory mismatch (cwd={ag.get('cwd')}, foreground_cwd={ag.get('foreground_cwd')})"
            if any(d != target for d in dirs)
            else "not interactive-ready" if (ag.get("launch_pending") or ag.get("interactive_ready") is False)
            else ""
        )
        skipped.append(f"{name}@{pane or '?'}: {why}") if why else cands.append(pane)
    return Selection(sorted(cands), skipped)


@contextmanager
def claims_locked():
    with file_lock((path := claims_path()).with_suffix(".lock")):
        now, raw = time.time(), read_json(path, default=None, strict=False) if path.exists() else {}
        if not isinstance(raw, dict):
            print("Scheduler claims unreadable, starting empty", file=sys.stderr)
            raw = {}
        claims = {
            str(p): float(at) for p, at in raw.items()
            if isinstance(at, (int, float)) and not isinstance(at, bool) and now - float(at) < CLAIM_TTL_S
        }
        yield claims
        atomic_write_json(path, claims, compact=True)


def claim_pane(pane: str, *, now=None) -> float:
    ts = time.time() if now is None else float(now)
    if pane:
        with claims_locked() as claims:
            claims[pane] = ts
    return ts


def release_claim(pane: str, *, only_before=None) -> bool:
    if not pane or not claims_path().exists():
        return False
    with claims_locked() as claims:
        if (rec := claims.get(pane)) is None or (only_before is not None and rec > only_before):
            return False
        return claims.pop(pane, None) is not None


def _state_text(repo: str, task: str) -> str:
    skey = _stat(p := f"{repo}/.hwf/tmp/{task}/STATE.md")
    if (hit := _ST_C.get(p)) is not None and hit[0] == skey:
        return hit[1]
    txt = ""
    if skey is not None:
        with open(p, "rb") as fh:
            txt = fh.read().decode("utf-8", "replace")
    len(_ST_C) >= 256 and _ST_C.clear()
    _ST_C[p] = (skey, txt)
    return txt


def _state_mentions(repo: str, row: IndexRow, url: str, proj: str, iid: str) -> bool:
    if not iid or not (text := _state_text(repo, row.task)):
        return False
    if f"/{proj}/-/issues/{iid}" in text or f"/{proj}/-/work_items/{iid}" in text:
        if re.search(rf"{re.escape(proj)}/-/(?:issues|work_items)/{iid}(?!\d)", text):
            return True
    elif url in text:
        return True
    return bool(row.task.startswith(_pids(proj)) and re.search(rf"(?<![\w/&])#{iid}(?!\d)", text))


def owner_of(url: str, repo: str, agents) -> dict[str, str | None]:
    all_rows, by_task = _load_idx(repo)
    proj, iid = _parse_issue(url or "")
    np, op = _pids(proj) if iid else ("", "")
    owner = by_task.get(np + iid) if iid else None
    if owner is None and iid and (cand := by_task.get(op + iid)) is not None:
        text = _state_text(repo, cand.task)
        if not (
            text and url not in text and "/-/" in text and (tr := parse_issue_triple(url))
            and (triples := [t for m in ISSUE_URL.finditer(text) if (t := parse_issue_triple(m[0]))])
            and tr not in triples and any(t[2] == tr[2] for t in triples)
        ):
            owner = cand
    bound = None
    if owner is None:
        bound = open_origin_tasks(repo)
        rows = [r for r in by_task.values() if r.open or r.task in bound]
        owner = next((r for r in reversed(rows) if _state_mentions(repo, r, url, proj, iid)), None)
    if owner is None:
        return {"task": None, "pane": None, "live_pane": None, "scheduler": None, "status": None}
    busy = False
    if not owner.open and owner.task not in (bound := open_origin_tasks(repo) if bound is None else bound):
        last_pos = {r.task: i for i, r in enumerate(all_rows)}
        others = [
            r for r in by_task.values()
            if (r.open or r.task in bound) and r.scheduler == owner.scheduler and r.task != owner.task
        ]
        busy = bool(others) and not any(
            last_pos[r.task] < last_pos[owner.task] or _state_mentions(repo, r, url, proj, iid) for r in others
        )
    lp = next((a.get("pane_id") for a in agents if owner.scheduler and a.get("name") == owner.scheduler), None)
    live = lp if isinstance(lp, str) and lp else None
    return {
        "task": owner.task, "pane": None if busy else live, "live_pane": live,
        "scheduler": owner.scheduler or None, "status": owner.status,
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cwd")
    p.add_argument("--owner-of", metavar="ISSUE_URL")
    args = p.parse_args(argv)
    try:
        agents = HR.list_agents(
            binary=os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc",
            detailed=not bool(args.owner_of), timeout=10,
        )
    except HR.HerdrRuntimeError as exc:
        raise RuntimeError(
            f"hc ls: CLI syntax/version mismatch (exit 2): {exc}" if exc.returncode == 2 else str(exc)
        ) from exc
    if not isinstance(agents, list) or not all(isinstance(a, dict) for a in agents):
        raise ValueError("Invalid Herdr agent inventory")
    if args.owner_of:
        return sys.stdout.write(json.dumps(owner_of(args.owner_of, args.cwd, agents))) and EXIT_OK
    owners = frozenset(r.scheduler for r in active_rows(args.cwd) if r.scheduler)
    with claims_locked() as claims:
        sel = select_scheduler(agents, args.cwd, owners, frozenset(claims))
        sel.candidates and claims.__setitem__(sel.candidates[0], time.time())
    sel.skipped and print("Skipped scheduler(s): " + "; ".join(sel.skipped), file=sys.stderr)
    sel.candidates and sys.stdout.write(sel.candidates[0])
    return EXIT_OK


def cli(argv=None) -> int:
    try:
        return main(argv)
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as err:
        return print(f"Scheduler discovery failed: {err}", file=sys.stderr) or EXIT_ERROR


if __name__ == "__main__":
    sys.exit(cli())
