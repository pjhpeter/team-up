#!/usr/bin/env python3
"""调度者后台在途任务锁与唤醒冷却守卫（防止自动清脑或 /clear 引发双调度并发脑裂）。

场景：
- 调度者通过后台命令运行 `member-wait.py` 或 `dev-review-loop.py` 等待成员完成时，
  调度者自身处于 idle；成员刚切回 idle 但等待脚本还在 30 秒轮询/收尾空隙、或脚本刚退出
  1～10 秒内（agy Language Server 正在投递后台任务结束消息唤醒旧会话）时，
  如果此时触发 `/clear`（reset-session.py），旧会话仍会被后台任务唤醒，导致新旧两个
  调度者同时指挥同一任务。

机制（三层防护）：
1. 活跃锁：运行中的 `member-wait.py` / `dev-review-loop.py` 在 `$HWF_STATE_DIR/active-loops/`
   写入含 PID、pane_id、scheduler、task 的锁文件，退出时清理；读侧验 PID 存活并清理死锁。
2. 唤醒冷却期：后台任务退出时写入 `$HWF_STATE_DIR/active-loops/cooldown/` 标记，默认保护
   20 秒，确保宿主（如 agy）有充足时间把完成事件投递给旧会话并切回 working。
3. 进程表兜底：扫描 `ps -axo pid,command`，捕获尚未写锁或历史启动的同任务/同成员
   `member-wait.py` / `member-settle.py` / `dev-review-loop.py` 存活进程。
"""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

WAKEUP_COOLDOWN_S = 20.0
_TRACKED_WAIT_SCRIPTS = frozenset({
    "member-wait.py",
    "member-settle.py",
    "dev-review-loop.py",
    "wait-pipeline.py",
})
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_AGY_DIVIDER_RE = re.compile(r"^\s*[─━]{8,}\s*$")
_AGY_PROMPT_RE = re.compile(r"^\s*[>❯](?:\s|$)")
_AGY_FOOTER_CUE_RE = re.compile(
    r"\?\s*for\s+shortcuts|\b(?:accept-edits|auto|plan)\b\s*·|·\s*[1-9]\d*\s+tasks?\b",
    re.I,
)
_AGY_FOOTER_TASKS_RE = re.compile(r"·\s*([1-9]\d*)\s+tasks?\b", re.I)
# agy 后台任务托盘位于 `>` 输入框底线与底部快捷键栏之间，单行格式如：
#   ● [18:55:03] python3 ~/.hwf/scripts/wait-pipeline.py --repo /... running
_AGY_RUNNING_TASK_RE = re.compile(
    r"^\s*[●○◐◑◒◓◉•*\u2800-\u28FF]+\s+\[\d{2}:\d{2}:\d{2}\]\s+(?P<cmd>.+?)\s+running\s*$",
    re.I,
)


def state_dir(state_root: Optional[Path] = None) -> Path:
    if state_root is not None:
        return Path(state_root)
    env_dir = os.environ.get("HWF_STATE_DIR")
    return Path(env_dir) if env_dir else Path.home() / ".hwf/state"


def active_loops_dir(state_root: Optional[Path] = None) -> Path:
    return state_dir(state_root) / "active-loops"


def cooldown_dir(state_root: Optional[Path] = None) -> Path:
    return active_loops_dir(state_root) / "cooldown"


def members_registry_path(state_root: Optional[Path] = None) -> Path:
    return state_dir(state_root) / "members.json"


def _safe_name(text: str) -> str:
    return _SAFE_RE.sub("_", text) or "unknown"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _matches_scheduler(
    meta: Mapping[str, Any],
    scheduler_name: str,
    scheduler_pane: str,
    task: str = "",
) -> bool:
    owner = str(meta.get("scheduler") or "")
    pane = str(meta.get("pane_id") or "")
    meta_task = str(meta.get("task") or "")
    if owner and scheduler_name and owner == scheduler_name:
        return True
    if pane and scheduler_pane and pane == scheduler_pane:
        return True
    if meta_task and task and meta_task == task:
        return True
    return False


class ActiveWorkGuard:
    """后台等待/闭环进程活跃锁：进入时落盘锁文件，退出时删锁并写入短暂唤醒冷却期。"""

    def __init__(
        self,
        *,
        kind: str,
        scheduler: str = "",
        pane_id: Optional[str] = None,
        task: str = "",
        target: str = "",
        stage_tag: str = "",
        write_cooldown: bool = True,
        install_signal_handlers: bool = False,
    ) -> None:
        self.kind = kind
        self.scheduler = scheduler
        self.pane_id = (os.environ.get("HC_TERMINAL_ID") or "") if pane_id is None else pane_id
        self.task = task
        self.target = target
        self.stage_tag = stage_tag
        self.write_cooldown = write_cooldown
        self.install_signal_handlers = install_signal_handlers
        self.path: Optional[Path] = None
        self._cleaned = False
        self._prev_sigterm: Any = None
        self._sigterm_installed = False

    def __enter__(self) -> "ActiveWorkGuard":
        if not (self.scheduler or self.pane_id or self.task):
            return self
        key = _safe_name(self.scheduler or self.pane_id or self.task)
        prefix = _safe_name(self.kind)
        lock_dir = active_loops_dir()
        self.path = lock_dir / f"{prefix}-{key}-{os.getpid()}.json"
        payload: dict[str, Any] = {
            "kind": self.kind,
            "scheduler": self.scheduler,
            "pane_id": self.pane_id,
            "pid": os.getpid(),
            "task": self.task,
            "target": self.target,
            "stage_tag": self.stage_tag,
            "started_at": time.time(),
        }
        try:
            _atomic_write_json(self.path, payload)
        except OSError:
            self.path = None
            return self
        self._cleaned = False
        atexit.register(self.cleanup)
        if self.install_signal_handlers and threading.current_thread() is threading.main_thread():
            try:
                self._prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, self._handle_sigterm)
                self._sigterm_installed = True
            except (OSError, ValueError):
                self._sigterm_installed = False
        return self

    def _handle_sigterm(self, _signum: int, _frame: Any) -> None:
        self.cleanup()
        raise SystemExit(143)

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if self.path is not None:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            if self.write_cooldown:
                self._record_cooldown()
        if self._sigterm_installed:
            self._sigterm_installed = False
            try:
                signal.signal(signal.SIGTERM, self._prev_sigterm)
            except (OSError, ValueError):
                pass

    def _record_cooldown(self) -> None:
        key = _safe_name(self.pane_id or self.scheduler or self.task)
        marker = cooldown_dir() / f"{key}.json"
        payload = {
            "kind": self.kind,
            "scheduler": self.scheduler,
            "pane_id": self.pane_id,
            "task": self.task,
            "target": self.target,
            "finished_at": time.time(),
        }
        try:
            _atomic_write_json(marker, payload)
        except OSError:
            pass

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()


def has_live_active_lock(
    scheduler_name: str,
    scheduler_pane: str,
    *,
    task: str = "",
    now: Optional[float] = None,
    cooldown_s: float = WAKEUP_COOLDOWN_S,
    state_root: Optional[Path] = None,
) -> Optional[str]:
    """检查该调度者是否有存活后台任务锁或刚退出冷却标记；命中返回原因，否则返回 None。"""
    if not (scheduler_name or scheduler_pane or task):
        return None
    loop_dir = active_loops_dir(state_root)
    if loop_dir.is_dir():
        for path in list(loop_dir.glob("*.json")):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, Mapping):
                continue
            pid = int(meta.get("pid") or 0)
            if not _pid_alive(pid):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if _matches_scheduler(meta, scheduler_name, scheduler_pane, task=task):
                kind = str(meta.get("kind") or "dev-review-loop")
                return f"active {kind} (pid={pid})"

    cdir = cooldown_dir(state_root)
    if cooldown_s > 0 and cdir.is_dir():
        cur_now = float(time.time() if now is None else now)
        for path in list(cdir.glob("*.json")):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, Mapping):
                continue
            try:
                finished_at = float(meta.get("finished_at") or 0.0)
            except (TypeError, ValueError):
                finished_at = 0.0
            age = cur_now - finished_at
            if finished_at <= 0 or age >= cooldown_s or age < -60:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if _matches_scheduler(meta, scheduler_name, scheduler_pane, task=task):
                kind = str(meta.get("kind") or "background-wait")
                return f"recent {kind} exit ({max(0, int(age))}s ago)"
    return None


def scheduler_registered_members(
    scheduler_name: str,
    agents: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    state_root: Optional[Path] = None,
) -> tuple[set[str], set[str]]:
    """读取 members.json 中归属该调度者的成员 (pane_ids, names)。"""
    panes: set[str] = set()
    names: set[str] = set()
    if not scheduler_name:
        return panes, names
    reg_path = members_registry_path(state_root)
    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, Mapping):
            for pid, meta in loaded.items():
                if isinstance(meta, Mapping) and str(meta.get("scheduler") or "") == scheduler_name:
                    panes.add(str(pid))
                    name = str(meta.get("name") or "")
                    if name:
                        names.add(name)
    if agents and panes:
        for agent in agents:
            pid = str(agent.get("pane_id") or "")
            name = str(agent.get("name") or "")
            if pid in panes and name:
                names.add(name)
    return panes, names


def _extract_flag_value(tokens: Sequence[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, tok in enumerate(tokens):
        if tok == flag and idx + 1 < len(tokens):
            return tokens[idx + 1]
        if tok.startswith(prefix):
            return tok[len(prefix):]
    return ""


def extract_herdr_read_text(raw: str) -> str:
    """兼容 `hc read --json`（顶层 text）与纯文本输出。"""
    if not raw:
        return ""
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, Mapping):
                if isinstance(data.get("text"), str):
                    return str(data["text"])
                res = data.get("result")
                if isinstance(res, Mapping):
                    text_val = res.get("text") or res.get("content")
                    if isinstance(text_val, str):
                        return text_val
        except ValueError:
            pass
    return raw


def detect_agy_background_task(screen: str) -> Optional[str]:
    """检测 agy 终端底部任务托盘或状态栏是否仍有运行中的后台任务。

    Herdr 官方 agy.toml 在 agy 回到 `>` 提示符后一律报 idle，即使底部仍有
    `● [HH:MM:SS] <cmd> running` 后台作业。此处只检查 `>` 输入框闭合分隔线之后
    到状态栏之间的托盘区，避免对话正文引用同类文本时误判。
    """
    if not screen:
        return None
    cleaned = _ANSI_CSI_RE.sub("", screen).replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return None

    # 从底部非空行定位 agy 状态栏（最多检查末 4 行以兼容窄屏折行）
    footer_idx = -1
    footer_fallback: Optional[str] = None
    scan_floor = max(0, len(lines) - 4)
    for idx in range(len(lines) - 1, scan_floor - 1, -1):
        row = lines[idx]
        if not row.strip():
            continue
        if _AGY_FOOTER_CUE_RE.search(row):
            footer_idx = idx
            m_tasks = _AGY_FOOTER_TASKS_RE.search(row)
            if m_tasks:
                count = int(m_tasks.group(1))
                footer_fallback = f"{count} background task" + ("s" if count != 1 else "")
            break
    if footer_idx < 0:
        return None

    # 仅在状态栏上方末 24 行内查找 agy 底部输入框（由上下两条水平分隔线框住的 `>` 行）
    window_start = max(0, footer_idx - 24)
    prompt_idx = -1
    for idx in range(footer_idx - 1, window_start, -1):
        if _AGY_PROMPT_RE.match(lines[idx]) and _AGY_DIVIDER_RE.match(lines[idx - 1]):
            prompt_idx = idx
            break
    if prompt_idx >= 0:
        close_divider = -1
        for idx in range(prompt_idx + 1, footer_idx):
            if _AGY_DIVIDER_RE.match(lines[idx]):
                close_divider = idx
                break
        if close_divider >= 0:
            for row in lines[close_divider + 1 : footer_idx]:
                if not row.strip() or _AGY_DIVIDER_RE.match(row):
                    continue
                m_run = _AGY_RUNNING_TASK_RE.match(row)
                if m_run:
                    cmd = " ".join(m_run.group("cmd").split())
                    if len(cmd) > 80:
                        cmd = cmd[:77] + "..."
                    return cmd

    return footer_fallback


def describe_background_work(reason: str) -> str:
    """将内部后台活跃原因映射为稳定的大白话状态文案（不含动态 PID/时间戳，避免巡检去重抖动）。"""
    low = (reason or "").lower()
    if "wait-pipeline" in low:
        return "正在后台等待流水线"
    if "dev-review-loop" in low:
        return "正在后台运行开发评审闭环"
    if "member-wait" in low or "member-settle" in low:
        return "正在后台等待成员"
    return "正在后台执行命令"


def find_live_waiter_process(
    member_names: Sequence[str] | set[str],
    member_panes: Sequence[str] | set[str],
    *,
    task: str = "",
    ps_output: Optional[str] = None,
    ps_reader: Optional[Callable[[], str]] = None,
) -> Optional[str]:
    """兜底扫描进程表，捕获未带锁文件但仍在等待该调度者成员或同任务的后台脚本。"""
    targets = {str(x) for x in member_names if x} | {str(x) for x in member_panes if x}
    if not targets and not task:
        return None
    if ps_output is None:
        if ps_reader is not None:
            try:
                ps_output = ps_reader() or ""
            except Exception:
                return None
        else:
            try:
                res = subprocess.run(
                    ["ps", "-axo", "pid,command"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if res.returncode != 0:
                    return None
                ps_output = res.stdout
            except (OSError, subprocess.SubprocessError):
                return None

    self_pid = os.getpid()
    for raw_line in ps_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid == self_pid:
            continue
        cmdline = parts[1]
        if not any(script in cmdline for script in _TRACKED_WAIT_SCRIPTS):
            continue
        try:
            tokens = shlex.split(cmdline)
        except ValueError:
            tokens = cmdline.split()
        if not tokens:
            continue
        exe_base = os.path.basename(tokens[0]).lower()
        # 仅认脚本直跑或 python/env python 拉起的真实进程，排除 echo/rg/sh -c 文本误命中
        is_python_runner = exe_base.startswith("python") or (
            exe_base == "env" and len(tokens) > 1 and os.path.basename(tokens[1]).lower().startswith("python")
        )
        script_idx = -1
        script_name = ""
        if exe_base in _TRACKED_WAIT_SCRIPTS:
            script_idx = 0
            script_name = exe_base
        elif is_python_runner:
            start_idx = 2 if exe_base == "env" else 1
            for idx in range(start_idx, len(tokens)):
                tok = tokens[idx]
                if tok.startswith("-"):
                    continue
                base = os.path.basename(tok)
                if base in _TRACKED_WAIT_SCRIPTS:
                    script_idx = idx
                    script_name = base
                break
        if script_idx < 0:
            continue
        args = tokens[script_idx + 1:]
        if task and _extract_flag_value(args, "--task") == task:
            return f"live {script_name} process (pid={pid}, task={task})"
        if targets:
            if script_name in ("member-wait.py", "member-settle.py"):
                for tok in args:
                    if not tok.startswith("-") and tok in targets:
                        return f"live {script_name} process (pid={pid}, target={tok})"
            elif script_name == "dev-review-loop.py":
                dev_member = _extract_flag_value(args, "--dev-member")
                if dev_member and dev_member in targets:
                    return f"live {script_name} process (pid={pid}, member={dev_member})"
    return None


def blocking_reason(
    scheduler_name: str,
    scheduler_pane: str,
    *,
    agents: Optional[Sequence[Mapping[str, Any]]] = None,
    task: str = "",
    now: Optional[float] = None,
    cooldown_s: float = WAKEUP_COOLDOWN_S,
    ps_output: Optional[str] = None,
    ps_reader: Optional[Callable[[], str]] = None,
    state_root: Optional[Path] = None,
    pane_screen: Optional[str] = None,
    screen_reader: Optional[Callable[[str], str]] = None,
    agent_kind: str = "",
) -> Optional[str]:
    """统一后台活跃判定：活跃锁 / 刚退出冷却期 / 进程表兜底 / agy 底部运行中后台任务托盘。"""
    lock_reason = has_live_active_lock(
        scheduler_name,
        scheduler_pane,
        task=task,
        now=now,
        cooldown_s=cooldown_s,
        state_root=state_root,
    )
    if lock_reason:
        return lock_reason
    member_panes, member_names = scheduler_registered_members(
        scheduler_name, agents=agents, state_root=state_root
    )
    ps_reason = find_live_waiter_process(
        member_names, member_panes, task=task, ps_output=ps_output, ps_reader=ps_reader
    )
    if ps_reason:
        return ps_reason

    kind = (agent_kind or "").strip().lower()
    if not kind and agents and scheduler_pane:
        for agent in agents:
            if str(agent.get("pane_id") or "") == scheduler_pane:
                kind = str(agent.get("agent") or agent.get("kind") or "").strip().lower()
                break
    if scheduler_pane and kind in ("", "agy") and (pane_screen is not None or screen_reader is not None):
        screen = pane_screen
        if screen is None and screen_reader is not None:
            try:
                screen = screen_reader(scheduler_pane)
            except Exception:
                screen = ""
        bg_cmd = detect_agy_background_task(screen or "")
        if bg_cmd:
            return f"active agy background task ({bg_cmd})"
    return None
