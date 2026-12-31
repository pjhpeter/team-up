"""统一路径、原子读写、安全 JSON/JSONL、文件锁、缓存索引与基础工具。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
import zlib

from . import SCRIPTS_DIR

_RACY_NS = 50_000_000
_SMALL_JSONL_CRC_LIMIT = 65536
_CACHE_CLEARERS: list[Callable[[], None]] = []
_FRAC_RE = re.compile(r"\.(\d+)")


def register_cache_clearer(fn: Callable[[], None]) -> None:
    if fn not in _CACHE_CLEARERS:
        _CACHE_CLEARERS.append(fn)

def clear_all_caches() -> None:
    for fn in list(_CACHE_CLEARERS):
        fn()

def hwf_home(home: Optional[str | Path] = None) -> Path:
    return Path(home) if home is not None else Path(os.environ.get("HWF_HOME") or (Path.home() / ".hwf"))

def state_dir(state_root: Optional[str | Path] = None) -> Path:
    return Path(state_root) if state_root is not None else Path(os.environ.get("HWF_STATE_DIR") or hwf_home() / "state")


def norm_relpath(path: Any) -> str:
    """规范化仓库相对路径：统一斜杠并仅剥离前导 '/' 与 './'，保留 '.ai/' 等隐藏路径前导点与 '..' 越界段。"""
    s = str(path or "").strip().replace("\\", "/")
    while True:
        if s.startswith("./"):
            s = s[2:]
        elif s.startswith("/"):
            s = s[1:]
        else:
            break
    return "" if s == "." else s

def file_stat_key(path: Path) -> Optional[tuple[int, int, int, int]]:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None

def clone_plain(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: clone_plain(v) for k, v in obj.items()}
    return [clone_plain(v) for v in obj] if isinstance(obj, list) else obj


def load_script(filename: str, *, module_name: Optional[str] = None) -> ModuleType:
    """按规范名在 sys.modules 单实例加载 scripts/ 下脚本，消除重复 exec_module。"""
    resolved = (SCRIPTS_DIR / filename).resolve()
    name = module_name or f"_hwf_script_{resolved.stem.replace('-', '_')}"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, str(resolved))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载脚本模块：{resolved}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        sys.modules.pop(name, None)
        raise


def _file_crc(path: Path) -> Optional[int]:
    try:
        return zlib.crc32(path.read_bytes())
    except OSError:
        return None


def file_cache_key(path: Path) -> Optional[tuple[int, ...]]:
    """带 racy-clean 防护的缓存指纹：刚写入窗口内附加 CRC32，过窗口退回零读盘 4 元组。"""
    skey = file_stat_key(path)
    if skey is None:
        return None
    if abs(time.time_ns() - skey[3]) < _RACY_NS:
        crc = _file_crc(path)
        return (*skey, crc) if crc is not None else None
    return skey


class StatCache:
    """通用的 (st_dev, st_ino, st_size, st_mtime_ns) 文件指纹缓存原语（含 racy-clean 同 tick 防护）。"""

    def __init__(self) -> None:
        self._store: dict[Any, tuple[tuple[int, int, int, int], Optional[int], Any]] = {}

    def get(self, path: Path, loader: Callable[[Path], Any], *, tag: Any = "", default: Any = None) -> Any:
        skey, key = file_stat_key(path), (tag, os.path.abspath(str(path)))
        if skey is None:
            self._store.pop(key, None)
            return default
        now_ns = time.time_ns()
        racy_now = abs(now_ns - skey[3]) < _RACY_NS
        if (hit := self._store.get(key)) is not None and hit[0] == skey:
            if hit[1] is None and not racy_now:
                return hit[2]
            cur_crc = _file_crc(path)
            if hit[1] is not None and cur_crc == hit[1]:
                if not racy_now:
                    self._store[key] = (skey, None, hit[2])
                return hit[2]
        try:
            crc = _file_crc(path) if racy_now else None
            val = loader(path)
            self._store[key] = (skey, crc, val)
            return val
        except (OSError, ValueError):
            self._store.pop(key, None)
            return default

    def put(self, path: Path, val: Any, *, tag: Any = "") -> None:
        key = (tag, os.path.abspath(str(path)))
        if (skey := file_stat_key(path)) is None:
            self._store.pop(key, None)
        else:
            crc = _file_crc(path) if abs(time.time_ns() - skey[3]) < _RACY_NS else None
            self._store[key] = (skey, crc, val)

    def invalidate(self, path: Path, *tags: Any) -> None:
        ap = os.path.abspath(str(path))
        for t in (tags or ("",)):
            self._store.pop((t, ap), None)

    def clear(self) -> None:
        self._store.clear()


class JsonMtimeCache(StatCache):
    def get(self, path: Path, *, default: Any = None, copy: bool = False) -> Any:  # type: ignore[override]
        val = super().get(path, lambda p: json.loads(p.read_text(encoding="utf-8")), tag="raw", default=default)
        return clone_plain(val) if copy else val

    def get_derived(self, path: Path, builder: Callable[[Any], Any], *, default: Any = None) -> Any:
        def _build(p: Path) -> Any:
            if (raw := self.get(p, default=None, copy=False)) is None:
                raise ValueError
            return builder(raw)
        return super().get(path, _build, tag="drv", default=default)

    def set_cached(self, path: Path, data: Any) -> None:
        super().invalidate(path, "drv")
        self.put(path, clone_plain(data), tag="raw")

    def invalidate(self, path: Path) -> None:  # type: ignore[override]
        super().invalidate(path, "raw", "drv")


JSON_CACHE = JsonMtimeCache()
register_cache_clearer(JSON_CACHE.clear)


def read_json(path: Path, default: Any = None, *, strict: bool = False) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise RuntimeError(f"JSON 文件损坏无法读取：{path} ({exc})") from exc
        return default


def read_json_dict(path: Path, default: Optional[dict[str, Any]] = None, *, strict: bool = False) -> dict[str, Any]:
    data = read_json(path, default=None, strict=strict)
    if isinstance(data, dict):
        return data
    if strict and path.exists():
        raise RuntimeError(f"JSON 根节点不是对象：{path}")
    return {} if default is None else dict(default)


def atomic_write_text(path: Path, text: str, *, fsync: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            if fsync:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    JSON_CACHE.invalidate(path)


def atomic_write_json(
    path: Path, payload: Any, *, compact: bool = False, indent: Optional[int] = 2, fsync: bool = False
) -> None:
    opts = {"separators": (",", ":")} if compact else {"indent": indent}
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, **opts) + "\n", fsync=fsync)
    JSON_CACHE.set_cached(path, payload)


def _iter_jsonl_dicts(
    text: str, *, skip_bad: bool = True, line_filter: Optional[Callable[[str], bool]] = None
) -> Iterator[tuple[dict[str, Any], str]]:
    for line in text.split("\n"):
        if not (s := line.strip()) or (line_filter and not line_filter(s)):
            continue
        try:
            if isinstance(obj := json.loads(s), dict):
                yield obj, s
        except ValueError:
            if not skip_bad:
                raise


def read_jsonl(path: Path, *, skip_bad: bool = True) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [obj for obj, _ in _iter_jsonl_dicts(path.read_text(encoding="utf-8", errors="replace"), skip_bad=skip_bad)]


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


@contextmanager
def file_lock(lock_path: Path, *, nonblocking: bool = False) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def locked_json(
    path: Path, *, lock_path: Optional[Path] = None, strict: bool = False, compact: bool = False
) -> Iterator[dict[str, Any]]:
    with file_lock(lock_path or path.with_suffix(path.suffix + ".lock")):
        data = read_json_dict(path, strict=strict)
        yield data
        atomic_write_json(path, data, compact=compact)


class JsonStateStore:
    def __init__(self, path: Path, *, compact: bool = True, strict: bool = False) -> None:
        self.path, self.compact, self.strict = path, compact, strict

    def load(self, *, copy: bool = True) -> dict[str, Any]:
        if self.strict:
            return read_json_dict(self.path, strict=True)
        raw = JSON_CACHE.get(self.path, default={}, copy=copy)
        return raw if isinstance(raw, dict) else {}

    def save(self, data: dict[str, Any], *, fsync: bool = False) -> None:
        atomic_write_json(self.path, data, compact=self.compact, fsync=fsync)


class BoundedListIndex:
    def __init__(self, backing: list[Any], limit: int) -> None:
        self.limit, self._bid, self._n, self._seen = max(int(limit), 1), -1, -1, {}
        self.sync(backing)

    def sync(self, backing: list[Any]) -> None:
        if id(backing) != self._bid or len(backing) != self._n:
            self._seen, self._bid, self._n = dict.fromkeys(backing), id(backing), len(backing)

    def contains(self, backing: list[Any], item: Any) -> bool:
        self.sync(backing)
        return item in self._seen

    def add(self, backing: list[Any], item: Any) -> bool:
        self.sync(backing)
        if item in self._seen:
            return False
        backing.append(item)
        self._seen[item] = None
        if (over := len(backing) - self.limit) > 0:
            for old in backing[:over]:
                self._seen.pop(old, None)
            del backing[:over]
        self._n = len(backing)
        return True


class IncrementalJsonlIndex:
    def __init__(self) -> None:
        self._cursors: dict[str, tuple[int, int, int, int, tuple[int, int, bytes], bool]] = {}

    @staticmethod
    def _prefix_sig(fh: Any, end_offset: int) -> tuple[int, int, bytes]:
        if end_offset <= 0:
            return (0, 0, b"")
        if end_offset <= _SMALL_JSONL_CRC_LIMIT:
            fh.seek(0)
            return (1, zlib.crc32(fh.read(end_offset)), b"")
        fh.seek(0)
        head = fh.read(64)
        fh.seek(end_offset // 2)
        mid = fh.read(64)
        fh.seek(end_offset - 64)
        tail = fh.read(64)
        return (2, 0, head + mid + tail)

    def sync(
        self, path: Path, on_record: Callable[[dict[str, Any], str], None],
        *, on_reset: Optional[Callable[[], None]] = None, line_filter: Optional[Callable[[str], bool]] = None,
    ) -> int:
        key, skey = os.path.abspath(str(path)), file_stat_key(path)
        if skey is None:
            if self._cursors.pop(key, None) is not None and on_reset:
                on_reset()
            return 0
        dev, ino, size, mtime_ns = skey
        prev = self._cursors.get(key)
        racy_now = abs(time.time_ns() - mtime_ns) < _RACY_NS
        if (
            prev and prev[:2] == (dev, ino) and size == prev[2] and mtime_ns == prev[3]
            and not prev[5] and not racy_now
        ):
            return 0
        same = bool(prev and prev[:2] == (dev, ino) and size >= prev[2])
        offset = prev[2] if same else 0
        with path.open("rb") as fh:
            if same and offset > 0:
                if self._prefix_sig(fh, offset) != prev[4]:
                    same, offset = False, 0
            if not same and on_reset:
                on_reset()
            if offset == size:
                sig = self._prefix_sig(fh, offset)
                self._cursors[key] = (dev, ino, offset, mtime_ns, sig, racy_now)
                return 0
            fh.seek(offset)
            chunk = fh.read()
            if (last_nl := chunk.rfind(b"\n")) < 0:
                sig = self._prefix_sig(fh, offset)
                self._cursors[key] = (dev, ino, offset, mtime_ns, sig, racy_now)
                return 0
            usable = chunk[: last_nl + 1]
            new_off = offset + len(usable)
            sig = self._prefix_sig(fh, new_off)
        recs = list(_iter_jsonl_dicts(usable.decode("utf-8", errors="replace"), line_filter=line_filter))
        for obj, s in recs:
            on_record(obj, s)
        self._cursors[key] = (dev, ino, new_off, mtime_ns, sig, racy_now)
        return len(recs)

    def clear(self) -> None:
        self._cursors.clear()


def parse_iso_ts(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if not (s := str(raw).strip()):
        return None
    if s[-1] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    elif len(s) >= 5 and s[-5] in ("+", "-") and s[-4:].isdigit():
        s = s[:-2] + ":" + s[-2:]
    if "." in s:
        s = _FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), s, 1)
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None

def iso_utc(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def iso_local(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts).astimezone().isoformat(timespec="seconds")

def fmt_local(ts: Optional[float] = None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts).strftime(fmt)

def read_keychain(service: str, account: Optional[str] = None, *, timeout: int = 5) -> str:
    cmd = ["security", "find-generic-password", "-s", service] + (["-a", account] if account else []) + ["-w"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""

def mask_secret(value: str, keep: int = 2) -> str:
    if not (s := str(value or "")):
        return ""
    if "@" in s:
        local, domain = s.split("@", 1)
        return f"{local[:keep] if len(local) > keep else local[:1]}***@{domain}"
    return "***" if len(s) <= keep * 2 else f"{s[:keep]}***{s[-keep:]}"

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def append_event_log(path: Path, line: str, *, max_bytes: int = 2 << 20, keep_bytes: int = 1 << 20) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line if line.endswith("\n") else line + "\n")
    try:
        if path.stat().st_size > max_bytes:
            tail = path.read_bytes()[-keep_bytes:]
            tail = tail[tail.find(b"\n") + 1 :] if b"\n" in tail else tail
            atomic_write_text(path, tail.decode("utf-8", errors="replace"))
    except OSError:
        pass

def make_logger(prefix: str = "", *, log_path: Optional[Path] = None, stream: Any = None) -> Callable[[str], None]:
    def _log(msg: str) -> None:
        line = f"[{fmt_local()}] {f'[{prefix}] ' if prefix else ''}{msg}"
        print(line, file=stream or sys.stdout, flush=True)
        if log_path is not None:
            append_event_log(log_path, line)
    return _log

class ScriptReloader:
    def __init__(self, paths: Sequence[Path]) -> None:
        self._snap = {Path(p): file_stat_key(Path(p)) for p in paths}

    def changed(self) -> list[Path]:
        return [p for p, prev in self._snap.items() if file_stat_key(p) != prev]


_RELOAD_PROBE_CODE = """
import importlib, importlib.util, json, sys
from pathlib import Path

targets = json.loads(sys.argv[1])
seen_dirs = set()
specs = []
for raw_path, attrs in targets:
    p = Path(raw_path).resolve()
    if not p.is_file():
        print(f"{p.name}: file missing", file=sys.stderr)
        sys.exit(2)
    pkg_parts = []
    cur = p.parent
    while (cur / "__init__.py").is_file():
        pkg_parts.append(cur.name)
        cur = cur.parent
    if pkg_parts:
        pkg_parts.reverse()
        mod_name = ".".join(pkg_parts if p.name == "__init__.py" else [*pkg_parts, p.stem])
        root_dir = str(cur)
        specs.append((p, mod_name, attrs, True))
    else:
        root_dir = str(p.parent)
        specs.append((p, None, attrs, False))
    if root_dir not in seen_dirs:
        seen_dirs.add(root_dir)
        sys.path.insert(0, root_dir)

for idx, (p, mod_name, attrs, is_pkg) in enumerate(specs):
    try:
        if is_pkg:
            mod = importlib.import_module(mod_name)
        else:
            name = f"_hwf_reload_probe_{idx}_{p.stem.replace('-', '_')}"
            spec = importlib.util.spec_from_file_location(name, str(p))
            if spec is None or spec.loader is None:
                raise ImportError("failed to create module spec")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
        for attr in attrs:
            obj = mod
            for part in attr.split("."):
                obj = getattr(obj, part)
            if not callable(obj):
                raise TypeError(f"{attr} is not callable")
    except BaseException as exc:
        print(f"{p.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
""".strip()


UPDATING_LOCK_FILENAME = "updating.lock"
UPDATING_LOCK_STALE_SECONDS = 600.0


def is_runtime_updating(
    lock_path: Optional[Path],
    *,
    max_age_s: float = UPDATING_LOCK_STALE_SECONDS,
    now_ts: Optional[float] = None,
) -> bool:
    """判断运行目录是否处于原子更新窗口内；锁超时视为异常残留并自动放行。"""
    if lock_path is None:
        return False
    try:
        st = Path(lock_path).stat()
    except OSError:
        return False
    cur_ts = time.time() if now_ts is None else float(now_ts)
    return (cur_ts - st.st_mtime) < float(max_age_s)


def snapshot_mtimes(paths: Sequence[Path]) -> dict[Path, int]:
    return {p: p.stat().st_mtime_ns for p in paths if p.exists()}


def verify_reload_targets(
    targets: Sequence[tuple[Path, Sequence[str]]],
    *,
    python: Optional[str] = None,
    timeout: float = 15.0,
) -> Optional[str]:
    """在独立子进程导入目标脚本并校验关键可调用入口，返回 None 表示通过，否则返回失败摘要。"""
    if not targets:
        return None
    payload = [[str(Path(p)), list(attrs)] for p, attrs in targets]
    try:
        res = subprocess.run(
            [python or sys.executable, "-c", _RELOAD_PROBE_CODE, json.dumps(payload, ensure_ascii=False)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return f"probe failed: {err}"
    if res.returncode == 0:
        return None
    lines = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()
    return lines[-1] if lines else f"probe exit {res.returncode}"


def reloadable_changes(
    baseline: Mapping[Path, int],
    paths: Sequence[Path],
    *,
    verify: Sequence[tuple[Path, Sequence[str]]] = (),
    logger: Optional[Callable[[str], Any]] = None,
    python: Optional[str] = None,
    timeout: float = 15.0,
    lock_path: Optional[Path] = None,
) -> list[Path]:
    """检测脚本变更，并在允许热重载前完成更新锁检查、编译检查、可选子进程导入校验及稳定性复核。"""
    if is_runtime_updating(lock_path):
        logger and logger("skip reload: runtime update lock active")
        return []
    cur = snapshot_mtimes(paths)
    if not (chg := [p for p in paths if baseline.get(p) != cur.get(p)]):
        return []
    for p in paths:
        if p.exists():
            try:
                compile(p.read_bytes(), str(p), "exec")
            except (OSError, SyntaxError) as err:
                logger and logger(f"skip reload {p.name}: {err}")
                return []
    if verify:
        # 校验固定入口及关键符号的同时，也把本轮变动的其他 .py（含懒加载模块和 hwf_core 子模块）一并导入验证。
        planned: list[tuple[Path, tuple[str, ...]]] = [(Path(p), tuple(attrs)) for p, attrs in verify]
        seen = {Path(p).resolve() for p, _ in planned if Path(p).exists()}
        for p in chg:
            if p.exists() and p.suffix == ".py" and p.resolve() not in seen:
                planned.append((p, ()))
                seen.add(p.resolve())
        if err := verify_reload_targets(planned, python=python, timeout=timeout):
            logger and logger(f"skip reload {err}")
            return []
        # 防止预检期间触发更新或继续编辑文件导致 os.execv 撞上中间态。
        if is_runtime_updating(lock_path):
            logger and logger("skip reload: runtime update lock active")
            return []
        if snapshot_mtimes(paths) != cur:
            logger and logger("skip reload: files changed during verification")
            return []
    return chg
