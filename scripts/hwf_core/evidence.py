"""统一的先红后绿测试留证读取与配对校验底座（dev-review-loop 与 retrospect 共用）。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence

from .io import parse_iso_ts, read_json_dict

_ASSERTION_FAIL_RE = re.compile(
    r"(?:AssertionError|Assertion\s+failed|expect\(|Received:|Expected:|toBe\(|toEqual\(|toContain\(|"
    r"toMatch\(|toHave|Tests?\s+\d+\s+failed|FAIL\s+\S|---\s+FAIL:|E\s+assert\b|AssertionError:)",
    re.IGNORECASE,
)
_ENV_ERROR_RE = re.compile(
    r"(?:Cannot find module|ERR_MODULE_NOT_FOUND|ModuleNotFoundError|ImportError|Cannot find package|"
    r"Failed to resolve import|command not found|No such file or directory|ENOENT|EACCES|ECONNREFUSED|"
    r"sh:\s+\S+:\s+not found|(?:pnpm|vitest|jest|pytest|python3?|node|npm|go|cargo):\s+not found)",
    re.IGNORECASE,
)


def is_test_env_error(exit_code: Optional[int], output_text: str = "") -> bool:
    """区分测试环境/依赖故障与真实业务断言失败，防止把缺包或 exit 127 当成有效红跑。"""
    if exit_code in (126, 127):
        return not bool(_ASSERTION_FAIL_RE.search(output_text or ""))
    text = (output_text or "").strip()
    if not text:
        return False
    if _ASSERTION_FAIL_RE.search(text):
        return False
    return bool(_ENV_ERROR_RE.search(text))


def _run_timestamp(rec: Mapping[str, Any], run_path: Path) -> Optional[float]:
    for key in ("finished_at", "started_at"):
        raw = str(rec.get(key) or "").strip()
        if raw:
            ts = parse_iso_ts(raw)
            if ts is not None:
                return ts
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
    try:
        return run_path.stat().st_mtime
    except OSError:
        return None


def inspect_run_json(run_path: Path) -> Optional[dict[str, Any]]:
    """解析单个 test-evidence.py 产出的 run.json，并结合同目录 output.log 判断是否环境错。"""
    rec = read_json_dict(run_path, strict=False)
    if not isinstance(rec, Mapping) or not rec:
        return None
    phase = str(rec.get("phase") or "").strip().lower()
    if phase not in ("red", "green"):
        return None
    case_id = str(rec.get("case") or "").strip()
    head = str(rec.get("head") or "").strip().lower()
    err = str(rec.get("error") or "").strip()
    ec = rec.get("test_exit_code")
    source_unchanged = rec.get("source_unchanged") is True
    dirty_raw = rec.get("dirty_count")
    dirty_count = int(dirty_raw) if isinstance(dirty_raw, (int, float)) and not isinstance(dirty_raw, bool) else 0
    repo = str(rec.get("repo") or "").strip()

    log_tail = ""
    log_path = run_path.with_name("output.log")
    if log_path.is_file():
        try:
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            log_tail = ""

    env_err = (phase == "red" and ec not in (0, None) and is_test_env_error(ec, log_tail))
    valid_red = (
        phase == "red"
        and bool(case_id)
        and source_unchanged
        and not err
        and isinstance(ec, int)
        and ec != 0
        and not env_err
    )
    valid_green = (
        phase == "green"
        and bool(case_id)
        and source_unchanged
        and not err
        and ec == 0
    )
    return {
        "path": str(run_path),
        "phase": phase,
        "case": case_id,
        "head": head,
        "repo": repo,
        "dirty_count": dirty_count,
        "source_unchanged": source_unchanged,
        "test_exit_code": ec,
        "error": err,
        "env_error": env_err,
        "valid_red": valid_red,
        "valid_green": valid_green,
        "ts": _run_timestamp(rec, run_path),
    }


def summarize_red_green_evidence(
    roots: Sequence[Path],
    *,
    expected_head: str = "",
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    require_head: bool = True,
    allow_dirty_green: bool = False,
) -> dict[str, Any]:
    """统一扫描并按用例配对红/绿证据：拒绝跨用例拼凑、环境故障假红、无版本或脏工作区假绿。"""
    exp_head = str(expected_head or "").strip().lower()
    seen_paths: set[str] = set()
    runs: list[dict[str, Any]] = []

    for root in roots:
        if not root or not root.is_dir():
            continue
        for rf in sorted(root.rglob("run.json")):
            try:
                key = str(rf.resolve())
            except OSError:
                key = str(rf)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            parsed = inspect_run_json(rf)
            if parsed is not None:
                runs.append(parsed)

    def _in_window(ts: Optional[float]) -> bool:
        if since_ts is None and until_ts is None:
            return True
        if ts is None:
            return False
        if since_ts is not None and ts < since_ts:
            return False
        if until_ts is not None and ts > until_ts:
            return False
        return True

    valid_reds_by_case: dict[str, list[dict[str, Any]]] = {}
    valid_greens_by_case: dict[str, list[dict[str, Any]]] = {}
    env_error_cases: set[str] = set()
    invalid_runs: list[dict[str, Any]] = []

    for r in runs:
        cid = r["case"]
        if r["phase"] == "red":
            if r["env_error"]:
                if cid:
                    env_error_cases.add(cid)
                invalid_runs.append({**r, "reject_reason": "red_env_error"})
                continue
            if not r["valid_red"]:
                invalid_runs.append({**r, "reject_reason": "red_invalid"})
                continue
            valid_reds_by_case.setdefault(cid, []).append(r)
        elif r["phase"] == "green":
            if not r["valid_green"]:
                invalid_runs.append({**r, "reject_reason": "green_invalid"})
                continue
            if require_head and not r["head"]:
                invalid_runs.append({**r, "reject_reason": "green_missing_head"})
                continue
            if exp_head and r["head"] != exp_head:
                invalid_runs.append({**r, "reject_reason": "green_head_mismatch"})
                continue
            if not allow_dirty_green and r["dirty_count"] > 0:
                invalid_runs.append({**r, "reject_reason": "green_dirty_worktree"})
                continue
            valid_greens_by_case.setdefault(cid, []).append(r)

    proven_cases: list[str] = []
    unpaired_green_cases: list[str] = []
    unpaired_red_cases: list[str] = []

    all_cases = sorted(set(valid_reds_by_case) | set(valid_greens_by_case))
    for cid in all_cases:
        reds = valid_reds_by_case.get(cid) or []
        greens = valid_greens_by_case.get(cid) or []
        if reds and greens:
            # 若指定了统计窗口，只要同用例的配对红或绿有一端落在窗口内即计入（避免跨窗口丢配对）。
            if any(_in_window(x["ts"]) for x in (*reds, *greens)):
                proven_cases.append(cid)
        elif greens:
            if any(_in_window(x["ts"]) for x in greens):
                unpaired_green_cases.append(cid)
        elif reds:
            if any(_in_window(x["ts"]) for x in reds):
                unpaired_red_cases.append(cid)

    red_in_win = sum(1 for rs in valid_reds_by_case.values() for x in rs if _in_window(x["ts"]))
    green_in_win = sum(1 for gs in valid_greens_by_case.values() for x in gs if _in_window(x["ts"]))
    return {
        "proven": bool(proven_cases),
        "proven_cases": proven_cases,
        "unpaired_green_cases": unpaired_green_cases,
        "unpaired_red_cases": unpaired_red_cases,
        "env_error_red_cases": sorted(env_error_cases),
        "invalid_runs": invalid_runs,
        "red_count": red_in_win,
        "green_count": green_in_win,
    }


def has_valid_red_green_for_head(
    roots: Sequence[Path],
    head_sha: str,
    *,
    require_paired_red: bool = True,
) -> tuple[bool, str]:
    """核验指定提交是否具备干净、匹配 HEAD 的绿跑证据（默认要求同用例有效红跑配对）。"""
    clean_sha = str(head_sha or "").strip().lower()
    if not clean_sha:
        return False, "缺少目标提交 SHA"
    summary = summarize_red_green_evidence(
        roots,
        expected_head=clean_sha,
        require_head=True,
        allow_dirty_green=False,
    )
    if summary["proven_cases"]:
        return True, f"已配对红绿证据：{', '.join(summary['proven_cases'][:4])}"
    if not require_paired_red and summary["unpaired_green_cases"]:
        return True, f"已通过干净绿跑：{', '.join(summary['unpaired_green_cases'][:4])}"
    if summary["unpaired_green_cases"]:
        if summary["env_error_red_cases"]:
            return False, f"绿跑已匹配 {clean_sha[:8]}，但对应红跑为环境故障而非断言失败"
        return False, f"绿跑已匹配 {clean_sha[:8]}，但缺少同用例有效红跑配对（{', '.join(summary['unpaired_green_cases'][:3])}）"
    reasons = {str(x.get("reject_reason") or "") for x in summary["invalid_runs"]}
    if "green_dirty_worktree" in reasons:
        return False, f"{clean_sha[:8]} 的绿跑记录含未提交改动（dirty_count>0），请提交后重取干净绿跑"
    if "green_missing_head" in reasons:
        return False, "绿跑 run.json 缺少 head 提交号，拒绝放行"
    if "green_head_mismatch" in reasons:
        return False, f"无匹配终版 {clean_sha[:8]} 的干净绿跑 run.json"
    return False, f"无 {clean_sha[:8]} 有效红绿测试留证 run.json"
