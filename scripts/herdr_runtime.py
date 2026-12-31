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
_AGY_OVERLAY_FOOTER_RE = re.compile(
    r"(?:"
    r"(?:^|[·•|]\s*)esc\s+(?:close|cancel|back|exit|dismiss)\b"
    r"|\bpress\s+(?:enter/)?esc\s+to\s+(?:close|cancel|dismiss|exit|go\s+back)\b"
    r"|(?:^|\bor\s+)esc\s+to\s+(?:close|dismiss)\b"
    r")",
    re.IGNORECASE,
)
_AGY_ARTIFACT_REVIEW_RE = re.compile(r"^\d+\s+artifacts?\s*[·•]\s*/artifact\s+to\s+review$", re.IGNORECASE)
_AGY_EMPTY_PROMPT_PREFIXES = (
    "accept-edits mode:",
    "plan mode:",
    "try \"",
    "ask anything",
    "type your message",
    "shift+tab",
)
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


def has_dismissible_agy_overlay(screen_text: str) -> bool:
    """判断 agy 可见屏底是否停在可按 Esc 关闭的弹层（如 /usage 的 Models & Quota）。"""
    lines = [ln.strip() for ln in (screen_text or "").splitlines() if ln.strip()]
    if not lines or any("? for shortcuts" in ln for ln in lines[-2:]):
        return False
    return any(_AGY_OVERLAY_FOOTER_RE.search(ln) for ln in lines[-3:])


def has_agy_startup_settled(screen_text: str) -> bool:
    """判断刚启动的 agy 是否已完成模型/状态挂载，避开初始空壳早熟 idle 竞态。"""
    lines = [ln.strip() for ln in (screen_text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    tail = lines[-2:]
    return any("? for shortcuts" in ln and ("·" in ln or "•" in ln) for ln in tail)


def has_agy_unsubmitted_draft(screen_text: str) -> bool:
    """判断 agy 主输入态是否残留已粘贴但未提交的输入草稿（回车被吞时可补按 Enter 而不重复粘贴）。"""
    lines = [ln.strip() for ln in (screen_text or "").splitlines() if ln.strip()]
    if not lines or not any("? for shortcuts" in ln for ln in lines[-2:]):
        return False
    window = lines[-12:-1]
    if any("[pasted text" in ln.lower() for ln in window):
        return True
    for ln in reversed(window):
        if ln.startswith(">"):
            body = ln[1:].strip()
            if not body:
                return False
            low = body.lower()
            return not any(low.startswith(p) for p in _AGY_EMPTY_PROMPT_PREFIXES)
    return False


def is_agy_approve_plan_status(info: Mapping[str, Any]) -> bool:
    """判断终端是否处于 agy 上报的 Approve plan 阻塞态（产物落盘后常见非阻塞 /artifact 提示）。"""
    if not isinstance(info, Mapping) or str(info.get("state") or "live").lower() == "finished":
        return False
    if extract_status(info) != "blocked":
        return False
    st = info.get("status")
    if not isinstance(st, Mapping):
        return False
    if normalize_kind(info.get("agent") or st.get("app") or "") != "agy":
        return False
    kind = str(st.get("kind") or "").strip().lower()
    if kind and kind != "permission":
        return False
    msg = str(st.get("msg") or "").strip().lower()
    return msg == "approve plan" or msg.startswith("approve plan ")


def is_agy_artifact_review_idle(info: Mapping[str, Any], screen_text: str) -> bool:
    """确认 agy 的 Approve plan 阻塞态实为无弹窗的产物审阅空闲态（主输入提示符 + /artifact 提示）。"""
    if not is_agy_approve_plan_status(info):
        return False
    lines = [ln.strip() for ln in (screen_text or "").splitlines() if ln.strip()]
    footer_idx = next(
        (i for i in range(len(lines) - 1, max(-1, len(lines) - 3), -1) if "? for shortcuts" in lines[i]),
        None,
    )
    if footer_idx is None:
        return False
    tail = lines[max(0, footer_idx - 10) : footer_idx]
    return any(ln.startswith((">", "❯")) for ln in tail) and any(_AGY_ARTIFACT_REVIEW_RE.match(ln) for ln in tail)


def resolve_effective_status(
    info: Mapping[str, Any], *, target: str = "", screen_text: str | None = None,
    timeout: int = 10, **kw: Any,
) -> str:
    """返回终端有效状态：将 agy 无弹窗的 Approve plan 产物提示假阻塞归并为 idle。"""
    st = extract_status(info)
    if st != "blocked" or not is_agy_approve_plan_status(info):
        return st
    scr = screen_text
    if scr is None:
        pane = str(target or info.get("pane_id") or info.get("address") or "").strip()
        if not pane:
            return st
        try:
            scr = read_screen(pane, lines=0, visible_only=True, timeout=timeout, **kw)
        except HerdrRuntimeError:
            return st
    return "idle" if is_agy_artifact_review_idle(info, scr) else st


def _compact_screen_tail(screen_text: str, *, max_chars: int = 160) -> str:
    lines = [" ".join(ln.split()) for ln in (screen_text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    joined = " | ".join(lines[-3:])
    return joined[:max_chars]


def dismiss_agy_overlay(
    target: str, *, info: Mapping[str, Any] | None = None, max_presses: int = 2,
    sleep_fn: Any = None, timeout: int = 10, **kw: Any,
) -> dict[str, Any]:
    """发消息前清理 agy 底部可关闭弹层，避免 idle 态吞输入；working/blocked 与非 agy 窗格绝不按 Esc。"""
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    term = dict(info) if isinstance(info, Mapping) else None
    if term is None:
        try:
            term = get_terminal(target, timeout=timeout, **kw)
        except HerdrRuntimeError as exc:
            if is_not_found_error(exc):
                raise
            return {"had_overlay": False, "cleared": True, "presses": 0, "info": None, "screen": ""}
    if term.get("state") == "finished" or term.get("agent_status") in ("working", "blocked"):
        return {"had_overlay": False, "cleared": True, "presses": 0, "info": term, "screen": ""}
    kind = str(term.get("agent") or "").strip().lower()
    if kind and kind != "agy":
        return {"had_overlay": False, "cleared": True, "presses": 0, "info": term, "screen": ""}
    try:
        screen = read_screen(target, lines=0, visible_only=True, timeout=timeout, **kw)
    except HerdrRuntimeError:
        return {"had_overlay": False, "cleared": True, "presses": 0, "info": term, "screen": ""}
    if not has_dismissible_agy_overlay(screen):
        return {"had_overlay": False, "cleared": True, "presses": 0, "info": term, "screen": screen}
    presses = 0
    for idx in range(max(1, int(max_presses))):
        if idx > 0:
            try:
                cur = get_terminal(target, timeout=timeout, **kw)
                if cur.get("state") == "finished" or cur.get("agent_status") in ("working", "blocked"):
                    return {"had_overlay": True, "cleared": False, "presses": presses, "info": cur, "screen": screen}
            except HerdrRuntimeError:
                pass
        hc_json("keys", "--json", target, "esc", timeout=max(timeout, 15), **kw)
        presses += 1
        sleeper(0.3)
        try:
            screen = read_screen(target, lines=0, visible_only=True, timeout=timeout, **kw)
        except HerdrRuntimeError:
            return {"had_overlay": True, "cleared": False, "presses": presses, "info": term, "screen": ""}
        if not has_dismissible_agy_overlay(screen):
            return {"had_overlay": True, "cleared": True, "presses": presses, "info": term, "screen": screen}
    return {"had_overlay": True, "cleared": False, "presses": presses, "info": term, "screen": screen}


def _send_accepted(
    res: Mapping[str, Any], target: str, *, timeout: int = 10,
    grace_polls: int = 3, poll_s: float = 0.5, sleep_fn: Any = None, **kw: Any,
) -> tuple[bool, dict[str, Any] | None]:
    """核验 hc send --json 是否已触发会话启动；started 为 False 时短轮询复核防慢启动误判。"""
    if res.get("started") is not False:
        return True, None
    pre_status = str(res.get("status") or "").strip().lower()
    if pre_status == "working":
        return True, None
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    sent_turn = res.get("turn")
    post: dict[str, Any] | None = None
    attempts = 1 + max(0, int(grace_polls))
    for idx in range(attempts):
        if idx > 0:
            sleeper(poll_s)
        try:
            post = get_terminal(target, timeout=timeout, **kw)
        except HerdrRuntimeError:
            return False, post
        post_status = str(post.get("agent_status") or "").strip().lower()
        post_turn = post.get("turn")
        if (
            post_status == "working"
            or (isinstance(sent_turn, int) and isinstance(post_turn, int) and post_turn > sent_turn)
            or (post_status == "blocked" and pre_status != "blocked")
        ):
            return True, post
        if post.get("state") == "finished":
            return False, post
    return False, post


def send_text(
    target: str, text: str, *, force: bool = False, wait: bool = False,
    timeout: int = 60, if_status: Any = None, clear_overlay: bool = True,
    verify_started: bool | None = None, sleep_fn: Any = None, **kw: Any,
) -> dict[str, Any]:
    auto_force = False
    if clear_overlay and not force:
        ov = dismiss_agy_overlay(target, sleep_fn=sleep_fn, **kw)
        if ov["had_overlay"] and not ov["cleared"]:
            raise HerdrRuntimeError(
                f"hc send aborted: {target} remained in dismissible agy overlay after {ov['presses']} esc",
                returncode=1, kind="overlay_blocked",
            )
        term_info = ov.get("info")
        if isinstance(term_info, Mapping) and is_agy_approve_plan_status(term_info):
            if resolve_effective_status(term_info, target=target, timeout=min(timeout, 10), **kw) == "idle":
                # agy 仅因产物目录落盘误报 Approve plan 且已回到主输入提示符，补 --force 避免 hc send exit 9 误拒
                auto_force = True

    def _build_args(use_force: bool) -> list[str]:
        return [
            "send", "--json", *(["--force"] if use_force else []), *(["--if", if_status] if if_status else []),
            *(["--wait", "--timeout", str(timeout)] if wait else []), target, text,
        ]

    args = _build_args(force or auto_force)
    send_timeout = max(timeout + 15, 60) if wait else max(timeout, 30)
    try:
        res = hc_json(*args, timeout=send_timeout, **kw)
    except HerdrRuntimeError as exc:
        if force or auto_force or exc.returncode != HC_BLOCKED_EXIT:
            raise
        try:
            cur_info = get_terminal(target, timeout=min(timeout, 10), **kw)
        except HerdrRuntimeError:
            raise exc from None
        if not is_agy_approve_plan_status(cur_info) or resolve_effective_status(
            cur_info, target=target, timeout=min(timeout, 10), **kw
        ) != "idle":
            raise
        auto_force = True
        args = _build_args(True)
        res = hc_json(*args, timeout=send_timeout, **kw)
    should_verify = (
        bool(verify_started) if verify_started is not None
        else (not force and not str(text or "").lstrip().startswith("/"))
    )
    if not should_verify:
        return res
    accepted, post = _send_accepted(res, target, sleep_fn=sleep_fn, **kw)
    if accepted:
        return res
    post_screen = ""
    # 竞态窗口兜底：发前瞬间恰好弹出可关弹层（或预检短暂读屏失败）时，清弹层后补发一次再复核
    if clear_overlay and (not force or (isinstance(post, Mapping) and is_agy_approve_plan_status(post))):
        ov2 = dismiss_agy_overlay(target, info=post, sleep_fn=sleep_fn, **kw)
        post_screen = str(ov2.get("screen") or "")
        if not post_screen and isinstance(post, Mapping) and is_agy_approve_plan_status(post):
            try:
                post_screen = read_screen(target, lines=0, visible_only=True, timeout=min(timeout, 10), **kw)
            except HerdrRuntimeError:
                post_screen = ""
        if ov2["had_overlay"] and ov2["cleared"]:
            res2 = hc_json(*args, timeout=send_timeout, **kw)
            ok2, post = _send_accepted(res2, target, sleep_fn=sleep_fn, **kw)
            if ok2:
                return res2
            res = res2
        elif not ov2["had_overlay"] and post_screen and has_agy_unsubmitted_draft(post_screen):
            # 文本已进入输入框但 Enter 被刚启动的 TUI 吞掉：只补按一次 Enter，避免重复粘贴正文
            hc_json("keys", "--json", target, "enter", timeout=max(timeout, 15), **kw)
            ok3, post = _send_accepted(res, target, sleep_fn=sleep_fn, **kw)
            if ok3:
                return res
    st = (post.get("agent_status") if isinstance(post, Mapping) else None) or res.get("status") or "unknown"
    tail_info = f"; screen={tail}" if (tail := _compact_screen_tail(post_screen)) else ""
    raise HerdrRuntimeError(
        f"hc send to {target} did not start session (status={st}, started=false{tail_info})",
        returncode=1, kind="not_started",
    )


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
    blocked_grace_s: float = 15.0, ready_settle_s: float = 0.0,
    sleep_fn: Any = None, binary: Any = None, env: Any = None, **kw: Any,
) -> dict[str, Any]:
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    started = time.monotonic()
    deadline, grace = started + max(1.0, float(timeout_s)), max(0.0, float(blocked_grace_s))
    settle_limit = max(0.0, float(ready_settle_s))
    norm_kind, blocked_since, idle_since = normalize_kind(kind), None, None

    def tail(n: int = 30) -> str:
        try:
            return read_screen(target, lines=n, visible_only=True, binary=binary, timeout=10, env=env, **kw).strip()[-300:]
        except HerdrRuntimeError:
            return ""

    while True:
        info = get_terminal(target, binary=binary, timeout=15, env=env, **kw)
        if info.get("state") == "finished":
            raise HerdrRuntimeError(f"terminal {target} exited (code={info.get('exit_code')}): {tail()}")
        if (st := info.get("agent_status")) in ("idle", "done"):
            if norm_kind == "agy" and settle_limit > 0 and not info.get("agent_session"):
                try:
                    screen = read_screen(target, lines=0, visible_only=True, binary=binary, timeout=10, env=env, **kw)
                except HerdrRuntimeError:
                    return info
                if has_agy_startup_settled(screen):
                    return info
                now = time.monotonic()
                if idle_since is None:
                    idle_since = now
                if (now - idle_since) >= settle_limit or now >= deadline:
                    return info
                sleeper(poll_s)
                continue
            return info
        now = time.monotonic()
        idle_since = None
        blocked_since = (now if blocked_since is None else blocked_since) if st == "blocked" else None
        if blocked_since is not None and ((now - blocked_since) >= grace or now >= deadline):
            raise HerdrRuntimeError(f"terminal {target} blocked during startup: {tail()}")
        if norm_kind == "claude" and not info.get("reported") and (now - started) >= 6.0:
            if any(tok in tail(20) for tok in ("❯", "> ", "Claude Code")):
                return info
        if now >= deadline:
            raise HerdrRuntimeError(f"terminal {target} timeout after {timeout_s:.0f}s (status={st})")
        sleeper(poll_s)

def close_terminal(
    target: str, *, remove: bool = True, wait_s: float = 5.0, timeout: int = 20,
    app_binary: Any = None, env: Any = None, **kw: Any,
) -> None:
    addr = str(target or "").strip()
    try:
        killed = hc_json("kill", "--json", target, timeout=timeout, env=env, **kw)
        addr = str(killed.get("address") or "").strip() or addr
    except HerdrRuntimeError as exc:
        if not is_not_found_error(exc) and "already finished" not in str(exc).lower():
            raise
    deadline = time.monotonic() + max(0.5, wait_s) if remove else 0.0
    while remove and time.monotonic() < deadline:
        try:
            hc_json("rm", "--json", target, timeout=timeout, env=env, **kw)
            break
        except HerdrRuntimeError as exc:
            if is_not_found_error(exc) or not any(k in str(exc).lower() for k in ("still live", "running")):
                break
            time.sleep(0.2)
    if remove and addr and not _desktop_ipc_disabled(env) and not _app_ipc_available(binary=app_binary, env=env):
        try:
            remove_layout_terminal(
                addr, binary=kw.get("binary"), env=env, **({k: kw[k] for k in ("runner",) if k in kw}),
            )
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            pass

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

def _app_ipc_available(*, binary: Any = None, timeout: int = 3, env: Any = None, **kw: Any) -> bool:
    res, _ = _app_run(["ls"], binary=binary, timeout=timeout, env=env, **kw)
    return res is not None and res.returncode == 0

def _space_display_name(space: Mapping[str, Any]) -> str:
    if name := str(space.get("name") or "").strip():
        return name
    return os.path.basename(str(space.get("folder") or "").rstrip("/\\"))

def _layout_block_terminal(node: Any) -> str:
    content = node.get("content") if isinstance(node, Mapping) else None
    return str(content.get("terminal") or "").strip() if isinstance(content, Mapping) else ""

def _layout_node_terminals(node: Any) -> list[str]:
    if not isinstance(node, Mapping):
        return []
    out = [t] if (t := _layout_block_terminal(node)) else []
    for child in node.get("children") or ():
        out.extend(_layout_node_terminals(child))
    return out

def _layout_find_block(node: Any, terminal_id: str) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    if _layout_block_terminal(node) == terminal_id:
        return node
    for child in node.get("children") or ():
        if found := _layout_find_block(child, terminal_id):
            return found
    return None

def _layout_drop_blocks(node: Any, should_drop: Any) -> bool:
    if not isinstance(node, dict) or not isinstance(children := node.get("children"), list):
        return False
    changed, kept = False, []
    for child in children:
        if isinstance(child, dict) and should_drop(child):
            changed = True
            continue
        if _layout_drop_blocks(child, should_drop):
            changed = True
        kept.append(child)
    if changed:
        node["children"] = kept
    return changed

def _is_hwf_child_block(node: Mapping[str, Any]) -> bool:
    return (
        str(node.get("id") or "").startswith("adopt:p:")
        and bool(str(node.get("title") or "").strip())
        and bool(_layout_block_terminal(node))
    )

def _has_pruneable_layout_entries(
    spaces: Sequence[Mapping[str, Any]], *, keep_tab_id: str = "", keep_terms: Sequence[str] = (),
) -> bool:
    keep = set(keep_terms)
    for sp in spaces:
        for t in sp.get("tabs") or ():
            t_id = str(t.get("id") or "")
            if t_id.startswith("tb-hwf-") and t_id != keep_tab_id:
                return True
            root = t.get("root")
            stack = [root] if isinstance(root, Mapping) else []
            while stack:
                cur = stack.pop()
                if _is_hwf_child_block(cur) and _layout_block_terminal(cur) not in keep:
                    return True
                for ch in cur.get("children") or ():
                    if isinstance(ch, Mapping):
                        stack.append(ch)
    return False

def _prune_stale_layout_entries(
    spaces: list[dict[str, Any]], addrs: set[str], *, keep_tab_id: str = "", keep_terms: Sequence[str] = (),
) -> bool:
    if not addrs:
        return False
    changed, keep = False, set(keep_terms)
    for sp in spaces:
        kept_tabs: list[dict[str, Any]] = []
        for t in sp["tabs"]:
            t_id = str(t.get("id") or "")
            if _layout_drop_blocks(
                t.get("root"),
                lambda node: _is_hwf_child_block(node) and (bt := _layout_block_terminal(node)) not in addrs and bt not in keep,
            ):
                changed = True
            t_terms = _layout_node_terminals(t.get("root"))
            if t_id.startswith("tb-hwf-") and t_id != keep_tab_id and (
                not t_terms or all(a not in addrs and a not in keep for a in t_terms)
            ):
                changed = True
                continue
            kept_tabs.append(t)
        sp["tabs"] = kept_tabs
    return changed

def _edit_layout_doc(
    mutate: Any, *, binary: Any = None, timeout: int = 5, env: Any = None, **kw: Any,
) -> Any:
    """带 version CAS 重试地修改 herdr-core 共享布局文档 `herdr-app`。"""
    for attempt in range(5):
        res = hc_rpc("doc.get", {"name": LAYOUT_DOC_NAME}, binary=binary, timeout=timeout, env=env, **kw)
        version = int(res.get("version") or 0)
        raw_val = res.get("value")
        doc: dict[str, Any] = json.loads(json.dumps(raw_val)) if isinstance(raw_val, Mapping) else {}
        spaces: list[dict[str, Any]] = [
            {**s, "tabs": [t for t in (s.get("tabs") or ()) if isinstance(t, dict)]}
            for s in (doc.get("spaces") or ()) if isinstance(s, dict)
        ]
        doc["spaces"] = spaces
        changed, result = mutate(spaces)
        if not changed:
            return result
        try:
            hc_rpc("doc.set", {"name": LAYOUT_DOC_NAME, "value": doc, "version": version},
                   binary=binary, timeout=timeout, env=env, **kw)
            return result
        except HerdrRuntimeError as exc:
            if attempt >= 4 or (exc.kind != "conflict" and "conflict" not in str(exc).lower()):
                raise
    return None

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

    def _mutate(spaces: list[dict[str, Any]]) -> tuple[bool, str]:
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
                return False, ""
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

        # 顺手清理已彻底移除的旧 tb-hwf-* 空壳标签与失效子成员节点，防止无 Herdr Desktop 清理时文档无限膨胀
        keep_terms = [term_id] if term_id else []
        if prune_stale_hwf and _has_pruneable_layout_entries(spaces, keep_tab_id=tid, keep_terms=keep_terms):
            if _prune_stale_layout_entries(spaces, _load_known_addrs(), keep_tab_id=tid, keep_terms=keep_terms):
                changed = True
        return changed, found_space_name

    return str(_edit_layout_doc(_mutate, binary=binary, timeout=timeout, env=env, **kw) or "")

def upsert_layout_pane(
    terminal_id: str, title: str, *, parent_terminal_id: str = "", tab_id: str = "",
    space_id: str = "", tab_label: str = "", cwd: str = "", prune_stale_hwf: bool = True,
    binary: Any = None, timeout: int = 5, env: Any = None, **kw: Any,
) -> bool:
    """在 herdr-core 布局文档 `herdr-app` 中为子成员写入/更新展示名（`node.title`），兼容 Alma 侧边栏显示。"""
    tid, clean_title = terminal_id.strip(), title.strip()
    parent_id, want_tab, sp_id, want_tlabel, term_cwd = (
        parent_terminal_id.strip(), tab_id.strip(), space_id.strip(), tab_label.strip(), cwd.strip(),
    )
    if not (tid and clean_title) or (parent_id and tid == parent_id):
        return False
    resolved_parent = False
    known_addrs: set[str] | None = None

    def _resolve_parent(*, need_cwd: bool = False) -> None:
        nonlocal want_tab, sp_id, want_tlabel, term_cwd, resolved_parent
        if resolved_parent or not parent_id or (want_tab and sp_id and (not need_cwd or term_cwd)):
            return
        resolved_parent = True
        try:
            info = get_terminal(parent_id, binary=binary, timeout=timeout, env=env, **kw)
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            return
        if isinstance(info, Mapping):
            want_tab = want_tab or str(info.get("tab_id") or "").strip()
            sp_id = sp_id or str(info.get("space_id") or "").strip()
            want_tlabel = want_tlabel or str(info.get("tab_label") or "").strip()
            term_cwd = term_cwd or str(info.get("cwd") or "").strip()

    def _load_known_addrs() -> set[str]:
        nonlocal known_addrs
        if known_addrs is not None:
            return known_addrs
        known_addrs = set()
        try:
            items = list_terminals(all_states=True, detailed=False, binary=binary, timeout=timeout, env=env, **kw)
            addrs = {str(t.get("address") or "").strip() for t in items if t.get("address")}
            if addrs and tid in addrs:
                known_addrs = addrs
        except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
            pass
        return known_addrs

    def _find_tab(spaces: list[dict[str, Any]]) -> dict[str, Any] | None:
        if parent_id:
            for sp in spaces:
                for tab in sp["tabs"]:
                    if parent_id in _layout_node_terminals(tab.get("root")):
                        return tab
        if want_tab:
            for sp in spaces:
                for tab in sp["tabs"]:
                    if str(tab.get("id") or "") == want_tab:
                        return tab
        for sp in spaces:
            for tab in sp["tabs"]:
                if tid in _layout_node_terminals(tab.get("root")):
                    return tab
        return None

    def _mutate(spaces: list[dict[str, Any]]) -> tuple[bool, bool]:
        changed = False
        matched_tab = _find_tab(spaces)
        if matched_tab is None:
            _resolve_parent()
            matched_tab = _find_tab(spaces)
        if matched_tab is None:
            if not (parent_id and want_tab and sp_id):
                return False, False
            target_sp = next((sp for sp in spaces if str(sp.get("id") or "") == sp_id), None)
            if target_sp is None:
                _resolve_parent(need_cwd=True)
                target_sp = {"id": sp_id, "folder": term_cwd, "name": "", "tabs": []}
                spaces.append(target_sp)
            matched_tab = {
                "id": want_tab,
                "name": want_tlabel,
                "root": {
                    "id": want_tab,
                    "type": "row",
                    "children": [{"id": f"adopt:p:{parent_id}", "type": "block", "content": {"terminal": parent_id}}],
                },
            }
            target_sp["tabs"].append(matched_tab)
            changed = True

        for sp in spaces:
            for tab in sp["tabs"]:
                if tab is not matched_tab and _layout_drop_blocks(
                    tab.get("root"), lambda node: _is_hwf_child_block(node) and _layout_block_terminal(node) == tid,
                ):
                    changed = True

        existing = _layout_find_block(matched_tab.get("root"), tid)
        if existing is not None:
            if str(existing.get("title") or "") != clean_title:
                existing["title"] = clean_title
                changed = True
        else:
            child_block = {"id": f"adopt:p:{tid}", "type": "block", "title": clean_title, "content": {"terminal": tid}}
            root = matched_tab.get("root")
            if isinstance(root, dict) and isinstance(root.get("children"), list):
                root["children"].append(child_block)
            elif isinstance(root, dict):
                matched_tab["root"] = {
                    "id": str(matched_tab.get("id") or want_tab), "type": "row", "children": [root, child_block],
                }
            else:
                matched_tab["root"] = {
                    "id": str(matched_tab.get("id") or want_tab), "type": "row", "children": [child_block],
                }
            changed = True

        keep_terms = [x for x in (tid, parent_id) if x]
        mt_id = str(matched_tab.get("id") or "")
        if prune_stale_hwf and _has_pruneable_layout_entries(spaces, keep_tab_id=mt_id, keep_terms=keep_terms):
            if _prune_stale_layout_entries(spaces, _load_known_addrs(), keep_tab_id=mt_id, keep_terms=keep_terms):
                changed = True
        return changed, True

    return bool(_edit_layout_doc(_mutate, binary=binary, timeout=timeout, env=env, **kw))

def remove_layout_terminal(
    terminal_id: str, *, binary: Any = None, timeout: int = 5, env: Any = None, **kw: Any,
) -> bool:
    """从 herdr-core 布局文档 `herdr-app` 移除已关闭终端的节点（若 tb-hwf-* 标签页变空则一并清理）。"""
    tid = terminal_id.strip()
    if not tid:
        return False

    def _mutate(spaces: list[dict[str, Any]]) -> tuple[bool, bool]:
        changed = False
        for sp in spaces:
            kept_tabs: list[dict[str, Any]] = []
            for tab in sp["tabs"]:
                t_id = str(tab.get("id") or "")
                root = tab.get("root")
                if _layout_drop_blocks(root, lambda node: _layout_block_terminal(node) == tid):
                    changed = True
                elif t_id.startswith("tb-hwf-") and isinstance(root, dict) and _layout_block_terminal(root) == tid:
                    changed = True
                    continue
                if t_id.startswith("tb-hwf-") and not _layout_node_terminals(tab.get("root")):
                    changed = True
                    continue
                kept_tabs.append(tab)
            sp["tabs"] = kept_tabs
        return changed, changed

    return bool(_edit_layout_doc(_mutate, binary=binary, timeout=timeout, env=env, **kw))

def sync_pane_title(
    terminal_id: str, title: str, *, parent_terminal_id: str = "", tab_id: str = "",
    space_id: str = "", tab_label: str = "", cwd: str = "",
    binary: Any = None, app_binary: Any = None, env: Any = None,
) -> bool:
    """在未运行 Herdr Desktop（如 Alma 客户端）时，把子成员显示名同步到 `doc "herdr-app"`。"""
    if not (terminal_id.strip() and title.strip()) or _desktop_ipc_disabled(env):
        return False
    if _app_ipc_available(binary=app_binary, env=env):
        return False
    try:
        return upsert_layout_pane(
            terminal_id, title, parent_terminal_id=parent_terminal_id, tab_id=tab_id,
            space_id=space_id, tab_label=tab_label, cwd=cwd, binary=binary, env=env,
        )
    except (HerdrRuntimeError, OSError, subprocess.SubprocessError):
        return False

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
