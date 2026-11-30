#!/usr/bin/env python3
"""同单成员受限只读问答通道：让同 issue 已登记成员（如 dev-fe ↔ dev-be、dev → arch）直接核对细节，不绕调度者传话。

    python3 ~/.hwf/scripts/member-ask.py <目标角色或成员名> --question "<具体问题>" \\
        [--question-file <问题文件>] [--repo <主仓库>] [--task <任务标识>] \\
        [--timeout 300] [--wait-idle 30] [--json]

四道硬护栏（缺一不可）：
  1. 严格同单隔离：通过 HERDR_PANE_ID + members.json 校验调用方与目标属于同一调度者、同一 issue；
     禁止跨 issue 喊人、禁止自问自答、禁止成员直接点名调度者，也不会自动拉起新窗格。
  2. 单对上限 3 次：同一对角色（如 dev-be <-> dev-fe）在同单内累计最多直连问答 3 次，超限自动拦下升级调度者。
  3. 禁止嵌套反问（防死锁）：当成员正在回答别人的 member-ask 时，禁止再调 member-ask 反问或链式转问。
  4. 全量留痕与升级检测：所有问答（含被拦记录）自动落盘到 .hwf/tmp/<任务>/peer-chat.md 与 peer-chat.jsonl；
     只要对方回复要求改验收口径、改接口契约、超出范围、有业务/架构分歧，或明确输出「需要升级调度者」，
     立刻返回退出码 3 要求交由调度者拍板。

退出码：
  0  已获只读答复，无升级信号
  1  运行环境或身份校验失败（不在 Herdr 成员窗格、未在 members.json 登记、herdr 异常等）
  2  参数错误
  3  需升级调度者（达到 3 次上限、嵌套反问拦截、目标不存在/歧义、对方要求升级/改契约、目标阻塞或超时）
  4  目标成员正忙（working 或正在回答另一条问答，等待 --wait-idle 后仍未空闲）
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

SCRIPTS_DIR = Path(__file__).resolve().parent
HERDR = os.environ.get("HERDR_BIN") or os.environ.get("HERDR_DISCOVERY_BIN") or "herdr"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_ESCALATE = 3
EXIT_BUSY = 4

SCHEDULER_PREFIX = "delivery-scheduler-"
MAX_PAIR_ASKS = 3
MAX_QUESTION_CHARS = 1500
DEFAULT_TIMEOUT_S = 300
MAX_TIMEOUT_S = 600
DEFAULT_WAIT_IDLE_S = 30
POLL_INTERVAL_S = 2.0
STABLE_WAIT_S = 2.0
INFLIGHT_STALE_S = 1800.0

_ISSUE_PREFIX_RE = re.compile(r"^(i\d+)-(.+)$")
# 否定语境过滤：Python re 不支持变长负向后顾，统一在命中前截取前 10 个字符做否定词检查。
_RAW_ESCALATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("显式要求升级调度者/架构师", re.compile(r"需要?升级(?:调度者|架构师)")),
    ("涉及变更已确认验收口径", re.compile(r"(?:需要?|必须|要)(?:修?改|变更|调整)验收(?:口径|标准|清单)")),
    ("涉及变更对外接口契约", re.compile(r"(?:需要?|必须|要)(?:修?改|变更|调整)(?:对外)?接口契约")),
    ("涉及超出当前任务范围", re.compile(r"(?:已|会)?超出(?:当前)?(?:任务|需求)范围")),
    ("存在业务或架构分歧", re.compile(r"(?:存在|出现)(?:业务|产品|架构)分歧")),
    ("请求调度者拍板", re.compile(r"(?:请|交由)调度者(?:拍板|裁决|协调)")),
)
_NEGATION_TAIL_RE = re.compile(r"(?:无需|不需要|不用|不需|不涉及|没有|无|未触发|并未|未|不必|非|不是|不会|不|否)\s*$")


def _load_script_module(mod_name: str, filename: str) -> Any:
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def state_dir() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state")


def peer_ask_dir() -> Path:
    return state_dir() / "peer-ask"


def members_registry_path() -> Path:
    return state_dir() / "members.json"


# ---------- 纯逻辑：身份、隔离、升级判定与台账路径 ----------

def issue_scope_of(agent_name: str, reg_meta: Mapping[str, Any]) -> str:
    """提取成员的 issue 归属标识（如 #484 或 new），用于严格禁止跨单沟通。"""
    issue = str(reg_meta.get("issue") or "").strip()
    if issue:
        return issue
    m = _ISSUE_PREFIX_RE.match(agent_name or "")
    if m:
        return f"#{m.group(1)[1:]}"
    if (agent_name or "").startswith("new-"):
        return "new"
    return ""


def role_key_of(agent_name: str, reg_meta: Mapping[str, Any]) -> str:
    """取角色名（如 dev-fe）作为单对配额主键，防止重启窗格绕过 3 次上限。"""
    profile = str(reg_meta.get("profile") or "").strip()
    if profile:
        return profile
    m = _ISSUE_PREFIX_RE.match(agent_name or "")
    if m:
        return re.sub(r"-\d+$", "", m.group(2))
    return agent_name or "unknown"


def canonical_pair_key(role_a: str, role_b: str) -> str:
    left, right = sorted([role_a.strip(), role_b.strip()])
    return f"{left}<->{right}"


def scope_file_stem(scheduler: str, issue_scope: str) -> str:
    raw = f"{scheduler}::{issue_scope}"
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{scheduler}_{issue_scope.lstrip('#')}")
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{safe[:64]}-{digest}"


def resolve_caller_and_target(
    *,
    caller_pane: str,
    target_query: str,
    agents: Sequence[Mapping[str, Any]],
    registry: Mapping[str, Any],
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], str, str, list[str]]:
    """严格校验调用方身份并在同调度者、同 issue 范围内解析目标成员。

    返回 (caller_ctx, target_ctx, error_code, error_message, available_peer_names)。
    error_code 为空字符串表示校验与解析成功。
    """
    if not caller_pane:
        return None, None, "no_herdr_pane", "不在 Herdr 窗格内（缺少 HERDR_PANE_ID），无法使用 member-ask.py", []

    caller_agent = next((a for a in agents if str(a.get("pane_id") or "") == caller_pane), None)
    if not caller_agent:
        return None, None, "caller_not_found", f"在 Herdr 活跃列表中找不到当前窗格 {caller_pane}", []

    caller_name = str(caller_agent.get("name") or "")
    if caller_name.startswith(SCHEDULER_PREFIX):
        return (
            None,
            None,
            "scheduler_forbidden",
            "member-ask.py 仅供同单团队成员之间只读问答；调度者请直接用 member-start.py / dev-review-loop.py 派活",
            [],
        )

    caller_meta = registry.get(caller_pane)
    if not isinstance(caller_meta, Mapping) or not str(caller_meta.get("scheduler") or "").strip():
        return (
            None,
            None,
            "caller_unregistered",
            f"当前成员 {caller_name or caller_pane} 未在 members.json 登记归属调度者，拒绝跨边界问答",
            [],
        )

    scheduler = str(caller_meta["scheduler"]).strip()
    caller_issue = issue_scope_of(caller_name, caller_meta)
    if not caller_issue:
        return (
            None,
            None,
            "caller_no_issue",
            f"无法识别当前成员 {caller_name} 所属 issue，拒绝在归属不明时发起成员问答",
            [],
        )

    caller_ctx = {
        "pane_id": caller_pane,
        "name": caller_name,
        "role": role_key_of(caller_name, caller_meta),
        "scheduler": scheduler,
        "issue": caller_issue,
        "status": str(caller_agent.get("agent_status") or "unknown"),
    }

    # 收集同调度者、同 issue 的全部可用同伴（不含调度者、不含自己）
    peers: list[dict[str, Any]] = []
    for ag in agents:
        pid = str(ag.get("pane_id") or "")
        name = str(ag.get("name") or "")
        if not pid or pid == caller_pane or name.startswith(SCHEDULER_PREFIX):
            continue
        meta = registry.get(pid)
        if not isinstance(meta, Mapping):
            continue
        if str(meta.get("scheduler") or "").strip() != scheduler:
            continue
        peer_issue = issue_scope_of(name, meta)
        if peer_issue != caller_issue:
            continue
        peers.append(
            {
                "pane_id": pid,
                "name": name,
                "role": role_key_of(name, meta),
                "scheduler": scheduler,
                "issue": peer_issue,
                "status": str(ag.get("agent_status") or "unknown"),
                "agent": dict(ag),
            }
        )

    available_names = [f"{p['name']}({p['role']})" for p in peers]
    q = (target_query or "").strip()
    if not q:
        return caller_ctx, None, "empty_target", "必须指定目标角色或成员名", available_names

    if q == caller_name or q == caller_pane:
        return caller_ctx, None, "self_ask_forbidden", "禁止自己向自己发起 member-ask", available_names
    if q.startswith(SCHEDULER_PREFIX) or q == "scheduler":
        return (
            caller_ctx,
            None,
            "target_scheduler_forbidden",
            "member-ask.py 不能向调度者提问；需要调度者介入请在交付回复中单独一行写「需要升级调度者」",
            available_names,
        )

    # 先精确匹配成员名或 pane_id
    exact = [p for p in peers if p["name"] == q or p["pane_id"] == q]
    if len(exact) == 1:
        return caller_ctx, exact[0], "", "", available_names

    # 再按角色名（profile）匹配
    by_role = [p for p in peers if p["role"] == q]
    if len(by_role) == 1:
        return caller_ctx, by_role[0], "", "", available_names
    if len(by_role) > 1:
        names = ", ".join(p["name"] for p in by_role)
        return (
            caller_ctx,
            None,
            "target_ambiguous",
            f"同单存在多个 `{q}` 成员（{names}），请改传精确成员名",
            available_names,
        )

    avail_text = "、".join(available_names) if available_names else "无其他同单已登记成员"
    return (
        caller_ctx,
        None,
        "target_not_found",
        f"同单（{caller_issue}）下找不到已登记目标 `{q}`（当前同单成员：{avail_text}）；"
        "member-ask 不会自动新建窗格，请将问题留待调度者协调",
        available_names,
    )


def detect_peer_escalation(reply: str) -> tuple[bool, list[str]]:
    """检测同伴回复中是否包含需要升级调度者的信号，严格排除否定句式误报。"""
    hits: list[str] = []
    for raw in (reply or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        for label, pattern in _RAW_ESCALATE_PATTERNS:
            for m in pattern.finditer(line):
                prefix = line[max(0, m.start() - 10) : m.start()]
                if _NEGATION_TAIL_RE.search(prefix):
                    continue
                # 兜底检查整行是否以明确否定短语开头修饰该词
                if re.search(r"(?:无需|不需要|不涉及|未发现|未触发|不存在)\s*$", prefix):
                    continue
                hits.append(f"{label}（原文：{line[:120]}）")
                break
    return bool(hits), list(dict.fromkeys(hits))


def resolve_task_from_index(repo: Path, scheduler: str, issue_scope: str) -> Optional[str]:
    """从主仓库 .hwf/tmp/INDEX.md 自动匹配调用方所属的当前任务标识。"""
    index_path = repo / ".hwf/tmp/INDEX.md"
    if not index_path.is_file():
        return None
    by_task: dict[str, dict[str, str]] = {}
    try:
        text = index_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        task = cells[1].strip("`").strip()
        if not task or task == "任务标识" or re.fullmatch(r"[-:\s]+", task):
            continue
        by_task[task] = {
            "task": task,
            "scheduler": cells[3].strip("`").strip(),
            "status": cells[4].strip("`").strip().lower(),
        }

    issue_num = issue_scope.lstrip("#")
    owned = [row for row in by_task.values() if row["scheduler"] == scheduler]
    active_owned = [
        row
        for row in owned
        if row["status"].startswith(("in-progress", "active", "chat"))
    ]
    # 优先匹配带当前 issue 编号的活跃行
    if issue_num.isdigit():
        for pool in (active_owned, owned):
            for row in reversed(pool):
                if re.search(rf"(?:^|[-#]){re.escape(issue_num)}(?:$|[-])", row["task"]):
                    return row["task"]
    if active_owned:
        return active_owned[-1]["task"]
    return owned[-1]["task"] if owned else None


def resolve_chat_log_paths(
    *,
    repo: Optional[str],
    task: Optional[str],
    scheduler: str,
    issue_scope: str,
    cwd: str,
) -> tuple[Path, Path]:
    """决定 peer-chat.md 与 peer-chat.jsonl 的落盘位置（优先项目任务目录，缺省落 state/peer-ask）。"""
    resolved_repo: Optional[Path] = Path(repo).expanduser().resolve() if repo else None
    if resolved_repo is None:
        ms = _load_script_module("hwf_member_start_for_ask", "member-start.py")
        resolved_repo = ms.main_repo(cwd)
    resolved_task = (task or "").strip() or (
        resolve_task_from_index(resolved_repo, scheduler, issue_scope) if resolved_repo else None
    )
    if resolved_repo and resolved_task:
        task_dir = resolved_repo / ".hwf/tmp" / resolved_task
        return task_dir / "peer-chat.md", task_dir / "peer-chat.jsonl"
    stem = scope_file_stem(scheduler, issue_scope)
    base = peer_ask_dir()
    return base / f"{stem}-chat.md", base / f"{stem}-chat.jsonl"


def build_peer_prompt_envelope(
    *,
    caller_name: str,
    caller_role: str,
    round_no: int,
    max_rounds: int,
    question: str,
) -> str:
    return (
        f"【同单成员只读问答 #{round_no}/{max_rounds}｜来自 {caller_name}（{caller_role}）】\n"
        "请严格遵守只读边界：\n"
        "1. 只读回答事实（附 file:line、字段名、类型或接口约束），严禁修改代码/文件、git 提交/切分支或再次调用 member-ask.py。\n"
        "2. 若该问题涉及修改已确认验收口径、变更对外接口契约、超出任务范围或存在业务/架构分歧，"
        "不要私下拍板，请单独一行输出 `需要升级调度者` 并用一句话说明原因。\n\n"
        f"问题：\n{question.strip()}"
    )


# ---------- 文件锁状态管理（配额 + 防死锁） ----------

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def _scope_lock(scope_stem: str) -> Iterator[Path]:
    base = peer_ask_dir()
    base.mkdir(parents=True, exist_ok=True)
    lock_file = base / f"{scope_stem}.lock"
    state_file = base / f"{scope_stem}.json"
    with lock_file.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield state_file
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_scope_state(path: Path, now: float, pid_alive: Callable[[int], bool] = _pid_alive) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    pairs = data.get("pairs")
    if not isinstance(pairs, dict):
        pairs = {}
    raw_inflight = data.get("inflight")
    inflight: list[dict[str, Any]] = []
    if isinstance(raw_inflight, list):
        for item in raw_inflight:
            if not isinstance(item, dict):
                continue
            pid = int(item.get("pid") or 0)
            started = float(item.get("started_at") or 0)
            if pid_alive(pid) and (now - started) < INFLIGHT_STALE_S:
                inflight.append(item)
    return {"pairs": pairs, "inflight": inflight}


def _write_scope_state(path: Path, data: Mapping[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_peer_chat_log(
    md_path: Path,
    jsonl_path: Path,
    entry: Mapping[str, Any],
) -> None:
    """原子追加问答台账到 peer-chat.md 与 peer-chat.jsonl，供调度者随时查阅。"""
    md_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = md_path.parent / ".peer-chat.lock"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            with jsonl_path.open("a", encoding="utf-8") as jh:
                jh.write(json.dumps(dict(entry), ensure_ascii=False) + "\n")

            if not md_path.exists():
                md_path.write_text("# 同单成员受限问答记录（peer-chat）\n\n", encoding="utf-8")
            ts = str(entry.get("at") or time.strftime("%Y-%m-%d %H:%M:%S"))
            status = str(entry.get("status") or "")
            esc_tag = " [需升级调度者]" if entry.get("escalate") else ""
            round_label = f"{entry.get('round', '-')}/{entry.get('max_rounds', MAX_PAIR_ASKS)}"
            block = [
                f"## [{ts}] {entry.get('caller')} → {entry.get('target')}（第 {round_label} 次｜{status}{esc_tag}）",
                "",
                f"- **问**：{str(entry.get('question') or '').strip()}",
            ]
            reply = str(entry.get("reply") or "").strip()
            if reply:
                indented = "\n".join(f"  > {line}" for line in reply.splitlines())
                block.append(f"- **答**：\n{indented}")
            reason = str(entry.get("reason") or "").strip()
            if reason:
                block.append(f"- **说明**：{reason}")
            block.append("")
            with md_path.open("a", encoding="utf-8") as mh:
                mh.write("\n".join(block) + "\n")
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# ---------- 运行时适配器（生产直调 Herdr + member-settle，单测可注入替身） ----------

@dataclass
class AskRunner:
    herdr_bin: str = HERDR

    def _herdr(self, *args: str, timeout: int = 30) -> str:
        res = subprocess.run([self.herdr_bin, *args], capture_output=True, text=True, timeout=timeout, check=False)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or res.stdout.strip() or f"herdr {' '.join(args[:2])} 失败")
        return res.stdout

    def list_agents(self) -> list[dict[str, Any]]:
        data = json.loads(self._herdr("agent", "list"))
        agents = data.get("result", {}).get("agents")
        return [a for a in agents if isinstance(a, dict)] if isinstance(agents, list) else []

    def get_agent(self, target: str) -> dict[str, Any]:
        data = json.loads(self._herdr("agent", "get", target))
        agent = data.get("result", {}).get("agent")
        return agent if isinstance(agent, dict) else {}

    def read_screen(self, target: str, lines: int = 200) -> str:
        ms = _load_script_module("hwf_member_settle_for_ask", "member-settle.py")
        try:
            return self._herdr("agent", "read", target, "--lines", str(lines), "--source", "recent-unwrapped")
        except RuntimeError as err:
            if "agent_not_idle" not in str(err):
                raise
            return self._herdr("agent", "read", target, "--lines", str(lines), "--source", "visible")

    def screen_body(self, screen: str) -> str:
        ms = _load_script_module("hwf_member_settle_for_ask", "member-settle.py")
        return str(ms.body(screen))

    def prompt(self, target: str, text: str) -> None:
        self._herdr("agent", "prompt", target, text, timeout=60)

    def extract_reply(self, info: dict[str, Any], screen: str) -> tuple[Optional[str], str]:
        ms = _load_script_module("hwf_member_settle_for_ask", "member-settle.py")
        return ms.read_reply(info, screen)

    def read_registry(self) -> dict[str, Any]:
        path = members_registry_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


# ---------- 核心执行入口 ----------

def ask_peer(
    *,
    target_query: str,
    question: str,
    caller_pane: Optional[str] = None,
    repo: Optional[str] = None,
    task: Optional[str] = None,
    cwd: Optional[str] = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    wait_idle_s: int = DEFAULT_WAIT_IDLE_S,
    max_pair_asks: int = MAX_PAIR_ASKS,
    runner: Optional[AskRunner] = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    pid_alive: Callable[[int], bool] = _pid_alive,
) -> dict[str, Any]:
    """执行一次受控的同单成员只读问答并返回结构化结果字典。"""
    active_runner = runner or AskRunner()
    pane = caller_pane if caller_pane is not None else (os.environ.get("HERDR_PANE_ID") or "")
    workdir = cwd or os.getcwd()
    clean_question = (question or "").strip()
    if not clean_question:
        return {"exit_code": EXIT_USAGE, "status": "error", "escalate": False, "reason": "问题不能为空"}
    if len(clean_question) > MAX_QUESTION_CHARS:
        return {
            "exit_code": EXIT_USAGE,
            "status": "error",
            "escalate": False,
            "reason": f"问题过长（{len(clean_question)} 字，上限 {MAX_QUESTION_CHARS} 字）；请提炼具体问题并只附 file:line 线索",
        }
    capped_timeout = max(10, min(int(timeout_s), MAX_TIMEOUT_S))
    capped_wait_idle = max(0, min(int(wait_idle_s), 120))
    capped_max_asks = max(1, min(int(max_pair_asks), MAX_PAIR_ASKS))

    try:
        agents = active_runner.list_agents()
        registry = active_runner.read_registry()
    except Exception as exc:  # noqa: BLE001
        return {"exit_code": EXIT_ERROR, "status": "error", "escalate": False, "reason": f"读取 Herdr 成员列表失败：{exc}"}

    caller_ctx, target_ctx, err_code, err_msg, available = resolve_caller_and_target(
        caller_pane=pane,
        target_query=target_query,
        agents=agents,
        registry=registry,
    )
    if err_code:
        exit_c = EXIT_ESCALATE if err_code in ("target_not_found", "target_ambiguous", "target_scheduler_forbidden") else EXIT_ERROR
        return {
            "exit_code": exit_c,
            "status": err_code,
            "escalate": exit_c == EXIT_ESCALATE,
            "reason": err_msg,
            "available_peers": available,
        }

    assert caller_ctx is not None and target_ctx is not None
    md_path, jsonl_path = resolve_chat_log_paths(
        repo=repo,
        task=task,
        scheduler=caller_ctx["scheduler"],
        issue_scope=caller_ctx["issue"],
        cwd=workdir,
    )
    stem = scope_file_stem(caller_ctx["scheduler"], caller_ctx["issue"])
    pair_key = canonical_pair_key(caller_ctx["role"], target_ctx["role"])
    ask_id = f"{os.getpid()}-{int(clock() * 1000)}"

    def log_and_return(result: dict[str, Any]) -> dict[str, Any]:
        record = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "scheduler": caller_ctx["scheduler"],
            "issue": caller_ctx["issue"],
            "pair": pair_key,
            "round": result.get("round", 0),
            "max_rounds": capped_max_asks,
            "caller": caller_ctx["name"],
            "caller_role": caller_ctx["role"],
            "target": target_ctx["name"],
            "target_role": target_ctx["role"],
            "question": clean_question,
            "reply": result.get("reply", ""),
            "status": result.get("status", ""),
            "escalate": bool(result.get("escalate")),
            "reason": result.get("reason", ""),
        }
        try:
            append_peer_chat_log(md_path, jsonl_path, record)
        except OSError:
            pass
        result["chat_log"] = str(md_path)
        return result

    # 第一步：防死锁检查、目标空闲等待与原子占位
    idle_deadline = clock() + capped_wait_idle
    reserved_round = 0
    while True:
        now = clock()
        with _scope_lock(stem) as state_file:
            st = _read_scope_state(state_file, now, pid_alive=pid_alive)
            inflight = st["inflight"]

            # 硬护栏：禁止嵌套反问 / 循环互问（A 问 B 时，B 不得在答复中再问任何人）
            incoming = next((e for e in inflight if e.get("to") == caller_ctx["name"]), None)
            if incoming is not None:
                return log_and_return(
                    {
                        "exit_code": EXIT_ESCALATE,
                        "status": "recursive_ask_forbidden",
                        "escalate": True,
                        "pair": pair_key,
                        "round": int(st["pairs"].get(pair_key, 0)),
                        "max_rounds": capped_max_asks,
                        "reason": (
                            f"禁止嵌套反问（防死锁）：你当前正在回答 {incoming.get('from')} 的提问，"
                            "请直接基于已知信息回答或单独一行输出「需要升级调度者」"
                        ),
                    }
                )

            used = int(st["pairs"].get(pair_key, 0))
            if used >= capped_max_asks:
                return log_and_return(
                    {
                        "exit_code": EXIT_ESCALATE,
                        "status": "pair_limit_exceeded",
                        "escalate": True,
                        "pair": pair_key,
                        "round": used,
                        "max_rounds": capped_max_asks,
                        "reason": (
                            f"同对角色 {pair_key} 在 {caller_ctx['issue']} 已达直连问答上限"
                            f"（{used}/{capped_max_asks} 次），请停止私下往返并交由调度者统一协调"
                        ),
                    }
                )

            target_busy_in_lock = any(
                e.get("to") == target_ctx["name"] or e.get("from") == target_ctx["name"]
                for e in inflight
            )
            if not target_busy_in_lock:
                live_target = active_runner.get_agent(target_ctx["name"])
                live_status = str(live_target.get("agent_status") or "unknown")
                if live_status in ("blocked", "unknown"):
                    return log_and_return(
                        {
                            "exit_code": EXIT_ESCALATE,
                            "status": "target_unavailable",
                            "escalate": True,
                            "pair": pair_key,
                            "round": used,
                            "max_rounds": capped_max_asks,
                            "reason": f"目标成员 {target_ctx['name']} 当前状态为 {live_status}，无法接受问答，请交由调度者处理",
                        }
                    )
                if live_status in ("idle", "done"):
                    reserved_round = used + 1
                    st["pairs"][pair_key] = reserved_round
                    inflight.append(
                        {
                            "id": ask_id,
                            "from": caller_ctx["name"],
                            "to": target_ctx["name"],
                            "pid": os.getpid(),
                            "started_at": now,
                        }
                    )
                    _write_scope_state(state_file, st)
                    break

        if clock() >= idle_deadline:
            return log_and_return(
                {
                    "exit_code": EXIT_BUSY,
                    "status": "target_busy",
                    "escalate": False,
                    "pair": pair_key,
                    "round": int(st["pairs"].get(pair_key, 0)),
                    "max_rounds": capped_max_asks,
                    "reason": (
                        f"目标成员 {target_ctx['name']} 正在执行任务或处理其他问答（等待 {capped_wait_idle}s 仍忙），"
                        "请稍后重试或在交付说明中标记待调度者协调"
                    ),
                }
            )
        sleep(POLL_INTERVAL_S)

    # 第二步：发送只读提问、等待回复并检测升级信号（任何退出路径都必须释放 inflight 锁）
    try:
        before_screen = ""
        try:
            before_screen = active_runner.read_screen(target_ctx["name"])
        except RuntimeError:
            before_screen = ""
        before_body = active_runner.screen_body(before_screen) if before_screen else ""

        envelope = build_peer_prompt_envelope(
            caller_name=caller_ctx["name"],
            caller_role=caller_ctx["role"],
            round_no=reserved_round,
            max_rounds=capped_max_asks,
            question=clean_question,
        )
        active_runner.prompt(target_ctx["name"], envelope)

        deadline = clock() + capped_timeout
        saw_activity = False
        final_info: dict[str, Any] = {}
        final_screen = ""

        while True:
            sleep(POLL_INTERVAL_S)
            final_info = active_runner.get_agent(target_ctx["name"])
            st_now = str(final_info.get("agent_status") or "unknown")
            if st_now == "blocked":
                return log_and_return(
                    {
                        "exit_code": EXIT_ESCALATE,
                        "status": "target_blocked",
                        "escalate": True,
                        "pair": pair_key,
                        "round": reserved_round,
                        "max_rounds": capped_max_asks,
                        "reason": f"目标成员 {target_ctx['name']} 在回答过程中进入 blocked 态，需调度者/人工查看",
                    }
                )
            if st_now == "working":
                saw_activity = True
            elif st_now in ("idle", "done"):
                try:
                    cur_screen = active_runner.read_screen(target_ctx["name"])
                except RuntimeError:
                    cur_screen = ""
                cur_body = active_runner.screen_body(cur_screen) if cur_screen else ""
                if saw_activity or (cur_body and cur_body != before_body):
                    # 补等一个短间隔确认屏幕不再滚动
                    sleep(STABLE_WAIT_S)
                    final_info = active_runner.get_agent(target_ctx["name"])
                    st_after = str(final_info.get("agent_status") or "unknown")
                    if st_after in ("idle", "done"):
                        try:
                            final_screen = active_runner.read_screen(target_ctx["name"])
                        except RuntimeError:
                            final_screen = cur_screen
                        break
                    saw_activity = True

            if clock() >= deadline:
                return log_and_return(
                    {
                        "exit_code": EXIT_ESCALATE,
                        "status": "target_timeout",
                        "escalate": True,
                        "pair": pair_key,
                        "round": reserved_round,
                        "max_rounds": capped_max_asks,
                        "reason": f"等待 {target_ctx['name']} 回答超过 {capped_timeout} 秒，已停止等待并转交调度者协调",
                    }
                )

        reply_md, source = active_runner.extract_reply(final_info, final_screen)
        reply_text = (reply_md if reply_md is not None else final_screen).strip()
        fmt = "markdown" if reply_md is not None else "screen"

        should_escalate, esc_reasons = detect_peer_escalation(reply_text)
        if should_escalate:
            return log_and_return(
                {
                    "exit_code": EXIT_ESCALATE,
                    "status": "escalated_by_reply",
                    "escalate": True,
                    "pair": pair_key,
                    "round": reserved_round,
                    "max_rounds": capped_max_asks,
                    "format": fmt,
                    "source": source,
                    "reply": reply_text,
                    "reason": "对方回复触发调度者升级信号：" + "；".join(esc_reasons),
                }
            )

        return log_and_return(
            {
                "exit_code": EXIT_OK,
                "status": "answered",
                "escalate": False,
                "pair": pair_key,
                "round": reserved_round,
                "max_rounds": capped_max_asks,
                "format": fmt,
                "source": source,
                "reply": reply_text,
                "reason": "",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return log_and_return(
            {
                "exit_code": EXIT_ERROR,
                "status": "runtime_error",
                "escalate": False,
                "pair": pair_key,
                "round": reserved_round,
                "max_rounds": capped_max_asks,
                "reason": f"成员问答执行异常：{exc}",
            }
        )
    finally:
        with _scope_lock(stem) as state_file:
            st = _read_scope_state(state_file, clock(), pid_alive=pid_alive)
            st["inflight"] = [e for e in st["inflight"] if e.get("id") != ask_id]
            _write_scope_state(state_file, st)


def format_stdout(res: Mapping[str, Any]) -> str:
    lines = [
        f"member-ask: {res.get('status')} (exit={res.get('exit_code')}, escalate={'yes' if res.get('escalate') else 'no'})"
    ]
    if res.get("pair"):
        lines.append(f"pair: {res['pair']} ({res.get('round', 0)}/{res.get('max_rounds', MAX_PAIR_ASKS)})")
    if res.get("chat_log"):
        lines.append(f"log: {res['chat_log']}")
    if res.get("reason"):
        lines.append(f"reason: {res['reason']}")
    reply = str(res.get("reply") or "").strip()
    if reply:
        lines.append("--- reply ---")
        lines.append(reply)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="同单成员受限只读问答通道（同单隔离、单对上限 3 次、防死锁、自动落盘留痕与升级检测）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("target", help="同单目标角色名（如 dev-be / dev-fe / arch）或精确成员名（如 i484-dev-be）")
    parser.add_argument("--question", help="具体只读问题（≤1500 字）")
    parser.add_argument("--question-file", help="从文件读取问题（与 --question 二选一）")
    parser.add_argument("--repo", help="主仓库路径（可选，默认从当前目录 git 仓库自动推导）")
    parser.add_argument("--task", help="任务标识（可选，默认从 INDEX.md 自动匹配）")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="等待对方回答超时秒数，默认 300（上限 600）")
    parser.add_argument("--wait-idle", type=int, default=DEFAULT_WAIT_IDLE_S, help="对方忙碌时等待空闲的宽限秒数，默认 30")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    opts = parser.parse_args(argv)
    if bool(opts.question) == bool(opts.question_file):
        parser.error("--question 与 --question-file 必须且只能传一个")
    if opts.question_file:
        try:
            question = Path(opts.question_file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            print(f"member-ask failed: 无法读取 --question-file：{exc}", file=sys.stderr)
            return EXIT_USAGE
    else:
        question = str(opts.question or "")

    res = ask_peer(
        target_query=opts.target,
        question=question,
        repo=opts.repo,
        task=opts.task,
        timeout_s=opts.timeout,
        wait_idle_s=opts.wait_idle,
    )
    if opts.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_stdout(res))
    return int(res.get("exit_code", EXIT_ERROR))


if __name__ == "__main__":
    sys.exit(main())
