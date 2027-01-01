#!/usr/bin/env python3
"""团队共享项目记忆仓（~/.agents/team-memory）内网 GitLab 多人自动同步器。

职责边界：
- 仅同步项目层记忆（<项目>/MEMORY.md 与 <项目>/*.md），严格拦截 _global/、本机状态与框架脚本；
- 严禁同步至 GitHub（公开 GitHub 克隆 team-up 时 auto-init 静默跳过）；
- 多人并发安全：基于共同祖先（base / remote / local）做三方确定性语义合并，
  MEMORY.md 索引按存活条目自动重建合并（多人并发新增 0 冲突），单条正文优先 git merge-file 无冲突行级合并，
  极少数同行冲突保留远端并落合规冲突副本，绝不卡死同步；
- 推送前对变动项目执行结构体检，拒绝将损坏索引或超限条目推给团队。

用法：
  python3 ~/.hwf/scripts/team_memory_sync.py init <gitlab-remote-url> [--host <gitlab-host>]
  python3 ~/.hwf/scripts/team_memory_sync.py auto-init [--runtime ~/.hwf]
  python3 ~/.hwf/scripts/team_memory_sync.py pull [--min-interval 60]
  python3 ~/.hwf/scripts/team_memory_sync.py push [-m "说明"]
  python3 ~/.hwf/scripts/team_memory_sync.py sync [-m "说明"] [--min-interval 0]
  python3 ~/.hwf/scripts/team_memory_sync.py status [--json]
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

from hwf_core.io import (
    atomic_write_json,
    atomic_write_text,
    file_lock,
    hwf_home,
    iso_local,
    norm_relpath,
    parse_iso_ts,
    read_json_dict,
)
from hwf_core import memory as MEM
from hwf_core.proc import parse_git_remote

SYNC_META_FILENAME = MEM.TEAM_SYNC_META_FILENAME
SYNC_LOCK_FILENAME = ".team-memory-sync.lock"
DEFAULT_BRANCH = "main"
DEFAULT_SYNC_INTERVAL_S = 300
MAX_PUSH_ATTEMPTS = 3
ROOT_TRACKED_FILES = frozenset({".gitignore", "README.md"})
GITIGNORE_TEMPLATE = """# 由 team-up team_memory_sync.py 自动生成：仅同步项目层记忆（严禁同步 _global/、本机状态与框架脚本）
*
!README.md
!*/
!*/*.md
_global/
_global/**
skills/
skills/**
.*/
.*
!.gitignore
*/*/.dream.lock
"""
README_TEMPLATE = """# team-memory：团队共享项目记忆仓（仅内网 GitLab）

本仓库由 `team-up` 的 `scripts/team_memory_sync.py` 自动维护，用于在多台机器与多位成员之间自动同步**项目层长期记忆**（`<项目>/MEMORY.md` 与 `<项目>/*.md`）。

- **仅同步项目层**：个人跨项目层 `_global/`、本机同步状态与个人私有项目留在本机 `~/.agents/memory/`，绝不进入本仓库。
- **严禁同步 GitHub**：同步器与 `.gitignore` 双重白名单拦截 GitHub 远端及非项目目录。
- **多人并发语义合并**：多人同时向同一项目新增/修改记忆时，`MEMORY.md` 索引自动重建合并，避免普通 rebase 冲突卡死。
"""


class MemorySyncError(RuntimeError):
    """团队项目记忆同步一般错误（网络/命令/校验异常）。"""


class MemorySyncSecurityError(MemorySyncError):
    """安全红线拦截（如目标远端指向 GitHub 或试图同步 _global/）。"""


def is_forbidden_host(host: str) -> bool:
    """硬拦截 GitHub 及其子域名，确保团队项目记忆绝不共享到 GitHub。"""
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return True
    return h == "github.com" or h.endswith(".github.com") or h.startswith("github.")


def _normalize_hosts(hosts: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in hosts:
        h = str(raw or "").strip().lower().rstrip(".")
        if not h:
            continue
        if is_forbidden_host(h):
            raise MemorySyncSecurityError(f"禁止将 {h} 加入团队项目记忆同步白名单（严禁同步 GitHub）")
        if h not in out:
            out.append(h)
    return out


def _safe_parse_remote(remote_url: str) -> Optional[tuple[str, str]]:
    try:
        return parse_git_remote(remote_url)
    except ValueError:
        return None


def validate_sync_remote(
    remote_url: str,
    *,
    allowed_hosts: Optional[Sequence[str]] = None,
    allow_local_remote: bool = False,
) -> tuple[str, str]:
    """校验同步远端 URL：严禁 GitHub，必须命中白名单内网 GitLab 域名。返回 (host, project)。"""
    raw = str(remote_url or "").strip()
    if not raw:
        raise MemorySyncSecurityError("同步远端地址不能为空")
    if "github.com" in raw.lower():
        raise MemorySyncSecurityError(f"安全拦截：禁止将团队项目记忆同步到 GitHub（{raw}）")
    if allow_local_remote and (raw.startswith("/") or raw.startswith("file://")):
        hosts = _normalize_hosts(allowed_hosts or ())
        if not hosts:
            raise MemorySyncSecurityError("本地测试远端必须显式提供 allowed_hosts")
        return hosts[0], Path(raw.removeprefix("file://")).stem
    parsed = _safe_parse_remote(raw)
    if not parsed:
        raise MemorySyncSecurityError(f"无法解析同步远端 Git 地址（仅支持标准 SSH/HTTPS GitLab 地址）：{raw}")
    host, project = parsed[0].lower(), parsed[1].strip("/")
    if is_forbidden_host(host):
        raise MemorySyncSecurityError(f"安全拦截：禁止将团队项目记忆同步到 {host}")
    if allowed_hosts:
        allow_set = set(_normalize_hosts(allowed_hosts))
        if host not in allow_set:
            raise MemorySyncSecurityError(
                f"安全拦截：远端域名 {host} 不在允许的 GitLab 白名单中（允许：{', '.join(sorted(allow_set))}）"
            )
    return host, project


def is_shareable_relpath(relpath: str) -> bool:
    """代码层白名单：仅允许 .gitignore / README.md 及 <project>/MEMORY.md、<project>/<entry>.md；严禁 _global/。"""
    norm = norm_relpath(relpath)
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    if norm in ROOT_TRACKED_FILES:
        return True
    parts = norm.split("/")
    if len(parts) != 2:
        return False
    proj, fname = parts
    if proj == MEM.GLOBAL_PROJECT or proj in MEM.RESERVED_NAMES or proj.startswith("."):
        return False
    if not MEM._PROJECT_RE.fullmatch(proj):
        return False
    if fname == "MEMORY.md":
        return True
    if fname.startswith(".") or not fname.lower().endswith(".md"):
        return False
    return bool(MEM._FILENAME_RE.fullmatch(fname))


def _is_entry_relpath(relpath: str) -> bool:
    norm = norm_relpath(relpath)
    if not is_shareable_relpath(norm) or norm in ROOT_TRACKED_FILES:
        return False
    return not norm.endswith("/MEMORY.md")


def _is_index_relpath(relpath: str) -> bool:
    norm = norm_relpath(relpath)
    return is_shareable_relpath(norm) and norm.endswith("/MEMORY.md")


def _git(
    repo: Path,
    *args: str,
    timeout: int = 30,
    runner: Callable[..., Any] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    return runner(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _must_git(
    repo: Path,
    *args: str,
    timeout: int = 30,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    r = _git(repo, *args, timeout=timeout, runner=runner)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        raise MemorySyncError(f"git {' '.join(args)} 失败：{detail}")
    return (r.stdout or "").strip()


def _ensure_git_identity(root: Path, *, runner: Callable[..., Any] = subprocess.run) -> None:
    if not _git(root, "config", "user.name", runner=runner).stdout.strip():
        _git(root, "config", "user.name", "team-up-memory-sync", runner=runner)
    if not _git(root, "config", "user.email", runner=runner).stdout.strip():
        _git(root, "config", "user.email", "team-memory-sync@team-up.local", runner=runner)


def _verify_repo_remotes(
    root: Path,
    *,
    allowed_hosts: Sequence[str],
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """每次拉取/推送前核对仓库全部 remote，阻断任何指向 GitHub 或非白名单域名的远端。"""
    r = _git(root, "remote", runner=runner)
    if r.returncode != 0:
        raise MemorySyncError("无法读取团队项目记忆仓 remote 列表")
    remotes = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    origin_url = ""
    for name in remotes:
        if name.lower() == "github" or "github" in name.lower():
            raise MemorySyncSecurityError(f"安全拦截：团队项目记忆仓存在禁止的远端名 {name!r}")
        u = _must_git(root, "remote", "get-url", name, runner=runner)
        validate_sync_remote(u, allowed_hosts=allowed_hosts, allow_local_remote=allow_local_remote)
        if name == "origin":
            origin_url = u
    if not origin_url:
        raise MemorySyncError("团队项目记忆仓缺少 origin 远端，请先执行 team_memory_sync.py init <url>")
    return origin_url


def _meta_path(root: Path) -> Path:
    return root / SYNC_META_FILENAME


def _load_meta(root: Path) -> dict[str, Any]:
    return read_json_dict(_meta_path(root)) if _meta_path(root).is_file() else {}


def _save_meta(root: Path, meta: Mapping[str, Any]) -> None:
    atomic_write_json(_meta_path(root), dict(meta))


def _ts_key(raw: Any) -> float:
    return float(parse_iso_ts(raw) or 0.0)


def _default_config_hosts(runtime: Optional[Path] = None) -> list[str]:
    cfg_p = (runtime or hwf_home()) / "gitlab-inbox.config.json"
    if not cfg_p.is_file():
        return []
    host = str(read_json_dict(cfg_p).get("host") or "").strip().lower()
    if host and not is_forbidden_host(host):
        return [host]
    return []


def _effective_allowed_hosts(root: Path, explicit: Optional[Sequence[str]] = None) -> list[str]:
    if explicit:
        return _normalize_hosts(explicit)
    meta = _load_meta(root)
    if isinstance(meta.get("allowed_hosts"), list) and meta["allowed_hosts"]:
        return _normalize_hosts(meta["allowed_hosts"])
    r = _git(root, "remote", "get-url", "origin")
    if r.returncode == 0 and r.stdout.strip():
        parsed = _safe_parse_remote(r.stdout.strip())
        if parsed and not is_forbidden_host(parsed[0]):
            return [parsed[0].lower()]
    return _default_config_hosts()


def _ensure_root_files(root: Path) -> None:
    gi = root / ".gitignore"
    if not gi.is_file() or gi.read_text(encoding="utf-8", errors="replace") != GITIGNORE_TEMPLATE:
        atomic_write_text(gi, GITIGNORE_TEMPLATE)
    rm = root / "README.md"
    if not rm.is_file():
        atomic_write_text(rm, README_TEMPLATE)


def _remote_ref_exists(root: Path, branch: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    return _git(root, "rev-parse", "--verify", f"refs/remotes/origin/{branch}", runner=runner).returncode == 0


def _local_head_exists(root: Path, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    return _git(root, "rev-parse", "--verify", "HEAD", runner=runner).returncode == 0


def _collect_local_project_files(root: Path) -> dict[str, str]:
    """扫描磁盘上所有符合白名单的项目记忆文件（不含 _global/ 与根元数据）。"""
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for pdir in sorted(root.iterdir()):
        if not pdir.is_dir():
            continue
        proj = pdir.name
        if proj == MEM.GLOBAL_PROJECT or proj in MEM.RESERVED_NAMES or proj.startswith("."):
            continue
        if not MEM._PROJECT_RE.fullmatch(proj):
            continue
        for fp in sorted(pdir.glob("*.md")):
            if not fp.is_file():
                continue
            rel = f"{proj}/{fp.name}"
            if is_shareable_relpath(rel):
                out[rel] = fp.read_text(encoding="utf-8", errors="replace")
    return out


def _collect_git_ref_project_files(
    root: Path,
    ref: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, str]:
    """从指定 git ref 快照读取所有符合白名单的项目记忆文件。"""
    ls = _git(root, "ls-tree", "-r", "--name-only", ref, runner=runner)
    if ls.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for raw in ls.stdout.splitlines():
        rel = norm_relpath(raw)
        if not rel or rel in ROOT_TRACKED_FILES or not is_shareable_relpath(rel):
            continue
        blob = _git(root, "show", f"{ref}:{rel}", runner=runner)
        if blob.returncode == 0:
            out[rel] = blob.stdout
    return out


def _merge_text_three_way(base_txt: str, remote_txt: str, local_txt: str) -> tuple[bool, str]:
    """调用 git merge-file 对同一条记忆正文尝试三方无冲突行级合并。返回 (clean, merged_text)。"""
    with tempfile.TemporaryDirectory(prefix="hwf-mem-merge-") as td:
        tdir = Path(td)
        f_local = tdir / "local.md"
        f_base = tdir / "base.md"
        f_remote = tdir / "remote.md"
        f_local.write_text(local_txt, encoding="utf-8")
        f_base.write_text(base_txt, encoding="utf-8")
        f_remote.write_text(remote_txt, encoding="utf-8")
        res = subprocess.run(
            ["git", "merge-file", "-p", str(f_local), str(f_base), str(f_remote)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0:
            return True, res.stdout
        return False, ""


def _build_conflict_copy(
    orig_filename: str,
    local_text: str,
    *,
    date_tag: str = "",
) -> tuple[str, str, str]:
    """为极少数同文件同行冲突生成合规的冲突副本文件名、正文与标题，保证 100% 通过静态体检。"""
    day = date_tag or time.strftime("%Y%m%d")
    h6 = hashlib.sha256(local_text.encode("utf-8")).hexdigest()[:6]
    stem = orig_filename[:-3] if orig_filename.lower().endswith(".md") else orig_filename
    max_stem = max(8, 95 - len(f"--conflict-{day}-{h6}.md"))
    conflict_fn = f"{stem[:max_stem]}--conflict-{day}-{h6}.md"

    fm, anchors, body = MEM.parse_frontmatter(local_text)
    notice = (
        f"> [!WARNING] 多人并发修改冲突副本（原文件：`{orig_filename}`，日期：{day}）。"
        "远端版本已保留在原文件，请核对合并后删除本副本。"
    )
    merged_body = f"{notice}\n\n{body}".strip() if body else notice
    name = conflict_fn[:-3]
    desc = str((fm or {}).get("description") or f"与 {orig_filename} 并发修改待合并")
    entry_type = str((fm or {}).get("type") or "project")
    if entry_type not in MEM.VALID_TYPES:
        entry_type = "project"
    created_by = MEM.normalize_author((fm or {}).get("created_by") or "sync")
    updated_by = MEM.normalize_author((fm or {}).get("updated_by") or created_by)

    rendered = MEM.render_entry(
        name=name,
        description=desc,
        entry_type=entry_type,
        created_by=created_by,
        updated_by=updated_by,
        body=merged_body,
        anchors=anchors,
    )
    # 严控硬上限，防止加提示头后恰好超 6144 B 导致体检失败
    while len(rendered.encode("utf-8")) > MEM.ERR_ENTRY_BYTES and len(merged_body) > 200:
        merged_body = merged_body[: len(merged_body) - 300].rstrip() + "\n…（冲突副本超长已截断）"
        rendered = MEM.render_entry(
            name=name,
            description=desc,
            entry_type=entry_type,
            created_by=created_by,
            updated_by=updated_by,
            body=merged_body,
            anchors=anchors,
        )
    title = f"冲突副本：{stem[:36]}"
    return conflict_fn, rendered, title


def _parse_index_structure(index_text: str, project: str) -> tuple[list[str], list[str], dict[str, str]]:
    """解析 MEMORY.md 为 (header_lines, ordered_files, file_to_line)。"""
    headers: list[str] = []
    order: list[str] = []
    mapping: dict[str, str] = {}
    seen_item = False
    for raw_line in (index_text or "").splitlines():
        s = raw_line.strip()
        if not s:
            continue
        m = MEM._LINK_RE.search(s)
        if m:
            seen_item = True
            fn = m.group(1).strip()
            if fn not in mapping:
                order.append(fn)
                mapping[fn] = raw_line
        elif not seen_item:
            headers.append(raw_line)
    if not headers:
        headers = [f"# {project} Memory"]
    return headers, order, mapping


def _fallback_index_line_from_entry(filename: str, content: str) -> str:
    fm, _, _ = MEM.parse_frontmatter(content)
    title = str((fm or {}).get("name") or filename[:-3])
    summary = str((fm or {}).get("description") or "")
    return MEM._format_index_line(title, filename, summary)


def _merge_project_index(
    project: str,
    surviving_entries: Mapping[str, str],
    entry_winner: Mapping[str, str],
    base_idx: Optional[str],
    remote_idx: Optional[str],
    local_idx: Optional[str],
    conflict_titles: Mapping[str, tuple[str, str]],
) -> str:
    """按存活条目集合结构化三方合并 MEMORY.md，确保多人并发新增不同条目 0 冲突且 1:1 匹配。"""
    b_hdr, _, b_map = _parse_index_structure(base_idx or "", project)
    r_hdr, r_order, r_map = _parse_index_structure(remote_idx or "", project)
    l_hdr, l_order, l_map = _parse_index_structure(local_idx or "", project)

    headers = r_hdr if remote_idx else (l_hdr if local_idx else b_hdr)
    if not headers:
        headers = [f"# {project} Memory"]

    ordered_files: list[str] = []
    seen: set[str] = set()
    for seq in (r_order, l_order, sorted(surviving_entries)):
        for fn in seq:
            if fn in surviving_entries and fn not in seen:
                seen.add(fn)
                ordered_files.append(fn)

    lines: list[str] = list(headers)
    if ordered_files:
        lines.append("")
    for fn in ordered_files:
        if fn in conflict_titles:
            orig_fn, c_title = conflict_titles[fn]
            lines.append(MEM._format_index_line(c_title, fn, f"与 {orig_fn} 并发修改待合并"))
            continue
        b_ln = b_map.get(fn)
        r_ln = r_map.get(fn)
        l_ln = l_map.get(fn)
        chosen: Optional[str] = None
        if l_ln == r_ln and l_ln:
            chosen = l_ln
        elif l_ln == b_ln and r_ln:
            chosen = r_ln
        elif r_ln == b_ln and l_ln:
            chosen = l_ln
        else:
            winner = entry_winner.get(fn, "local")
            chosen = (l_ln or r_ln) if winner == "local" else (r_ln or l_ln)
        if not chosen:
            chosen = _fallback_index_line_from_entry(fn, surviving_entries[fn])
        lines.append(chosen)

    return "\n".join(lines).rstrip("\n") + "\n"


def merge_team_memory_trees(
    base_files: Mapping[str, str],
    remote_files: Mapping[str, str],
    local_files: Mapping[str, str],
    *,
    date_tag: str = "",
) -> tuple[dict[str, str], list[dict[str, str]]]:
    """三方确定性语义合并团队项目记忆文件树。

    返回 (merged_files, conflicts)，其中 merged_files 仅包含白名单项目文件（<proj>/MEMORY.md 与 <proj>/*.md）。
    """
    all_projects = sorted({
        rel.split("/", 1)[0]
        for mp in (base_files, remote_files, local_files)
        for rel in mp
        if "/" in rel and is_shareable_relpath(rel)
    })

    merged: dict[str, str] = {}
    conflicts: list[dict[str, str]] = []

    for proj in all_projects:
        entry_names = sorted({
            rel.split("/", 1)[1]
            for mp in (base_files, remote_files, local_files)
            for rel in mp
            if rel.startswith(f"{proj}/") and _is_entry_relpath(rel)
        })

        surviving: dict[str, str] = {}
        winner: dict[str, str] = {}
        conflict_titles: dict[str, tuple[str, str]] = {}

        for fn in entry_names:
            rel = f"{proj}/{fn}"
            b_txt = base_files.get(rel)
            r_txt = remote_files.get(rel)
            l_txt = local_files.get(rel)

            if l_txt == r_txt:
                if l_txt is not None:
                    surviving[fn] = l_txt
                    winner[fn] = "remote"
                continue
            if l_txt == b_txt:
                # 本地未改，完整采纳远端（含远端删除，绝不复活）
                if r_txt is not None:
                    surviving[fn] = r_txt
                    winner[fn] = "remote"
                continue
            if r_txt == b_txt:
                # 远端未改，完整采纳本地（含本地删除）
                if l_txt is not None:
                    surviving[fn] = l_txt
                    winner[fn] = "local"
                continue

            # 双方相对 base 均有变动且结果不同
            if r_txt is None and l_txt is not None:
                # 一方删除、另一方修改：保留修改避免静默丢数据
                surviving[fn] = l_txt
                winner[fn] = "local"
                continue
            if l_txt is None and r_txt is not None:
                surviving[fn] = r_txt
                winner[fn] = "remote"
                continue

            assert r_txt is not None and l_txt is not None
            clean, line_merged = _merge_text_three_way(b_txt or "", r_txt, l_txt)
            if clean and line_merged:
                surviving[fn] = line_merged
                winner[fn] = "local"
                continue

            # 极少数真实同行冲突：保留远端，本地改动另存为合规冲突副本
            surviving[fn] = r_txt
            winner[fn] = "remote"
            c_fn, c_body, c_title = _build_conflict_copy(fn, l_txt, date_tag=date_tag)
            surviving[c_fn] = c_body
            winner[c_fn] = "local"
            conflict_titles[c_fn] = (fn, c_title)
            conflicts.append({
                "project": proj,
                "original": f"{proj}/{fn}",
                "conflict_copy": f"{proj}/{c_fn}",
            })

        idx_rel = f"{proj}/MEMORY.md"
        b_idx = base_files.get(idx_rel)
        r_idx = remote_files.get(idx_rel)
        l_idx = local_files.get(idx_rel)

        # 若项目仍有存活条目，或原本就是合法空索引且未被任一方删除，则重建合规 MEMORY.md
        if surviving:
            for fn, content in surviving.items():
                merged[f"{proj}/{fn}"] = content
            merged[idx_rel] = _merge_project_index(
                proj, surviving, winner, b_idx, r_idx, l_idx, conflict_titles,
            )
        elif (r_idx is not None and l_idx is not None) or (b_idx is None and (r_idx is not None or l_idx is not None)):
            # 允许保留显式新建的空项目索引，但若某方明确删了项目目录则不复活
            kept_idx = l_idx if (r_idx == b_idx and l_idx is not None) else (r_idx or l_idx)
            if kept_idx is not None:
                merged[idx_rel] = kept_idx

    return merged, conflicts


def _write_merged_tree(root: Path, existing_shareable: Iterable[str], merged_files: Mapping[str, str]) -> bool:
    """将合并后的白名单文件集原子落盘，清理已被删除的白名单文件与空项目目录；返回相对磁盘是否发生变化。"""
    changed = False
    to_remove = sorted(set(existing_shareable) - set(merged_files))
    for rel in to_remove:
        if not is_shareable_relpath(rel) or rel in ROOT_TRACKED_FILES:
            continue
        target = root / rel
        if target.is_file():
            target.unlink()
            changed = True
        pdir = target.parent
        if pdir != root and pdir.is_dir():
            with suppress(OSError):
                if not any(pdir.iterdir()):
                    pdir.rmdir()

    for rel, content in sorted(merged_files.items()):
        if not is_shareable_relpath(rel) or rel in ROOT_TRACKED_FILES:
            continue
        target = root / rel
        cur = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        if cur != content:
            atomic_write_text(target, content)
            changed = True
    return changed


def _merge_remote_into_local(
    root: Path,
    branch: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[bool, list[dict[str, str]]]:
    """将 origin/<branch> 三方语义合并到本地工作区，不伤未跟踪本机状态文件。返回 (changed, conflicts)。"""
    remote_ref = f"refs/remotes/origin/{branch}"
    if not _remote_ref_exists(root, branch, runner=runner):
        return False, []

    local_files = _collect_local_project_files(root)
    remote_files = _collect_git_ref_project_files(root, remote_ref, runner=runner)

    if not _local_head_exists(root, runner=runner):
        base_files: dict[str, str] = {}
        _must_git(root, "checkout", "-f", "-B", branch, remote_ref, runner=runner)
    else:
        r_sha = _must_git(root, "rev-parse", remote_ref, runner=runner)
        l_sha = _must_git(root, "rev-parse", "HEAD", runner=runner)
        if r_sha == l_sha:
            return False, []
        if _git(root, "merge-base", "--is-ancestor", r_sha, l_sha, runner=runner).returncode == 0:
            # 远端已是本地祖先，本地严格领先，绝不拿旧远端反向覆盖本地改动
            return False, []
        mb = _git(root, "merge-base", l_sha, r_sha, runner=runner)
        base_sha = mb.stdout.strip() if mb.returncode == 0 else ""
        base_files = _collect_git_ref_project_files(root, base_sha, runner=runner) if base_sha else {}
        _must_git(root, "reset", "--hard", remote_ref, runner=runner)

    merged_files, conflicts = merge_team_memory_trees(base_files, remote_files, local_files)
    _write_merged_tree(root, set(local_files) | set(remote_files), merged_files)
    _ensure_root_files(root)
    changed = (merged_files != local_files)
    return changed, conflicts


def _validate_all_projects(root: Path) -> tuple[bool, list[str]]:
    """推送前校验所有项目目录结构健康，拒绝将损坏索引/超限文件推给全团队。"""
    if (root / MEM.GLOBAL_PROJECT).exists():
        # 仅阻止 _global 进入团队仓跟踪，若误建则直接报错提醒
        if any((root / MEM.GLOBAL_PROJECT).glob("*.md")):
            return False, ["团队项目记忆仓禁止存放 _global/，请迁回个人记忆库 ~/.agents/memory/_global/"]
    all_errors: list[str] = []
    for pdir in sorted(root.iterdir()):
        if not pdir.is_dir() or pdir.name.startswith(".") or pdir.name in MEM.RESERVED_NAMES:
            continue
        if not (pdir / "MEMORY.md").is_file():
            # 若存在孤立 .md 但缺 MEMORY.md，也要拦下
            orphan_mds = [f.name for f in pdir.glob("*.md")]
            if orphan_mds:
                all_errors.append(f"{pdir.name} 存在未建索引的记忆文件（缺 MEMORY.md）：{', '.join(orphan_mds[:3])}")
            continue
        ok, errs, _ = MEM.validate_project_entries(root, pdir.name)
        if not ok:
            all_errors.extend(errs)
    return (not all_errors), all_errors


def _stage_allowlisted(root: Path, *, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    """仅暂存白名单内文件（.gitignore、README.md、<proj>/*.md），二次拦截任何 _global/ 或非白名单路径。"""
    _ensure_root_files(root)
    # 收集工作区已有白名单路径 + 历史已跟踪路径（以便暂存合法删除）
    to_stage: set[str] = set()
    for fname in ROOT_TRACKED_FILES:
        if (root / fname).is_file():
            to_stage.add(fname)
    for rel in _collect_local_project_files(root):
        to_stage.add(rel)
    if _local_head_exists(root, runner=runner):
        ls = _git(root, "ls-tree", "-r", "--name-only", "HEAD", runner=runner)
        if ls.returncode == 0:
            for raw in ls.stdout.splitlines():
                rel = norm_relpath(raw)
                if rel and is_shareable_relpath(rel):
                    to_stage.add(rel)

    if to_stage:
        _must_git(root, "add", "-A", "--", *sorted(to_stage), runner=runner)

    diff = _git(root, "diff", "--cached", "--name-only", runner=runner)
    staged = [norm_relpath(ln) for ln in (diff.stdout or "").splitlines() if ln.strip()]
    bad = [p for p in staged if not is_shareable_relpath(p)]
    if bad:
        _git(root, "reset", "-q", runner=runner)
        raise MemorySyncSecurityError(f"安全拦截：检测到非白名单文件企图入库团队项目记忆仓：{bad}")
    return staged


def derive_sibling_remote(runtime_origin_url: str, *, repo_name: str = "team-memory") -> Optional[str]:
    """根据本机 team-up 克隆来源推导同组内网 GitLab team-memory 仓地址；遇 GitHub 严格返回 None。"""
    raw = str(runtime_origin_url or "").strip()
    if not raw or "github.com" in raw.lower():
        return None
    parsed = _safe_parse_remote(raw)
    if not parsed:
        return None
    host, project = parsed[0].lower(), parsed[1].strip("/")
    if is_forbidden_host(host) or "/" not in project:
        return None
    parent_group = project.rsplit("/", 1)[0]
    if raw.startswith(("https://", "http://")):
        scheme = "https" if raw.startswith("https://") else "http"
        return f"{scheme}://{host}/{parent_group}/{repo_name}.git"
    if raw.startswith("ssh://"):
        m = re.match(r"^(ssh://[^/]+)", raw)
        if m:
            return f"{m.group(1)}/{parent_group}/{repo_name}.git"
    return f"git@{host}:{parent_group}/{repo_name}.git"


def init_sync(
    remote_url: str,
    *,
    team_root: Optional[str | Path] = None,
    allowed_hosts: Optional[Sequence[str]] = None,
    branch: str = DEFAULT_BRANCH,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """将本机 team-memory 目录安全绑定到内网 GitLab 共享仓并完成首次双向同步。"""
    host, _ = validate_sync_remote(remote_url, allowed_hosts=allowed_hosts, allow_local_remote=allow_local_remote)
    hosts = _normalize_hosts([*(allowed_hosts or ()), host])
    root = MEM.resolve_team_memory_root(team_root)
    if root is None:
        raise MemorySyncError("团队项目记忆路径未配置或已禁用")
    root.mkdir(parents=True, exist_ok=True)

    with file_lock(root / SYNC_LOCK_FILENAME):
        if not (root / ".git").exists():
            r = _git(root, "init", "-b", branch, runner=runner)
            if r.returncode != 0:
                _must_git(root, "init", runner=runner)
                _git(root, "checkout", "-B", branch, runner=runner)
        _ensure_git_identity(root, runner=runner)
        _git(root, "config", "push.default", "simple", runner=runner)

        if _git(root, "remote", "get-url", "origin", runner=runner).returncode == 0:
            _must_git(root, "remote", "set-url", "origin", remote_url, runner=runner)
        else:
            _must_git(root, "remote", "add", "origin", remote_url, runner=runner)

        _verify_repo_remotes(root, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner)
        _ensure_root_files(root)
        meta = {
            **_load_meta(root),
            "remote": remote_url,
            "branch": branch,
            "allowed_hosts": hosts,
            "initialized_at": _load_meta(root).get("initialized_at") or iso_local(),
        }
        _save_meta(root, meta)

        conflicts: list[dict[str, str]] = []
        fetch_r = _git(root, "fetch", "origin", branch, timeout=30, runner=runner)
        if fetch_r.returncode == 0 and _remote_ref_exists(root, branch, runner=runner):
            _, conflicts = _merge_remote_into_local(root, branch, runner=runner)

        valid, errs = _validate_all_projects(root)
        if not valid:
            raise MemorySyncError(f"初始化同步前项目记忆体检未通过：{'；'.join(errs[:3])}")

        staged = _stage_allowlisted(root, runner=runner)
        committed = ""
        if staged:
            _must_git(root, "commit", "-m", "chore(team-memory): 初始化并同步团队项目记忆", runner=runner)
            committed = _must_git(root, "rev-parse", "--short", "HEAD", runner=runner)

        pushed = False
        if _local_head_exists(root, runner=runner):
            need_push = True
            if _remote_ref_exists(root, branch, runner=runner):
                l_sha = _must_git(root, "rev-parse", "HEAD", runner=runner)
                r_sha = _must_git(root, "rev-parse", f"refs/remotes/origin/{branch}", runner=runner)
                need_push = (l_sha != r_sha)
            if need_push:
                push_r = _git(root, "push", "-u", "origin", branch, timeout=30, runner=runner)
                if push_r.returncode != 0:
                    detail = (push_r.stderr or push_r.stdout).strip()
                    raise MemorySyncError(f"首次推送团队项目记忆仓失败：{detail}")
                pushed = True

        now_s = iso_local()
        meta.update(last_pull_at=now_s, last_push_at=now_s if pushed else meta.get("last_push_at", ""), last_error="")
        _save_meta(root, meta)
        projects = [d.name for d in MEM._existing_project_dirs(root, exclude_global=True)]

    return {
        "ok": True,
        "status": "initialized",
        "team_root": str(root),
        "remote": remote_url,
        "branch": branch,
        "allowed_hosts": hosts,
        "projects": projects,
        "committed": committed,
        "pushed": pushed,
        "conflicts": conflicts,
    }


def pull_team_memory(
    *,
    team_root: Optional[str | Path] = None,
    min_interval_s: float = 0.0,
    timeout_s: int = 20,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """从内网 GitLab 共享仓拉取最新团队项目记忆，并与本地改动三方语义合并。"""
    root = MEM.resolve_team_memory_root(team_root)
    if root is None or not (root / ".git").exists():
        return {"ok": True, "status": "unconfigured"}
    meta = _load_meta(root)
    if min_interval_s > 0:
        last_ts = _ts_key(meta.get("last_pull_at"))
        if last_ts > 0 and (time.time() - last_ts) < min_interval_s:
            return {"ok": True, "status": "cooldown"}

    hosts = _effective_allowed_hosts(root)
    branch = str(meta.get("branch") or DEFAULT_BRANCH)
    with file_lock(root / SYNC_LOCK_FILENAME):
        meta = _load_meta(root)
        if min_interval_s > 0:
            last_ts = _ts_key(meta.get("last_pull_at"))
            if last_ts > 0 and (time.time() - last_ts) < min_interval_s:
                return {"ok": True, "status": "cooldown"}
        remote_url = _verify_repo_remotes(
            root, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner,
        )
        fr = _git(root, "fetch", "origin", branch, timeout=timeout_s, runner=runner)
        if fr.returncode != 0:
            err = (fr.stderr or fr.stdout or f"exit {fr.returncode}").strip()
            meta["last_error"] = f"pull: {err[:200]}"
            _save_meta(root, meta)
            return {"ok": False, "status": "fetch_failed", "error": err, "remote": remote_url}
        if not _remote_ref_exists(root, branch, runner=runner):
            meta.update(last_pull_at=iso_local(), last_error="")
            _save_meta(root, meta)
            return {"ok": True, "status": "remote_empty", "remote": remote_url}

        changed, conflicts = _merge_remote_into_local(root, branch, runner=runner)
        meta.update(last_pull_at=iso_local(), last_error="")
        _save_meta(root, meta)
        return {
            "ok": True,
            "status": "updated" if changed else "up_to_date",
            "changed": changed,
            "conflicts": conflicts,
            "remote": remote_url,
        }


def push_team_memory(
    *,
    team_root: Optional[str | Path] = None,
    message: str = "",
    timeout_s: int = 30,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """校验结构健康后提交并推送本地团队项目记忆变更，遇并发分叉自动三方语义合并并重试。"""
    root = MEM.resolve_team_memory_root(team_root)
    if root is None or not (root / ".git").exists():
        return {"ok": True, "status": "unconfigured"}
    meta = _load_meta(root)
    hosts = _effective_allowed_hosts(root)
    branch = str(meta.get("branch") or DEFAULT_BRANCH)
    commit_msg = (message or "").strip() or f"chore(team-memory): 自动同步团队项目记忆 ({iso_local()[:16]})"

    with file_lock(root / SYNC_LOCK_FILENAME):
        meta = _load_meta(root)
        remote_url = _verify_repo_remotes(
            root, allowed_hosts=hosts, allow_local_remote=allow_local_remote, runner=runner,
        )
        _ensure_git_identity(root, runner=runner)
        _ensure_root_files(root)

        valid, errs = _validate_all_projects(root)
        if not valid:
            err_msg = "；".join(errs[:3])
            meta["last_error"] = f"lint: {err_msg[:200]}"
            _save_meta(root, meta)
            return {"ok": False, "status": "lint_failed", "pushed": False, "error": err_msg, "errors": errs, "remote": remote_url}

        last_err = ""
        committed = ""
        all_conflicts: list[dict[str, str]] = []
        for _attempt in range(1, MAX_PUSH_ATTEMPTS + 1):
            fr = _git(root, "fetch", "origin", branch, timeout=timeout_s, runner=runner)
            if fr.returncode == 0 and _remote_ref_exists(root, branch, runner=runner):
                _, c_list = _merge_remote_into_local(root, branch, runner=runner)
                if c_list:
                    all_conflicts.extend(c_list)
                # 合并后复核结构健康，防止异常数据入库
                valid_after, errs_after = _validate_all_projects(root)
                if not valid_after:
                    err_msg = "；".join(errs_after[:3])
                    meta["last_error"] = f"lint: {err_msg[:200]}"
                    _save_meta(root, meta)
                    return {
                        "ok": False, "status": "lint_failed", "pushed": False,
                        "error": err_msg, "errors": errs_after, "remote": remote_url,
                    }

            staged = _stage_allowlisted(root, runner=runner)
            if staged:
                _must_git(root, "commit", "-m", commit_msg, runner=runner)
                committed = _must_git(root, "rev-parse", "--short", "HEAD", runner=runner)

            if not _local_head_exists(root, runner=runner):
                return {"ok": True, "status": "clean", "pushed": False, "remote": remote_url}

            if _remote_ref_exists(root, branch, runner=runner):
                l_sha = _must_git(root, "rev-parse", "HEAD", runner=runner)
                r_sha = _must_git(root, "rev-parse", f"refs/remotes/origin/{branch}", runner=runner)
                if l_sha == r_sha:
                    meta.update(last_pull_at=iso_local(), last_error="")
                    _save_meta(root, meta)
                    return {
                        "ok": True, "status": "clean", "pushed": False,
                        "committed": committed, "conflicts": all_conflicts, "remote": remote_url,
                    }

            pr = _git(root, "push", "-u", "origin", branch, timeout=timeout_s, runner=runner)
            if pr.returncode == 0:
                now_s = iso_local()
                meta.update(last_pull_at=now_s, last_push_at=now_s, last_error="")
                _save_meta(root, meta)
                return {
                    "ok": True,
                    "status": "pushed",
                    "pushed": True,
                    "committed": committed or _must_git(root, "rev-parse", "--short", "HEAD", runner=runner),
                    "conflicts": all_conflicts,
                    "remote": remote_url,
                }
            last_err = (pr.stderr or pr.stdout or f"exit {pr.returncode}").strip()

        meta["last_error"] = f"push: {last_err[:200]}"
        _save_meta(root, meta)
        return {
            "ok": False, "status": "push_failed", "pushed": False,
            "error": last_err, "conflicts": all_conflicts, "remote": remote_url,
        }


def sync_team_memory(
    *,
    team_root: Optional[str | Path] = None,
    message: str = "",
    min_interval_s: float = 0.0,
    allow_local_remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """先拉取再按需推送本地合法变更（无本地变更时不发起多余 push）。"""
    pr = pull_team_memory(
        team_root=team_root, min_interval_s=min_interval_s,
        allow_local_remote=allow_local_remote, runner=runner,
    )
    if not pr.get("ok") or pr.get("status") in ("unconfigured", "cooldown"):
        return pr
    psr = push_team_memory(
        team_root=team_root, message=message,
        allow_local_remote=allow_local_remote, runner=runner,
    )
    return {
        **psr,
        "pulled": bool(pr.get("changed")),
        "conflicts": list(pr.get("conflicts") or ()) + list(psr.get("conflicts") or ()),
    }


def auto_init_from_runtime(
    runtime: Optional[str | Path] = None,
    *,
    team_root: Optional[str | Path] = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """安装或升级时按本机 team-up 来源自动探测并绑定内网 team-memory 共享仓（GitHub 严格跳过）。"""
    rt = Path(runtime).expanduser().resolve() if runtime else hwf_home()
    root = MEM.resolve_team_memory_root(team_root)
    if root is None:
        return {"ok": True, "status": "disabled"}
    if (root / ".git").exists():
        # 已绑定时顺手补全元数据（兼容手工 git init/clone 的机器）
        meta = _load_meta(root)
        if not meta.get("remote"):
            r_url = _git(root, "remote", "get-url", "origin", runner=runner)
            if r_url.returncode == 0 and r_url.stdout.strip():
                with suppress(MemorySyncSecurityError):
                    host, _ = validate_sync_remote(r_url.stdout.strip())
                    meta.update(
                        remote=r_url.stdout.strip(),
                        branch=meta.get("branch") or DEFAULT_BRANCH,
                        allowed_hosts=meta.get("allowed_hosts") or [host],
                        initialized_at=meta.get("initialized_at") or iso_local(),
                    )
                    _save_meta(root, meta)
        return {"ok": True, "status": "already_initialized", "team_root": str(root)}

    loc_cfg = read_json_dict(rt / "gitlab-inbox.local.json") if (rt / "gitlab-inbox.local.json").is_file() else {}
    sync_cfg = loc_cfg.get("team_memory_sync") if isinstance(loc_cfg.get("team_memory_sync"), Mapping) else {}
    candidate = str(sync_cfg.get("remote") or "").strip()
    if not candidate:
        r = _git(rt, "remote", "get-url", "origin", runner=runner)
        if r.returncode != 0 or not r.stdout.strip():
            return {"ok": True, "status": "no_runtime_origin"}
        candidate = derive_sibling_remote(r.stdout.strip()) or ""
        if not candidate:
            return {"ok": True, "status": "skipped_non_gitlab_origin"}

    try:
        host, _ = validate_sync_remote(candidate)
    except MemorySyncSecurityError as exc:
        return {"ok": True, "status": "blocked_security", "reason": str(exc)}

    probe = runner(
        ["git", "ls-remote", "--exit-code", candidate],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if probe.returncode not in (0, 2):
        return {"ok": True, "status": "remote_unreachable", "candidate": candidate}

    return init_sync(candidate, team_root=root, allowed_hosts=[host], runner=runner)


def sync_status(*, team_root: Optional[str | Path] = None) -> dict[str, Any]:
    root = MEM.resolve_team_memory_root(team_root)
    configured = bool(root and (root / ".git").exists())
    meta = _load_meta(root) if (root and root.is_dir()) else {}
    hosts = _effective_allowed_hosts(root) if (root and configured) else []
    projects = [d.name for d in MEM._existing_project_dirs(root, exclude_global=True)] if (root and root.is_dir()) else []
    remote = ""
    head = ""
    if root and configured:
        r = _git(root, "remote", "get-url", "origin")
        remote = r.stdout.strip() if r.returncode == 0 else ""
        h = _git(root, "rev-parse", "--short", "HEAD")
        head = h.stdout.strip() if h.returncode == 0 else ""
    return {
        "configured": configured,
        "team_root": str(root or ""),
        "remote": remote,
        "branch": str(meta.get("branch") or DEFAULT_BRANCH),
        "head": head,
        "allowed_hosts": hosts,
        "projects": projects,
        "last_pull_at": meta.get("last_pull_at", ""),
        "last_push_at": meta.get("last_push_at", ""),
        "last_error": meta.get("last_error", ""),
    }


class TeamMemorySyncer:
    """挂接在 gitlab-inbox.py 的后台定时同步器：每 5 分钟自动拉取并补推团队项目记忆。"""

    def __init__(
        self,
        cfg: Optional[Mapping[str, Any]] = None,
        *,
        team_root: Optional[str | Path] = None,
        logger: Optional[Callable[[str], None]] = None,
    ) -> None:
        sc = cfg.get("team_memory_sync") if isinstance(cfg, Mapping) and isinstance(cfg.get("team_memory_sync"), Mapping) else {}
        self.interval_s = max(60, int(sc.get("interval_seconds", DEFAULT_SYNC_INTERVAL_S)))
        self.team_root = team_root
        self.logger = logger or (lambda m: None)
        self._thread: Optional[threading.Thread] = None
        self._last_run = 0.0

    def _ready(self) -> bool:
        root = MEM.resolve_team_memory_root(self.team_root)
        return bool(root and (root / ".git").exists())

    def tick(self) -> Optional[dict[str, Any]]:
        if not self._ready():
            return None
        now = time.monotonic()
        if self._last_run > 0 and (now - self._last_run) < self.interval_s:
            return None
        self._last_run = now
        pr = pull_team_memory(team_root=self.team_root, min_interval_s=0.0)
        if not pr.get("ok"):
            self.logger(f"team-memory pull failed: {str(pr.get('error', ''))[:160]}")
            return pr
        if pr.get("changed"):
            self.logger("team-memory pulled updates from GitLab")
        for c in pr.get("conflicts") or ():
            self.logger(f"team-memory conflict copy created: {c.get('conflict_copy')}")
        psr = push_team_memory(team_root=self.team_root, message="chore(team-memory): 定时同步本地项目记忆变更")
        if psr.get("pushed"):
            self.logger(f"team-memory pushed {psr.get('committed', '')}")
        elif not psr.get("ok"):
            self.logger(f"team-memory push failed: {str(psr.get('error', ''))[:160]}")
        return psr

    def tick_in_background(self) -> None:
        if not self._ready():
            return
        if self._thread is not None and self._thread.is_alive():
            return
        now = time.monotonic()
        if self._last_run > 0 and (now - self._last_run) < self.interval_s:
            return
        self._thread = threading.Thread(target=self._run_bg, name="team-memory-sync", daemon=True)
        self._thread.start()

    def _run_bg(self) -> None:
        try:
            self.tick()
        except Exception as exc:  # noqa: BLE001
            self.logger(f"team-memory-sync error: {exc}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="初始化并绑定内网 GitLab 团队项目记忆仓（严禁 GitHub）")
    pi.add_argument("remote", help="内网 GitLab 共享仓 SSH/HTTPS 地址")
    pi.add_argument("--host", action="append", default=[], help="额外允许同步的内网 GitLab 域名")
    pi.add_argument("--branch", default=DEFAULT_BRANCH)
    pi.add_argument("--team-root", default=None)
    pi.add_argument("--json", action="store_true")

    pa = sub.add_parser("auto-init", help="按本机 team-up 克隆来源自动探测并接入内网 team-memory 共享仓")
    pa.add_argument("--runtime", default=None)
    pa.add_argument("--team-root", default=None)
    pa.add_argument("--json", action="store_true")

    pl = sub.add_parser("pull", help="从共享仓拉取最新团队项目记忆并语义合并")
    pl.add_argument("--min-interval", type=float, default=0.0)
    pl.add_argument("--team-root", default=None)
    pl.add_argument("--json", action="store_true")

    pp = sub.add_parser("push", help="校验并推送本地团队项目记忆变更")
    pp.add_argument("-m", "--message", default="")
    pp.add_argument("--team-root", default=None)
    pp.add_argument("--json", action="store_true")

    psync = sub.add_parser("sync", help="先拉取并语义合并，再按需推送本地合法变更")
    psync.add_argument("-m", "--message", default="")
    psync.add_argument("--min-interval", type=float, default=0.0)
    psync.add_argument("--team-root", default=None)
    psync.add_argument("--json", action="store_true")

    ps = sub.add_parser("status", help="查看团队项目记忆同步状态")
    ps.add_argument("--team-root", default=None)
    ps.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "init":
            res = init_sync(a.remote, team_root=a.team_root, allowed_hosts=a.host or None, branch=a.branch)
        elif a.cmd == "auto-init":
            res = auto_init_from_runtime(a.runtime, team_root=a.team_root)
        elif a.cmd == "pull":
            res = pull_team_memory(team_root=a.team_root, min_interval_s=a.min_interval)
        elif a.cmd == "push":
            res = push_team_memory(team_root=a.team_root, message=a.message)
        elif a.cmd == "sync":
            res = sync_team_memory(team_root=a.team_root, message=a.message, min_interval_s=a.min_interval)
        else:
            res = sync_status(team_root=a.team_root)
    except MemorySyncError as exc:
        print(f"team-memory-sync error: {exc}", file=sys.stderr)
        return 1

    if getattr(a, "json", False) or a.cmd == "status":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = res.get("status", "ok")
        if not res.get("ok", True):
            print(f"team-memory-sync failed ({status}): {res.get('error', '')}", file=sys.stderr)
            return 1
        print(f"team-memory-sync {a.cmd}: {status}")
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
