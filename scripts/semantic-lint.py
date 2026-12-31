#!/usr/bin/env python3
"""团队铁律语义预检（Jev Gate ④）：读取 jev-gates.json 动态规则并行扫描冻结 git diff。"""

import argparse, hashlib, json, re, subprocess, sys, time
from collections import namedtuple
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jev_client as JC, jev_gates as JG
from hwf_core.io import atomic_write_text, file_cache_key, norm_relpath, register_cache_clearer

EXIT_OK, EXIT_USAGE, EXIT_CRITICAL = 0, 1, 2
DEFAULT_THRESHOLD, MAX_DIFF_CHARS, CHUNK_DIFF_CHARS, MAX_CACHE_ENTRIES = 0.80, 240_000, 32_000, 2000
LOCKFILES = frozenset({
    "pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lockb", "Cargo.lock", "poetry.lock", "uv.lock",
})
TEST_DIRS = frozenset({"tests", "test", "__tests__", "__mocks__"})
DOC_EXTS = frozenset({".md", ".mdx", ".txt", ".rst", ".adoc"})
DOC_NAMES = frozenset({"README", "LICENSE", "CHANGELOG", "NOTICE"})
HUNK_RE = re.compile(r"^(@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@)")
_C_ESC_RE = re.compile(r'\\([0-7]{3}|[abfnrtv\\"])')
_C_ESC = {"a": b"\a", "b": b"\b", "f": b"\f", "n": b"\n", "r": b"\r", "t": b"\t", "v": b"\v", "\\": b"\\", '"': b'"'}
_DIFF_HDR_RE = re.compile(r'^diff --git (?:"a/(?:[^"\\]|\\.)*"|a/\S+)\s+("b/(?:[^"\\]|\\.)*"|b/.+)$')
_LINT_CACHE = {}

RuleSpec = namedtuple(
    "RuleSpec", ("rule_id", "severity", "title_zh", "fix_hint_zh", "instructions_en", "true_en", "false_en",
                 "threshold", "protected", "scope", "added_only"),
    defaults=(DEFAULT_THRESHOLD, False, "all", False),
)
DiffFile = namedtuple("DiffFile", ("path", "raw_lines", "is_lockfile", "is_test", "is_doc"))


def load_rules(hwf_home=None, state_dir=None):
    eff_home = JG.HWF_HOME if hwf_home is None else hwf_home
    return tuple(RuleSpec(
        str(r["rule_id"]), str(r["severity"]), str(r["title_zh"]), str(r["fix_hint_zh"]),
        str(r["instructions_en"]), str(r["true_en"]), str(r["false_en"]),
        float(r.get("threshold", DEFAULT_THRESHOLD)), bool(r.get("protected", False)),
        str(r.get("scope") or "all"), bool(r.get("added_only", False)),
    ) for r in JG.active_rules("gate4_semantic_lint", eff_home, state_dir=state_dir))


RULES = load_rules()


def _unquote_git_path(raw):
    t = raw.strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        inner, buf, pos = t[1:-1], bytearray(), 0
        for m in _C_ESC_RE.finditer(inner):
            buf += inner[pos : m.start()].encode() + (bytes([int(m.group(1), 8)]) if m.group(1)[0].isdigit() else _C_ESC[m.group(1)])
            pos = m.end()
        t = (buf + inner[pos:].encode()).decode(errors="replace")
    return norm_relpath(t[2:] if t.startswith("b/") else t)


def _classify(norm):
    if not norm:
        return False, False, False
    parts = norm.lower().split("/")
    name, dot, base = parts[-1], parts[-1].rfind("."), norm.rsplit("/", 1)[-1]
    is_test = (any(s in TEST_DIRS for s in parts[:-1] if s) or name.startswith("test_")
               or any(k in name for k in (".test.", ".spec.", ".vitest."))
               or (name[:dot] if dot > 0 else name).endswith("_test"))
    return base in LOCKFILES, is_test, (base.upper() in DOC_NAMES or (dot > 0 and name[dot:] in DOC_EXTS))


is_test_file = lambda path: _classify(_unquote_git_path(path))[1]
is_doc_file = lambda path: _classify(_unquote_git_path(path))[2]


@lru_cache(maxsize=512)
def _prep_block(full, added_only):
    if not added_only:
        return (full, hashlib.sha256(full.encode()).hexdigest()[:24]) if full.strip() else None
    headers, hunks, cur_add, bare, cur_hdr, in_hunk = [], [], [], [], None, False
    for ln in full.split("\n"):
        if not ln:
            continue
        c = ln[0]
        if c == "+":
            if ln[:4] == "+++ ":
                if not in_hunk:
                    headers.append(ln)
            else:
                (cur_add if in_hunk else bare).append(ln)
        elif c == "@" and ln[:3] == "@@ ":
            if cur_add:
                hunks.extend(([cur_hdr] if cur_hdr else []) + cur_add)
            in_hunk, cur_add, end = True, [], ln.find(" @@", 3)
            cur_hdr = (ln[: end + 3] if (end > 0 and "-" in ln[3:end] and "+" in ln[3:end])
                       else (m.group(1) if (m := HUNK_RE.match(ln)) else "@@"))
        elif not in_hunk and ln.startswith(("diff --git ", "new file mode ", "rename from ", "rename to ")):
            headers.append(ln)
    if cur_add:
        hunks.extend(([cur_hdr] if cur_hdr else []) + cur_add)
    if not (bare or hunks):
        return None
    txt = "\n".join(headers + bare + hunks) + "\n"
    return txt, hashlib.sha256(txt.encode()).hexdigest()[:24]


register_cache_clearer(lambda: (_LINT_CACHE.clear(), _prep_block.cache_clear()))


def _iter_blocks(raw_diff):
    text = raw_diff.replace("\r\n", "\n") if "\r" in raw_diff else raw_diff
    if not text.strip():
        return []
    parts = text.split("\ndiff --git ")
    blocks = ([parts[0]] if parts[0] else []) + ["diff --git " + p for p in parts[1:]]
    out = []
    for blk in blocks:
        full = blk if blk.endswith("\n") else (blk + "\n")
        hdr, norm = full[: full.find("\n")], ""
        if hdr[:11] == "diff --git ":
            if '"' in hdr and (m := _DIFF_HDR_RE.match(hdr)):
                norm = _unquote_git_path(m.group(1))
            elif (pos := hdr.find(" b/")) >= 0:
                norm = norm_relpath(hdr[pos + 3 :])
        out.append((norm, *_classify(norm), full))
    return out


parse_diff_files = lambda raw: [
    DiffFile(p, tuple(f[:-1].split("\n")), lk, t, d) for p, lk, t, d, f in _iter_blocks(raw)
]
matches_scope = lambda df, scope: (
    False if df.is_lockfile else (df.is_test if scope == "tests" else (not df.is_test) if scope == "non_test"
                                  else (not df.is_test and not df.is_doc) if scope == "prod_code" else True)
)
render_file_diff = lambda df, *, added_only: (
    (e[0] if (e := _prep_block("\n".join(df.raw_lines) + "\n", True)) else "")
    if added_only else ("\n".join(df.raw_lines) + "\n")
)


def _chunk_rendered_files(rendered, *, lock_banner="", chunk_chars=CHUNK_DIFF_CHARS, max_chars=MAX_DIFF_CHARS):
    chunks, cf, cp, cl, ban = [], [], [], 0, lock_banner
    clip = lambda s: (s[:max_chars] + "\n... [diff truncated at MAX_DIFF_CHARS]\n") if len(s) > max_chars else s
    for path, text in rendered:
        piece = clip(text)
        if cp and cl + len(piece) > chunk_chars:
            chunks.append((cf, clip((ban + "".join(cp)) if ban else "".join(cp))))
            cf, cp, cl, ban = [], [], 0, ""
        cf.append(path)
        cp.append(piece)
        cl += len(piece)
    if cp:
        chunks.append((cf, clip((ban + "".join(cp)) if ban else "".join(cp))))
    return chunks


@lru_cache(maxsize=256)
def _rule_sig(r):
    raw = f"{r.rule_id}|{r.severity}|{r.scope}|{r.added_only}|{r.instructions_en}|{r.true_en}|{r.false_en}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _load_lint_cache(path):
    if path is None or (sig := file_cache_key(path)) is None:
        return {}
    if (hit := _LINT_CACHE.get(path)) is not None and hit[0] == sig:
        return hit[1]
    with suppress(OSError, ValueError):
        raw, ent = json.loads(path.read_text(encoding="utf-8")), {}
        for k, v in (raw.get("entries") or {}).items() if isinstance(raw, dict) else ():
            if isinstance(v, list) and len(v) >= 2:
                ent[k] = (float(v[0]), float(v[1]), float(v[2]) if len(v) >= 3 else 0.0)
            elif isinstance(v, dict) and isinstance(v.get("prob"), (int, float)):
                ent[k] = (round(float(v["prob"]), 4), float(v.get("cutoff", 0.0)), float(v.get("cached_at") or 0.0))
        _LINT_CACHE[path] = (sig, ent)
        return ent
    return {}


def collect_git_diff(repo, base, head, *, since_sha=None):
    g, inc_paths = ["git", "-C", str(repo), "-c", "core.quotePath=false"], None
    if since_sha:
        inc = subprocess.run([*g, "diff", "--name-only", f"{since_sha}..{head or 'HEAD'}"], capture_output=True, text=True)
        if inc.returncode != 0:
            raise RuntimeError(inc.stderr.strip() or "git diff --name-only failed")
        if not (inc_paths := [ln.strip() for ln in inc.stdout.splitlines() if ln.strip()]):
            return ""
    cmd = ([*g, "diff", "--unified=3", f"{base}...{head or 'HEAD'}"] if base
           else ([*g, "show", "--format=", "--unified=3", head] if head else [*g, "diff", "--unified=3", "HEAD"]))
    proc = subprocess.run(cmd + (["--", *inc_paths] if inc_paths is not None else []), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git diff failed ({proc.returncode})")
    return proc.stdout


def run_semantic_lint(diff_text, *, threshold=None, jev=None, hwf_home=None, state_dir=None, cache_path=None):
    hwf_home = JG.HWF_HOME if hwf_home is None else hwf_home
    blocks = _iter_blocks(diff_text)
    non_lock = [b for b in blocks if not b[1]]
    n_f, rep_thr = len(non_lock), float(threshold) if threshold is not None else DEFAULT_THRESHOLD
    mk = lambda st="clean", **kw: {
        "status": st, "files_checked": n_f, "files_scanned": 0, "files_cached": 0,
        "cache_hits": 0, "input_tokens": 0, "threshold": rep_thr, "critical": [], "advisory": [], **kw,
    }
    if n_f == 0 or not (rules := load_rules(hwf_home, state_dir=state_dir)):
        return mk()
    sidx = {"all": non_lock, "tests": [b for b in non_lock if b[2]], "non_test": [b for b in non_lock if not b[2]],
            "prod_code": [b for b in non_lock if not b[2] and not b[3]]}
    buckets, sp = {}, set()
    for r in rules:
        if (bk := (r.scope, r.added_only)) not in buckets:
            rows = [(b[0], e[0], e[1]) for b in sidx.get(r.scope, non_lock) if (e := _prep_block(b[4], r.added_only))]
            buckets[bk] = rows
            sp.update(p for p, _, _ in rows)
    c_ent = _load_lint_cache(cache_path)
    c_get = c_ent.get if cache_path is not None else None
    scores, pks, ev, scanned, grp, ckmaps, hits = {r.rule_id: 0.0 for r in rules}, {}, set(), set(), {}, {}, 0
    q_of = lambda r: JC.Noul(instructions=r.instructions_en, criteria={"true": r.true_en, "false": r.false_en})
    cut_of = lambda r: float(threshold) if threshold is not None else r.threshold
    for r in rules:
        rid, cut = r.rule_id, cut_of(r)
        unc, ckmap, r_sc, r_pk, pfx, tol = [], {}, 0.0, None, _rule_sig(r) + ":", cut + 1e-9
        for fp, rtxt, th in buckets[(r.scope, r.added_only)]:
            if c_get is not None:
                if (v := c_get(ck := pfx + th)) is not None and v[0] < cut and v[1] <= tol:
                    hits += 1
                    ev.add(rid)
                    if v[0] > r_sc or r_pk is None:
                        r_sc, r_pk = v[0], [fp]
                    continue
                ckmap[fp] = ck
            unc.append((fp, rtxt))
            scanned.add(fp)
        if r_pk is not None:
            scores[rid], pks[rid] = r_sc, r_pk
        if unc:
            ckmaps[rid] = ckmap
            grp.setdefault(tuple(unc), []).append(r)
    if not grp and hits == 0:
        return mk()
    ban = "".join(f"diff --git a/{b[0]} b/{b[0]}\n[omitted lockfile diff: {b[0]}]\n" for b in blocks if b[1])
    toks, model, cli, new_c, now_ts = 0, "", None, {}, time.time()
    if grp:
        cli = jev if jev is not None else JC.default_client()
        try:
            for r_tup, g_rules in grp.items():
                qs = {r.rule_id: q_of(r) for r in g_rules}
                for cf, c_txt in _chunk_rendered_files(r_tup, lock_banner=ban):
                    res = cli.decide(state={"git_diff": c_txt}, questions=qs, timeout_s=15.0)
                    model, toks = (model or str(res.model or "")), toks + int(res.input_tokens or 0)
                    for r in g_rules:
                        rid, prob, cut = r.rule_id, round(res.noul(r.rule_id), 4), cut_of(r)
                        ev.add(rid)
                        if prob > scores[rid] or rid not in pks:
                            scores[rid], pks[rid] = prob, list(cf)
                        if cache_path and (prob < cut if len(cf) == 1 else prob < cut - 0.15):
                            for fp in cf:
                                if ck := ckmaps.get(rid, {}).get(fp):
                                    new_c[ck] = (prob, cut, now_ts)
        except JC.JevUnavailableError as exc:
            return mk("skipped", reason=str(exc), files_scanned=len(scanned),
                      files_cached=len(sp - scanned), cache_hits=hits, input_tokens=toks)
    if cache_path is not None and new_c:
        mrg = {**c_ent, **new_c}
        if len(mrg) > MAX_CACHE_ENTRIES:
            mrg = dict(sorted(mrg.items(), key=lambda kv: kv[1][2], reverse=True)[:MAX_CACHE_ENTRIES])
        with suppress(OSError):
            atomic_write_text(cache_path, json.dumps({"version": 1, "updated_at": now_ts, "entries": mrg}, separators=(",", ":")))
            if sig := file_cache_key(cache_path):
                _LINT_CACHE[cache_path] = (sig, mrg)
    by_p, crit, adv, trig, near = {b[0]: b[4] for b in non_lock}, [], [], {}, {}
    for r in rules:
        rid, prob, cut = r.rule_id, scores.get(r.rule_id, 0.0), cut_of(r)
        if prob < cut:
            if rid in ev and prob >= cut - 0.15:
                near[rid] = prob
            continue
        trig[rid], hf = prob, list(pks.get(rid, []))
        if r.severity == "critical" and len(hf) > 1:
            ph, q1, cli = [], {rid: q_of(r)}, (cli or jev or JC.default_client())
            with suppress(JC.JevUnavailableError):
                for fp in hf:
                    if (full := by_p.get(fp)) and (ent := _prep_block(full, r.added_only)):
                        sub = cli.decide(state={"git_diff": ent[0][:MAX_DIFF_CHARS]}, questions=q1, timeout_s=15.0)
                        toks += int(sub.input_tokens or 0)
                        round(sub.noul(rid), 4) >= cut and ph.append(fp)
            hf = ph or hf
        (crit if r.severity == "critical" else adv).append({
            "rule_id": rid, "severity": r.severity, "probability": prob, "threshold": cut,
            "title": r.title_zh, "fix_hint": r.fix_hint_zh, **({"files": hf} if hf else {}),
        })
    status = "critical_failed" if crit else ("advisory_flagged" if adv else "clean")
    JG.record_gate_event("gate4_semantic_lint", status, rules_evaluated=[r.rule_id for r in rules if r.rule_id in ev],
                         rules_triggered=trig, near_misses=near, meta={"files_checked": n_f}, state_dir=state_dir)
    return mk(status, model=model, files_scanned=len(scanned), files_cached=len(sp - scanned),
              cache_hits=hits, input_tokens=toks, critical=crit, advisory=adv, scores=scores)


def format_human(rep):
    st, fc = rep["status"], rep.get("files_checked", 0)
    if st == "skipped":
        return f"semantic-lint: skipped ({rep.get('reason', 'Jev unavailable')})"
    if st == "clean":
        c, sc = int(rep.get("files_cached", 0) or 0), int(rep.get("files_scanned", fc) or 0)
        return f"semantic-lint: clean (files={fc}{f', scanned={sc}, cached={c}' if c > 0 else ''}, threshold={rep.get('threshold')})"
    lines = [f"semantic-lint: {st} (files={fc}, critical={len(rep.get('critical', []))}, advisory={len(rep.get('advisory', []))})"]
    for tag, key in (("CRITICAL", "critical"), ("ADVISORY", "advisory")):
        for it in rep.get(key, []):
            fp = f" [{', '.join(it['files'])}]" if it.get("files") else ""
            lines.append(f"  [{tag} p={it['probability']:.2f}] {it['rule_id']}{fp}: {it['title']} — {it['fix_hint']}")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("--base", {}), ("--head", {}), ("--since-sha", {}), ("--cache-file", {}), ("--diff-file", {}),
                   ("--repo", {"default": "."}), ("--threshold", {"type": float}), ("--json", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    a = p.parse_args(argv)
    try:
        diff_text = (
            (sys.stdin.read() if a.diff_file == "-" else Path(a.diff_file).read_text(encoding="utf-8"))
            if a.diff_file else collect_git_diff(Path(a.repo).resolve(), a.base, a.head, since_sha=a.since_sha)
        )
    except (OSError, RuntimeError) as exc:
        sys.stderr.write(f"semantic-lint error: {exc}\n")
        return EXIT_USAGE
    rep = run_semantic_lint(diff_text, threshold=a.threshold,
                            cache_path=Path(a.cache_file).expanduser().resolve() if a.cache_file else None)
    print(json.dumps(rep, ensure_ascii=False, indent=2) if a.json else format_human(rep))
    return EXIT_CRITICAL if rep["status"] == "critical_failed" else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
