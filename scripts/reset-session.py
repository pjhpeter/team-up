#!/usr/bin/env python3
"""让一个 Herdr Desktop 里的调度者开新会话（清空上下文），确认会话确实已切换才算成功。

    python3 ~/.hwf/scripts/reset-session.py <terminal-or-name>

exit 0 + stdout = 新会话标识（新会话 ID/路径，agy 为新会话 ID 或 agy-cleared:<时间戳>）；
exit 1 = 未能确认（原因写 stderr），调用方不得当作已清空。
team-up 入口复用调度者前、GitLab 收件箱处理用户 `/new` 评论时都调用本脚本。

只在 idle/done 时清空：正在干活时插入清屏命令会丢掉进行中的回合。
- omp / codex / claude / droid：发送 `/new` 并轮询等待会话标识换新（优先读 hwf.session / 反查最新会话文件）。
- agy：始终发送 `/clear`（严禁发 `/new`），等待回到 idle/done 且确认会话换新、新增对话 db 或屏幕回到欢迎界面。
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import active_locks as AL
import herdr_runtime as HR

WAIT_S = 15
AGY_CONV_DIR = Path.home() / ".gemini/antigravity-cli/conversations"


def _hc_bin() -> str:
    return os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"


def agent(target: str) -> dict[str, Any]:
    return HR.get_terminal(target, binary=_hc_bin(), timeout=10)


def screen_text(target: str, lines: int = 40) -> str:
    try:
        return HR.read_screen(target, lines=lines, binary=_hc_bin(), timeout=10)
    except HR.HerdrRuntimeError:
        return ""


def _agy_db_snapshot() -> set[str]:
    if not AGY_CONV_DIR.is_dir():
        return set()
    try:
        return {p.name for p in AGY_CONV_DIR.glob("*.db")}
    except OSError:
        return set()


def _current_session(info: dict[str, Any], *, prefer_discover: bool = False) -> Optional[str]:
    if not prefer_discover:
        sess = info.get("agent_session")
        if isinstance(sess, dict) and sess.get("value"):
            return str(sess["value"]).strip()
    found = HR.discover_session(info, ignore_label=prefer_discover)
    if found:
        return found[0]
    if not prefer_discover:
        sess = info.get("agent_session")
        if isinstance(sess, dict) and sess.get("value"):
            return str(sess["value"]).strip()
    return None


def _reset_agy(target: str, old_session: Optional[str] = None) -> str:
    before_dbs = _agy_db_snapshot()
    try:
        HR.send_text(target, "/clear", binary=_hc_bin(), timeout=15)
    except HR.HerdrRuntimeError as exc:
        if "stalled" not in str(exc).lower():
            raise RuntimeError(f"sending /clear to {target} failed: {exc}") from exc
    deadline = time.time() + WAIT_S
    while time.time() < deadline:
        cur = agent(target)
        if cur.get("agent_status") in ("idle", "done"):
            cur_session = _current_session(cur, prefer_discover=True)
            if cur_session and old_session and cur_session != old_session:
                HR.persist_session_label(target, cur_session, binary=_hc_bin())
                return str(cur_session)
            after_dbs = _agy_db_snapshot()
            new_dbs = after_dbs - before_dbs
            screen = screen_text(target, lines=40)
            if new_dbs or ("Antigravity CLI" in screen):
                if new_dbs:
                    newest = sorted(new_dbs)[-1]
                    sid = Path(newest).stem
                    HR.persist_session_label(target, sid, binary=_hc_bin())
                    return f"agy-cleared:{sid}"
                return f"agy-cleared:{int(time.time())}"
        time.sleep(0.5)
    raise RuntimeError(f"agy session of {target} did not confirm /clear within {WAIT_S}s")


def reset(target: str) -> str:
    before = agent(target)
    if before.get("agent_status") not in ("idle", "done"):
        raise RuntimeError(f"{target} is {before.get('agent_status')}, not idle")
    sched_name = str(before.get("name") or "")
    sched_pane = str(before.get("pane_id") or "")
    kind = str(before.get("agent") or "").lower()
    busy_reason = AL.blocking_reason(
        sched_name,
        sched_pane,
        agent_kind=kind,
        screen_reader=(lambda p: screen_text(p, lines=24)),
    )
    if busy_reason:
        raise RuntimeError(f"{target} has active background work ({busy_reason}), refuse to reset")
    old = _current_session(before)
    if kind == "agy":
        return _reset_agy(target, old_session=old)
    if not old:
        raise RuntimeError(f"{target} has no discoverable session (kind={kind or 'unknown'})")
    try:
        HR.send_text(target, "/new", binary=_hc_bin(), timeout=15)
    except HR.HerdrRuntimeError as exc:
        if "stalled" not in str(exc).lower():
            raise RuntimeError(f"sending /new to {target} failed: {exc}") from exc
    deadline = time.time() + WAIT_S
    while time.time() < deadline:
        cur = agent(target)
        session = _current_session(cur, prefer_discover=True)
        if session and session != old:
            HR.persist_session_label(target, session, binary=_hc_bin())
            return str(session)
        time.sleep(1)
    raise RuntimeError(f"session of {target} did not change within {WAIT_S}s")


def main(argv: Sequence[str]) -> int:
    if len(argv) != 1:
        print("usage: reset-session.py <terminal-or-name>", file=sys.stderr)
        return 1
    try:
        sys.stdout.write(reset(argv[0]))
        return 0
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"reset failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
