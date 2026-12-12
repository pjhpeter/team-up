#!/usr/bin/env python3
"""dev ↔ code-review 受控自动闭环脚本：把机械传话外包给脚本，异常才叫醒调度者。

    python3 ~/.hwf/scripts/dev-review-loop.py \\
        --repo <主仓库路径> --task <任务标识> --worktree <worktree路径> --base <基准分支> \\
        [--dev-role dev|dev-fe|dev-be] [--review-role code-review] \\
        [--dispatch-file <开发派活文件>] [--acceptance-file <原始验收标准文件>] \\
        [--dev-member <已有开发成员>] [--skip-initial-dev] \\
        [--max-lint-retries 2] [--max-review-rounds 2] [--max-wait-chunks 6] \\
        [--stage-tag <标签>] [--require-test-evidence] [--json]

为什么有它：
  常规交付里「dev 交付 → 跑 semantic-lint → 领独立 code-review → 评审打回 → dev 修改 → 复审」
  原本每棒都要唤醒调度者大模型传话 4～6 次，既耗词元又容易漏跑预检或漏传原始验收口径。
  本脚本复用 member-start.py / member-wait.py / member-settle.py / semantic-lint.py 跑通闭环：
  1. 全程经 member-start.py 领人（自动落账 role-ledger.jsonl），并硬校验作者 ≠ 审者；
  2. semantic-lint 退出码 2 时自动把报错退回同一个 dev 自修（上限 --max-lint-retries，默认 2）；
  3. code-review 判「需修改」且未触发架构升级时自动退回同一个 dev 改完重跑 lint 与复审
     （上限 --max-review-rounds，默认 2）；
  4. 只要评审通过且无升级信号即退出 0 交回调度者进 develop 真机验收；遇到任何异常（超轮次、
     越界/架构师升级、dev 主动升级、空 diff/脏工作树、成员断网卡死二次、鉴权/额度阻塞）
     立刻停下并返回清晰退出码与现场路径，由调度者出手协调。

退出码：
  0  闭环通过（dev + semantic-lint + 独立 code-review 全部绿灯，可合 develop 进入独立 test）
  1  运行环境或命令执行错误（git/herdr 异常、配置缺失等）
  2  参数错误
  3  需调度者介入协调（架构升级、满轮未收敛、lint 多次未过、dev 升级、结论不明、空 diff 等）
  5  需用户介入处理（成员 blocked、鉴权/代理/额度异常或反复卡死）
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, Mapping, Optional, Sequence

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import active_locks as AL
import herdr_runtime as HR

HC = os.environ.get("HC_BIN") or os.environ.get("HERDR_BIN") or os.environ.get("HERDR_DISCOVERY_BIN") or "hc"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_ESCALATE = 3
EXIT_NEED_USER = 5

DEV_ROLES = ("dev", "dev-fe", "dev-be")
DEFAULT_REVIEW_ROLE = "code-review"
DEFAULT_MAX_LINT_RETRIES = 2
DEFAULT_MAX_REVIEW_ROUNDS = 2
HARD_BASE_REVIEW_BUDGET = DEFAULT_MAX_REVIEW_ROUNDS
MIN_ARCH_RULING_NONSPACE_CHARS = 20
DEFAULT_MAX_WAIT_CHUNKS = 6
MAX_SETTLE_RETRIES = 2
MAX_UNCLEAR_RECHECK_RETRIES = 1
UNCLEAR_VERDICT_NUDGE = (
    "上一条回复里没有识别到评审结论行。若校验仍在进行，等全部完成后再回复；"
    "请单独一行输出最终结论：`常规评审通过` 或 `常规评审需修改`，"
    "并另起一行写明「是否需要升级架构师（越界/违背决策/不可逆风险）：是/否 + 理由」。"
)
MAX_STUCK_RECOVERIES = 1
_USER_RULING_URL_RE = re.compile(r"^https?://\S+/(?:issues|work_items|merge_requests)/\d+(?:#note_\d+)?/?$", re.IGNORECASE)
_TASK_IID_TAIL_RE = re.compile(r"-(\d+)$")
_ARCH_LEDGER_PROFILES = frozenset({"arch", "arch-lite"})

# 独立的评审结论行：允许可选 Markdown 标题/加粗/反引号包裹，取全文最后一条防历史引用干扰。
_PASS_VERDICT_RE = re.compile(
    r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*(?:常规评审通过|评审通过|通过)\s*(?:\*\*|`)*\s*[。！!]?\s*$"
)
_FAIL_VERDICT_RE = re.compile(
    r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*(?:常规评审需修改|评审需修改|需修改)\s*(?:\*\*|`)*\s*[。！!]?\s*$"
)
_CLARIFY_VERDICT_RE = re.compile(
    r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*待澄清\s*(?:\*\*|`)*\s*[。！!]?\s*$"
)

# 架构师/关键决定升级字段（来自 skills/scoped-code-review/SKILL.md 输出契约）
_ARCH_ESCALATION_FIELD_RE = re.compile(
    r"是否需要升级架构师[^：:\n]{0,40}[：:]\s*(?:\*\*\s*)?是(?:\s*\*\*)?(?:[\s，,。；;（(+—\-]|$)"
)
_DECISION_ESCALATION_FIELD_RE = re.compile(
    r"是否碰到关键决定[^：:\n]{0,40}[：:]\s*(?:\*\*\s*)?是(?:\s*\*\*)?(?:[\s，,。；;（(+—\-]|$)"
)
# 独立升级宣言行（排除「无需/不需要/未触发」等否定句）
_STANDALONE_ARCH_ESCALATE_RE = re.compile(
    r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*需要?升级架构师(?:\s*\*\*)?(?:\s*[：:—\-].*)?$"
)
_DEV_ESCALATE_LINE_RE = re.compile(
    r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*需要?升级(?:调度者|架构师)(?:\s*\*\*)?(?:\s*[：:—\-](.*))?$"
)
_NEGATED_ESCALATE_RE = re.compile(r"(?:无需|不需要|不用|不需|未触发|不需要再)升级(?:调度者|架构师)")


def state_dir() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state")


def active_loops_dir() -> Path:
    return state_dir() / "active-loops"


# ---------- 纯逻辑解析函数（供单测直接覆盖） ----------

def parse_review_result(text: str) -> dict[str, Any]:
    """解析 code-review 原始 Markdown 回复，返回结论与架构升级信号。

    注意：即便结论行写了「通过」，只要同时标了需升级架构师/碰到关键决定/待澄清，
    仍必须置 escalate=True 交回调度者，绝不私自放行。
    """
    verdict = "unclear"
    verdict_line = ""
    escalation_reasons: list[str] = []

    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _PASS_VERDICT_RE.match(line):
            verdict = "pass"
            verdict_line = line
        elif _FAIL_VERDICT_RE.match(line):
            verdict = "needs_fix"
            verdict_line = line
        elif _CLARIFY_VERDICT_RE.match(line):
            verdict = "clarify"
            verdict_line = line
            escalation_reasons.append("评审结论为「待澄清」")

        if _NEGATED_ESCALATE_RE.search(line):
            continue
        if _ARCH_ESCALATION_FIELD_RE.search(line):
            escalation_reasons.append(line)
        elif _DECISION_ESCALATION_FIELD_RE.search(line):
            escalation_reasons.append(line)
        elif _STANDALONE_ARCH_ESCALATE_RE.match(line):
            escalation_reasons.append(line)

    # 去重并保序
    deduped = list(dict.fromkeys(escalation_reasons))
    return {
        "verdict": verdict,
        "verdict_line": verdict_line,
        "escalate": bool(deduped) or verdict == "clarify",
        "escalation_reasons": deduped,
    }


def parse_dev_escalation(text: str) -> tuple[bool, str]:
    """识别 dev 回复中明确声明「需要升级调度者/架构师」的独立行，忽略否定表述。"""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or _NEGATED_ESCALATE_RE.search(line):
            continue
        m = _DEV_ESCALATE_LINE_RE.match(line)
        if m:
            detail = (m.group(1) or "").strip()
            return True, detail or line
    return False, ""


def parse_settle_stdout(stdout: str) -> dict[str, Any]:
    """解析 member-settle.py stdout 的结构化摘要行。"""
    first_status = "unknown"
    second_status = "unknown"
    stable = False
    finished = False
    fmt = "unknown"
    saved = ""
    for line in (stdout or "").splitlines():
        m = re.match(
            r"^status:\s*(\S+)\s*->\s*(\S+)\s*\|\s*screen stable:\s*(yes|no)\s*\|\s*finished:\s*(yes|no)\s*$",
            line.strip(),
        )
        if m:
            first_status, second_status = m.group(1), m.group(2)
            stable = m.group(3) == "yes"
            finished = m.group(4) == "yes"
        elif line.startswith("saved: "):
            saved = line[len("saved: "):].split(" (", 1)[0].strip()
        elif line.startswith("format: "):
            fmt = line[len("format: "):].split("（", 1)[0].strip()
    return {
        "first_status": first_status,
        "second_status": second_status,
        "stable": stable,
        "finished": finished,
        "format": fmt,
        "saved": saved,
    }


def filter_dirty_status_lines(porcelain_output: str) -> list[str]:
    """过滤 git status --porcelain 输出，忽略 .hwf/ 临时记录文件，返回真正的未提交改动。"""
    dirty: list[str] = []
    for raw in (porcelain_output or "").splitlines():
        if not raw.strip():
            continue
        path_part = raw[3:].strip() if len(raw) > 3 else raw.strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        # 不能用 lstrip("./")，否则会把 .hwf 开头的点号一并剥掉
        norm = re.sub(r"^(?:\./)+", "", path_part.strip('"'))
        if norm == ".hwf" or norm.startswith(".hwf/"):
            continue
        dirty.append(raw)
    return dirty


def next_run_dir(base_dir: Path) -> Path:
    """在 loop-<tag>/ 下分配递增的 run-001/run-002 目录，确保不覆盖历史失败轮次证据。"""
    base_dir.mkdir(parents=True, exist_ok=True)
    max_num = 0
    for child in base_dir.iterdir():
        if child.is_dir():
            m = re.fullmatch(r"run-(\d+)", child.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    run_dir = base_dir / f"run-{max_num + 1:03d}"
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def format_lint_feedback(report: Mapping[str, Any]) -> str:
    """将 semantic-lint.py JSON 中的 critical 命中格式化为简洁可执行的返修清单。"""
    lines = ["以下 semantic-lint 严重红线项未通过，请逐条修复并确保单测与 lint 全绿后提交："]
    for idx, item in enumerate(report.get("critical") or [], 1):
        files = ", ".join(item.get("files") or [])
        files_part = f"（文件：{files}）" if files else ""
        lines.append(
            f"{idx}. [{item.get('rule_id', 'unknown')}] {item.get('title', '')}{files_part}"
            f"：建议：{item.get('fix_hint', '按仓库红线修正')}"
        )
    return "\n".join(lines)


def count_peer_chat_entries(repo: str, task: str) -> tuple[int, int, Optional[str]]:
    """读取本任务同单成员问答台账，返回（总条数, 触发升级条数, peer-chat.md 路径）。"""
    task_dir = Path(repo) / ".hwf/tmp" / task
    jsonl_path = task_dir / "peer-chat.jsonl"
    md_path = task_dir / "peer-chat.md"
    if not jsonl_path.is_file():
        return 0, 0, str(md_path) if md_path.is_file() else None
    total = 0
    escalated = 0
    try:
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            total += 1
            if rec.get("escalate"):
                escalated += 1
    except (OSError, ValueError):
        pass
    return total, escalated, str(md_path) if md_path.is_file() else str(jsonl_path)


def _sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "").strip()).strip("_.-")
    return cleaned or "dev"


def derive_stage_tag(worktree: str, dev_role: str = "dev", task: str = "") -> str:
    """未显式传入 --stage-tag 时，按工作树目录与开发角色自动推导隔离标签，避免双仓同 basename 撞目录。"""
    role = _sanitize_tag(dev_role or "dev")
    wt_path = Path(worktree).expanduser().resolve() if worktree else Path(".")
    wt_name = wt_path.name
    parent_name = wt_path.parent.name if wt_path.parent != wt_path else ""
    grand_name = wt_path.parent.parent.name if wt_path.parent.parent != wt_path.parent else ""

    if grand_name == "worktrees" and parent_name:
        repo_slug = _sanitize_tag(parent_name)
        suffix = ""
        if task and wt_name.startswith(f"{task}-"):
            cand = wt_name[len(task) + 1:].strip("-_")
            if cand and cand not in ("dev", role):
                suffix = _sanitize_tag(cand)
        return _sanitize_tag(f"{repo_slug}-{suffix}" if suffix else f"{repo_slug}-{role}")

    wt_slug = _sanitize_tag(wt_name)
    if wt_slug == role or wt_slug.endswith(f"-{role}") or wt_slug.endswith(f"_{role}"):
        return wt_slug
    return _sanitize_tag(f"{wt_slug}-{role}")


def review_budget_path(repo: str, task: str) -> Path:
    return Path(repo) / ".hwf/tmp" / task / "review-budget.json"


def _load_review_budget(repo: str, task: str) -> dict[str, Any]:
    path = review_budget_path(repo, task)
    if not path.is_file():
        return {"task": task, "worktrees": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("worktrees"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"task": task, "worktrees": {}}


def _save_review_budget(repo: str, task: str, data: Mapping[str, Any]) -> Path:
    path = review_budget_path(repo, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _worktree_budget_key(worktree: str) -> str:
    return os.path.realpath(os.path.expanduser(worktree))


def _get_worktree_budget_entry(data: dict[str, Any], wt_key: str) -> dict[str, Any]:
    worktrees = data.setdefault("worktrees", {})
    entry = worktrees.get(wt_key)
    if not isinstance(entry, dict):
        entry = {
            "base_budget": HARD_BASE_REVIEW_BUDGET,
            "used_rounds": 0,
            "consecutive_rejects": 0,
            "pending_arch_escalation": False,
            "pending_arch_reason": "",
            "pending_arch_report": "",
            "arch_ruling_unlocks": [],
            "history": [],
        }
        worktrees[wt_key] = entry
    entry.setdefault("base_budget", HARD_BASE_REVIEW_BUDGET)
    entry.setdefault("used_rounds", 0)
    entry.setdefault("pending_arch_escalation", False)
    entry.setdefault("pending_arch_reason", "")
    entry.setdefault("pending_arch_report", "")
    entry.setdefault("arch_ruling_unlocks", [])
    entry.setdefault("history", [])
    if "consecutive_rejects" not in entry or not isinstance(entry.get("consecutive_rejects"), int):
        entry["consecutive_rejects"] = _infer_consecutive_rejects(entry.get("history") or [])
    return entry


def _infer_consecutive_rejects(history: Sequence[Any]) -> int:
    """兼容旧版 review-budget.json：从历史末尾倒推连续被打回（needs_fix）次数。"""
    count = 0
    for item in reversed(history):
        if not isinstance(item, Mapping):
            continue
        verdict = str(item.get("verdict") or "")
        if verdict == "unclear":
            continue
        if verdict == "pass":
            break
        if verdict == "needs_fix":
            count += 1
            # 经外部裁定解锁后的轮次只从该轮起重新起算连续打回
            if item.get("arch_ruling_file") or item.get("user_ruling_url"):
                break
        else:
            break
    return count


def _role_ledger_has_arch_for_task(task: str) -> Optional[bool]:
    """核验 role-ledger.jsonl 是否存在本单 arch/arch-lite 记录。

    若流水文件不存在或尚无本单任何记录（如隔离单测或纯本地无流水环境），返回 None 表示不阻断；
    若已存在本单流水却没有任何 arch/arch-lite 记录，返回 False，防止调度者自写 20 字假裁定绕过熔断。
    """
    ledger_path = state_dir() / "role-ledger.jsonl"
    if not ledger_path.is_file():
        return None
    m = _TASK_IID_TAIL_RE.search((task or "").strip())
    issue_tag = f"#{m.group(1)}" if m else ""
    saw_task_row = False
    saw_arch_row = False
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw in raw_lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, Mapping):
            continue
        entry_issue = str(item.get("issue") or "").strip()
        entry_task = str(item.get("task") or "")
        matched = bool(
            (issue_tag and entry_issue == issue_tag)
            or (task and task in entry_task)
        )
        if not matched:
            continue
        saw_task_row = True
        if str(item.get("profile") or "").strip() in _ARCH_LEDGER_PROFILES:
            saw_arch_row = True
            break
    if not saw_task_row:
        return None
    return saw_arch_row


def _validate_arch_ruling_file(raw_path: str, *, task: str = "") -> tuple[Optional[Path], str, str]:
    """校验 --arch-ruling 裁定文件存在、有实质内容，且本单确实调用过 arch。"""
    p = Path(raw_path).expanduser().resolve()
    if not p.is_file():
        return None, "", f"--arch-ruling 裁定文件不存在：{p}"
    try:
        content = p.read_text(encoding="utf-8")
    except OSError as exc:
        return None, "", f"无法读取 --arch-ruling 裁定文件 {p}：{exc}"
    nonspace = len(re.sub(r"\s+", "", content))
    if nonspace < MIN_ARCH_RULING_NONSPACE_CHARS:
        return None, "", f"--arch-ruling 裁定文件内容过短（仅 {nonspace} 字），请提供 arch 实际裁定文件：{p}"
    if task:
        has_arch = _role_ledger_has_arch_for_task(task)
        if has_arch is False:
            return (
                None,
                "",
                "本单 role-ledger.jsonl 未见 arch / arch-lite 领取记录，禁止调度者自写裁定书解锁熔断；"
                "请先经 member-start.py 派 arch 裁定，或若为用户拍板请改传 --user-ruling <GitLab评论链接>",
            )
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return p, digest, ""


def _validate_user_ruling_url(raw_url: str) -> tuple[str, str]:
    """校验 --user-ruling 为有效的 GitLab issue/MR 评论或议题链接。"""
    url = (raw_url or "").strip()
    if not url or not _USER_RULING_URL_RE.match(url):
        return (
            "",
            f"--user-ruling 必须为有效的 GitLab 议题或评论链接（形如 https://.../issues/123#note_456），收到：{raw_url!r}",
        )
    return url, ""


def evaluate_review_budget(
    repo: str,
    task: str,
    worktree: str,
    requested_max_rounds: int,
    arch_ruling_file: Optional[str] = None,
    user_ruling_url: Optional[str] = None,
) -> dict[str, Any]:
    """按 (task, realpath(worktree)) 核验「连续打回熔断」状态，防死循环且不误伤过审后返修。"""
    if arch_ruling_file and user_ruling_url:
        return {
            "allowed": False,
            "exit_code": EXIT_USAGE,
            "outcome": "error",
            "reason": "conflicting_ruling_options",
            "next_action": "--arch-ruling 与 --user-ruling 不能同时传入，请按实际裁定来源二选一",
            "used_rounds": 0,
            "consecutive_rejects": 0,
        }

    data = _load_review_budget(repo, task)
    wt_key = _worktree_budget_key(worktree)
    entry = _get_worktree_budget_entry(data, wt_key)
    used_rounds = int(entry.get("used_rounds") or 0)
    consecutive_rejects = max(0, int(entry.get("consecutive_rejects") or 0))
    base_budget = int(entry.get("base_budget") or HARD_BASE_REVIEW_BUDGET)
    pending_esc = bool(entry.get("pending_arch_escalation"))
    pending_reason = str(entry.get("pending_arch_reason") or "")
    pending_report = str(entry.get("pending_arch_report") or "")
    unlocks = [u for u in (entry.get("arch_ruling_unlocks") or []) if isinstance(u, dict)]
    consumed_unlocks = [u for u in unlocks if u.get("consumed")]

    if arch_ruling_file:
        ruling_path, ruling_sha, err = _validate_arch_ruling_file(arch_ruling_file, task=task)
        if ruling_path is None:
            return {
                "allowed": False,
                "exit_code": EXIT_ERROR,
                "outcome": "error",
                "reason": "invalid_arch_ruling_file",
                "next_action": err,
                "used_rounds": used_rounds,
                "consecutive_rejects": consecutive_rejects,
            }
        # 取消终身仅 1 次限制，但禁止拿同一份旧裁定文件重复解锁新一轮僵局
        if any(str(u.get("sha256") or "") == ruling_sha for u in consumed_unlocks):
            return {
                "allowed": False,
                "exit_code": EXIT_ESCALATE,
                "outcome": "escalate",
                "reason": "arch_ruling_already_consumed",
                "next_action": (
                    f"该裁定文件（{ruling_path}）已在历史核验中消费过，不能重复用于解锁新僵局；"
                    "请由 arch 出具新的裁定文件，或请用户拍板并改传 --user-ruling <评论链接>"
                ),
                "used_rounds": used_rounds,
                "consecutive_rejects": consecutive_rejects,
            }
        return {
            "allowed": True,
            "effective_max_rounds": 1,
            "used_rounds": used_rounds,
            "consecutive_rejects": 0,
            "base_budget": base_budget,
            "is_arch_ruling_run": True,
            "arch_ruling_path": ruling_path,
            "arch_ruling_sha256": ruling_sha,
            "user_ruling_url": "",
        }

    if user_ruling_url:
        clean_url, err = _validate_user_ruling_url(user_ruling_url)
        if not clean_url:
            return {
                "allowed": False,
                "exit_code": EXIT_ERROR,
                "outcome": "error",
                "reason": "invalid_user_ruling_url",
                "next_action": err,
                "used_rounds": used_rounds,
                "consecutive_rejects": consecutive_rejects,
            }
        if any(str(u.get("url") or "") == clean_url for u in consumed_unlocks):
            return {
                "allowed": False,
                "exit_code": EXIT_ESCALATE,
                "outcome": "escalate",
                "reason": "user_ruling_already_consumed",
                "next_action": (
                    f"用户拍板链接（{clean_url}）已用于历史解锁，不能重复复用；"
                    "若仍有分歧请向用户获取新的确认评论或请 arch 裁定"
                ),
                "used_rounds": used_rounds,
                "consecutive_rejects": consecutive_rejects,
            }
        return {
            "allowed": True,
            "effective_max_rounds": max(1, min(int(requested_max_rounds), base_budget)),
            "used_rounds": used_rounds,
            "consecutive_rejects": 0,
            "base_budget": base_budget,
            "is_arch_ruling_run": False,
            "arch_ruling_path": None,
            "arch_ruling_sha256": "",
            "user_ruling_url": clean_url,
        }

    if pending_esc:
        detail = f"（{pending_reason}；报告：{pending_report}）" if pending_reason else ""
        return {
            "allowed": False,
            "exit_code": EXIT_ESCALATE,
            "outcome": "escalate",
            "reason": "arch_escalation_ruling_required",
            "next_action": (
                f"该工作树（{wt_key}）上一轮评审已触发架构师升级{detail}，"
                "禁止跳过外部裁定或换 --stage-tag 继续重跑；请先由 arch 落盘裁定文件并传 --arch-ruling，"
                "或由用户拍板后传 --user-ruling <GitLab评论链接> 解锁"
            ),
            "used_rounds": used_rounds,
            "consecutive_rejects": consecutive_rejects,
        }

    remaining = base_budget - consecutive_rejects
    if remaining <= 0:
        return {
            "allowed": False,
            "exit_code": EXIT_ESCALATE,
            "outcome": "escalate",
            "reason": "review_budget_exhausted",
            "next_action": (
                f"该任务在此工作树（{wt_key}）已连续打回 {consecutive_rejects} 轮（达熔断上限 {base_budget} 轮），"
                "更换 --stage-tag 不能重置熔断；请由 arch 出具裁定文件并传 --arch-ruling，"
                "或由用户拍板后传 --user-ruling <GitLab评论链接> 解锁"
            ),
            "used_rounds": used_rounds,
            "consecutive_rejects": consecutive_rejects,
        }

    effective = max(1, min(int(requested_max_rounds), remaining))
    return {
        "allowed": True,
        "effective_max_rounds": effective,
        "used_rounds": used_rounds,
        "consecutive_rejects": consecutive_rejects,
        "base_budget": base_budget,
        "is_arch_ruling_run": False,
        "arch_ruling_path": None,
        "arch_ruling_sha256": "",
        "user_ruling_url": "",
    }


def record_review_budget_round(
    repo: str,
    task: str,
    worktree: str,
    *,
    stage_tag: str,
    run_dir: Path,
    head_sha: str,
    verdict: str,
    escalate: bool,
    escalation_reason: str,
    review_report: Path,
    arch_ruling_path: Optional[Path] = None,
    arch_ruling_sha256: str = "",
    user_ruling_url: str = "",
) -> tuple[int, int]:
    """落盘一轮评审结果并更新连续打回计数，返回 (累计评审次数, 当前连续打回次数)。

    - pass（且未触发升级）：连续打回立刻清零，后续测试返修不再背旧账；
    - unclear（且未触发升级）：解析异常或过渡文本截断，不扣连续打回也不消费裁定解锁；
    - needs_fix：连续打回 +1（若本轮携带外部裁定解锁，则从 0 起算为 1）。
    """
    data = _load_review_budget(repo, task)
    wt_key = _worktree_budget_key(worktree)
    entry = _get_worktree_budget_entry(data, wt_key)

    is_unclear_only = verdict == "unclear" and not escalate
    has_unlock = arch_ruling_path is not None or bool(user_ruling_url)

    if not is_unclear_only:
        entry["used_rounds"] = int(entry.get("used_rounds") or 0) + 1
        if has_unlock:
            entry["consecutive_rejects"] = 0
            entry["pending_arch_escalation"] = False
            entry["pending_arch_reason"] = ""
            entry["pending_arch_report"] = ""

        if verdict == "pass" and not escalate:
            entry["consecutive_rejects"] = 0
            entry["pending_arch_escalation"] = False
            entry["pending_arch_reason"] = ""
            entry["pending_arch_report"] = ""
        elif verdict == "needs_fix":
            entry["consecutive_rejects"] = int(entry.get("consecutive_rejects") or 0) + 1

        if escalate:
            entry["pending_arch_escalation"] = True
            entry["pending_arch_reason"] = escalation_reason
            entry["pending_arch_report"] = str(review_report)

        if arch_ruling_path is not None:
            entry["arch_ruling_unlocks"].append({
                "kind": "arch_ruling",
                "file": str(arch_ruling_path),
                "sha256": arch_ruling_sha256,
                "consumed": True,
                "consumed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "run_dir": str(run_dir),
                "head_sha": head_sha,
                "verdict": verdict,
            })
        elif user_ruling_url:
            entry["arch_ruling_unlocks"].append({
                "kind": "user_ruling",
                "url": user_ruling_url,
                "consumed": True,
                "consumed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "run_dir": str(run_dir),
                "head_sha": head_sha,
                "verdict": verdict,
            })

    entry["history"].append({
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "stage_tag": stage_tag,
        "run_dir": str(run_dir),
        "head_sha": head_sha,
        "verdict": verdict,
        "escalate": escalate,
        "arch_ruling_file": str(arch_ruling_path) if arch_ruling_path else "",
        "user_ruling_url": user_ruling_url,
    })
    _save_review_budget(repo, task, data)
    return int(entry["used_rounds"]), int(entry.get("consecutive_rejects") or 0)


# ---------- 运行时适配器（默认调用真实脚本，单测可注入替身） ----------

@dataclass
class LoopRunner:
    """封装外部命令调用，保持生产直调真实脚本且单测可控。"""

    herdr_bin: str = HC
    python_bin: str = sys.executable

    def _run(self, argv: Sequence[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)

    def current_scheduler_name(self) -> str:
        tid = HR.current_terminal_id()
        if not tid:
            return ""
        try:
            info = HR.get_terminal(tid, binary=self.herdr_bin, timeout=15)
            name = str(info.get("name") or "")
            return name if name.startswith("delivery-scheduler-") else ""
        except (HR.HerdrRuntimeError, ValueError):
            return ""

    def member_start(
        self,
        profile: str,
        *,
        task_label: str,
        cwd: str,
        exclude: Sequence[str] = (),
        keep_session: bool = False,
    ) -> dict[str, Any]:
        cmd = [
            self.python_bin,
            str(SCRIPTS_DIR / "member-start.py"),
            profile,
            "--task",
            task_label,
            "--cwd",
            cwd,
        ]
        for ex in exclude:
            if ex:
                cmd.extend(["--exclude", ex])
        if keep_session:
            cmd.append("--keep-session")
        res = self._run(cmd, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or res.stdout.strip() or f"member-start {profile} 失败")
        data = json.loads(res.stdout.strip().splitlines()[-1])
        if not isinstance(data, dict) or not data.get("name"):
            raise RuntimeError(f"member-start 返回异常：{res.stdout.strip()}")
        return data

    def agent_prompt(self, target: str, text: str) -> None:
        try:
            HR.send_text(target, text, binary=self.herdr_bin, timeout=60)
        except HR.HerdrRuntimeError as exc:
            raise RuntimeError(str(exc)) from exc

    def pane_close(self, pane_id: str) -> None:
        try:
            HR.close_terminal(pane_id, binary=self.herdr_bin, timeout=20)
        except HR.HerdrRuntimeError:
            pass

    def member_wait(self, target: str, *, repo: str, task: str) -> tuple[int, str]:
        cmd = [
            self.python_bin,
            str(SCRIPTS_DIR / "member-wait.py"),
            target,
            "--repo",
            repo,
            "--task",
            task,
        ]
        res = self._run(cmd, timeout=720)
        out = (res.stdout.strip() or res.stderr.strip())
        return res.returncode, out

    def member_settle(
        self,
        target: str,
        outfile: Path,
        *,
        min_reply_ts: Optional[float] = None,
    ) -> tuple[int, str]:
        cmd = [
            self.python_bin,
            str(SCRIPTS_DIR / "member-settle.py"),
            target,
            str(outfile),
        ]
        if min_reply_ts is not None:
            cmd.extend(["--min-reply-ts", f"{min_reply_ts:.3f}"])
        res = self._run(cmd, timeout=180)
        out = res.stdout if res.returncode == 0 else (res.stderr.strip() or res.stdout.strip())
        return res.returncode, out

    def semantic_lint(
        self,
        worktree: str,
        base: str,
        *,
        cache_file: Optional[Path] = None,
    ) -> tuple[int, dict[str, Any], str]:
        cmd = [
            self.python_bin,
            str(SCRIPTS_DIR / "semantic-lint.py"),
            "--repo",
            worktree,
            "--base",
            base,
            "--json",
        ]
        if cache_file is not None:
            cmd.extend(["--cache-file", str(cache_file)])
        res = self._run(cmd, timeout=180)
        raw = res.stdout.strip()
        try:
            report = json.loads(raw) if raw else {}
        except ValueError:
            report = {}
        return res.returncode, report, res.stderr.strip()

    def git(self, worktree: str, *args: str) -> subprocess.CompletedProcess[str]:
        return self._run(["git", "-C", worktree, *args], timeout=30)

    def state_set(self, repo: str, task: str, field_name: str, value: str) -> None:
        """同步更新 STATE 顶部进度，写失败不影响主闭环执行。"""
        state_file = Path(repo) / ".hwf/tmp" / task / "STATE.md"
        if not state_file.is_file():
            return
        cmd = [
            self.python_bin,
            str(SCRIPTS_DIR / "task-record.py"),
            "state-set",
            "--repo",
            repo,
            "--task",
            task,
            "--field",
            field_name,
            "--value",
            value[:150],
        ]
        self._run(cmd, timeout=30)


# ---------- 活跃闭环锁（防止 gitlab-inbox 在交棒空隙误触发自动清脑） ----------

class ActiveLoopGuard(AL.ActiveWorkGuard):
    """在 $HWF_STATE_DIR/active-loops/ 登记当前闭环进程，退出时删锁并保留短暂唤醒冷却期。"""

    def __init__(self, scheduler: str, task: str, stage_tag: str) -> None:
        super().__init__(
            kind="dev-review-loop",
            scheduler=scheduler,
            task=task,
            stage_tag=stage_tag,
            write_cooldown=True,
        )

    def __enter__(self) -> "ActiveLoopGuard":
        if not self.scheduler:
            return self
        super().__enter__()
        return self


# ---------- 提示词组装（长内容落盘，单条 prompt 始终极短） ----------

def _write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return path


def _build_initial_dev_prompt_file(
    path: Path,
    *,
    dispatch_file: Path,
    worktree: str,
    base: str,
    require_test_evidence: bool,
    arch_ruling_path: Optional[Path] = None,
    user_ruling_url: str = "",
) -> Path:
    evidence_note = (
        "- 本切片要求测试先行红/绿留证，请按 skill `test-first-evidence` 用 `test-evidence.py` 留存红/绿证据。\n"
        if require_test_evidence
        else "- 请交付可运行代码与真实有效的单元测试（禁止 mock 核心业务逻辑或永真断言凑绿灯），并跑通定向单测/lint/type-check。\n"
    )
    ruling_line = ""
    if arch_ruling_path is not None:
        ruling_line = f"- 架构师最终裁定文件（请严格按裁定一次修齐，不得擅自偏离）：`{arch_ruling_path}`\n"
    elif user_ruling_url:
        ruling_line = f"- 用户拍板依据（请按用户最新决定落实）：{user_ruling_url}\n"
    body = (
        f"# 开发任务（自动闭环入口）\n\n"
        f"- 原始需求与验收派活文件（请完整阅读）：`{dispatch_file}`\n"
        f"{ruling_line}"
        f"- 工作目录：`{worktree}`（基准分支：`{base}`）\n\n"
        f"## 交付与边界要求\n"
        f"{evidence_note}"
        f"- 完成后将全部有效改动提交到当前分支，确保 `git status` 干净（不要遗留未提交改动）。\n"
        f"- 若实际动手发现超范围越界、需改验收口径/对外接口契约、命中不可逆高危风险或存在有代价业务取舍，"
        f"请停止猜测并单独一行输出 `需要升级调度者：<一句原因>`。\n"
    )
    return _write_file(path, body)


def _build_dev_lint_fix_prompt_file(
    path: Path,
    *,
    lint_report: Mapping[str, Any],
    lint_json_path: Path,
    worktree: str,
    base: str,
) -> Path:
    body = (
        f"# semantic-lint 严重项自动返修\n\n"
        f"你的提交（基于 `{base}`）在进入代码评审前未通过 `semantic-lint.py` 预检。\n"
        f"- 完整 JSON 报告：`{lint_json_path}`\n"
        f"- 工作目录：`{worktree}`\n\n"
        f"{format_lint_feedback(lint_report)}\n\n"
        f"要求：修复全部严重项、重跑受影响单测与 lint/type-check、提交新 commit 并保证工作树干净；"
        f"若认为确属必须变更范围或业务取舍，单独一行输出 `需要升级调度者：<原因>`。\n"
    )
    return _write_file(path, body)


_UI_FILE_SUFFIXES = (".vue", ".css", ".scss", ".less", ".tsx", ".jsx")
_UI_TEST_PATH_RE = re.compile(
    r"(?:\.(?:spec|test|stories)\.[a-z]+$|(?:^|/)(?:__tests__|__mocks__|tests|e2e)/)",
    re.IGNORECASE,
)


def _detect_ui_design_audit_hint(worktree: str, base: str, changed_files: Sequence[str]) -> str:
    """当冻结 diff 含界面文件且目标仓库配置了本地设计预审脚本时，给 code-review 注入显式复跑要求。"""
    ui_files = [
        f for f in changed_files
        if f and not _UI_TEST_PATH_RE.search(f.replace("\\", "/"))
        and f.lower().endswith(_UI_FILE_SUFFIXES)
    ]
    if not ui_files:
        return ""
    pkg_path = Path(worktree) / "package.json"
    if not pkg_path.is_file():
        return ""
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
    if not isinstance(scripts, dict) or "audit:design-ai" not in scripts:
        return ""
    cmds: list[str] = []
    if "check:guard" in scripts:
        cmds.append("`pnpm check:guard`")
    cmds.append(f"`pnpm audit:design-ai --base {base}`")
    if "sync:design-tokens" in scripts:
        cmds.append("`pnpm sync:design-tokens --check`")
    return (
        f"- **界面设计规范独立复核（必做）**：本轮冻结 diff 含 {len(ui_files)} 个界面文件，"
        f"请对照仓库设计规范 skill 复核并独立执行 {'、'.join(cmds)}，不得仅凭开发自报结果放行。\n"
    )


def _build_review_prompt_file(
    path: Path,
    *,
    round_no: int,
    acceptance_file: Path,
    worktree: str,
    base: str,
    head_sha: str,
    changed_files: Sequence[str],
    dev_report_path: Optional[Path],
    lint_json_path: Path,
    lint_report: Mapping[str, Any],
    prev_sha: Optional[str] = None,
    prev_review_path: Optional[Path] = None,
    require_test_evidence: bool = False,
    arch_ruling_path: Optional[Path] = None,
    user_ruling_url: str = "",
) -> Path:
    if arch_ruling_path is not None:
        mode_title = "架构师裁定最终封闭核验（唯一 1 轮）"
    else:
        mode_title = "常规代码评审（第 1 轮）" if round_no == 1 else f"回改增量核验（第 {round_no} 轮）"
    files_md = "\n".join(f"- `{f}`" for f in changed_files[:80])
    if len(changed_files) > 80:
        files_md += f"\n- ...（共 {len(changed_files)} 个文件）"
    advisory_count = len(lint_report.get("advisory") or [])
    lint_line = (
        f"- `semantic-lint.py` 结果：`{lint_report.get('status', 'unknown')}`"
        f"（advisory 提示 {advisory_count} 条，报告路径：`{lint_json_path}`）\n"
    )
    extra = ""
    if round_no > 1 and prev_sha and prev_review_path:
        extra += (
            f"- 上次已审版本：`{prev_sha}` → 本次增量范围：`{prev_sha}..{head_sha}`\n"
            f"- 上次评审报告：`{prev_review_path}`（按 skill `scoped-code-review` 回改核验步骤只核对未过项关闭与增量回归，不翻旧账新挑刺）\n"
        )
    if dev_report_path and dev_report_path.is_file():
        extra += f"- 开发者本轮交付说明：`{dev_report_path}`\n"
    design_hint = _detect_ui_design_audit_hint(worktree, base, changed_files)
    if design_hint:
        extra += design_hint
    if require_test_evidence:
        extra += "- 本切片要求核对 `test-evidence.py` 先红后绿留证（按 skill `test-first-evidence`）。\n"
    if arch_ruling_path is not None:
        extra += (
            f"- **架构师最终裁定文件**：`{arch_ruling_path}`\n"
            "- **封闭核验硬约束**：本轮按架构师裁定执行封闭核验，仅核对裁定点名项是否已落实且未引入新的必现严重回归，"
            "严禁推翻裁定或追加任何新阻断项。\n"
        )
    elif user_ruling_url:
        extra += f"- **用户拍板依据**：{user_ruling_url}（请按用户最新拍板口径核验，不再沿用已被推翻的旧争议）\n"

    decision_line = (
        "- 另附一行：`是否碰到关键决定 / 方案取舍 / 验收口径：是/否 + 依据`\n"
        if (round_no > 1 or arch_ruling_path is not None)
        else ""
    )
    body = (
        f"# {mode_title}\n\n"
        f"请按 skill `scoped-code-review` 执行独立代码评审：\n"
        f"- 原始已确认验收标准与派活文件（请逐条核对）：`{acceptance_file}`\n"
        f"- 工作目录：`{worktree}`\n"
        f"- 冻结版本：`{base}...{head_sha}`（当前 HEAD：`{head_sha}`）\n"
        f"{lint_line}"
        f"{extra}\n"
        f"## 变更文件列表\n{files_md}\n\n"
        f"## 必须输出格式（供自动闭环判定）\n"
        f"- 第一优先严查逻辑漏洞、主流程回归与**单元测试真实性**（是否真测业务行为而非 mock 核心逻辑凑绿灯）。\n"
        f"- 结尾单独一行输出：`常规评审通过` 或 `常规评审需修改`\n"
        f"- 紧跟一行输出：`是否需要升级架构师（越界/违背决策/不可逆风险）：是/否 + 理由`\n"
        f"{decision_line}"
    )
    return _write_file(path, body)


def _build_dev_review_fix_prompt_file(
    path: Path,
    *,
    round_no: int,
    review_report_path: Path,
    worktree: str,
    base: str,
) -> Path:
    body = (
        f"# 代码评审打回自动返修（第 {round_no} 轮）\n\n"
        f"独立 `code-review` 审出阻断项，请阅读完整评审意见并单趟闭环修齐：\n"
        f"- 评审报告：`{review_report_path}`\n"
        f"- 工作目录：`{worktree}`（基准分支：`{base}`）\n\n"
        f"## 要求\n"
        f"- 沿完整调用链一次修齐全部阻断项，并补齐/跑通真实有效的单元测试、lint/type-check 与仓库要求的前置工程/设计门禁。\n"
        f"- 提交干净 commit（确保 `git status` 无未提交残留），回复中列出新 commit SHA 与逐项修复说明。\n"
        f"- 若修复会推翻架构决定、改变已确认验收口径或存在无法自行拍板的业务取舍，"
        f"请停止修改并单独一行输出 `需要升级调度者：<一句原因>`。\n"
    )
    return _write_file(path, body)


def _build_dirty_nudge_prompt_file(path: Path, *, worktree: str, dirty_lines: Sequence[str]) -> Path:
    preview = "\n".join(f"  {line}" for line in dirty_lines[:30])
    body = (
        f"# 请提交未提交改动以冻结评审版本\n\n"
        f"检测到工作目录 `{worktree}` 仍有未提交改动，无法基于干净 HEAD 运行 `semantic-lint.py` 与冻结代码评审：\n"
        f"```\n{preview}\n```\n\n"
        f"请核对这些文件：有效代码与测试请提交为干净 commit，无用临时文件请清理，确保 `git status` 干净后回复确认。\n"
    )
    return _write_file(path, body)


# ---------- 闭环核心调度 ----------

@dataclass
class LoopConfig:
    repo: str
    task: str
    worktree: str
    base: str
    dev_role: str = "dev"
    review_role: str = DEFAULT_REVIEW_ROLE
    dispatch_file: Optional[str] = None
    acceptance_file: Optional[str] = None
    dev_member: Optional[str] = None
    skip_initial_dev: bool = False
    max_lint_retries: int = DEFAULT_MAX_LINT_RETRIES
    max_review_rounds: int = DEFAULT_MAX_REVIEW_ROUNDS
    max_wait_chunks: int = DEFAULT_MAX_WAIT_CHUNKS
    stage_tag: Optional[str] = None
    require_test_evidence: bool = False
    release_mode: str = "auto"
    arch_ruling_file: Optional[str] = None
    user_ruling_url: Optional[str] = None


def _resolve_release_context(cfg: LoopConfig) -> tuple[str, str]:
    """判断本任务是否为一起上线（shared）子单，返回 (mode, target_release_branch)。

    - 显式传入 --release-mode shared 时直接返回 shared；
    - 默认 auto 时自动读取本地 gitlab-inbox.json / split-plans.json，
      让既有子单调度者无需改参数也能收到准确的下一步提示。
    """
    explicit = str(cfg.release_mode or "auto").strip().lower()
    if explicit == "shared":
        return "shared", cfg.base
    if explicit in ("standard", "independent"):
        return "standard", ""

    repo_real = Path(cfg.repo).resolve()
    task_iid_match = re.search(r"-(\d+)$", str(cfg.task or "").strip())
    task_iid = task_iid_match.group(1) if task_iid_match else ""

    def _step_requires_develop(parent_task: str, child_iid: str, progress_file: Optional[Path] = None) -> bool:
        pf = progress_file or (repo_real / ".hwf" / "tmp" / parent_task / "progress.json")
        if not pf.is_file():
            return False
        try:
            plan = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        for step in (plan.get("steps") or []) if isinstance(plan, dict) else []:
            if isinstance(step, Mapping) and str(step.get("child") or "") == child_iid:
                return bool(step.get("deploy_develop"))
        return False

    inbox_path = state_dir() / "gitlab-inbox.json"
    if inbox_path.is_file():
        try:
            origins = json.loads(inbox_path.read_text(encoding="utf-8")).get("origins", {})
        except (OSError, ValueError):
            origins = {}
        if isinstance(origins, dict):
            for origin in origins.values():
                if not isinstance(origin, Mapping) or not origin.get("is_subtask"):
                    continue
                if str(origin.get("release_mode") or "").lower() != "shared":
                    continue
                orig_repo = origin.get("repo")
                if not orig_repo or Path(str(orig_repo)).resolve() != repo_real:
                    continue
                project = str(origin.get("project") or "")
                iid = str(origin.get("iid") or "")
                expected_task = f"{project.replace('/', '-')}-{iid}" if project and iid else ""
                if (expected_task and expected_task == cfg.task) or (task_iid and iid == task_iid):
                    parent_task = str(origin.get("parent_task") or "")
                    if parent_task and _step_requires_develop(parent_task, iid):
                        return "standard", ""
                    parent_iid = origin.get("parent_iid")
                    return "shared", (f"release-{parent_iid}" if parent_iid else cfg.base)

    reg_path = state_dir() / "split-plans.json"
    if reg_path.is_file() and task_iid:
        try:
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            reg = {}
        if isinstance(reg, dict):
            for item in reg.values():
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("release_mode") or "").lower() != "shared":
                    continue
                item_repo = item.get("repo")
                if not item_repo or Path(str(item_repo)).resolve() != repo_real:
                    continue
                raw_pf = str(item.get("progress_file") or item.get("progress_path") or "").strip()
                if not raw_pf:
                    continue
                pf = Path(raw_pf)
                if not pf.is_file():
                    continue
                try:
                    plan = json.loads(pf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                for step in (plan.get("steps") or []) if isinstance(plan, dict) else []:
                    if isinstance(step, Mapping) and str(step.get("child") or "") == task_iid:
                        if step.get("deploy_develop"):
                            return "standard", ""
                        parent_iid = item.get("iid")
                        return "shared", (f"release-{parent_iid}" if parent_iid else cfg.base)

    return "standard", ""


@dataclass
class LoopResult:
    exit_code: int
    outcome: str  # "approved" | "escalate" | "need_user" | "error"
    reason: str
    next_action: str
    run_dir: str
    base: str
    final_sha: str = ""
    dev_member: str = ""
    review_member: str = ""
    changed_files: list[str] = field(default_factory=list)
    lint_attempts: int = 0
    lint_status: str = ""
    review_rounds: int = 0
    artifacts: dict[str, Any] = field(default_factory=dict)
    peer_chat_count: int = 0
    peer_chat_escalated: int = 0
    peer_chat_file: Optional[str] = None
    worktree: str = ""
    stage_tag: str = ""
    arch_ruling_file: Optional[str] = None
    user_ruling_url: Optional[str] = None
    cumulative_review_rounds: int = 0
    consecutive_rejects: int = 0
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "outcome": self.outcome,
            "reason": self.reason,
            "next_action": self.next_action,
            "run_dir": self.run_dir,
            "base": self.base,
            "worktree": self.worktree,
            "stage_tag": self.stage_tag,
            "final_sha": self.final_sha,
            "dev_member": self.dev_member,
            "review_member": self.review_member,
            "changed_files": self.changed_files,
            "lint_attempts": self.lint_attempts,
            "lint_status": self.lint_status,
            "review_rounds": self.review_rounds,
            "cumulative_review_rounds": self.cumulative_review_rounds,
            "consecutive_rejects": self.consecutive_rejects,
            "arch_ruling_file": self.arch_ruling_file,
            "user_ruling_url": self.user_ruling_url,
            "finished_at": self.finished_at,
            "artifacts": self.artifacts,
            "peer_chat_count": self.peer_chat_count,
            "peer_chat_escalated": self.peer_chat_escalated,
            "peer_chat_file": self.peer_chat_file,
        }


def _git_head_and_files(runner: LoopRunner, worktree: str, base: str) -> tuple[str, list[str]]:
    head_res = runner.git(worktree, "rev-parse", "HEAD")
    if head_res.returncode != 0:
        raise RuntimeError(f"读取 worktree HEAD 失败：{head_res.stderr.strip()}")
    sha = head_res.stdout.strip()
    diff_res = runner.git(worktree, "diff", "--name-only", f"{base}...HEAD")
    if diff_res.returncode != 0:
        raise RuntimeError(f"计算 git diff {base}...HEAD 失败：{diff_res.stderr.strip()}")
    files = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
    return sha, files


def _git_dirty_lines(runner: LoopRunner, worktree: str) -> list[str]:
    res = runner.git(worktree, "status", "--porcelain")
    if res.returncode != 0:
        raise RuntimeError(f"检查 git status 失败：{res.stderr.strip()}")
    return filter_dirty_status_lines(res.stdout)


def _call_member_settle(
    runner: LoopRunner,
    target: str,
    outfile: Path,
    min_reply_ts: Optional[float],
) -> tuple[int, str]:
    sig = inspect.signature(runner.member_settle)
    if "min_reply_ts" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return runner.member_settle(target, outfile, min_reply_ts=min_reply_ts)
    return runner.member_settle(target, outfile)


def _wait_member_settled(runner: LoopRunner, target: str, cfg: LoopConfig) -> bool:
    """续挂等待成员回到空闲（含 agy 后台命令跑完）；等满上限、卡住或需用户处理时返回 False。"""
    for _ in range(max(cfg.max_wait_chunks, 1)):
        wait_code, _ = runner.member_wait(target, repo=cfg.repo, task=cfg.task)
        if wait_code == 0:
            return True
        if wait_code != 3:
            return False
    return False


def _call_semantic_lint(
    runner: LoopRunner,
    worktree: str,
    base: str,
    cache_file: Optional[Path],
) -> tuple[int, dict[str, Any], str]:
    sig = inspect.signature(runner.semantic_lint)
    if "cache_file" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return runner.semantic_lint(worktree, base, cache_file=cache_file)
    return runner.semantic_lint(worktree, base)


def _execute_member_turn(
    runner: LoopRunner,
    *,
    role: str,
    member_info: dict[str, Any],
    prompt_file: Path,
    short_directive: str,
    outfile: Path,
    cfg: LoopConfig,
    exclude: Sequence[str] = (),
    task_label: str = "",
    require_markdown: bool = False,
) -> tuple[int, str, dict[str, Any], str]:
    """向成员发送紧凑派活指令、循环等待并收取原文；断网卡死自动换新会话兜底 1 次。

    返回 (status_code, reason_text, latest_member_info, settled_markdown_text)。
    status_code ∈ {EXIT_OK, EXIT_ESCALATE, EXIT_NEED_USER, EXIT_ERROR}。
    当 require_markdown=True 且 member-settle 仍退回 format: screen 时拒绝盲解截屏并返回 EXIT_ESCALATE。
    """
    current_member = dict(member_info)
    stuck_recoveries = 0
    prompt_text = f"{short_directive}\n完整指令与上下文见：{prompt_file}"

    while True:
        target = str(current_member["name"])
        prompt_sent_ts = time.time()
        runner.agent_prompt(target, prompt_text)

        chunks = 0
        settle_retries = 0
        while True:
            wait_code, wait_msg = runner.member_wait(target, repo=cfg.repo, task=cfg.task)
            if wait_code == 0:
                settle_code, settle_out = _call_member_settle(runner, target, outfile, prompt_sent_ts)
                if settle_code != 0:
                    return EXIT_ERROR, f"member-settle {target} 失败：{settle_out}", current_member, ""
                parsed = parse_settle_stdout(settle_out)
                if parsed["second_status"] == "blocked":
                    return (
                        EXIT_NEED_USER,
                        f"{target} 处于 blocked 交互阻塞态，需要人工查看处理（详见 {outfile}）",
                        current_member,
                        outfile.read_text(encoding="utf-8") if outfile.is_file() else settle_out,
                    )
                is_screen_fallback = parsed["format"] == "screen"
                if (parsed["finished"] and not (require_markdown and is_screen_fallback)) or settle_retries >= MAX_SETTLE_RETRIES:
                    if not parsed["finished"]:
                        return (
                            EXIT_ESCALATE,
                            f"{target} 多次收稿仍未稳定（{parsed['first_status']} -> {parsed['second_status']}），请核对屏幕",
                            current_member,
                            outfile.read_text(encoding="utf-8") if outfile.is_file() else settle_out,
                        )
                    if require_markdown and is_screen_fallback:
                        return (
                            EXIT_ESCALATE,
                            f"screen_fallback:{target} 收稿退回折行截屏（format: screen），禁止拿残缺或旧轮屏幕解析评审结论，请核对会话文件或查看 {outfile}.screen",
                            current_member,
                            "",
                        )
                    content = outfile.read_text(encoding="utf-8") if outfile.is_file() else ""
                    return EXIT_OK, "", current_member, content
                settle_retries += 1
                continue

            if wait_code == 3:
                chunks += 1
                if chunks >= cfg.max_wait_chunks:
                    return (
                        EXIT_ESCALATE,
                        f"{target} 持续运行超过 {cfg.max_wait_chunks * 10} 分钟仍未结束，请调度者查看进展",
                        current_member,
                        "",
                    )
                continue

            if wait_code == 4:
                # 断网/连接挂死：按协议关闭旧窗格、重新领取同角色新会话并重投原派活，最多自动恢复 1 次
                if stuck_recoveries >= MAX_STUCK_RECOVERIES:
                    return (
                        EXIT_ESCALATE,
                        f"{target} 连续卡住且自动换会话后再次卡住：{wait_msg}",
                        current_member,
                        "",
                    )
                stuck_recoveries += 1
                pane_id = str(current_member.get("pane_id") or "")
                if pane_id:
                    runner.pane_close(pane_id)
                current_member = runner.member_start(
                    role,
                    task_label=task_label or f"{cfg.task}-{role}",
                    cwd=cfg.worktree,
                    exclude=exclude,
                    keep_session=False,
                )
                break  # 跳出内层等待循环，向新会话重新发 prompt

            if wait_code == 5:
                return EXIT_NEED_USER, wait_msg or f"{target} 卡住且需要用户处理", current_member, ""

            return EXIT_ERROR, wait_msg or f"等待 {target} 失败（退出码 {wait_code}）", current_member, ""


def run_loop(cfg: LoopConfig, runner: Optional[LoopRunner] = None) -> LoopResult:
    """执行 dev ↔ semantic-lint ↔ code-review 受控自动闭环。"""
    active_runner = runner or LoopRunner()
    stage_tag = (
        _sanitize_tag(cfg.stage_tag)
        if cfg.stage_tag
        else derive_stage_tag(cfg.worktree, cfg.dev_role, cfg.task)
    )
    wt_real = _worktree_budget_key(cfg.worktree) if cfg.worktree else ""
    loop_root = Path(cfg.repo) / ".hwf/tmp" / cfg.task / f"loop-{stage_tag}"
    run_dir = next_run_dir(loop_root)
    lint_cache_file = Path(cfg.repo) / ".hwf/tmp" / cfg.task / "semantic-lint-cache.json"

    artifacts: dict[str, Any] = {"dev_reports": [], "lint_reports": [], "review_reports": []}
    dev_member: Optional[dict[str, Any]] = (
        {"name": cfg.dev_member, "pane_id": ""} if cfg.dev_member else None
    )
    review_member: Optional[dict[str, Any]] = None
    final_sha = ""
    changed_files: list[str] = []
    lint_attempts = 0
    lint_status = ""
    review_rounds = 0
    cumulative_review_rounds = 0
    consecutive_rejects = 0
    arch_ruling_path: Optional[Path] = None
    arch_ruling_sha256 = ""
    user_ruling_url = ""

    def finalize(exit_code: int, outcome: str, reason: str, next_action: str) -> LoopResult:
        peer_total, peer_esc, peer_file = count_peer_chat_entries(cfg.repo, cfg.task)
        res = LoopResult(
            exit_code=exit_code,
            outcome=outcome,
            reason=reason,
            next_action=next_action,
            run_dir=str(run_dir),
            base=cfg.base,
            worktree=wt_real,
            stage_tag=stage_tag,
            final_sha=final_sha,
            dev_member=str((dev_member or {}).get("name") or ""),
            review_member=str((review_member or {}).get("name") or ""),
            changed_files=changed_files,
            lint_attempts=lint_attempts,
            lint_status=lint_status,
            review_rounds=review_rounds,
            cumulative_review_rounds=cumulative_review_rounds,
            consecutive_rejects=consecutive_rejects,
            arch_ruling_file=str(arch_ruling_path) if arch_ruling_path else None,
            user_ruling_url=user_ruling_url or None,
            finished_at=time.time(),
            artifacts=artifacts,
            peer_chat_count=peer_total,
            peer_chat_escalated=peer_esc,
            peer_chat_file=peer_file,
        )
        _write_summary_files(loop_root, run_dir, res)
        if outcome == "approved":
            active_runner.state_set(
                cfg.repo,
                cfg.task,
                "当前阶段",
                f"dev-review 闭环通过（{final_sha[:8]}，共 {review_rounds} 轮评审）",
            )
        elif outcome == "escalate":
            active_runner.state_set(
                cfg.repo,
                cfg.task,
                "当前阶段",
                f"dev-review 闭环升级待协调（{reason}）",
            )
        return res

    # 校验基础前提
    if not Path(cfg.worktree).is_dir():
        return finalize(EXIT_ERROR, "error", "worktree_missing", f"worktree 不存在：{cfg.worktree}")
    base_check = active_runner.git(cfg.worktree, "rev-parse", "--verify", cfg.base)
    if base_check.returncode != 0:
        return finalize(EXIT_ERROR, "error", "invalid_base_ref", f"基准分支不可用：{cfg.base}")

    dispatch_path = Path(cfg.dispatch_file).resolve() if cfg.dispatch_file else None
    acceptance_path = Path(cfg.acceptance_file).resolve() if cfg.acceptance_file else dispatch_path
    if not cfg.skip_initial_dev and (dispatch_path is None or not dispatch_path.is_file()):
        return finalize(EXIT_ERROR, "error", "dispatch_file_missing", "未跳过首次开发时必须提供存在的 --dispatch-file")
    if acceptance_path is None or not acceptance_path.is_file():
        return finalize(
            EXIT_ERROR,
            "error",
            "acceptance_file_missing",
            "必须提供存在的 --acceptance-file（或 --dispatch-file）以向评审传递原始验收口径",
        )

    budget_check = evaluate_review_budget(
        cfg.repo,
        cfg.task,
        cfg.worktree,
        cfg.max_review_rounds,
        cfg.arch_ruling_file,
        cfg.user_ruling_url,
    )
    cumulative_review_rounds = int(budget_check.get("used_rounds") or 0)
    consecutive_rejects = int(budget_check.get("consecutive_rejects") or 0)
    if not budget_check["allowed"]:
        return finalize(
            int(budget_check["exit_code"]),
            str(budget_check["outcome"]),
            str(budget_check["reason"]),
            str(budget_check["next_action"]),
        )
    effective_max_review_rounds = int(budget_check["effective_max_rounds"])
    arch_ruling_path = budget_check.get("arch_ruling_path")
    arch_ruling_sha256 = str(budget_check.get("arch_ruling_sha256") or "")
    user_ruling_url = str(budget_check.get("user_ruling_url") or "")

    scheduler_name = active_runner.current_scheduler_name()

    def ensure_dev_member(keep_session: bool) -> dict[str, Any]:
        nonlocal dev_member
        exclude = [str(review_member["name"])] if review_member and review_member.get("name") else []
        if dev_member and dev_member.get("name") and keep_session and dev_member.get("pane_id"):
            return dev_member
        claimed = active_runner.member_start(
            cfg.dev_role,
            task_label=f"{cfg.task}-{stage_tag}开发",
            cwd=cfg.worktree,
            exclude=exclude,
            keep_session=keep_session,
        )
        dev_member = claimed
        return claimed

    def ensure_review_member(round_no: int) -> dict[str, Any]:
        nonlocal review_member
        exclude = [str(dev_member["name"])] if dev_member and dev_member.get("name") else []
        claimed = active_runner.member_start(
            cfg.review_role,
            task_label=f"{cfg.task}-{stage_tag}评审",
            cwd=cfg.worktree,
            exclude=exclude,
            keep_session=round_no > 1 and review_member is not None,
        )
        # 二重独立性硬校验：绝不允许作者与审者共用窗格或同名成员
        if dev_member:
            dev_pane = str(dev_member.get("pane_id") or "")
            rev_pane = str(claimed.get("pane_id") or "")
            if (dev_pane and rev_pane and dev_pane == rev_pane) or claimed.get("name") == dev_member.get("name"):
                raise RuntimeError(
                    f"独立性硬校验失败：评审成员 {claimed.get('name')}({rev_pane}) 与开发成员 "
                    f"{dev_member.get('name')}({dev_pane}) 重合"
                )
        review_member = claimed
        return claimed

    def ensure_clean_and_lint(round_no: int) -> Optional[LoopResult]:
        """校验工作树干净、存在非空 diff 并通过 semantic-lint（critical 失败自动退回 dev 自修）。"""
        nonlocal final_sha, changed_files, lint_attempts, lint_status, dev_member
        dirty_nudged = False
        local_lint_retries = 0

        while True:
            dirty = _git_dirty_lines(active_runner, cfg.worktree)
            if dirty:
                if dirty_nudged:
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "dirty_worktree",
                        f"工作目录仍有未提交改动（{len(dirty)} 项），请调度者核对并让 dev 清理提交后再审",
                    )
                dirty_nudged = True
                dev_m = ensure_dev_member(keep_session=dev_member is not None)
                pfile = _build_dirty_nudge_prompt_file(
                    run_dir / f"prompt-dev-clean-r{round_no}.md",
                    worktree=cfg.worktree,
                    dirty_lines=dirty,
                )
                out_p = run_dir / f"dev-clean-r{round_no}.md"
                code, reason, updated, reply = _execute_member_turn(
                    active_runner,
                    role=cfg.dev_role,
                    member_info=dev_m,
                    prompt_file=pfile,
                    short_directive="工作树存在未提交改动，请按以下指引核对并提交干净 commit。",
                    outfile=out_p,
                    cfg=cfg,
                    exclude=[str(review_member["name"])] if review_member else (),
                    task_label=f"{cfg.task}-{stage_tag}开发",
                )
                dev_member = updated
                artifacts["dev_reports"].append(str(out_p))
                if code != EXIT_OK:
                    outcome = "need_user" if code == EXIT_NEED_USER else ("error" if code == EXIT_ERROR else "escalate")
                    return finalize(code, outcome, "dev_clean_failed", reason)
                esc, esc_detail = parse_dev_escalation(reply)
                if esc:
                    return finalize(EXIT_ESCALATE, "escalate", "dev_escalated", f"dev 主动升级调度者：{esc_detail}")
                continue

            final_sha, changed_files = _git_head_and_files(active_runner, cfg.worktree, cfg.base)
            if not changed_files:
                return finalize(
                    EXIT_ESCALATE,
                    "escalate",
                    "empty_diff",
                    f"分支 {cfg.base}...HEAD（{final_sha[:8]}）没有任何代码改动，请调度者核对开发产物",
                )

            lint_attempts += 1
            active_runner.state_set(
                cfg.repo,
                cfg.task,
                "当前阶段",
                f"dev-review 闭环：semantic-lint 预检（第 {lint_attempts} 次）",
            )
            lcode, lreport, lerr = _call_semantic_lint(active_runner, cfg.worktree, cfg.base, lint_cache_file)
            lint_json_path = run_dir / f"semantic-lint-r{round_no}-a{local_lint_retries + 1}.json"
            _write_file(lint_json_path, json.dumps(lreport or {"stderr": lerr, "exit_code": lcode}, ensure_ascii=False, indent=2))
            artifacts["lint_reports"].append(str(lint_json_path))
            lint_status = str(lreport.get("status") or ("critical_failed" if lcode == 2 else "unknown"))

            if lcode == 0:
                artifacts["latest_lint_json"] = str(lint_json_path)
                artifacts["latest_lint_report"] = lreport
                return None

            if lcode == 2:
                if local_lint_retries >= cfg.max_lint_retries:
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "semantic_lint_failed",
                        f"semantic-lint 严重项经 {cfg.max_lint_retries} 轮自动返修仍未通过，详见 {lint_json_path}",
                    )
                local_lint_retries += 1
                dev_m = ensure_dev_member(keep_session=dev_member is not None)
                active_runner.state_set(
                    cfg.repo,
                    cfg.task,
                    "当前阶段",
                    f"dev-review 闭环：lint 报红返修中（第 {local_lint_retries} 次，{dev_m['name']}）",
                )
                pfile = _build_dev_lint_fix_prompt_file(
                    run_dir / f"prompt-dev-lint-r{round_no}-a{local_lint_retries}.md",
                    lint_report=lreport,
                    lint_json_path=lint_json_path,
                    worktree=cfg.worktree,
                    base=cfg.base,
                )
                out_p = run_dir / f"dev-lint-fix-r{round_no}-a{local_lint_retries}.md"
                code, reason, updated, reply = _execute_member_turn(
                    active_runner,
                    role=cfg.dev_role,
                    member_info=dev_m,
                    prompt_file=pfile,
                    short_directive="semantic-lint 命中严重红线项，请按清单修复、重跑测试并提交干净 commit。",
                    outfile=out_p,
                    cfg=cfg,
                    exclude=[str(review_member["name"])] if review_member else (),
                    task_label=f"{cfg.task}-{stage_tag}开发",
                )
                dev_member = updated
                artifacts["dev_reports"].append(str(out_p))
                if code != EXIT_OK:
                    outcome = "need_user" if code == EXIT_NEED_USER else ("error" if code == EXIT_ERROR else "escalate")
                    return finalize(code, outcome, "dev_lint_fix_failed", reason)
                esc, esc_detail = parse_dev_escalation(reply)
                if esc:
                    return finalize(EXIT_ESCALATE, "escalate", "dev_escalated", f"dev 主动升级调度者：{esc_detail}")
                continue

            return finalize(
                EXIT_ERROR,
                "error",
                "semantic_lint_error",
                f"semantic-lint 执行异常（退出码 {lcode}）：{lerr or lint_json_path}",
            )

    with ActiveLoopGuard(scheduler_name, cfg.task, stage_tag):
        try:
            # 阶段 A：首次开发（除非 --skip-initial-dev）
            latest_dev_report: Optional[Path] = None
            if not cfg.skip_initial_dev:
                assert dispatch_path is not None
                dev_m = ensure_dev_member(keep_session=False)
                active_runner.state_set(
                    cfg.repo,
                    cfg.task,
                    "当前阶段",
                    f"dev-review 闭环：开发中（{dev_m['name']}）",
                )
                pfile = _build_initial_dev_prompt_file(
                    run_dir / "prompt-dev-r1.md",
                    dispatch_file=dispatch_path,
                    worktree=cfg.worktree,
                    base=cfg.base,
                    require_test_evidence=cfg.require_test_evidence,
                    arch_ruling_path=arch_ruling_path,
                    user_ruling_url=user_ruling_url,
                )
                out_p = run_dir / "dev-r1.md"
                code, reason, updated, reply = _execute_member_turn(
                    active_runner,
                    role=cfg.dev_role,
                    member_info=dev_m,
                    prompt_file=pfile,
                    short_directive="请按派活文件在目标 worktree 完成开发、真实单元测试与干净 commit。",
                    outfile=out_p,
                    cfg=cfg,
                    task_label=f"{cfg.task}-{stage_tag}开发",
                )
                dev_member = updated
                latest_dev_report = out_p
                artifacts["dev_reports"].append(str(out_p))
                if code != EXIT_OK:
                    outcome = "need_user" if code == EXIT_NEED_USER else ("error" if code == EXIT_ERROR else "escalate")
                    return finalize(code, outcome, "dev_initial_failed", reason)
                esc, esc_detail = parse_dev_escalation(reply)
                if esc:
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "dev_escalated",
                        f"dev 主动请求升级调度者：{esc_detail}（详见 {out_p}）",
                    )

            # 阶段 B + C：lint 预检 + 独立 code-review + 自动打回回改循环
            prev_reviewed_sha: Optional[str] = None
            prev_review_path: Optional[Path] = None

            for round_no in range(1, effective_max_review_rounds + 1):
                stopped = ensure_clean_and_lint(round_no)
                if stopped is not None:
                    return stopped

                review_rounds = round_no
                rev_m = ensure_review_member(round_no)
                active_runner.state_set(
                    cfg.repo,
                    cfg.task,
                    "当前阶段",
                    f"dev-review 闭环：代码评审中（第 {round_no}/{effective_max_review_rounds} 轮，{rev_m['name']}）",
                )
                rev_prompt = _build_review_prompt_file(
                    run_dir / f"prompt-review-r{round_no}.md",
                    round_no=round_no,
                    acceptance_file=acceptance_path,
                    worktree=cfg.worktree,
                    base=cfg.base,
                    head_sha=final_sha,
                    changed_files=changed_files,
                    dev_report_path=latest_dev_report,
                    lint_json_path=Path(str(artifacts["latest_lint_json"])),
                    lint_report=artifacts.get("latest_lint_report") or {},
                    prev_sha=prev_reviewed_sha,
                    prev_review_path=prev_review_path,
                    require_test_evidence=cfg.require_test_evidence,
                    arch_ruling_path=arch_ruling_path,
                    user_ruling_url=user_ruling_url,
                )
                rev_out = run_dir / f"review-r{round_no}.md"
                directive = (
                    f"请按架构师最终裁定（{arch_ruling_path}）对 {cfg.base}...{final_sha[:8]} 执行唯一 1 轮封闭核验，"
                    "严格按输出契约写明结论行与是否升级架构师。"
                    if arch_ruling_path is not None
                    else (
                        f"请对 {cfg.base}...{final_sha[:8]} 执行第 {round_no} 轮独立代码评审，"
                        "严格按输出契约写明结论行与是否升级架构师。"
                    )
                )
                code, reason, updated_rev, rev_text = _execute_member_turn(
                    active_runner,
                    role=cfg.review_role,
                    member_info=rev_m,
                    prompt_file=rev_prompt,
                    short_directive=directive,
                    outfile=rev_out,
                    cfg=cfg,
                    exclude=[str(dev_member["name"])] if dev_member else (),
                    task_label=f"{cfg.task}-{stage_tag}评审",
                    require_markdown=True,
                )
                review_member = updated_rev
                artifacts["review_reports"].append(str(rev_out))
                if code != EXIT_OK:
                    outcome = "need_user" if code == EXIT_NEED_USER else ("error" if code == EXIT_ERROR else "escalate")
                    if reason.startswith("screen_fallback:"):
                        return finalize(code, outcome, "review_settle_screen_fallback", reason[len("screen_fallback:"):])
                    return finalize(code, outcome, "review_turn_failed", reason)

                parsed_rev = parse_review_result(rev_text)
                # 防 #552/#583 过渡文本提前收稿：若评审未输出结论行且未标升级，先原地再等（含后台命令跑完）并重收一次
                if parsed_rev["verdict"] == "unclear" and not parsed_rev["escalate"]:
                    reviewer_name = str(review_member["name"])
                    for _ in range(MAX_UNCLEAR_RECHECK_RETRIES):
                        if not _wait_member_settled(active_runner, reviewer_name, cfg):
                            break
                        recheck_code, recheck_out = _call_member_settle(
                            active_runner,
                            reviewer_name,
                            rev_out,
                            None,
                        )
                        if recheck_code != 0:
                            break
                        recheck_parsed = parse_settle_stdout(recheck_out)
                        if recheck_parsed["finished"] and recheck_parsed["format"] != "screen":
                            new_text = rev_out.read_text(encoding="utf-8") if rev_out.is_file() else ""
                            if new_text and new_text != rev_text:
                                rev_text = new_text
                                parsed_rev = parse_review_result(rev_text)
                                break

                # 复检后仍无结论行：向同一评审补发一次单行追问，免得为一句结论重跑整轮或叫醒调度者
                if parsed_rev["verdict"] == "unclear" and not parsed_rev["escalate"]:
                    reviewer_name = str(review_member["name"])
                    nudge_out = run_dir / f"review-r{round_no}-verdict.md"
                    nudge_sent_ts = time.time()
                    try:
                        active_runner.agent_prompt(reviewer_name, UNCLEAR_VERDICT_NUDGE)
                        nudged = _wait_member_settled(active_runner, reviewer_name, cfg)
                    except RuntimeError:
                        nudged = False
                    if nudged:
                        nudge_code, nudge_stdout = _call_member_settle(
                            active_runner,
                            reviewer_name,
                            nudge_out,
                            nudge_sent_ts,
                        )
                        nudge_parsed = parse_settle_stdout(nudge_stdout) if nudge_code == 0 else None
                        if nudge_parsed and nudge_parsed["finished"] and nudge_parsed["format"] != "screen":
                            nudge_text = nudge_out.read_text(encoding="utf-8") if nudge_out.is_file() else ""
                            # 追问回复只补结论，原评审正文留在 rev_out；合并解析以保留正文里的升级信号
                            merged_rev = parse_review_result(f"{rev_text}\n{nudge_text}")
                            if merged_rev["verdict"] != "unclear" or merged_rev["escalate"]:
                                rev_text = f"{rev_text}\n{nudge_text}"
                                parsed_rev = merged_rev
                                artifacts["review_reports"].append(str(nudge_out))

                reasons_text = "；".join(parsed_rev["escalation_reasons"]) or "评审要求升级架构师/澄清"
                # 仅首轮消费本次裁定解锁，避免同一轮次内重复落账解锁记录
                round_arch_ruling = arch_ruling_path if round_no == 1 else None
                round_arch_sha = arch_ruling_sha256 if round_no == 1 else ""
                round_user_ruling = user_ruling_url if round_no == 1 else ""
                cumulative_review_rounds, consecutive_rejects = record_review_budget_round(
                    cfg.repo,
                    cfg.task,
                    cfg.worktree,
                    stage_tag=stage_tag,
                    run_dir=run_dir,
                    head_sha=final_sha,
                    verdict=str(parsed_rev["verdict"]),
                    escalate=bool(parsed_rev["escalate"]),
                    escalation_reason=reasons_text if parsed_rev["escalate"] else "",
                    review_report=rev_out,
                    arch_ruling_path=round_arch_ruling,
                    arch_ruling_sha256=round_arch_sha,
                    user_ruling_url=round_user_ruling,
                )
                if parsed_rev["escalate"]:
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "review_requested_arch_escalation",
                        f"第 {round_no} 轮评审触发升级（{reasons_text}），请调度者请 arch 裁决并传 --arch-ruling <裁定文件>（或用户拍板传 --user-ruling <评论链接>）解锁；详见 {rev_out}",
                    )

                if parsed_rev["verdict"] == "pass":
                    rel_mode, target_rel = _resolve_release_context(cfg)
                    if rel_mode == "shared":
                        next_msg = (
                            f"第 {round_no} 轮独立代码评审通过（SHA {final_sha[:8]}，semantic-lint={lint_status}），"
                            f"可合入 {target_rel or cfg.base}、更新父单 progress.json 并在子单留档 step-done（一起上线子单免单独合 develop 与真机验收）"
                        )
                    else:
                        next_msg = (
                            f"第 {round_no} 轮独立代码评审通过（SHA {final_sha[:8]}，semantic-lint={lint_status}），"
                            "可合并 develop 部署并派独立 test 真机验收"
                        )
                    return finalize(
                        EXIT_OK,
                        "approved",
                        "review_approved",
                        next_msg,
                    )

                if parsed_rev["verdict"] != "needs_fix":
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "review_verdict_unclear",
                        f"第 {round_no} 轮评审未输出明确结论行（已复检并追问一次，本次未扣连续打回次数），请调度者核对 {rev_out}",
                    )

                if round_no >= effective_max_review_rounds:
                    if arch_ruling_path is not None:
                        return finalize(
                            EXIT_ESCALATE,
                            "escalate",
                            "max_review_rounds_reached",
                            f"按架构师裁定（{arch_ruling_path}）执行的封闭核验仍未通过（连续打回 {consecutive_rejects} 轮），"
                            f"请调度者人工核查、请 arch 出新裁定或打包取舍问用户；末轮评审见 {rev_out}",
                        )
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "max_review_rounds_reached",
                        f"dev 与 code-review 连续打回 {consecutive_rejects} 轮仍未收敛（已触发熔断），"
                        f"请调度者请 arch 落盘裁定并传 --arch-ruling，或请用户拍板传 --user-ruling <评论链接> 解锁；末轮评审见 {rev_out}",
                    )

                # 打回同一个 dev 单趟闭环修改
                prev_reviewed_sha = final_sha
                prev_review_path = rev_out
                dev_m = ensure_dev_member(keep_session=dev_member is not None)
                active_runner.state_set(
                    cfg.repo,
                    cfg.task,
                    "当前阶段",
                    f"dev-review 闭环：评审打回返修中（第 {round_no} 轮，{dev_m['name']}）",
                )
                fix_prompt = _build_dev_review_fix_prompt_file(
                    run_dir / f"prompt-dev-fix-r{round_no}.md",
                    round_no=round_no,
                    review_report_path=rev_out,
                    worktree=cfg.worktree,
                    base=cfg.base,
                )
                fix_out = run_dir / f"dev-fix-r{round_no}.md"
                code, reason, updated_dev, fix_reply = _execute_member_turn(
                    active_runner,
                    role=cfg.dev_role,
                    member_info=dev_m,
                    prompt_file=fix_prompt,
                    short_directive=f"第 {round_no} 轮代码评审判需修改，请按评审意见单趟修齐、补测并提交干净 commit。",
                    outfile=fix_out,
                    cfg=cfg,
                    exclude=[str(review_member["name"])] if review_member else (),
                    task_label=f"{cfg.task}-{stage_tag}开发",
                )
                dev_member = updated_dev
                latest_dev_report = fix_out
                artifacts["dev_reports"].append(str(fix_out))
                if code != EXIT_OK:
                    outcome = "need_user" if code == EXIT_NEED_USER else ("error" if code == EXIT_ERROR else "escalate")
                    return finalize(code, outcome, "dev_fix_failed", reason)
                esc, esc_detail = parse_dev_escalation(fix_reply)
                if esc:
                    return finalize(
                        EXIT_ESCALATE,
                        "escalate",
                        "dev_escalated",
                        f"dev 在第 {round_no} 轮返修中主动请求升级调度者：{esc_detail}（详见 {fix_out}）",
                    )

            return finalize(EXIT_ESCALATE, "escalate", "max_review_rounds_reached", "已达最大评审轮次")
        except Exception as exc:  # noqa: BLE001 - 顶层兜底落盘 summary 再报错
            return finalize(EXIT_ERROR, "error", "runtime_error", f"闭环运行异常：{exc}")


def _write_summary_files(loop_root: Path, run_dir: Path, res: LoopResult) -> None:
    payload = res.to_dict()
    summary_json = run_dir / "summary.json"
    _write_file(summary_json, json.dumps(payload, ensure_ascii=False, indent=2))
    latest_tmp = loop_root / "latest.json.tmp"
    latest_tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    latest_tmp.replace(loop_root / "latest.json")

    lines = [
        f"# dev-review 自动闭环汇总（{res.outcome}）",
        "",
        f"- 退出码：`{res.exit_code}` | 原因：`{res.reason}`",
        f"- 建议下一步：{res.next_action}",
        f"- 开发成员：`{res.dev_member or '-'}` | 评审成员：`{res.review_member or '-'}`",
        f"- 版本基线：`{res.base}` → 最终 HEAD：`{res.final_sha or '-'}`（改动 {len(res.changed_files)} 个文件）",
        f"- semantic-lint：`{res.lint_status or '-'}`（共 {res.lint_attempts} 次）| 评审轮次：{res.review_rounds}",
        f"- 产物目录：`{res.run_dir}`",
    ]
    if res.artifacts.get("review_reports"):
        lines.append(f"- 末轮评审报告：`{res.artifacts['review_reports'][-1]}`")
    if res.artifacts.get("dev_reports"):
        lines.append(f"- 末轮开发报告：`{res.artifacts['dev_reports'][-1]}`")
    if res.peer_chat_count > 0:
        lines.append(
            f"- 同单成员问答：{res.peer_chat_count} 次（升级 {res.peer_chat_escalated} 次，台账：`{res.peer_chat_file}`）"
        )
    _write_file(run_dir / "summary.md", "\n".join(lines))


def format_stdout_summary(res: LoopResult) -> str:
    lines = [
        f"dev-review-loop: {res.outcome} (exit={res.exit_code}, reason={res.reason})",
        f"next: {res.next_action}",
        f"members: dev={res.dev_member or '-'} | review={res.review_member or '-'}",
        f"version: {res.base}..{res.final_sha[:12] if res.final_sha else '-'} ({len(res.changed_files)} files)",
        f"checks: lint={res.lint_status or '-'} ({res.lint_attempts} runs) | review_rounds={res.review_rounds}",
        f"summary: {res.run_dir}/summary.md",
    ]
    if res.artifacts.get("review_reports"):
        lines.append(f"last_review: {res.artifacts['review_reports'][-1]}")
    if res.peer_chat_count > 0:
        lines.append(
            f"peer_chat: {res.peer_chat_count} asks ({res.peer_chat_escalated} escalated) -> {res.peer_chat_file}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="dev ↔ code-review 受控自动闭环脚本（含 semantic-lint 自动返修与异常升级调度者）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", required=True, help="主仓库绝对路径")
    parser.add_argument("--task", required=True, help="任务标识（如 frontend-web-v1-484）")
    parser.add_argument("--worktree", required=True, help="本次开发所在 worktree 路径")
    parser.add_argument("--base", required=True, help="基准分支或提交（如 release-484 或 origin/main）")
    parser.add_argument("--dev-role", default="dev", choices=DEV_ROLES, help="开发角色名，默认 dev")
    parser.add_argument("--review-role", default=DEFAULT_REVIEW_ROLE, help="评审角色名，默认 code-review")
    parser.add_argument("--dispatch-file", help="发给开发的派活 Markdown 文件路径（未设 --skip-initial-dev 时必填）")
    parser.add_argument("--acceptance-file", help="原始已确认验收标准文件路径（缺省复用 --dispatch-file）")
    parser.add_argument("--dev-member", help="已有开发成员登记名（可选）")
    parser.add_argument("--skip-initial-dev", action="store_true", help="跳过首轮开发，直接从当前 worktree HEAD 进 lint + 评审闭环")
    parser.add_argument("--max-lint-retries", type=int, default=DEFAULT_MAX_LINT_RETRIES, help="semantic-lint 严重项自动返修次数上限，默认 2")
    parser.add_argument("--max-review-rounds", type=int, default=DEFAULT_MAX_REVIEW_ROUNDS, help="代码评审最大轮次（含首审与复审），默认 2")
    parser.add_argument("--max-wait-chunks", type=int, default=DEFAULT_MAX_WAIT_CHUNKS, help="单回合最多连续等待几个 10 分钟窗口，默认 6（60 分钟）")
    parser.add_argument("--stage-tag", help="可选产物子目录标签（默认按工作树目录与开发角色自动隔离；更换标签不会重置连续打回熔断）")
    parser.add_argument("--arch-ruling", help="arch 裁定落盘文件路径（连续打回满 2 轮或触发架构师升级后，用于解锁按裁定封闭核验）")
    parser.add_argument("--user-ruling", help="用户拍板 GitLab 评论/议题链接（产品取舍由用户拍板后解锁连续打回熔断）")
    parser.add_argument("--require-test-evidence", action="store_true", help="要求 dev 与评审按 test-first-evidence 核对先红后绿留证")
    parser.add_argument("--release-mode", default="auto", choices=("auto", "standard", "shared", "independent"), help="发布模式提示（默认 auto 自动识别一起上线子单）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON 摘要")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    opts = parser.parse_args(argv)
    if opts.max_lint_retries < 0 or opts.max_review_rounds < 1 or opts.max_wait_chunks < 1:
        parser.error("--max-lint-retries 需 >=0，--max-review-rounds 与 --max-wait-chunks 需 >=1")
    if not opts.skip_initial_dev and not opts.dispatch_file:
        parser.error("未设置 --skip-initial-dev 时必须提供 --dispatch-file")
    if opts.skip_initial_dev and not (opts.acceptance_file or opts.dispatch_file):
        parser.error("设置 --skip-initial-dev 时必须提供 --acceptance-file 或 --dispatch-file")

    # 收到 SIGTERM 时走正常退出流程触发 ActiveLoopGuard 清理
    def _handle_term(_signum: int, _frame: object) -> None:
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _handle_term)

    cfg = LoopConfig(
        repo=str(Path(opts.repo).expanduser().resolve()),
        task=opts.task,
        worktree=str(Path(opts.worktree).expanduser().resolve()),
        base=opts.base,
        dev_role=opts.dev_role,
        review_role=opts.review_role,
        dispatch_file=str(Path(opts.dispatch_file).expanduser().resolve()) if opts.dispatch_file else None,
        acceptance_file=str(Path(opts.acceptance_file).expanduser().resolve()) if opts.acceptance_file else None,
        dev_member=opts.dev_member,
        skip_initial_dev=bool(opts.skip_initial_dev),
        max_lint_retries=int(opts.max_lint_retries),
        max_review_rounds=int(opts.max_review_rounds),
        max_wait_chunks=int(opts.max_wait_chunks),
        stage_tag=opts.stage_tag,
        require_test_evidence=bool(opts.require_test_evidence),
        release_mode=str(opts.release_mode),
        arch_ruling_file=str(Path(opts.arch_ruling).expanduser().resolve()) if opts.arch_ruling else None,
        user_ruling_url=(opts.user_ruling or "").strip() or None,
    )
    res = run_loop(cfg)
    if opts.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_stdout_summary(res))
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
