#!/usr/bin/env python3
"""业务仓规则文档只读自动体检工具（repo_rule_audit.py）。

从 `~/.hwf/gitlab-inbox.local.json` 的独立顶层字段 `repo_rule_audit.repos` 读取目标仓库列表
（支持 GitLab 项目路径、裸仓库名或本地路径），仅通过只读 Git 对象命令（`ls-tree`/`show`/`blame`/`log`）
读取 `origin/main` 树对象，绝不 checkout、不修改工作树、不自动克隆（严禁调用 `RepoResolver.ensure`）、
不自动改写规则或将 `inferred` 升格为 `confirmed`。

三类确定性低误报检查：
  1. `broken_path_ref`       : 规则文档引用的仓内文件路径或 Markdown 标题锚点在 `origin/main` 不存在
  2. `stale_temp_status`     : 含临时现状措辞（实施前/待实现/当前行为仍是/TODO 等）且长期未更新的滞后行
  3. 结构与冲突线索           : `rule_size_warn`（>20KB/30KB）、`parallel_rules_no_priority`、
                               `rule_status_conflict`（同条 `inferred`/`confirmed` 冲突）、
                               `rule_numeric_conflict`（同文件同主体同单位数值冲突）
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import gitlab_projects as GP
from hwf_core.io import read_json_dict

DEFAULT_REF = "origin/main"
DEFAULT_STALE_DAYS = 30.0
SIZE_INFO_BYTES = 20480
SIZE_WARN_BYTES = 30720
MAX_SPEC_DOCS = 20
MAX_BLAME_PER_FILE = 15

PRIMARY_RULE_FILES = ("AGENTS.md", "CLAUDE.md", ".ai/project-rules.md")
_SPEC_PATH_PREFIXES = ("docs/", ".ai/", "specs/", "rules/", "protocol/")
_IGNORED_PREFIXES = (".hwf/", ".git/", "node_modules/", "dist/", "build/", "coverage/", ".venv/")
_KNOWN_EXT_RE = re.compile(
    r"\.(?:md|mdx|yaml|yml|json|toml|ts|tsx|js|jsx|mjs|cjs|vue|py|go|rs|java|kt|swift|sh|sql|css|scss|html)$",
    re.I,
)
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,180})`")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_TEMP_STATUS_RE = re.compile(
    r"实施前|实现前|当前行为仍是|待实现|待改造|待迁移|临时方案|(?<![A-Za-z0-9_])(?:TODO|FIXME)(?![A-Za-z0-9_])"
)
_META_QUOTE_RE = re.compile(r"禁止出现|避免使用|不要写|不得写|检测.*(?:TODO|FIXME)|「(?:实施前|实现前|当前行为仍是|待实现|TODO|FIXME)」")
_EXAMPLE_LINE_RE = re.compile(r"例如|比如|示例|不存在|已删除|已废弃|重命名为|旧路径|example|placeholder", re.I)
_PRIORITY_KW_RE = re.compile(r"优先级|单一出处|唯一.*(?:规则|入口|出处)|以.{1,40}为准|canonical|source of truth|主规则|软链|symlink", re.I)
_STATUS_TAG_RE = re.compile(r"(?<![A-Za-z0-9_])(inferred|confirmed)(?![A-Za-z0-9_])", re.I)
_NUMERIC_LIMIT_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9_`./-]{2,20})[^。\n；;]{0,12}?(不超过|最多|上限为?|上限|至少|最少)\s*(\d+(?:\.\d+)?)\s*(KB|MB|GB|条|行|个|秒|分钟|小时|天|轮|次|px|%)\s*([\u4e00-\u9fffA-Za-z0-9_-]{0,6})",
    re.I,
)
_PACKAGE_EXPORT_CTX_RE = re.compile(r"(?:导出|exports?|入口)\s*`?\./", re.I)
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_SKIP_TOKENS = ("*", "?", "<", ">", "{", "}", "$", "...", "YYYY", "XXXX", "xxx", "==", "&&", "||", "|")


def _git_readonly(repo: Path, args: Sequence[str], *, runner: Callable = subprocess.run, timeout: int = 20) -> subprocess.CompletedProcess:
    """只读 Git 子进程封装（白名单子命令，严禁写入/切分支/fetch）。"""
    if not args or args[0] not in ("rev-parse", "ls-tree", "show", "blame", "log"):
        raise ValueError(f"拒绝执行非只读 Git 子命令：{args!r}")
    return runner(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def _slugify_heading(text: str) -> str:
    s = re.sub(r"`([^`]+)`", r"\1", text)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = s.strip().lower()
    s = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", s)
    s = re.sub(r"\s+", "-", s).strip("-")
    return s


def _extract_heading_slugs(md_text: str) -> set[str]:
    slugs: set[str] = set()
    counts: Counter[str] = Counter()
    in_fence = False
    for line in md_text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(line)
        if not m:
            continue
        base = _slugify_heading(m.group(2))
        if not base:
            continue
        idx = counts[base]
        counts[base] += 1
        slugs.add(base if idx == 0 else f"{base}-{idx}")
    return slugs


def _norm_repo_rel(raw: str, base_dir: str = "") -> str:
    p = raw.strip().replace("\\", "/")
    if base_dir and not p.startswith("/"):
        joined = f"{base_dir.rstrip('/')}/{p}"
    else:
        joined = p.lstrip("/")
    parts: list[str] = []
    for seg in joined.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            else:
                return ""
        else:
            parts.append(seg)
    return "/".join(parts)


def _looks_like_repo_path(raw: str, *, from_md_link: bool) -> bool:
    s = raw.strip()
    if not s or s.startswith(("#", "http://", "https://", "mailto:", "file://", "conversation://", "data:", "tel:")):
        return False
    if s.startswith(("/Users/", "/home/", "/tmp/", "/etc/", "/var/", "/opt/", "~/", "~/")):
        return False
    if s.startswith("-") or " " in s or "\t" in s:
        return False
    if any(tok in s for tok in _SKIP_TOKENS):
        return False
    path_part = s.split("#", 1)[0]
    if not path_part:
        return False
    if any(path_part.startswith(pref) or f"/{pref}" in path_part for pref in _IGNORED_PREFIXES):
        return False
    if from_md_link:
        # Markdown 链接指向本地相对文件（过滤常见模板/纯锚点）
        if path_part.startswith("/") and not _KNOWN_EXT_RE.search(path_part):
            return False
        return True
    # 反引号内路径：要求含 "/" 且具备已知扩展名，降低误报
    if "/" not in path_part:
        return False
    if path_part.startswith(("api/", "v1/", "v2/", "application/", "text/", "image/", "font/")):
        return False
    return bool(_KNOWN_EXT_RE.search(path_part))


def _iter_non_fenced_lines(text: str):
    in_fence = False
    for idx, line in enumerate(text.splitlines(), 1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield idx, line


def _list_tree(repo: Path, ref: str, *, runner: Callable) -> tuple[dict[str, str], set[str]]:
    """返回 `(path -> git_mode, dir_prefixes)`（使用 `-z` 按 NUL 分隔，防止中文/非 ASCII 路径被转义）。"""
    res = _git_readonly(repo, ["ls-tree", "-rz", ref], runner=runner, timeout=30)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or "ls-tree failed").strip()[:200])
    files: dict[str, str] = {}
    dirs: set[str] = set()
    for entry in res.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, rel = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        rel = rel.strip()
        if not rel:
            continue
        files[rel] = parts[0]
        cur = rel
        while "/" in cur:
            cur = cur.rsplit("/", 1)[0]
            dirs.add(cur)
    return files, dirs


def _show_file(repo: Path, ref: str, rel_path: str, *, runner: Callable, cache: dict[str, str]) -> str:
    if rel_path in cache:
        return cache[rel_path]
    res = _git_readonly(repo, ["show", f"{ref}:{rel_path}"], runner=runner, timeout=15)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"rc={res.returncode}").strip()[:200]
        raise RuntimeError(f"git show {ref}:{rel_path} failed: {detail}")
    txt = res.stdout
    cache[rel_path] = txt
    return txt


def _line_last_touch_ts(repo: Path, ref: str, rel_path: str, line_no: int, *, runner: Callable) -> float | None:
    res = _git_readonly(
        repo,
        ["blame", "-L", f"{line_no},{line_no}", "--line-porcelain", ref, "--", rel_path],
        runner=runner,
        timeout=15,
    )
    if res.returncode == 0:
        for ln in res.stdout.splitlines():
            if ln.startswith("committer-time "):
                try:
                    return float(ln.split()[1])
                except (IndexError, ValueError):
                    break
    # 回退到文件最近提交时间（避免个别环境 blame 输出格式异常）
    lr = _git_readonly(repo, ["log", "-1", "--format=%ct", ref, "--", rel_path], runner=runner, timeout=15)
    if lr.returncode == 0 and lr.stdout.strip().isdigit():
        return float(lr.stdout.strip())
    return None


def _discover_target_docs(
    repo: Path,
    ref: str,
    files: Mapping[str, str],
    *,
    runner: Callable,
    cache: dict[str, str],
) -> tuple[list[str], list[str]]:
    """返回 `(primary_rule_docs, all_docs_to_scan)`。"""
    primary = [p for p in PRIMARY_RULE_FILES if p in files]
    extras: list[str] = []
    if "AGENTS.md" in files:
        agents_txt = _show_file(repo, ref, "AGENTS.md", runner=runner, cache=cache)
        for _, line in _iter_non_fenced_lines(agents_txt):
            cands: list[str] = [m.group(1) for m in _MD_LINK_RE.finditer(line)]
            cands.extend(m.group(1) for m in _BACKTICK_RE.finditer(line))
            for raw in cands:
                target = raw.split("#", 1)[0].strip()
                if not target or target.startswith(("http://", "https://", "/")):
                    continue
                norm = _norm_repo_rel(target)
                if norm in files and norm not in primary and norm not in extras:
                    if norm.startswith(_SPEC_PATH_PREFIXES) and re.search(r"\.(?:md|yaml|yml)$", norm, re.I):
                        extras.append(norm)
                        if len(extras) >= MAX_SPEC_DOCS:
                            break
            if len(extras) >= MAX_SPEC_DOCS:
                break
    return primary, [*primary, *extras]


def audit_single_repo(
    repo_label: str,
    repo_path: Path,
    *,
    ref: str = DEFAULT_REF,
    stale_days: float = DEFAULT_STALE_DAYS,
    now_ts: float | None = None,
    runner: Callable = subprocess.run,
) -> dict[str, Any]:
    """对单个本地仓库的 `origin/main` 树对象执行只读规则体检。"""
    now = time.time() if now_ts is None else now_ts
    chk = _git_readonly(repo_path, ["rev-parse", "--verify", ref], runner=runner, timeout=10)
    if chk.returncode != 0:
        return {
            "repo": repo_label,
            "path": str(repo_path),
            "ref": ref,
            "status": "skipped",
            "reason": f"ref_missing:{ref}",
            "scanned_files": [],
            "findings": [],
        }
    ref_sha = chk.stdout.strip()[:12]
    files, dirs = _list_tree(repo_path, ref, runner=runner)
    cache: dict[str, str] = {}
    primary, scan_docs = _discover_target_docs(repo_path, ref, files, runner=runner, cache=cache)
    if not scan_docs:
        return {
            "repo": repo_label,
            "path": str(repo_path),
            "ref": ref,
            "ref_sha": ref_sha,
            "status": "ok",
            "reason": "no_rule_docs",
            "scanned_files": [],
            "findings": [],
        }

    findings: list[dict[str, Any]] = []
    heading_cache: dict[str, set[str]] = {}

    def _add(path: str, line: int, kind: str, severity: str, summary: str, hint: str) -> None:
        findings.append({
            "repo": repo_label,
            "ref": ref,
            "path": path,
            "line": int(line),
            "kind": kind,
            "severity": severity,
            "summary": summary,
            "hint": hint,
        })

    # 检查 3a：并行规则文档缺少主从优先级声明（自动跳过 git symlink 与显式互引委托）
    non_symlink_primary: list[str] = []
    has_priority_decl = False
    for p in primary:
        if files.get(p) == "120000":
            continue
        non_symlink_primary.append(p)
        txt = _show_file(repo_path, ref, p, runner=runner, cache=cache)
        other_refs = [op for op in PRIMARY_RULE_FILES if op != p and op in txt]
        if other_refs and (_PRIORITY_KW_RE.search(txt) or f"@{other_refs[0]}" in txt):
            has_priority_decl = True
    if len(non_symlink_primary) >= 2 and not has_priority_decl:
        _add(
            non_symlink_primary[0],
            1,
            "parallel_rules_no_priority",
            "warn",
            f"存在多份并行规则文档（{', '.join(non_symlink_primary)}）但未声明主从优先级",
            "在主规则文档顶部写明单一出处及覆盖优先级，或将副文件改为引用/软链",
        )

    for rel_path in scan_docs:
        txt = _show_file(repo_path, ref, rel_path, runner=runner, cache=cache)
        if not txt:
            continue
        base_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        size_bytes = len(txt.encode("utf-8"))

        # 检查 3b：单规则文件体积预警（>20KB info，>30KB warn）
        if size_bytes > SIZE_WARN_BYTES:
            _add(
                rel_path,
                1,
                "rule_size_warn",
                "warn",
                f"规则文件体积 {size_bytes / 1024:.1f} KB（超过 30 KB 阈值）",
                "按领域拆分到按需加载的专题文档，仅保留核心红线与导航索引",
            )
        elif size_bytes > SIZE_INFO_BYTES:
            _add(
                rel_path,
                1,
                "rule_size_warn",
                "info",
                f"规则文件体积 {size_bytes / 1024:.1f} KB（超过 20 KB 阈值）",
                "留意后续增量，避免持续膨胀影响上下文注意力",
            )

        blame_used = 0
        seen_broken: set[tuple[int, str]] = set()
        status_by_subject: dict[str, dict[str, int]] = {}
        limits_by_key: dict[tuple[str, str, str], dict[str, list[int]]] = {}

        for ln_no, line in _iter_non_fenced_lines(txt):
            stripped = line.strip()
            if not stripped:
                continue

            # 检查 1：引用路径/锚点在 origin/main 不存在
            if not _EXAMPLE_LINE_RE.search(stripped):
                refs_to_check: list[tuple[str, bool]] = [(m.group(1), True) for m in _MD_LINK_RE.finditer(line)]
                for m_bt in _BACKTICK_RE.finditer(line):
                    raw_bt = m_bt.group(1)
                    # 跳过 package.json exports 语义（如「通过 `./styles/theme.css` 导出」）
                    if raw_bt.startswith("./"):
                        ctx_before = line[max(0, m_bt.start() - 12):m_bt.start()]
                        ctx_after = line[m_bt.end():m_bt.end() + 12]
                        if _PACKAGE_EXPORT_CTX_RE.search(ctx_before + "`" + raw_bt) or "导出" in ctx_after:
                            continue
                    refs_to_check.append((raw_bt, False))
                for raw_ref, is_md_link in refs_to_check:
                    if not _looks_like_repo_path(raw_ref, from_md_link=is_md_link):
                        continue
                    path_part, _, anchor = raw_ref.partition("#")
                    path_part = path_part.rstrip("/")
                    cand_from_dir = _norm_repo_rel(path_part, base_dir)
                    cand_from_root = _norm_repo_rel(path_part, "")
                    resolved = ""
                    if is_md_link:
                        if cand_from_dir in files or cand_from_dir in dirs:
                            resolved = cand_from_dir
                        elif cand_from_root in files or cand_from_root in dirs:
                            resolved = cand_from_root
                    else:
                        if cand_from_root in files or cand_from_root in dirs:
                            resolved = cand_from_root
                        elif cand_from_dir in files or cand_from_dir in dirs:
                            resolved = cand_from_dir
                    if not resolved:
                        key = (ln_no, path_part)
                        if key not in seen_broken:
                            seen_broken.add(key)
                            _add(
                                rel_path,
                                ln_no,
                                "broken_path_ref",
                                "warn",
                                f"引用路径在 {ref} 不存在：{path_part}",
                                "核查该文件是否已改名/删除并更新规则引用",
                            )
                    elif anchor and resolved in files and resolved.lower().endswith(".md"):
                        if resolved not in heading_cache:
                            heading_cache[resolved] = _extract_heading_slugs(
                                _show_file(repo_path, ref, resolved, runner=runner, cache=cache)
                            )
                        anc_norm = anchor.strip().lower()
                        if anc_norm and anc_norm not in heading_cache[resolved]:
                            key = (ln_no, f"{path_part}#{anchor}")
                            if key not in seen_broken:
                                seen_broken.add(key)
                                _add(
                                    rel_path,
                                    ln_no,
                                    "broken_path_ref",
                                    "info",
                                    f"引用标题锚点在 {resolved} 未找到：#{anchor}",
                                    "核查目标文档标题是否改动并同步锚点",
                                )

            # 检查 2：临时现状表述长期滞后
            if _TEMP_STATUS_RE.search(stripped) and not _META_QUOTE_RE.search(stripped) and blame_used < MAX_BLAME_PER_FILE:
                m_kw = _TEMP_STATUS_RE.search(stripped)
                blame_used += 1
                ts = _line_last_touch_ts(repo_path, ref, rel_path, ln_no, runner=runner)
                if ts is not None:
                    age_days = (now - ts) / 86400.0
                    if age_days >= stale_days:
                        snippet = stripped[:60] + ("…" if len(stripped) > 60 else "")
                        _add(
                            rel_path,
                            ln_no,
                            "stale_temp_status",
                            "info",
                            f"含临时表述「{m_kw.group(0)}」且约 {int(age_days)} 天未更新：{snippet}",
                            "核实对应改动是否已落地；若已完成请更新为现行规则或删除（只读提示）",
                        )

            # 检查 3c：同文件 inferred / confirmed 状态冲突
            st_matches = {m.group(1).lower() for m in _STATUS_TAG_RE.finditer(stripped)}
            if len(st_matches) == 1:
                st_val = next(iter(st_matches))
                subj = _STATUS_TAG_RE.sub("", stripped)
                subj = re.sub(r"[\s`*_|:：,，。;；()（）\[\]{}\-]+", "", subj).lower()
                if len(subj) >= 6:
                    bucket = status_by_subject.setdefault(subj, {})
                    bucket.setdefault(st_val, ln_no)

            # 检查 3d：同文件同主体同单位（含紧随对象词）数值冲突线索
            if not stripped.startswith("|") or "---" not in stripped:
                for nm in _NUMERIC_LIMIT_RE.finditer(stripped):
                    subj_k = re.sub(r"[\s`*_]+", "", nm.group(1)).lower()
                    op_k = nm.group(2).rstrip("为")
                    val_k = nm.group(3)
                    unit_k = nm.group(4).lower()
                    obj_k = re.sub(r"[\s`*_的]+", "", nm.group(5) or "").lower()
                    if len(subj_k) < 2 or subj_k in ("默认", "建议", "要求", "说明", "注意", "例如", "单个", "每次", "最多", "至少", "超过", "不得"):
                        continue
                    lmap = limits_by_key.setdefault((subj_k, op_k, unit_k, obj_k), {})
                    lmap.setdefault(val_k, []).append(ln_no)

        for subj, st_map in status_by_subject.items():
            if "inferred" in st_map and "confirmed" in st_map:
                _add(
                    rel_path,
                    st_map["inferred"],
                    "rule_status_conflict",
                    "warn",
                    f"同文件存在 inferred（L{st_map['inferred']}）与 confirmed（L{st_map['confirmed']}）冲突线索",
                    "人工复核该条款真实状态，严禁自动升格 inferred",
                )

        for (subj_k, op_k, unit_k, obj_k), val_map in limits_by_key.items():
            if len(val_map) >= 2:
                vals_desc = " vs ".join(f"{v}{unit_k}(L{lns[0]})" for v, lns in sorted(val_map.items()))
                first_ln = min(lns[0] for lns in val_map.values())
                label = f"{subj_k} · {op_k}{(' · ' + obj_k) if obj_k else ''}"
                _add(
                    rel_path,
                    first_ln,
                    "rule_numeric_conflict",
                    "info",
                    f"同文件「{label}」出现不同数值：{vals_desc}",
                    "核查是否不同场景各自适用或存在旧规则未同步",
                )

    return {
        "repo": repo_label,
        "path": str(repo_path),
        "ref": ref,
        "ref_sha": ref_sha,
        "status": "ok",
        "reason": "",
        "scanned_files": scan_docs,
        "findings": findings,
    }


def _build_resolver(
    cfg: Mapping[str, Any],
    *,
    hwf_home: Path,
    code_root: Path | None = None,
    runner: Callable = subprocess.run,
) -> GP.RepoResolver:
    host = str(cfg.get("host") or "git.bootingai.net")
    projs = cfg.get("projects") if isinstance(cfg.get("projects"), Mapping) else {}
    local_projs = cfg.get("local_projects") if isinstance(cfg.get("local_projects"), Mapping) else {}
    explicit = {**{str(k): str(v) for k, v in projs.items() if k and v}, **{str(k): str(v) for k, v in local_projs.items() if k and v}}
    croot = code_root if code_root is not None else Path(cfg.get("code_root") or (Path.home() / "code"))
    # 只读定位：local_config_path 传 None 且绝不调用 ensure()
    return GP.RepoResolver(host, explicit, code_root=croot, hwf_home=hwf_home, local_config_path=None, run=runner)


def resolve_repo_target(raw_spec: str, resolver: GP.RepoResolver) -> tuple[str, Path | None, str]:
    """将配置项（本地路径 / GitLab 项目路径 / 裸仓库名）解析为本地已存在 Git 仓路径，绝不触发克隆。"""
    spec = str(raw_spec or "").strip()
    if not spec:
        return "", None, "empty_spec"

    # 1) 本地绝对/相对/~ 路径
    expanded = Path(spec).expanduser()
    looks_local = spec.startswith(("/", "~/", "./", "../")) or expanded.is_dir()
    if looks_local and (expanded / ".git").exists():
        return spec, expanded.resolve(), ""
    if spec.startswith(("/", "~/", "./", "../")):
        return spec, None, "local_path_not_git_repo"

    # 2) GitLab 项目路径（含 "/"）
    if "/" in spec:
        found = resolver.find_existing(spec)
        if found and (Path(found) / ".git").exists():
            return spec, Path(found).resolve(), ""
        return spec, None, "local_clone_not_found"

    # 3) 裸仓库名（匹配已配置/已扫描克隆的末尾段或 code_root/<name>）
    # 触发一次只读 _scan_local_clones（不调用 ensure）
    resolver.find_existing(f"__audit_probe__/{spec}")
    matches: dict[Path, str] = {}
    for proj, pstr in sorted(resolver.paths.items()):
        if proj.rsplit("/", 1)[-1] == spec and pstr and (Path(pstr) / ".git").exists():
            matches.setdefault(Path(pstr).resolve(), proj)
    if resolver.code_root is not None:
        cand = Path(resolver.code_root) / spec
        if (cand / ".git").exists():
            matches.setdefault(cand.resolve(), spec)
    if len(matches) == 1:
        rpath, label = next(iter(matches.items()))
        return label, rpath, ""
    if len(matches) > 1:
        cands = ", ".join(sorted(matches.values()))
        return spec, None, f"ambiguous_repo_name:{cands}（请填写完整项目路径）"
    return spec, None, "local_clone_not_found"


def audit_configured_repos(
    config: Mapping[str, Any] | None = None,
    *,
    hwf_home: Path | None = None,
    repos_override: Sequence[str] | None = None,
    code_root: Path | None = None,
    ref: str = DEFAULT_REF,
    stale_days: float = DEFAULT_STALE_DAYS,
    now_ts: float | None = None,
    runner: Callable = subprocess.run,
) -> dict[str, Any]:
    """按独立顶层配置 `repo_rule_audit.repos` 批量执行只读规则体检；未配置时静默跳过。"""
    home = hwf_home if hwf_home is not None else Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
    cfg = dict(config or {})
    local_cfg_path = home / "gitlab-inbox.local.json"
    local_cfg = read_json_dict(local_cfg_path, strict=False) if local_cfg_path.is_file() else {}
    merged_cfg: dict[str, Any] = {**local_cfg, **cfg}
    if "projects" in local_cfg and isinstance(local_cfg["projects"], Mapping) and not isinstance(cfg.get("projects"), Mapping):
        merged_cfg["projects"] = local_cfg["projects"]

    if repos_override is not None:
        raw_repos = [str(x).strip() for x in repos_override if str(x).strip()]
    else:
        audit_sec = cfg.get("repo_rule_audit") if "repo_rule_audit" in cfg else local_cfg.get("repo_rule_audit")
        raw_repos = [
            str(x).strip()
            for x in ((audit_sec.get("repos") if isinstance(audit_sec, Mapping) else ()) or ())
            if str(x).strip()
        ]

    if not raw_repos:
        return {
            "enabled": False,
            "repos_configured": 0,
            "repos_scanned": 0,
            "repos_skipped": 0,
            "repos_failed": 0,
            "findings_total": 0,
            "by_kind": {},
            "repos": [],
            "findings": [],
        }

    resolver = _build_resolver(merged_cfg, hwf_home=home, code_root=code_root, runner=runner)
    repo_reports: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for spec in raw_repos:
        try:
            label, rpath, err_reason = resolve_repo_target(spec, resolver)
        except Exception as exc:  # noqa: BLE001
            repo_reports.append({
                "repo": spec,
                "path": "",
                "ref": ref,
                "status": "error",
                "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
                "scanned_files": [],
                "findings": [],
            })
            continue
        if rpath is None:
            repo_reports.append({
                "repo": label or spec,
                "path": "",
                "ref": ref,
                "status": "skipped",
                "reason": err_reason,
                "scanned_files": [],
                "findings": [],
            })
            continue
        p_norm = str(rpath)
        if p_norm in seen_paths:
            continue
        seen_paths.add(p_norm)
        try:
            rep = audit_single_repo(
                label,
                rpath,
                ref=ref,
                stale_days=stale_days,
                now_ts=now_ts,
                runner=runner,
            )
        except Exception as exc:  # noqa: BLE001
            # 单仓异常隔离：保留其余仓库有效体检结果，并如实记录失败原因
            repo_reports.append({
                "repo": label,
                "path": p_norm,
                "ref": ref,
                "status": "error",
                "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
                "scanned_files": [],
                "findings": [],
            })
            continue
        repo_reports.append(rep)
        all_findings.extend(rep.get("findings") or ())

    by_kind = Counter(str(f.get("kind") or "unknown") for f in all_findings)
    scanned_n = sum(1 for r in repo_reports if r.get("status") == "ok")
    skipped_n = sum(1 for r in repo_reports if r.get("status") == "skipped")
    failed_n = sum(1 for r in repo_reports if r.get("status") == "error")
    return {
        "enabled": True,
        "repos_configured": len(raw_repos),
        "repos_scanned": scanned_n,
        "repos_skipped": skipped_n,
        "repos_failed": failed_n,
        "findings_total": len(all_findings),
        "by_kind": dict(by_kind),
        "repos": repo_reports,
        "findings": all_findings,
    }


def format_markdown(report: Mapping[str, Any]) -> str:
    if not report.get("enabled"):
        return "业务仓规则体检：未配置 `repo_rule_audit.repos`，已静默跳过。"
    lines = [
        "# 业务仓规则文档只读体检",
        (
            f"- 配置 {report.get('repos_configured', 0)} 仓 · 已扫描 {report.get('repos_scanned', 0)} 仓"
            f" · 跳过 {report.get('repos_skipped', 0)} 仓 · 失败 {report.get('repos_failed', 0)} 仓"
            f" · 发现 **{report.get('findings_total', 0)}** 条线索"
        ),
    ]
    if report.get("by_kind"):
        kind_s = "、".join(f"{k}:{v}" for k, v in sorted(report["by_kind"].items()))
        lines.append(f"- 分类汇总：{kind_s}")
    for r in report.get("repos") or ():
        st = str(r.get("status") or "")
        f_cnt = len(r.get("findings") or ())
        if st == "ok":
            status_txt = f"ok（扫描 {len(r.get('scanned_files') or ())} 份，线索 {f_cnt} 条）"
        elif st == "error":
            status_txt = f"error（{r.get('reason')}）"
        else:
            status_txt = f"skipped（{r.get('reason')}）"
        lines.append(f"\n## {r.get('repo')} — {status_txt}")
        for f in r.get("findings") or ():
            lines.append(f"- [{f['severity']}/{f['kind']}] `{f['path']}:{f['line']}` — {f['summary']}（核查：{f['hint']}）")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=None, help="显式指定 gitlab-inbox.local.json 路径")
    ap.add_argument("--repo", action="append", default=None, help="临时指定目标仓库（可重复，覆盖配置文件）")
    ap.add_argument("--ref", default=DEFAULT_REF, help="只读目标 Git 引用（默认 origin/main）")
    ap.add_argument("--stale-days", type=float, default=DEFAULT_STALE_DAYS, help="临时表述滞后天数阈值（默认 30）")
    ap.add_argument("--format", choices=("json", "md"), default="json")
    args = ap.parse_args(argv)

    cfg: dict[str, Any] = {}
    home = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
    if args.config is not None:
        cfg = read_json_dict(args.config, strict=False)
        home = args.config.parent
    report = audit_configured_repos(
        cfg,
        hwf_home=home,
        repos_override=args.repo,
        ref=args.ref,
        stale_days=args.stale_days,
    )
    if args.format == "md":
        print(format_markdown(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
