#!/usr/bin/env python3
"""验证基座自动迭代引擎：采集评审/真机/debug/热修教训 → 四道沙盒校验 → 自动生效、退场与跨仓升格。"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager, suppress
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import role_config as RC
import verify_base as VB
from hwf_core.state_docs import iter_manual_review_files
from hwf_core.io import (
    append_jsonl,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    iso_local,
    load_script,
    norm_relpath,
    parse_iso_ts,
    read_json_dict,
    read_jsonl,
)

_SEDIMENT_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:验证沉淀|护栏建议)(?:\*\*)?\s*[：:]\s*(.+)$", re.M)
_REGEX_INLINE_RE = re.compile(r"(?:regex|pattern)\s*[:：]\s*`([^`]+)`", re.I)
_REVERT_RE = re.compile(r"^(?:revert\b|hotfix\b|fix\(hotfix\)|回滚)", re.I)
_SYNTH_MAX_ATTEMPTS = 2
_SYNTH_DEFAULT_BATCH_SIZE = 6
_TEST_GAP_STATUSES = frozenset({"needs_repo_test", "keep_manual"})
_AUTO_ARCHIVED_DECISIONS = frozenset({"auto_already_covered", "auto_dismissed"})
_SAFE_TEST_RUNNERS = frozenset({
    "pytest", "python", "python3", "pnpm", "npm", "yarn", "bun", "npx",
    "go", "cargo", "vitest", "jest", "node",
})
_SAFE_PNPM_EXEC_TOOLS = _SAFE_TEST_RUNNERS | frozenset({"nsh", "tsx"})
_SAFE_ENV_VARS = frozenset({
    "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTEST_ADDOPTS",
    "NODE_ENV", "CI", "TZ", "LC_ALL", "LANG", "FORCE_COLOR", "NO_COLOR",
})
_UNSAFE_SHELL_TOKENS = ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r")
_UNSAFE_CMD_ARGS = frozenset({"rm", "mv", "cp", "chmod", "chown", "curl", "wget", "ssh", "scp", "sudo", "eval", "exec"})
_SYNTH_DEFAULTS = {
    "tool": "agy",
    "model": "gemini-4-neon-medium",
    "thinking": "medium",
    "timeout_s": 240,
    "fallbacks": [{"tool": "codex", "model": "gpt-6.2-sol", "thinking": "medium", "timeout_s": 240}],
}


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout, check=False)


def _resolve_latest_main_ref(repo: Path, *, fetch: bool = True) -> dict[str, Any]:
    """解析并可选刷新远端最新 main/master 引用（仅更新 refs/remotes/origin/*，绝不碰主仓工作区）。"""
    fetched = False
    fetch_error = ""
    if fetch and _git(repo, "remote", "get-url", "origin", timeout=5).returncode == 0:
        for branch in ("main", "master"):
            if _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}", timeout=5).returncode == 0 or branch == "main":
                try:
                    fr = _git(repo, "fetch", "--no-tags", "origin", branch, timeout=45)
                    if fr.returncode == 0:
                        fetched = True
                        break
                    fetch_error = (fr.stderr or fr.stdout).strip()[:160]
                except subprocess.TimeoutExpired:
                    fetch_error = f"git fetch origin {branch} timed out"
                    break

    for cand in ("origin/main", "origin/master", "main", "master", "HEAD"):
        r = _git(repo, "rev-parse", "--verify", cand, timeout=5)
        if r.returncode == 0 and (sha := r.stdout.strip()):
            return {
                "ref": cand,
                "sha": sha,
                "fetched_origin": fetched,
                "fetch_error": fetch_error if not fetched else "",
            }
    return {"ref": "HEAD", "sha": "", "fetched_origin": False, "fetch_error": fetch_error}


def _repo_matches_clean_sha(repo: Path, target_sha: str) -> bool:
    if not target_sha:
        return True
    hr = _git(repo, "rev-parse", "HEAD", timeout=5)
    if hr.returncode != 0 or hr.stdout.strip() != target_sha:
        return False
    st = _git(repo, "status", "--porcelain", timeout=10)
    return st.returncode == 0 and not st.stdout.strip()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ZERO_TEST_RE = re.compile(
    r"no\s+test\s+files?\s+found|collected\s+0\s+items|ran\s+0\s+tests|\[\s*no\s+test\s+files\s*\]|0\s+test\s+files",
    re.I,
)
_TEST_COUNT_RE = re.compile(
    r"(?:\b(\d+)\s+passed\b|\bRan\s+(\d+)\s+tests?\b|\b(\d+)\s+passing\b|\btests?\s*:\s*(\d+)\s+passed\b)",
    re.I,
)
_ERR_LINE_RE = re.compile(
    r"(?:^|\s)(?:FAIL\b|ERROR\b|Error:|TypeError:|ReferenceError:|AssertionError|SyntaxError:|"
    r"Failed\s+to\s+resolve|Cannot\s+find|ERR_[A-Z_]+|等待超时|panic:|---\s+FAIL:|E\s+assert)",
    re.I,
)


def _extract_test_diagnostics(output: str, *, cwd: Optional[Path] = None) -> dict[str, Any]:
    """提取回归测试试跑的脱敏诊断摘要（首条有效报错、执行用例数、零用例假绿识别）。"""
    clean = _ANSI_RE.sub("", str(output or "")).replace("\r\n", "\n").replace("\r", "\n")
    if cwd is not None:
        for base_s in (str(cwd), str(cwd.resolve())):
            if base_s and len(base_s) > 4:
                clean = clean.replace(base_s, "<worktree>")
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]

    test_count: Optional[int] = None
    for m in _TEST_COUNT_RE.finditer(clean):
        for g in m.groups():
            if g is not None:
                test_count = int(g)
                break
        if test_count is not None:
            break

    zero_tests = bool(_ZERO_TEST_RE.search(clean)) or (test_count == 0)

    first_err = ""
    for ln in lines:
        if ln.startswith(("[WARN]", "[ELIFECYCLE]", "$ ", "> ")):
            continue
        if _ERR_LINE_RE.search(ln):
            first_err = ln[:180]
            break
    if not first_err:
        for ln in reversed(lines):
            if not ln.startswith(("[ELIFECYCLE]", "⎯", "---")):
                first_err = ln[:180]
                break

    return {
        "zero_tests": zero_tests,
        "test_count": test_count,
        "first_error": first_err,
        "cwd_label": "<worktree>" if cwd is not None else "",
    }


def _workspace_packages_need_build(wt: Path) -> bool:
    """检查 pnpm workspace 中 packages/* 是否有声明 build 脚本但 dist/build 入口尚未生成的共享包。"""
    if not (wt / "pnpm-workspace.yaml").is_file():
        return False
    pkgs_dir = wt / "packages"
    if not pkgs_dir.is_dir():
        return False

    def _entry_paths(val: Any) -> list[str]:
        out: list[str] = []
        if isinstance(val, str):
            out.append(val)
        elif isinstance(val, Mapping):
            for v in val.values():
                out.extend(_entry_paths(v))
        return out

    for pj in sorted(pkgs_dir.glob("*/package.json")):
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        scripts = data.get("scripts") if isinstance(data.get("scripts"), Mapping) else {}
        if not scripts.get("build"):
            continue
        pdir = pj.parent
        entries = [
            *_entry_paths(data.get("main")),
            *_entry_paths(data.get("module")),
            *_entry_paths(data.get("exports")),
        ]
        for rel in entries:
            norm = norm_relpath(rel)
            if not norm or "*" in norm:
                continue
            if norm.startswith(("dist/", "build/", "lib/")) and not (pdir / norm).exists():
                return True
    return False


def _prepare_worktree_deps(main_repo: Path, wt: Path) -> dict[str, Any]:
    """按需为隔离 origin/main worktree 准备依赖与 workspace 共享包产物，避免 pnpm workspace 软链串回主仓旧分支。"""
    # 1) pnpm 仓库：优先用本机共享 store 离线秒建 node_modules（APFS clonefile，workspace 软链精准指向本 wt）
    if (wt / "pnpm-lock.yaml").is_file() and not (wt / "node_modules").exists():
        env = VB.build_command_env(wt)
        for flags in (
            ["pnpm", "install", "--offline", "--frozen-lockfile", "--ignore-scripts"],
            ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts"],
        ):
            try:
                r = subprocess.run(flags, cwd=str(wt), env=env, capture_output=True, text=True, timeout=120, check=False)
                if r.returncode == 0:
                    built_pkgs = False
                    if _workspace_packages_need_build(wt):
                        br = subprocess.run(
                            ["pnpm", "--filter", "./packages/*", "run", "--if-present", "build"],
                            cwd=str(wt),
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=120,
                            check=False,
                        )
                        built_pkgs = br.returncode == 0
                    return {"ready": True, "method": " ".join(flags[:3]), "workspace_packages_built": built_pkgs}
            except (OSError, subprocess.TimeoutExpired):
                break
    # 2) 非 workspace 单包 Node 项目：安全只读软链根 node_modules
    elif (
        (wt / "package.json").is_file()
        and not (wt / "pnpm-workspace.yaml").is_file()
        and (main_repo / "node_modules").is_dir()
        and not (wt / "node_modules").exists()
    ):
        with suppress(OSError):
            (wt / "node_modules").symlink_to(main_repo / "node_modules")
            return {"ready": True, "method": "symlink:node_modules"}
    # 3) Python 虚拟环境只读软链
    for vname in (".venv", "venv"):
        if (main_repo / vname).is_dir() and not (wt / vname).exists():
            with suppress(OSError):
                (wt / vname).symlink_to(main_repo / vname)
    return {"ready": True, "method": "native"}


@contextmanager
def _noop_ctx(repo: Path):
    yield repo, {"ref": "", "sha": "", "fetched_origin": False, "isolated_worktree": False, "isolation_failed": False}


@contextmanager
def _isolated_main_worktree(repo: Path, *, fetch: bool = True):
    """保证读取与验证运行在干净的最新 origin/main 上；若主仓不在干净目标 SHA，则建临时 detached worktree 并在退出时销毁。

    绝不在 worktree 隔离失败时静默退回业务主仓跑命令：失败时 yield (None, {..., isolation_failed: True})，由调用方安全中止。
    """
    info = _resolve_latest_main_ref(repo, fetch=fetch)
    target_sha = info["sha"]
    if not target_sha or _repo_matches_clean_sha(repo, target_sha):
        yield repo, {**info, "isolated_worktree": False, "isolation_failed": False, "deps_prepared": False}
        return

    wt_parent = Path(tempfile.mkdtemp(prefix="hwf-ve-main-"))
    wt_dir = wt_parent / "wt"
    add_r = _git(repo, "worktree", "add", "--detach", str(wt_dir), target_sha, timeout=60)
    if add_r.returncode != 0:
        shutil.rmtree(wt_parent, ignore_errors=True)
        yield None, {
            **info,
            "isolated_worktree": False,
            "isolation_failed": True,
            "worktree_error": (add_r.stderr or add_r.stdout).strip()[:200] or "git worktree add failed",
            "deps_prepared": False,
        }
        return

    meta = {
        **info,
        "isolated_worktree": True,
        "isolation_failed": False,
        "worktree_path": str(wt_dir),
        "deps_prepared": False,
    }
    try:
        yield wt_dir, meta
    finally:
        with suppress(Exception):
            _git(repo, "worktree", "remove", "--force", str(wt_dir), timeout=30)
        with suppress(Exception):
            shutil.rmtree(wt_parent, ignore_errors=True)


def _canon_cmd(cmd: str) -> str:
    """规范化测试命令用于去重，同时保留引号内空格。"""
    raw = str(cmd or "").strip()
    if not raw:
        return ""
    try:
        return shlex.join(shlex.split(raw))
    except ValueError:
        return " ".join(raw.split())


def _run_cmd(cmd: str, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, float]:
    """仅以 argv 列表（shell=False）执行已过安全白名单的只读测试命令，杜绝 shell 注入。"""
    t0 = time.perf_counter()
    safe_ok, safe_err = is_safe_test_command(cmd)
    if not safe_ok:
        return 126, f"blocked unsafe test command: {safe_err}", 0.0
    try:
        argv = shlex.split(str(cmd or "").strip())
    except ValueError as exc:
        return 126, f"invalid test command syntax: {exc}", 0.0
    try:
        r = subprocess.run(
            argv,
            shell=False,
            cwd=str(cwd),
            env=VB.build_command_env(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        return r.returncode, out, round(time.perf_counter() - t0, 2)
    except FileNotFoundError as exc:
        return 127, f"command not found: {exc}", round(time.perf_counter() - t0, 2)
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout_s}s", round(time.perf_counter() - t0, 2)


def _slug_id(prefix: str, text: str) -> str:
    core = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:32]
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
    return f"{prefix}_{core}_{h}" if core else f"{prefix}_{h}"


_MONOREPO_ROOTS = frozenset({"apps", "packages", "layers", "services"})


def _dir_prefix(path: str, depth: int = 2) -> str:
    if "{" in path or "}" in path:
        return ""
    parts = [p for p in norm_relpath(path).split("/") if p]
    if len(parts) <= 1:
        return ""
    eff_depth = depth
    if parts[0] in _MONOREPO_ROOTS and len(parts) >= 4:
        # Monorepo 下避免 apps/studio/src/canvas-v2/foo.ts 被截断为整个 apps/studio
        eff_depth = 4 if (len(parts) >= 5 and parts[2] == "src") else 3
    return "/".join(parts[: min(eff_depth, len(parts) - 1)])


def _is_overly_broad_test_glob(glob: str) -> bool:
    """拦截指向整仓或整个 monorepo 应用根的过宽路径（如 **/*、apps/studio/**），避免定向回归单测泛触发。"""
    norm = norm_relpath(glob).rstrip("/")
    if not norm or norm in ("*", "**", "**/*"):
        return True
    parts = [p for p in norm.split("/") if p]
    if len(parts) == 2 and parts[0] in _MONOREPO_ROOTS and parts[1] in ("*", "**"):
        return True
    if len(parts) == 3 and parts[0] in _MONOREPO_ROOTS and parts[2] in ("*", "**"):
        return True
    return False


def _retired_cmd_set(manifest: Mapping[str, Any]) -> set[str]:
    rg = manifest.get("retired_gates")
    if not isinstance(rg, Mapping):
        return set()
    return {
        " ".join(str(v.get("cmd") or "").split())
        for v in rg.values()
        if isinstance(v, Mapping) and str(v.get("cmd") or "").strip()
    }


def _parse_sediment_lines(text: str) -> list[dict[str, Any]]:
    """解析评审/测试报告中的「验证沉淀：模式 ｜ 机械化方式 ｜ 路径 [｜ regex:`...`]」行。"""
    out: list[dict[str, Any]] = []
    for m in _SEDIMENT_RE.finditer(text or ""):
        raw = m.group(1).strip()
        if not raw:
            continue
        parts = [p.strip() for p in re.split(r"\s*[|｜]\s*", raw) if p.strip()]
        summary = parts[0] if parts else raw
        kind = parts[1] if len(parts) >= 2 else "未分类"
        globs_raw = parts[2] if len(parts) >= 3 else ""
        globs = VB.split_and_expand_globs(globs_raw)
        rx_m = _REGEX_INLINE_RE.search(raw)
        out.append({
            "raw": raw,
            "summary": summary[:200],
            "kind": kind[:60],
            "globs": globs,
            "pattern": rx_m.group(1).strip() if rx_m else "",
        })
    return out


def _commit_diff(repo: Path, sha: str) -> str:
    if not sha:
        return ""
    r = _git(repo, "-c", "core.quotePath=false", "show", "--format=", "--unified=0", sha)
    return r.stdout[: VB.MAX_DIFF_BYTES] if r.returncode == 0 else ""


def _range_diff(repo: Path, base_sha: str, head_sha: str) -> str:
    if not (base_sha and head_sha):
        return ""
    r = _git(repo, "-c", "core.quotePath=false", "diff", "--unified=0", f"{base_sha}..{head_sha}")
    return r.stdout[: VB.MAX_DIFF_BYTES] if r.returncode == 0 else ""


def _commit_files(repo: Path, sha: str) -> list[str]:
    if not sha:
        return []
    r = _git(repo, "-c", "core.quotePath=false", "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []


def capture_learnings(
    repo: str | Path,
    *,
    task: str = "",
    source: str = "task_wrapup",
    review_files: Sequence[str | Path] = (),
    bad_sha: str = "",
    good_sha: str = "",
    bad_diff: str = "",
    good_diff: str = "",
    test_cmd: str = "",
    pattern: str = "",
    rule_id: str = "",
    globs: Sequence[str] = (),
    message: str = "",
    fix_hint: str = "",
    scope: str = "prod_code",
    state_root: Optional[str | Path] = None,
) -> dict[str, Any]:
    """从任务记录、评审报告、test-evidence 红绿留证或显式样本采集结构化验证学习条目。"""
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    bdir = VB.bases_root(state_root) / ident["slug"]
    bdir.mkdir(parents=True, exist_ok=True)
    learnings_p = bdir / "learnings.jsonl"
    existing_ids = {str(r.get("learning_id") or "") for r in read_jsonl(learnings_p)}

    new_entries: list[dict[str, Any]] = []
    now_s = iso_local()

    def _queue(entry: dict[str, Any]) -> None:
        sig = hashlib.sha256(
            json.dumps(
                {
                    "task": entry.get("task"),
                    "source": entry.get("source"),
                    "summary": entry.get("summary"),
                    "pattern": entry.get("pattern"),
                    "test_cmd": entry.get("test_cmd"),
                    "bad_sha": entry.get("bad_sha"),
                    "good_sha": entry.get("good_sha"),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:12]
        lid = f"lrn-{sig}"
        if lid in existing_ids:
            return
        existing_ids.add(lid)
        new_entries.append({"learning_id": lid, "at": now_s, "repo_id": ident["repo_id"], **entry})

    # 1. Explicit rule / test / diff sample passed via CLI or API
    if pattern or test_cmd or (bad_sha and good_sha) or (bad_diff and good_diff):
        touched_files = _commit_files(root, good_sha) if good_sha else []
        prod_dirs = sorted({d for f in touched_files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
        _queue({
            "task": task,
            "source": source,
            "summary": message or f"显式验证沉淀（{source}）",
            "rule_id": rule_id,
            "pattern": pattern,
            "scope": scope,
            "globs": list(globs),
            "fix_hint": fix_hint,
            "test_cmd": test_cmd,
            "bad_sha": bad_sha,
            "good_sha": good_sha,
            "bad_diff": bad_diff,
            "good_diff": good_diff,
            "prod_dirs": prod_dirs,
            "status": "pending",
        })

    # 2. Scan task directory artifacts automatically (reviews, dev-review-loop bounces, test-evidence, testing reports)
    main_root = Path(ident["main_root"])
    tdir = (main_root / ".hwf/tmp" / task) if task else None
    md_files: list[tuple[str, Path]] = [(source, Path(p).expanduser().resolve()) for p in review_files if Path(p).is_file()]
    bounce_pairs: list[tuple[str, str, str]] = []

    if tdir and tdir.is_dir():
        for rf in iter_manual_review_files(tdir):
            md_files.append(("review", rf))
        for rf in sorted(tdir.glob("loop-*/**/review-r*.md")):
            md_files.append(("review", rf))
        for tf in sorted(tdir.glob("testing/**/*.md")):
            md_files.append(("test_escape", tf))

        # Extract dev-review-loop reject -> pass SHA pairs from review-budget.json
        rb = read_json_dict(tdir / "review-budget.json", strict=False)
        for wt_info in (rb.get("worktrees") or {}).values() if isinstance(rb.get("worktrees"), Mapping) else ():
            hist = wt_info.get("history") if isinstance(wt_info, Mapping) else None
            if not isinstance(hist, list):
                continue
            last_bad = ""
            for h in hist:
                if not isinstance(h, Mapping):
                    continue
                v, sha = str(h.get("verdict") or ""), str(h.get("head_sha") or "")
                if v == "needs_fix" and sha:
                    last_bad = sha
                elif v == "pass" and sha and last_bad and last_bad != sha:
                    bounce_pairs.append((last_bad, sha, str(h.get("run_dir") or "")))
                    last_bad = ""

        # Extract green test-evidence.py runs (especially debug / high-risk fixes!)
        for run_f in sorted(tdir.rglob("run.json")):
            rj = read_json_dict(run_f, strict=False)
            if rj.get("phase") == "green" and rj.get("test_exit_code") == 0 and rj.get("source_unchanged") is True:
                cmd_val = rj.get("command") or rj.get("cmd")
                cmd_str = shlex.join([str(x) for x in cmd_val]) if isinstance(cmd_val, list) else str(cmd_val or "").strip()
                head_s = str(rj.get("head") or "").strip()
                files = _commit_files(root, head_s) if head_s else []
                prod_dirs = sorted({d for f in files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
                if cmd_str and prod_dirs:
                    _queue({
                        "task": task,
                        "source": "debug_fix",
                        "summary": f"回归留证单测绑定（{task}）",
                        "test_cmd": cmd_str,
                        "good_sha": head_s,
                        "prod_dirs": prod_dirs,
                        "globs": [f"{d}/**" for d in prod_dirs],
                        "status": "pending",
                    })

    # Parse 「验证沉淀：...」 lines from review/test markdown reports（按 run_dir 精确绑定对应返修版本对）
    default_bad, default_good = (bounce_pairs[-1][0], bounce_pairs[-1][1]) if bounce_pairs else (bad_sha, good_sha)
    pair_by_run_dir: dict[Path, tuple[str, str]] = {}
    for b_s, g_s, rdir_s in bounce_pairs:
        if rdir_s:
            with suppress(OSError):
                pair_by_run_dir[Path(rdir_s).expanduser().resolve()] = (b_s, g_s)
    for src_kind, fp in md_files:
        txt = fp.read_text(encoding="utf-8", errors="replace")
        r_bad, r_good = default_bad, default_good
        with suppress(OSError):
            fp_parent = fp.parent.resolve()
            if fp_parent in pair_by_run_dir:
                r_bad, r_good = pair_by_run_dir[fp_parent]
        for item in _parse_sediment_lines(txt):
            _queue({
                "task": task,
                "source": src_kind,
                "summary": item["summary"],
                "kind": item["kind"],
                "globs": item["globs"],
                "pattern": item["pattern"],
                "bad_sha": r_bad,
                "good_sha": r_good,
                "report_file": VB.portable_report_path(fp, main_root),
                "prod_dirs": sorted({d for g in item["globs"] if (d := _dir_prefix(g.replace("*", "x")))}),
                "status": "pending",
            })

    # Record directory escape pressure from review bounces even if no explicit sediment line was written
    for b_sha, g_sha, _ in bounce_pairs:
        files = _commit_files(root, g_sha)
        prod_dirs = sorted({d for f in files if not VB.classify_file(f)[1] and (d := _dir_prefix(f))})
        if prod_dirs:
            _queue({
                "task": task,
                "source": "review_bounce",
                "summary": f"评审打回返修（{b_sha[:8]} -> {g_sha[:8]}）",
                "bad_sha": b_sha,
                "good_sha": g_sha,
                "prod_dirs": prod_dirs,
                "status": "pending",
            })

    if new_entries:
        with file_lock(bdir / "base.lock"):
            VB.save_local_meta(bdir, main_root=str(main_root))
            for e in new_entries:
                append_jsonl(learnings_p, e)
        VB.try_sync_push(state_root=state_root, reason=f"capture: {ident['repo_id']} (+{len(new_entries)})")

    return {
        "ok": True,
        "repo_id": ident["repo_id"],
        "base_dir": str(bdir),
        "captured_count": len(new_entries),
        "entries": new_entries,
    }


def scan_recent_hotfixes(repo: Path, *, days: int = 7) -> dict[str, Any]:
    """扫描主分支近 N 天的回滚/热修提交，输出 7 天逃逸率与目录热点。"""
    ref = "HEAD"
    for cand in ("origin/main", "main", "origin/master", "master", "HEAD"):
        if _git(repo, "rev-parse", "--verify", cand).returncode == 0:
            ref = cand
            break
    r = _git(repo, "log", f"--since={days} days ago", "--no-merges", "--format=%H|%s", ref)
    if r.returncode != 0:
        return {"total_commits": 0, "hotfix_count": 0, "rate": 0.0, "samples": [], "hot_dirs": []}
    lines = [ln for ln in r.stdout.splitlines() if "|" in ln]
    samples: list[dict[str, str]] = []
    dir_hits: Counter[str] = Counter()
    for ln in lines:
        sha, subj = ln.split("|", 1)
        if _REVERT_RE.search(subj.strip()):
            samples.append({"sha": sha[:12], "subject": subj.strip()[:120]})
            for fp in _commit_files(repo, sha):
                if not VB.classify_file(fp)[1] and (d := _dir_prefix(fp)):
                    dir_hits[d] += 1
    total = len(lines)
    return {
        "total_commits": total,
        "hotfix_count": len(samples),
        "rate": round(len(samples) / total, 4) if total else 0.0,
        "samples": samples[:10],
        "hot_dirs": [d for d, _ in dir_hits.most_common(5)],
    }


def evolve_repository(
    repo: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    backtest_limit: int = VB.BACKTEST_COMMITS,
    run_fn: Callable[[str, Path, float], tuple[int, str, float]] = _run_cmd,
    now_ts: Optional[float] = None,
    fetch_origin: bool = True,
) -> dict[str, Any]:
    """
    执行单仓库受控迭代：
      1. 绑定验证通过的定向回归测试到 on_paths（拒绝整仓/整应用过宽路径，跳过已退场门禁，在干净最新 origin/main 隔离 worktree 试跑）；
      2. 对显式传入正则模式的候选规则执行四道沙盒校验（不再自动晋升高危域，高危域仅由初始探测/仓库契约/显式维护）；
      3. 自动退场误报 >=2 次或满 30 天零命中的旧演进规则，以及已被非演进活跃门禁重复覆盖的旧演进测试。
    """
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    bdir = VB.bases_root(state_root) / ident["slug"]
    manifest_p = bdir / "manifest.yaml"
    if not manifest_p.is_file():
        b_mod = load_script("verify-bootstrap.py", module_name="hwf_verify_bootstrap")
        b_mod.bootstrap_repository(root, state_root=state_root, skip_calibration=True)

    now = now_ts if now_ts is not None else time.time()
    now_s = iso_local(now)
    learnings_p = bdir / "learnings.jsonl"
    rules_p = bdir / "rules.yaml"

    activated_rules: list[dict[str, Any]] = []
    pending_review_rules: list[dict[str, Any]] = []
    bound_tests: list[dict[str, Any]] = []
    promoted_domains: list[str] = []
    retired_rules: list[dict[str, Any]] = []
    base_meta: dict[str, Any] = {}

    # 仅在存在待处理学习项需要试跑测试或四道沙盒时才拉最新 origin/main 并隔离 worktree
    pre_learnings = read_jsonl(learnings_p)
    has_pending = any(isinstance(x, Mapping) and str(x.get("status") or "pending") == "pending" for x in pre_learnings)

    with (_isolated_main_worktree(root, fetch=fetch_origin) if has_pending else _noop_ctx(root)) as (eval_root, base_meta):
        if base_meta.get("isolation_failed") or eval_root is None:
            return {
                "ok": False,
                "repo_id": ident["repo_id"],
                "base_dir": str(bdir),
                "base_ref": base_meta.get("ref") or "",
                "base_sha": (base_meta.get("sha") or "")[:12],
                "fetched_origin": bool(base_meta.get("fetched_origin")),
                "isolated_worktree": False,
                "isolation_failed": True,
                "error": "isolation_failed",
                "worktree_error": base_meta.get("worktree_error") or "failed to create isolated worktree",
                "activated_rules": [],
                "bound_tests": [],
                "promoted_domains": [],
                "retired_rules": [],
                "pending_for_review": [],
            }
        deps_done = False

        def _run_in_main(cmd_str: str) -> tuple[int, str, float]:
            nonlocal deps_done
            if base_meta.get("isolated_worktree") and not deps_done and run_fn is _run_cmd:
                _prepare_worktree_deps(root, eval_root)
                deps_done = True
            return run_fn(cmd_str, eval_root, 60.0)

        with file_lock(bdir / "base.lock"):
            manifest = VB.load_yaml(manifest_p, default={})
            rules_doc = VB.load_yaml(
                rules_p,
                default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": []},
            )
            before_m = VB.clone_plain(manifest)
            before_r = VB.clone_plain(rules_doc)
            rules_list: list[dict[str, Any]] = list(rules_doc.get("rules") or ())
            pending_list: list[dict[str, Any]] = list(rules_doc.get("pending_candidates") or ())
            on_paths: list[dict[str, Any]] = list(manifest.get("on_paths") or ())
            high_risk: list[str] = list(manifest.get("high_risk_domains") or ())

            existing_rule_ids = {str(r.get("id") or "") for r in rules_list if isinstance(r, Mapping)}
            existing_rule_pats = {str(r.get("pattern") or "") for r in rules_list if isinstance(r, Mapping) and r.get("status") == "enforced"}
            existing_pending_ids = {str(r.get("learning_id") or "") for r in pending_list if isinstance(r, Mapping)}
            existing_cmds = {_canon_cmd(str(g.get("cmd") or "")) for g in (*on_paths, *(manifest.get("always") or ())) if isinstance(g, Mapping)}
            retired_gates_map = dict(manifest.get("retired_gates") or {}) if isinstance(manifest.get("retired_gates"), Mapping) else {}
            retired_cmds = {_canon_cmd(c) for c in _retired_cmd_set(manifest)}

            learnings = read_jsonl(learnings_p)
            processed_ids: set[str] = set()
            pending_added = False

            for lrn in learnings:
                if not isinstance(lrn, Mapping):
                    continue
                lid = str(lrn.get("learning_id") or "")
                if str(lrn.get("status") or "pending") != "pending":
                    continue

                # 1. Bind proven targeted regression test command into on_paths
                raw_tcmd = str(lrn.get("test_cmd") or "").strip()
                tcmd = _canon_cmd(raw_tcmd)
                if tcmd and tcmd in retired_cmds:
                    processed_ids.add(lid)
                elif tcmd and tcmd not in existing_cmds:
                    raw_globs = [str(g).strip() for g in (lrn.get("globs") or ()) if str(g).strip()]
                    if not raw_globs:
                        raw_globs = [f"{d}/**" for d in (lrn.get("prod_dirs") or ()) if d]
                    narrow_globs = [g for g in raw_globs if not _is_overly_broad_test_glob(g)]
                    gid = _slug_id("evolved_test", f"{lrn.get('task') or ''}_{tcmd}")
                    safe_ok, safe_err = is_safe_test_command(raw_tcmd)
                    if gid in retired_gates_map:
                        processed_ids.add(lid)
                    elif not safe_ok:
                        if lid not in existing_pending_ids:
                            pending_list.append({
                                "learning_id": lid,
                                "kind": "test_bind_failed",
                                "summary": lrn.get("summary") or raw_tcmd,
                                "test_cmd": raw_tcmd,
                                "globs": raw_globs,
                                "reason": f"回归测试命令未通过安全白名单：{safe_err}",
                                "at": now_s,
                            })
                            existing_pending_ids.add(lid)
                            pending_added = True
                        processed_ids.add(lid)
                    elif not narrow_globs:
                        if lid not in existing_pending_ids:
                            pending_list.append({
                                "learning_id": lid,
                                "kind": "test_bind_failed",
                                "summary": lrn.get("summary") or raw_tcmd,
                                "test_cmd": raw_tcmd,
                                "globs": raw_globs,
                                "reason": "回归单测触发路径过宽（整仓或整应用通配），已转入待核查限定模块目录",
                                "at": now_s,
                            })
                            existing_pending_ids.add(lid)
                            pending_added = True
                        processed_ids.add(lid)
                    else:
                        rc, out, dur_s = _run_in_main(raw_tcmd)
                        tdiag = _extract_test_diagnostics(out, cwd=eval_root)
                        if rc == 0 and dur_s <= 60.0 and not tdiag["zero_tests"]:
                            gate_entry = {
                                "id": gid,
                                "paths": narrow_globs,
                                "cmd": raw_tcmd,
                                "timeout_s": 90,
                                "source": f"auto-evolved:{lrn.get('task') or lid}",
                                "fix_hint": f"回归测试失败（来源：{lrn.get('summary') or lid}）",
                                "baseline_duration_s": dur_s,
                            }
                            on_paths.append(gate_entry)
                            existing_cmds.add(tcmd)
                            bound_tests.append(gate_entry)
                            processed_ids.add(lid)
                        elif rc != 0 or tdiag["zero_tests"]:
                            if lid not in existing_pending_ids:
                                err_hint = f"：{tdiag['first_error']}" if tdiag["first_error"] else ""
                                fail_kind = "未执行任何用例" if (rc == 0 and tdiag["zero_tests"]) else f"rc={rc}，耗时 {dur_s}s"
                                pending_list.append({
                                    "learning_id": lid,
                                    "kind": "test_bind_failed",
                                    "summary": lrn.get("summary") or raw_tcmd,
                                    "test_cmd": raw_tcmd,
                                    "reason": f"回归命令试跑失败（{fail_kind}）{err_hint}"[:260],
                                    "test_error_excerpt": tdiag["first_error"],
                                    "test_cwd": tdiag["cwd_label"],
                                    **({"test_count_hint": tdiag["test_count"]} if tdiag["test_count"] is not None else {}),
                                    "at": now_s,
                                })
                                existing_pending_ids.add(lid)
                                pending_added = True
                            processed_ids.add(lid)

                # 2. Candidate declarative rule -> 4-gate sandbox verify (Decision 2A)
                pat = str(lrn.get("pattern") or "").strip()
                if pat and pat not in existing_rule_pats:
                    rid = str(lrn.get("rule_id") or "").strip() or _slug_id("evolved", str(lrn.get("summary") or pat))
                    if rid in existing_rule_ids:
                        rid = _slug_id("evolved", f"{rid}_{lid}")
                    b_diff = str(lrn.get("bad_diff") or "") or _commit_diff(eval_root, str(lrn.get("bad_sha") or ""))
                    g_diff = str(lrn.get("good_diff") or "") or (
                        _range_diff(eval_root, str(lrn.get("bad_sha") or ""), str(lrn.get("good_sha") or ""))
                        if (lrn.get("bad_sha") and lrn.get("good_sha"))
                        else _commit_diff(eval_root, str(lrn.get("good_sha") or ""))
                    )
                    cand_rule = {
                        "id": rid,
                        "origin": f"{lrn.get('task') or lrn.get('source')}/{lid}",
                        "scope": str(lrn.get("scope") or "prod_code"),
                        "globs": list(lrn.get("globs") or ()),
                        "added_only": True,
                        "pattern": pat,
                        "message": str(lrn.get("summary") or rid),
                        "fix_hint": str(lrn.get("fix_hint") or "按规则说明修复该反模式"),
                        "severity": "error",
                        "protected": False,
                        "created_at": now_s,
                    }
                    excl = [s for s in (str(lrn.get("bad_sha") or ""),) if s]
                    sb = VB.sandbox_verify_rule(
                        eval_root,
                        cand_rule,
                        bad_diff=b_diff,
                        good_diff=g_diff,
                        exclude_shas=excl,
                        backtest_limit=backtest_limit,
                    )
                    if sb["passed"]:
                        enforced = {
                            **cand_rule,
                            "status": "enforced",
                            "sandbox_verified": {
                                "positive_hit": sb["positive_hit"],
                                "negative_pass": sb["negative_pass"],
                                "backtest_commits": sb["backtest_commits"],
                                "backtest_false_positives": sb["backtest_false_positives"],
                                "latency_ms": sb["latency_ms"],
                                "verified_at": now_s,
                            },
                            "stats": {"evals": 0, "hits": 0, "false_positives": 0, "last_hit_at": ""},
                        }
                        rules_list.append(enforced)
                        existing_rule_ids.add(rid)
                        existing_rule_pats.add(pat)
                        activated_rules.append(enforced)
                    else:
                        if lid not in existing_pending_ids:
                            pending_list.append({
                                "learning_id": lid,
                                "kind": "rule_sandbox_rejected",
                                "rule_id": rid,
                                "summary": cand_rule["message"],
                                "pattern": pat,
                                "globs": cand_rule["globs"],
                                "reject_reasons": sb["reject_reasons"],
                                "backtest_samples": sb["backtest_samples"],
                                "at": now_s,
                            })
                            existing_pending_ids.add(lid)
                            pending_review_rules.append(pending_list[-1])
                    processed_ids.add(lid)
                elif not tcmd and not pat and lrn.get("source") in ("review", "test_escape"):
                    # Prose-only 「验证沉淀」 clue without regex/test_cmd -> surface in retrospect candidates!
                    if lid not in existing_pending_ids:
                        pending_list.append({
                            "learning_id": lid,
                            "kind": "manual_guard_candidate",
                            "summary": lrn.get("summary") or "",
                            "suggested_kind": lrn.get("kind") or "",
                            "globs": lrn.get("globs") or [],
                            "task": lrn.get("task") or "",
                            "at": now_s,
                        })
                        existing_pending_ids.add(lid)
                        pending_review_rules.append(pending_list[-1])
                    processed_ids.add(lid)

            # 3. 高危域不再按“2单打回”自动晋升（防止高频常规开发目录污染 high_risk_domains）；
            #    高危域仅由初始目录探测、仓库契约或显式维护产生。

            # 4. Auto-retire stale (30d zero-hit) or noisy (>=2 false positives) evolved rules
            for r in rules_list:
                if not isinstance(r, dict) or r.get("status") != "enforced" or r.get("protected"):
                    continue
                st = r.get("stats") if isinstance(r.get("stats"), Mapping) else {}
                fps = int(st.get("false_positives") or 0)
                ev = int(st.get("evals") or 0)
                hits = int(st.get("hits") or 0)
                created_ts = parse_iso_ts(str(r.get("created_at") or "")) or now
                age_days = (now - created_ts) / 86400.0
                if fps >= VB.MAX_FALSE_POSITIVES:
                    r["status"] = "retired"
                    r["retired_at"] = now_s
                    r["retired_reason"] = f"auto_retired_false_positive({fps})"
                    retired_rules.append({"id": r["id"], "reason": r["retired_reason"]})
                elif age_days >= VB.RETIRE_DAYS and ev >= VB.RETIRE_MIN_EVALS and hits == 0:
                    r["status"] = "retired"
                    r["retired_at"] = now_s
                    r["retired_reason"] = f"auto_retired_zero_hits({ev} evals in {age_days:.0f}d)"
                    retired_rules.append({"id": r["id"], "reason": r["retired_reason"]})

            mutated = bool(activated_rules or bound_tests or promoted_domains or retired_rules or pending_review_rules or pending_added)
            if mutated:
                manifest["on_paths"] = on_paths
                manifest["high_risk_domains"] = high_risk
                manifest["updated_at"] = now_s
                rules_doc["rules"] = rules_list
                rules_doc["pending_candidates"] = pending_list[-200:]
                rules_doc["updated_at"] = now_s
                VB.dump_yaml(manifest_p, manifest)
                VB.dump_yaml(rules_p, rules_doc)
                if activated_rules or bound_tests or promoted_domains or retired_rules:
                    VB.record_changelog(
                        bdir,
                        action="auto_evolve",
                        summary=(
                            f"自动迭代：生效规则 +{len(activated_rules)}，绑定回归测试 +{len(bound_tests)}，"
                            f"晋升高危域 +{len(promoted_domains)}，退场 -{len(retired_rules)}"
                        ),
                        before_manifest=before_m,
                        before_rules=before_r,
                        meta={
                            "base_ref": base_meta.get("ref") or "",
                            "base_sha": (base_meta.get("sha") or "")[:12],
                            "activated_rules": [r["id"] for r in activated_rules],
                            "bound_tests": [g["id"] for g in bound_tests],
                            "promoted_domains": promoted_domains,
                            "retired_rules": retired_rules,
                        },
                    )

            # Mark processed learnings cleanly so they don't re-run every evolution cycle
            if processed_ids and learnings:
                updated_lines = []
                for lrn in learnings:
                    if isinstance(lrn, dict) and str(lrn.get("learning_id") or "") in processed_ids:
                        lrn = {**lrn, "status": "processed", "processed_at": now_s}
                    updated_lines.append(json.dumps(lrn, ensure_ascii=False))
                atomic_write_text(learnings_p, "\n".join(updated_lines) + "\n")

    if activated_rules or bound_tests or promoted_domains or retired_rules or pending_review_rules or pending_added or processed_ids:
        VB.try_sync_push(state_root=state_root, reason=f"evolve: {ident['repo_id']}")

    return {
        "ok": True,
        "repo_id": ident["repo_id"],
        "base_dir": str(bdir),
        "base_ref": base_meta.get("ref") or "",
        "base_sha": (base_meta.get("sha") or "")[:12],
        "fetched_origin": bool(base_meta.get("fetched_origin")),
        "isolated_worktree": bool(base_meta.get("isolated_worktree")),
        "activated_rules": [{"id": r["id"], "message": r["message"]} for r in activated_rules],
        "bound_tests": [{"id": g["id"], "cmd": g["cmd"], "paths": g["paths"]} for g in bound_tests],
        "promoted_domains": promoted_domains,
        "retired_rules": retired_rules,
        "pending_for_review": pending_review_rules,
    }


def summarize_repo_base(repo: str | Path, *, state_root: Optional[str | Path] = None, since_ts: float = 0.0) -> dict[str, Any]:
    """生成单个仓库验证基座的信任度与健康摘要（供 CLI status 与 retrospect 看板使用）。"""
    root = Path(repo).expanduser().resolve()
    bdir = VB.base_dir_for(root, state_root=state_root)
    return _summarize_base_dir(bdir, repo_path=root, since_ts=since_ts)


def _summarize_base_dir(bdir: Path, *, repo_path: Optional[Path] = None, since_ts: float = 0.0) -> dict[str, Any]:
    manifest = VB.load_yaml(bdir / "manifest.yaml", default={})
    rules_doc = VB.load_yaml(bdir / "rules.yaml", default={})
    baselines = read_json_dict(bdir / "baselines.json", strict=False)
    tel_rows = read_jsonl(bdir / "telemetry.jsonl")
    raw_learnings = read_jsonl(bdir / "learnings.jsonl")

    in_win = [
        r for r in tel_rows
        if r.get("event") == "gate_run" and (not since_ts or (parse_iso_ts(str(r.get("at") or "")) or 0.0) >= since_ts)
    ]
    first_runs = [r for r in in_win if r.get("first_try")]
    first_pass = sum(1 for r in first_runs if r.get("exit_code") == 0)
    gate_blocks = sum(1 for r in in_win if r.get("exit_code") == VB.EXIT_VIOLATION)
    gate_env_errors = sum(1 for r in in_win if r.get("exit_code") == VB.EXIT_ENV_ERROR)

    all_gates = [g for g in (*(manifest.get("always") or ()), *(manifest.get("on_paths") or ())) if isinstance(g, Mapping)]
    evolved_test_ids = {
        str(g.get("id") or "")
        for g in all_gates
        if str(g.get("source") or "").startswith(("auto-evolved", "migrated")) and g.get("id")
    }
    uncalibrated_gates = sum(1 for g in all_gates if str(g.get("calibrated") or "") == "skipped")

    rules = [r for r in (rules_doc.get("rules") or ()) if isinstance(r, Mapping)]
    enforced = [r for r in rules if r.get("status") == "enforced"]
    retired = [r for r in rules if r.get("status") == "retired"]
    enforced_ids = {str(r.get("id") or "") for r in enforced if r.get("id")}
    total_evals = sum(int((r.get("stats") or {}).get("evals") or 0) for r in rules)
    total_hits = sum(int((r.get("stats") or {}).get("hits") or 0) for r in rules)
    total_fp = sum(int((r.get("stats") or {}).get("false_positives") or 0) for r in rules)
    zero_hit_enforced = sum(1 for r in enforced if int((r.get("stats") or {}).get("hits") or 0) == 0)

    rule_hits: Counter[str] = Counter()
    evolved_test_catches = 0
    evolved_test_independent_catches = 0
    evolved_test_caught_ids: Counter[str] = Counter()
    evolved_rule_hits_win = 0
    cmd_run_counts: Counter[str] = Counter()
    cmd_total_ms: Counter[str] = Counter()
    cmd_env_err_counts: Counter[str] = Counter()
    sha_statuses: dict[str, set[str]] = {}
    for r in in_win:
        st_str = str(r.get("status") or "")
        if sha_k := str(r.get("head_sha") or "").strip():
            sha_statuses.setdefault(sha_k, set()).add(st_str)
        for cid, dms in (r.get("cmd_durations_ms") or {}).items() if isinstance(r.get("cmd_durations_ms"), Mapping) else ():
            cmd_run_counts[str(cid)] += 1
            cmd_total_ms[str(cid)] += float(dms or 0.0)
        env_err_set = {str(x) for x in (r.get("cmd_env_errors") or ()) if str(x)}
        for ecid in env_err_set:
            cmd_env_err_counts[ecid] += 1
        for rid, cnt in (r.get("rule_hits") or {}).items() if isinstance(r.get("rule_hits"), Mapping) else ():
            n_cnt = int(cnt or 0)
            rule_hits[str(rid)] += n_cnt
            if str(rid) in enforced_ids or str(rid).startswith("evolved_"):
                evolved_rule_hits_win += n_cnt
        # 严禁把 env_error（或 ENOEXEC 等非真实违规）计入演进回归测试抓虫收益
        is_real_violation = r.get("exit_code") == VB.EXIT_VIOLATION and st_str in ("", "violation")
        if not is_real_violation:
            continue
        raw_fails = [str(fid) for fid in (r.get("cmd_failures") or ()) if str(fid) and str(fid) not in env_err_set] if isinstance(r.get("cmd_failures"), list) else []
        ev_fails = [sfid for sfid in raw_fails if sfid in evolved_test_ids or sfid.startswith("evolved_test_")]
        non_ev_fails = [sfid for sfid in raw_fails if sfid not in ev_fails]
        if ev_fails:
            evolved_test_catches += len(ev_fails)
            for sfid in ev_fails:
                evolved_test_caught_ids[sfid] += 1
            if not non_ev_fails and not (r.get("rule_hits") or {}):
                evolved_test_independent_catches += 1
    flaky_shas = sorted(sha for sha, sts in sha_statuses.items() if "passed" in sts and ("violation" in sts or "env_error" in sts))
    cmd_hotspots = [
        {"cmd_id": cid, "runs": int(cmd_run_counts[cid]), "total_s": round(ms / 1000.0, 1)}
        for cid, ms in cmd_total_ms.most_common(6)
    ]

    # Deduplicate append-only learnings.jsonl by learning_id (keep latest state)
    dedup_learnings: dict[str, Mapping[str, Any]] = {}
    for idx, lrn in enumerate(raw_learnings):
        if not isinstance(lrn, Mapping):
            continue
        lid = str(lrn.get("learning_id") or f"anon-{idx}")
        dedup_learnings[lid] = lrn
    uniq_learnings = list(dedup_learnings.values())
    win_learnings = [
        x for x in uniq_learnings
        if not since_ts or (parse_iso_ts(str(x.get("at") or "")) or 0.0) >= since_ts
    ]
    by_source = Counter(str(x.get("source") or "unknown") for x in uniq_learnings)
    win_by_source = Counter(str(x.get("source") or "unknown") for x in win_learnings)
    explicit_total = sum(1 for x in uniq_learnings if str(x.get("source") or "") in ("review", "test_escape", "explicit"))
    explicit_win = sum(1 for x in win_learnings if str(x.get("source") or "") in ("review", "test_escape", "explicit"))
    tasks_with_learnings_win = sorted({str(x.get("task") or "") for x in win_learnings if str(x.get("task") or "").strip()})

    all_pending = [c for c in (rules_doc.get("pending_candidates") or ()) if isinstance(c, Mapping)]
    all_resolved = [c for c in (rules_doc.get("resolved_candidates") or ()) if isinstance(c, Mapping)]
    pending_test_gaps = [c for c in all_pending if str(c.get("synth_status") or "") in _TEST_GAP_STATUSES]
    pending_actionable = [c for c in all_pending if str(c.get("synth_status") or "") not in _TEST_GAP_STATUSES]
    auto_archived = [c for c in all_resolved if str(c.get("decision") or "") in _AUTO_ARCHIVED_DECISIONS]
    pending_by_kind = Counter(str(c.get("kind") or "unknown") for c in all_pending)
    automated_assets = len(enforced) + len(evolved_test_ids)
    conv_denom = automated_assets + len(all_pending)
    conversion_rate = round(automated_assets / conv_denom, 3) if conv_denom else None

    repo_id_str = str(manifest.get("repo_id") or bdir.name)
    short_repo = "/".join(repo_id_str.split("/")[-2:]) if "/" in repo_id_str else repo_id_str
    test_gap_bundle = (
        {
            "repo_id": repo_id_str,
            "short_repo": short_repo,
            "slug": bdir.name,
            "count": len(pending_test_gaps),
            "learning_ids": [str(c.get("learning_id") or "") for c in pending_test_gaps if c.get("learning_id")],
            "plain_highlights": [
                str(c.get("plain_impact") or c.get("summary") or c.get("learning_id") or "")[:120]
                for c in pending_test_gaps[:4]
            ],
            "items": [
                {
                    "learning_id": str(c.get("learning_id") or ""),
                    "summary": str(c.get("summary") or ""),
                    "plain_impact": str(c.get("plain_impact") or ""),
                    "suggested_test": str(c.get("suggested_test") or ""),
                    "globs": list(c.get("globs") or ()),
                    "reason": str(c.get("synth_reason") or c.get("reason") or ""),
                }
                for c in pending_test_gaps
            ],
        }
        if pending_test_gaps else None
    )

    # Top 3 baseline debt items for bi-weekly weeding list
    debt_items = sorted(
        (
            {"gate_id": gid, "issue_count": int(info.get("issue_count") or 0)}
            for gid, info in (baselines.get("commands") or {}).items()
            if isinstance(info, Mapping) and int(info.get("issue_count") or 0) > 0
        ),
        key=lambda x: x["issue_count"],
        reverse=True,
    )

    mroot = repo_path or VB.load_local_main_root(bdir, manifest)
    hotfix = scan_recent_hotfixes(mroot, days=7) if (mroot and mroot.is_dir()) else {"total_commits": 0, "hotfix_count": 0, "rate": 0.0}

    return {
        "repo_id": repo_id_str,
        "slug": bdir.name,
        "exists": bool(manifest),
        "detected_stacks": manifest.get("detected_stacks") or [],
        "always_count": len(manifest.get("always") or ()),
        "on_paths_count": len(manifest.get("on_paths") or ()),
        "degraded_count": len(manifest.get("degraded") or ()),
        "high_risk_domains": manifest.get("high_risk_domains") or [],
        "runs_in_window": len(in_win),
        "first_try_runs": len(first_runs),
        "first_pass_rate": round(first_pass / len(first_runs), 3) if first_runs else None,
        "enforced_evolved_rules": len(enforced),
        "retired_evolved_rules": len(retired),
        "pending_candidates": list(all_pending)[-30:],
        "pending_actionable_count": len(pending_actionable),
        "pending_keep_manual_count": len(pending_test_gaps),
        "test_gap_count": len(pending_test_gaps),
        "test_gap_bundle": test_gap_bundle,
        "resolved_candidates_count": len(all_resolved),
        "auto_archived_count": len(auto_archived),
        "evolved_hits_total": total_hits,
        "evolved_false_positives_total": total_fp,
        "false_positive_rate": round(total_fp / max(1, total_hits + total_fp), 3) if (total_hits + total_fp) else 0.0,
        "window_rule_hits": dict(rule_hits.most_common(8)),
        "baseline_debt_total": sum(d["issue_count"] for d in debt_items),
        "baseline_debt_top3": debt_items[:3],
        "hotfix_7d": hotfix,
        "sedimentation": {
            "learnings_total": len(uniq_learnings),
            "learnings_in_window": len(win_learnings),
            "by_source": dict(by_source),
            "in_window_by_source": dict(win_by_source),
            "explicit_sediment_total": explicit_total,
            "explicit_sediment_in_window": explicit_win,
            "tasks_with_learnings_in_window": tasks_with_learnings_win,
            "bound_evolved_tests": len(evolved_test_ids),
            "enforced_evolved_rules": len(enforced),
            "retired_evolved_rules": len(retired),
            "zero_hit_enforced_rules": zero_hit_enforced,
            "evolved_evals_total": total_evals,
            "pending_total": len(all_pending),
            "pending_actionable_total": len(pending_actionable),
            "pending_keep_manual_total": len(pending_test_gaps),
            "test_gap_total": len(pending_test_gaps),
            "resolved_total": len(all_resolved),
            "auto_archived_total": len(auto_archived),
            "pending_by_kind": dict(pending_by_kind),
            "automation_conversion_rate": conversion_rate,
            "gate_blocks_in_window": gate_blocks,
            "gate_env_errors_in_window": gate_env_errors,
            "evolved_test_catches_in_window": evolved_test_catches,
            "evolved_test_independent_catches_in_window": evolved_test_independent_catches,
            "evolved_test_ids_caught": [k for k, _ in evolved_test_caught_ids.most_common(5)],
            "evolved_rule_hits_in_window": evolved_rule_hits_win,
            "uncalibrated_gates": uncalibrated_gates,
            "cmd_hotspots": cmd_hotspots,
            "cmd_env_errors": dict(cmd_env_err_counts.most_common(5)),
            "flaky_shas_in_window": flaky_shas[:10],
        },
    }


def summarize_all_bases(
    *,
    state_root: Optional[str | Path] = None,
    known_repos: Optional[Mapping[str, str]] = None,
    since_ts: float = 0.0,
) -> dict[str, Any]:
    """汇总全部项目的验证基座健康度、沉淀转化有效性、跨仓升格候选与全局信任度看板（供 retrospect.py 调用）。"""
    broot = VB.bases_root(state_root)
    per_repo: list[dict[str, Any]] = []
    pattern_repos: dict[str, set[str]] = {}
    pattern_meta: dict[str, dict[str, Any]] = {}
    covered_slugs: set[str] = set()

    if broot.is_dir():
        for bdir in sorted(p for p in broot.iterdir() if p.is_dir() and not p.name.startswith(".")):
            if not (bdir / "manifest.yaml").is_file():
                continue
            covered_slugs.add(bdir.name)
            summary = _summarize_base_dir(bdir, since_ts=since_ts)
            per_repo.append(summary)
            rules_doc = VB.load_yaml(bdir / "rules.yaml", default={})
            for r in rules_doc.get("rules") or ():
                if isinstance(r, Mapping) and r.get("status") == "enforced" and (pat := str(r.get("pattern") or "").strip()):
                    pattern_repos.setdefault(pat, set()).add(summary["repo_id"])
                    pattern_meta.setdefault(pat, {"id": r.get("id"), "message": r.get("message"), "scope": r.get("scope")})

    uncovered: list[str] = []
    for proj, rstr in (known_repos or {}).items():
        if not rstr or not Path(rstr).is_dir():
            continue
        slug = VB.repo_identity(rstr)["slug"]
        if slug not in covered_slugs:
            uncovered.append(proj)

    cross_repo_candidates = [
        {"pattern": pat, "repos": sorted(rset), **pattern_meta[pat]}
        for pat, rset in pattern_repos.items()
        if len(rset) >= 2
    ]

    first_runs = sum(x["first_try_runs"] for x in per_repo)
    first_passes = sum(round((x["first_pass_rate"] or 0.0) * x["first_try_runs"]) for x in per_repo)
    total_active = len(per_repo) + len(uncovered)

    # Aggregate sedimentation effectiveness funnel across all repositories
    src_counts: Counter[str] = Counter()
    pending_kind_counts: Counter[str] = Counter()
    uncalibrated_repos: list[str] = []
    tasks_sediment_win: set[str] = set()
    for x in per_repo:
        sd = x.get("sedimentation") or {}
        src_counts.update(sd.get("by_source") or {})
        pending_kind_counts.update(sd.get("pending_by_kind") or {})
        tasks_sediment_win.update(sd.get("tasks_with_learnings_in_window") or ())
        if int(sd.get("uncalibrated_gates") or 0) > 0:
            uncalibrated_repos.append(x["repo_id"])

    bound_tests_total = sum(int((x.get("sedimentation") or {}).get("bound_evolved_tests") or 0) for x in per_repo)
    enforced_total = sum(x["enforced_evolved_rules"] for x in per_repo)
    retired_total = sum(x["retired_evolved_rules"] for x in per_repo)
    pending_total = sum(int((x.get("sedimentation") or {}).get("pending_total") or 0) for x in per_repo)
    pending_actionable_total = sum(int((x.get("sedimentation") or {}).get("pending_actionable_total") or 0) for x in per_repo)
    pending_keep_manual_total = sum(int((x.get("sedimentation") or {}).get("pending_keep_manual_total") or 0) for x in per_repo)
    resolved_total = sum(int((x.get("sedimentation") or {}).get("resolved_total") or 0) for x in per_repo)
    auto_archived_total = sum(int((x.get("sedimentation") or {}).get("auto_archived_total") or 0) for x in per_repo)
    test_gap_repos = [
        x["test_gap_bundle"]
        for x in per_repo
        if isinstance(x.get("test_gap_bundle"), Mapping) and int(x["test_gap_bundle"].get("count") or 0) > 0
    ]
    test_gap_repos.sort(key=lambda b: (-int(b.get("count") or 0), str(b.get("short_repo") or "")))
    auto_assets_total = enforced_total + bound_tests_total
    conv_denom = auto_assets_total + pending_total
    conv_rate = round(auto_assets_total / conv_denom, 3) if conv_denom else None
    gate_runs_win = sum(int(x.get("runs_in_window") or 0) for x in per_repo)
    gate_blocks_win = sum(int((x.get("sedimentation") or {}).get("gate_blocks_in_window") or 0) for x in per_repo)
    gate_env_err_win = sum(int((x.get("sedimentation") or {}).get("gate_env_errors_in_window") or 0) for x in per_repo)
    evolved_test_catches_win = sum(int((x.get("sedimentation") or {}).get("evolved_test_catches_in_window") or 0) for x in per_repo)
    evolved_rule_hits_win = sum(int((x.get("sedimentation") or {}).get("evolved_rule_hits_in_window") or 0) for x in per_repo)
    evolved_rule_hits_total = sum(int(x.get("evolved_hits_total") or 0) for x in per_repo)
    evolved_rule_evals_total = sum(int((x.get("sedimentation") or {}).get("evolved_evals_total") or 0) for x in per_repo)
    evolved_rule_fp_total = sum(int(x.get("evolved_false_positives_total") or 0) for x in per_repo)
    zero_hit_enforced_total = sum(int((x.get("sedimentation") or {}).get("zero_hit_enforced_rules") or 0) for x in per_repo)
    degraded_total = sum(int(x.get("degraded_count") or 0) for x in per_repo)
    hotfix_7d_total = sum(int((x.get("hotfix_7d") or {}).get("hotfix_count") or 0) for x in per_repo)

    sed_warnings: list[str] = []
    if uncalibrated_repos:
        sed_warnings.append(f"{len(uncalibrated_repos)} 仓存在未实跑校准门禁（{'、'.join(uncalibrated_repos[:3])}）")
    if pending_actionable_total >= 5 and conv_rate is not None and conv_rate < 0.5:
        top_kind = "、".join(f"{k}={v}" for k, v in pending_kind_counts.most_common(3))
        sed_warnings.append(
            f"验证沉淀自动化转化率偏低（{conv_rate * 100:.0f}%，尚未消化 {pending_actionable_total} 项"
            f" / 缺失单测缺口 {pending_keep_manual_total} 项：{top_kind}）"
        )
    if enforced_total > 0 and zero_hit_enforced_total == enforced_total and evolved_rule_evals_total >= 10:
        sed_warnings.append(f"已生效的 {enforced_total} 条演进规则全部 0 命中（累计评估 {evolved_rule_evals_total} 次）")
    if gate_runs_win >= 5 and gate_env_err_win / max(1, gate_runs_win) >= 0.2:
        sed_warnings.append(f"窗口内门禁环境故障占比偏高（{gate_env_err_win}/{gate_runs_win} 次）")
    if hotfix_7d_total >= 2:
        sed_warnings.append(f"近 7 天出现 {hotfix_7d_total} 次热修/回滚（存在验证逃逸，需优先补齐回归门禁）")

    return {
        "bases_count": len(per_repo),
        "uncovered_repos": uncovered,
        "coverage_rate": round(len(per_repo) / total_active, 3) if total_active else 1.0,
        "overall_first_pass_rate": round(first_passes / first_runs, 3) if first_runs else None,
        "total_enforced_evolved_rules": enforced_total,
        "total_pending_candidates": pending_total,
        "total_baseline_debt": sum(x["baseline_debt_total"] for x in per_repo),
        "cross_repo_promotion_candidates": cross_repo_candidates,
        "sedimentation": {
            "learnings_total": sum(int((x.get("sedimentation") or {}).get("learnings_total") or 0) for x in per_repo),
            "learnings_in_window": sum(int((x.get("sedimentation") or {}).get("learnings_in_window") or 0) for x in per_repo),
            "explicit_sediment_in_window": sum(int((x.get("sedimentation") or {}).get("explicit_sediment_in_window") or 0) for x in per_repo),
            "tasks_with_learnings_in_window": len(tasks_sediment_win),
            "by_source": dict(src_counts),
            "bound_evolved_tests_total": bound_tests_total,
            "enforced_evolved_rules_total": enforced_total,
            "retired_evolved_rules_total": retired_total,
            "pending_total": pending_total,
            "pending_actionable_total": pending_actionable_total,
            "pending_keep_manual_total": pending_keep_manual_total,
            "test_gap_total": pending_keep_manual_total,
            "test_gap_repos": test_gap_repos,
            "resolved_total": resolved_total,
            "auto_archived_total": auto_archived_total,
            "pending_by_kind": dict(pending_kind_counts),
            "automation_conversion_rate": conv_rate,
            "gate_runs_in_window": gate_runs_win,
            "gate_blocks_in_window": gate_blocks_win,
            "gate_env_errors_in_window": gate_env_err_win,
            "evolved_test_catches_in_window": evolved_test_catches_win,
            "evolved_rule_hits_in_window": evolved_rule_hits_win,
            "evolved_rule_hits_total": evolved_rule_hits_total,
            "evolved_rule_evals_total": evolved_rule_evals_total,
            "evolved_rule_fp_total": evolved_rule_fp_total,
            "zero_hit_enforced_rules": zero_hit_enforced_total,
            "uncalibrated_repos": uncalibrated_repos,
            "degraded_gates_total": degraded_total,
            "hotfix_7d_total": hotfix_7d_total,
            "warnings": sed_warnings,
        },
        "repos": per_repo,
    }


def _normalize_prefix(prefix: str) -> str:
    """规范化子目录前缀（如 './apps/studio/' -> 'apps/studio'），禁止 '..' 越界段。"""
    p = str(prefix or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.strip("/")
    if not p:
        return ""
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"非法子目录前缀（不能包含 '..'）：{prefix!r}")
    return "/".join(parts)


def _prefix_glob(glob: str, prefix: str) -> str:
    """幂等给路径 glob 加上子目录前缀（避免重复叠加 prefix/prefix/...）。"""
    raw = str(glob or "").strip().replace("\\", "/")
    if not raw or not prefix:
        return raw
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.lstrip("/")
    if raw == prefix or raw.startswith(f"{prefix}/"):
        return raw
    if raw in ("*", "**", "**/*"):
        return f"{prefix}/**"
    return f"{prefix}/{raw}"


def _prefix_dir(path: str, prefix: str) -> str:
    """幂等给目录路径加上子目录前缀。"""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw or not prefix:
        return raw
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip("/")
    if raw == prefix or raw.startswith(f"{prefix}/"):
        return raw
    return f"{prefix}/{raw}"


def _rewrite_cmd_for_prefix(cmd: str, prefix: str) -> str:
    """幂等将旧仓命令改写为在 Monorepo 子目录下执行（优先用包管理器原生 --dir/--prefix/--cwd）。"""
    norm = " ".join(str(cmd or "").split())
    if not norm or not prefix:
        return norm
    q = shlex.quote(prefix)
    # 已含目标子目录切换标记时保持原样（幂等）
    already_markers = (
        f"--dir {prefix}", f"--dir {q}",
        f"-C {prefix}", f"-C {q}",
        f"--prefix {prefix}", f"--prefix {q}",
        f"--cwd {prefix}", f"--cwd {q}",
        f"cd {prefix} &&", f"cd {q} &&",
    )
    if any(m in norm for m in already_markers):
        return norm

    if norm.startswith("pnpm "):
        rest = norm[5:].strip()
        if not rest.startswith(("--dir ", "-C ", "--filter ", "-F ")):
            return f"pnpm --dir {q} {rest}"
        return norm
    if norm.startswith("npm "):
        rest = norm[4:].strip()
        if not rest.startswith(("--prefix ", "-w ", "--workspace ", "--workspaces")):
            return f"npm --prefix {q} {rest}"
        return norm
    if norm.startswith("yarn "):
        rest = norm[5:].strip()
        if not rest.startswith("--cwd "):
            return f"yarn --cwd {q} {rest}"
        return norm
    if norm.startswith("bun "):
        rest = norm[4:].strip()
        if not rest.startswith("--cwd "):
            return f"bun --cwd {q} {rest}"
        return norm
    return f"cd {q} && {norm}"


def resolve_base_spec(
    spec: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    allow_create: bool = False,
) -> dict[str, Any]:
    """解析仓库验证基座标识：支持本地仓库路径、完整 repo_id、slug 或现有基座的唯一仓名后缀。"""
    broot = VB.bases_root(state_root)
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("仓库标识不能为空")

    p = Path(raw).expanduser()
    if p.is_dir():
        rp = p.resolve()
        # 允许直接传 verify-bases/<slug> 目录本身
        with suppress(ValueError):
            if (rp / "manifest.yaml").is_file() and (
                rp.parent == broot.resolve() or not (rp / ".git").exists()
            ):
                m = VB.load_yaml(rp / "manifest.yaml", default={})
                return {
                    "slug": rp.name,
                    "repo_id": str(m.get("repo_id") or rp.name),
                    "base_dir": rp,
                    "repo_path": VB.load_local_main_root(rp, m),
                    "exists": True,
                }
        ident = VB.repo_identity(rp)
        bdir = broot / ident["slug"]
        return {
            "slug": ident["slug"],
            "repo_id": ident["repo_id"],
            "base_dir": bdir,
            "repo_path": Path(ident["main_root"]),
            "exists": (bdir / "manifest.yaml").is_file(),
        }

    # 1. Exact slug directory
    direct = broot / raw
    if direct.is_dir() and (direct / "manifest.yaml").is_file():
        m = VB.load_yaml(direct / "manifest.yaml", default={})
        return {
            "slug": direct.name,
            "repo_id": str(m.get("repo_id") or direct.name),
            "base_dir": direct,
            "repo_path": VB.load_local_main_root(direct, m),
            "exists": True,
        }

    # 2. repo_id (e.g. git.example.com/group/repo)
    if "/" in raw:
        norm_id = raw.strip("/")
        slug = VB.slug_for_repo_id(norm_id)
        bdir = broot / slug
        exists = (bdir / "manifest.yaml").is_file()
        if exists or allow_create:
            m = VB.load_yaml(bdir / "manifest.yaml", default={}) if exists else {}
            return {
                "slug": slug,
                "repo_id": str(m.get("repo_id") or norm_id),
                "base_dir": bdir,
                "repo_path": VB.load_local_main_root(bdir, m) if exists else None,
                "exists": exists,
            }
        raise FileNotFoundError(f"未找到验证基座：{raw}（期望目录：{bdir}）")

    # 3. Unique suffix match among existing bases (e.g. 'web-v1')
    matches: list[Path] = []
    if broot.is_dir():
        for d in sorted(broot.iterdir()):
            if not d.is_dir() or d.name.startswith(".") or not (d / "manifest.yaml").is_file():
                continue
            if d.name == raw or d.name.endswith(f"__{raw}"):
                matches.append(d)
    if len(matches) == 1:
        bdir = matches[0]
        m = VB.load_yaml(bdir / "manifest.yaml", default={})
        return {
            "slug": bdir.name,
            "repo_id": str(m.get("repo_id") or bdir.name),
            "base_dir": bdir,
            "repo_path": VB.load_local_main_root(bdir, m),
            "exists": True,
        }
    if len(matches) > 1:
        names = ", ".join(d.name for d in matches)
        raise ValueError(f"仓库标识 '{raw}' 匹配到多个验证基座：{names}，请改用完整 repo_id、slug 或本地路径")

    if allow_create and "__" in raw:
        bdir = broot / raw
        return {
            "slug": raw,
            "repo_id": raw.replace("__", "/"),
            "base_dir": bdir,
            "repo_path": None,
            "exists": False,
        }
    raise FileNotFoundError(f"未找到验证基座：{raw}（请先初始化或传入本地仓库路径 / 完整 repo_id）")


def _unique_id(base_id: str, existing_ids: set[str], salt: str) -> str:
    if base_id not in existing_ids:
        return base_id
    h = hashlib.sha256(f"{base_id}:{salt}".encode("utf-8")).hexdigest()[:6]
    cand = f"{base_id}_m_{h}"
    while cand in existing_ids:
        h = hashlib.sha256(f"{cand}:{salt}".encode("utf-8")).hexdigest()[:6]
        cand = f"{base_id}_m_{h}"
    return cand


def migrate_base(
    src: str | Path,
    dst: str | Path,
    *,
    prefix: str = "",
    state_root: Optional[str | Path] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    将旧仓验证基座积累的可迁移资产按子目录前缀迁移到目标仓验证基座（适用于仓合并/Monorepo 迁入/改名）：
      - 迁移：auto-evolved 门禁（改写路径与命令）、high_risk_domains、enforced 演进规则、
              pending_candidates、learnings.jsonl（全部幂等去重并记录 changelog 可回滚）。
      - 不迁移：auto-probe 探测门禁、baselines.json 历史旧债指纹、telemetry.jsonl、receipts/（由目标仓独立探测定标）。
    """
    norm_prefix = _normalize_prefix(prefix)
    if not dry_run:
        VB.try_sync_pull(state_root=state_root)
    src_info = resolve_base_spec(src, state_root=state_root, allow_create=False)
    dst_info = resolve_base_spec(dst, state_root=state_root, allow_create=True)
    if src_info["slug"] == dst_info["slug"]:
        raise ValueError(f"源基座与目标基座相同（{src_info['slug']}），无需迁移")
    if not src_info["exists"]:
        raise FileNotFoundError(f"源验证基座不存在：{src_info['base_dir']}")

    src_bdir: Path = src_info["base_dir"]
    dst_bdir: Path = dst_info["base_dir"]
    src_repo_id = src_info["repo_id"]
    dst_repo_id = dst_info["repo_id"]

    src_manifest = VB.load_yaml(src_bdir / "manifest.yaml", default={})
    src_rules_doc = VB.load_yaml(src_bdir / "rules.yaml", default={"rules": [], "pending_candidates": []})
    src_learnings = read_jsonl(src_bdir / "learnings.jsonl")

    now_s = iso_local()
    dst_existed = (dst_bdir / "manifest.yaml").is_file()

    def _compute_and_apply() -> dict[str, Any]:
        if dst_existed:
            dst_manifest = VB.load_yaml(dst_bdir / "manifest.yaml", default={})
            before_m: Optional[dict[str, Any]] = VB.clone_plain(dst_manifest)
        else:
            # 留空 stack_fingerprint，确保目标仓首次跑 repo-gate / verify-bootstrap 时自动完整探测并实跑定标，
            # 同时保留此处迁移进来的 auto-evolved 门禁、高危域与演进规则。
            dst_manifest = {
                "schema_version": VB.SCHEMA_VERSION,
                "repo_id": dst_repo_id,
                "slug": dst_info["slug"],
                "stack_fingerprint": "",
                "detected_stacks": list(src_manifest.get("detected_stacks") or ("generic",)),
                "packs": list(dict.fromkeys(["universal", *(src_manifest.get("packs") or ())])),
                "always": [],
                "on_paths": [],
                "high_risk_domains": [],
                "degraded": [],
                "created_at": now_s,
                "updated_at": now_s,
            }
            before_m = None

        dst_rules_existed = (dst_bdir / "rules.yaml").is_file()
        if dst_rules_existed:
            dst_rules_doc = VB.load_yaml(
                dst_bdir / "rules.yaml",
                default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": []},
            )
            before_r: Optional[dict[str, Any]] = VB.clone_plain(dst_rules_doc)
        else:
            dst_rules_doc = {
                "schema_version": VB.SCHEMA_VERSION,
                "rules": [],
                "pending_candidates": [],
                "updated_at": now_s,
            }
            before_r = None

        dst_always: list[dict[str, Any]] = list(dst_manifest.get("always") or ())
        dst_on_paths: list[dict[str, Any]] = list(dst_manifest.get("on_paths") or ())
        dst_high_risk: list[str] = list(dst_manifest.get("high_risk_domains") or ())
        dst_rules: list[dict[str, Any]] = list(dst_rules_doc.get("rules") or ())
        dst_pending: list[dict[str, Any]] = list(dst_rules_doc.get("pending_candidates") or ())
        dst_learnings: list[dict[str, Any]] = read_jsonl(dst_bdir / "learnings.jsonl") if (dst_bdir / "learnings.jsonl").is_file() else []

        existing_gate_ids = {str(g.get("id") or "") for g in (*dst_always, *dst_on_paths) if isinstance(g, Mapping)}
        existing_gate_cmds = {
            " ".join(str(g.get("cmd") or "").split())
            for g in (*dst_always, *dst_on_paths)
            if isinstance(g, Mapping) and str(g.get("cmd") or "").strip()
        }
        migrated_gates: list[dict[str, Any]] = []

        # 1. Migrate auto-evolved / migrated command gates (never copy auto-probe / ci-probe)
        for src_bucket, gates in (("always", src_manifest.get("always") or ()), ("on_paths", src_manifest.get("on_paths") or ())):
            for g in gates:
                if not isinstance(g, Mapping):
                    continue
                src_tag = str(g.get("source") or "")
                if not src_tag.startswith(("auto-evolved", "migrated")):
                    continue
                new_cmd = _rewrite_cmd_for_prefix(str(g.get("cmd") or ""), norm_prefix)
                if not new_cmd or new_cmd in existing_gate_cmds:
                    continue
                gid = _unique_id(str(g.get("id") or _slug_id("evolved_gate", new_cmd)), existing_gate_ids, new_cmd)
                entry = VB.clone_plain(dict(g))
                for transient in ("calibrated", "ratchet", "baseline_duration_s"):
                    entry.pop(transient, None)
                entry["id"] = gid
                entry["cmd"] = new_cmd
                if not src_tag.startswith("auto-evolved"):
                    entry["source"] = f"auto-evolved:{src_tag}"
                entry["migrated_from"] = src_repo_id
                entry["migrated_at"] = now_s

                target_is_always = (src_bucket == "always" and not norm_prefix)
                if target_is_always:
                    entry.pop("paths", None)
                    dst_always.append(entry)
                else:
                    raw_paths = list(g.get("paths") or ()) if src_bucket == "on_paths" else []
                    new_paths = (
                        list(dict.fromkeys(_prefix_glob(p, norm_prefix) for p in raw_paths if str(p).strip()))
                        if raw_paths
                        else ([f"{norm_prefix}/**"] if norm_prefix else ["**/*"])
                    )
                    entry["paths"] = new_paths
                    dst_on_paths.append(entry)

                existing_gate_ids.add(gid)
                existing_gate_cmds.add(new_cmd)
                migrated_gates.append({"id": gid, "cmd": new_cmd, "paths": entry.get("paths") or []})

        # 2. Migrate high_risk_domains
        migrated_domains: list[str] = []
        existing_domains = set(dst_high_risk)
        for d in src_manifest.get("high_risk_domains") or ():
            ds = str(d or "").strip()
            if not ds:
                continue
            nd = _prefix_glob(ds, norm_prefix)
            if nd and nd not in existing_domains:
                dst_high_risk.append(nd)
                existing_domains.add(nd)
                migrated_domains.append(nd)

        # 3. Migrate enforced evolved rules (skip retired rules)
        existing_rule_ids = {str(r.get("id") or "") for r in dst_rules if isinstance(r, Mapping)}
        existing_rule_sigs = {
            (
                str(r.get("pattern") or ""),
                str(r.get("scope") or "prod_code"),
                tuple(sorted(str(x) for x in (r.get("globs") or ()))),
            )
            for r in dst_rules
            if isinstance(r, Mapping) and str(r.get("status") or "enforced") in ("enforced", "active")
        }
        existing_id_patterns = {
            str(r.get("id") or ""): str(r.get("pattern") or "")
            for r in dst_rules
            if isinstance(r, Mapping)
        }
        migrated_rules: list[dict[str, Any]] = []
        skipped_retired_rules = 0

        for r in src_rules_doc.get("rules") or ():
            if not isinstance(r, Mapping):
                continue
            if str(r.get("status") or "enforced") not in ("enforced", "active"):
                skipped_retired_rules += 1
                continue
            pat = str(r.get("pattern") or "").strip()
            scope = str(r.get("scope") or "prod_code")
            raw_globs = [str(x).strip() for x in (r.get("globs") or ()) if str(x).strip()]
            new_globs = (
                list(dict.fromkeys(_prefix_glob(x, norm_prefix) for x in raw_globs))
                if raw_globs
                else ([f"{norm_prefix}/**"] if norm_prefix else [])
            )
            raw_excl = [str(x).strip() for x in (r.get("exclude_globs") or ()) if str(x).strip()]
            new_excl = list(dict.fromkeys(_prefix_glob(x, norm_prefix) for x in raw_excl))

            sig = (pat, scope, tuple(sorted(new_globs)))
            orig_id = str(r.get("id") or "").strip()
            if sig in existing_rule_sigs or (orig_id and existing_id_patterns.get(orig_id) == pat):
                continue

            rid = _unique_id(orig_id or _slug_id("evolved", pat), existing_rule_ids, f"{src_repo_id}:{pat}")
            nr = VB.clone_plain(dict(r))
            nr["id"] = rid
            nr["globs"] = new_globs
            if new_excl:
                nr["exclude_globs"] = new_excl
            nr["migrated_from"] = src_repo_id
            nr["migrated_at"] = now_s
            dst_rules.append(nr)
            existing_rule_ids.add(rid)
            existing_rule_sigs.add(sig)
            existing_id_patterns[rid] = pat
            migrated_rules.append({"id": rid, "globs": new_globs, "message": nr.get("message") or ""})

        # 4. Migrate pending_candidates
        existing_pending_ids = {str(p.get("learning_id") or "") for p in dst_pending if isinstance(p, Mapping) and p.get("learning_id")}
        migrated_pending: list[dict[str, Any]] = []
        for p in src_rules_doc.get("pending_candidates") or ():
            if not isinstance(p, Mapping):
                continue
            lid = str(p.get("learning_id") or "").strip()
            if lid and lid in existing_pending_ids:
                continue
            np = VB.clone_plain(dict(p))
            raw_globs = [str(x).strip() for x in (p.get("globs") or ()) if str(x).strip()]
            if raw_globs:
                np["globs"] = list(dict.fromkeys(_prefix_glob(x, norm_prefix) for x in raw_globs))
            elif norm_prefix:
                np["globs"] = [f"{norm_prefix}/**"]
            if np.get("test_cmd"):
                np["test_cmd"] = _rewrite_cmd_for_prefix(str(np["test_cmd"]), norm_prefix)
            np["migrated_from"] = src_repo_id
            np["migrated_at"] = now_s
            dst_pending.append(np)
            if lid:
                existing_pending_ids.add(lid)
            migrated_pending.append({"learning_id": lid, "kind": np.get("kind") or "", "summary": np.get("summary") or ""})

        # 5. Migrate learnings.jsonl
        existing_lrn_ids = {str(x.get("learning_id") or "") for x in dst_learnings if isinstance(x, Mapping) and x.get("learning_id")}
        migrated_learnings: list[dict[str, Any]] = []
        for lrn in src_learnings:
            if not isinstance(lrn, Mapping):
                continue
            lid = str(lrn.get("learning_id") or "").strip()
            if lid and lid in existing_lrn_ids:
                continue
            nl = VB.clone_plain(dict(lrn))
            nl["repo_id"] = dst_repo_id
            if nl.get("globs"):
                nl["globs"] = list(dict.fromkeys(_prefix_glob(str(x), norm_prefix) for x in nl["globs"] if str(x).strip()))
            if nl.get("prod_dirs"):
                nl["prod_dirs"] = list(dict.fromkeys(_prefix_dir(str(x), norm_prefix) for x in nl["prod_dirs"] if str(x).strip()))
            if nl.get("test_cmd"):
                nl["test_cmd"] = _rewrite_cmd_for_prefix(str(nl["test_cmd"]), norm_prefix)
            nl["migrated_from"] = src_repo_id
            nl["migrated_at"] = now_s
            migrated_learnings.append(nl)
            if lid:
                existing_lrn_ids.add(lid)

        changed = bool(migrated_gates or migrated_domains or migrated_rules or migrated_pending or migrated_learnings)
        if not dry_run and (changed or not dst_existed):
            dst_bdir.mkdir(parents=True, exist_ok=True)
            dst_manifest["always"] = dst_always
            dst_manifest["on_paths"] = dst_on_paths
            dst_manifest["high_risk_domains"] = dst_high_risk
            dst_manifest["updated_at"] = now_s
            dst_rules_doc["rules"] = dst_rules
            dst_rules_doc["pending_candidates"] = dst_pending[-200:]
            dst_rules_doc["updated_at"] = now_s

            VB.dump_yaml(dst_bdir / "manifest.yaml", dst_manifest)
            VB.dump_yaml(dst_bdir / "rules.yaml", dst_rules_doc)
            if dst_info.get("repo_path"):
                VB.save_local_meta(dst_bdir, main_root=str(dst_info["repo_path"]))
            for nl in migrated_learnings:
                append_jsonl(dst_bdir / "learnings.jsonl", nl)
            if changed:
                VB.record_changelog(
                    dst_bdir,
                    action="migrate",
                    summary=(
                        f"从 {src_repo_id} 迁移验证资产（prefix={norm_prefix or '/'}）："
                        f"演进门禁 +{len(migrated_gates)}，高危域 +{len(migrated_domains)}，"
                        f"演进规则 +{len(migrated_rules)}，待审候选 +{len(migrated_pending)}，"
                        f"学习记录 +{len(migrated_learnings)}"
                    ),
                    before_manifest=before_m,
                    before_rules=before_r,
                    meta={
                        "from_repo_id": src_repo_id,
                        "from_slug": src_info["slug"],
                        "prefix": norm_prefix,
                        "migrated_gate_ids": [g["id"] for g in migrated_gates],
                        "migrated_rule_ids": [r["id"] for r in migrated_rules],
                        "migrated_domains": migrated_domains,
                        "migrated_learnings_count": len(migrated_learnings),
                    },
                )

        return {
            "ok": True,
            "dry_run": dry_run,
            "changed": changed,
            "from_repo_id": src_repo_id,
            "from_slug": src_info["slug"],
            "to_repo_id": dst_repo_id,
            "to_slug": dst_info["slug"],
            "to_base_dir": str(dst_bdir),
            "target_initialized": not dst_existed,
            "prefix": norm_prefix,
            "migrated_gates": migrated_gates,
            "migrated_high_risk_domains": migrated_domains,
            "migrated_rules": migrated_rules,
            "migrated_pending_candidates": migrated_pending,
            "migrated_learnings_count": len(migrated_learnings),
            "skipped_retired_rules": skipped_retired_rules,
            "note": "未迁移 baselines.json / auto-probe 探测命令，目标仓下次运行 repo-gate 或 verify-bootstrap 时会自动探测并实跑定标。",
        }

    if dry_run:
        res = _compute_and_apply()
    else:
        dst_bdir.mkdir(parents=True, exist_ok=True)
        with file_lock(dst_bdir / "base.lock"):
            res = _compute_and_apply()
        if res["changed"] or res["target_initialized"]:
            VB.try_sync_push(state_root=state_root, reason=f"migrate: {src_repo_id} -> {dst_repo_id}")
    return res


def _has_inline_code_flag(eff_head: str, eff_args: Sequence[str]) -> Optional[str]:
    """检测 python/node/tsx/nsh/bun 参数中的内联代码执行选项（含紧凑写法与短选项组合）。"""
    if eff_head in ("python", "python3"):
        i = 0
        while i < len(eff_args):
            tok = eff_args[i]
            if tok in ("--", "-"):
                break
            if tok == "--command" or tok.startswith("--command="):
                return f"禁止 {eff_head} -c 任意代码执行"
            if tok == "--check-hash-based-pycs":
                i += 2
                continue
            if tok.startswith("--"):
                i += 1
                continue
            if not tok.startswith("-"):
                break
            # 短选项逐字符解析：支持 -cpass、-uc、-Bc'...'，并在 -m/-W/-X 处按 CPython 规则处理参数边界
            cluster = tok[1:]
            for j, ch in enumerate(cluster):
                if ch == "c":
                    return f"禁止 {eff_head} -c 任意代码执行"
                if ch == "m":
                    return None
                if ch in ("W", "X"):
                    if j == len(cluster) - 1:
                        i += 1
                    break
            i += 1
        return None
    if eff_head in ("node", "tsx", "nsh", "bun"):
        value_long = {
            "--require", "--import", "--loader", "--conditions",
            "--input-type", "--env-file", "--watch-path", "--config", "--preload",
        }
        value_short = {"r", "C", "c"} if eff_head == "bun" else {"r", "C"}
        i = 0
        while i < len(eff_args):
            tok = eff_args[i]
            if tok == "--":
                break
            if tok in ("--eval", "--print") or tok.startswith(("--eval=", "--print=")):
                return f"禁止 {eff_head} -e/--eval 任意代码执行"
            if tok in value_long:
                i += 2
                continue
            if tok.startswith("--"):
                i += 1
                continue
            if tok.startswith("-") and len(tok) >= 2:
                cluster = tok[1:]
                for j, ch in enumerate(cluster):
                    if ch in ("e", "p"):
                        return f"禁止 {eff_head} -e/--eval 任意代码执行"
                    if ch in value_short:
                        if j == len(cluster) - 1:
                            i += 1
                        break
            i += 1
    return None


def is_safe_test_command(cmd: str) -> tuple[bool, str]:
    """校验合成器给出的回归测试命令是否满足只读测试安全白名单（防命令注入与副作用，保留引号内空格）。"""
    raw = str(cmd or "").strip()
    if not raw or len(raw) > 600:
        return False, "命令为空或超长"
    for bad in _UNSAFE_SHELL_TOKENS:
        if bad in raw:
            return False, f"禁止包含 shell 控制符 {bad!r}"
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        return False, f"命令分词失败：{exc}"
    if not tokens:
        return False, "命令为空"
    head = Path(tokens[0]).name.lower()
    if head == "env":
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok.startswith("-"):
                return False, f"禁止 env 使用选项参数 {tok!r}"
            if "=" in tok:
                key, _, _val = tok.partition("=")
                if key not in _SAFE_ENV_VARS:
                    return False, f"env 变量 {key!r} 不在安全白名单中"
                idx += 1
                continue
            break
        tokens = tokens[idx:]
        if not tokens:
            return False, "env 后缺少真实测试命令"
        head = Path(tokens[0]).name.lower()
    if head not in _SAFE_TEST_RUNNERS:
        return False, f"首命令 {head!r} 不在测试运行器白名单中"
    # 允许 `pnpm [--dir/--filter ...] exec <安全测试工具>`，其余场景继续禁 exec
    pnpm_safe_exec_idx = -1
    if head == "pnpm":
        for idx, tok in enumerate(tokens[1:], 1):
            if tok.lower() == "exec":
                next_bin = Path(tokens[idx + 1]).name.lower() if idx + 1 < len(tokens) else ""
                if next_bin in _SAFE_PNPM_EXEC_TOOLS:
                    pnpm_safe_exec_idx = idx
                break
    lower_toks = {Path(t).name.lower() for idx, t in enumerate(tokens) if idx != pnpm_safe_exec_idx}
    if bad_arg := sorted(lower_toks & _UNSAFE_CMD_ARGS):
        return False, f"包含禁止危险词：{', '.join(bad_arg)}"
    if any(t.lower() in ("--passwithnotests", "--pass-with-no-tests") for t in tokens[1:]):
        return False, "禁止 --passWithNoTests（零用例不得记为通过）"
    # python/node/tsx/nsh/bun（含经 pnpm exec 调用）必须指向测试模块或脚本，禁止内联代码执行
    eff_head = Path(tokens[pnpm_safe_exec_idx + 1]).name.lower() if pnpm_safe_exec_idx >= 0 else head
    eff_args = tokens[pnpm_safe_exec_idx + 2 :] if pnpm_safe_exec_idx >= 0 else tokens[1:]
    if reason := _has_inline_code_flag(eff_head, eff_args):
        return False, reason
    return True, ""


def _build_synthetic_diff(file_path: str, line_text: str) -> str:
    """将单行正/负样本构造为最小标准 unified diff，供四道沙盒 evaluate_declarative_rules 复用。"""
    fp = norm_relpath(file_path) or "src/sample.ts"
    body = str(line_text or "").replace("\r\n", "\n").replace("\r", "\n")
    added_lines = [f"+{ln}" for ln in body.splitlines() if ln.strip()] or [f"+{body}"]
    return "\n".join([
        f"diff --git a/{fp} b/{fp}",
        f"--- a/{fp}",
        f"+++ b/{fp}",
        f"@@ -0,0 +1,{len(added_lines)} @@",
        *added_lines,
        "",
    ])


def _extract_json_object(raw: str) -> Optional[dict[str, Any]]:
    t = str(raw or "").strip()
    s, e = t.find("{"), t.rfind("}")
    if s == -1 or e <= s:
        return None
    try:
        obj = json.loads(t[s : e + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _sample_path_for_glob(glob_pat: str) -> str:
    """将常见目录通配 glob 转为代表性文件路径，供判定现有 on_paths 门禁是否覆盖该模块。"""
    g = norm_relpath(glob_pat)
    if not g:
        return ""
    if g.endswith("/**"):
        return f"{g[:-3]}/__sample__.ts"
    if g.endswith("/*"):
        return f"{g[:-2]}/__sample__.ts"
    if "*" not in g and "?" not in g:
        return g
    return g.replace("**", "sub").replace("*", "sample")


def _monorepo_pkg_prefix(path_or_glob: str) -> str:
    parts = [p for p in norm_relpath(path_or_glob).split("/") if p]
    if len(parts) >= 2 and parts[0] in _MONOREPO_ROOTS and "*" not in parts[1]:
        return f"{parts[0]}/{parts[1]}"
    return ""


def _gate_paths_cover_globs(gate_paths: Sequence[str], target_globs: Sequence[str]) -> bool:
    """判断单个 on_paths 门禁的 paths 是否覆盖目标全部窄路径。"""
    gpaths = [str(p).strip() for p in gate_paths if str(p).strip()]
    tglobs = [str(g).strip() for g in target_globs if str(g).strip()]
    if not gpaths or not tglobs:
        return False
    for tg in tglobs:
        sample = _sample_path_for_glob(tg)
        if not any(gp == tg or VB.match_glob(sample, gp) for gp in gpaths):
            return False
    return True


def _active_gate_coverage_issue(
    manifest: Mapping[str, Any],
    evidence_files: Sequence[str],
    cand_globs: Sequence[str],
) -> str:
    """核验 already_covered 是否真的被当前活跃（非 degraded）交付门禁覆盖，防跨模块或已降级测试误归档。"""
    always_gates = [g for g in (manifest.get("always") or ()) if isinstance(g, Mapping) and str(g.get("cmd") or "").strip()]
    on_path_gates = [g for g in (manifest.get("on_paths") or ()) if isinstance(g, Mapping) and str(g.get("cmd") or "").strip()]
    degraded_gates = [g for g in (manifest.get("degraded") or ()) if isinstance(g, Mapping) and str(g.get("cmd") or "").strip()]
    if not always_gates and not on_path_gates:
        return "当前基座无任何活跃交付门禁（always/on_paths 均为空），不能判为 already_covered"
    if always_gates:
        return ""
    all_on_paths = [str(p).strip() for g in on_path_gates for p in (g.get("paths") or ()) if str(p).strip()]
    norm_globs = [str(g).strip() for g in cand_globs if str(g).strip()]
    if norm_globs:
        samples = [_sample_path_for_glob(g) for g in norm_globs]
        if not any(VB.match_glob(sp, gp) for sp in samples for gp in all_on_paths):
            return f"活跃 on_paths 门禁未覆盖候选路径（{', '.join(norm_globs[:3])}），请改选 fixed_test_cmd 绑定窄路径单测"
    ev_pkgs = {pkg for ef in evidence_files if (pkg := _monorepo_pkg_prefix(ef))}
    if ev_pkgs:
        covered_pkgs = {pkg for gp in all_on_paths if (pkg := _monorepo_pkg_prefix(gp))}
        ev_matched = any(VB.match_glob(ef, gp) for ef in evidence_files for gp in all_on_paths)
        if not ev_matched and not (ev_pkgs & covered_pkgs):
            deg_hit = any(pkg in str(dg.get("cmd") or "") or pkg in str(dg.get("id") or "") for pkg in ev_pkgs for dg in degraded_gates)
            hint = "对应子包全量门禁已降级（degraded）" if deg_hit else "无活跃子包门禁覆盖该路径"
            return f"证据文件所在子包（{', '.join(sorted(ev_pkgs))}）{hint}，请改选 fixed_test_cmd 绑定窄路径单测"
    return ""


def _verify_evidence_files(eval_root: Path, raw_files: Any) -> list[str]:
    """核验模型声称已覆盖的证据文件在最新主干工作树中真实存在且不越界，防幻觉误归档。"""
    if not isinstance(raw_files, (list, tuple)):
        return []
    root_res = eval_root.resolve()
    verified: list[str] = []
    seen: set[str] = set()
    for item in raw_files:
        raw_s = str(item or "").strip().replace("\\", "/")
        if not raw_s or raw_s.startswith("/"):
            continue
        rel = norm_relpath(raw_s)
        if not rel or ".." in Path(rel).parts or rel in seen:
            continue
        try:
            cand = (root_res / rel).resolve()
            cand.relative_to(root_res)
        except (OSError, ValueError):
            continue
        if cand.is_file():
            verified.append(rel)
            seen.add(rel)
    return verified


def _rejected_patterns_of(cand: Mapping[str, Any]) -> list[str]:
    """汇总候选已被沙盒拒绝过的正则（含初始 pattern、历史 synth_pattern 与 rejected_patterns），用于去重防反复合成。"""
    out: list[str] = []
    seen: set[str] = set()
    def _add(raw: Any) -> None:
        p = str(raw or "").strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    for item in (cand.get("rejected_patterns") or ()):
        _add(item)
    if str(cand.get("kind") or "") == "rule_sandbox_rejected":
        _add(cand.get("pattern"))
    if str(cand.get("synth_status") or "") == "sandbox_rejected":
        _add(cand.get("synth_pattern"))
    return out


def _candidate_evidence_sig(cand: Mapping[str, Any], lrn: Mapping[str, Any] | None = None) -> str:
    """计算候选对应的样本与缺陷证据指纹：无新样本或新证据时不重复合成已拒误报规则。"""
    src = lrn if isinstance(lrn, Mapping) else {}
    parts = (
        str(cand.get("kind") or ""),
        str(cand.get("pattern") or ""),
        str(cand.get("at") or ""),
        str(src.get("bad_sha") or ""),
        str(src.get("good_sha") or ""),
        str(src.get("summary") or cand.get("summary") or ""),
    )
    return hashlib.sha1("\x1f".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:16]


def _build_synth_prompt(repo: Path, manifest: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]]) -> str:
    stacks = ", ".join(str(x) for x in (manifest.get("detected_stacks") or ())) or "unknown"
    active_gates = [
        {"id": str(g.get("id") or ""), "cmd": str(g.get("cmd") or ""), "paths": list(g.get("paths") or ())}
        for g in (*(manifest.get("always") or ()), *(manifest.get("on_paths") or ()))
        if isinstance(g, Mapping) and g.get("cmd")
    ][:24]
    degraded_gates = [
        {"id": str(g.get("id") or ""), "cmd": str(g.get("cmd") or ""), "reason": str(g.get("reason") or "")[:120]}
        for g in (manifest.get("degraded") or ())
        if isinstance(g, Mapping) and g.get("cmd")
    ][:10]
    compact_items = []
    for c in candidates:
        item: dict[str, Any] = {
            "learning_id": c.get("learning_id"),
            "task": c.get("task") or "",
            "kind": c.get("kind"),
            "summary": c.get("summary"),
            "suggested_kind": c.get("suggested_kind") or "",
            "globs": c.get("globs") or [],
            "test_cmd": c.get("test_cmd") or "",
            "reason": c.get("reason") or "",
        }
        if c.get("synth_reason"):
            item["prev_synth_reason"] = c.get("synth_reason")
        compact_items.append(item)
    return (
        "你是研发验证基座的受控测试覆盖核查器（只读模式，严禁修改任何文件）。\n"
        "你的工作目录是最新 origin/main 的干净代码副本；你可以只读查阅与候选相关的源码、测试文件和测试配置，但请聚焦目标路径、不要全仓泛扫。\n"
        "注意：**已下线自动生成单行正则规则**，禁止输出 `regex_rule`；所有候选一律按“活跃交付门禁实际覆盖情况”做三分类（外加过时项清理）。\n"
        f"目标仓库：{repo.name}（技术栈：{stacks}）\n"
        f"当前活跃交付门禁（always + on_paths）：{json.dumps(active_gates, ensure_ascii=False)}\n"
        f"当前已降级/未执行的门禁（degraded，不算已覆盖）：{json.dumps(degraded_gates, ensure_ascii=False)}\n\n"
        "请逐条核查下面的 pending_candidates，每条选择以下 4 种动作之一：\n"
        "1. `already_covered`：**仅当上述活跃门禁（未在 degraded 中）实际会执行主干已有单测/守卫并覆盖该回归点时才可选**。"
        "若测试文件所在子包被根测试配置排除或对应全量测试在 `degraded` 中，绝不得判 `already_covered`，应改选 `fixed_test_cmd`。"
        "必须给出至少 1 个本仓真实存在的 `evidence_files` 相对路径及简洁 `reason`（外层会硬校验文件存在性）。\n"
        "2. `fixed_test_cmd`：最新主干已存在对应的定向回归单测文件/用例，但**活跃交付门禁不会跑它（例如子包全量单测已降级或不在默认套件内）**。"
        "给出单条安全快测命令 `test_cmd`（无管道/重定向/`&&`，≤60s 通过）与**聚焦具体模块子目录的窄路径 `globs`**"
        "（严禁使用 `**/*` 或 `apps/<pkg>/**` 这类整仓/整应用宽通配），供外层实跑绑定。\n"
        "3. `needs_repo_test`：查阅最新主干后确认**确实尚无对应回归单测覆盖**、且存在真实复发风险时，输出本动作。"
        "必须提供：\n"
        "   - `plain_impact`：一句给非代码读者看的大白话业务影响（≤40字，不堆砌类名/函数名）；\n"
        "   - `suggested_test`：给后续接单的业务仓 Agent 看的补测要点；\n"
        "   - `reason`：简短技术缺口依据。\n"
        "4. `obsolete_or_low_value`：目标代码/文件已删除重构不再适用，或仅为一次性评审措辞/环境偶发问题且无实质复发风险；给出清晰 `reason`。**严禁把真实未测缺口当低价值敷衍忽略**。\n\n"
        "最终只输出一个合法 JSON 对象（不要额外解释文字）：\n"
        '{"proposals": [{"learning_id": "...", '
        '"action": "already_covered|fixed_test_cmd|needs_repo_test|obsolete_or_low_value", '
        '"globs": [], "test_cmd": "", "evidence_files": [], "plain_impact": "", "suggested_test": "", "reason": "..."}]}\n\n'
        f"待核查候选：\n{json.dumps(compact_items, ensure_ascii=False, indent=2)}\n"
    )


def synthesize_pending_candidates(
    repo: str | Path,
    *,
    state_root: Optional[str | Path] = None,
    hwf_home: Optional[str | Path] = None,
    max_items: int = 12,
    batch_size: int = _SYNTH_DEFAULT_BATCH_SIZE,
    recheck_manual: bool = False,
    recheck_rejected: bool = False,
    backtest_limit: int = VB.BACKTEST_COMMITS,
    dry_run: bool = False,
    fetch_origin: bool = True,
    model_fn: Optional[Callable[[str, Path], tuple[Optional[str], Optional[str], str]]] = None,
    run_fn: Callable[[str, Path, float], tuple[int, str, float]] = _run_cmd,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """
    受控规则/测试核查合成层：
      - 自动 fetch 最新 origin/main 并在干净 detached worktree 内按任务与测试路径分组只读核查、跑四道沙盒与测试试跑，绝不碰主仓工作区；
      - 所有提案一律不信任模型结论：正则强制过四道沙盒（并拦截重复已拒误报正则），单测过安全白名单 + 实跑，already_covered 硬校验证据文件真实存在；
      - 已覆盖/已过时的候选自动移出 pending_candidates 归档至 resolved_candidates（可 rollback）；
      - 真正缺失单测且无法正则化的标为 needs_repo_test 并附大白话业务影响，供复盘按仓库打包成高层提案。
    """
    root = Path(repo).expanduser().resolve()
    ident = VB.repo_identity(root)
    bdir = VB.bases_root(state_root) / ident["slug"]
    manifest_p = bdir / "manifest.yaml"
    rules_p = bdir / "rules.yaml"
    if not manifest_p.is_file() or not rules_p.is_file():
        return {"ok": True, "repo_id": ident["repo_id"], "skipped": "no_base", "processed": 0}

    now = now_ts if now_ts is not None else time.time()
    now_s = iso_local(now)
    manifest = VB.load_yaml(manifest_p, default={})
    rules_doc = VB.load_yaml(
        rules_p,
        default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": [], "resolved_candidates": []},
    )
    pending_all = [dict(c) for c in (rules_doc.get("pending_candidates") or ()) if isinstance(c, Mapping)]
    learnings_by_id = {
        str(r.get("learning_id") or ""): r
        for r in read_jsonl(bdir / "learnings.jsonl")
        if isinstance(r, Mapping) and r.get("learning_id")
    }

    eligible: list[dict[str, Any]] = []
    for c in pending_all:
        lid = str(c.get("learning_id") or "")
        kind = str(c.get("kind") or "")
        st = str(c.get("synth_status") or "")
        att = int(c.get("synth_attempts") or 0)
        if kind not in ("manual_guard_candidate", "test_bind_failed", "rule_sandbox_rejected"):
            continue
        if st in ("promoted", "needs_repo_test"):
            continue
        if st == "keep_manual":
            if not recheck_manual:
                continue
        else:
            ev_sig = _candidate_evidence_sig(c, learnings_by_id.get(lid))
            prev_sig = str(c.get("synth_evidence_sig") or "")
            same_evidence = (not prev_sig) or (prev_sig == ev_sig)
            if not recheck_rejected:
                # 沙盒初始已拒的 rule_sandbox_rejected 在无新样本证据时最多再核查 1 次，避免反复合成误报正则
                if kind == "rule_sandbox_rejected" and st == "sandbox_rejected" and att >= 1 and same_evidence:
                    continue
                if att >= _SYNTH_MAX_ATTEMPTS and same_evidence:
                    continue
        eligible.append(c)
        if len(eligible) >= max(1, int(max_items)):
            break

    if not eligible:
        return {
            "ok": True,
            "repo_id": ident["repo_id"],
            "dry_run": dry_run,
            "processed": 0,
            "activated_rules": [],
            "bound_tests": [],
            "auto_archived": [],
            "test_gaps": [],
            "kept_manual": [],
            "rejected": [],
        }

    # 按任务与关联测试/路径分组排序，让指向同一批测试文件的候选落在同一批内一次核实
    eligible.sort(
        key=lambda c: (
            str(c.get("task") or ""),
            tuple(sorted(str(g).strip() for g in (c.get("globs") or ()) if str(g).strip())),
            str(c.get("learning_id") or ""),
        )
    )

    home_p = Path(hwf_home) if hwf_home is not None else RC.HWF_HOME
    step = max(1, int(batch_size or _SYNTH_DEFAULT_BATCH_SIZE))
    chunks = [eligible[i : i + step] for i in range(0, len(eligible), step)]

    activated_rules: list[dict[str, Any]] = []
    bound_tests: list[dict[str, Any]] = []
    auto_archived: list[dict[str, Any]] = []
    test_gaps: list[dict[str, Any]] = []
    kept_manual: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    batch_errors: list[dict[str, Any]] = []
    promoted_lids: set[str] = set()
    archived_records: dict[str, dict[str, Any]] = {}
    updated_pending_meta: dict[str, dict[str, Any]] = {}

    existing_rules = [dict(r) for r in (rules_doc.get("rules") or ()) if isinstance(r, Mapping)]
    existing_rule_ids = {str(r.get("id") or "") for r in existing_rules}
    existing_rule_pats = {str(r.get("pattern") or "") for r in existing_rules if r.get("status") == "enforced"}
    on_paths = [dict(g) for g in (manifest.get("on_paths") or ()) if isinstance(g, Mapping)]
    always_cmds = {
        _canon_cmd(str(g.get("cmd") or ""))
        for g in (manifest.get("always") or ())
        if isinstance(g, Mapping) and str(g.get("cmd") or "").strip()
    }
    retired_gates_map = dict(manifest.get("retired_gates") or {}) if isinstance(manifest.get("retired_gates"), Mapping) else {}
    retired_cmds = {_canon_cmd(c) for c in _retired_cmd_set(manifest)}
    used_label = ""
    processed_count = 0

    with _isolated_main_worktree(root, fetch=fetch_origin) as (eval_root, base_meta):
        base_fields = {
            "base_ref": base_meta.get("ref") or "",
            "base_sha": (base_meta.get("sha") or "")[:12],
            "fetched_origin": bool(base_meta.get("fetched_origin")),
            "isolated_worktree": bool(base_meta.get("isolated_worktree")),
        }
        if base_meta.get("isolation_failed") or eval_root is None:
            return {
                "ok": False,
                "repo_id": ident["repo_id"],
                "dry_run": dry_run,
                **base_fields,
                "isolation_failed": True,
                "error": "isolation_failed",
                "diag": base_meta.get("worktree_error") or "failed to create isolated worktree",
            }
        deps_done = False

        for chunk in chunks:
            prompt = _build_synth_prompt(root, manifest, chunk)
            if model_fn is not None:
                raw_text, m_err, m_diag = model_fn(prompt, eval_root)
                used_label = "custom"
            else:
                raw_text, _, m_err, m_diag, used_cfg, _ = RC.run_headless_with_fallback(
                    "verify_synth",
                    prompt=prompt,
                    mode="readonly",
                    forbid_tools=False,
                    cwd=eval_root,
                    defaults=_SYNTH_DEFAULTS,
                    hwf_home=home_p,
                )
                used_label = f"{used_cfg.get('tool', '')}/{used_cfg.get('model', '')}".strip("/")

            if m_err or not raw_text:
                batch_errors.append({"error": m_err or "empty_response", "diag": str(m_diag or "")[:240]})
                continue

            parsed = _extract_json_object(raw_text)
            proposals_raw = parsed.get("proposals") if isinstance(parsed, dict) else None
            if not isinstance(proposals_raw, list):
                batch_errors.append({"error": "invalid_json", "diag": raw_text[:200]})
                continue

            prop_by_id = {
                str(p.get("learning_id") or "").strip(): p
                for p in proposals_raw
                if isinstance(p, Mapping) and str(p.get("learning_id") or "").strip()
            }

            for cand in chunk:
                processed_count += 1
                lid = str(cand.get("learning_id") or "")
                prop = prop_by_id.get(lid)
                prev_att = 0 if (recheck_manual and str(cand.get("synth_status") or "") == "keep_manual") else int(cand.get("synth_attempts") or 0)
                att_next = prev_att + 1
                if not prop:
                    updated_pending_meta[lid] = {
                        "synth_attempts": att_next,
                        "synth_status": "no_proposal",
                        "synth_at": now_s,
                    }
                    rejected.append({"learning_id": lid, "reason": "合成模型未返回该项提案"})
                    continue

                action = str(prop.get("action") or "needs_repo_test").strip()

                if action == "already_covered":
                    ev_files = _verify_evidence_files(eval_root, prop.get("evidence_files"))
                    reason = str(prop.get("reason") or "").strip()[:220]
                    if not ev_files:
                        rej_msg = "声称主干已覆盖但未提供真实存在的证据文件"
                        updated_pending_meta[lid] = {
                            "synth_attempts": att_next,
                            "synth_status": "sandbox_rejected",
                            "synth_reason": rej_msg,
                            "synth_at": now_s,
                        }
                        rejected.append({"learning_id": lid, "reason": rej_msg})
                        continue
                    cov_err = _active_gate_coverage_issue(
                        {**manifest, "on_paths": on_paths},
                        ev_files,
                        prop.get("globs") or cand.get("globs") or (),
                    )
                    if cov_err:
                        updated_pending_meta[lid] = {
                            "synth_attempts": att_next,
                            "synth_status": "sandbox_rejected",
                            "synth_reason": cov_err,
                            "synth_at": now_s,
                        }
                        rejected.append({"learning_id": lid, "reason": cov_err})
                        continue
                    promoted_lids.add(lid)
                    rec = {
                        **cand,
                        "decision": "auto_already_covered",
                        "evidence_files": ev_files,
                        "resolved_reason": reason or f"主干已有测试/实现覆盖（{', '.join(ev_files[:2])}）",
                        "resolved_at": now_s,
                        "resolved_by": used_label,
                    }
                    archived_records[lid] = rec
                    auto_archived.append({
                        "learning_id": lid,
                        "decision": "auto_already_covered",
                        "evidence_files": ev_files,
                        "reason": rec["resolved_reason"],
                    })
                    continue

                if action == "obsolete_or_low_value":
                    reason = str(prop.get("reason") or "").strip()[:220]
                    if len(reason) < 4:
                        rej_msg = "obsolete_or_low_value 缺少有效说明理由"
                        updated_pending_meta[lid] = {
                            "synth_attempts": att_next,
                            "synth_status": "sandbox_rejected",
                            "synth_reason": rej_msg,
                            "synth_at": now_s,
                        }
                        rejected.append({"learning_id": lid, "reason": rej_msg})
                        continue
                    ev_files = _verify_evidence_files(eval_root, prop.get("evidence_files"))
                    promoted_lids.add(lid)
                    rec = {
                        **cand,
                        "decision": "auto_dismissed",
                        **({"evidence_files": ev_files} if ev_files else {}),
                        "resolved_reason": reason,
                        "resolved_at": now_s,
                        "resolved_by": used_label,
                    }
                    archived_records[lid] = rec
                    auto_archived.append({
                        "learning_id": lid,
                        "decision": "auto_dismissed",
                        "reason": reason,
                    })
                    continue

                if action in ("needs_repo_test", "keep_manual"):
                    reason = str(prop.get("reason") or "不适合单行确定性规则且主干尚缺回归单测")[:220]
                    plain_impact = str(prop.get("plain_impact") or "").strip()[:120]
                    suggested_test = str(prop.get("suggested_test") or "").strip()[:200]
                    new_status = "needs_repo_test" if action == "needs_repo_test" else "keep_manual"
                    meta_u: dict[str, Any] = {
                        "synth_attempts": att_next,
                        "synth_status": new_status,
                        "synth_reason": reason,
                        "synth_at": now_s,
                    }
                    if plain_impact:
                        meta_u["plain_impact"] = plain_impact
                    if suggested_test:
                        meta_u["suggested_test"] = suggested_test
                    updated_pending_meta[lid] = meta_u
                    gap_entry = {
                        "learning_id": lid,
                        "status": new_status,
                        "plain_impact": plain_impact,
                        "suggested_test": suggested_test,
                        "reason": reason,
                    }
                    test_gaps.append(gap_entry)
                    kept_manual.append({"learning_id": lid, "reason": reason})
                    continue

                if action == "regex_rule":
                    # 已下线自动生成单行正则规则（改由门禁实际覆盖三分类处理）
                    pat = str(prop.get("pattern") or "").strip()
                    orig_lrn = learnings_by_id.get(lid) or {}
                    ev_sig = _candidate_evidence_sig(cand, orig_lrn)
                    rej_pats = _rejected_patterns_of(cand)
                    reason = "已下线自动生成单行正则规则，请改为 already_covered / fixed_test_cmd / needs_repo_test"
                    next_rej_pats = [*rej_pats, pat] if (pat and pat not in rej_pats) else rej_pats
                    updated_pending_meta[lid] = {
                        "synth_attempts": att_next,
                        "synth_status": "sandbox_rejected",
                        "synth_reason": reason,
                        **({"synth_pattern": pat} if pat else {}),
                        **({"rejected_patterns": next_rej_pats[-8:]} if next_rej_pats else {}),
                        "synth_evidence_sig": ev_sig,
                        "synth_at": now_s,
                    }
                    rejected.append({"learning_id": lid, **({"pattern": pat} if pat else {}), "reason": reason})
                    continue

                if action == "fixed_test_cmd":
                    raw_tcmd = str(prop.get("test_cmd") or "").strip()
                    tcmd = _canon_cmd(raw_tcmd)
                    safe_ok, safe_err = is_safe_test_command(raw_tcmd)
                    if not safe_ok:
                        reason = safe_err or "测试命令不在安全白名单中"
                        updated_pending_meta[lid] = {
                            "synth_attempts": att_next, "synth_status": "sandbox_rejected",
                            "synth_reason": reason, "synth_at": now_s,
                        }
                        rejected.append({"learning_id": lid, "test_cmd": raw_tcmd, "reason": reason})
                        continue
                    if tcmd in retired_cmds:
                        promoted_lids.add(lid)
                        rec = {
                            **cand,
                            "decision": "auto_dismissed",
                            "resolved_reason": f"对应回归命令此前已明确退场，不再重复绑定：{raw_tcmd}",
                            "resolved_at": now_s,
                            "resolved_by": used_label,
                        }
                        archived_records[lid] = rec
                        auto_archived.append({
                            "learning_id": lid,
                            "decision": "auto_dismissed",
                            "reason": rec["resolved_reason"],
                        })
                        continue
                    raw_globs = [str(g).strip() for g in (prop.get("globs") or cand.get("globs") or ()) if str(g).strip()]
                    narrow_globs = [g for g in raw_globs if not _is_overly_broad_test_glob(g)]
                    if tcmd in always_cmds:
                        promoted_lids.add(lid)
                        rec = {
                            **cand,
                            "decision": "auto_already_covered",
                            "resolved_reason": f"对应回归命令已在 always 门禁中全量覆盖：{raw_tcmd}",
                            "resolved_at": now_s,
                            "resolved_by": used_label,
                        }
                        archived_records[lid] = rec
                        auto_archived.append({
                            "learning_id": lid,
                            "decision": "auto_already_covered",
                            "reason": rec["resolved_reason"],
                        })
                        continue
                    same_cmd_gates = [g for g in on_paths if _canon_cmd(str(g.get("cmd") or "")) == tcmd]
                    if same_cmd_gates and narrow_globs and any(_gate_paths_cover_globs(g.get("paths") or (), narrow_globs) for g in same_cmd_gates):
                        # 对应回归命令已在基座绑定中且 paths 覆盖当前候选模块，直接自动归档出队
                        promoted_lids.add(lid)
                        rec = {
                            **cand,
                            "decision": "auto_already_covered",
                            "resolved_reason": f"对应回归命令已绑定在基座门禁中并覆盖当前路径：{raw_tcmd}",
                            "resolved_at": now_s,
                            "resolved_by": used_label,
                        }
                        archived_records[lid] = rec
                        auto_archived.append({
                            "learning_id": lid,
                            "decision": "auto_already_covered",
                            "reason": rec["resolved_reason"],
                        })
                        continue
                    if not narrow_globs:
                        reason = "路径范围过宽（禁止 **/* 或 apps/<pkg>/** 等整应用通配），请限定到具体模块子目录"
                        updated_pending_meta[lid] = {
                            "synth_attempts": att_next, "synth_status": "sandbox_rejected",
                            "synth_reason": reason, "synth_test_cmd": raw_tcmd, "synth_at": now_s,
                        }
                        rejected.append({"learning_id": lid, "test_cmd": raw_tcmd, "reason": reason})
                        continue
                    if base_meta.get("isolated_worktree") and not deps_done and run_fn is _run_cmd:
                        _prepare_worktree_deps(root, eval_root)
                        deps_done = True
                    rc, test_out, dur_s = run_fn(raw_tcmd, eval_root, 60.0)
                    tdiag = _extract_test_diagnostics(test_out, cwd=eval_root)
                    if rc == 0 and dur_s <= 60.0 and not tdiag["zero_tests"]:
                        if same_cmd_gates:
                            # 同命令已有门禁但未覆盖当前模块路径：合并扩展其 paths，不重复建第二条同命令门禁
                            target_g = same_cmd_gates[0]
                            merged_paths = list(dict.fromkeys([*(str(p) for p in (target_g.get("paths") or ())), *narrow_globs]))
                            target_g["paths"] = merged_paths
                            target_g["_paths_extended"] = True
                            promoted_lids.add(lid)
                            bound_tests.append({"id": str(target_g.get("id") or ""), "learning_id": lid, "cmd": raw_tcmd, "paths": merged_paths})
                            continue
                        gid = _slug_id("evolved_test", f"synth_{lid}_{tcmd}")
                        if gid in retired_gates_map:
                            promoted_lids.add(lid)
                            rec = {
                                **cand,
                                "decision": "auto_dismissed",
                                "resolved_reason": f"门禁 {gid} 已在退场墓碑中，跳过复活",
                                "resolved_at": now_s,
                                "resolved_by": used_label,
                            }
                            archived_records[lid] = rec
                            auto_archived.append({"learning_id": lid, "decision": "auto_dismissed", "reason": rec["resolved_reason"]})
                            continue
                        gate_entry = {
                            "id": gid,
                            "paths": narrow_globs,
                            "cmd": raw_tcmd,
                            "timeout_s": 90,
                            "source": f"auto-evolved:synth:{lid}",
                            "fix_hint": f"回归测试失败（来源：{cand.get('summary') or lid}）",
                            "baseline_duration_s": dur_s,
                        }
                        on_paths.append(gate_entry)
                        promoted_lids.add(lid)
                        bound_tests.append({"id": gid, "learning_id": lid, "cmd": raw_tcmd, "paths": narrow_globs})
                    else:
                        fail_kind = "未执行任何用例" if (rc == 0 and tdiag["zero_tests"]) else f"rc={rc}，耗时 {dur_s}s"
                        err_hint = f"：{tdiag['first_error']}" if tdiag["first_error"] else ""
                        reason = f"修正后测试命令试跑失败（{fail_kind}）{err_hint}"[:260]
                        meta_fail: dict[str, Any] = {
                            "synth_attempts": att_next,
                            "synth_status": "sandbox_rejected",
                            "synth_reason": reason,
                            "synth_test_cmd": raw_tcmd,
                            "test_error_excerpt": tdiag["first_error"],
                            "test_cwd": tdiag["cwd_label"],
                            "synth_at": now_s,
                        }
                        if tdiag["test_count"] is not None:
                            meta_fail["test_count_hint"] = tdiag["test_count"]
                        updated_pending_meta[lid] = meta_fail
                        rejected.append({
                            "learning_id": lid,
                            "test_cmd": raw_tcmd,
                            "reason": reason,
                            "test_error_excerpt": tdiag["first_error"],
                        })
                    continue

                updated_pending_meta[lid] = {
                    "synth_attempts": att_next, "synth_status": "sandbox_rejected",
                    "synth_reason": f"未知动作 {action!r}", "synth_at": now_s,
                }
                rejected.append({"learning_id": lid, "reason": f"未知动作 {action!r}"})

    if processed_count == 0 and batch_errors:
        first_err = batch_errors[0]
        return {
            "ok": False,
            "repo_id": ident["repo_id"],
            "dry_run": dry_run,
            **base_fields,
            "model": used_label,
            "error": first_err["error"],
            "diag": first_err["diag"],
        }

    if not dry_run and (activated_rules or bound_tests or archived_records or updated_pending_meta):
        with file_lock(bdir / "base.lock"):
            m_cur = VB.load_yaml(manifest_p, default={})
            r_cur = VB.load_yaml(
                rules_p,
                default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": [], "resolved_candidates": []},
            )
            before_m, before_r = VB.clone_plain(m_cur), VB.clone_plain(r_cur)
            if bound_tests:
                cur_on = [dict(g) for g in (m_cur.get("on_paths") or ()) if isinstance(g, Mapping)]
                cur_by_cmd = {_canon_cmd(str(g.get("cmd") or "")): g for g in cur_on}
                for g in on_paths:
                    c_norm = _canon_cmd(str(g.get("cmd") or ""))
                    if g.get("_paths_extended") and c_norm in cur_by_cmd:
                        cur_by_cmd[c_norm]["paths"] = list(dict.fromkeys([
                            *(str(p) for p in (cur_by_cmd[c_norm].get("paths") or ())),
                            *(str(p) for p in (g.get("paths") or ())),
                        ]))
                    elif str(g.get("source") or "").startswith("auto-evolved:synth:") and c_norm not in cur_by_cmd:
                        clean_g = {k: v for k, v in g.items() if not str(k).startswith("_")}
                        cur_on.append(clean_g)
                        cur_by_cmd[c_norm] = clean_g
                m_cur["on_paths"] = cur_on
                m_cur["updated_at"] = now_s
                VB.dump_yaml(manifest_p, m_cur)
            cur_rules = list(r_cur.get("rules") or ())
            cur_rids = {str(r.get("id") or "") for r in cur_rules if isinstance(r, Mapping)}
            for r in existing_rules:
                if str(r.get("origin") or "").startswith("synth:") and str(r.get("id") or "") not in cur_rids:
                    cur_rules.append(r)
                    cur_rids.add(str(r.get("id") or ""))
            new_pending = []
            for p in (r_cur.get("pending_candidates") or ()):
                if not isinstance(p, Mapping):
                    continue
                pid = str(p.get("learning_id") or "")
                if pid in promoted_lids:
                    continue
                if pid in updated_pending_meta:
                    new_pending.append({**dict(p), **updated_pending_meta[pid]})
                else:
                    new_pending.append(dict(p))
            resolved_hist = [dict(x) for x in (r_cur.get("resolved_candidates") or ()) if isinstance(x, Mapping)]
            if archived_records:
                resolved_by_id = {str(x.get("learning_id") or ""): i for i, x in enumerate(resolved_hist) if x.get("learning_id")}
                for aid, rec in archived_records.items():
                    if aid in resolved_by_id:
                        resolved_hist[resolved_by_id[aid]] = rec
                    else:
                        resolved_by_id[aid] = len(resolved_hist)
                        resolved_hist.append(rec)
            r_cur["rules"] = cur_rules
            r_cur["pending_candidates"] = new_pending[-200:]
            r_cur["resolved_candidates"] = resolved_hist[-200:]
            r_cur["updated_at"] = now_s
            VB.dump_yaml(rules_p, r_cur)
            if activated_rules or bound_tests or archived_records:
                VB.record_changelog(
                    bdir,
                    action="auto_synth",
                    summary=(
                        f"受控核查合成：生效规则 +{len(activated_rules)}，绑定回归测试 +{len(bound_tests)}，"
                        f"自动核实归档 {len(archived_records)}，确认单测缺口 {len(test_gaps)}"
                    ),
                    before_manifest=before_m,
                    before_rules=before_r,
                    meta={
                        "model": used_label,
                        **base_fields,
                        "activated_rules": [x["id"] for x in activated_rules],
                        "bound_tests": [x["id"] for x in bound_tests],
                        "auto_archived": sorted(archived_records.keys()),
                        "test_gaps": [x["learning_id"] for x in test_gaps],
                    },
                )
        if activated_rules or bound_tests or archived_records or updated_pending_meta:
            VB.try_sync_push(state_root=state_root, reason=f"synth: {ident['repo_id']}")

    return {
        "ok": True,
        "repo_id": ident["repo_id"],
        "dry_run": dry_run,
        **base_fields,
        "model": used_label,
        "processed": processed_count,
        "activated_rules": activated_rules,
        "bound_tests": bound_tests,
        "auto_archived": auto_archived,
        "test_gaps": test_gaps,
        "kept_manual": kept_manual,
        "rejected": rejected,
        **({"batch_errors": batch_errors} if batch_errors else {}),
    }


_RESOLVE_DECISIONS = frozenset({"dismiss", "promoted_to_repo_test", "keep_manual", "needs_repo_test"})


def resolve_pending_candidates(
    repo_spec: str | Path,
    learning_ids: Sequence[str] = (),
    *,
    decision: str = "dismiss",
    reason: str = "",
    all_gaps: bool = False,
    state_root: Optional[str | Path] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """归档或标注待处理验证沉淀：dismiss / promoted_to_repo_test（归档出队），或 needs_repo_test / keep_manual（保留为单测缺口）。"""
    dec = str(decision or "dismiss").strip()
    if dec not in _RESOLVE_DECISIONS:
        raise ValueError(f"不支持的决策类型 {dec!r}，可选：{', '.join(sorted(_RESOLVE_DECISIONS))}")
    targets = [str(x).strip() for x in learning_ids if str(x).strip()]
    if not targets and not all_gaps:
        raise ValueError("必须至少提供一个 --id <learning_id> 或指定 --all-gaps")

    info = resolve_base_spec(repo_spec, state_root=state_root, allow_create=False)
    bdir = Path(info["base_dir"])
    rules_p = bdir / "rules.yaml"
    manifest_p = bdir / "manifest.yaml"
    now = now_ts if now_ts is not None else time.time()
    now_s = iso_local(now)
    target_set = set(targets)

    resolved_items: list[dict[str, Any]] = []
    marked_items: list[dict[str, Any]] = []
    found_ids: set[str] = set()

    with file_lock(bdir / "base.lock"):
        manifest = VB.load_yaml(manifest_p, default={})
        rules_doc = VB.load_yaml(
            rules_p,
            default={"schema_version": VB.SCHEMA_VERSION, "rules": [], "pending_candidates": [], "resolved_candidates": []},
        )
        before_m, before_r = VB.clone_plain(manifest), VB.clone_plain(rules_doc)
        pending = [dict(c) for c in (rules_doc.get("pending_candidates") or ()) if isinstance(c, Mapping)]
        resolved_hist = [dict(c) for c in (rules_doc.get("resolved_candidates") or ()) if isinstance(c, Mapping)]
        if all_gaps:
            for item in pending:
                if str(item.get("synth_status") or "") in _TEST_GAP_STATUSES and (lid := str(item.get("learning_id") or "").strip()):
                    target_set.add(lid)

        kept_pending: list[dict[str, Any]] = []
        for item in pending:
            lid = str(item.get("learning_id") or "").strip()
            if lid not in target_set:
                kept_pending.append(item)
                continue
            found_ids.add(lid)
            if dec in _TEST_GAP_STATUSES:
                updated = {
                    **item,
                    "synth_status": dec,
                    "synth_reason": reason or item.get("synth_reason") or "保留为业务仓单测缺口",
                    "resolved_at": now_s,
                }
                kept_pending.append(updated)
                marked_items.append({"learning_id": lid, "decision": dec, "summary": item.get("summary") or ""})
            else:
                archived = {
                    **item,
                    "decision": dec,
                    "resolved_reason": reason or ("人工/Agent 确认忽略" if dec == "dismiss" else "已转为业务仓单测/守卫"),
                    "resolved_at": now_s,
                }
                resolved_hist.append(archived)
                resolved_items.append({"learning_id": lid, "decision": dec, "summary": item.get("summary") or ""})

        mutated = bool(resolved_items or marked_items)
        if mutated:
            rules_doc["pending_candidates"] = kept_pending[-50:]
            rules_doc["resolved_candidates"] = resolved_hist[-200:]
            rules_doc["updated_at"] = now_s
            VB.dump_yaml(rules_p, rules_doc)
            VB.record_changelog(
                bdir,
                action="resolve_pending",
                summary=f"归档/标注验证沉淀项（{dec}）：{len(resolved_items) + len(marked_items)} 项",
                before_manifest=before_m,
                before_rules=before_r,
                meta={
                    "decision": dec,
                    "reason": reason,
                    "learning_ids": sorted(found_ids),
                },
            )

    if mutated:
        VB.try_sync_push(state_root=state_root, reason=f"resolve({dec}): {info['repo_id']}")

    not_found = [x for x in targets if x not in found_ids]
    return {
        "ok": True,
        "repo_id": info["repo_id"],
        "slug": info["slug"],
        "decision": dec,
        "resolved": resolved_items,
        "marked": marked_items,
        "not_found": not_found,
        "remaining_pending": len(kept_pending),
    }


def retire_manifest_items(
    repo_spec: str | Path,
    *,
    gate_ids: Sequence[str] = (),
    domains: Sequence[str] = (),
    narrow_gates: Optional[Mapping[str, Sequence[str]]] = None,
    timeout_overrides: Optional[Mapping[str, int]] = None,
    rule_ids: Sequence[str] = (),
    reason: str = "",
    state_root: Optional[str | Path] = None,
    dry_run: bool = False,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """退场门禁/高危域/演进规则（写退场墓碑防复活），并持久化门禁路径收窄与超时覆盖（gate_overrides）。"""
    g_targets = [str(x).strip() for x in gate_ids if str(x).strip()]
    d_targets = [str(x).strip() for x in domains if str(x).strip()]
    r_targets = [str(x).strip() for x in rule_ids if str(x).strip()]
    n_map = {
        str(k).strip(): [str(p).strip() for p in v if str(p).strip()]
        for k, v in (narrow_gates or {}).items()
        if str(k).strip() and v
    }
    t_map: dict[str, int] = {}
    for k, v in (timeout_overrides or {}).items():
        gid = str(k).strip()
        if not gid:
            continue
        sec = int(v)
        if not (1 <= sec <= 900):
            raise ValueError(f"--set-timeout 超时秒数须在 1..900 之间：{gid}={v}")
        t_map[gid] = sec
    if not (g_targets or d_targets or n_map or t_map or r_targets):
        raise ValueError("必须至少指定 --retire-gate、--retire-domain、--narrow-gate、--set-timeout 或 --retire-rule 之一")

    info = resolve_base_spec(repo_spec, state_root=state_root, allow_create=False)
    bdir = Path(info["base_dir"])
    manifest_p = bdir / "manifest.yaml"
    rules_p = bdir / "rules.yaml"
    now = now_ts if now_ts is not None else time.time()
    now_s = iso_local(now)
    reason_s = str(reason or "manual_prune").strip()[:200]

    g_set = set(g_targets)
    d_set = set(d_targets)
    r_set = set(r_targets)
    retired_gates_out: list[dict[str, Any]] = []
    retired_domains_out: list[str] = []
    retired_rules_out: list[dict[str, Any]] = []
    narrowed_out: list[dict[str, Any]] = []
    timeout_out: list[dict[str, Any]] = []
    found_gates: set[str] = set()
    found_domains: set[str] = set()
    found_timeout_gates: set[str] = set()
    found_rules: set[str] = set()

    with file_lock(bdir / "base.lock"):
        manifest = VB.load_yaml(manifest_p, default={})
        rules_doc = VB.load_yaml(rules_p, default={})
        before_m, before_r = VB.clone_plain(manifest), VB.clone_plain(rules_doc)

        retired_gates_map = dict(manifest.get("retired_gates") or {}) if isinstance(manifest.get("retired_gates"), Mapping) else {}
        retired_domains_map = (
            dict(manifest.get("retired_high_risk_domains") or {})
            if isinstance(manifest.get("retired_high_risk_domains"), Mapping)
            else {}
        )
        gate_overrides: dict[str, dict[str, Any]] = (
            {
                str(k): dict(v)
                for k, v in (manifest.get("gate_overrides") or {}).items()
                if str(k).strip() and isinstance(v, Mapping)
            }
            if isinstance(manifest.get("gate_overrides"), Mapping)
            else {}
        )
        manifest_mutated = False
        rules_mutated = False

        for bucket in ("always", "on_paths"):
            kept: list[dict[str, Any]] = []
            for g in (manifest.get(bucket) or ()):
                if not isinstance(g, Mapping):
                    continue
                gid = str(g.get("id") or "")
                if gid in g_set:
                    found_gates.add(gid)
                    tomb = {
                        "retired_at": now_s,
                        "reason": reason_s,
                        "cmd": " ".join(str(g.get("cmd") or "").split()),
                        "source": str(g.get("source") or ""),
                    }
                    retired_gates_map[gid] = tomb
                    gate_overrides.pop(gid, None)
                    retired_gates_out.append({"id": gid, "bucket": bucket, **tomb})
                    manifest_mutated = True
                    continue
                item = dict(g)
                if bucket == "on_paths" and gid in n_map:
                    old_paths = list(item.get("paths") or ())
                    new_paths = list(n_map[gid])
                    ov = gate_overrides.setdefault(gid, {})
                    if old_paths != new_paths or ov.get("paths") != new_paths:
                        item["paths"] = new_paths
                        ov["paths"] = new_paths
                        narrowed_out.append({"id": gid, "old_paths": old_paths, "new_paths": new_paths})
                        manifest_mutated = True
                if gid in t_map:
                    found_timeout_gates.add(gid)
                    old_t = item.get("timeout_s")
                    new_t = int(t_map[gid])
                    ov = gate_overrides.setdefault(gid, {})
                    if old_t != new_t or ov.get("timeout_s") != new_t:
                        item["timeout_s"] = new_t
                        ov["timeout_s"] = new_t
                        timeout_out.append({"id": gid, "old_timeout_s": old_t, "new_timeout_s": new_t})
                        manifest_mutated = True
                kept.append(item)
            manifest[bucket] = kept

        new_domains: list[str] = []
        for dom in (manifest.get("high_risk_domains") or ()):
            ds = str(dom or "").strip()
            if not ds:
                continue
            if ds in d_set:
                found_domains.add(ds)
                retired_domains_map[ds] = {"retired_at": now_s, "reason": reason_s}
                retired_domains_out.append(ds)
                manifest_mutated = True
            else:
                new_domains.append(ds)
        manifest["high_risk_domains"] = new_domains
        if retired_gates_map:
            manifest["retired_gates"] = retired_gates_map
        if retired_domains_map:
            manifest["retired_high_risk_domains"] = retired_domains_map
        if gate_overrides:
            manifest["gate_overrides"] = gate_overrides
        else:
            manifest.pop("gate_overrides", None)

        if r_set:
            rules_list = rules_doc.get("rules") or []
            for r in rules_list:
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or "").strip()
                if rid not in r_set:
                    continue
                found_rules.add(rid)
                prev_status = str(r.get("status") or "")
                if prev_status != "retired":
                    r["status"] = "retired"
                    r["retired_at"] = now_s
                    r["retired_reason"] = f"manual_prune: {reason_s}"
                    rules_mutated = True
                retired_rules_out.append({
                    "id": rid,
                    "previous_status": prev_status,
                    "retired_at": r.get("retired_at") or now_s,
                    "reason": r.get("retired_reason") or f"manual_prune: {reason_s}",
                })

        mutated = bool(manifest_mutated or rules_mutated)
        if mutated and not dry_run:
            if manifest_mutated:
                manifest["updated_at"] = now_s
                VB.dump_yaml(manifest_p, manifest)
            if rules_mutated:
                rules_doc["updated_at"] = now_s
                VB.dump_yaml(rules_p, rules_doc)
            VB.record_changelog(
                bdir,
                action="prune",
                summary=(
                    f"清理退场验证资产：退场门禁 -{len(retired_gates_out)}，"
                    f"退场高危域 -{len(retired_domains_out)}，退场规则 -{len(retired_rules_out)}，"
                    f"收窄路径 {len(narrowed_out)}，超时覆盖 {len(timeout_out)}（{reason_s}）"
                ),
                before_manifest=before_m,
                before_rules=before_r,
                meta={
                    "retired_gates": [x["id"] for x in retired_gates_out],
                    "retired_high_risk_domains": retired_domains_out,
                    "retired_rules": [x["id"] for x in retired_rules_out],
                    "narrowed_gates": [x["id"] for x in narrowed_out],
                    "timeout_overrides": [x["id"] for x in timeout_out],
                    "reason": reason_s,
                },
            )

    if mutated and not dry_run:
        VB.try_sync_push(state_root=state_root, reason=f"prune: {info['repo_id']}")

    return {
        "ok": True,
        "dry_run": dry_run,
        "repo_id": info["repo_id"],
        "slug": info["slug"],
        "retired_gates": retired_gates_out,
        "retired_domains": retired_domains_out,
        "retired_rules": retired_rules_out,
        "narrowed_gates": narrowed_out,
        "timeout_overrides": timeout_out,
        "not_found_gates": [x for x in g_targets if x not in found_gates],
        "not_found_domains": [x for x in d_targets if x not in found_domains],
        "not_found_timeout_gates": [x for x in t_map if x not in found_timeout_gates],
        "not_found_rules": [x for x in r_targets if x not in found_rules],
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("capture", help="采集任务/评审/真机/debug 验证学习线索")
    for fl, kw in (
        ("--repo", {"default": "."}), ("--task", {"default": ""}), ("--source", {"default": "task_wrapup"}),
        ("--review-file", {"action": "append", "default": []}), ("--bad-sha", {"default": ""}),
        ("--good-sha", {"default": ""}), ("--test-cmd", {"default": ""}), ("--pattern", {"default": ""}),
        ("--rule-id", {"default": ""}), ("--glob", {"action": "append", "default": []}),
        ("--message", {"default": ""}), ("--fix-hint", {"default": ""}), ("--scope", {"default": "prod_code"}),
        ("--state-dir", {"default": None}), ("--json", {"action": "store_true"}),
    ):
        pc.add_argument(fl, **kw)

    pe = sub.add_parser("evolve", help="对指定仓库执行自动迭代与四道沙盒校验")
    for fl, kw in (
        ("--repo", {"default": "."}), ("--state-dir", {"default": None}),
        ("--backtest-commits", {"type": int, "default": VB.BACKTEST_COMMITS}),
        ("--no-fetch", {"action": "store_true"}),
        ("--json", {"action": "store_true"}),
    ):
        pe.add_argument(fl, **kw)

    ps = sub.add_parser("status", help="查看仓库或全局验证基座信任度看板")
    ps.add_argument("--repo", default="", help="留空则汇总全部仓库")
    ps.add_argument("--state-dir", default=None)
    ps.add_argument("--json", action="store_true")

    pr = sub.add_parser("rollback", help="一键回滚验证基座到上一快照")
    pr.add_argument("--repo", default=".")
    pr.add_argument("--steps", type=int, default=1)
    pr.add_argument("--state-dir", default=None)
    pr.add_argument("--json", action="store_true")

    pm = sub.add_parser("migrate", help="将旧仓验证基座积累的演进门禁、规则、高危域与学习记录按子目录前缀迁移到新仓")
    pm.add_argument("--from", dest="src", required=True, help="源仓库（本地路径 / repo_id / slug / 唯一仓名后缀）")
    pm.add_argument("--to", dest="dst", required=True, help="目标仓库（本地路径 / repo_id / slug / 唯一仓名后缀）")
    pm.add_argument("--prefix", default="", help="目标仓中的子目录前缀（如 apps/studio；整仓改名时留空）")
    pm.add_argument("--dry-run", action="store_true", help="仅预览将迁移的内容，不落盘、不推送")
    pm.add_argument("--state-dir", default=None)
    pm.add_argument("--json", action="store_true")

    psy = sub.add_parser("synthesize", help="用只读核查合成层在最新 origin/main 上消化验证沉淀（自动生效/绑定/归档已覆盖/聚合真缺口）")
    psy.add_argument("--repo", default=".")
    psy.add_argument("--max-items", type=int, default=12)
    psy.add_argument("--batch-size", type=int, default=_SYNTH_DEFAULT_BATCH_SIZE)
    psy.add_argument("--recheck-manual", action="store_true", help="重新核查历史 keep_manual 项是否已在主干被单测覆盖")
    psy.add_argument("--recheck-rejected", action="store_true", help="强制重新核查已沙盒拒绝且无新样本变化的候选")
    psy.add_argument("--backtest-commits", type=int, default=VB.BACKTEST_COMMITS)
    psy.add_argument("--dry-run", action="store_true")
    psy.add_argument("--no-fetch", action="store_true")
    psy.add_argument("--state-dir", default=None)
    psy.add_argument("--json", action="store_true")

    pres = sub.add_parser("resolve", aliases=["dismiss"], help="归档或标注验证沉淀候选（供 Agent 补测完成后销账或手动清理，可回滚）")
    pres.add_argument("--repo", required=True, help="仓库路径 / slug / repo_id / 唯一仓名")
    pres.add_argument("--id", dest="learning_ids", action="append", default=[], help="待处置的 learning_id（可重复传多个）")
    pres.add_argument("--all-gaps", action="store_true", help="一次性处置该仓全部已确认的缺失单测缺口")
    pres.add_argument("--decision", choices=sorted(_RESOLVE_DECISIONS), default="dismiss")
    pres.add_argument("--reason", default="")
    pres.add_argument("--state-dir", default=None)
    pres.add_argument("--json", action="store_true")

    ppr = sub.add_parser("prune", help="退场冗余演进门禁、脏高危域或规则并持久化收窄路径/超时覆盖（可回滚）")
    ppr.add_argument("--repo", required=True, help="仓库路径 / slug / repo_id / 唯一仓名")
    ppr.add_argument("--retire-gate", action="append", default=[], help="要退场的门禁 id（可重复传多个）")
    ppr.add_argument("--retire-domain", action="append", default=[], help="要退场的 high_risk_domains 项（可重复传多个）")
    ppr.add_argument("--retire-rule", action="append", default=[], help="要退场的 rules.yaml 演进规则 id（可重复传多个）")
    ppr.add_argument("--narrow-gate", action="append", default=[], help="收窄门禁路径，格式 gate_id=glob1,glob2（可重复）")
    ppr.add_argument("--set-timeout", action="append", default=[], help="覆盖门禁超时秒数，格式 gate_id=seconds（可重复，1..900）")
    ppr.add_argument("--reason", default="", help="退场或收窄原因")
    ppr.add_argument("--dry-run", action="store_true")
    ppr.add_argument("--state-dir", default=None)
    ppr.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "capture":
            res = capture_learnings(
                a.repo,
                task=a.task,
                source=a.source,
                review_files=a.review_file,
                bad_sha=a.bad_sha,
                good_sha=a.good_sha,
                test_cmd=a.test_cmd,
                pattern=a.pattern,
                rule_id=a.rule_id,
                globs=a.glob,
                message=a.message,
                fix_hint=a.fix_hint,
                scope=a.scope,
                state_root=a.state_dir,
            )
        elif a.cmd == "evolve":
            res = evolve_repository(
                a.repo,
                state_root=a.state_dir,
                backtest_limit=a.backtest_commits,
                fetch_origin=not a.no_fetch,
            )
        elif a.cmd == "status":
            res = (
                summarize_repo_base(a.repo, state_root=a.state_dir)
                if a.repo
                else summarize_all_bases(state_root=a.state_dir)
            )
        elif a.cmd == "migrate":
            res = migrate_base(
                a.src,
                a.dst,
                prefix=a.prefix,
                state_root=a.state_dir,
                dry_run=a.dry_run,
            )
        elif a.cmd == "synthesize":
            res = synthesize_pending_candidates(
                a.repo,
                state_root=a.state_dir,
                max_items=a.max_items,
                batch_size=a.batch_size,
                recheck_manual=a.recheck_manual,
                recheck_rejected=a.recheck_rejected,
                backtest_limit=a.backtest_commits,
                dry_run=a.dry_run,
                fetch_origin=not a.no_fetch,
            )
        elif a.cmd in ("resolve", "dismiss"):
            res = resolve_pending_candidates(
                a.repo,
                a.learning_ids,
                decision=("dismiss" if a.cmd == "dismiss" and a.decision == "dismiss" else a.decision),
                reason=a.reason,
                all_gaps=a.all_gaps,
                state_root=a.state_dir,
            )
        elif a.cmd == "prune":
            narrow_map: dict[str, list[str]] = {}
            for spec in a.narrow_gate:
                if "=" not in spec:
                    raise ValueError(f"--narrow-gate 格式应为 gate_id=glob1,glob2，收到：{spec!r}")
                gid, globs_s = spec.split("=", 1)
                narrow_map[gid.strip()] = [g.strip() for g in globs_s.split(",") if g.strip()]
            timeout_map: dict[str, int] = {}
            for spec in a.set_timeout:
                if "=" not in spec:
                    raise ValueError(f"--set-timeout 格式应为 gate_id=seconds，收到：{spec!r}")
                gid, sec_s = spec.split("=", 1)
                try:
                    sec = int(sec_s.strip())
                except ValueError as exc:
                    raise ValueError(f"--set-timeout 秒数必须为正整数：{spec!r}") from exc
                timeout_map[gid.strip()] = sec
            res = retire_manifest_items(
                a.repo,
                gate_ids=a.retire_gate,
                domains=a.retire_domain,
                narrow_gates=narrow_map,
                timeout_overrides=timeout_map,
                rule_ids=a.retire_rule,
                reason=a.reason,
                state_root=a.state_dir,
                dry_run=a.dry_run,
            )
        else:
            res = VB.rollback_base(a.repo, steps=a.steps, state_root=a.state_dir)
            VB.try_sync_push(state_root=a.state_dir, reason=f"rollback: {Path(a.repo).name}")
    except Exception as exc:  # noqa: BLE001
        print(f"verify-evolve error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
