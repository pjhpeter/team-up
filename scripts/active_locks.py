#!/usr/bin/env python3
"""调度者后台在途任务锁与唤醒冷却守卫（防自动清脑或 /clear 引发双调度并发脑裂）。"""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import re
import shlex
import signal
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

if (d := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, d)

from hwf_core.io import JSON_CACHE, atomic_write_json, read_json_dict, state_dir
from hwf_core.proc import pid_alive as _pid_alive, pid_start_time, ps_table

WAKEUP_COOLDOWN_S = 20.0
_TRACKED_WAIT_SCRIPTS = frozenset({"member-wait.py", "member-settle.py", "dev-review-loop.py", "wait-pipeline.py"})
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_AGY_DIVIDER_RE = re.compile(r"^\s*[─━]{8,}\s*$")
_AGY_PROMPT_RE = re.compile(r"^\s*[>❯](?:\s|$)")
_AGY_FOOTER_CUE_RE = re.compile(
    r"\?\s*for\s+shortcuts|\b(?:accept-edits|auto|plan)\b\s*·|·\s*[1-9]\d*\s+tasks?\b", re.I
)
_AGY_FOOTER_TASKS_RE = re.compile(r"·\s*([1-9]\d*)\s+tasks?\b", re.I)
_AGY_RUNNING_TASK_RE = re.compile(
    r"^\s*[●○◐◑◒◓◉•*\u2800-\u28FF]+\s+\[\d{2}:\d{2}:\d{2}\]\s+(?P<cmd>.+?)\s+running\s*$", re.I
)
_BG_WORK_LABELS = (
    ("wait-pipeline", "正在后台等待流水线"), ("dev-review-loop", "正在后台运行开发评审闭环"),
    ("member-wait", "正在后台等待成员"), ("member-settle", "正在后台等待成员"),
)
# 仅缓存本进程启动时间；其他 PID 实时查 ps，彻底消除长跑守护进程下 PID 复用缓存失效隐患
_SELF_PID_START: Optional[float] = None


def active_loops_dir(state_root: Optional[Path] = None) -> Path:
    return state_dir(state_root) / "active-loops"

def cooldown_dir(state_root: Optional[Path] = None) -> Path:
    return active_loops_dir(state_root) / "cooldown"

def members_registry_path(state_root: Optional[Path] = None) -> Path:
    return state_dir(state_root) / "members.json"

def _safe_name(text: str) -> str:
    return _SAFE_RE.sub("_", text) or "unknown"

def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass

def _num(raw: Any, cast: Callable[[Any], Any], default: Any) -> Any:
    try:
        return default if isinstance(raw, bool) else cast(raw or default)
    except (TypeError, ValueError):
        return default


def _proc_start(pid: int) -> Optional[float]:
    global _SELF_PID_START
    if pid != os.getpid():
        return pid_start_time(pid)
    if _SELF_PID_START is None:
        _SELF_PID_START = pid_start_time(pid)
    return _SELF_PID_START


def _is_lock_pid_valid(pid: int, meta: Mapping[str, Any]) -> bool:
    """校验 PID 存活且未被新进程复用（INV-LOCK-01：对比进程启动时间与锁时间戳）。"""
    if not _pid_alive(pid):
        return False
    if (actual := _proc_start(pid)) is None:
        return True
    try:
        lp, sa = meta.get("proc_start"), meta.get("started_at")
        if lp is not None and not isinstance(lp, bool) and abs(actual - float(lp)) > 5.0:
            return False
        return not (sa is not None and not isinstance(sa, bool) and actual > float(sa) + 5.0)
    except (TypeError, ValueError):
        return False


def _matches_scheduler(meta: Mapping[str, Any], sched: str, pane: str, task: str = "") -> bool:
    return any(
        a and b and str(a) == b
        for a, b in ((meta.get("scheduler"), sched), (meta.get("pane_id"), pane), (meta.get("task"), task))
    )


class ActiveWorkGuard:
    """后台等待/闭环进程活跃锁：进入落盘锁文件，退出严格先写冷却标记再删锁（无缝防脑裂）。"""

    def __init__(
        self, *, kind: str, scheduler: str = "", pane_id: Optional[str] = None, task: str = "",
        target: str = "", stage_tag: str = "", write_cooldown: bool = True, install_signal_handlers: bool = False,
    ) -> None:
        self.kind, self.scheduler, self.task, self.target, self.stage_tag = kind, scheduler, task, target, stage_tag
        self.pane_id = (os.environ.get("HC_TERMINAL_ID") or "") if pane_id is None else pane_id
        self.write_cooldown, self.install_signal_handlers = write_cooldown, install_signal_handlers
        self.path: Optional[Path] = None
        self._cleaned, self._sigterm_installed, self._prev_sigterm = False, False, None

    def _write(self, path: Path, extra: dict[str, Any]) -> bool:
        try:
            atomic_write_json(path, {
                "kind": self.kind, "scheduler": self.scheduler, "pane_id": self.pane_id,
                "task": self.task, "target": self.target, **extra,
            }, compact=True)
            return True
        except OSError:
            return False

    def _set_sigterm(self, handler: Any) -> bool:
        try:
            signal.signal(signal.SIGTERM, handler)
            return True
        except (OSError, ValueError):
            return False

    def __enter__(self) -> "ActiveWorkGuard":
        if not (self.scheduler or self.pane_id or self.task):
            return self
        pid, key = os.getpid(), _safe_name(self.scheduler or self.pane_id or self.task)
        path = active_loops_dir() / f"{_safe_name(self.kind)}-{key}-{pid}.json"
        meta = {"pid": pid, "stage_tag": self.stage_tag, "started_at": time.time(), "proc_start": _proc_start(pid)}
        if not self._write(path, meta):
            return self
        self.path, self._cleaned = path, False
        atexit.register(self.cleanup)
        if self.install_signal_handlers and threading.current_thread() is threading.main_thread():
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)
            self._sigterm_installed = self._set_sigterm(self._handle_sigterm)
        return self

    def _handle_sigterm(self, _signum: int, _frame: Any) -> None:
        self.cleanup()
        raise SystemExit(143)

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if self.path is not None:
            # INV-LOCK-01：先写唤醒冷却标记再删锁文件，消灭无锁无冷却空窗
            if self.write_cooldown:
                self._record_cooldown()
            _safe_unlink(self.path)
        if self._sigterm_installed:
            self._sigterm_installed = False
            self._set_sigterm(self._prev_sigterm)

    def _record_cooldown(self) -> None:
        key = _safe_name(self.pane_id or self.scheduler or self.task)
        self._write(cooldown_dir() / f"{key}.json", {"finished_at": time.time()})

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()


def _iter_json_entries(directory: Path) -> Sequence[tuple[Path, dict[str, Any]]]:
    return (
        [(p, m) for p in directory.glob("*.json") if (m := read_json_dict(p, strict=False))]
        if directory.is_dir() else ()
    )


def has_live_active_lock(
    scheduler_name: str, scheduler_pane: str, *, task: str = "",
    now: Optional[float] = None, cooldown_s: float = WAKEUP_COOLDOWN_S, state_root: Optional[Path] = None,
) -> Optional[str]:
    if not (scheduler_name or scheduler_pane or task):
        return None
    for path, meta in _iter_json_entries(active_loops_dir(state_root)):
        pid = _num(meta.get("pid"), int, -1)
        if not _is_lock_pid_valid(pid, meta):
            _safe_unlink(path)
        elif _matches_scheduler(meta, scheduler_name, scheduler_pane, task):
            return f"active {meta.get('kind') or 'dev-review-loop'} (pid={pid})"
    if cooldown_s > 0:
        cur_now = float(time.time() if now is None else now)
        for path, meta in _iter_json_entries(cooldown_dir(state_root)):
            fin = _num(meta.get("finished_at"), float, 0.0)
            age = cur_now - fin
            if fin <= 0 or age >= cooldown_s or age < -60:
                _safe_unlink(path)
            elif _matches_scheduler(meta, scheduler_name, scheduler_pane, task):
                return f"recent {meta.get('kind') or 'background-wait'} exit ({max(0, int(age))}s ago)"
    return None


def scheduler_registered_members(
    scheduler_name: str, agents: Optional[Sequence[Mapping[str, Any]]] = None, *, state_root: Optional[Path] = None
) -> tuple[set[str], set[str]]:
    if not scheduler_name:
        return set(), set()
    loaded = JSON_CACHE.get(members_registry_path(state_root), default={}, copy=False)
    rows = [
        (str(pid), str(meta.get("name") or ""))
        for pid, meta in (loaded.items() if isinstance(loaded, dict) else ())
        if isinstance(meta, dict) and str(meta.get("scheduler") or "") == scheduler_name
    ]
    panes, names = {p for p, _ in rows}, {n for _, n in rows if n}
    if agents and panes:
        names.update(n for a in agents if str(a.get("pane_id") or "") in panes and (n := str(a.get("name") or "")))
    return panes, names


def _extract_flag_value(tokens: Sequence[str], flag: str) -> str:
    pfx = f"{flag}="
    return next(
        (tokens[i + 1] if t == flag and i + 1 < len(tokens) else t[len(pfx):]
         for i, t in enumerate(tokens) if (t == flag and i + 1 < len(tokens)) or t.startswith(pfx)),
        "",
    )

def detect_agy_background_task(screen: str) -> Optional[str]:
    if not screen:
        return None
    lines = _ANSI_CSI_RE.sub("", screen).replace("\r\n", "\n").replace("\r", "\n").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    lo = max(-1, len(lines) - 5)
    footer = next((i for i in range(len(lines) - 1, lo, -1) if _AGY_FOOTER_CUE_RE.search(lines[i])), -1)
    if footer < 0:
        return None
    p_idx = next(
        (i for i in range(footer - 1, max(0, footer - 24), -1)
         if _AGY_PROMPT_RE.match(lines[i]) and _AGY_DIVIDER_RE.match(lines[i - 1])), -1
    )
    c_div = next((i for i in range(p_idx + 1, footer) if _AGY_DIVIDER_RE.match(lines[i])), -1) if p_idx >= 0 else -1
    if c_div >= 0:
        for row in lines[c_div + 1 : footer]:
            if m_run := _AGY_RUNNING_TASK_RE.match(row):
                cmd = " ".join(m_run.group("cmd").split())
                return (cmd[:77] + "...") if len(cmd) > 80 else cmd
    if m := _AGY_FOOTER_TASKS_RE.search(lines[footer]):
        cnt = int(m.group(1))
        return f"{cnt} background task{'s' if cnt != 1 else ''}"
    return None

def describe_background_work(reason: str) -> str:
    low = (reason or "").lower()
    return next((label for needle, label in _BG_WORK_LABELS if needle in low), "正在后台执行命令")

def _match_wait_script(tokens: Sequence[str]) -> tuple[int, str]:
    if not tokens:
        return -1, ""
    exe = os.path.basename(tokens[0]).lower()
    if exe in _TRACKED_WAIT_SCRIPTS:
        return 0, exe
    env_py = exe == "env" and len(tokens) > 1 and os.path.basename(tokens[1]).lower().startswith("python")
    if not (exe.startswith("python") or env_py):
        return -1, ""
    for i in range(2 if exe == "env" else 1, len(tokens)):
        if tokens[i] in ("-c", "-m"):
            break
        if (b := os.path.basename(tokens[i])) in _TRACKED_WAIT_SCRIPTS:
            return i, b
    return -1, ""


def find_live_waiter_process(
    member_names: Sequence[str] | set[str], member_panes: Sequence[str] | set[str],
    *, task: str = "", ps_output: Optional[str] = None, ps_reader: Optional[Callable[[], str]] = None,
) -> Optional[str]:
    targets = {str(x) for x in (*member_names, *member_panes) if x}
    if not targets and not task:
        return None
    try:
        ps_output = ps_output if ps_output is not None else ((ps_reader() or "") if ps_reader else ps_table())
    except Exception:
        return None
    self_pid = os.getpid()
    for raw_line in (ps_output or "").splitlines():
        parts = raw_line.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit() or (pid := int(parts[0])) == self_pid:
            continue
        if not any(s in parts[1] for s in _TRACKED_WAIT_SCRIPTS):
            continue
        try:
            tokens = shlex.split(parts[1])
        except ValueError:
            tokens = parts[1].split()
        s_idx, s_name = _match_wait_script(tokens)
        if s_idx < 0:
            continue
        args = tokens[s_idx + 1 :]
        if task and _extract_flag_value(args, "--task") == task:
            return f"live {s_name} process (pid={pid}, task={task})"
        if targets and s_name in ("member-wait.py", "member-settle.py"):
            if hit := next((t for t in args if not t.startswith("-") and t in targets), ""):
                return f"live {s_name} process (pid={pid}, target={hit})"
        elif targets and s_name == "dev-review-loop.py":
            if (dm := _extract_flag_value(args, "--dev-member")) in targets:
                return f"live {s_name} process (pid={pid}, member={dm})"
    return None


def blocking_reason(
    scheduler_name: str, scheduler_pane: str, *, agents: Optional[Sequence[Mapping[str, Any]]] = None,
    task: str = "", now: Optional[float] = None, cooldown_s: float = WAKEUP_COOLDOWN_S,
    ps_output: Optional[str] = None, ps_reader: Optional[Callable[[], str]] = None,
    state_root: Optional[Path] = None, pane_screen: Optional[str] = None,
    screen_reader: Optional[Callable[[str], str]] = None, agent_kind: str = "",
) -> Optional[str]:
    if r := has_live_active_lock(
        scheduler_name, scheduler_pane, task=task, now=now, cooldown_s=cooldown_s, state_root=state_root
    ):
        return r
    panes, names = scheduler_registered_members(scheduler_name, agents=agents, state_root=state_root)
    if r := find_live_waiter_process(names, panes, task=task, ps_output=ps_output, ps_reader=ps_reader):
        return r
    kind = (agent_kind or "").strip().lower() or next(
        (str(a.get("agent") or a.get("kind") or "").strip().lower()
         for a in (agents or ()) if scheduler_pane and str(a.get("pane_id") or "") == scheduler_pane),
        "",
    )
    if scheduler_pane and kind in ("", "agy") and (pane_screen is not None or screen_reader is not None):
        try:
            screen = pane_screen if pane_screen is not None else screen_reader(scheduler_pane)  # type: ignore[misc]
        except Exception:
            screen = ""
        if bg := detect_agy_background_task(screen or ""):
            return f"active agy background task ({bg})"
    return None
