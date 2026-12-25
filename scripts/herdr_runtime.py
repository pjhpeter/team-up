#!/usr/bin/env python3
"""Herdr Desktop (`herdr-core` / `hc` + `herdr-app`) 统一运行时底座。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import glob, json, os, re
from pathlib import Path
import shutil, subprocess, sys, time, uuid
from typing import Any, Mapping, Sequence

if (p := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, p)

from hwf_core.io import parse_iso_ts, read_json_dict
from hwf_core.proc import run_cmd

HC_SYNTAX_EXIT, HC_NOT_FOUND_EXIT, HC_BLOCKED_EXIT = 2, 3, 9
DEFAULT_SPACE_ID, LAYOUT_DOC_NAME = "sp-hwf-team", "herdr-app"
TEAM_TERMINAL_ENV: Mapping[str, str] = {"AGENTS_MEMORY_QUIET": "1"}
KNOWN_AGENT_KINDS = frozenset({"agy", "codex", "claude", "droid", "omp", "pi"})
SHELL_NAMES = frozenset({"sh", "zsh", "bash", "fish", "dash", "ksh", "nu", "pwsh", "powershell"})
_REAL_RUN = subprocess.run
_CODEX_SID_RE = re.compile(r"rollout-[0-9T-]+-([0-9a-f-]{36})\.jsonl$")
_KIND_ALIASES = {
    "antigravity": "agy", "antigravity-cli": "agy", "agy": "agy",
    "claude-code": "claude", "claude": "claude", "codex-cli": "codex", "codex": "codex",
    "droid": "droid", "omp": "omp", "pi": "pi",
}
_SESSION_SPECS = {
    "agy": ("AGY_CONFIG_DIR", "~/.gemini/antigravity-cli", "conversations", ".db", "{s}.db", False, 10),
    "codex": ("CODEX_HOME", "~/.codex", "sessions", ".jsonl", "**/rollout-*-{s}.jsonl", True, 40),
    "droid": ("", "~/.factory", "sessions", ".jsonl", "*/{s}.jsonl", False, 25),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude", "projects", ".jsonl", "*/{s}.jsonl", False, 15),
    "omp": ("OMP_AGENT_DIR", "~/.omp/agent", "sessions", ".jsonl", "*/*{s}*.jsonl", False, 15),
    "pi": ("PI_CODING_AGENT_DIR", "~/.pi/agent", "sessions", ".jsonl", "*/*{s}*.jsonl", False, 15),
}


class HerdrRuntimeError(RuntimeError):
    """hc 或 herdr-app 调用失败。"""

    def __init__(self, msg: str, *, returncode: int = 1, kind: str = "", stdout: str = "", stderr: str = "") -> None:
        super().__init__(msg)
        self.returncode, self.kind, self.stdout, self.stderr = returncode, kind, stdout, stderr


_env = lambda env: os.environ if env is None else env

def hc_bin(env: Any = None) -> str:
    return str(_env(env).get("HC_BIN") or "hc")

def herdr_app_bin(env: Any = None) -> str:
    return str(_env(env).get("HERDR_APP_BIN") or "herdr-app")

def current_terminal_id(env: Any = None) -> str:
    return str(_env(env).get("HC_TERMINAL_ID") or "").strip()

def new_tab_id() -> str:
    return f"tb-hwf-{uuid.uuid4().hex[:12]}"

def encode_project_dir(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd) if cwd else "")

def encode_pi_project_dir(cwd: str) -> str:
    # 对齐 pi-coding-agent getDefaultSessionDirPath：保留点号，仅替换路径分隔符与冒号
    cleaned = re.sub(r"[/\\:]", "-", (cwd or "").lstrip("/\\"))
    return f"--{cleaned}--"

def _pi_argv_session_dir(info: Mapping[str, Any]) -> str:
    argv = info.get("argv")
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes)):
        return ""
    for i, a in enumerate(argv):
        s = str(a)
        if s == "--session-dir" and i + 1 < len(argv):
            return os.path.expanduser(str(argv[i + 1]))
        if s.startswith("--session-dir="):
            return os.path.expanduser(s.split("=", 1)[1])
    return ""


def _jmap(raw: str) -> Mapping[str, Any] | None:
    if not (s := (raw or "").strip()).startswith("{"):
        return None
    try:
        return obj if isinstance(obj := json.loads(s), Mapping) else None
    except ValueError:
        return None


def _nvm_node_bin(home: Path) -> str | None:
    versions_dir = home / ".nvm/versions/node"
    if not versions_dir.is_dir():
        return None
    alias = home / ".nvm/alias/default"
    if alias.is_file():
        want = alias.read_text(encoding="utf-8", errors="ignore").strip().lstrip("v")
        if want:
            for cand in (versions_dir / f"v{want}/bin", versions_dir / want / "bin"):
                if (cand / "node").is_file() and os.access(cand / "node", os.X_OK):
                    return str(cand)
    bins = [
        d / "bin" for d in versions_dir.iterdir()
        if d.is_dir() and (d / "bin/node").is_file() and os.access(d / "bin/node", os.X_OK)
    ]
    if not bins:
        return None
    def _ver_key(p: Path) -> tuple[int, ...]:
        nums = [int(x) for x in re.findall(r"\d+", p.parent.name)]
        return tuple(nums) if nums else (0,)
    return str(max(bins, key=_ver_key))


def build_terminal_path(env: Any = None, *, home: Path | None = None) -> str:
    """补齐 Herdr 后台守护进程丢失的用户工具链路径（nvm/volta/homebrew/.local/bin），避免子成员找不到 node/pnpm。"""
    home_dir = Path.home() if home is None else Path(home)
    raw = str(_env(env).get("PATH") or "")
    parts = [p for p in raw.split(os.pathsep) if p]
    seen = set(parts)
    extra: list[str] = []
    if not shutil.which("node", path=raw):
        for cand in (
            _nvm_node_bin(home_dir),
            str(home_dir / ".volta/bin"),
            str(home_dir / ".fnm/current/bin"),
            str(home_dir / ".asdf/shims"),
            str(home_dir / ".mise/shims"),
        ):
            if cand and Path(cand).is_dir():
                extra.append(cand)
    for cand in (str(home_dir / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if Path(cand).is_dir():
            extra.append(cand)
    for item in extra:
        if item not in seen:
            parts.append(item)
            seen.add(item)
    return os.pathsep.join(parts)


def team_terminal_env(env: Any = None, *, home: Path | None = None) -> dict[str, str]:
    out = dict(TEAM_TERMINAL_ENV)
    if path := build_terminal_path(env, home=home):
        out["PATH"] = path
    return out


def resolve_executable(cmd: str, *, env: Any = None) -> str:
    raw = str(cmd or "").strip()
    if not raw or os.path.isabs(raw) or os.path.sep in raw:
        return raw
    if found := shutil.which(raw, path=_env(env).get("PATH")):
        return found
    dirs = (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
    return next((str(c) for d in dirs if (c := d / raw).is_file() and os.access(c, os.X_OK)), raw)


def normalize_kind(raw: object) -> str:
    if not (text := str(raw or "").strip()):
        return ""
    base = os.path.basename(text).lower()
    return _KIND_ALIASES.get(base) or next((c for p, c in _KIND_ALIASES.items() if base.startswith(f"{p}-")), base)


def extract_status(raw: Mapping[str, Any]) -> str:
    if str(raw.get("state") or "live").lower() == "finished":
        return "finished"
    st = raw.get("status")
    val = st.get("state") if isinstance(st, Mapping) else (st or raw.get("agent_status"))
    return str(val).strip().lower() if isinstance(val, str) and val.strip() else "unknown"


def extract_read_text(raw: str) -> str:
    if (d := _jmap(raw)) is not None:
        res = d.get("result")
        val = d.get("text") if isinstance(d.get("text"), str) else (
            (res.get("text") or res.get("content")) if isinstance(res, Mapping) else None
        )
        if isinstance(val, str):
            return val
    return raw or ""


def parse_hc_error(stdout: str, stderr: str) -> tuple[str, str]:
    for cand in (stderr, stdout):
        if (d := _jmap(cand)) is not None and isinstance(err := d.get("error"), Mapping):
            k, m, h = (str(err.get(x) or "").strip() for x in ("kind", "message", "hint"))
            return k, (f"{m} ({h})" if h else m) or (cand or "").strip()
    return "", (stderr or "").strip() or (stdout or "").strip()


def is_not_found_error(error: object) -> bool:
    if isinstance(error, HerdrRuntimeError) and (error.returncode == HC_NOT_FOUND_EXIT or error.kind == "not_found"):
        return True
    txt = str(error or "").lower()
    return any(tok in txt for tok in ("not_found", "no terminal", "agent_not_found", "pane_not_found"))


def is_agent_terminal(term: Mapping[str, Any]) -> bool:
    if str(term.get("state") or "live").lower() == "finished":
        return False
    lbl = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
    return bool(
        lbl.get("hwf.role") or lbl.get("hwf.kind") or str(term.get("name") or "").strip() or term.get("reported")
        or term.get("status") is not None or normalize_kind(term.get("agent") or "") in KNOWN_AGENT_KINDS
    )


def normalize_terminal(raw: Mapping[str, Any], *, tab_labels: Any = None) -> dict[str, Any]:
    g = raw.get
    lraw, araw, st_obj = g("labels"), g("argv"), g("status")
    lbl = {str(k): str(v) for k, v in lraw.items() if v is not None} if isinstance(lraw, Mapping) else {}
    fg = dict(raw["foreground"]) if isinstance(g("foreground"), Mapping) else {}
    argv = [str(a) for a in araw] if isinstance(araw, Sequence) and not isinstance(araw, (str, bytes)) else []
    cands = (argv[0] if argv else None, g("agent"), fg.get("name"))
    app = lbl.get("hwf.kind") or (st_obj.get("app") if isinstance(st_obj, Mapping) else None)
    kind = (
        normalize_kind(app) if app
        else next((k for c in cands if c and (k := normalize_kind(c)) and k not in SHELL_NAMES), "")
        or normalize_kind(g("agent") or fg.get("name") or "")
    )
    addr = str(g("address") or g("pane_id") or "")
    state, st = str(g("state") or "live").lower(), extract_status(raw)
    sp = str(lbl.get("herdr.space") or g("space_id") or g("workspace_id") or "")
    tid = str(lbl.get("herdr.tab") or g("tab_id") or "")
    fg_cwd = str(fg.get("cwd") or g("foreground_cwd") or g("cwd") or "")
    title = str(lbl.get("hwf.title") or g("label") or g("title") or "")
    sess = str(lbl.get("hwf.session") or "").strip()
    sk = "path" if (os.path.sep in sess or sess.endswith((".jsonl", ".db"))) else "id"
    asess = {"agent": kind, "kind": sk, "value": sess} if sess else (
        dict(raw["agent_session"]) if isinstance(g("agent_session"), Mapping) else None
    )
    tlbl = lbl.get("hwf.tab_label") or (tab_labels.get(tid, "") if tab_labels and tid else "") or g("tab_label")
    return {
        "address": addr, "pane_id": addr, "name": str(raw["name"]) if g("name") else None,
        "state": state, "status": st_obj, "cwd": str(g("cwd") or fg_cwd), "foreground_cwd": fg_cwd,
        "foreground": fg, "argv": argv, "pid": g("pid"), "created_ms": g("created_ms"), "parent": g("parent"),
        "labels": lbl, "reported": bool(g("reported")), "keep": bool(g("keep")), "turn": g("turn"),
        "title": title, "label": title, "where": str(g("where") or ""), "tab_id": tid,
        "workspace_id": sp, "space_id": sp, "agent": kind, "agent_status": st,
        "interactive_ready": state == "live" and st in ("idle", "done", "working", "blocked"),
        "tab_label": str(tlbl or ""), "agent_session": asess,
    }


def parse_hc_list_payload(raw_json: str) -> list[dict[str, Any]]:
    items = (json.loads(raw_json) if (raw_json or "").strip() else {}).get("terminals")
    return [normalize_terminal(i) for i in items if isinstance(i, Mapping)] if isinstance(items, list) else []

def parse_hc_get_payload(raw_json: str, *, tab_labels: Any = None) -> dict[str, Any]:
    data = json.loads(raw_json) if (raw_json or "").strip() else {}
    return normalize_terminal(data, tab_labels=tab_labels) if isinstance(data, Mapping) else {}

def _run(cmd: Sequence[str], *, timeout: int = 30, env: Any = None, input_text: Any = None, runner: Any = None):
    return run_cmd(
        cmd, env=dict(_env(env)), timeout=timeout, input_text=input_text,
        runner=(subprocess.run if runner is None else runner),
    )

def run_hc(*args: str, binary: Any = None, env: Any = None, **kw: Any):
    return _run([binary or hc_bin(env), *args], env=env, **kw)


def hc_json(*args: str, **kw: Any) -> dict[str, Any]:
    res, sub = run_hc(*args, **kw), " ".join(args[:2])
    if res.returncode != 0:
        kind, msg = parse_hc_error(res.stdout, res.stderr)
        raise HerdrRuntimeError(
            f"hc {sub} failed (exit {res.returncode}): {msg or 'unknown error'}",
            returncode=res.returncode, kind=kind, stdout=res.stdout, stderr=res.stderr,
        )
    if not (out := (res.stdout or "").strip()):
        return {}
    try:
        parsed = json.loads(out)
    except ValueError as exc:
        raise HerdrRuntimeError(f"hc {sub} invalid JSON: {out[:200]}", returncode=res.returncode) from exc
    return dict(parsed) if isinstance(parsed, Mapping) else {"data": parsed}


def hc_rpc(method: str, params: Any, *, binary: Any = None, env: Any = None, **kw: Any) -> dict[str, Any]:
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)}, ensure_ascii=False)
    res = _run([binary or hc_bin(env), "connect"], env=env, input_text=req + "\n", **kw)
    reply = next((p for ln in (res.stdout or "").splitlines() if (p := _jmap(ln)) and p.get("id") == 1), None)
    if reply is None:
        detail = (res.stderr or res.stdout or "").strip()[:200] or "empty output"
        raise HerdrRuntimeError(
            f"hc {method} no reply (exit {res.returncode}): {detail}", returncode=res.returncode or 1,
        )
    if isinstance(err := reply.get("error"), Mapping):
        kind = str(err["data"].get("kind") or "") if isinstance(err.get("data"), Mapping) else ""
        raise HerdrRuntimeError(
            f"hc {method} failed: {err.get('message') or 'unknown error'}",
            returncode=HC_NOT_FOUND_EXIT if kind == "not_found" else 1,
            kind=kind, stdout=res.stdout, stderr=res.stderr,
        )
    return dict(reply["result"]) if isinstance(reply.get("result"), Mapping) else {}


def get_terminal(target: str, *, tab_labels: Any = None, timeout: int = 15, **kw: Any) -> dict[str, Any]:
    return normalize_terminal(hc_json("get", "--json", target, timeout=timeout, **kw), tab_labels=tab_labels)

_ORIG_GET_TERMINAL = get_terminal

def list_terminals(
    *, labels: Any = None, all_states: bool = False, detailed: bool = True, timeout: int = 15, **kw: Any,
) -> list[dict[str, Any]]:
    largs = [x for k, v in (labels or {}).items() for x in ("--label", f"{k}={v}")]
    args = ["ls", "--json", *(["--all"] if all_states else []), *largs]
    raw_items = hc_json(*args, timeout=timeout, **kw).get("terminals")
    if not isinstance(raw_items, list) or any(not isinstance(i, Mapping) for i in raw_items):
        raise HerdrRuntimeError("invalid hc ls --json payload")
    live = [i for i in raw_items if all_states or str(i.get("state") or "live").lower() == "live"]
    if not detailed:
        return [normalize_terminal(i) for i in live]

    def _fetch(item: Mapping[str, Any]) -> dict[str, Any] | None:
        if not (addr := str(item.get("address") or "")):
            return normalize_terminal(item)
        try:
            return get_terminal(addr, timeout=timeout, **kw)
        except HerdrRuntimeError as exc:
            if is_not_found_error(exc):
                return None
            raise

    can_par = kw.get("runner") is None and subprocess.run is _REAL_RUN and get_terminal is _ORIG_GET_TERMINAL
    if can_par and len(live) >= 2:
        with ThreadPoolExecutor(max_workers=min(8, len(live))) as pool:
            return [t for t in pool.map(_fetch, live) if t is not None]
    return [t for i in live if (t := _fetch(i)) is not None]

def list_agents(**kw: Any) -> list[dict[str, Any]]:
    return [t for t in list_terminals(**kw) if is_agent_terminal(t)]

def read_screen(target: str, *, lines: int = 60, visible_only: bool = False, **kw: Any) -> str:
    cnt = "0" if visible_only else str(max(0, int(lines)))
    return str(hc_json("read", "--json", "--lines", cnt, target, **kw).get("text") or "")


def send_text(
    target: str, text: str, *, force: bool = False, wait: bool = False,
    timeout: int = 60, if_status: Any = None, **kw: Any,
) -> dict[str, Any]:
    args = [
        "send", "--json", *(["--force"] if force else []), *(["--if", if_status] if if_status else []),
        *(["--wait", "--timeout", str(timeout)] if wait else []), target, text,
    ]
    return hc_json(*args, timeout=(max(timeout + 15, 60) if wait else max(timeout, 30)), **kw)


def set_labels(target: str, labels: Mapping[str, str], *, timeout: int = 15, **kw: Any) -> dict[str, Any]:
    if not (pairs := [f"{k}={v}" for k, v in labels.items()]):
        return get_terminal(target, timeout=timeout, **kw)
    return normalize_terminal(hc_json("label", "--json", target, *pairs, timeout=timeout, **kw))


def start_terminal(
    *, argv: Sequence[str], cwd: str, name: Any = None, labels: Any = None, parent: Any = None,
    no_parent: bool = False, keep: bool = False, no_notify: bool = True, outlive_parent: bool = True,
    terminal_env: Any = None, env: Any = None, **kw: Any,
) -> dict[str, Any]:
    if not argv:
        raise HerdrRuntimeError("start_terminal requires non-empty argv")
    clean = {str(k): str(v) for k, v in (labels or {}).items() if v is not None and str(v) != ""}
    parent_p = {"no_parent": True} if no_parent else {
        **({"parent": parent} if parent else {}), **({"caller": cid} if (cid := current_terminal_id(env)) else {}),
    }
    params = {
        "argv": [resolve_executable(str(argv[0]), env=env), *(str(a) for a in argv[1:])],
        "cwd": cwd or os.getcwd(), "keep": keep, "no_notify": no_notify, "outlive_parent": outlive_parent,
        **({"name": name} if name else {}), **parent_p, **({"labels": clean} if clean else {}),
        **({"env": {str(k): str(v) for k, v in terminal_env.items()}} if terminal_env else {}),
    }
    return normalize_terminal(hc_rpc("terminal.run", params, env=env, **{k: v for k, v in kw.items() if v is not None}))


def wait_until_ready(
    target: str, *, timeout_s: float = 90.0, kind: str = "", poll_s: float = 0.5,
    blocked_grace_s: float = 15.0, binary: Any = None, env: Any = None,
) -> dict[str, Any]:
    started = time.monotonic()
    deadline, grace = started + max(1.0, float(timeout_s)), max(0.0, float(blocked_grace_s))
    norm_kind, blocked_since = normalize_kind(kind), None

    def tail(n: int = 30) -> str:
        try:
            return read_screen(target, lines=n, visible_only=True, binary=binary, timeout=10, env=env).strip()[-300:]
        except HerdrRuntimeError:
            return ""

    while True:
        info = get_terminal(target, binary=binary, timeout=15, env=env)
        if info.get("state") == "finished":
            raise HerdrRuntimeError(f"terminal {target} exited (code={info.get('exit_code')}): {tail()}")
        if (st := info.get("agent_status")) in ("idle", "done"):
            return info
        now = time.monotonic()
        blocked_since = (now if blocked_since is None else blocked_since) if st == "blocked" else None
        if blocked_since is not None and ((now - blocked_since) >= grace or now >= deadline):
            raise HerdrRuntimeError(f"terminal {target} blocked during startup: {tail()}")
        if norm_kind == "claude" and not info.get("reported") and (now - started) >= 6.0:
            if any(tok in tail(20) for tok in ("❯", "> ", "Claude Code")):
                return info
        if now >= deadline:
            raise HerdrRuntimeError(f"terminal {target} timeout after {timeout_s:.0f}s (status={st})")
        time.sleep(poll_s)

def close_terminal(target: str, *, remove: bool = True, wait_s: float = 5.0, timeout: int = 20, **kw: Any) -> None:
    try:
        hc_json("kill", "--json", target, timeout=timeout, **kw)
    except HerdrRuntimeError as exc:
        if not is_not_found_error(exc) and "already finished" not in str(exc).lower():
            raise
    deadline = time.monotonic() + max(0.5, wait_s) if remove else 0.0
    while remove and time.monotonic() < deadline:
        try:
            hc_json("rm", "--json", target, timeout=timeout, **kw)
            return
        except HerdrRuntimeError as exc:
            if is_not_found_error(exc) or not any(k in str(exc).lower() for k in ("still live", "running")):
                return
            time.sleep(0.2)

def _desktop_ipc_disabled(env: Any = None) -> bool:
    src = _env(env)
    dis = str(src.get("HERDR_APP_DISABLE") or "").strip().lower() in ("1", "true", "yes")
    return dis or str(src.get("HC_SESSION") or "").strip() not in ("", "default")

def _app_run(sub_args: Sequence[str], *, binary: Any = None, timeout: int = 3, env: Any = None, **kw: Any):
    if _desktop_ipc_disabled(env):
        return None, "skipped for isolated session"
    try:
        return _run([binary or herdr_app_bin(env), *sub_args], timeout=timeout, env=env, **kw), ""
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)

def _space_display_name(space: Mapping[str, Any]) -> str:
    if name := str(space.get("name") or "").strip():
        return name
    return os.path.basename(str(space.get("folder") or "").rstrip("/\\"))

def _layout_node_terminals(node: Any) -> list[str]:
    if not isinstance(node, Mapping):
        return []
    out: list[str] = []
    content = node.get("content")
    if isinstance(content, Mapping) and content.get("terminal"):
        out.append(str(content["terminal"]))
    for child in node.get("children") or ():
        out.extend(_layout_node_terminals(child))
    return out

def layout_doc_get(*, binary: Any = None, timeout: int = 5, env: Any = None, **kw: Any) -> dict[str, Any] | None:
    """直读 herdr-core 共享布局文档 `herdr-app`，兼容仅使用 Alma、未装 Herdr Desktop 的环境。"""
    try:
        res = hc_rpc("doc.get", {"name": LAYOUT_DOC_NAME}, binary=binary, timeout=timeout, env=env, **kw)
    except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
        return None
    val = res.get("value")
    return dict(val) if isinstance(val, Mapping) and isinstance(val.get("spaces"), list) else None

def upsert_layout_tab(
    tab_id: str, label: str, *, terminal_id: str = "", space_id: str = "", cwd: str = "",
    prune_stale_hwf: bool = True, binary: Any = None, timeout: int = 5, env: Any = None, **kw: Any,
) -> str:
    """在 herdr-core 布局文档 `herdr-app` 中创建或重命名标签页（带 version 冲突重试），返回所属 space 展示名。"""
    tid, term_id, sp_id, term_cwd = tab_id.strip(), terminal_id.strip(), space_id.strip(), cwd.strip()
    if not tid:
        return ""
    resolved_info = False
    known_addrs: set[str] | None = None

    def _resolve_missing(*, need_cwd: bool = False) -> None:
        nonlocal term_id, sp_id, term_cwd, resolved_info
        if resolved_info or (term_id and sp_id and (not need_cwd or term_cwd)):
            return
        resolved_info = True
        info: Mapping[str, Any] | None = None
        try:
            if term_id:
                info = get_terminal(term_id, binary=binary, timeout=timeout, env=env, **kw)
            else:
                matched = list_terminals(
                    labels={"herdr.tab": tid}, detailed=True, binary=binary, timeout=timeout, env=env, **kw,
                )
                info = matched[0] if matched else None
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            info = None
        if isinstance(info, Mapping):
            term_id = term_id or str(info.get("address") or "").strip()
            sp_id = sp_id or str(info.get("space_id") or "").strip()
            term_cwd = term_cwd or str(info.get("cwd") or "").strip()

    def _load_known_addrs() -> set[str]:
        nonlocal known_addrs
        if known_addrs is not None:
            return known_addrs
        known_addrs = set()
        try:
            items = list_terminals(all_states=True, detailed=False, binary=binary, timeout=timeout, env=env, **kw)
            addrs = {str(t.get("address") or "").strip() for t in items if t.get("address")}
            if addrs and (not term_id or term_id in addrs):
                known_addrs = addrs
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            pass
        return known_addrs

    for attempt in range(5):
        res = hc_rpc("doc.get", {"name": LAYOUT_DOC_NAME}, binary=binary, timeout=timeout, env=env, **kw)
        version = int(res.get("version") or 0)
        raw_val = res.get("value")
        doc: dict[str, Any] = dict(raw_val) if isinstance(raw_val, Mapping) else {}
        spaces: list[dict[str, Any]] = [
            {**s, "tabs": [dict(t) for t in (s.get("tabs") or ()) if isinstance(t, Mapping)]}
            for s in (doc.get("spaces") or ()) if isinstance(s, Mapping)
        ]
        doc["spaces"] = spaces

        changed, found_space_name = False, ""
        matched_tab: dict[str, Any] | None = None
        for sp in spaces:
            for tab in sp["tabs"]:
                if str(tab.get("id") or "") == tid:
                    matched_tab, found_space_name = tab, _space_display_name(sp)
                    break
            if matched_tab is not None:
                break

        if matched_tab is None:
            _resolve_missing()
            if term_id:
                for sp in spaces:
                    for tab in sp["tabs"]:
                        if term_id in _layout_node_terminals(tab.get("root")):
                            matched_tab, found_space_name = tab, _space_display_name(sp)
                            break
                    if matched_tab is not None:
                        break

        if matched_tab is not None:
            if str(matched_tab.get("name") or "") != label:
                matched_tab["name"] = label
                changed = True
        else:
            if not (term_id and sp_id):
                return ""
            target_sp = next((sp for sp in spaces if str(sp.get("id") or "") == sp_id), None)
            if target_sp is None:
                _resolve_missing(need_cwd=True)
                target_sp = {"id": sp_id, "folder": term_cwd, "name": "", "tabs": []}
                spaces.append(target_sp)
            target_sp["tabs"].append({
                "id": tid,
                "name": label,
                "root": {
                    "id": tid,
                    "type": "row",
                    "children": [{
                        "id": f"adopt:p:{term_id}",
                        "type": "block",
                        "content": {"terminal": term_id},
                    }],
                },
            })
            found_space_name, changed = _space_display_name(target_sp), True

        # 顺手清理已彻底移除的旧 tb-hwf-* 空壳标签，防止无 Herdr Desktop 清理时文档无限膨胀
        if prune_stale_hwf and any(
            str(t.get("id") or "").startswith("tb-hwf-") and str(t.get("id") or "") != tid
            for sp in spaces for t in sp["tabs"]
        ):
            addrs = _load_known_addrs()
            if addrs:
                for sp in spaces:
                    kept = []
                    for t in sp["tabs"]:
                        t_id = str(t.get("id") or "")
                        t_terms = _layout_node_terminals(t.get("root"))
                        if t_id.startswith("tb-hwf-") and t_id != tid and t_terms and all(a not in addrs for a in t_terms):
                            changed = True
                            continue
                        kept.append(t)
                    sp["tabs"] = kept

        if not changed:
            return found_space_name
        try:
            hc_rpc("doc.set", {"name": LAYOUT_DOC_NAME, "value": doc, "version": version},
                   binary=binary, timeout=timeout, env=env, **kw)
            return found_space_name
        except HerdrRuntimeError as exc:
            if attempt >= 4 or (exc.kind != "conflict" and "conflict" not in str(exc).lower()):
                raise
    return ""

def app_ls(
    *, binary: Any = None, hc_binary: Any = None, timeout: int = 3, env: Any = None, **kw: Any,
) -> dict[str, Any] | None:
    if _desktop_ipc_disabled(env):
        return None
    res, _ = _app_run(["ls"], binary=binary, timeout=timeout, env=env, **kw)
    if res is not None and res.returncode == 0 and (p := _jmap(res.stdout)) is not None:
        return dict(p)
    return layout_doc_get(binary=hc_binary, timeout=timeout, env=env, **kw)

def app_do(command: str, args: Mapping[str, Any], *, timeout: int = 3, **kw: Any) -> tuple[bool, str]:
    res, err = _app_run(["do", command, json.dumps(dict(args), ensure_ascii=False)], timeout=timeout, **kw)
    if res is None:
        return False, err
    msg = res.stdout if res.returncode == 0 else (res.stderr or res.stdout or f"exit {res.returncode}")
    return res.returncode == 0, msg.strip()

def app_tab_labels(*, timeout: int = 10, **kw: Any) -> dict[str, str]:
    data = app_ls(timeout=timeout, **kw)
    return {
        str(t["id"]): str(t["name"])
        for sp in (data.get("spaces") or () if data else ()) if isinstance(sp, Mapping)
        for t in (sp.get("tabs") or ()) if isinstance(t, Mapping) and t.get("id") and t.get("name")
    }


def find_space_for_scheduler(
    repo: str, *, caller_term: Any = None, binary: Any = None, app_binary: Any = None, env: Any = None,
) -> str:
    if caller_term is None and (cid := current_terminal_id(env)):
        try:
            caller_term = get_terminal(cid, binary=binary, env=env)
        except HerdrRuntimeError:
            caller_term = None
    if isinstance(caller_term, Mapping):
        clbl = caller_term.get("labels") or {}
        if cs := str(clbl.get("herdr.space") or caller_term.get("space_id") or "").strip():
            return cs
    raw_sp = (app_ls(binary=app_binary, hc_binary=binary, env=env) or {}).get("spaces") or ()
    spaces = [s for s in raw_sp if isinstance(s, Mapping) and s.get("id")]
    rr = os.path.realpath(repo) if repo else ""
    preds = (
        lambda s: bool(rr and s.get("folder") and os.path.realpath(str(s["folder"])) == rr),
        lambda s: str(s.get("name") or "").lower() in ("team-up", "hwf"),
        lambda s: bool(s.get("active")), lambda _s: True,
    )
    return next((str(s["id"]) for p in preds for s in spaces if p(s)), DEFAULT_SPACE_ID)


def rename_tab(
    tab_id: str, label: str, *, terminal_id: str = "", issue_tag: str = "",
    space_id: str = "", layout_terminal_id: str = "",
    binary: Any = None, app_binary: Any = None, env: Any = None,
) -> None:
    if terminal_id:
        lbls = {"hwf.tab_label": label, **({"hwf.issue": issue_tag.lstrip("#")} if issue_tag else {})}
        set_labels(terminal_id, lbls, binary=binary, env=env)
    if not tab_id:
        return
    ok, _ = app_do("tab.rename", {"id": tab_id, "name": label}, binary=app_binary, env=env)
    if ok or _desktop_ipc_disabled(env):
        return
    # Herdr Desktop 未安装/未运行（如改用 Alma 客户端）时，直写 herdr-core 布局文档并同步 where 标签
    layout_tid = layout_terminal_id or terminal_id
    try:
        space_name = upsert_layout_tab(
            tab_id, label, terminal_id=layout_tid, space_id=space_id, binary=binary, env=env,
        )
    except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
        return
    if layout_tid:
        where = f"{space_name} / {label}" if space_name else label
        try:
            set_labels(layout_tid, {"where": where}, binary=binary, env=env)
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            pass


def _file_mtime(p: str) -> float:
    try:
        return max(os.path.getmtime(p), os.path.getmtime(f"{p}-wal") if os.path.isfile(f"{p}-wal") else 0.0)
    except OSError:
        return 0.0


def candidate_session_files(
    info: Mapping[str, Any], *, agy_dir: Any = None, codex_dir: Any = None, factory_dir: Any = None,
    claude_dir: Any = None, omp_dir: Any = None, pi_dir: Any = None, use_lsof: bool = True, ignore_label: bool = False,
) -> list[tuple[str, str]]:
    """表驱动 6 执行体会话反查：hwf.session 命中即短路跳过 lsof/rglob。"""
    labels = info.get("labels") if isinstance(info.get("labels"), Mapping) else {}
    if (kind := normalize_kind(info.get("agent") or labels.get("hwf.kind") or "")) not in _SESSION_SPECS:
        return []
    ov = {"agy": agy_dir, "codex": codex_dir, "droid": factory_dir, "claude": claude_dir, "omp": omp_dir, "pi": pi_dir}
    env_var, def_rel, subdir, suffix, id_glob, rec, limit = _SESSION_SPECS[kind]
    root = ov[kind] or (os.environ.get(env_var) if env_var else None) or os.path.expanduser(def_rel)
    pi_sdir = ""
    if kind == "pi" and not pi_dir:
        pi_sdir = _pi_argv_session_dir(info) or (
            os.path.expanduser(os.environ["PI_CODING_AGENT_SESSION_DIR"])
            if os.environ.get("PI_CODING_AGENT_SESSION_DIR") else ""
        )
    base_dir = pi_sdir or os.path.join(root, subdir)
    cwds = {s for r in (info.get("foreground_cwd"), info.get("cwd")) if r and (s := str(r).strip())}
    cwds |= {os.path.realpath(c) for c in list(cwds)}
    c_ms = info.get("created_ms")
    floor_ts = (float(c_ms) / 1000.0 - 15.0) if isinstance(c_ms, (int, float)) and c_ms > 0 else 0.0
    seen, results = set(), []
    sid_of = lambda p: p if kind in ("omp", "pi") else (
        m.group(1) if (kind == "codex" and (m := _CODEX_SID_RE.search(os.path.basename(p)))) else Path(p).stem
    )

    def add(sid: str, path: str) -> bool:
        if sid and path and path not in seen and os.path.isfile(path):
            seen.add(path)
            results.append((sid, path))
            return True
        return False

    asess = info.get("agent_session")
    ex = "" if ignore_label else str(
        labels.get("hwf.session") or (asess.get("value") if isinstance(asess, Mapping) else "") or ""
    ).strip()
    if ex:
        if os.path.isfile(ex):
            ms = [ex]
        else:
            esc = glob.escape(ex)
            pats = [id_glob.format(s=esc), *([f"*{esc}*.jsonl"] if kind == "pi" and pi_sdir else ())]
            ms = [m for pt in pats for m in glob.glob(os.path.join(base_dir, pt), recursive=rec)]
        if ms and add(ex, max(ms, key=_file_mtime)):
            return results
    fg = info.get("foreground") if isinstance(info.get("foreground"), Mapping) else {}
    pids = list(dict.fromkeys(str(p) for p in (info.get("pid"), fg.get("pid")) if isinstance(p, int) and p > 0))
    if use_lsof and pids:
        try:
            res = subprocess.run(["lsof", "-Fn", "-p", ",".join(pids)], capture_output=True, text=True, timeout=5)
            for ln in (res.stdout.splitlines() if res.returncode == 0 else ()):
                if ln.startswith("n/") and (p := ln[1:]).startswith(base_dir + os.sep) and p.endswith(suffix):
                    add(sid_of(p), p)
        except (OSError, subprocess.SubprocessError):
            pass
    if kind == "agy":
        lmap = read_json_dict(Path(root, "cache", "last_conversations.json"))
        for c in cwds:
            if isinstance(cid := lmap.get(c), str) and cid:
                add(cid, os.path.join(base_dir, f"{cid}.db"))
        raw_cands = glob.glob(os.path.join(base_dir, "*.db")) if (floor_ts > 0 or cwds) else []
    elif kind == "codex":
        raw_cands = glob.glob(os.path.join(base_dir, "**", "rollout-*.jsonl"), recursive=True)
    else:
        home = os.path.realpath(os.path.expanduser("~"))
        if kind == "pi":
            enc = {encode_pi_project_dir(c) for c in cwds}
        elif kind == "omp":
            enc = {
                v for c in cwds if (rc := os.path.realpath(c)) for v in (
                    rc.replace(os.sep, "-"),
                    (rc[len(home):].replace(os.sep, "-") or "-") if (rc == home or rc.startswith(home + os.sep)) else "",
                ) if v
            }
        else:
            enc = {encode_project_dir(c) for c in cwds}
        sdirs = [p for d in enc if os.path.isdir(p := os.path.join(base_dir, d))]
        if kind == "pi" and pi_sdir and os.path.isdir(pi_sdir) and pi_sdir not in sdirs:
            sdirs.append(pi_sdir)
        sdirs = sdirs or (glob.glob(os.path.join(base_dir, "*")) if kind == "droid" else [])
        raw_cands = [
            p for d in sdirs for p in glob.glob(os.path.join(d, "*.jsonl"))
            if kind not in ("omp", "pi") or not os.path.basename(p).startswith(".")
        ]
    for p in sorted(raw_cands, key=_file_mtime, reverse=True)[:limit]:
        if floor_ts and _file_mtime(p) < floor_ts:
            break
        if kind not in ("codex", "droid", "pi"):
            add(sid_of(p), p)
        else:
            try:
                with open(p, encoding="utf-8", errors="ignore") as fh:
                    obj = _jmap(fh.readline())
            except OSError:
                continue
            meta = obj.get("payload") if (kind == "codex" and obj) else obj
            if not isinstance(meta, Mapping):
                if kind == "pi":
                    add(sid_of(p), p)
                continue
            pcwd = str(meta.get("cwd") or "")
            if cwds and pcwd and pcwd not in cwds and os.path.realpath(pcwd) not in cwds:
                continue
            pts = (
                parse_iso_ts(meta.get("timestamp")) or parse_iso_ts((obj or {}).get("timestamp"))
            ) if (kind == "codex" and floor_ts) else None
            if pts is not None and pts < floor_ts:
                continue
            sid = sid_of(p) if kind == "pi" else (
                str(meta.get("id") or meta.get("session_id") or "").strip() or sid_of(p)
            )
            add(sid, p)
        if len(results) >= 5:
            break
    return results

def discover_session(info: Mapping[str, Any], **kw: Any) -> tuple[str, str] | None:
    cands = candidate_session_files(info, **kw)
    return cands[0] if cands else None

def persist_session_label(target: str, session_id: str, **kw: Any) -> bool:
    if not target or not session_id:
        return False
    try:
        set_labels(target, {"hwf.session": session_id}, **kw)
        return True
    except HerdrRuntimeError:
        return False
