#!/usr/bin/env python3
"""清空空闲调度者会话（agy 发 /clear，其余发 /new），确认切换后输出新会话标识。"""

import subprocess, sys, time
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import active_locks as AL, herdr_runtime as HR

WAIT_S, AGY_CONV_DIR = 15, Path.home() / ".gemini/antigravity-cli/conversations"
agent = lambda target: HR.get_terminal(target, timeout=10)


def screen_text(target, lines=40):
    with suppress(HR.HerdrRuntimeError):
        return HR.read_screen(target, lines=lines, timeout=10)
    return ""


def _agy_db_snapshot():
    """保留兼容测试打桩；reset 绝不 diff 全局 *.db 误认他窗格会话。"""
    with suppress(OSError):
        return {p.name for p in AGY_CONV_DIR.glob("*.db")} if AGY_CONV_DIR.is_dir() else set()
    return set()


def _cur_session(info, *, discover=False):
    sess = info.get("agent_session")
    rep = str(sess["value"]).strip() if isinstance(sess, dict) and sess.get("value") else None
    if not discover and rep:
        return rep
    found = HR.discover_session(info, ignore_label=discover)
    return found[0] if found else (None if discover else rep)


def _poll_session(target, old, *, is_agy=False):
    dl, step = time.time() + WAIT_S, (0.5 if is_agy else 1.0)
    while time.time() < dl:
        cur = agent(target)
        if not is_agy or cur.get("agent_status") in ("idle", "done"):
            if (sess := _cur_session(cur, discover=True)) and old and sess != old:
                HR.persist_session_label(target, sess)
                return str(sess)
            if is_agy and "Antigravity CLI" in screen_text(target, lines=40):
                return f"agy-cleared:{int(time.time())}"
        time.sleep(step)
    raise RuntimeError(f"{'agy ' if is_agy else 'session of '}{target} did not confirm in {WAIT_S}s")


def _reset_agy(target, old):
    try:
        HR.send_text(target, "/clear", timeout=15)
    except HR.HerdrRuntimeError as exc:
        if "stalled" not in str(exc).lower():
            raise RuntimeError(f"sending /clear failed: {exc}") from exc
    return _poll_session(target, old, is_agy=True)


def reset(target):
    before = agent(target)
    if before.get("agent_status") not in ("idle", "done"):
        raise RuntimeError(f"{target} is {before.get('agent_status')}, not idle")
    kind = str(before.get("agent") or "").lower()
    if busy := AL.blocking_reason(str(before.get("name") or ""), str(before.get("pane_id") or ""),
                                  agent_kind=kind, screen_reader=lambda p: screen_text(p, lines=24)):
        raise RuntimeError(f"{target} has active work ({busy}), refuse reset")
    old = _cur_session(before)
    if kind == "agy":
        return _reset_agy(target, old)
    if not old:
        raise RuntimeError(f"{target} has no discoverable session (kind={kind or 'unknown'})")
    HR.send_text(target, "/new", timeout=15)
    return _poll_session(target, old, is_agy=False)


def main(argv):
    if len(argv) != 1:
        print("usage: reset-session.py <terminal-or-name>", file=sys.stderr)
        return 1
    try:
        sys.stdout.write(reset(argv[0]))
        return 0
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as err:
        print(f"reset failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
