"""共用长期记忆库（~/.agents/memory）受控读写、静态校验、Git 同步与撤回回滚。

供飞书智能秘书等受控执行层复用：
- 环境未接入长期记忆系统时统一返回 memory_unavailable，不静默降级或误建目录；
- 强制路径与格式守卫（禁止路径穿越、禁止直接覆写 MEMORY.md、校验 frontmatter 与 6KB 上限）；
- 写入后优先运行记忆库自带的 memory-lint.py 体检（失败自动回滚）与 memory-sync.py --path 并发安全推送；
- 返回变更快照供飞书撤回机制在 3 分钟窗口内安全回滚。
"""

from __future__ import annotations

from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from .io import norm_relpath

GLOBAL_PROJECT = "_global"
RESERVED_NAMES = frozenset({"skills", ".git", GLOBAL_PROJECT})
VALID_TYPES = frozenset({"user", "feedback", "project", "reference"})
AUTHOR_ALIASES = {
    "agy": "antigravity",
    "claude-code": "claude",
    "droid": "factory",
}
FRAMEWORK_FILES = ("memory-lint.py", "memory-sync.py", "memory-context.py")

MAX_INDEX_LINES = 200
WARN_PROJECT_ENTRIES = 60
WARN_GLOBAL_ENTRIES = 15
WARN_INDEX_LINE_CHARS = 160
WARN_ENTRY_BYTES = 3072
ERR_ENTRY_BYTES = 6144
MAX_READ_CHARS = 6500
MAX_QUERY_MATCHES = 20
LOCK_TIMEOUT_S = 15.0

MEMORY_UNAVAILABLE_MSG = "当前环境未接入可用的长期记忆系统，无法读取或保存长期记忆。"

_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.md$")
_LINK_RE = re.compile(r"\(([^)]+\.md)\)")
_INDEX_ITEM_RE = re.compile(r"^\s*[-*]\s*\[([^\]]+)\]\(([^)]+\.md)\)(?:\s*(?:—|--|-|:|：)\s*(.*))?$")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.S)
_YAML_SPECIAL_RE = re.compile(r"[:#\[\]{}&*!|>%`@,\"']|^\s|\s$|^[-?]")
_REMOTE_REPO_RE = re.compile(r"[:/]([^/:]+?)(?:\.git)?/?$")


def resolve_memory_root(explicit: Path | str | None = None) -> Path | None:
    """解析长期记忆库根目录；显式传空串或 AGENTS_MEMORY_ROOT 设为空串表示明确禁用。"""
    if explicit is not None:
        raw = str(explicit).strip()
        return Path(raw).expanduser() if raw else None
    if "AGENTS_MEMORY_ROOT" in os.environ:
        raw = os.environ["AGENTS_MEMORY_ROOT"].strip()
        return Path(raw).expanduser() if raw else None
    return Path.home() / ".agents" / "memory"


def is_available(root: Path | None) -> bool:
    """判断当前环境是否已接入可用的共用长期记忆库（兼容框架仓与自建极简目录）。"""
    if root is None or not root.is_dir():
        return False
    if any((root / fn).is_file() for fn in FRAMEWORK_FILES):
        return True
    try:
        for child in root.iterdir():
            if child.is_dir() and not child.name.startswith(".") and child.name != "skills":
                if (child / "MEMORY.md").is_file():
                    return True
    except OSError:
        return False
    return False


def unavailable_result(root: Path | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "available": False,
        "error": "memory_unavailable",
        "detail": MEMORY_UNAVAILABLE_MSG,
        **({"memory_root": str(root)} if root is not None else {}),
    }


def normalize_author(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    mapped = AUTHOR_ALIASES.get(s, s)
    return mapped if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,40}", mapped) else "secretary"


def infer_repo_project_name(repo_path: str | Path | None = None, gitlab_project: str = "") -> str | None:
    """从本地仓库路径（优先 git origin 仓名）或 GitLab 项目路径尾段推断规范记忆项目名。"""
    if repo_path:
        rp = Path(repo_path).expanduser()
        if rp.is_dir() and (rp / ".git").exists():
            with suppress(Exception):
                res = subprocess.run(
                    ["git", "-C", str(rp), "remote", "get-url", "origin"],
                    capture_output=True, text=True, timeout=2, check=False,
                )
                if res.returncode == 0 and (m := _REMOTE_REPO_RE.search(res.stdout.strip())):
                    cand = m.group(1).strip()
                    if cand and cand not in RESERVED_NAMES and _PROJECT_RE.fullmatch(cand):
                        return cand
        base = rp.name.strip()
        if base == ".hwf":
            return "team-up"
        if base and base not in RESERVED_NAMES and _PROJECT_RE.fullmatch(base):
            return base
    tail = str(gitlab_project or "").strip().strip("/").rsplit("/", 1)[-1]
    if tail and tail not in RESERVED_NAMES and _PROJECT_RE.fullmatch(tail):
        return tail
    return None


def _validate_project(raw: Any) -> tuple[str | None, str]:
    s = str(raw or "").strip()
    if not s:
        return None, "缺少目标项目名 project（例如 _global 或具体仓库名）。"
    if s == GLOBAL_PROJECT:
        return s, ""
    if s in RESERVED_NAMES or s.startswith(".") or ".." in s or "/" in s or "\\" in s:
        return None, f"非法项目名：{s!r}（请传记忆目录名而非分组路径，可先用 list_memory 查看已有项目）"
    if not _PROJECT_RE.fullmatch(s):
        return None, f"非法项目名：{s!r}（仅允许字母、数字、点、下划线和短横线）"
    return s, ""


def _validate_filename(raw: Any) -> tuple[str | None, str]:
    s = str(raw or "").strip()
    if not s:
        return None, "缺少记忆文件名 file（例如 build-cache-rule.md）。"
    if "/" in s or "\\" in s or ".." in s:
        return None, f"非法文件名：{s!r}（不允许包含路径）"
    if not s.lower().endswith(".md"):
        s = f"{s}.md"
    if s.lower() == "memory.md":
        return None, "禁止直接覆写 MEMORY.md 索引文件，请指定具体的记忆笔记文件名。"
    if not _FILENAME_RE.fullmatch(s):
        return None, f"非法文件名：{s!r}（请使用英文短横线命名，如 build-cache-rule.md）"
    return s, ""


def _safe_child(parent: Path, name: str) -> Path | None:
    cand = (parent / name).resolve()
    parent_res = parent.resolve()
    if cand.parent != parent_res:
        return None
    return cand


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _acquire_write_lock(root: Path, timeout_s: float = LOCK_TIMEOUT_S):
    """短时间文件排他锁，保护改写条目与 MEMORY.md 时不与并发写入互相踩踏。"""
    lock_path = (root / ".git" / "memory-sync.lock") if (root / ".git").is_dir() else (root / ".memory-write.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("w", encoding="utf-8")
    deadline = time.monotonic() + max(1.0, timeout_s)
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                raise TimeoutError(f"等待记忆库写入锁超时（>{timeout_s:.0f}s）")
            time.sleep(0.1)


def _release_lock(handle: Any) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, list[str], str]:
    """解析 YAML frontmatter（与 memory-lint.py 保持一致），返回 (fields, anchors, body)。"""
    m = _FRONTMATTER_RE.match(text or "")
    if not m:
        return None, [], (text or "").strip()
    block = m.group(1)
    body = text[m.end():].strip()
    data: dict[str, str] = {}
    anchors: list[str] = []
    in_anchors = False
    for raw_line in block.splitlines():
        inline_a = re.match(r"^\s*anchors:\s*\[(.*)\]\s*$", raw_line)
        if inline_a:
            anchors.extend(item.strip().strip("'\"") for item in inline_a.group(1).split(",") if item.strip())
            in_anchors = False
            continue
        if re.match(r"^\s*anchors:\s*$", raw_line):
            in_anchors = True
            continue
        if in_anchors:
            item_m = re.match(r"^\s*-\s+(.+?)\s*$", raw_line)
            if item_m:
                anchors.append(item_m.group(1).strip().strip("'\""))
                continue
            in_anchors = False
        kv = re.match(r"^\s*([a-zA-Z0-9_]+):\s*(.+?)\s*$", raw_line)
        if kv:
            data[kv.group(1)] = kv.group(2).strip().strip("'\"")
    return data, anchors, body


def _yaml_scalar(value: str, cap: int = 240) -> str:
    clean = " ".join(str(value or "").split()).strip()
    if len(clean) > cap:
        clean = clean[:cap].rstrip()
    # 剥离可能误带的首尾引号，确保与 memory-lint.py 的 .strip("'\"") 语义一致
    clean = clean.strip("'\"")
    if not clean:
        return '""'
    if _YAML_SPECIAL_RE.search(clean):
        escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return clean


def _clean_anchors(anchors: Any) -> list[str]:
    if not isinstance(anchors, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in anchors:
        s = norm_relpath(" ".join(str(item or "").split()))
        if not s or ".." in s.split("/") or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out[:20]


def render_entry(
    *,
    name: str,
    description: str,
    entry_type: str,
    created_by: str,
    updated_by: str,
    body: str,
    anchors: list[str] | tuple[str, ...] = (),
) -> str:
    lines = [
        "---",
        f"name: {_yaml_scalar(name, 100)}",
        f"description: {_yaml_scalar(description, 240)}",
        "metadata:",
        f"  type: {entry_type}",
        f"  created_by: {created_by}",
        f"  updated_by: {updated_by}",
    ]
    cleaned_anchors = _clean_anchors(anchors)
    if cleaned_anchors:
        lines.append("  anchors:")
        for anc in cleaned_anchors:
            lines.append(f"    - {_yaml_scalar(anc, 200)}")
    lines.append("---")
    clean_body = str(body or "").strip()
    return "\n".join(lines) + "\n\n" + clean_body + "\n"


def _format_index_line(title: str, filename: str, summary: str) -> str:
    clean_title = " ".join(str(title or "").replace("[", "【").replace("]", "】").split()).strip()[:60]
    if not clean_title:
        clean_title = filename[:-3]
    clean_summary = " ".join(str(summary or "").split()).strip()
    prefix = f"- [{clean_title}]({filename})"
    if not clean_summary:
        return prefix
    sep = " — "
    budget = WARN_INDEX_LINE_CHARS - len(prefix) - len(sep)
    if budget <= 8:
        return prefix
    if len(clean_summary) > budget:
        clean_summary = clean_summary[: max(1, budget - 1)].rstrip() + "…"
    return f"{prefix}{sep}{clean_summary}"


def _parse_index_entries(index_text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for raw_line in (index_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _INDEX_ITEM_RE.match(line)
        if m:
            entries.append({
                "file": m.group(2).strip(),
                "title": m.group(1).strip(),
                "summary": (m.group(3) or "").strip(),
                "raw": raw_line,
            })
            continue
        lm = _LINK_RE.search(line)
        if lm:
            entries.append({
                "file": lm.group(1).strip(),
                "title": lm.group(1).strip()[:-3],
                "summary": line,
                "raw": raw_line,
            })
    return entries


def _line_matches_file(line: str, filename: str) -> bool:
    m = _LINK_RE.search(line)
    return bool(m and m.group(1).strip() == filename)


def _upsert_index_text(index_text: str, project: str, filename: str, index_line: str) -> tuple[str, str | None]:
    if not (index_text or "").strip():
        header = "# Global Memory" if project == GLOBAL_PROJECT else f"# {project} Memory"
        return f"{header}\n\n{index_line}\n", None
    lines = index_text.splitlines()
    new_lines: list[str] = []
    prev_line: str | None = None
    replaced = False
    for line in lines:
        if _line_matches_file(line, filename):
            if prev_line is None:
                prev_line = line
            if not replaced:
                new_lines.append(index_line)
                replaced = True
            continue
        new_lines.append(line)
    if not replaced:
        new_lines.append(index_line)
    return "\n".join(new_lines).rstrip("\n") + "\n", prev_line


def _remove_index_entry(index_text: str, filename: str) -> tuple[str, str | None]:
    if not (index_text or "").strip():
        return index_text, None
    lines = index_text.splitlines()
    kept: list[str] = []
    removed: str | None = None
    for line in lines:
        if _line_matches_file(line, filename):
            if removed is None:
                removed = line
            continue
        kept.append(line)
    out = ("\n".join(kept).rstrip("\n") + "\n") if kept else ""
    return out, removed


def _existing_project_dirs(root: Path) -> list[Path]:
    dirs = [
        d for d in root.iterdir()
        if d.is_dir() and not d.name.startswith(".") and d.name != "skills" and (d / "MEMORY.md").is_file()
    ]
    dirs.sort(key=lambda p: (0 if p.name == GLOBAL_PROJECT else 1, p.name))
    return dirs


def _run_lint_project(root: Path, project: str) -> tuple[bool, list[str], list[str]]:
    """若记忆库自带 memory-lint.py 则运行单项目体检，返回 (ok, errors, warnings)。"""
    lint_script = root / "memory-lint.py"
    if not lint_script.is_file():
        return True, [], []
    try:
        res = subprocess.run(
            [sys.executable, str(lint_script), "--project", project, "--json"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except Exception as exc:
        return False, [f"memory-lint.py 执行异常：{str(exc)[:160]}"], []
    data = None
    with suppress(ValueError):
        data = json.loads(res.stdout or "")
    if isinstance(data, dict):
        errs = [str(e) for e in (data.get("errors") or ())]
        warns = [str(w) for w in (data.get("warnings") or ())]
        return (res.returncode == 0 and not errs), errs, warns
    if res.returncode == 0:
        return True, [], []
    detail = (res.stdout + "\n" + res.stderr).strip()[:240] or f"exit {res.returncode}"
    return False, [f"memory-lint.py 体检失败：{detail}"], []


def _has_git_origin(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def _sync_paths(root: Path, rel_paths: list[str], commit_message: str) -> tuple[bool, str, str]:
    """若记忆库配置了 memory-sync.py 与 Git origin，执行并发安全局部提交推送。

    返回 (synced, sync_detail, sync_warning)。
    """
    sync_script = root / "memory-sync.py"
    if not sync_script.is_file() or not _has_git_origin(root):
        return False, "local_only", ""
    cmd = [sys.executable, str(sync_script), "-m", commit_message]
    for rp in rel_paths:
        cmd.extend(["--path", rp])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except Exception as exc:
        return False, "", f"记忆已落盘但同步脚本执行异常：{str(exc)[:180]}"
    if res.returncode == 0:
        return True, (res.stdout or "").strip() or "已同步并推送", ""
    detail = (res.stderr or res.stdout or "").strip()[:240]
    return False, "", f"记忆已落盘并通过体检，但 Git 同步推送失败：{detail}"


def _restore_snapshot(
    *,
    entry_path: Path,
    index_path: Path,
    project_dir: Path,
    existed: bool,
    prev_raw: str | None,
    prev_index_raw: str | None,
    created_project: bool,
) -> None:
    if existed and prev_raw is not None:
        _atomic_write_text(entry_path, prev_raw)
    elif not existed and entry_path.exists():
        with suppress(OSError):
            entry_path.unlink()
    if prev_index_raw is not None:
        _atomic_write_text(index_path, prev_index_raw)
    elif created_project:
        with suppress(OSError):
            if index_path.exists():
                index_path.unlink()
        with suppress(OSError):
            if project_dir.is_dir() and not any(project_dir.iterdir()):
                project_dir.rmdir()


def list_memory(
    root: Path | None,
    *,
    project: str | None = None,
    query: str | None = None,
    known_repo_projects: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """列出记忆库项目目录、单项目索引或按关键词检索条目。"""
    if not is_available(root):
        return unavailable_result(root)
    assert root is not None
    pdirs = _existing_project_dirs(root)
    projects_summary: list[dict[str, Any]] = []
    for d in pdirs:
        cnt = sum(1 for f in d.glob("*.md") if f.name != "MEMORY.md")
        projects_summary.append({
            "project": d.name,
            "entries": cnt,
            "limit": WARN_GLOBAL_ENTRIES if d.name == GLOBAL_PROJECT else WARN_PROJECT_ENTRIES,
        })
    result: dict[str, Any] = {
        "ok": True,
        "available": True,
        "projects": projects_summary,
    }
    if known_repo_projects:
        existing_names = {row["project"] for row in projects_summary}
        extra_known = sorted({p for p in known_repo_projects if p and p not in existing_names})
        if extra_known:
            result["uninitialized_repo_projects"] = extra_known

    proj_arg = str(project or "").strip()
    if proj_arg:
        proj, err = _validate_project(proj_arg)
        if err or not proj:
            return {"ok": False, "available": True, "error": "invalid_project", "detail": err}
        pdir = root / proj
        idx_path = pdir / "MEMORY.md"
        result["project"] = proj
        if not idx_path.is_file():
            result["exists"] = False
            result["entries"] = []
        else:
            result["exists"] = True
            entries_out: list[dict[str, Any]] = []
            for row in _parse_index_entries(idx_path.read_text(encoding="utf-8")):
                fp = _safe_child(pdir, row["file"])
                size = fp.stat().st_size if (fp and fp.is_file()) else 0
                entries_out.append({
                    "file": row["file"],
                    "title": row["title"],
                    "summary": row["summary"],
                    "bytes": size,
                })
            result["entries"] = entries_out

    q = str(query or "").strip()
    if q:
        q_low = q.lower()
        target_dirs = [root / result["project"]] if (proj_arg and result.get("exists")) else (
            [] if proj_arg else pdirs
        )
        matches: list[dict[str, Any]] = []
        for d in target_dirs:
            if not d.is_dir():
                continue
            idx_map = {
                row["file"]: row
                for row in _parse_index_entries((d / "MEMORY.md").read_text(encoding="utf-8"))
            } if (d / "MEMORY.md").is_file() else {}
            for fp in sorted(d.glob("*.md")):
                if fp.name == "MEMORY.md":
                    continue
                meta = idx_map.get(fp.name) or {"title": fp.stem, "summary": ""}
                hay_idx = f"{d.name} {fp.name} {meta['title']} {meta['summary']}".lower()
                snippet = ""
                matched = q_low in hay_idx
                if not matched:
                    with suppress(OSError):
                        raw = fp.read_text(encoding="utf-8")
                        pos = raw.lower().find(q_low)
                        if pos != -1:
                            matched = True
                            start = max(0, pos - 40)
                            snippet = " ".join(raw[start : pos + len(q) + 80].split())
                if matched:
                    matches.append({
                        "project": d.name,
                        "file": fp.name,
                        "title": meta["title"],
                        "summary": meta["summary"],
                        **({"snippet": snippet} if snippet else {}),
                    })
                    if len(matches) >= MAX_QUERY_MATCHES:
                        break
            if len(matches) >= MAX_QUERY_MATCHES:
                break
        result["query"] = q
        result["matches"] = matches
    return result


def read_memory(root: Path | None, *, project: str, filename: str) -> dict[str, Any]:
    """读取单条记忆的结构化元数据与正文。"""
    if not is_available(root):
        return unavailable_result(root)
    assert root is not None
    proj, err = _validate_project(project)
    if err or not proj:
        return {"ok": False, "available": True, "error": "invalid_project", "detail": err}
    fn, err = _validate_filename(filename)
    if err or not fn:
        return {"ok": False, "available": True, "error": "invalid_filename", "detail": err}
    pdir = root / proj
    if not pdir.is_dir():
        return {"ok": False, "available": True, "error": "not_found", "detail": f"记忆项目 {proj} 不存在。"}
    fp = _safe_child(pdir, fn)
    if not fp or not fp.is_file():
        return {"ok": False, "available": True, "error": "not_found", "detail": f"未找到记忆条目 {proj}/{fn}。"}
    raw = fp.read_text(encoding="utf-8")
    fm, anchors, body = parse_frontmatter(raw)
    truncated = len(body) > MAX_READ_CHARS
    shown_body = body[:MAX_READ_CHARS].rstrip() + "\n…（正文已截断）" if truncated else body
    return {
        "ok": True,
        "available": True,
        "project": proj,
        "file": fn,
        "rel_path": f"{proj}/{fn}",
        "bytes": len(raw.encode("utf-8")),
        "name": (fm or {}).get("name") or fp.stem,
        "description": (fm or {}).get("description") or "",
        "type": (fm or {}).get("type") or "",
        "created_by": (fm or {}).get("created_by") or "",
        "updated_by": (fm or {}).get("updated_by") or "",
        "anchors": anchors,
        "body": shown_body,
        "truncated": truncated,
    }


def save_memory(
    root: Path | None,
    *,
    project: str,
    filename: str,
    title: str,
    summary: str,
    content: str,
    description: str = "",
    entry_type: str = "feedback",
    author: str = "secretary",
    anchors: list[str] | tuple[str, ...] | None = None,
    create_project: bool = False,
    known_repo_projects: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """新增或更新一条长期记忆，维护 MEMORY.md 索引，执行体检并自动同步推送。"""
    if not is_available(root):
        return unavailable_result(root)
    assert root is not None
    proj, err = _validate_project(project)
    if err or not proj:
        return {"ok": False, "available": True, "error": "invalid_project", "detail": err}
    fn, err = _validate_filename(filename)
    if err or not fn:
        return {"ok": False, "available": True, "error": "invalid_filename", "detail": err}
    body_text = str(content or "").strip()
    # 模型偶发把 frontmatter 一并塞进 content，这里自动剥离避免生成重复头部
    if _FRONTMATTER_RE.match(body_text):
        _, _, body_text = parse_frontmatter(body_text)
        body_text = body_text.strip()
    if not body_text:
        return {"ok": False, "available": True, "error": "empty_content", "detail": "记忆正文 content 不能为空。"}
    clean_title = " ".join(str(title or "").split()).strip()
    clean_summary = " ".join(str(summary or "").split()).strip()
    clean_desc = " ".join(str(description or clean_summary or clean_title).split()).strip()
    if not clean_title:
        return {"ok": False, "available": True, "error": "empty_title", "detail": "索引标题 title 不能为空。"}
    if not clean_desc:
        return {"ok": False, "available": True, "error": "empty_description", "detail": "记忆摘要 summary/description 不能为空。"}
    tval = str(entry_type or "feedback").strip().lower()
    if tval not in VALID_TYPES:
        return {
            "ok": False,
            "available": True,
            "error": "invalid_type",
            "detail": f"非法的记忆类型 {tval!r}，仅支持 user / feedback / project / reference。",
        }

    existing_projects = [d.name for d in _existing_project_dirs(root)]
    pdir = root / proj
    idx_path = pdir / "MEMORY.md"
    project_exists = idx_path.is_file()
    if not project_exists and proj != GLOBAL_PROJECT and not create_project and proj not in set(known_repo_projects):
        return {
            "ok": False,
            "available": True,
            "error": "project_not_found",
            "existing_projects": existing_projects,
            "detail": (
                f"记忆库中尚无项目目录 {proj}（已有项目：{'、'.join(existing_projects) or '无'}）。"
                "请先核对真实项目名或向用户确认；确需新建项目目录时再传 create_project=true。"
            ),
        }

    norm_author = normalize_author(author)
    warnings: list[str] = []

    lock = _acquire_write_lock(root)
    try:
        pdir.mkdir(parents=True, exist_ok=True)
        fp = _safe_child(pdir, fn)
        if fp is None:
            return {"ok": False, "available": True, "error": "invalid_filename", "detail": f"非法目标路径：{proj}/{fn}"}

        existed = fp.is_file()
        prev_raw = fp.read_text(encoding="utf-8") if existed else None
        prev_index_raw = idx_path.read_text(encoding="utf-8") if idx_path.is_file() else None
        created_project = not project_exists

        prev_fm, prev_anchors, _ = parse_frontmatter(prev_raw or "") if existed else (None, [], "")
        created_by = normalize_author((prev_fm or {}).get("created_by")) if (existed and (prev_fm or {}).get("created_by")) else norm_author
        final_anchors = _clean_anchors(prev_anchors if anchors is None else anchors)

        rendered = render_entry(
            name=(prev_fm or {}).get("name") or fp.stem,
            description=clean_desc,
            entry_type=tval,
            created_by=created_by,
            updated_by=norm_author,
            body=body_text,
            anchors=final_anchors,
        )
        size_bytes = len(rendered.encode("utf-8"))
        if size_bytes > ERR_ENTRY_BYTES:
            return {
                "ok": False,
                "available": True,
                "error": "entry_too_large",
                "bytes": size_bytes,
                "limit": ERR_ENTRY_BYTES,
                "detail": f"单条记忆体积 {size_bytes} B 超过硬上限 {ERR_ENTRY_BYTES} B，请精简正文至 2KB 以内后重试。",
            }
        if size_bytes > WARN_ENTRY_BYTES:
            warnings.append(f"{proj}/{fn} 体积偏大（{size_bytes} B > {WARN_ENTRY_BYTES} B），建议精简在 2KB 内")

        index_line = _format_index_line(clean_title, fn, clean_summary or clean_desc)
        new_index_text, prev_index_line = _upsert_index_text(prev_index_raw or "", proj, fn, index_line)
        non_empty_idx = [ln for ln in new_index_text.splitlines() if ln.strip()]
        if len(non_empty_idx) > MAX_INDEX_LINES:
            return {
                "ok": False,
                "available": True,
                "error": "index_limit_exceeded",
                "detail": f"{proj}/MEMORY.md 超过 {MAX_INDEX_LINES} 行硬上限，无法继续新增条目。",
            }

        _atomic_write_text(fp, rendered)
        _atomic_write_text(idx_path, new_index_text)
    finally:
        _release_lock(lock)

    lint_ok, lint_errs, lint_warns = _run_lint_project(root, proj)
    if not lint_ok:
        lock = _acquire_write_lock(root)
        try:
            _restore_snapshot(
                entry_path=fp,
                index_path=idx_path,
                project_dir=pdir,
                existed=existed,
                prev_raw=prev_raw,
                prev_index_raw=prev_index_raw,
                created_project=created_project,
            )
        finally:
            _release_lock(lock)
        return {
            "ok": False,
            "available": True,
            "error": "lint_failed",
            "errors": lint_errs,
            "detail": f"记忆体检未通过，已回滚本次写入：{'；'.join(lint_errs[:3])}",
        }
    warnings.extend(w for w in lint_warns if w not in warnings)

    action = "updated" if existed else "created"
    verb = "更新" if existed else "记录"
    commit_msg = f"docs({proj}): 飞书秘书{verb}记忆 {clean_title}"
    synced, sync_detail, sync_warning = _sync_paths(root, [f"{proj}/{fn}", f"{proj}/MEMORY.md"], commit_msg)

    rollback_token = {
        "op": action,
        "memory_root": str(root),
        "project": proj,
        "file": fn,
        "existed": existed,
        "prev_raw": prev_raw,
        "prev_index_line": prev_index_line,
        "created_project": created_project,
        "after_sha256": _sha256_text(rendered),
    }
    return {
        "ok": True,
        "available": True,
        "action": action,
        "project": proj,
        "file": fn,
        "rel_path": f"{proj}/{fn}",
        "title": clean_title,
        "summary": clean_summary or clean_desc,
        "content_preview": body_text[:400].rstrip() + ("…" if len(body_text) > 400 else ""),
        "bytes": size_bytes,
        "synced": synced,
        **({"sync_detail": sync_detail} if sync_detail else {}),
        **({"sync_warning": sync_warning} if sync_warning else {}),
        **({"warnings": warnings} if warnings else {}),
        "rollback_token": rollback_token,
    }


def delete_memory(root: Path | None, *, project: str, filename: str) -> dict[str, Any]:
    """删除单条长期记忆并同步移除 MEMORY.md 索引行。"""
    if not is_available(root):
        return unavailable_result(root)
    assert root is not None
    proj, err = _validate_project(project)
    if err or not proj:
        return {"ok": False, "available": True, "error": "invalid_project", "detail": err}
    fn, err = _validate_filename(filename)
    if err or not fn:
        return {"ok": False, "available": True, "error": "invalid_filename", "detail": err}

    pdir = root / proj
    idx_path = pdir / "MEMORY.md"
    if not pdir.is_dir():
        return {"ok": False, "available": True, "error": "not_found", "detail": f"记忆项目 {proj} 不存在。"}
    fp = _safe_child(pdir, fn)
    if not fp or not fp.is_file():
        return {"ok": False, "available": True, "error": "not_found", "detail": f"未找到记忆条目 {proj}/{fn}。"}

    lock = _acquire_write_lock(root)
    try:
        if not fp.is_file():
            return {"ok": False, "available": True, "error": "not_found", "detail": f"未找到记忆条目 {proj}/{fn}。"}
        prev_raw = fp.read_text(encoding="utf-8")
        prev_index_raw = idx_path.read_text(encoding="utf-8") if idx_path.is_file() else None
        new_index_text, removed_line = _remove_index_entry(prev_index_raw or "", fn)
        fp.unlink()
        if prev_index_raw is not None:
            _atomic_write_text(idx_path, new_index_text)
    finally:
        _release_lock(lock)

    lint_ok, lint_errs, lint_warns = _run_lint_project(root, proj)
    if not lint_ok:
        lock = _acquire_write_lock(root)
        try:
            _restore_snapshot(
                entry_path=fp,
                index_path=idx_path,
                project_dir=pdir,
                existed=True,
                prev_raw=prev_raw,
                prev_index_raw=prev_index_raw,
                created_project=False,
            )
        finally:
            _release_lock(lock)
        return {
            "ok": False,
            "available": True,
            "error": "lint_failed",
            "errors": lint_errs,
            "detail": f"删除后记忆体检未通过，已回滚：{'；'.join(lint_errs[:3])}",
        }

    commit_msg = f"docs({proj}): 飞书秘书删除记忆 {fn[:-3]}"
    synced, sync_detail, sync_warning = _sync_paths(root, [f"{proj}/{fn}", f"{proj}/MEMORY.md"], commit_msg)

    rollback_token = {
        "op": "deleted",
        "memory_root": str(root),
        "project": proj,
        "file": fn,
        "existed": True,
        "prev_raw": prev_raw,
        "prev_index_line": removed_line,
        "created_project": False,
        "after_sha256": "",
    }
    return {
        "ok": True,
        "available": True,
        "action": "deleted",
        "project": proj,
        "file": fn,
        "rel_path": f"{proj}/{fn}",
        "synced": synced,
        **({"sync_detail": sync_detail} if sync_detail else {}),
        **({"sync_warning": sync_warning} if sync_warning else {}),
        **({"warnings": lint_warns} if lint_warns else {}),
        "rollback_token": rollback_token,
    }


def rollback_memory_change(item: dict[str, Any]) -> tuple[bool, str]:
    """飞书消息被撤回时回滚刚才的记忆写入/更新/删除。返回 (done, message_line)。"""
    raw_root = str(item.get("memory_root") or "").strip()
    root = Path(raw_root).expanduser() if raw_root else resolve_memory_root()
    proj, err_p = _validate_project(item.get("project"))
    fn, err_f = _validate_filename(item.get("file"))
    if not root or not is_available(root) or err_p or err_f or not proj or not fn:
        return True, f"记忆 {item.get('project')}/{item.get('file')}：记忆库当前不可用，未自动回滚。"

    pdir = root / proj
    idx_path = pdir / "MEMORY.md"
    fp = _safe_child(pdir, fn)
    if fp is None:
        return True, f"记忆 {proj}/{fn}：路径异常，未自动回滚。"

    op = str(item.get("op") or "created")
    expected_sha = str(item.get("after_sha256") or "")
    prev_raw = item.get("prev_raw")
    prev_index_line = item.get("prev_index_line")
    created_project = bool(item.get("created_project"))

    lock = _acquire_write_lock(root)
    try:
        if op in ("created", "updated"):
            if not fp.is_file():
                return True, f"记忆 `{proj}/{fn}`：文件已被移除，无需回滚。"
            cur_sha = _sha256_text(fp.read_text(encoding="utf-8"))
            if expected_sha and cur_sha != expected_sha:
                return True, f"记忆 `{proj}/{fn}`：写入后已有其他修改，未自动覆盖，请手动核对。"
            cur_idx = idx_path.read_text(encoding="utf-8") if idx_path.is_file() else ""
            if op == "created":
                fp.unlink()
                new_idx, _ = _remove_index_entry(cur_idx, fn)
                other_entries = [f for f in pdir.glob("*.md") if f.name != "MEMORY.md"]
                if created_project and not other_entries:
                    with suppress(OSError):
                        idx_path.unlink()
                    with suppress(OSError):
                        if not any(pdir.iterdir()):
                            pdir.rmdir()
                elif idx_path.is_file():
                    _atomic_write_text(idx_path, new_idx)
            else:
                if prev_raw is None:
                    return True, f"记忆 `{proj}/{fn}`：缺少回滚快照，请手动核对。"
                _atomic_write_text(fp, str(prev_raw))
                if prev_index_line and idx_path.is_file():
                    new_idx, _ = _upsert_index_text(cur_idx, proj, fn, str(prev_index_line))
                    _atomic_write_text(idx_path, new_idx)
        elif op == "deleted":
            if fp.is_file():
                return True, f"记忆 `{proj}/{fn}`：删除后已有新文件写入，未自动覆盖，请手动核对。"
            if prev_raw is None:
                return True, f"记忆 `{proj}/{fn}`：缺少恢复快照，请手动恢复。"
            pdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(fp, str(prev_raw))
            cur_idx = idx_path.read_text(encoding="utf-8") if idx_path.is_file() else ""
            restore_line = str(prev_index_line or _format_index_line(fp.stem, fn, ""))
            new_idx, _ = _upsert_index_text(cur_idx, proj, fn, restore_line)
            _atomic_write_text(idx_path, new_idx)
        else:
            return True, f"记忆 `{proj}/{fn}`：未知操作类型，未自动回滚。"
    finally:
        _release_lock(lock)

    commit_msg = f"docs({proj}): 撤回飞书消息自动回滚记忆 {fn[:-3]}"
    _, _, sync_warning = _sync_paths(root, [f"{proj}/{fn}", f"{proj}/MEMORY.md"], commit_msg)
    action_label = {"created": "删除刚才新建的记忆", "updated": "恢复更新前的记忆内容", "deleted": "恢复刚才删除的记忆"}.get(op, "回滚记忆变更")
    suffix = f"（{sync_warning}）" if sync_warning else ""
    return True, f"记忆 `{proj}/{fn}`：已自动{action_label}。{suffix}"


def record_memory_counterexample(
    root: Path | None,
    *,
    project: str,
    filename: str,
    evidence: str,
    reason: str,
    author: str = "retrospect",
    sync: bool = True,
) -> dict[str, Any]:
    """仅在收到明确纠偏/返工/撤回证据且指向该条记忆时，追加一条带证据的反例边界（不因低提及次数自动删改记忆）。"""
    if not is_available(root):
        return unavailable_result(root)
    assert root is not None
    proj, err = _validate_project(project)
    if err or not proj:
        return {"ok": False, "available": True, "error": "invalid_project", "detail": err}
    fn, err = _validate_filename(filename)
    if err or not fn:
        return {"ok": False, "available": True, "error": "invalid_filename", "detail": err}
    ev_clean = " ".join(str(evidence or "").split()).strip()[:200]
    rsn_clean = " ".join(str(reason or "").split()).strip()[:240]
    if not ev_clean or not rsn_clean:
        return {
            "ok": False,
            "available": True,
            "error": "missing_evidence",
            "detail": "记录记忆反例必须同时提供具体证据（如 issue/commit/撤回标识）与反例原因。",
        }

    pdir = root / proj
    fp = _safe_child(pdir, fn)
    if not pdir.is_dir() or not fp or not fp.is_file():
        return {"ok": False, "available": True, "error": "not_found", "detail": f"未找到记忆条目 {proj}/{fn}。"}

    date_s = time.strftime("%Y-%m-%d")
    bullet = f"- {date_s} [{ev_clean}] {rsn_clean}"
    section_hdr = "## 反例与适用边界"

    lock = _acquire_write_lock(root)
    try:
        prev_raw = fp.read_text(encoding="utf-8")
        if ev_clean in prev_raw and rsn_clean in prev_raw:
            return {"ok": True, "available": True, "action": "unchanged", "project": proj, "file": fn}
        if section_hdr in prev_raw:
            new_raw = prev_raw.rstrip() + "\n" + bullet + "\n"
        else:
            new_raw = prev_raw.rstrip() + f"\n\n{section_hdr}\n\n{bullet}\n"
        norm_author = normalize_author(author)
        new_raw = re.sub(
            r"(?m)^(\s*updated_by:\s*).+$",
            rf"\g<1>{norm_author}",
            new_raw,
            count=1,
        )
        size_bytes = len(new_raw.encode("utf-8"))
        if size_bytes > ERR_ENTRY_BYTES:
            return {
                "ok": False,
                "available": True,
                "error": "entry_too_large",
                "detail": f"追加反例后超过 {ERR_ENTRY_BYTES} 字节上限（{size_bytes}B），请先整理压缩该记忆条目。",
            }
        _atomic_write_text(fp, new_raw)
    finally:
        _release_lock(lock)

    lint_ok, lint_errs, lint_warns = _run_lint_project(root, proj)
    if not lint_ok:
        lock = _acquire_write_lock(root)
        try:
            _atomic_write_text(fp, prev_raw)
        finally:
            _release_lock(lock)
        return {
            "ok": False,
            "available": True,
            "error": "lint_failed",
            "errors": lint_errs,
            "detail": f"追加反例后记忆体检未通过，已回滚：{'；'.join(lint_errs[:3])}",
        }

    synced, sync_detail, sync_warning = (
        _sync_paths(root, [f"{proj}/{fn}"], f"docs({proj}): 记录记忆反例边界 {fn[:-3]}")
        if sync else (False, "", "")
    )
    return {
        "ok": True,
        "available": True,
        "action": "counterexample_added",
        "project": proj,
        "file": fn,
        "bullet": bullet,
        "bytes": size_bytes,
        "synced": synced,
        **({"sync_detail": sync_detail} if sync_detail else {}),
        **({"sync_warning": sync_warning} if sync_warning else {}),
        **({"warnings": lint_warns} if lint_warns else {}),
    }
