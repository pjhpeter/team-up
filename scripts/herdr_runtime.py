#!/usr/bin/env python3
"""Herdr Desktop (`herdr-core` / `hc` + `herdr-app`) 统一运行时底座。

为 team-up 全部脚本提供统一的终端生命周期、状态查询、读屏、发消息、打标签、
桌面窗口编排（best-effort）与各执行体会话文件反查能力。
"""

from __future__ import annotations

from datetime import datetime
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Mapping, Optional, Sequence
import uuid

HC_SYNTAX_EXIT = 2
HC_NOT_FOUND_EXIT = 3
HC_BLOCKED_EXIT = 9

DEFAULT_SPACE_ID = "sp-hwf-team"
# 团队终端（调度者与成员）启动时声明的环境变量。AGENTS_MEMORY_QUIET 是共用记忆库的静默约定：
# 这些会话里的「用户消息」来自调度流程而不是真人，不需要记忆整理提醒和回合末记忆检查。
TEAM_TERMINAL_ENV: Mapping[str, str] = {"AGENTS_MEMORY_QUIET": "1"}
KNOWN_AGENT_KINDS = frozenset({"agy", "codex", "claude", "droid", "omp", "pi"})
SHELL_NAMES = frozenset({"sh", "zsh", "bash", "fish", "dash", "ksh", "nu", "pwsh", "powershell"})

_KIND_ALIASES = {
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "agy": "agy",
    "claude-code": "claude",
    "claude": "claude",
    "codex-cli": "codex",
    "codex": "codex",
    "droid": "droid",
    "omp": "omp",
    "pi": "pi",
}


class HerdrRuntimeError(RuntimeError):
    """hc 或 herdr-app 调用失败。"""

    def __init__(
        self,
        message: str,
        *,
        returncode: int = 1,
        kind: str = "",
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.kind = kind
        self.stdout = stdout
        self.stderr = stderr


def hc_bin(env: Optional[Mapping[str, str]] = None) -> str:
    source = os.environ if env is None else env
    return str(source.get("HC_BIN") or "hc")


def herdr_app_bin(env: Optional[Mapping[str, str]] = None) -> str:
    source = os.environ if env is None else env
    return str(source.get("HERDR_APP_BIN") or "herdr-app")


def _app_ipc_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    """Herdr Desktop 只控制 default 会话；显式禁用或隔离 HC_SESSION 时跳过桌面 IPC。"""
    source = os.environ if env is None else env
    if str(source.get("HERDR_APP_DISABLE") or "").strip().lower() in ("1", "true", "yes"):
        return False
    session = str(source.get("HC_SESSION") or "").strip()
    if session and session != "default":
        return False
    return True


def resolve_executable(cmd: str, *, env: Optional[Mapping[str, str]] = None) -> str:
    """将命令名解析为绝对路径，避免 hc daemon 的 launchd PATH 与当前 shell 不一致。"""
    raw = str(cmd or "").strip()
    if not raw or os.path.isabs(raw) or os.path.sep in raw:
        return raw
    source = os.environ if env is None else env
    found = shutil.which(raw, path=source.get("PATH"))
    if found:
        return found
    for extra in (
        Path.home() / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ):
        cand = extra / raw
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return raw


def current_terminal_id(env: Optional[Mapping[str, str]] = None) -> str:
    source = os.environ if env is None else env
    return str(source.get("HC_TERMINAL_ID") or "").strip()


def in_herdr(env: Optional[Mapping[str, str]] = None) -> bool:
    return bool(current_terminal_id(env))


def normalize_kind(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    base = os.path.basename(text).lower()
    if base in _KIND_ALIASES:
        return _KIND_ALIASES[base]
    for prefix, canonical in _KIND_ALIASES.items():
        if base.startswith(f"{prefix}-") or base == prefix:
            return canonical
    return base


def extract_status(raw: Mapping[str, Any]) -> str:
    if str(raw.get("state") or "live").lower() == "finished":
        return "finished"
    st = raw.get("status")
    if isinstance(st, Mapping):
        val = str(st.get("state") or "").strip().lower()
        return val or "unknown"
    if isinstance(st, str) and st.strip():
        return st.strip().lower()
    legacy = raw.get("agent_status")
    if isinstance(legacy, str) and legacy.strip():
        return legacy.strip().lower()
    return "unknown"


def extract_read_text(raw: str) -> str:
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


def parse_hc_error(stdout: str, stderr: str) -> tuple[str, str]:
    """从 hc 输出解析 (kind, message)；非 JSON 时返回 ('', 原始文本)。"""
    for candidate in (stderr, stdout):
        text = (candidate or "").strip()
        if not text:
            continue
        if text.startswith("{"):
            try:
                data = json.loads(text)
                err = data.get("error") if isinstance(data, Mapping) else None
                if isinstance(err, Mapping):
                    kind = str(err.get("kind") or "").strip()
                    msg = str(err.get("message") or "").strip()
                    hint = str(err.get("hint") or "").strip()
                    full = f"{msg} ({hint})" if hint else msg
                    return kind, full or text
            except ValueError:
                pass
    fallback = (stderr or "").strip() or (stdout or "").strip()
    return "", fallback


def is_not_found_error(error: object) -> bool:
    if isinstance(error, HerdrRuntimeError):
        if error.returncode == HC_NOT_FOUND_EXIT or error.kind == "not_found":
            return True
    text = str(error or "").lower()
    return any(
        needle in text
        for needle in ("not_found", "no terminal", "agent_not_found", "pane_not_found")
    )


def _infer_kind(raw: Mapping[str, Any], labels: Mapping[str, str], fg: Mapping[str, Any]) -> str:
    if labels.get("hwf.kind"):
        return normalize_kind(labels["hwf.kind"])
    st = raw.get("status")
    if isinstance(st, Mapping) and st.get("app"):
        return normalize_kind(st["app"])
    argv = raw.get("argv")
    if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)) and argv:
        first = normalize_kind(argv[0])
        if first and first not in SHELL_NAMES:
            return first
    if raw.get("agent"):
        ag = normalize_kind(raw["agent"])
        if ag and ag not in SHELL_NAMES:
            return ag
    if fg.get("name"):
        fg_kind = normalize_kind(fg["name"])
        if fg_kind and fg_kind not in SHELL_NAMES:
            return fg_kind
    return normalize_kind(raw.get("agent") or fg.get("name") or "")


def is_agent_terminal(term: Mapping[str, Any]) -> bool:
    """判断 hc 终端是否为 Agent（而非普通交互 shell / 常驻监听脚本）。"""
    if str(term.get("state") or "live").lower() == "finished":
        return False
    labels = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
    if labels.get("hwf.role") or labels.get("hwf.kind"):
        return True
    name = str(term.get("name") or "").strip()
    if name:
        return True
    if term.get("reported") or term.get("status") is not None:
        return True
    agent = normalize_kind(term.get("agent") or "")
    return agent in KNOWN_AGENT_KINDS


def normalize_terminal(
    raw: Mapping[str, Any],
    *,
    tab_labels: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """将 hc get/ls 原始 JSON 规范化为 team-up 统一终端对象。"""
    labels_raw = raw.get("labels")
    labels: dict[str, str] = (
        {str(k): str(v) for k, v in labels_raw.items() if v is not None}
        if isinstance(labels_raw, Mapping)
        else {}
    )
    address = str(raw.get("address") or raw.get("pane_id") or "")
    fg_raw = raw.get("foreground")
    fg = dict(fg_raw) if isinstance(fg_raw, Mapping) else {}
    argv_raw = raw.get("argv")
    argv = [str(a) for a in argv_raw] if isinstance(argv_raw, Sequence) and not isinstance(argv_raw, (str, bytes)) else []

    state = str(raw.get("state") or "live").lower()
    agent_status = extract_status(raw)
    kind = _infer_kind(raw, labels, fg)
    space_id = str(labels.get("herdr.space") or raw.get("space_id") or raw.get("workspace_id") or "")
    tab_id = str(labels.get("herdr.tab") or raw.get("tab_id") or "")
    fg_cwd = str(fg.get("cwd") or raw.get("foreground_cwd") or raw.get("cwd") or "")
    cwd = str(raw.get("cwd") or fg_cwd)
    title = str(labels.get("hwf.title") or raw.get("label") or raw.get("title") or "")
    tab_label = str(
        labels.get("hwf.tab_label")
        or (tab_labels.get(tab_id, "") if tab_labels and tab_id else "")
        or raw.get("tab_label")
        or ""
    )
    session_val = str(labels.get("hwf.session") or "").strip()
    agent_session: Optional[dict[str, Any]] = None
    if session_val:
        sess_kind = "path" if (os.path.sep in session_val or session_val.endswith(".jsonl") or session_val.endswith(".db")) else "id"
        agent_session = {"agent": kind, "kind": sess_kind, "value": session_val}
    elif isinstance(raw.get("agent_session"), Mapping):
        agent_session = dict(raw["agent_session"])

    name_val = raw.get("name")
    name = str(name_val) if name_val else None

    return {
        "address": address,
        "name": name,
        "state": state,
        "status": raw.get("status"),
        "cwd": cwd,
        "foreground_cwd": fg_cwd,
        "foreground": fg,
        "argv": argv,
        "pid": raw.get("pid"),
        "created_ms": raw.get("created_ms"),
        "parent": raw.get("parent"),
        "labels": labels,
        "reported": bool(raw.get("reported")),
        "keep": bool(raw.get("keep")),
        "turn": raw.get("turn"),
        "title": title,
        "where": str(raw.get("where") or ""),
        # 统一字段（供全仓脚本直接使用）
        "pane_id": address,
        "tab_id": tab_id,
        "workspace_id": space_id,
        "space_id": space_id,
        "agent": kind,
        "agent_status": agent_status,
        "interactive_ready": state == "live" and agent_status in ("idle", "done", "working", "blocked"),
        "label": title,
        "tab_label": tab_label,
        "agent_session": agent_session,
    }


def parse_hc_list_payload(raw_json: str) -> list[dict[str, Any]]:
    data = json.loads(raw_json) if (raw_json or "").strip() else {}
    if isinstance(data, Mapping):
        items = data.get("terminals")
        if isinstance(items, list):
            return [normalize_terminal(item) for item in items if isinstance(item, Mapping)]
    return []


def parse_hc_get_payload(
    raw_json: str,
    *,
    tab_labels: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    data = json.loads(raw_json) if (raw_json or "").strip() else {}
    if not isinstance(data, Mapping):
        return {}
    return normalize_terminal(data, tab_labels=tab_labels)


# ---------- hc CLI 调用 ----------


def run_hc(
    *args: str,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [binary or hc_bin(env), *args]
    run_env = dict(os.environ) if env is None else dict(env)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, env=run_env)


def hc_json(
    *args: str,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    res = run_hc(*args, binary=binary, timeout=timeout, env=env)
    if res.returncode != 0:
        kind, msg = parse_hc_error(res.stdout, res.stderr)
        sub = " ".join(args[:2])
        raise HerdrRuntimeError(
            f"hc {sub} failed (exit {res.returncode}): {msg or 'unknown error'}",
            returncode=res.returncode,
            kind=kind,
            stdout=res.stdout,
            stderr=res.stderr,
        )
    out = (res.stdout or "").strip()
    if not out:
        return {}
    try:
        parsed = json.loads(out)
    except ValueError as exc:
        raise HerdrRuntimeError(
            f"hc {' '.join(args[:2])} returned invalid JSON: {out[:200]}",
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
        ) from exc
    return dict(parsed) if isinstance(parsed, Mapping) else {"data": parsed}


def hc_rpc(
    method: str,
    params: Mapping[str, Any],
    *,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """经 `hc connect` 发一次 JSON-RPC 请求，用于 hc 命令行没有对应参数的能力。"""
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)}, ensure_ascii=False)
    run_env = dict(os.environ) if env is None else dict(env)
    res = subprocess.run(
        [binary or hc_bin(env), "connect"],
        input=request + "\n",
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=run_env,
    )
    reply: Optional[Mapping[str, Any]] = None
    for line in (res.stdout or "").splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, Mapping) and parsed.get("id") == 1:
            reply = parsed
            break
    if reply is None:
        detail = (res.stderr or res.stdout or "").strip()[:200]
        raise HerdrRuntimeError(
            f"hc {method} returned no reply (exit {res.returncode}): {detail or 'empty output'}",
            returncode=res.returncode or 1,
            stdout=res.stdout,
            stderr=res.stderr,
        )
    error = reply.get("error")
    if isinstance(error, Mapping):
        data = error.get("data")
        kind = str(data.get("kind") or "") if isinstance(data, Mapping) else ""
        # hc connect 出错时退出码仍是 0，这里补回命令行同类错误的退出码，调用方按 returncode 判断的逻辑不用分两套。
        raise HerdrRuntimeError(
            f"hc {method} failed: {error.get('message') or 'unknown error'}",
            returncode=HC_NOT_FOUND_EXIT if kind == "not_found" else 1,
            kind=kind,
            stdout=res.stdout,
            stderr=res.stderr,
        )
    result = reply.get("result")
    return dict(result) if isinstance(result, Mapping) else {}


def get_terminal(
    target: str,
    *,
    binary: Optional[str] = None,
    timeout: int = 15,
    env: Optional[Mapping[str, str]] = None,
    tab_labels: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    raw = hc_json("get", "--json", target, binary=binary, timeout=timeout, env=env)
    return normalize_terminal(raw, tab_labels=tab_labels)


def list_terminals(
    *,
    labels: Optional[Mapping[str, str]] = None,
    all_states: bool = False,
    detailed: bool = True,
    binary: Optional[str] = None,
    timeout: int = 15,
    env: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    args: list[str] = ["ls", "--json"]
    if all_states:
        args.append("--all")
    for k, v in (labels or {}).items():
        args.extend(["--label", f"{k}={v}"])
    payload = hc_json(*args, binary=binary, timeout=timeout, env=env)
    if not isinstance(payload, Mapping) or "terminals" not in payload or not isinstance(payload.get("terminals"), list):
        raise HerdrRuntimeError("invalid hc ls --json payload: expected {'terminals': [...]}")
    raw_items = payload["terminals"]
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise HerdrRuntimeError("invalid hc ls --json payload: terminal entry must be an object")
        state = str(item.get("state") or "live").lower()
        if not all_states and state != "live":
            continue
        addr = str(item.get("address") or "")
        if detailed and addr:
            try:
                out.append(get_terminal(addr, binary=binary, timeout=timeout, env=env))
                continue
            except HerdrRuntimeError as exc:
                if is_not_found_error(exc):
                    continue
                raise
        out.append(normalize_terminal(item))
    return out


def list_agents(
    *,
    labels: Optional[Mapping[str, str]] = None,
    detailed: bool = True,
    binary: Optional[str] = None,
    timeout: int = 15,
    env: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    terms = list_terminals(labels=labels, all_states=False, detailed=detailed, binary=binary, timeout=timeout, env=env)
    return [t for t in terms if is_agent_terminal(t)]


def read_screen(
    target: str,
    *,
    lines: int = 60,
    visible_only: bool = False,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    line_count = 0 if visible_only else max(0, int(lines))
    data = hc_json("read", "--json", "--lines", str(line_count), target, binary=binary, timeout=timeout, env=env)
    return str(data.get("text") or "")


def send_text(
    target: str,
    text: str,
    *,
    force: bool = False,
    wait: bool = False,
    timeout: int = 60,
    if_status: Optional[str] = None,
    binary: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    args: list[str] = ["send", "--json"]
    if force:
        args.append("--force")
    if if_status:
        args.extend(["--if", if_status])
    if wait:
        args.extend(["--wait", "--timeout", str(timeout)])
    args.extend([target, text])
    proc_timeout = max(timeout + 15, 60) if wait else max(timeout, 30)
    return hc_json(*args, binary=binary, timeout=proc_timeout, env=env)


def send_keys(
    target: str,
    *keys: str,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    return hc_json("keys", "--json", target, *keys, binary=binary, timeout=timeout, env=env)


def set_labels(
    target: str,
    labels: Mapping[str, str],
    *,
    binary: Optional[str] = None,
    timeout: int = 15,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    pairs = [f"{k}={v}" for k, v in labels.items()]
    if not pairs:
        return get_terminal(target, binary=binary, timeout=timeout, env=env)
    raw = hc_json("label", "--json", target, *pairs, binary=binary, timeout=timeout, env=env)
    return normalize_terminal(raw)


def start_terminal(
    *,
    argv: Sequence[str],
    cwd: str,
    name: Optional[str] = None,
    labels: Optional[Mapping[str, str]] = None,
    parent: Optional[str] = None,
    no_parent: bool = False,
    keep: bool = False,
    no_notify: bool = True,
    outlive_parent: bool = True,
    terminal_env: Optional[Mapping[str, str]] = None,
    binary: Optional[str] = None,
    timeout: int = 30,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """后台启动一个终端。`terminal_env` 是给终端里的程序加的环境变量，`env` 是调用 hc 自身用的环境。

    `hc run` 命令行不把调用方的环境变量带进新终端，也没有传环境变量的参数，
    只有 `terminal.run` 接口的 env 能做到，所以这里不走命令行。
    """
    if not argv:
        raise HerdrRuntimeError("start_terminal requires non-empty argv")
    params: dict[str, Any] = {
        "argv": [resolve_executable(str(argv[0]), env=env), *(str(a) for a in argv[1:])],
        # 接口缺省目录是 hc 核心进程的目录，命令行缺省是调用方当前目录，这里保持后者。
        "cwd": cwd or os.getcwd(),
        "keep": keep,
        "no_notify": no_notify,
        "outlive_parent": outlive_parent,
    }
    if name:
        params["name"] = name
    if no_parent:
        params["no_parent"] = True
    else:
        if parent:
            params["parent"] = parent
        caller = current_terminal_id(env)
        if caller:
            params["caller"] = caller
    clean_labels = {str(k): str(v) for k, v in (labels or {}).items() if v is not None and str(v) != ""}
    if clean_labels:
        params["labels"] = clean_labels
    if terminal_env:
        params["env"] = {str(k): str(v) for k, v in terminal_env.items()}
    return normalize_terminal(hc_rpc("terminal.run", params, binary=binary, timeout=timeout, env=env))


def wait_until_ready(
    target: str,
    *,
    timeout_s: float = 90.0,
    kind: str = "",
    poll_s: float = 0.5,
    blocked_grace_s: float = 15.0,
    binary: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """等待新启动的交互式 Agent 达到可接收输入状态（idle/done）。"""
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_s))
    grace = max(0.0, float(blocked_grace_s))
    norm_kind = normalize_kind(kind)
    last_info: dict[str, Any] = {}
    blocked_since: Optional[float] = None
    while True:
        info = get_terminal(target, binary=binary, timeout=15, env=env)
        last_info = info
        if info.get("state") == "finished":
            snippet = ""
            try:
                snippet = read_screen(target, lines=30, visible_only=True, binary=binary, timeout=10, env=env).strip()
            except HerdrRuntimeError:
                pass
            raise HerdrRuntimeError(
                f"terminal {target} exited before becoming ready (code={info.get('exit_code')}): {snippet[-300:]}"
            )
        st = info.get("agent_status")
        if st in ("idle", "done"):
            return info
        now = time.monotonic()
        if st == "blocked":
            # 启动期短暂 blocked（如 agy 自动刷新过期 OAuth 令牌时的 Signing in...）允许在宽限内自行恢复
            if blocked_since is None:
                blocked_since = now
            if (now - blocked_since) >= grace or now >= deadline:
                snippet = ""
                try:
                    snippet = read_screen(target, lines=30, visible_only=True, binary=binary, timeout=10, env=env).strip()
                except HerdrRuntimeError:
                    pass
                raise HerdrRuntimeError(f"terminal {target} blocked during startup: {snippet[-300:]}")
        else:
            blocked_since = None
        # 少数不发 OSC 7501 的工具（如 claude）在短暂静默后通过屏幕提示符兜底确认就绪
        if norm_kind == "claude" and not info.get("reported") and (now - started) >= 6.0:
            try:
                scr = read_screen(target, lines=20, visible_only=True, binary=binary, timeout=10, env=env)
                if any(tok in scr for tok in ("❯", "> ", "Claude Code")):
                    return info
            except HerdrRuntimeError:
                pass
        if now >= deadline:
            raise HerdrRuntimeError(
                f"terminal {target} did not become ready within {timeout_s:.0f}s (status={last_info.get('agent_status')})"
            )
        time.sleep(poll_s)


def close_terminal(
    target: str,
    *,
    remove: bool = True,
    wait_s: float = 5.0,
    binary: Optional[str] = None,
    timeout: int = 20,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """结束终端并清理 finished 记录；终端已不存在视为成功。"""
    try:
        hc_json("kill", "--json", target, binary=binary, timeout=timeout, env=env)
    except HerdrRuntimeError as exc:
        if not is_not_found_error(exc) and "already finished" not in str(exc).lower():
            raise
    if not remove:
        return
    deadline = time.monotonic() + max(0.5, wait_s)
    while time.monotonic() < deadline:
        try:
            hc_json("rm", "--json", target, binary=binary, timeout=timeout, env=env)
            return
        except HerdrRuntimeError as exc:
            if is_not_found_error(exc):
                return
            if "still live" in str(exc).lower() or "running" in str(exc).lower():
                time.sleep(0.2)
                continue
            return


# ---------- herdr-app 桌面窗口编排（best-effort，无窗口时不阻塞后台） ----------


def app_ls(
    *,
    binary: Optional[str] = None,
    timeout: int = 3,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[dict[str, Any]]:
    if not _app_ipc_allowed(env):
        return None
    run_env = dict(os.environ) if env is None else dict(env)
    try:
        res = subprocess.run(
            [binary or herdr_app_bin(env), "ls"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not (res.stdout or "").strip():
        return None
    try:
        parsed = json.loads(res.stdout)
        return dict(parsed) if isinstance(parsed, Mapping) else None
    except ValueError:
        return None


def app_do(
    command: str,
    args: Mapping[str, Any],
    *,
    binary: Optional[str] = None,
    timeout: int = 3,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[bool, str]:
    if not _app_ipc_allowed(env):
        return False, "skipped for isolated session"
    run_env = dict(os.environ) if env is None else dict(env)
    payload = json.dumps(dict(args), ensure_ascii=False)
    try:
        res = subprocess.run(
            [binary or herdr_app_bin(env), "do", command, payload],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if res.returncode != 0:
        return False, (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    return True, (res.stdout or "").strip()


def app_tab_labels(
    *,
    binary: Optional[str] = None,
    timeout: int = 10,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """从 Herdr.app 读取 tab_id -> tab_name 映射；窗口未打开时返回空字典。"""
    data = app_ls(binary=binary, timeout=timeout, env=env)
    if not data:
        return {}
    out: dict[str, str] = {}
    for space in data.get("spaces") or []:
        if not isinstance(space, Mapping):
            continue
        for tab in space.get("tabs") or []:
            if not isinstance(tab, Mapping):
                continue
            tid = str(tab.get("id") or "")
            name = str(tab.get("name") or "")
            if tid and name:
                out[tid] = name
    return out


def find_space_for_scheduler(
    repo: str,
    *,
    caller_term: Optional[Mapping[str, Any]] = None,
    binary: Optional[str] = None,
    app_binary: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """选择新调度者所在的 Herdr.app Space ID（优先调用者所在 Space，其次匹配仓库/当前激活 Space）。"""
    if caller_term is None:
        caller_id = current_terminal_id(env)
        if caller_id:
            try:
                caller_term = get_terminal(caller_id, binary=binary, env=env)
            except HerdrRuntimeError:
                caller_term = None
    if isinstance(caller_term, Mapping):
        caller_space = str(
            (caller_term.get("labels") or {}).get("herdr.space")
            or caller_term.get("space_id")
            or ""
        ).strip()
        if caller_space:
            return caller_space

    app_data = app_ls(binary=app_binary, env=env)
    if app_data:
        spaces = [s for s in (app_data.get("spaces") or []) if isinstance(s, Mapping) and s.get("id")]
        real_repo = os.path.realpath(repo) if repo else ""
        for sp in spaces:
            if real_repo and sp.get("folder") and os.path.realpath(str(sp["folder"])) == real_repo:
                return str(sp["id"])
        for sp in spaces:
            if str(sp.get("name") or "").lower() in ("team-up", "hwf"):
                return str(sp["id"])
        for sp in spaces:
            if sp.get("active"):
                return str(sp["id"])
        if spaces:
            return str(spaces[0]["id"])
    return DEFAULT_SPACE_ID


def new_tab_id() -> str:
    return f"tb-hwf-{uuid.uuid4().hex[:12]}"


def rename_tab(
    tab_id: str,
    label: str,
    *,
    terminal_id: str = "",
    issue_tag: str = "",
    binary: Optional[str] = None,
    app_binary: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """同步更新终端 hwf.tab_label 标签（无窗口也生效）并尽力重命名 Herdr.app 标签页。"""
    if terminal_id:
        updates = {"hwf.tab_label": label}
        if issue_tag:
            updates["hwf.issue"] = issue_tag.lstrip("#")
        set_labels(terminal_id, updates, binary=binary, env=env)
    if tab_id:
        app_do("tab.rename", {"id": tab_id, "name": label}, binary=app_binary, env=env)


# ---------- 各执行体会话文件反查（供 member-settle / role-ledger / reset-session） ----------


def encode_project_dir(cwd: str) -> str:
    """将绝对路径编码为 Claude / Droid 使用的会话目录名（如 /Users/a/b -> -Users-a-b）。"""
    clean = os.path.realpath(cwd) if cwd else ""
    return re.sub(r"[^A-Za-z0-9]", "-", clean)


def _lsof_open_files(pids: Sequence[int]) -> list[str]:
    clean_pids = [str(p) for p in pids if isinstance(p, int) and p > 0]
    if not clean_pids:
        return []
    try:
        res = subprocess.run(
            ["lsof", "-Fn", "-p", ",".join(clean_pids)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [line[1:] for line in res.stdout.splitlines() if line.startswith("n/")]


def _parse_iso_ts(raw: object) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _norm_cwds(info: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for raw in (info.get("foreground_cwd"), info.get("cwd")):
        if not raw:
            continue
        s = str(raw).strip()
        if s:
            out.add(s)
            try:
                out.add(os.path.realpath(s))
            except OSError:
                pass
    return out


def _created_sec(info: Mapping[str, Any]) -> Optional[float]:
    val = info.get("created_ms")
    if isinstance(val, (int, float)) and val > 0:
        return float(val) / 1000.0
    return None


def _pids_of(info: Mapping[str, Any]) -> list[int]:
    pids: list[int] = []
    for raw in (info.get("pid"), (info.get("foreground") or {}).get("pid") if isinstance(info.get("foreground"), Mapping) else None):
        if isinstance(raw, int) and raw > 0 and raw not in pids:
            pids.append(raw)
    return pids


def _file_mtime(path: str) -> float:
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return 0.0
    wal = f"{path}-wal"
    if os.path.isfile(wal):
        try:
            mt = max(mt, os.path.getmtime(wal))
        except OSError:
            pass
    return mt


def _encode_omp_dir(cwd: str) -> list[str]:
    clean = os.path.realpath(cwd) if cwd else ""
    if not clean:
        return []
    home = os.path.realpath(os.path.expanduser("~"))
    variants: list[str] = []
    if clean == home:
        variants.append("-")
    elif clean.startswith(home + os.sep):
        rel = clean[len(home) + 1:]
        variants.append("-" + rel.replace(os.sep, "-"))
    variants.append(clean.replace(os.sep, "-"))
    return list(dict.fromkeys(variants))


def candidate_session_files(
    info: Mapping[str, Any],
    *,
    agy_dir: Optional[str] = None,
    codex_dir: Optional[str] = None,
    factory_dir: Optional[str] = None,
    claude_dir: Optional[str] = None,
    omp_dir: Optional[str] = None,
    use_lsof: bool = True,
    ignore_label: bool = False,
) -> list[tuple[str, str]]:
    """按终端元数据（hwf.session 标签 / lsof 句柄 / created_ms + cwd）反查候选 (session_id, file_path)。"""
    kind = normalize_kind(info.get("agent") or (info.get("labels") or {}).get("hwf.kind") or "")
    cwds = _norm_cwds(info)
    created_s = _created_sec(info)
    floor_ts = (created_s - 15.0) if created_s is not None else 0.0
    seen_paths: set[str] = set()
    results: list[tuple[str, str]] = []

    def add(sid: str, path: str) -> None:
        if sid and path and path not in seen_paths and os.path.isfile(path):
            seen_paths.add(path)
            results.append((sid, path))

    agy_root = agy_dir or os.environ.get("AGY_CONFIG_DIR") or os.path.expanduser("~/.gemini/antigravity-cli")
    codex_root = codex_dir or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    factory_root = factory_dir or os.path.expanduser("~/.factory")
    claude_root = claude_dir or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    omp_root = omp_dir or os.environ.get("OMP_AGENT_DIR") or os.path.expanduser("~/.omp/agent")

    # 1. 已有显式 hwf.session / agent_session 时优先（reset-session 轮询换新时通过 ignore_label=True 跳过旧标签）
    labels = info.get("labels") if isinstance(info.get("labels"), Mapping) else {}
    existing_sid = (
        ""
        if ignore_label
        else str(
            labels.get("hwf.session")
            or ((info.get("agent_session") or {}).get("value") if isinstance(info.get("agent_session"), Mapping) else "")
            or ""
        ).strip()
    )
    if existing_sid:
        if os.path.isfile(existing_sid):
            add(existing_sid, existing_sid)
        elif kind == "agy":
            add(existing_sid, os.path.join(agy_root, "conversations", f"{existing_sid}.db"))
        elif kind == "codex":
            matches = glob.glob(os.path.join(codex_root, "sessions", "**", f"rollout-*-{glob.escape(existing_sid)}.jsonl"), recursive=True)
            if matches:
                add(existing_sid, max(matches, key=_file_mtime))
        elif kind == "droid":
            matches = glob.glob(os.path.join(factory_root, "sessions", "*", f"{glob.escape(existing_sid)}.jsonl"))
            if matches:
                add(existing_sid, max(matches, key=_file_mtime))
        elif kind == "claude":
            matches = glob.glob(os.path.join(claude_root, "projects", "*", f"{glob.escape(existing_sid)}.jsonl"))
            if matches:
                add(existing_sid, max(matches, key=_file_mtime))
        elif kind == "omp":
            matches = glob.glob(os.path.join(omp_root, "sessions", "*", f"*{glob.escape(existing_sid)}*.jsonl"))
            if matches:
                add(existing_sid, max(matches, key=_file_mtime))

    # 2. lsof 直接命中进程当前打开的会话文件（agy SQLite 最精准）
    if use_lsof:
        pids = _pids_of(info)
        if pids:
            for path in _lsof_open_files(pids):
                if kind == "agy" and path.startswith(os.path.join(agy_root, "conversations") + os.sep) and path.endswith(".db"):
                    add(Path(path).stem, path)
                elif kind == "codex" and path.startswith(os.path.join(codex_root, "sessions") + os.sep) and path.endswith(".jsonl"):
                    m = re.search(r"rollout-[0-9T-]+-([0-9a-f-]{36})\.jsonl$", os.path.basename(path))
                    add(m.group(1) if m else Path(path).stem, path)
                elif kind == "droid" and path.startswith(os.path.join(factory_root, "sessions") + os.sep) and path.endswith(".jsonl"):
                    add(Path(path).stem, path)
                elif kind == "claude" and path.startswith(os.path.join(claude_root, "projects") + os.sep) and path.endswith(".jsonl"):
                    add(Path(path).stem, path)
                elif kind == "omp" and path.startswith(os.path.join(omp_root, "sessions") + os.sep) and path.endswith(".jsonl"):
                    add(path, path)

    # 3. 按工具目录 + cwd + created_ms 反查
    if kind == "codex":
        pattern = os.path.join(codex_root, "sessions", "**", "rollout-*.jsonl")
        files = sorted(glob.glob(pattern, recursive=True), key=_file_mtime, reverse=True)
        for path in files[:40]:
            if floor_ts and _file_mtime(path) < floor_ts:
                break
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    first = fh.readline().strip()
                obj = json.loads(first) if first else {}
            except (OSError, ValueError):
                continue
            payload = obj.get("payload") if isinstance(obj, Mapping) else None
            if not isinstance(payload, Mapping):
                continue
            pcwd = str(payload.get("cwd") or "")
            if cwds and pcwd:
                real_pcwd = os.path.realpath(pcwd)
                if pcwd not in cwds and real_pcwd not in cwds:
                    continue
            pts = _parse_iso_ts(payload.get("timestamp")) or _parse_iso_ts(obj.get("timestamp"))
            if floor_ts and pts is not None and pts < floor_ts:
                continue
            sid = str(payload.get("id") or payload.get("session_id") or "").strip()
            if not sid:
                m = re.search(r"rollout-[0-9T-]+-([0-9a-f-]{36})\.jsonl$", os.path.basename(path))
                sid = m.group(1) if m else Path(path).stem
            add(sid, path)
            if len(results) >= 5:
                break

    elif kind == "droid":
        enc_dirs = {encode_project_dir(c) for c in cwds} if cwds else set()
        search_dirs = [os.path.join(factory_root, "sessions", d) for d in enc_dirs if os.path.isdir(os.path.join(factory_root, "sessions", d))]
        if not search_dirs:
            search_dirs = glob.glob(os.path.join(factory_root, "sessions", "*"))
        files: list[str] = []
        for sdir in search_dirs:
            files.extend(glob.glob(os.path.join(sdir, "*.jsonl")))
        files.sort(key=_file_mtime, reverse=True)
        for path in files[:25]:
            if floor_ts and _file_mtime(path) < floor_ts:
                break
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    first = fh.readline().strip()
                obj = json.loads(first) if first else {}
            except (OSError, ValueError):
                continue
            pcwd = str(obj.get("cwd") or "") if isinstance(obj, Mapping) else ""
            if cwds and pcwd and pcwd not in cwds and os.path.realpath(pcwd) not in cwds:
                continue
            sid = str((obj.get("id") if isinstance(obj, Mapping) else "") or Path(path).stem).strip()
            add(sid, path)
            if len(results) >= 5:
                break

    elif kind == "claude":
        enc_dirs = {encode_project_dir(c) for c in cwds} if cwds else set()
        files = []
        for d in enc_dirs:
            pdir = os.path.join(claude_root, "projects", d)
            if os.path.isdir(pdir):
                files.extend(glob.glob(os.path.join(pdir, "*.jsonl")))
        files.sort(key=_file_mtime, reverse=True)
        for path in files[:15]:
            if floor_ts and _file_mtime(path) < floor_ts:
                break
            add(Path(path).stem, path)
            if len(results) >= 5:
                break

    elif kind == "omp":
        enc_dirs: list[str] = []
        for c in cwds:
            enc_dirs.extend(_encode_omp_dir(c))
        files = []
        for d in dict.fromkeys(enc_dirs):
            pdir = os.path.join(omp_root, "sessions", d)
            if os.path.isdir(pdir):
                files.extend(p for p in glob.glob(os.path.join(pdir, "*.jsonl")) if not os.path.basename(p).startswith("."))
        files.sort(key=_file_mtime, reverse=True)
        for path in files[:15]:
            if floor_ts and _file_mtime(path) < floor_ts:
                break
            add(path, path)
            if len(results) >= 5:
                break

    elif kind == "agy":
        conv_dir = os.path.join(agy_root, "conversations")
        if os.path.isdir(conv_dir):
            # 1) last_conversations.json 精确映射
            cache_file = os.path.join(agy_root, "cache", "last_conversations.json")
            try:
                with open(cache_file, encoding="utf-8") as fh:
                    last_map = json.load(fh)
                if isinstance(last_map, Mapping):
                    for c in cwds:
                        cid = last_map.get(c)
                        if isinstance(cid, str) and cid:
                            add(cid, os.path.join(conv_dir, f"{cid}.db"))
            except (OSError, ValueError):
                pass
            # 2) 仅在已知终端启动时间或工作目录时，按 mtime 倒序补 recent .db（避免无元数据时误捞本机其他 agy 会话）
            if floor_ts > 0 or cwds:
                dbs = sorted(glob.glob(os.path.join(conv_dir, "*.db")), key=_file_mtime, reverse=True)
                for path in dbs[:10]:
                    if floor_ts and _file_mtime(path) < floor_ts:
                        break
                    add(Path(path).stem, path)
                    if len(results) >= 5:
                        break

    return results


def discover_session(
    info: Mapping[str, Any],
    *,
    agy_dir: Optional[str] = None,
    codex_dir: Optional[str] = None,
    factory_dir: Optional[str] = None,
    claude_dir: Optional[str] = None,
    omp_dir: Optional[str] = None,
    use_lsof: bool = True,
    ignore_label: bool = False,
) -> Optional[tuple[str, str]]:
    candidates = candidate_session_files(
        info,
        agy_dir=agy_dir,
        codex_dir=codex_dir,
        factory_dir=factory_dir,
        claude_dir=claude_dir,
        omp_dir=omp_dir,
        use_lsof=use_lsof,
        ignore_label=ignore_label,
    )
    return candidates[0] if candidates else None


def persist_session_label(
    target: str,
    session_id: str,
    *,
    binary: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    if not target or not session_id:
        return False
    try:
        set_labels(target, {"hwf.session": session_id}, binary=binary, env=env)
        return True
    except HerdrRuntimeError:
        return False
