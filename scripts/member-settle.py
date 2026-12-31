#!/usr/bin/env python3
"""成员完成核对与原文收取：逆向尾读会话记录提取最后一条主回复 Markdown，取不到退回读屏。"""

import argparse, glob, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.parse
from contextlib import suppress
from datetime import datetime  # noqa: F401 - 单测引用 SETTLE.datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import active_locks as AL, herdr_runtime as HR
from hwf_core.io import atomic_write_text, parse_iso_ts, state_dir

VERDICT = re.compile(r"^\s*(通过|需修改|常规评审通过|预审完成|待澄清)\s*$")
SUMMARY_HEAD, FULL_HEAD, SUMMARY_MAX_LINES = "## 给用户的摘要", "## 完整内容", 15
SUMMARY_LINE = re.compile(r"^\s*(?:#{1,4}\s+|\*\*\s*)给?用户的?摘要\s*(?:[:：]\s*)?\**\s*(?:[:：]\s*)?$")
FULL_LINE = re.compile(r"^\s*(?:#{1,4}\s+|\*\*\s*)完整内容\s*(?:[:：]\s*)?\**\s*(?:[:：]\s*)?$")
MEMORY_CHECK_MARK = "[记忆检查]"
MEMORY_SKIP_RE = re.compile(r"^\s*无需记忆(?:\b|[。！!，,：:.\s]|$)")
SCROLL_BACK_RE = re.compile(
    r"(?:↓\s*Back to bottom|Back to bottom\s*·\s*esc|New activity\s*·\s*enter/esc latest)", re.I
)
_TAIL_CHUNK_BYTES, _SQLITE_PAGE_SIZE = 16384, 16


def session_file(session):
    if not (val := str(session.get("value") or "")):
        return None
    if session.get("kind") == "path":
        return val if os.path.isfile(val) else None
    esc, ex = glob.escape(val), lambda k, d: os.environ.get(k) or os.path.expanduser(d)
    ag = str(session.get("agent") or "")
    if ag == "pi":
        sdir = (os.path.expanduser(os.environ["PI_CODING_AGENT_SESSION_DIR"])
                if os.environ.get("PI_CODING_AGENT_SESSION_DIR")
                else os.path.join(ex("PI_CODING_AGENT_DIR", "~/.pi/agent"), "sessions"))
        ms = [p for pt in (f"*{esc}*.jsonl", f"*/*{esc}*.jsonl") for p in glob.glob(os.path.join(sdir, pt))]
        return max(ms, key=os.path.getmtime) if ms else None
    pat = {
        "agy": (ex("AGY_CONFIG_DIR", "~/.gemini/antigravity-cli"), "conversations", f"{esc}.db"),
        "claude": (ex("CLAUDE_CONFIG_DIR", "~/.claude"), "projects", "*", f"{esc}.jsonl"),
        "codex": (ex("CODEX_HOME", "~/.codex"), "sessions", "**", f"rollout-*-{esc}.jsonl"),
        "droid": (os.path.expanduser("~/.factory"), "sessions", "*", f"{esc}.jsonl"),
    }.get(ag)
    ms = glob.glob(os.path.join(*pat), recursive=True) if pat else []
    return max(ms, key=os.path.getmtime) if ms else None


def _connect_sqlite_ro(path):
    conn = sqlite3.connect(path, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _with_sqlite_ro(path, fn):
    try:
        with _connect_sqlite_ro(path) as conn:
            return fn(conn)
    except sqlite3.Error as first_err:
        with suppress(OSError, sqlite3.Error), tempfile.TemporaryDirectory(prefix="hwf-settle-") as tmp:
            snap = os.path.join(tmp, "session.db")
            [shutil.copy2(path + s, snap + s) for s in ("", "-wal") if os.path.isfile(path + s)]
            with _connect_sqlite_ro(snap) as conn:
                return fn(conn)
        with suppress(sqlite3.Error):
            uri = f"file:{urllib.parse.quote(os.path.abspath(path), safe='/:')}?mode=ro&immutable=1"
            with sqlite3.connect(uri, uri=True, timeout=5) as conn:
                return fn(conn)
        raise first_err


def _read_varint(buf, idx):
    val = shift = 0
    while idx < len(buf):
        b, idx = buf[idx], idx + 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    raise ValueError("truncated varint")


def _parse_pb(buf):
    idx, out, n = 0, [], len(buf)
    while idx < n:
        tag, idx = _read_varint(buf, idx)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            val, idx = _read_varint(buf, idx)
        elif wt in (1, 2, 5):
            step, idx = _read_varint(buf, idx) if wt == 2 else ((8 if wt == 1 else 4), idx)
            if idx + step > n:
                break
            val, idx = buf[idx : idx + step], idx + step
        else:
            break
        out.append((fn, wt, val))
    return out


def _pick_main_idx(messages):
    if not (assts := [i for i, (r, t) in enumerate(messages) if r == "assistant" and t.strip()]):
        return None
    pos = len(assts) - 1
    while pos > 0:
        cur, prev = assts[pos], assts[pos - 1]
        btw = [t for r, t in messages[prev + 1 : cur] if r == "user" and t.strip()]
        if not ((btw and all(MEMORY_CHECK_MARK in u for u in btw))
                or (not btw and MEMORY_SKIP_RE.match(messages[cur][1])
                    and sum(1 for ln in messages[cur][1].split("\n") if ln.strip()) <= 5)):
            break
        pos -= 1
    return assts[pos]


_pick_main_assistant_reply = lambda msgs: msgs[i][1] if (i := _pick_main_idx(msgs)) is not None else None


def _extract_pb_utf8(buf, depth=0):
    out = []
    if depth <= 4:
        with suppress(ValueError):
            for _, wt, val in _parse_pb(buf):
                if wt == 2 and isinstance(val, (bytes, bytearray)) and val:
                    raw = bytes(val)
                    try:
                        txt = raw.decode("utf-8")
                        ok = all(ord(c) >= 32 or c in "\n\r\t" for c in txt)
                    except UnicodeDecodeError:
                        ok = False
                    out.append(txt) if ok else out.extend(_extract_pb_utf8(raw, depth + 1))
    return out


def _decode_agy_reply(payload):
    with suppress(ValueError):
        for fn, wt, val in _parse_pb(payload):
            if fn == 20 and wt == 2 and isinstance(val, (bytes, bytearray)):
                subs = _parse_pb(bytes(val))
                for tgt in (1, 8):
                    if (txt := "".join(sv.decode("utf-8", errors="replace") for sf, sw, sv in subs
                                       if sf == tgt and sw == 2 and isinstance(sv, (bytes, bytearray)))).strip():
                        return txt
    return None


def _extract_agy_tail(path):
    def _fetch(conn):
        rev, off, lim = [], 0, _SQLITE_PAGE_SIZE
        sql = "SELECT step_type, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx DESC LIMIT ? OFFSET ?"
        while rows := conn.execute(sql, (lim, off)).fetchall():
            done = False
            for stype, payload in rows:
                if not payload:
                    continue
                buf = bytes(payload)
                if stype == 14 and (joined := "\n".join(_extract_pb_utf8(buf))).strip():
                    rev.append(("user", joined))
                    if MEMORY_CHECK_MARK not in joined and (_pick_main_idx(list(reversed(rev))) or 0) > 0:
                        done = True
                        break
                elif stype == 15 and (txt := _decode_agy_reply(buf)):
                    rev.append(("assistant", txt))
            if done or len(rows) < lim:
                break
            off, lim = off + len(rows), min(lim * 2, 512)
        return list(reversed(rev))

    return _with_sqlite_ro(path, _fetch)


last_agy_reply = lambda path: _pick_main_assistant_reply(_extract_agy_tail(path))


def record_entry(record):
    if record.get("isSidechain"):
        return None
    # Pi 回合末记忆检查以顶层 custom_message 落盘，识别为合成 user 消息供主回复回溯跳过
    if record.get("type") == "custom_message":
        c = record.get("content")
        text = (c if isinstance(c, str) else
                "".join(str(b.get("text", "")) for b in c if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(c, list) else "")
        return ("user", str(record.get("id") or ""), text) if MEMORY_CHECK_MARK in text else None
    msg, kinds = ((record.get("payload") or {}, {"output_text", "input_text", "text"})
                  if record.get("type") == "response_item" else (record.get("message") or {}, {"text"}))
    if not isinstance(msg, dict) or msg.get("role") not in ("assistant", "user"):
        return None
    c = msg.get("content")
    text = (c if isinstance(c, str) else
            "".join(str(b.get("text", "")) for b in c if isinstance(b, dict) and b.get("type") in kinds)
            if isinstance(c, list) else "")
    return (msg["role"], str(msg.get("id") or record.get("uuid") or record.get("id") or ""), text) if text.strip() else None


def _parse_ts(rec):
    m = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    raw = next((v for v in (rec.get("timestamp"), m.get("timestamp"), m.get("created_at"), rec.get("created_at"))
                if v is not None), None)
    if isinstance(raw, (int, float)):
        return float(raw) / 1000.0 if raw > 1e12 else float(raw)
    return parse_iso_ts(raw) if raw is not None else None


def _tail_extract_jsonl(path):
    rev = []
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos, carry, csz, done = fh.tell(), b"", _TAIL_CHUNK_BYTES, False
        while pos > 0 and not done:
            rsz = min(csz, pos)
            pos -= rsz
            fh.seek(pos)
            lines = (fh.read(rsz) + carry).splitlines()
            carry, lines = (lines[0], lines[1:]) if (pos > 0 and lines) else (b"", lines)
            for raw_ln in reversed(lines):
                if not raw_ln or not raw_ln.strip():
                    continue
                try:
                    rec = json.loads(raw_ln)
                    found = record_entry(rec) if isinstance(rec, dict) else None
                except (ValueError, AttributeError):
                    continue
                if not found:
                    continue
                role, mid, txt, ts = *found, _parse_ts(rec)
                if rev and rev[-1][0] == role and mid and mid == rev[-1][1]:
                    rev[-1][2].append(txt)
                    rev[-1][3] = ts if rev[-1][3] is None else rev[-1][3]
                    continue
                if len(rev) >= 2 and rev[-1][0] == "user":
                    pu = "".join(reversed(rev[-1][2]))
                    if pu.strip() and MEMORY_CHECK_MARK not in pu:
                        msgs = [(str(r), "".join(reversed(p))) for r, _, p, _ in reversed(rev)]
                        if (pk := _pick_main_idx(msgs)) is not None and pk > 0:
                            done = True
                            break
                rev.append([role, mid, [txt], ts])
            csz = min(csz * 2, 1 << 20)
    rev.reverse()
    for g in rev:
        g[2].reverse()
    return rev


def last_reply_with_meta(path):
    mts = [os.path.getmtime(path + s) for s in (("", "-wal") if path.endswith(".db") else ("",))
           if os.path.exists(path + s)]
    grouped = None if path.endswith(".db") else _tail_extract_jsonl(path)
    msgs = _extract_agy_tail(path) if grouped is None else [(str(r), "".join(p)) for r, _, p, _ in grouped]
    pk = _pick_main_idx(msgs)
    real_u = [i for i, (r, t) in enumerate(msgs) if r == "user" and t.strip() and MEMORY_CHECK_MARK not in t]
    return (msgs[pk][1] if pk is not None else None, {
        "reply_ts": grouped[pk][3] if (grouped is not None and pk is not None) else None,
        "file_mtime": max(mts) if mts else None,
        "after_last_user": pk is not None and (not real_u or pk > real_u[-1]),
        "last_user_text": msgs[real_u[-1]][1] if real_u else "",
    })


last_reply = lambda path: last_agy_reply(path) if path.endswith(".db") else last_reply_with_meta(path)[0]
squeeze = lambda text: re.sub(r"[\s*_`#>|~\\-]", "", text)
screen_is_scrolled_back = lambda screen: bool(SCROLL_BACK_RE.search(screen or ""))


def on_screen(reply, screen):
    lines = [ln for ln in reply.split("\n") if ln.strip() and not ln.lstrip().startswith("|")
             and "](" not in ln and "<" not in ln and not ln.strip().startswith("```")]
    if not lines or squeeze(max(lines[-10:], key=len)) in (sq := squeeze(screen)):
        return True
    dist = [ln for ln in lines[:-10] if len(squeeze(ln)) >= 16]
    return bool(dist and any(squeeze(ln) in sq for ln in dist[:: max(1, len(dist) // 6)][:6]))


def _check_path(path, info, screen, *, min_reply_ts=None):
    try:
        reply, meta = last_reply_with_meta(path)
    except (OSError, sqlite3.Error) as err:
        return None, f"读会话失败：{err}"
    if not reply or not bool(meta.get("after_last_user", True)):
        return None, f"{'无回复' if not reply else '最新指令后尚无新回复'}：{path}"
    rt, rm = meta.get("reply_ts"), meta.get("file_mtime")
    eff = float(rt) if isinstance(rt, (int, float)) else (float(rm) if isinstance(rm, (int, float)) else None)
    if min_reply_ts is not None and eff is not None:
        if eff < min_reply_ts - 2.0:
            return None, f"早于本轮派活时间：{path}"
        return reply, (path if on_screen(reply, screen) else f"{path}（派活时间戳核验）")
    if on_screen(reply, screen):
        return reply, path
    if screen_is_scrolled_back(screen):
        sq = squeeze(screen)
        ul = [ln.strip() for ln in str(meta.get("last_user_text") or "").splitlines()
              if len(squeeze(ln)) >= 12 and not ln.strip().startswith("```")]
        fresh = str(info.get("agent_status", "")) in {"idle", "done"} and eff is not None and time.time() - eff <= 1800
        if any(squeeze(c)[:24] in sq for c in ul[:6]) or fresh:
            return reply, f"{path}（滚屏未到底核验）"
    return None, f"与屏幕对不上：{path}"


def read_reply(info, screen, *, min_reply_ts=None):
    if isinstance(sess := info.get("agent_session"), dict):
        p = session_file(sess)
        return _check_path(p, info, screen, min_reply_ts=min_reply_ts) if p else (None, f"找不到 {sess.get('agent')} 会话")
    last_r = ""
    for _sid, p in HR.candidate_session_files(info):
        reply, last_r = _check_path(p, info, screen, min_reply_ts=min_reply_ts)
        if reply is not None:
            return reply, last_r
    return None, last_r or "未找到会话文件"


def comment_body(reply):
    lines = reply.strip().split("\n")
    heads = [i for i, ln in enumerate(lines) if SUMMARY_LINE.match(ln)]
    fulls = [i for i, ln in enumerate(lines) if FULL_LINE.match(ln)]
    tlen = lambda s: sum(1 for ln in s.split("\n") if ln.strip())
    if heads and fulls and heads[0] < fulls[0]:
        s, f = "\n".join(lines[heads[0] + 1 : fulls[0]]).strip(), "\n".join(lines[fulls[0] + 1 :]).strip()
        if not s or tlen(s) > SUMMARY_MAX_LINES:
            return None, "摘要是空的" if not s else f"摘要超 {SUMMARY_MAX_LINES} 行"
        return f"{s}\n\n<details><summary>完整内容</summary>\n\n{f}\n\n</details>\n", "摘要 + 折叠全文"
    return (reply.strip() + "\n", "回复够短") if tlen(reply) <= SUMMARY_MAX_LINES else (
        None, f"超 {SUMMARY_MAX_LINES} 行且缺「{SUMMARY_HEAD}」/「{FULL_HEAD}」"
    )


def resolve_session_id(info, reply, source):
    if isinstance(sess := info.get("agent_session"), dict) and (v := str(sess.get("value") or "").strip()):
        return v
    if reply is None or not (raw := source.split("（", 1)[0].strip()):
        return ""
    if raw.endswith(".jsonl") and (m := re.search(r"rollout-[0-9T-]+-([0-9a-f-]{36})\.jsonl$", os.path.basename(raw))):
        return m.group(1)
    if raw.endswith(".jsonl") and str(info.get("agent") or "").lower() in ("omp", "pi"):
        return raw
    return Path(raw).stem if raw.endswith((".db", ".jsonl")) else ""


def backfill_role_ledger_session(pane_id, session_id):
    if not (pane_id and session_id and (path := state_dir() / "role-ledger.jsonl").is_file()):
        return False
    with suppress(OSError):
        lines = path.read_text(encoding="utf-8").splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            with suppress(ValueError):
                item = json.loads(lines[idx])
                if isinstance(item, dict) and str(item.get("pane_id") or "") == pane_id:
                    if str(item.get("session") or "").strip():
                        return False
                    lines[idx] = json.dumps({**item, "session": session_id}, ensure_ascii=False)
                    atomic_write_text(path, "\n".join(lines) + "\n")
                    return True
    return False


def main():
    p = argparse.ArgumentParser()
    for fl, kw in (("target", {}), ("outfile", {}), ("--lines", {"type": int, "default": 400}),
                   ("--tail", {"type": int, "default": 40}), ("--interval", {"type": int, "default": 15}),
                   ("--min-reply-ts", {"type": float})):
        p.add_argument(fl, **kw)
    o = p.parse_args()
    slp, settled = max(o.interval, 15), {"idle", "done"}
    body = lambda s: "\n".join(s.rstrip("\n").split("\n")[:-4])
    def poll():
        inf = HR.get_terminal(o.target, timeout=30)
        scr = HR.read_screen(o.target, lines=o.lines, visible_only=False, timeout=30)
        return inf, HR.resolve_effective_status(inf, screen_text=scr), scr
    with AL.ActiveWorkGuard(kind="member-settle", target=o.target, install_signal_handlers=True):
        info, s2, screen = poll()
        for _ in range(2):
            s1, scr1 = s2, screen
            time.sleep(slp)
            info, s2, screen = poll()
            if not (s2 in settled and not (s1 in settled and body(scr1) == body(screen))):
                break
        reply, source = read_reply(info, screen, min_reply_ts=o.min_reply_ts)
        if sid := resolve_session_id(info, reply, source):
            tid = str(info.get("pane_id") or "")
            backfill_role_ledger_session(tid, sid)
            tid and not (info.get("labels") or {}).get("hwf.session") and HR.persist_session_label(tid, sid)
        res = (reply if reply is not None else screen).rstrip("\n") + "\n"
        Path(o.outfile).resolve().parent.mkdir(parents=True, exist_ok=True)
        Path(o.outfile).write_text(res, encoding="utf-8")
        Path(f"{o.outfile}.screen").write_text(screen, encoding="utf-8")
        st_ok, verdicts = body(scr1) == body(screen), [ln.strip() for ln in res.split("\n") if VERDICT.match(ln)]
        fin = s1 in settled and s2 in settled and st_ok
        out = [f"status: {s1} -> {s2} | screen stable: {'yes' if st_ok else 'no'} | finished: {'yes' if fin else 'no'}",
               f"saved: {o.outfile} ({res.count(chr(10))} lines)"]
        if reply is not None:
            comment, why = comment_body(reply)
            comment is not None and Path(f"{o.outfile}.comment.md").write_text(comment, encoding="utf-8")
            cpath = f"{o.outfile}.comment.md" if comment is not None else "none"
            out += [f"format: markdown（来自 {source}）", f"comment: {cpath}（{why}）"]
        else:
            out.append(f"format: screen | 原因：{source}")
        vis = HR.read_screen(o.target, lines=0, visible_only=True, timeout=30).rstrip() if s2 == "blocked" else ""
        out += [f"verdict line: {verdicts[-1] if verdicts else 'none'}",
                *(["--- blocked: visible ---\n" + vis] if vis else ()),
                f"--- last {o.tail} lines ---\n" + "\n".join(res.rstrip("\n").split("\n")[-o.tail :])]
        print("\n".join(out))
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (HR.HerdrRuntimeError, subprocess.SubprocessError, OSError, ValueError) as err:
        print(f"member-settle failed: {err}", file=sys.stderr)
        sys.exit(1)
