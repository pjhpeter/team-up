#!/usr/bin/env python3
"""通用验证基座核心库：多技术栈探测、内置反垃圾规则包、单向棘轮、双层合并与四道沙盒校验。"""

from __future__ import annotations

from collections import Counter
from contextlib import suppress
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import yaml

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

from hwf_core.io import (
    append_jsonl,
    atomic_write_json,
    atomic_write_text,
    clone_plain,
    file_lock,
    iso_local,
    load_script,
    norm_relpath,
    read_json_dict,
    read_jsonl,
    sha256_bytes,
    state_dir,
)
from hwf_core.proc import git_main_repo, parse_git_remote

SCHEMA_VERSION = 1
EXIT_OK = 0
EXIT_ENV_ERROR = 1
EXIT_VIOLATION = 2

ALWAYS_BUDGET_S = 90.0
ON_PATHS_BUDGET_S = 180.0
DECLARATIVE_BUDGET_MS = 2000.0
BACKTEST_COMMITS = 30
RETIRE_DAYS = 30
RETIRE_MIN_EVALS = 10
MAX_FALSE_POSITIVES = 2
MAX_DIFF_BYTES = 1_500_000

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "dist", "build", "out", "coverage", "vendor",
    ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".next", ".nuxt", ".turbo", "target", ".hwf", ".tmp", "tmp",
    "graphify-out", "graphify-runs", "docs", "benchmarks", "fixtures", "examples",
})
_LOCKFILES = frozenset({
    "pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lockb", "bun.lock",
    "Cargo.lock", "poetry.lock", "uv.lock", "go.sum", "Gemfile.lock",
})
_TEST_DIRS = frozenset({"tests", "test", "__tests__", "__mocks__", "spec", "specs", "e2e"})
_DOC_EXTS = frozenset({".md", ".mdx", ".txt", ".rst", ".adoc"})
_DOC_NAMES = frozenset({"README", "LICENSE", "CHANGELOG", "NOTICE"})
_HIGH_RISK_TOKENS = frozenset({
    "auth", "billing", "payment", "pay", "order", "ledger", "wallet", "subscribe",
    "migration", "migrations", "schema", "sync", "canvas", "canvas-v2", "engine",
    "state", "lock", "security", "crypto", "verification", "protocol",
})
_CONTRACT_FILES = (".team-up/verify.yaml", "docs/agents/herdr-project.yaml")
_SAFE_CI_CMD_RE = re.compile(
    r"^(?:pnpm|npm|yarn|bun)\s+(?:run\s+)?(?:lint(?::\S+)?|type-?check|check:\S+|guard|test(?::\S+)?|audit:\S+|sync:\S+)"
    r"|^go\s+(?:vet|test|build)\b"
    r"|^golangci-lint\s+run\b"
    r"|^(?:python3?|uv\s+run\s+python3?)\s+-m\s+(?:unittest|pytest|mypy|ruff|py_compile)\b"
    r"|^(?:pytest|ruff\s+check|mypy|flake8)\b"
    r"|^cargo\s+(?:check|clippy|test)\b"
    r"|^(?:\./gradlew|mvn)\s+(?:-q\s+)?(?:check|test|testClasses|test-compile)\b"
    r"|^swift\s+(?:build|test)\b",
    re.I,
)
_DANGEROUS_SHELL_RE = re.compile(
    r"(?:&&|\|\||;|\||`|\$\(|>\s*/|\b(?:rm|curl|wget|ssh|scp|docker|kubectl|deploy|publish|push|apt-get|brew|pip\s+install)\b)"
)
_CI_ONLY_ENV_ERROR_RE = re.compile(
    r"(?:JOB_TOKEN_REQUIRED|(?:CI_JOB_TOKEN|GITLAB_TOKEN|GITHUB_TOKEN)[^\n]{0,40}(?:required|missing|not set))",
    re.I,
)
_ENV_ERROR_RE = re.compile(
    r"(?:command not found|not recognized as an internal|No such file or directory|ENOENT|ENOEXEC|"
    r"Failed to switch pnpm to|Cannot find module|ModuleNotFoundError|Permission denied|executable file not found|"
    r"is not installed|unable to resolve|ECONNREFUSED|Could not resolve host|ETIMEDOUT|EAI_AGAIN|"
    + _CI_ONLY_ENV_ERROR_RE.pattern
    + r")",
    re.I,
)
_HARD_ENV_LAUNCH_RE = re.compile(
    r"(?:command not found|not recognized as an internal|ENOEXEC|Failed to switch pnpm to|"
    r"executable file not found|is not installed|"
    + _CI_ONLY_ENV_ERROR_RE.pattern
    + r")",
    re.I,
)
_TEST_FAILURE_MARKER_RE = re.compile(
    r"(?:AssertionError\b|---\s+FAIL:|^\s*FAIL\s+\S|^\s*❯\s+\S+:\d+|^\s*E\s+assert\b|"
    r"\bFAILED\s*\((?:failures|errors)=|\bExpected\b.*\n\s*\bReceived\b|"
    r"\bTest Files\s+\d+\s+failed\b|\bTests\s+\d+\s+failed\b)",
    re.M,
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")
_FP_NOISE_RE = re.compile(
    r"^(?:\$\s+|>\s+\S+|\[?ELIFECYCLE\]?\b|npm\s+(?:ERR!|warn|notice)\b|"
    r"Command failed with exit code\b|exited with (?:code|status)\b|"
    r"(?:Duration|Time|Elapsed)\s*[:：]|Ran \d+ tests? in\b|[-─━═=*_]{3,}$)",
    re.I,
)
_FP_ABS_REPO_RE = re.compile(r"/(?:Users|home|private/var|tmp)/\S+/(?:worktrees|code)/[^/\s]+/")
_FP_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_FP_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s)\b")
_DIFF_FILE_RE = re.compile(r'^diff --git (?:"a/(?:[^"\\]|\\.)*"|a/\S+)\s+("b/(?:[^"\\]|\\.)*"|b/.+)$')
_HUNK_LINE_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@")
_ISSUE_LINE_RE = re.compile(
    r"^(?P<file>[A-Za-z0-9_./-]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r"(?:(?:[:(](?P<line>\d+)(?:[:,](?P<col>\d+))?\)?[:\s-]+)|(?::\s*|\s+-\s+))"
    r"(?P<msg>.+)$",
    re.M,
)
_VERIFY_IGNORE_RE = re.compile(r"verify-ignore\s*:\s*([A-Za-z0-9_, -]+)")
_RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{2,64}$")


# Built-in deterministic anti-slop rule packs (diff added-lines scoped, tuned for zero false positives).
BUILTIN_RULE_PACKS: dict[str, list[dict[str, Any]]] = {
    "universal": [
        {
            "id": "no_tautology_test_assert",
            "scope": "tests",
            "added_only": True,
            "pattern": (
                r"(?:\bexpect\s*\(\s*(?:true|false|1|0)\s*\)\s*\.\s*toBe\s*\(\s*(?:true|false|1|0)\s*\)"
                r"|\bassertEqual\s*\(\s*(?:True|False|1|0)\s*,\s*(?:True|False|1|0)\s*\)"
                r"|^\s*assert\s+(?:True|1\s*==\s*1)\s*(?:#.*)?$)"
            ),
            "message": "检测到永真/自证测试断言，无法验证真实业务逻辑",
            "fix_hint": "改为断言目标函数/接口/界面的真实输出或状态变化",
            "severity": "error",
            "protected": True,
        },
        {
            "id": "no_untracked_test_skip",
            "scope": "tests",
            "added_only": True,
            "pattern": (
                r"(?:\b(?:it|test|describe)\s*\.\s*skip\s*\("
                r"|\b(?:xit|xtest|xdescribe)\s*\("
                r"|@\s*(?:pytest\.mark\.skip|unittest\.skip)\b"
                r"|\bt\.Skip(?:f)?\s*\()"
            ),
            "ignore_pattern": r"(?:#\d+|TODO\s*\(|FIXME\s*\(|reason\s*=|skipif)",
            "message": "新增跳过测试未注明关联 issue 或原因，可能掩盖回归失败",
            "fix_hint": "修复测试或补充明确原因/关联 issue 编号（如 #123）",
            "severity": "error",
            "protected": True,
        },
        {
            "id": "no_debugger_statement",
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"(?:^\s*debugger\s*;?\s*$|\b(?:breakpoint|pdb\.set_trace)\s*\(\s*\))",
            "message": "生产代码残留调试断点语句（debugger / breakpoint / pdb）",
            "fix_hint": "删除调试断点语句后再提交",
            "severity": "error",
            "protected": True,
        },
        {
            "id": "no_unexplained_suppress",
            "scope": "prod_code",
            "added_only": True,
            "pattern": (
                r"(?://\s*@ts-(?:ignore|nocheck)\s*$"
                r"|//\s*(?:eslint|oxlint)-disable(?:-next-line)?\s*$"
                r"|#\s*noqa\s*$"
                r"|//\s*nolint\s*$)"
            ),
            "message": "新增无理由/无规则编号的静态检查屏蔽注释",
            "fix_hint": "修复底层问题，或注明具体规则 ID 与不可替代原因",
            "severity": "error",
            "protected": False,
        },
        {
            "id": "no_empty_catch_swallow",
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}",
            "ignore_pattern": r"(?://|/\*)",
            "message": "新增空 catch 块静默吞掉异常",
            "fix_hint": "按业务要求上报/记录/降级处理异常，或写明忽略原因注释",
            "severity": "error",
            "protected": False,
        },
        {
            "id": "no_hardcoded_secret_token",
            "scope": "non_test",
            "added_only": True,
            "pattern": (
                r"(?:glpat-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{24,}"
                r"|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}|AKIA[0-9A-Z]{16}"
                r"|xox[baprs]-[A-Za-z0-9-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
            ),
            "message": "疑似硬编码明文密钥、Token 或私钥",
            "fix_hint": "立即移除明文凭据并改为环境变量或密钥托管读取",
            "severity": "error",
            "protected": True,
        },
    ],
    "js_ts": [
        {
            "id": "ts_no_explicit_any_added",
            "globs": ["**/*.ts", "**/*.tsx", "**/*.vue"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"(?::\s*any\b|\bas\s+any\b|<\s*any\s*>)",
            "ignore_pattern": r"(?:allow-any|eslint-disable|@ts-expect-error)",
            "message": "新增显式 any 类型绕过类型检查",
            "fix_hint": "补齐明确接口/联合类型或使用 unknown + 类型收窄",
            "severity": "error",
            "protected": False,
        },
        {
            "id": "vue_no_unsafe_v_html",
            "globs": ["**/*.vue"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"\bv-html\s*=",
            "ignore_pattern": r"(?:sanitize|DOMPurify|purify|escape)",
            "message": "新增未见清洗处理的 v-html 绑定，存在 XSS 风险",
            "fix_hint": "改为纯文本插值，或显式经过 DOMPurify/sanitize 清洗后再绑定",
            "severity": "error",
            "protected": True,
        },
    ],
    "go": [
        {
            "id": "go_no_bare_fmt_print",
            "globs": ["**/*.go"],
            "exclude_globs": ["cmd/**", "**/main.go", "**/*_test.go"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"\bfmt\.Print(?:ln|f)?\s*\(",
            "message": "非入口包中新增裸 fmt.Print* 标准输出调用",
            "fix_hint": "改用项目统一结构化日志组件",
            "severity": "error",
            "protected": False,
        },
        {
            "id": "go_no_panic_in_pkg",
            "globs": ["**/*.go"],
            "exclude_globs": ["cmd/**", "**/main.go", "**/*_test.go"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"\bpanic\s*\(",
            "ignore_pattern": r"(?:func\s+Must|//\s*unreachable)",
            "message": "业务包中新增 panic 调用，可能导致服务进程异常崩溃",
            "fix_hint": "改为返回明确 error 由调用方处理",
            "severity": "error",
            "protected": False,
        },
    ],
    "python": [
        {
            "id": "py_no_bare_except",
            "globs": ["**/*.py"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"^\s*except\s*:\s*(?:#.*)?$",
            "message": "新增裸 except: 会吞掉 KeyboardInterrupt/SystemExit 等系统异常",
            "fix_hint": "明确指定异常类型（如 except Exception: 或更具体异常类）",
            "severity": "error",
            "protected": False,
        },
        {
            "id": "py_no_mutable_default_arg",
            "globs": ["**/*.py"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"^\s*(?:async\s+)?def\s+\w+\([^)]*=\s*(?:\[\s*\]|\{\s*\})\s*[,)]",
            "message": "函数签名使用可变默认参数（[] 或 {}），易引发跨调用状态污染",
            "fix_hint": "改为默认 None 并在函数体内初始化新列表/字典",
            "severity": "error",
            "protected": False,
        },
    ],
    "rust": [
        {
            "id": "rs_no_todo_unimplemented",
            "globs": ["**/*.rs"],
            "scope": "prod_code",
            "added_only": True,
            "pattern": r"\b(?:todo!|unimplemented!)\s*\(",
            "message": "生产代码残留 todo!()/unimplemented!() 占位宏",
            "fix_hint": "补全真实实现或返回显式 Result::Err",
            "severity": "error",
            "protected": False,
        },
    ],
}


def bases_root(state_root: Optional[str | Path] = None) -> Path:
    return state_dir(state_root) / "verify-bases"


def _git(repo: str | Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def canonical_repo_root(repo: str | Path) -> Path:
    """解析任意仓库或 worktree 对应的主仓库根目录，保证全部 worktree 共享同一验证基座。"""
    rp = Path(repo).expanduser().resolve()
    r = _git(rp, "rev-parse", "--git-common-dir", "--show-toplevel")
    if r.returncode != 0:
        return rp
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if len(lines) >= 1:
        common = Path(lines[0])
        if not common.is_absolute():
            common = (rp / common).resolve()
        else:
            common = common.resolve()
        if common.name == ".git":
            return common.parent
    if len(lines) >= 2:
        return Path(lines[1]).resolve()
    return rp


def slug_for_repo_id(repo_id: str) -> str:
    """将规范 repo_id 转为目录安全的验证基座 slug。"""
    return re.sub(r"[^A-Za-z0-9._-]+", "__", str(repo_id or "").strip()).strip("_.") or "repo"


def repo_identity(repo: str | Path) -> dict[str, str]:
    """生成稳定的项目标识与目录 slug（优先使用 origin 规范仓名，无远端时使用主仓路径哈希）。"""
    work_root = Path(repo).expanduser().resolve()
    top = _git(work_root, "rev-parse", "--show-toplevel")
    if top.returncode == 0 and top.stdout.strip():
        work_root = Path(top.stdout.strip()).resolve()
    main_root = canonical_repo_root(work_root)
    rem = _git(main_root, "remote", "get-url", "origin")
    repo_id = ""
    if rem.returncode == 0 and rem.stdout.strip():
        with suppress(ValueError):
            parsed = parse_git_remote(rem.stdout.strip())
            if parsed:
                host, project = parsed
                repo_id = f"{host.lower()}/{project.strip('/')}"
    if not repo_id:
        h = hashlib.sha256(str(main_root).encode("utf-8")).hexdigest()[:8]
        repo_id = f"local/{main_root.name}-{h}"
    slug = slug_for_repo_id(repo_id)
    return {
        "repo_id": repo_id,
        "slug": slug,
        "main_root": str(main_root),
        "work_root": str(work_root),
    }


def base_dir_for(repo: str | Path, *, state_root: Optional[str | Path] = None) -> Path:
    return bases_root(state_root) / repo_identity(repo)["slug"]


def strip_local_manifest_fields(manifest: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """移除不应跨机共享的本机绝对路径字段（如 main_root），保证 manifest.yaml 便携。"""
    if manifest is None:
        return None
    out = clone_plain(dict(manifest))
    out.pop("main_root", None)
    return out


def apply_gate_overrides(gate: Mapping[str, Any], gate_overrides: Mapping[str, Any]) -> dict[str, Any]:
    """将持久化 gate_overrides（paths、timeout_s）回放到单个门禁定义上。"""
    out = dict(gate)
    ov = gate_overrides.get(str(gate.get("id") or "")) if isinstance(gate_overrides, Mapping) else None
    if not isinstance(ov, Mapping):
        return out
    raw_paths = ov.get("paths")
    if isinstance(raw_paths, list) and (clean_paths := [str(p).strip() for p in raw_paths if str(p).strip()]):
        out["paths"] = clean_paths
    raw_timeout = ov.get("timeout_s")
    if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and int(raw_timeout) > 0:
        out["timeout_s"] = int(raw_timeout)
    return out


def has_path_override(gate_id: str, gate_overrides: Mapping[str, Any]) -> bool:
    """判断指定门禁是否在 gate_overrides 中显式配置了非空 paths 限制。"""
    ov = gate_overrides.get(str(gate_id or "")) if isinstance(gate_overrides, Mapping) else None
    if not isinstance(ov, Mapping):
        return False
    raw_paths = ov.get("paths")
    return isinstance(raw_paths, list) and any(str(p).strip() for p in raw_paths)


def reconcile_gate_overrides(
    always: Sequence[Mapping[str, Any]],
    on_paths: Sequence[Mapping[str, Any]],
    gate_overrides: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """回放 gate_overrides，并将显式设置了 paths 覆盖的门禁保持在 on_paths 以免路径限制失效。"""
    next_on_paths: list[dict[str, Any]] = []
    seen_on_paths: set[str] = set()
    for g in on_paths:
        updated = apply_gate_overrides(g, gate_overrides)
        gid = str(updated.get("id") or "")
        next_on_paths.append(updated)
        if gid:
            seen_on_paths.add(gid)
    next_always: list[dict[str, Any]] = []
    for g in always:
        updated = apply_gate_overrides(g, gate_overrides)
        gid = str(updated.get("id") or "")
        if has_path_override(gid, gate_overrides):
            if gid not in seen_on_paths:
                next_on_paths.append(updated)
                if gid:
                    seen_on_paths.add(gid)
        else:
            next_always.append(updated)
    return next_always, next_on_paths


def portable_report_path(path: str | Path, main_root: Optional[str | Path] = None) -> str:
    """将报告路径规整为仓库相对路径，避免共享基座里写入本机用户名或绝对目录。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    if main_root is not None:
        with suppress(OSError, ValueError):
            rel = Path(raw).expanduser().resolve().relative_to(Path(main_root).expanduser().resolve())
            return rel.as_posix()
    norm = raw.replace("\\", "/")
    if "/.hwf/tmp/" in norm:
        return ".hwf/tmp/" + norm.split("/.hwf/tmp/", 1)[1].lstrip("/")
    return norm


def save_local_meta(bdir: Path, *, main_root: str = "") -> None:
    """将本机仓库路径等仅限本机的元信息写入不入库的 local.json。"""
    if not main_root:
        return
    bdir.mkdir(parents=True, exist_ok=True)
    lp = bdir / "local.json"
    cur = read_json_dict(lp) if lp.is_file() else {}
    if cur.get("main_root") == main_root:
        return
    atomic_write_json(lp, {**cur, "main_root": main_root, "updated_at": iso_local()})


def load_local_main_root(bdir: Path, manifest: Optional[Mapping[str, Any]] = None) -> Optional[Path]:
    """优先从本机 local.json 读取主仓路径，兼容旧版 manifest.yaml 中的 main_root。"""
    lp = bdir / "local.json"
    if lp.is_file():
        if mr := str(read_json_dict(lp).get("main_root") or "").strip():
            return Path(mr)
    if isinstance(manifest, Mapping) and (mr := str(manifest.get("main_root") or "").strip()):
        return Path(mr)
    return None


_SYNC_MOD = None


def _sync_module():
    global _SYNC_MOD
    if _SYNC_MOD is None:
        p = Path(__file__).resolve().parent / "verify-sync.py"
        if not p.is_file():
            return None
        _SYNC_MOD = load_script("verify-sync.py", module_name="hwf_verify_sync")
    return _SYNC_MOD


def try_sync_pull(*, state_root: Optional[str | Path] = None, min_interval_s: float = 300.0) -> Optional[dict[str, Any]]:
    """若已初始化内网 GitLab 共享仓，轻量尝试拉新（未配置或断网静默返回，绝不阻塞开发）。"""
    broot = bases_root(state_root)
    if not (broot / ".git").exists():
        return None
    mod = _sync_module()
    if mod is None:
        return None
    try:
        return mod.pull_bases(state_root=state_root, min_interval_s=min_interval_s)
    except Exception:
        return None


def try_sync_push(*, state_root: Optional[str | Path] = None, reason: str = "") -> Optional[dict[str, Any]]:
    """若已初始化内网 GitLab 共享仓，静默提交并推送共享基座变更（失败不阻塞业务流程）。"""
    broot = bases_root(state_root)
    if not (broot / ".git").exists():
        return None
    mod = _sync_module()
    if mod is None:
        return None
    try:
        return mod.push_bases(state_root=state_root, message=reason)
    except Exception:
        return None


def load_yaml(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return clone_plain(default) if default is not None else {}
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        return data if data is not None else (clone_plain(default) if default is not None else {})
    except (OSError, yaml.YAMLError):
        return clone_plain(default) if default is not None else {}


def dump_yaml(path: Path, data: Any) -> None:
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)
    atomic_write_text(path, text)


def _norm_path(p: str) -> str:
    return norm_relpath(p)


def classify_file(path: str) -> tuple[bool, bool, bool]:
    """返回 (is_lockfile, is_test, is_doc)。"""
    norm = _norm_path(path)
    if not norm:
        return False, False, False
    parts = norm.lower().split("/")
    name = parts[-1]
    base = norm.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    stem = name[:dot] if dot > 0 else name
    ext = name[dot:] if dot > 0 else ""
    is_lock = base in _LOCKFILES
    is_test = (
        any(seg in _TEST_DIRS for seg in parts[:-1] if seg)
        or name.startswith("test_")
        or any(tok in name for tok in (".test.", ".spec.", ".vitest.", "_test."))
        or stem.endswith("_test")
    )
    is_doc = base.upper() in _DOC_NAMES or ext in _DOC_EXTS
    return is_lock, is_test, is_doc


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    pat = _norm_path(pattern)
    if not pat:
        return re.compile(r"^$")
    out: list[str] = ["^"]
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "{":
            end = pat.find("}", i + 1)
            if end != -1:
                alts = [re.escape(a) for a in pat[i + 1 : end].split(",")]
                out.append("(?:" + "|".join(alts) + ")")
                i = end + 1
            else:
                out.append(re.escape(c))
                i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("$")
    return re.compile("".join(out))


_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def match_glob(path: str, pattern: str) -> bool:
    norm = _norm_path(path)
    pat = _norm_path(pattern)
    if not pat:
        return False
    rx = _GLOB_CACHE.get(pat)
    if rx is None:
        rx = _glob_to_regex(pat)
        if len(_GLOB_CACHE) > 1024:
            _GLOB_CACHE.clear()
        _GLOB_CACHE[pat] = rx
    if rx.match(norm):
        return True
    if pat.endswith("/") and norm.startswith(pat):
        return True
    return fnmatch.fnmatch(norm, pat)


def match_any_glob(path: str, patterns: Sequence[str]) -> bool:
    return any(match_glob(path, p) for p in patterns if p)


def is_valid_glob(pattern: str) -> bool:
    """校验 glob 语法完整性：拒绝含未配对或空花括号的破损路径片段（如 `runtime}/**`、`src/{a`）。"""
    pat = str(pattern or "").strip()
    if not pat:
        return False
    depth = 0
    for i, ch in enumerate(pat):
        if ch == "{":
            depth += 1
            if i + 1 < len(pat) and pat[i + 1] == "}":
                return False
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _split_top_level_globs(raw: str) -> list[str]:
    """按顶层逗号/顿号/空白拆分路径列表，不切断 `{a,b}` 花括号内部的逗号。"""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in raw or "":
        if ch == "{":
            depth += 1
            buf.append(ch)
        elif ch == "}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif depth == 0 and (ch in ",，、;" or ch.isspace()):
            if tok := "".join(buf).strip().strip("`\"'"):
                items.append(tok)
            buf = []
        else:
            buf.append(ch)
    if tok := "".join(buf).strip().strip("`\"'"):
        items.append(tok)
    return items


def _expand_braces(pattern: str, *, max_items: int = 32) -> list[str]:
    """展开成对 `{a,b}` 花括号为标准 glob 列表，避免 match_glob 不认花括号且防止组合爆炸。"""
    if not is_valid_glob(pattern):
        return []
    if "{" not in pattern:
        return [pattern]
    results = [pattern]
    while any("{" in item for item in results):
        next_results: list[str] = []
        for item in results:
            if "{" not in item:
                next_results.append(item)
                continue
            start = item.find("{")
            depth = 0
            end = -1
            parts: list[str] = []
            part_start = start + 1
            for i in range(start, len(item)):
                ch = item[i]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        parts.append(item[part_start:i])
                        end = i
                        break
                elif ch == "," and depth == 1:
                    parts.append(item[part_start:i])
                    part_start = i + 1
            if end < 0:
                return []
            prefix, suffix = item[:start], item[end + 1 :]
            for alt in parts:
                next_results.append(f"{prefix}{alt.strip()}{suffix}")
                if len(next_results) >= max_items:
                    break
            if len(next_results) >= max_items:
                break
        if len(next_results) >= max_items:
            return [x for x in next_results[:max_items] if is_valid_glob(x)]
        results = next_results
    return results


def split_and_expand_globs(raw: str) -> list[str]:
    """花括号感知拆分并展开路径 glob 列表，自动剔除残缺花括号与非路径噪音。"""
    out: list[str] = []
    for tok in _split_top_level_globs(raw):
        if not ("/" in tok or "*" in tok or "." in tok):
            continue
        for expanded in _expand_braces(tok):
            clean = expanded.strip().strip("`\"'")
            if clean and is_valid_glob(clean) and ("/" in clean or "*" in clean or "." in clean) and clean not in out:
                out.append(clean)
    return out


def _parse_semver_tuple(name: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", name.lstrip("vV"))]
    return tuple(nums) if nums else (0,)


def _resolve_nvm_bin(home: Path, env: Mapping[str, str], target_override: str = "") -> Optional[Path]:
    """解析本机 nvm 指定版本（如 .nvmrc/.node-version）或默认/最新 Node 版本的 bin 目录。"""
    nvm_raw = str(env.get("NVM_DIR") or "").strip()
    nvm_dir = Path(nvm_raw).expanduser() if nvm_raw else (home / ".nvm")
    versions_dir = nvm_dir / "versions/node"
    if not versions_dir.is_dir():
        return None
    installed: list[tuple[tuple[int, ...], Path]] = []
    with suppress(OSError):
        for entry in versions_dir.iterdir():
            if entry.is_dir() and (entry / "bin/node").is_file():
                installed.append((_parse_semver_tuple(entry.name), entry))
    if not installed:
        return None
    installed.sort(key=lambda item: item[0], reverse=True)

    target = str(target_override or "").strip()
    alias_p: Optional[Path] = None
    if target:
        if target.lower() in ("node", "stable"):
            return installed[0][1] / "bin"
        if target[0] not in "vV0123456789":
            if target.lower().startswith("lts/") and (lts_p := nvm_dir / "alias/lts" / target[4:]).is_file():
                alias_p = lts_p
            elif (nxt := nvm_dir / "alias" / target).is_file():
                alias_p = nxt
            else:
                return None
    else:
        alias_p = nvm_dir / "alias/default"

    if alias_p is not None:
        for _ in range(6):
            if not alias_p.is_file():
                break
            raw = alias_p.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw:
                break
            target = raw
            if target.lower() in ("node", "stable"):
                return installed[0][1] / "bin"
            if target[0] in "vV0123456789":
                break
            nxt = nvm_dir / "alias" / target
            if nxt.is_file():
                alias_p = nxt
                continue
            if target.lower().startswith("lts/") and (lts_p := nvm_dir / "alias/lts" / target[4:]).is_file():
                alias_p = lts_p
                continue
            break

    if target and target[0] in "vV0123456789":
        pref = target.lstrip("vV")
        for _, entry in installed:
            ver = entry.name.lstrip("vV")
            if ver == pref or ver.startswith(f"{pref}."):
                return entry / "bin"
    return None if target_override else (installed[0][1] / "bin")


def _read_repo_node_version(roots: Sequence[Path]) -> str:
    """按 .nvmrc / .node-version 顺序读取仓库锁定的 Node 版本号。"""
    for root in roots:
        for fname in (".nvmrc", ".node-version"):
            p = root / fname
            if not p.is_file():
                continue
            with suppress(OSError):
                for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw.strip()
                    if line and not line.startswith("#"):
                        return line
    return ""


def _is_python_src_repo(cwd_p: Path) -> bool:
    """判断仓库根目录 src/ 是否属于 Python 源码布局。"""
    src_dir = cwd_p / "src"
    if not src_dir.is_dir():
        return False
    if any((cwd_p / name).is_file() for name in ("pyproject.toml", "setup.py", "setup.cfg")):
        return True
    if any(p.is_file() for p in cwd_p.glob("requirements*.txt")):
        return True
    # 仅浅层探测 src/*.py 与 src/*/*.py，避免在大型前端仓遍历深层目录。
    return any(p.is_file() for p in src_dir.glob("*.py")) or any(
        p.is_file() for p in src_dir.glob("*/*.py") if p.parent.name != "node_modules"
    )


def build_command_env(
    cwd: str | Path,
    *,
    base_env: Optional[Mapping[str, str]] = None,
    home: Optional[str | Path] = None,
) -> dict[str, str]:
    """构造门禁/定标命令子进程环境：按仓前置 Node 与 Python src/，补齐 .pnpm-cli 与工具链后备目录。"""
    env = dict(os.environ if base_env is None else base_env)
    cur_entries = [p for p in str(env.get("PATH") or "").split(os.pathsep) if p]
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    cwd_p = Path(cwd).expanduser().resolve()

    # 仅当仓库或主仓本地存在独立封装 CLI（如 .pnpm-cli/pnpm）时前置，确保 worktree 也命中仓内锁定版本且不遮蔽 node。
    prefix_entries: list[str] = []
    prefix_seen: set[str] = set()
    main_p = git_main_repo(cwd_p)
    roots = tuple(dict.fromkeys((cwd_p, main_p)))
    for cli_root in roots:
        local_pnpm_dir = cli_root / ".pnpm-cli"
        if local_pnpm_dir.is_dir() and (local_pnpm_dir / "pnpm").is_file():
            lp = str(local_pnpm_dir)
            if lp not in prefix_seen:
                prefix_entries.append(lp)
                prefix_seen.add(lp)

    # 仓库显式声明 .nvmrc/.node-version 且本机 nvm 已安装匹配版本时，前置覆盖 shell 默认旧版 Node。
    if repo_node_ver := _read_repo_node_version(roots):
        if repo_nvm_bin := _resolve_nvm_bin(home_dir, env, target_override=repo_node_ver):
            rn = str(repo_nvm_bin)
            if rn not in prefix_seen:
                prefix_entries.append(rn)
                prefix_seen.add(rn)

    kept_cur: list[str] = []
    seen = set(prefix_seen)
    for entry in cur_entries:
        if entry not in seen:
            kept_cur.append(entry)
            seen.add(entry)

    candidates: list[Optional[Path]] = [
        _resolve_nvm_bin(home_dir, env),
        home_dir / ".volta/bin",
        home_dir / ".local/share/mise/shims",
        home_dir / ".mise/shims",
        home_dir / ".asdf/shims",
        home_dir / ".fnm/aliases/default/bin",
        home_dir / "Library/Application Support/fnm/aliases/default/bin",
        home_dir / ".bun/bin",
        home_dir / ".cargo/bin",
        home_dir / "go/bin",
        Path("/usr/local/go/bin"),
        home_dir / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    suffix_entries: list[str] = []
    for cand in candidates:
        if cand is None or not cand.is_dir():
            continue
        cs = str(cand)
        if cs not in seen:
            suffix_entries.append(cs)
            seen.add(cs)

    env["PATH"] = os.pathsep.join([*prefix_entries, *kept_cur, *suffix_entries])

    if _is_python_src_repo(cwd_p):
        src_str = str(cwd_p / "src")
        old_py = [p for p in str(env.get("PYTHONPATH") or "").split(os.pathsep) if p]
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([src_str, *old_py]))

    return env


def _compute_probe_fingerprint(
    root: Path,
    stacks: Sequence[str],
    packs: Sequence[str],
    always_cands: Sequence[Mapping[str, Any]],
    on_paths_cands: Sequence[Mapping[str, Any]],
) -> str:
    """对实际探测出的技术栈、候选门禁命令与仓库契约文件求语义指纹，避免无关 CI/版本号改动反复触发重校准。"""
    h = hashlib.sha256()
    payload = {
        "stacks": list(stacks),
        "packs": list(packs),
        "always": [[str(g.get("id") or ""), str(g.get("cmd") or "")] for g in always_cands],
        "on_paths": [
            [str(g.get("id") or ""), str(g.get("cmd") or ""), list(g.get("paths") or ())]
            for g in on_paths_cands
        ],
    }
    h.update(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for rel in _CONTRACT_FILES:
        p = root / rel
        if p.is_file():
            h.update(b"\n")
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            with suppress(OSError):
                h.update(p.read_bytes()[:65536])
    return f"sha256:{h.hexdigest()[:16]}"


def compute_stack_fingerprint(repo: Path) -> str:
    """返回仓库验证基座的语义指纹（用于判断是否需要增量刷新）。"""
    return probe_repository(repo)["stack_fingerprint"]


def _detect_node_pm(repo: Path, pkg: Mapping[str, Any]) -> str:
    pm_field = str(pkg.get("packageManager") or "").lower()
    for pm in ("pnpm", "yarn", "bun", "npm"):
        if pm_field.startswith(f"{pm}@"):
            return pm
    if (repo / "pnpm-lock.yaml").is_file() or (repo / "pnpm-workspace.yaml").is_file():
        return "pnpm"
    if (repo / "yarn.lock").is_file():
        return "yarn"
    if (repo / "bun.lockb").is_file() or (repo / "bun.lock").is_file():
        return "bun"
    return "npm"


def _extract_ci_commands(repo: Path) -> list[str]:
    """安全提取 .gitlab-ci.yml / .github/workflows 中的只读静态检查或单测命令。"""
    out: list[str] = []
    seen: set[str] = set()

    def _consider(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        for line in raw.splitlines():
            cmd = line.strip()
            if not cmd or cmd.startswith("#"):
                continue
            if _DANGEROUS_SHELL_RE.search(cmd):
                continue
            if _SAFE_CI_CMD_RE.match(cmd) and cmd not in seen:
                seen.add(cmd)
                out.append(cmd)

    gl = repo / ".gitlab-ci.yml"
    if gl.is_file():
        data = load_yaml(gl, default={})
        if isinstance(data, Mapping):
            for job in data.values():
                if isinstance(job, Mapping):
                    sc = job.get("script")
                    if isinstance(sc, list):
                        for item in sc:
                            _consider(item)
                    else:
                        _consider(sc)
    wf_dir = repo / ".github/workflows"
    if wf_dir.is_dir():
        for wf in sorted(wf_dir.glob("*.y*ml")):
            data = load_yaml(wf, default={})
            jobs = data.get("jobs") if isinstance(data, Mapping) else None
            if isinstance(jobs, Mapping):
                for job in jobs.values():
                    steps = job.get("steps") if isinstance(job, Mapping) else None
                    if isinstance(steps, list):
                        for st in steps:
                            if isinstance(st, Mapping):
                                _consider(st.get("run"))
    return out


_NON_CODE_HIGH_RISK_DIRS = frozenset({
    "assets", "images", "img", "icons", "fonts", "media", "static", "public",
    "locales", "i18n", "openspec", "specs", "rfc", "rfcs", "adr", "adrs", "storybook",
})


def _detect_high_risk_domains(repo: Path, workspace_dirs: Sequence[Path] = ()) -> list[str]:
    """按目录拓扑自动初筛高危核心域（鉴权/账本/迁移/引擎/状态机等），兼容 Monorepo 子包内部结构。"""
    hits: list[str] = []
    seen: set[str] = set()
    limit = 24 if workspace_dirs else 12

    def _covered_by_existing(rel_repo: str) -> bool:
        return any(existing.endswith("/**") and rel_repo.startswith(existing[:-2]) for existing in hits)

    def _walk(base_dir: Path, cur: Path, depth: int) -> None:
        if depth > 3 or len(hits) >= limit:
            return
        entries: list[Path] = []
        with suppress(OSError):
            entries = sorted(cur.iterdir(), key=lambda p: p.name)
        for entry in entries:
            if len(hits) >= limit:
                return
            low = entry.name.lower()
            if not entry.is_dir() or entry.name.startswith(".") or entry.name in _IGNORE_DIRS or low in _NON_CODE_HIGH_RISK_DIRS:
                continue
            rel_repo = entry.relative_to(repo).as_posix()
            rel_base = entry.relative_to(base_dir).as_posix()
            parts_low = [p.lower() for p in entry.relative_to(base_dir).parts]
            is_hit = (
                low in _HIGH_RISK_TOKENS
                or rel_base.lower() in ("electron/main", "src/composables/agent-core")
                or any(tok in low for tok in ("auth", "billing", "payment", "migration", "canvas-v2", "ledger"))
            )
            if is_hit and not any(p in _TEST_DIRS for p in parts_low):
                glob = f"{rel_repo}/**"
                if glob not in seen and not _covered_by_existing(rel_repo):
                    seen.add(glob)
                    hits.append(glob)
                continue
            _walk(base_dir, entry, depth + 1)

    _walk(repo, repo, 1)
    for ws in workspace_dirs:
        if len(hits) >= limit:
            break
        if ws.is_dir():
            _walk(ws, ws, 1)
    return hits[:limit]


_WS_TURBO_RE = re.compile(r"\bturbo\s+(?:run\s+)?([a-zA-Z0-9:_-]+)")
_WS_PNPM_R_RE = re.compile(r"\bpnpm\s+(?:-r|--recursive)\s+(?:run\s+)?([a-zA-Z0-9:_-]+)")
_WS_NPM_WS_RE = re.compile(r"\bnpm\s+run\s+([a-zA-Z0-9:_-]+)\b[^\n]*(?:--workspaces|-ws)\b")
_WS_YARN_WS_RE = re.compile(r"\byarn\s+workspaces\b[^\n]*\brun\s+([a-zA-Z0-9:_-]+)")
_WS_LERNA_RE = re.compile(r"\blerna\s+run\s+([a-zA-Z0-9:_-]+)")
_WS_NX_RE = re.compile(r"\bnx\s+run-many\b[^\n]*(?:-t\s+|--target(?:=|\s+))([a-zA-Z0-9:_-]+)")


def _discover_node_workspaces(root: Path, root_pkg: Mapping[str, Any], *, max_packages: int = 64) -> list[Path]:
    """发现 pnpm-workspace.yaml 或 package.json workspaces 声明的子包目录（排除忽略目录与根自身）。"""
    raw_patterns: list[str] = []
    pnpm_ws = root / "pnpm-workspace.yaml"
    if pnpm_ws.is_file():
        data = load_yaml(pnpm_ws, default={})
        if isinstance(data, Mapping) and isinstance(data.get("packages"), list):
            raw_patterns = [str(p).strip() for p in data["packages"] if isinstance(p, str) and str(p).strip()]
    if not raw_patterns:
        ws_field = root_pkg.get("workspaces")
        if isinstance(ws_field, list):
            raw_patterns = [str(p).strip() for p in ws_field if isinstance(p, str) and str(p).strip()]
        elif isinstance(ws_field, Mapping) and isinstance(ws_field.get("packages"), list):
            raw_patterns = [str(p).strip() for p in ws_field["packages"] if isinstance(p, str) and str(p).strip()]
    if not raw_patterns:
        return []

    includes: list[str] = []
    excludes: list[str] = []
    for pat in raw_patterns:
        neg = pat.startswith("!")
        body = pat[1:].strip() if neg else pat
        while body.startswith("./"):
            body = body[2:]
        body = body.strip("/")
        if not body or body == ".":
            continue
        (excludes if neg else includes).append(body)

    found: dict[str, Path] = {}
    for inc in includes:
        with suppress(OSError, ValueError):
            for cand in root.glob(inc):
                if not cand.is_dir():
                    continue
                resolved = cand.resolve()
                if resolved == root or not (resolved / "package.json").is_file():
                    continue
                with suppress(ValueError):
                    rel = resolved.relative_to(root)
                    if any(part.startswith(".") or part in _IGNORE_DIRS for part in rel.parts):
                        continue
                    rel_posix = rel.as_posix()
                    if any(match_glob(rel_posix, ex) for ex in excludes):
                        continue
                    found[rel_posix] = resolved
    return [found[k] for k in sorted(found)][:max_packages]


def _root_workspace_covered_scripts(root_scripts: Mapping[str, Any]) -> set[str]:
    """识别根 package.json 已通过 turbo/pnpm -r/workspaces 等全仓代理执行的子包脚本名，避免重复探测。"""
    covered: set[str] = set()
    for val in root_scripts.values():
        cmd = str(val or "").strip()
        if not cmd:
            continue
        for rx in (_WS_TURBO_RE, _WS_PNPM_R_RE, _WS_NPM_WS_RE, _WS_YARN_WS_RE, _WS_LERNA_RE, _WS_NX_RE):
            for m in rx.finditer(cmd):
                covered.add(m.group(1))
    root_test = str(root_scripts.get("test") or "").strip().lower()
    if (
        root_test
        and "no test specified" not in root_test
        and "--watch" not in root_test
        and any(tok in root_test for tok in ("vitest", "jest", "turbo", "-r ", "--recursive", "workspaces"))
    ):
        covered.add("test")
    return covered


_GUARD_TEST_FILE_RE = re.compile(r"(?:^test_|[._-](?:test|spec)\.[a-z0-9]+$)", re.I)


def _is_guard_test_file(path: Path) -> bool:
    """过滤 scripts/guard/ 下的单元测试文件，避免裸 node/python 直接执行测试框架脚本造成假棘轮。"""
    return bool(_GUARD_TEST_FILE_RE.search(path.name))


def _node_run_prefix(pm: str, pkg_rel: str = "") -> str:
    if not pkg_rel:
        return f"{pm} run"
    q = shlex.quote(pkg_rel)
    if pm == "pnpm":
        return f"pnpm --dir {q} run"
    if pm == "npm":
        return f"npm --prefix {q} run"
    return f"{pm} --cwd {q} run"


def _node_exec_prefix(pm: str, pkg_rel: str = "") -> str:
    if not pkg_rel:
        if pm == "pnpm":
            return "pnpm exec"
        if pm == "npm":
            return "npx --no-install"
        return pm
    q = shlex.quote(pkg_rel)
    if pm == "pnpm":
        return f"pnpm --dir {q} exec"
    if pm == "npm":
        return f"npm --prefix {q} exec --"
    return f"{pm} --cwd {q}"


def _scope_paths_for_pkg(paths: Sequence[str], pkg_rel: str) -> list[str]:
    if not pkg_rel:
        return list(paths)
    if not paths:
        return [f"{pkg_rel}/**"]
    scoped: list[str] = []
    for p in paths:
        clean = p.replace("\\", "/")
        while clean.startswith("./"):
            clean = clean[2:]
        clean = clean.lstrip("/")
        if not clean or clean in ("*", "**", "**/*"):
            scoped.append(f"{pkg_rel}/**")
        elif clean == pkg_rel or clean.startswith(f"{pkg_rel}/"):
            scoped.append(clean)
        else:
            scoped.append(f"{pkg_rel}/{clean}")
    return list(dict.fromkeys(scoped))


def _probe_node_package(
    pkg_dir: Path,
    pkg: Mapping[str, Any],
    *,
    pm: str,
    pkg_rel: str,
    stacks: list[str],
    packs: list[str],
    always_cands: list[dict[str, Any]],
    on_paths_cands: list[dict[str, Any]],
    add_gate: Callable[..., None],
    root_covered: Sequence[str] = (),
) -> str:
    """探测单个 Node 包（根包或 Monorepo 子包）的技术栈与门禁，返回脚本正文用于后续守卫去重。"""
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), Mapping) else {}
    script_bodies = "\n".join(str(v) for v in scripts.values())
    deps = {
        **(pkg.get("dependencies") if isinstance(pkg.get("dependencies"), Mapping) else {}),
        **(pkg.get("devDependencies") if isinstance(pkg.get("devDependencies"), Mapping) else {}),
    }
    stacks.append("node")
    if (pkg_dir / "tsconfig.json").is_file() or "typescript" in deps:
        stacks.append("typescript")
    if "vue" in deps or "nuxt" in deps:
        stacks.append("vue")
    if "react" in deps:
        stacks.append("react")
    if "js_ts" not in packs:
        packs.append("js_ts")

    covered_set = set(root_covered) if pkg_rel else set()
    run_pfx = _node_run_prefix(pm, pkg_rel)
    if pkg_rel:
        pkg_slug = re.sub(r"[^a-z0-9]+", "-", pkg_rel.lower()).strip("-")[:36] or "pkg"
        id_pfx = f"pkg-{pkg_slug}"
        primary_bucket = on_paths_cands
        primary_paths = [f"{pkg_rel}/**"]
    else:
        id_pfx = "node"
        primary_bucket = always_cands
        primary_paths = None

    # 1. Lint（每包最多选一个非改写主 lint，若已被根全仓代理则跳过）
    for name, suffix, hint in (
        ("lint:oxlint", "oxlint", "按 oxlint 报错修正代码问题"),
        ("biome:check", "biome", "按 biome 检查结果修正"),
        ("lint:check", "lint-check", "按 lint 报错逐行修正"),
        ("lint", "lint", "按 lint 报错修正代码问题"),
    ):
        if name in scripts:
            if name not in covered_set:
                add_gate(primary_bucket, f"{id_pfx}-{suffix}", f"{run_pfx} {name}", paths=primary_paths, fix_hint=hint)
            break

    # 2. Repo guard
    for name, suffix, hint in (
        ("check:guard", "repo-guard", "按仓内守卫说明修正，禁止放宽基线"),
        ("guard", "guard", "按仓内守卫说明修正"),
    ):
        if name in scripts:
            if name not in covered_set:
                add_gate(primary_bucket, f"{id_pfx}-{suffix}", f"{run_pfx} {name}", paths=primary_paths, fix_hint=hint)
            break

    # 3. Typecheck（若根代理 typecheck 但子包独立定义 type-check，两者名称不同不会被误跳过）
    has_typecheck_script = False
    for name, suffix, hint in (
        ("type-check", "type-check", "补齐明确类型定义，消除类型错误"),
        ("typecheck", "typecheck", "补齐明确类型定义，消除类型错误"),
        ("check:types", "check-types", "补齐明确类型定义，消除类型错误"),
    ):
        if name in scripts:
            has_typecheck_script = True
            if name not in covered_set:
                add_gate(primary_bucket, f"{id_pfx}-{suffix}", f"{run_pfx} {name}", paths=primary_paths, fix_hint=hint)
            break
    if not has_typecheck_script and "typecheck" not in covered_set and "type-check" not in covered_set:
        # 常见 Vite+TS 模板把 tsc 写在 build 脚本里（如 `tsc -b && vite build`），无独立 typecheck 脚本时自动补全无产物类型检查
        build_sc = str(scripts.get("build") or "")
        exec_pfx = _node_exec_prefix(pm, pkg_rel)
        if re.search(r"\bvue-tsc\b", build_sc):
            add_gate(primary_bucket, f"{id_pfx}-typecheck", f"{exec_pfx} vue-tsc --noEmit", paths=primary_paths, fix_hint="补齐明确类型定义，消除类型错误")
        elif re.search(r"\btsc\b", build_sc):
            if (pkg_dir / "tsconfig.app.json").is_file():
                add_gate(primary_bucket, f"{id_pfx}-typecheck", f"{exec_pfx} tsc --noEmit -p tsconfig.app.json", paths=primary_paths, fix_hint="补齐明确类型定义，消除类型错误")
            elif (pkg_dir / "tsconfig.json").is_file():
                add_gate(primary_bucket, f"{id_pfx}-typecheck", f"{exec_pfx} tsc --noEmit", paths=primary_paths, fix_hint="补齐明确类型定义，消除类型错误")

    # 4. Path-scoped design / contract / i18n checks
    if "audit:design-ai" in scripts and "audit:design-ai" not in covered_set:
        add_gate(
            on_paths_cands,
            f"{id_pfx}-design-audit",
            f"{run_pfx} audit:design-ai --base {{base}}",
            paths=_scope_paths_for_pkg(["**/*.vue", "**/*.css", "**/*.scss", "**/*.less", "**/*.tsx", "**/*.jsx"], pkg_rel),
            fix_hint="按项目设计规范修正样式/组件用法",
            timeout_s=120,
        )
    if "sync:design-tokens" in scripts and "sync:design-tokens" not in covered_set:
        add_gate(
            on_paths_cands,
            f"{id_pfx}-design-tokens",
            f"{run_pfx} sync:design-tokens --check",
            paths=_scope_paths_for_pkg(["**/*.vue", "**/*.css", "**/*.scss", "**/*.tsx", "**/tokens/**"], pkg_rel),
            fix_hint=f"运行 {run_pfx} sync:design-tokens 同步设计令牌",
            timeout_s=90,
        )
    if "check:mutation-contract" in scripts and "check:mutation-contract" not in covered_set:
        add_gate(
            on_paths_cands,
            f"{id_pfx}-mutation-contract",
            f"{run_pfx} check:mutation-contract",
            paths=_scope_paths_for_pkg(["src/canvas*/**", "src/core/**", "src/store*/**"], pkg_rel),
            fix_hint="检查状态变更契约违规项并修复内核逻辑",
            timeout_s=120,
        )
    for name, suffix in (("i18n:check", "i18n-check"), ("check:i18n", "i18n-check")):
        if name in scripts:
            if name not in covered_set:
                add_gate(
                    on_paths_cands,
                    f"{id_pfx}-{suffix}",
                    f"{run_pfx} {name}",
                    paths=_scope_paths_for_pkg(["**/*.vue", "**/*.tsx", "**/*.ts", "**/locales/**", "**/i18n/**"], pkg_rel),
                    fix_hint="按国际化文案检查报错补齐或修正多语言键值",
                    timeout_s=90,
                )
            break

    # 5. Invariants / property tests
    for name, suffix in (("test:invariants", "invariants"), ("test:pbt", "pbt"), ("test:property", "property")):
        if name in scripts and name not in covered_set:
            add_gate(
                on_paths_cands,
                f"{id_pfx}-{suffix}",
                f"{run_pfx} {name}",
                paths=_scope_paths_for_pkg(["src/**", "tests/**", "electron/**"], pkg_rel),
                fix_hint="违反核心不变量/属性测试，请定位失败反例并修复",
                timeout_s=180,
            )

    # 6. Unit tests
    for name, suffix in (("test:unit", "test-unit"), ("test:vitest", "test-vitest"), ("test", "test")):
        if name in scripts:
            sc_val = str(scripts.get(name) or "")
            if name not in covered_set and "no test specified" not in sc_val.lower() and "--watch" not in sc_val.lower():
                add_gate(
                    on_paths_cands,
                    f"{id_pfx}-{suffix}",
                    f"{run_pfx} {name}",
                    paths=_scope_paths_for_pkg(["src/**", "lib/**", "apps/**", "packages/**", "scripts/**", "tests/**"], pkg_rel),
                    fix_hint="修复失败的单元测试",
                    timeout_s=180,
                )
            break

    # 7. Subpackage-local scripts/guard/check* (root guard dir is scanned separately below)
    if pkg_rel:
        guard_dir = pkg_dir / "scripts/guard"
        if guard_dir.is_dir():
            for sc in sorted(guard_dir.iterdir()):
                if not sc.is_file() or not sc.name.startswith("check") or _is_guard_test_file(sc):
                    continue
                rel_in_pkg = sc.relative_to(pkg_dir).as_posix()
                if rel_in_pkg in script_bodies:
                    continue
                runner = ""
                if sc.suffix == ".sh":
                    runner = f"bash {rel_in_pkg}"
                elif sc.suffix == ".py":
                    runner = f"python3 {rel_in_pkg}"
                elif sc.suffix in (".mjs", ".js"):
                    runner = f"node {rel_in_pkg}"
                if runner:
                    stem_slug = re.sub(r"[^a-z0-9]+", "-", sc.stem.lower()).strip("-")
                    add_gate(
                        on_paths_cands,
                        f"{id_pfx}-guard-{stem_slug}",
                        f"cd {shlex.quote(pkg_rel)} && {runner}",
                        paths=[f"{pkg_rel}/**"],
                        fix_hint=f"修复子包守卫 {pkg_rel}/{rel_in_pkg} 报出的问题",
                    )

    return script_bodies


def _has_any_files(repo: Path, suffix: str, *, max_depth: int = 3, name_prefix: str = "") -> bool:
    for root, dirs, files in os.walk(repo):
        rel = Path(root).relative_to(repo)
        depth = 0 if rel == Path(".") else len(rel.parts)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _IGNORE_DIRS] if depth < max_depth else []
        if any(f.endswith(suffix) and (not name_prefix or f.startswith(name_prefix)) for f in files):
            return True
    return False


def probe_repository(repo: str | Path) -> dict[str, Any]:
    """纯确定性扫描目标仓库：返回技术栈画像、候选门禁命令、内置规则包与高危核心域。"""
    root = Path(repo).expanduser().resolve()
    ident = repo_identity(root)
    stacks: list[str] = []
    packs: list[str] = ["universal"]
    always_cands: list[dict[str, Any]] = []
    on_paths_cands: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()

    def _add_gate(bucket: list[dict[str, Any]], gid: str, cmd: str, *, paths: Optional[list[str]] = None,
                  fix_hint: str = "", source: str = "auto-probe", timeout_s: int = 90) -> None:
        norm = " ".join(cmd.split())
        if not norm or norm in seen_cmds:
            return
        seen_cmds.add(norm)
        item: dict[str, Any] = {
            "id": gid,
            "cmd": norm,
            "timeout_s": timeout_s,
            "source": source,
        }
        if paths:
            item["paths"] = paths
        if fix_hint:
            item["fix_hint"] = fix_hint
        bucket.append(item)

    # 1. Node / TypeScript / Vue / React（支持根包与 Monorepo workspace 子包自动探测）
    pkg_script_bodies = ""
    workspace_dirs: list[Path] = []
    pkg_path = root / "package.json"
    if pkg_path.is_file():
        pkg = read_json_dict(pkg_path, strict=False)
        root_scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), Mapping) else {}
        pm = _detect_node_pm(root, pkg)
        pkg_script_bodies = _probe_node_package(
            root,
            pkg,
            pm=pm,
            pkg_rel="",
            stacks=stacks,
            packs=packs,
            always_cands=always_cands,
            on_paths_cands=on_paths_cands,
            add_gate=_add_gate,
        )
        workspace_dirs = _discover_node_workspaces(root, pkg)
        if workspace_dirs:
            root_covered = _root_workspace_covered_scripts(root_scripts)
            for ws_dir in workspace_dirs:
                ws_pkg = read_json_dict(ws_dir / "package.json", strict=False)
                ws_rel = ws_dir.relative_to(root).as_posix()
                _probe_node_package(
                    ws_dir,
                    ws_pkg,
                    pm=pm,
                    pkg_rel=ws_rel,
                    stacks=stacks,
                    packs=packs,
                    always_cands=always_cands,
                    on_paths_cands=on_paths_cands,
                    add_gate=_add_gate,
                    root_covered=root_covered,
                )

    # 2. Go
    if (root / "go.mod").is_file():
        stacks.append("go")
        packs.append("go")
        _add_gate(always_cands, "go-vet", "go vet ./...", fix_hint="修复 go vet 静态告警")
        _add_gate(always_cands, "go-build", "go build ./...", fix_hint="修复 Go 编译错误")
        if ((root / ".golangci.yml").is_file() or (root / ".golangci.yaml").is_file()) and shutil.which("golangci-lint"):
            _add_gate(always_cands, "go-golangci-lint", "golangci-lint run", fix_hint="修复 golangci-lint 检查项", timeout_s=120)
        _add_gate(
            on_paths_cands,
            "go-test-changed",
            "go test -count=1 {changed_go_pkgs}",
            paths=["**/*.go"],
            fix_hint="修复受影响 Go 包的失败单测",
            timeout_s=180,
        )
        if _has_any_files(root, "wire.go", max_depth=4):
            wire_guard = next(
                (p for p in (root / "scripts/guard/check-wire-clean.sh", root / "scripts/check-wire.sh") if p.is_file()),
                None,
            )
            if wire_guard:
                rel = wire_guard.relative_to(root).as_posix()
                _add_gate(
                    on_paths_cands,
                    "go-wire-guard",
                    f"bash {rel}",
                    paths=["cmd/**", "**/wire.go"],
                    fix_hint="重新生成 wire_gen.go 并提交",
                )

    # 3. Python
    is_python = (
        (root / "pyproject.toml").is_file()
        or (root / "setup.py").is_file()
        or (root / "requirements.txt").is_file()
        or _has_any_files(root, ".py", max_depth=2)
    )
    if is_python:
        stacks.append("python")
        packs.append("python")
        _add_gate(
            on_paths_cands,
            "py-syntax-compile",
            "python3 -m py_compile {changed_py_files}",
            paths=["**/*.py"],
            fix_hint="修复 Python 语法错误",
            timeout_s=60,
        )
        pyproject_text = (root / "pyproject.toml").read_text(encoding="utf-8", errors="ignore") if (root / "pyproject.toml").is_file() else ""
        if shutil.which("ruff") and ((root / "ruff.toml").is_file() or "[tool.ruff]" in pyproject_text):
            _add_gate(always_cands, "py-ruff", "ruff check .", fix_hint="按 ruff 报错修正代码")
        if shutil.which("mypy") and ((root / "mypy.ini").is_file() or "[tool.mypy]" in pyproject_text):
            _add_gate(always_cands, "py-mypy", "mypy .", fix_hint="补齐类型注解并修复 mypy 报错", timeout_s=120)
        if (root / "scripts/role_config.py").is_file() and (root / "roles.yaml").is_file():
            _add_gate(
                on_paths_cands,
                "py-role-config-check",
                "python3 scripts/role_config.py check",
                paths=["roles.yaml", "herdr/**", "scripts/role_config.py"],
                fix_hint="运行 python3 scripts/role_config.py sync 同步配置",
            )
        if (root / "verification/run_all.py").is_file():
            _add_gate(
                on_paths_cands,
                "py-formal-verification",
                "python3 verification/run_all.py",
                paths=["scripts/**", "verification/**"],
                fix_hint="修复违反形式化不变量模型的逻辑",
                timeout_s=180,
            )
        if (root / "tests").is_dir() and _has_any_files(root / "tests", ".py", max_depth=3, name_prefix="test_"):
            if shutil.which("pytest") and ("[tool.pytest" in pyproject_text or (root / "pytest.ini").is_file()):
                _add_gate(
                    on_paths_cands,
                    "py-pytest",
                    "pytest -q",
                    paths=["**/*.py"],
                    fix_hint="修复失败的 pytest 单元测试",
                    timeout_s=180,
                )
            else:
                _add_gate(
                    on_paths_cands,
                    "py-unittest",
                    "python3 -m unittest discover -s tests -p 'test_*.py'",
                    paths=["**/*.py"],
                    fix_hint="修复失败的 unittest 单元测试",
                    timeout_s=180,
                )

    # 4. Rust / Java / Swift
    if (root / "Cargo.toml").is_file():
        stacks.append("rust")
        packs.append("rust")
        _add_gate(always_cands, "rust-check", "cargo check --all-targets", fix_hint="修复 Rust 编译错误", timeout_s=120)
        _add_gate(on_paths_cands, "rust-test", "cargo test", paths=["**/*.rs", "Cargo.toml"], fix_hint="修复失败 Rust 测试", timeout_s=180)
    if (root / "gradlew").is_file():
        stacks.append("java")
        _add_gate(always_cands, "gradle-compile", "./gradlew testClasses", fix_hint="修复 Gradle 编译错误", timeout_s=180)
    elif (root / "pom.xml").is_file():
        stacks.append("java")
        _add_gate(always_cands, "maven-compile", "mvn -q test-compile", fix_hint="修复 Maven 编译错误", timeout_s=180)
    if (root / "Package.swift").is_file():
        stacks.append("swift")
        _add_gate(always_cands, "swift-build", "swift build", fix_hint="修复 Swift 编译错误", timeout_s=180)
        _add_gate(on_paths_cands, "swift-test", "swift test", paths=["**/*.swift", "Package.swift"], fix_hint="修复 Swift 测试", timeout_s=180)

    # 5. Custom guard scripts under scripts/guard/ (skip if already wrapped by package.json)
    guard_dir = root / "scripts/guard"
    if guard_dir.is_dir():
        for sc in sorted(guard_dir.iterdir()):
            if not sc.is_file() or not sc.name.startswith("check") or _is_guard_test_file(sc):
                continue
            rel = sc.relative_to(root).as_posix()
            if rel in pkg_script_bodies:
                continue
            cmd = ""
            if sc.suffix == ".sh":
                cmd = f"bash {rel}"
            elif sc.suffix == ".py":
                cmd = f"python3 {rel}"
            elif sc.suffix in (".mjs", ".js"):
                cmd = f"node {rel}"
            if cmd:
                gid = "guard-" + re.sub(r"[^a-z0-9]+", "-", sc.stem.lower()).strip("-")
                _add_gate(always_cands, gid, cmd, fix_hint=f"修复仓内守卫 {rel} 报出的问题")

    # 5b. Universal JSON syntax check for repos with JSON configs/tokens (zero external deps)
    if _has_any_files(root, ".json", max_depth=2):
        _add_gate(
            on_paths_cands,
            "json-syntax-check",
            "python3 -c \"import json,sys; [json.load(open(f, encoding='utf-8')) for f in sys.argv[1:]]\" {changed_json_files}",
            paths=["**/*.json"],
            fix_hint="修复改动的 JSON 文件语法错误",
            timeout_s=30,
        )

    # 6. Safe CI command harvesting (fills gaps not yet covered)
    for idx, ci_cmd in enumerate(_extract_ci_commands(root), 1):
        low = ci_cmd.lower()
        if any(k in low for k in ("test", "pytest", "unittest")):
            _add_gate(on_paths_cands, f"ci-test-{idx}", ci_cmd, paths=["**/*"], source="ci-probe", timeout_s=180)
        else:
            _add_gate(always_cands, f"ci-check-{idx}", ci_cmd, source="ci-probe", timeout_s=90)

    detected_stacks = list(dict.fromkeys(stacks)) or ["generic"]
    dedup_packs = list(dict.fromkeys(packs))
    return {
        "repo_id": ident["repo_id"],
        "slug": ident["slug"],
        "main_root": ident["main_root"],
        "stack_fingerprint": _compute_probe_fingerprint(root, detected_stacks, dedup_packs, always_cands, on_paths_cands),
        "detected_stacks": detected_stacks,
        "packs": dedup_packs,
        "always_candidates": always_cands,
        "on_paths_candidates": on_paths_cands,
        "high_risk_domains": _detect_high_risk_domains(root, workspace_dirs),
    }


def extract_issue_fingerprints(output: str, *, returncode: int = 0) -> Counter[str]:
    """从 linter/编译器/自定义守卫输出中提取稳定问题指纹（忽略行号漂移，用于单向棘轮对比）。"""
    counts: Counter[str] = Counter()
    cleaned_lines: list[str] = []
    for raw in _ANSI_RE.sub("", output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        cleaned_lines.append(line)
        m = _ISSUE_LINE_RE.match(line)
        if m:
            fp = _norm_path(m.group("file"))
            msg = re.sub(r"\bline\s+\d+\b", "line <N>", m.group("msg").strip(), flags=re.I)
            msg = re.sub(r"\s+", " ", msg)[:180]
            counts[f"{fp} | {msg}"] += 1
        elif any(tok in line.lower() for tok in ("error:", "error[", "✖", "fail:", "failed:", "violation")):
            norm = re.sub(r"\b\d+:\d+\b", "<L:C>", line)
            norm = re.sub(r"\s+", " ", norm)[:180]
            counts[norm] += 1
    if counts or returncode == 0:
        return counts
    # 非标准格式/中文报错脚本未命中结构化正则时，退化为对去噪后的稳定输出行建指纹，避免棘轮空基线死循环。
    for line in cleaned_lines:
        if _FP_NOISE_RE.match(line):
            continue
        norm = _FP_ABS_REPO_RE.sub("<REPO>/", line)
        norm = _FP_ISO_TS_RE.sub("<TS>", norm)
        norm = _FP_DURATION_RE.sub("<T>", norm)
        norm = re.sub(r"\b\d+:\d+\b", "<L:C>", norm)
        norm = re.sub(r"\bline\s+\d+\b", "line <N>", norm, flags=re.I)
        norm = re.sub(r"\s+", " ", norm).strip()[:180]
        if norm:
            counts[f"line | {norm}"] += 1
            if len(counts) >= 50:
                break
    if not counts:
        counts[f"exit | code={returncode}"] = 1
    return counts


def is_ci_only_environment_error(returncode: int, output: str) -> bool:
    """识别依赖 CI 专用凭据（如 CI_JOB_TOKEN / JOB_TOKEN_REQUIRED）导致的确定性本机不可运行错误。"""
    if returncode != 0 and _CI_ONLY_ENV_ERROR_RE.search(output or ""):
        if _ISSUE_LINE_RE.search(output or ""):
            return False
        return True
    return False


def is_env_error_baseline(record: Mapping[str, Any]) -> bool:
    """识别被工具/环境错误（如 ENOEXEC、缺 CI Token）污染的伪棘轮基线。"""
    if not isinstance(record, Mapping) or record.get("mode") != "ratchet":
        return False
    if int(record.get("baseline_exit_code") or 0) == 0 or record.get("tightened_at"):
        return False
    fps = record.get("fingerprints")
    if not isinstance(fps, Mapping) or not fps:
        return False
    lines = [str(k) for k in fps.keys() if str(k).strip()]
    if not lines:
        return False
    return is_environment_error(1, "\n".join(lines))


def has_broken_ratchet_baseline(baselines: Mapping[str, Any]) -> bool:
    """识别历史空指纹或被环境错误污染的棘轮基线，供 repo-gate 自动自愈刷新。"""
    cmds = baselines.get("commands") if isinstance(baselines, Mapping) else None
    if not isinstance(cmds, Mapping):
        return False
    for rec in cmds.values():
        if not isinstance(rec, Mapping) or rec.get("mode") != "ratchet":
            continue
        if int(rec.get("baseline_exit_code") or 0) == 0 or rec.get("tightened_at"):
            continue
        fps = rec.get("fingerprints")
        if int(rec.get("issue_count") or 0) <= 0 and not (isinstance(fps, Mapping) and fps):
            return True
        if is_env_error_baseline(rec):
            return True
    return False


def is_environment_error(returncode: int, output: str) -> bool:
    """严格区分工具/环境故障与真实代码/单测违规，防止单测日志模拟 ENOENT/command not found 等错误触发误判。"""
    if returncode in (126, 127):
        return True
    text = output or ""
    if returncode != 0 and _ENV_ERROR_RE.search(text):
        # 明确源码编译错或单测运行器已执行并产出真实断言失败时，直接按代码违规处理。
        if _ISSUE_LINE_RE.search(text) or _TEST_FAILURE_MARKER_RE.search(text):
            return False
        return True
    return False


def parse_unified_added_lines(diff_text: str) -> list[dict[str, Any]]:
    """解析 git unified diff 中全部新增代码行（含精准目标文件路径与新行号）。"""
    rows: list[dict[str, Any]] = []
    cur_file = ""
    cur_line = 0
    for raw in (diff_text or "").replace("\r\n", "\n").splitlines():
        if raw.startswith("diff --git "):
            m = _DIFF_FILE_RE.match(raw)
            if m:
                t = m.group(1).strip().strip('"')
                cur_file = _norm_path(t[2:] if t.startswith("b/") else t)
            elif (pos := raw.find(" b/")) >= 0:
                cur_file = _norm_path(raw[pos + 3 :].strip())
            else:
                cur_file = ""
            cur_line = 0
            continue
        if raw.startswith("@@ "):
            hm = _HUNK_LINE_RE.match(raw)
            cur_line = int(hm.group(1)) if hm else 0
            continue
        if not cur_file or raw.startswith(("+++ ", "--- ", "index ", "new file ", "deleted file ", "old mode ", "new mode ")):
            continue
        if raw.startswith("+"):
            rows.append({"file": cur_file, "line": cur_line, "text": raw[1:]})
            if cur_line > 0:
                cur_line += 1
        elif raw.startswith(" "):
            if cur_line > 0:
                cur_line += 1
    return rows


def collect_diff_text(repo: str | Path, base: str, head: str = "HEAD") -> str:
    r = _git(repo, "-c", "core.quotePath=false", "diff", "--unified=0", f"{base}...{head}", timeout=60)
    if r.returncode != 0:
        r2 = _git(repo, "-c", "core.quotePath=false", "diff", "--unified=0", f"{base}..{head}", timeout=60)
        if r2.returncode != 0:
            raise RuntimeError((r.stderr or r2.stderr or "git diff failed").strip())
        out = r2.stdout
    else:
        out = r.stdout
    return out[:MAX_DIFF_BYTES]


def collect_changed_files(repo: str | Path, base: str, head: str = "HEAD") -> list[str]:
    r = _git(repo, "-c", "core.quotePath=false", "diff", "--name-only", f"{base}...{head}", timeout=30)
    if r.returncode != 0:
        r = _git(repo, "-c", "core.quotePath=false", "diff", "--name-only", f"{base}..{head}", timeout=30)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "git diff --name-only failed").strip())
    return [_norm_path(ln.strip()) for ln in r.stdout.splitlines() if ln.strip()]


def _scope_matches(path: str, scope: str) -> bool:
    is_lock, is_test, is_doc = classify_file(path)
    if is_lock:
        return False
    if scope == "tests":
        return is_test
    if scope == "non_test":
        return not is_test
    if scope == "prod_code":
        return not is_test and not is_doc
    return True


def evaluate_declarative_rules(
    diff_text: str,
    rules: Sequence[Mapping[str, Any]],
    *,
    overrides: Optional[set[str]] = None,
) -> dict[str, Any]:
    """在冻结 diff 上执行声明式反垃圾规则，返回全部违规明细与耗时。"""
    t0 = time.perf_counter()
    added = parse_unified_added_lines(diff_text)
    violations: list[dict[str, Any]] = []
    hits_by_rule: Counter[str] = Counter()
    ov = overrides or set()

    compiled: list[tuple[Mapping[str, Any], re.Pattern[str], Optional[re.Pattern[str]]]] = []
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        if str(rule.get("status") or "enforced") not in ("enforced", "active"):
            continue
        rid = str(rule.get("id") or "").strip()
        pat = str(rule.get("pattern") or "")
        if not rid or not pat or rid in ov:
            continue
        try:
            rx = re.compile(pat)
            ig = re.compile(str(rule["ignore_pattern"])) if rule.get("ignore_pattern") else None
        except re.error:
            continue
        compiled.append((rule, rx, ig))

    for row in added:
        fp, lno, text = row["file"], row["line"], row["text"]
        if not text.strip():
            continue
        ign_match = _VERIFY_IGNORE_RE.search(text)
        ignored_ids = {t.strip() for t in ign_match.group(1).split(",")} if ign_match else set()
        for rule, rx, ig in compiled:
            rid = str(rule["id"])
            if rid in ignored_ids or "all" in ignored_ids:
                continue
            scope = str(rule.get("scope") or "all")
            if not _scope_matches(fp, scope):
                continue
            globs = rule.get("globs") or ()
            if globs and not match_any_glob(fp, globs):
                continue
            ex_globs = rule.get("exclude_globs") or ()
            if ex_globs and match_any_glob(fp, ex_globs):
                continue
            if ig and ig.search(text):
                continue
            if rx.search(text):
                hits_by_rule[rid] += 1
                violations.append({
                    "rule_id": rid,
                    "file": fp,
                    "line": lno,
                    "snippet": text.strip()[:160],
                    "message": str(rule.get("message") or rid),
                    "fix_hint": str(rule.get("fix_hint") or ""),
                    "severity": str(rule.get("severity") or "error"),
                    "source": str(rule.get("source") or rule.get("origin") or "builtin"),
                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "violations": violations,
        "hits_by_rule": dict(hits_by_rule),
        "lines_scanned": len(added),
        "rules_evaluated": len(compiled),
        "duration_ms": elapsed_ms,
    }


def _normalize_gate_list(raw: Any, *, default_source: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, Mapping):
            continue
        cmd = str(item.get("cmd") or "").strip()
        runner = str(item.get("runner") or "").strip()
        if not cmd and not runner:
            continue
        gid = str(item.get("id") or item.get("name") or f"gate-{idx}").strip()
        entry = {
            "id": gid,
            "cmd": cmd,
            "runner": runner,
            "timeout_s": int(item.get("timeout_s") or (180 if item.get("paths") else 90)),
            "source": str(item.get("source") or default_source),
            "fix_hint": str(item.get("fix_hint") or ""),
        }
        if item.get("paths"):
            entry["paths"] = [str(p) for p in item["paths"] if str(p).strip()]
        if item.get("packs"):
            entry["packs"] = [str(p) for p in item["packs"] if str(p).strip()]
        if item.get("ratchet"):
            entry["ratchet"] = bool(item["ratchet"])
        out.append(entry)
    return out


def load_repo_contract(repo: Path) -> dict[str, Any]:
    """读取仓库内显式验证配置（.team-up/verify.yaml 与 docs/agents/herdr-project.yaml）。"""
    always: list[dict[str, Any]] = []
    on_paths: list[dict[str, Any]] = []
    high_risk: list[str] = []
    rules: list[dict[str, Any]] = []
    packs: list[str] = []

    verify_yaml = repo / ".team-up/verify.yaml"
    if verify_yaml.is_file():
        data = load_yaml(verify_yaml, default={})
        if isinstance(data, Mapping):
            always.extend(_normalize_gate_list(data.get("always"), default_source="repo-contract"))
            on_paths.extend(_normalize_gate_list(data.get("on_paths"), default_source="repo-contract"))
            high_risk.extend(str(p) for p in (data.get("high_risk_domains") or ()) if str(p).strip())
            packs.extend(str(p) for p in (data.get("packs") or ()) if str(p).strip())
            if isinstance(data.get("rules"), list):
                rules.extend(dict(r, source="repo-contract") for r in data["rules"] if isinstance(r, Mapping))

    proj_yaml = repo / "docs/agents/herdr-project.yaml"
    if proj_yaml.is_file():
        pdata = load_yaml(proj_yaml, default={})
        if isinstance(pdata, Mapping):
            qg = pdata.get("quality_gates")
            if isinstance(qg, Mapping):
                always.extend(_normalize_gate_list(qg.get("always"), default_source="herdr-project"))
                on_paths.extend(_normalize_gate_list(qg.get("on_paths"), default_source="herdr-project"))
                high_risk.extend(str(p) for p in (qg.get("high_risk_domains") or ()) if str(p).strip())
            high_risk.extend(str(p) for p in (pdata.get("high_risk_domains") or ()) if str(p).strip())

    return {
        "has_repo_contract": bool(always or on_paths or rules or verify_yaml.is_file()),
        "always": always,
        "on_paths": on_paths,
        "high_risk_domains": list(dict.fromkeys(high_risk)),
        "packs": list(dict.fromkeys(packs)),
        "rules": rules,
    }


def load_effective_base(repo: str | Path, *, state_root: Optional[str | Path] = None) -> dict[str, Any]:
    """合并托管层 verify-bases/<slug>/ 与仓库内契约层配置，求并集供 repo-gate.py 执行。"""
    root = Path(repo).expanduser().resolve()
    bdir = base_dir_for(root, state_root=state_root)
    manifest = load_yaml(bdir / "manifest.yaml", default={})
    rules_doc = load_yaml(bdir / "rules.yaml", default={})
    baselines = read_json_dict(bdir / "baselines.json", strict=False)
    repo_c = load_repo_contract(root)

    def _merge_by_id(primary: Sequence[Mapping[str, Any]], secondary: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        seen_cmds: set[str] = set()
        for item in (*primary, *secondary):
            if not isinstance(item, Mapping):
                continue
            gid = str(item.get("id") or "").strip()
            cmd = " ".join(str(item.get("cmd") or "").split())
            if not gid:
                continue
            if gid in merged or (cmd and cmd in seen_cmds):
                continue
            merged[gid] = dict(item)
            if cmd:
                seen_cmds.add(cmd)
        return list(merged.values())

    ov_always = _normalize_gate_list(manifest.get("always"), default_source="overlay")
    ov_paths = _normalize_gate_list(manifest.get("on_paths"), default_source="overlay")
    # Repo contract takes priority on matching IDs; overlay fills all remaining auto-bootstrapped/evolved checks.
    always = _merge_by_id(repo_c["always"], ov_always)
    on_paths = _merge_by_id(repo_c["on_paths"], ov_paths)

    packs = list(dict.fromkeys([
        "universal",
        *(manifest.get("packs") or ()),
        *(repo_c.get("packs") or ()),
    ]))
    builtin_rules: list[dict[str, Any]] = []
    for pk in packs:
        for r in BUILTIN_RULE_PACKS.get(pk, ()):
            builtin_rules.append({**r, "source": f"builtin:{pk}", "status": "enforced"})

    evolved_rules = [
        dict(r) for r in (rules_doc.get("rules") or ())
        if isinstance(r, Mapping) and str(r.get("status") or "enforced") in ("enforced", "active")
    ]
    all_rules_by_id: dict[str, dict[str, Any]] = {}
    for r in (*builtin_rules, *repo_c["rules"], *evolved_rules):
        rid = str(r.get("id") or "").strip()
        if rid:
            all_rules_by_id[rid] = dict(r)

    high_risk = list(dict.fromkeys([
        *(manifest.get("high_risk_domains") or ()),
        *(repo_c.get("high_risk_domains") or ()),
    ]))
    return {
        "base_dir": str(bdir),
        "exists": (bdir / "manifest.yaml").is_file(),
        "has_repo_contract": repo_c["has_repo_contract"],
        "manifest": manifest,
        "always": always,
        "on_paths": on_paths,
        "packs": packs,
        "rules": list(all_rules_by_id.values()),
        "high_risk_domains": high_risk,
        "baselines": baselines,
        "degraded": list(manifest.get("degraded") or ()),
    }


def record_changelog(
    bdir: Path,
    *,
    action: str,
    summary: str,
    before_manifest: Optional[Mapping[str, Any]] = None,
    before_rules: Optional[Mapping[str, Any]] = None,
    meta: Optional[Mapping[str, Any]] = None,
) -> str:
    cid = f"chg-{int(time.time())}-{hashlib.sha256(f'{time.time_ns()}{summary}'.encode()).hexdigest()[:6]}"
    append_jsonl(
        bdir / "changelog.jsonl",
        {
            "id": cid,
            "at": iso_local(),
            "action": action,
            "summary": summary,
            "before_manifest": strip_local_manifest_fields(before_manifest),
            "before_rules": clone_plain(before_rules) if before_rules is not None else None,
            "meta": dict(meta or {}),
        },
    )
    return cid


def rollback_base(repo: str | Path, *, steps: int = 1, state_root: Optional[str | Path] = None) -> dict[str, Any]:
    """按 changelog.jsonl 快照将验证基座一键回滚到历史版本。"""
    bdir = base_dir_for(repo, state_root=state_root)
    rows = read_jsonl(bdir / "changelog.jsonl")
    restorable = [r for r in rows if r.get("before_manifest") is not None or r.get("before_rules") is not None]
    if not restorable:
        raise RuntimeError("没有可回滚的历史基座快照")
    idx = max(0, len(restorable) - max(1, int(steps)))
    target = restorable[idx]
    with file_lock(bdir / "base.lock"):
        cur_m = load_yaml(bdir / "manifest.yaml", default={})
        cur_r = load_yaml(bdir / "rules.yaml", default={"schema_version": SCHEMA_VERSION, "rules": []})
        if target.get("before_manifest") is not None:
            dump_yaml(bdir / "manifest.yaml", target["before_manifest"])
        if target.get("before_rules") is not None:
            dump_yaml(bdir / "rules.yaml", target["before_rules"])
        cid = record_changelog(
            bdir,
            action="rollback",
            summary=f"回滚至 {target.get('id')} 之前状态",
            before_manifest=cur_m,
            before_rules=cur_r,
            meta={"rolled_back_to": target.get("id")},
        )
    return {"ok": True, "change_id": cid, "reverted_entry": target.get("id"), "base_dir": str(bdir)}


def sandbox_verify_rule(
    repo: str | Path,
    rule: Mapping[str, Any],
    *,
    bad_diff: str,
    good_diff: str,
    exclude_shas: Sequence[str] = (),
    backtest_limit: int = BACKTEST_COMMITS,
) -> dict[str, Any]:
    """
    四道自动沙盒防误伤校验（决定新验证规则能否自动生效）：
      1. 正样本必拦（bad_diff 命中 >= 1）
      2. 负样本必放（good_diff 命中 == 0）
      3. 历史回放 0 误伤（目标仓近 N 次非合并提交 0 命中）
      4. 耗时达标（<= DECLARATIVE_BUDGET_MS）
    """
    reasons: list[str] = []
    rid = str(rule.get("id") or "").strip()
    pat = str(rule.get("pattern") or "")
    if not rid or not _RULE_ID_RE.match(rid):
        reasons.append(f"规则 ID 不合法：{rid!r}")
    try:
        re.compile(pat)
        if rule.get("ignore_pattern"):
            re.compile(str(rule["ignore_pattern"]))
    except re.error as exc:
        reasons.append(f"正则表达式无效：{exc}")
    if reasons:
        return {
            "passed": False,
            "positive_hit": False,
            "negative_pass": False,
            "backtest_commits": 0,
            "backtest_false_positives": 0,
            "backtest_samples": [],
            "latency_ms": 0.0,
            "reject_reasons": reasons,
        }

    candidate = {**dict(rule), "status": "enforced"}
    t0 = time.perf_counter()

    # Gate 1: Positive sample must hit
    pos = evaluate_declarative_rules(bad_diff, [candidate]) if bad_diff.strip() else {"violations": []}
    positive_hit = len(pos["violations"]) >= 1
    if not positive_hit:
        reasons.append("正样本（缺陷 diff）未命中")

    # Gate 2: Negative sample must pass
    neg = evaluate_declarative_rules(good_diff, [candidate]) if good_diff.strip() else {"violations": []}
    negative_pass = len(neg["violations"]) == 0
    if not negative_pass:
        reasons.append(f"负样本（修复后 diff）误报 {len(neg['violations'])} 处")

    # Gate 3: Historical backtest on recent commits (0 false positives required)
    excl = {s.lower()[:12] for s in exclude_shas if s}
    branch_ref = "HEAD"
    for ref in ("origin/main", "main", "origin/master", "master", "HEAD"):
        if _git(repo, "rev-parse", "--verify", ref).returncode == 0:
            branch_ref = ref
            break
    log_r = _git(repo, "log", f"-n{int(backtest_limit)}", "--no-merges", "--format=%H", branch_ref)
    shas = [ln.strip() for ln in log_r.stdout.splitlines() if ln.strip()] if log_r.returncode == 0 else []
    checked = 0
    fp_count = 0
    fp_samples: list[dict[str, Any]] = []
    for sha in shas:
        if sha.lower()[:12] in excl:
            continue
        show_r = _git(repo, "-c", "core.quotePath=false", "show", "--format=", "--unified=0", sha, timeout=20)
        if show_r.returncode != 0:
            continue
        checked += 1
        res = evaluate_declarative_rules(show_r.stdout[:MAX_DIFF_BYTES], [candidate])
        if res["violations"]:
            fp_count += len(res["violations"])
            for v in res["violations"][:2]:
                if len(fp_samples) < 5:
                    fp_samples.append({"sha": sha[:12], "file": v["file"], "line": v["line"], "snippet": v["snippet"]})

    if fp_count > 0:
        reasons.append(f"近 {checked} 次历史提交回放误报 {fp_count} 处")

    # Gate 4: Latency budget
    single_ms = float(pos.get("duration_ms", 0.0)) + float(neg.get("duration_ms", 0.0))
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if single_ms > DECLARATIVE_BUDGET_MS:
        reasons.append(f"单次规则扫描耗时 {single_ms:.1f}ms 超出预算 {DECLARATIVE_BUDGET_MS:.0f}ms")

    return {
        "passed": len(reasons) == 0,
        "positive_hit": positive_hit,
        "negative_pass": negative_pass,
        "backtest_commits": checked,
        "backtest_false_positives": fp_count,
        "backtest_samples": fp_samples,
        "latency_ms": round(single_ms, 2),
        "total_sandbox_ms": total_ms,
        "reject_reasons": reasons,
    }


def receipt_path_for(repo: str | Path, head_sha: str, *, state_root: Optional[str | Path] = None) -> Path:
    return base_dir_for(repo, state_root=state_root) / "receipts" / f"{head_sha.lower()}.json"


def has_valid_gate_receipt(
    repo: str | Path,
    commits: Sequence[str],
    *,
    task_dir: Optional[Path] = None,
    state_root: Optional[str | Path] = None,
    base_ref: str = "",
    required_files: Optional[Sequence[str]] = None,
) -> tuple[bool, list[str]]:
    """核验给定提交集合（或同 tree 提交）是否均具备覆盖真实检查范围的 repo-gate.py exit=0 通过凭证。"""
    bdir = base_dir_for(repo, state_root=state_root)
    rdir = bdir / "receipts"
    by_sha: dict[str, list[dict[str, Any]]] = {}
    by_tree: dict[str, list[dict[str, Any]]] = {}

    def _is_empty_or_incomplete(rec: Mapping[str, Any]) -> bool:
        if rec.get("empty_diff") is True or rec.get("complete") is False:
            return True
        ch = rec.get("changed_files")
        cmds_n = int(rec.get("commands_count") or 0)
        rules_n = int(rec.get("rules_evaluated") or 0)
        # 兼容老格式未写 empty_diff 的零检查空差异凭证
        if isinstance(ch, list) and len(ch) == 0 and cmds_n == 0 and rules_n == 0:
            return True
        if ch is None and cmds_n == 0 and rules_n == 0:
            return True
        return False

    def _ingest(rec: Mapping[str, Any]) -> None:
        if not isinstance(rec, Mapping):
            return
        if rec.get("exit_code") != 0 or rec.get("status") != "passed":
            return
        if _is_empty_or_incomplete(rec):
            return
        item = dict(rec)
        if sha := str(rec.get("head_sha") or "").strip().lower():
            by_sha.setdefault(sha, []).append(item)
        if tree := str(rec.get("tree_sha") or "").strip().lower():
            by_tree.setdefault(tree, []).append(item)

    if rdir.is_dir():
        for rf in rdir.glob("*.json"):
            _ingest(read_json_dict(rf, strict=False))
    if task_dir and task_dir.is_dir():
        for name in ("repo-gate-latest.json",):
            if (p := task_dir / name).is_file():
                _ingest(read_json_dict(p, strict=False))
        for sf in task_dir.glob("loop-*/**/repo-gate-*.json"):
            _ingest(read_json_dict(sf, strict=False))

    resolved_base_sha = ""
    if base_ref:
        br = _git(repo, "rev-parse", "--verify", base_ref)
        if br.returncode == 0:
            resolved_base_sha = br.stdout.strip().lower()

    def _covers_scope(rec: Mapping[str, Any], req_files: Optional[list[str]]) -> bool:
        if req_files is None:
            return True
        if not req_files:
            return True
        rec_files = rec.get("changed_files")
        if isinstance(rec_files, list):
            norm_rec = {n for x in rec_files if (n := _norm_path(str(x)))}
            return set(req_files).issubset(norm_rec)
        # 旧格式凭证未记录 changed_files 时，仅在 base_sha 一致或无 base_ref 约束时放行
        rec_base_sha = str(rec.get("base_sha") or "").strip().lower()
        if resolved_base_sha and rec_base_sha:
            return rec_base_sha == resolved_base_sha
        return not bool(resolved_base_sha)

    missing: list[str] = []
    for c in commits:
        full = c.strip().lower()
        if not full:
            continue
        req_files: Optional[list[str]] = None
        if required_files is not None:
            req_files = sorted({n for x in required_files if (n := _norm_path(str(x)))})
        elif base_ref:
            try:
                req_files = sorted(set(collect_changed_files(Path(repo), base_ref, full)))
            except RuntimeError:
                req_files = None
        if req_files == []:
            continue

        cands: list[dict[str, Any]] = list(by_sha.get(full, ()))
        tr = _git(repo, "rev-parse", f"{full}^{{tree}}")
        if tr.returncode == 0:
            cands.extend(by_tree.get(tr.stdout.strip().lower(), ()))
        # 仅认可当前提交本身或同文件树（tree_sha）且覆盖目标变更范围的完整凭证，不凭祖先关系或空差异伪凭证放行
        if any(_covers_scope(rec, req_files) for rec in cands):
            continue
        missing.append(full[:12])
    return len(missing) == 0, missing


def format_repo_gate_summary(rep: Mapping[str, Any]) -> str:
    status = str(rep.get("status") or "unknown")
    rc = int(rep.get("exit_code", 1))
    repo_id = str(rep.get("repo_id") or "")
    head = str(rep.get("head_sha") or "")[:12]
    lines = [
        f"repo-gate: {status} (exit={rc}) | repo={repo_id} | head={head or '-'} | "
        f"checks={len(rep.get('commands') or ())} | rules={rep.get('declarative', {}).get('rules_evaluated', 0)} | "
        f"duration={rep.get('duration_ms', 0):.0f}ms"
    ]
    if rep.get("bootstrapped"):
        lines.append(f"  [auto-bootstrap] 已自动创建/刷新验证基座：{rep.get('base_dir')}")
    if rep.get("high_risk_touched"):
        lines.append(f"  [high-risk] 命中高危核心域：{', '.join(rep['high_risk_touched'])}")
    for c in rep.get("commands") or ():
        tag = "OK" if c.get("passed") else ("ENV_ERR" if c.get("env_error") else "FAIL")
        extra = ""
        if c.get("ratchet_note"):
            extra = f" ({c['ratchet_note']})"
        lines.append(f"  [{tag} {c.get('duration_ms', 0):.0f}ms] {c.get('id')}: {c.get('cmd')}{extra}")
        for issue in (c.get("new_issues") or ())[:6]:
            lines.append(f"      - {issue}")
    for v in (rep.get("declarative") or {}).get("violations") or ():
        hint = f" — {v['fix_hint']}" if v.get("fix_hint") else ""
        lines.append(f"  [RULE {v['rule_id']}] {v['file']}:{v['line']} {v['message']}{hint}")
    return "\n".join(lines)
