"""统一子进程执行、进程状态/启动时间探测、Git 零子进程解析与标准库 HTTP 请求。"""

from __future__ import annotations

import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping, Optional, Sequence
import urllib.error
import urllib.request

_GIT_SSH_RE = re.compile(r"^(?:ssh://)?(?:[^@]+@)?(?P<host>[^:/]+)(?::\d+)?[:/](?P<project>.+?)(?:\.git)?/?$")
_GIT_HTTP_RE = re.compile(r"^https?://(?:[^@]+@)?(?P<host>[^/]+)/(?P<project>.+?)(?:\.git)?/?$")
_REMOTE_ORIGIN_RE = re.compile(r'^\[remote\s+"origin"\]\s*$')
_INCLUDE_RE = re.compile(r"^\[include(?:If\s+.+)?\]", re.I)


class StageError(RuntimeError):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage, self.message = stage, message


def run_cmd(
    argv: Sequence[str], *, cwd: Optional[str | Path] = None, env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = 30, input_text: Optional[str] = None, check: bool = False,
    runner: Optional[Callable[..., Any]] = None,
) -> subprocess.CompletedProcess[str]:
    pairs = (("cwd", cwd and str(cwd)), ("env", env and dict(env)), ("input", input_text))
    opt = {k: v for k, v in pairs if v is not None}
    return (runner or subprocess.run)(
        list(argv), capture_output=True, text=True, timeout=timeout, check=check, **opt
    )

def find_executable(name: str, *, env_var: str = "", extra_paths: Sequence[str] = ()) -> Optional[str]:
    if (override := env_var and os.environ.get(env_var, "").strip()):
        return override
    if found := shutil.which(name):
        return found
    for raw in extra_paths:
        if (p := Path(raw).expanduser()).is_file() and os.access(str(p), os.X_OK):
            return str(p)
    return None

def pid_alive(pid: int) -> bool:
    try:
        if pid > 0:
            os.kill(pid, 0)
        return pid > 0
    except PermissionError:
        return True
    except OSError:
        return False


def pid_start_time(pid: int, *, timeout: float = 2.0) -> Optional[float]:
    if pid <= 0:
        return None
    try:
        res = run_cmd(["ps", "-p", str(pid), "-o", "lstart="], timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        raw = (res.stdout or "").strip() if res.returncode == 0 else ""
        return datetime.strptime(" ".join(raw.split()), "%a %b %d %H:%M:%S %Y").timestamp() if raw else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def ps_table(*, timeout: float = 5.0) -> str:
    try:
        res = run_cmd(["ps", "-axo", "pid,command"], timeout=timeout)
        return res.stdout if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def git(
    repo: str | Path, *args: str, timeout: Optional[float] = 30, check: bool = False,
    runner: Optional[Callable[..., Any]] = None,
) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", "-C", str(repo), *args], timeout=timeout, check=check, runner=runner)

def git_rev_parse(repo: str | Path, ref: str = "HEAD", *, timeout: float = 10) -> str:
    res = git(repo, "rev-parse", ref, timeout=timeout)
    return res.stdout.strip() if res.returncode == 0 else ""

def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _resolve_git_common_dir(path: Path) -> Optional[Path]:
    for cand in (cur := path.resolve(), *cur.parents):
        if (dot := cand / ".git").is_dir():
            return dot
        if dot.is_file():
            first = (_read_text_safe(dot).splitlines() or [""])[0].strip()
            if not first.lower().startswith("gitdir:"):
                return None
            gdir = (cand / first.split(":", 1)[1].strip()).resolve()
            if rel := _read_text_safe(gdir / "commondir").strip():
                return (gdir / rel).resolve()
            return gdir
    return None


def git_main_repo(path: str | Path) -> Path:
    p = Path(path)
    if (common := _resolve_git_common_dir(p)) is not None and common.name == ".git":
        return common.parent
    res = git(p, "rev-parse", "--git-common-dir", timeout=10)
    if res.returncode == 0 and (raw := res.stdout.strip()):
        cdir = (p / raw).resolve()
        return cdir.parent if cdir.name == ".git" else cdir
    return p.resolve()


def read_git_origin_url(repo: str | Path) -> Optional[str]:
    common = _resolve_git_common_dir(Path(repo))
    if common is None or not (cfg := common / "config").is_file():
        return None
    in_origin = has_include = False
    for raw in _read_text_safe(cfg).splitlines():
        if not (s := raw.strip()) or s[0] in ("#", ";"):
            continue
        if s[0] == "[":
            has_include = has_include or bool(_INCLUDE_RE.match(s))
            in_origin = bool(_REMOTE_ORIGIN_RE.match(s))
        elif in_origin and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == "url" and (val := v.strip().strip('"')):
                return val
    return None if has_include else ""


def parse_git_remote(remote_url: str) -> tuple[str, str]:
    if m := (_GIT_HTTP_RE.match(raw := (remote_url or "").strip()) or _GIT_SSH_RE.match(raw)):
        return m.group("host").lower(), m.group("project").strip("/")
    raise ValueError(f"无法解析 Git 远端地址：{remote_url}")


def http_request(
    url: str, *, method: str = "GET", headers: Optional[Mapping[str, str]] = None,
    data: Optional[bytes | dict[str, Any]] = None, timeout: float = 30,
    basic_auth: Optional[tuple[str, str]] = None, bearer: Optional[str] = None,
) -> tuple[int, bytes, dict[str, str]]:
    hdrs, body = dict(headers or {}), (data if isinstance(data, bytes) else None)
    if isinstance(data, dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    if basic_auth is not None:
        hdrs["Authorization"] = "Basic " + base64.b64encode(f"{basic_auth[0]}:{basic_auth[1]}".encode()).decode("ascii")
    elif bearer:
        hdrs["Authorization"] = f"Bearer {bearer}"
    try:
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read(), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        return int(exc.code), (exc.read() if exc.fp else b""), dict(exc.headers.items() if exc.headers else ())
