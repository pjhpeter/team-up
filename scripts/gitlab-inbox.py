#!/usr/bin/env python3
"""GitLab 收件箱：轮询本机 glab 账号的待办与发起 issue 评论，转交给 Herdr 调度者。

常驻运行（依赖 hc CLI 管理 Herdr Desktop / herdr-core 终端会话）：

    python3 ~/.hwf/scripts/gitlab-inbox.py            # 每 interval_seconds 轮询一次
    python3 ~/.hwf/scripts/gitlab-inbox.py --once     # 只跑一轮（调试）

配置分两份（2026-11-02 起，共用的入库、本机的不入库）：
  ~/.hwf/gitlab-inbox.config.json（入库）：host、allowed_users、label、interval_seconds、projects（要盯的 GitLab 项目路径列表）；
  ~/.hwf/gitlab-inbox.local.json（本机）：projects（GitLab 路径 → 本机仓库路径），其余键可覆盖入库值。
  只盯两边都有的项目；入库登记了、本机没配路径的项目跳过并记日志。
状态 ~/.hwf/state/gitlab-inbox.json：已发起的 issue、每个发起 issue 已转交到的评论 id、已转交的评论 id。

三类事件（只认 allowed_users 的操作；其他人的待办原样留着，不碰）：
  1. 指派：白名单用户把带开关标签的 issue 指派给本账号 → start-scheduler.py --launch 开一个对话模式的调度者（按 ~/.hwf/PROTOCOL.md 第 0 节先只读轻读摸底、按需升级 arch），用户发 `/go` 或明确说开工才进入交付流程（局部简单单进入极简短路径，免确认验收条件自动推进）；`/go debug` 或单独的 debug、改bug、修bug 进入 debug 短路径，`/go 极简` 或单独的 极简、极简模式、minimal 进入极简模式：均免等用户确认验收条件，直接自动推进开发、单测、develop 部署后独立自动化验收，再提交 release MR。
     issue 描述里可写 `/model <模型>`、`/thinking <强度>` 两行指定调度者参数。
     入口复用空闲调度者或新建一个，允许多个调度者并行，不必等在途交付结束。
     本账号自己指派（调度者拆出的子 issue）作者不在白名单，天然被忽略，不会重复发起。
     标签后加也能触发：未带标签时待办保持 pending，下一轮再看。
  2. 发起 issue 的新评论（不要求 @）→ 转交调度者，这是用户回复调度者提问的通道。
     评论正文只有 `/new` 或 `/clear` 时是清空指令：收件箱让该调度者开新会话，再让它按 INDEX/STATE 接续本任务。
     任何 issue 里只有 `/status` 的评论由收件箱直接回复进度，不打扰调度者。
     只有 `/免打扰`（`/quiet`）或 `/详尽`（`/verbose`）的评论切换本交付的通知模式：转给调度者记入 STATE，
     收件箱回一条确认，调度者不再另发确认评论。
  用户回复「状态:等你处理」的 issue 时，收件箱按标签历史把它改回进入等待前的阶段，并告诉调度者（仍要用户处理时由调度者改回）。
  ~/.hwf/PROTOCOL.md、protocol/、skills/ 或 herdr/ 有新提交时，提醒名下有未收尾交付的在线调度者看改动。
  每条转交的评论都会立即得到回执（转给谁、它在不在干活、在做什么）；调度者卡在确认界面时在发起 issue @发起人一次。
  卡住时能读出界面上的单选题，就把题目和编号选项贴出来；发起人回复一个数字（如 `1`、`选 2`），收件箱核对界面
  没变后替他按键选中，并回帖结果（2026-11-03 用户指示：不在电脑旁也能在飞书里作答）。
  3. 任意 issue 里 @本账号 的评论 → 转交调度者。
  4. 本账号参与的其他 issue 的新评论（不要求 @）→ 转交调度者。参与 = 本账号建的 issue（交付拆出的子 issue
     等），或用户在里面 @ 过本账号的 issue。用户常直接在 Agent 的评论下回复而忘了 @（2026-10-27 #422）。
评论按归属转交：find-scheduler --owner-of 找出负责该 issue 的未收尾交付及其调度者 pane，直接发给它；
交付存在但调度者已退出，或没有任何交付负责该 issue，就把评论作为需求走 team-up 入口（调度者按 INDEX 接续
或当作新需求）。转交失败不推进水位，下一轮重试，消息不丢、也不重复。
发起 issue 只由用户关闭（2026-10-22 用户指示）：关闭前其调度者不接其他需求（find-scheduler 读本状态文件）；
关闭后收件箱转交关闭事实，由调度者按协议核对剩余工作；关闭事件本身不证明交付完成。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from datetime import datetime
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import active_locks as AL
import gitlab_projects as GP
import herdr_runtime as HR
import jev_client as JC
import jev_gates as JG
import poll_backoff as PB
import role_config as RC

JEV_GO_AUTH_MIN = 0.90
JEV_DEBUG_FLOW_MIN = 0.80

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
CONFIG_PATH = HWF_HOME / "gitlab-inbox.config.json"
LOCAL_CONFIG_PATH = HWF_HOME / "gitlab-inbox.local.json"
STATE_PATH = HWF_HOME / "state" / "gitlab-inbox.json"
FIND_SCHEDULER = HWF_HOME / "scripts" / "find-scheduler.py"
RESET_SESSION = HWF_HOME / "scripts" / "reset-session.py"
# 相对当前脚本定位同目录脚本，确保在非 ~/.hwf 检出路径（如 GitLab CI 容器）下也能找到
START_SCHEDULER = Path(__file__).resolve().with_name("start-scheduler.py")
CLEAN_TMP = Path(__file__).resolve().with_name("clean-tmp.py")
TASK_RECORD = Path(__file__).resolve().with_name("task-record.py")
DEFAULT_MAX_ACTIVE_SUBTASKS = 2
SUBTASK_FAIL_ESCALATE_THRESHOLD = 2
# 任务结束收尾并关单后默认不保留空转调度者 tab；确需按仓常驻复用时可在 gitlab-inbox.local.json 显式配置。
DEFAULT_MAX_IDLE_SCHEDULERS_PER_REPO = 0
REAP_LAUNCH_GRACE_S = 120
SCHEDULER_MAX_TURNS = 12
SCHEDULER_MAX_DISPATCHES = 8
SCHEDULER_MAX_AGE_S = 4 * 3600  # 保留配置字段兼容；自动清脑改按真实轮次/派活量/会话体积，不再用过夜墙钟误清
READY_TO_SHIP_LABEL = GP.READY_TO_SHIP_LABEL
TODO_STAGE_LABEL = GP.TODO_STAGE_LABEL
DEMAND_LABEL = GP.DEMAND_LABEL
SUBTASK_LABEL = GP.SUBTASK_LABEL
MEMO_LABEL = GP.MEMO_LABEL


def _split_plans_path() -> Path:
    env_dir = os.environ.get("HWF_STATE_DIR")
    return Path(env_dir) / "split-plans.json" if env_dir else STATE_PATH.parent / "split-plans.json"


def _members_registry_path() -> Path:
    env_dir = os.environ.get("HWF_STATE_DIR")
    return Path(env_dir) / "members.json" if env_dir else STATE_PATH.parent / "members.json"


def _state_root_dir() -> Path:
    env_dir = os.environ.get("HWF_STATE_DIR")
    return Path(env_dir) if env_dir else STATE_PATH.parent


def _active_loops_dir() -> Path:
    return AL.active_loops_dir(_state_root_dir())


def _has_live_active_loop(
    scheduler_name: str,
    scheduler_pane: str,
    *,
    task: str = "",
    now: float | None = None,
) -> bool:
    """检查该调度者是否正在后台运行 dev-review-loop.py / member-wait.py 或处于刚退出冷却期；死锁顺手清理。"""
    return AL.has_live_active_lock(
        scheduler_name,
        scheduler_pane,
        task=task,
        now=now,
        state_root=_state_root_dir(),
    ) is not None

CMD_TIMEOUT_S = 30
LAUNCH_TIMEOUT_S = 60
NOTE_RE = re.compile(r"#note_(\d+)$")
FORWARDED_CAP = 1000  # 只用于去重，保留最近的即可。
# 新调度者要先读协议才登记名字、写 INDEX；这段时间看不到归属，同一 issue 再走入口会多建一个调度者。
LAUNCH_COOLDOWN_S = 600
RESET_COMMANDS = frozenset({"/new", "/clear"})
STATUS_COMMANDS = frozenset({"/status"})
GO_COMMANDS = frozenset({"/go"})
# 通知模式（见 protocol/communication.md「通知模式」）：免打扰 = 飞书私聊只推要用户决定、实质答复和整项交卷（步骤汇总留 GitLab）；详尽 = 每个小阶段都发。
QUIET, VERBOSE = "quiet", "verbose"
NOTIFY_COMMANDS = {"/免打扰": QUIET, "/quiet": QUIET, "/详尽": VERBOSE, "/verbose": VERBOSE}
NOTIFY_LABELS = {QUIET: ("免打扰", "之后私聊只在需要你决定、答复你问题和整项交付完成时发消息（步骤与过程记录留 GitLab）"),
                 VERBOSE: ("详尽", "之后每个小阶段都会发消息")}
# `/go` 后的模式词或整条独立模式指令直接进入免确认短路径，见 ~/.hwf/PROTOCOL.md 门槛 1–2。
# 兼容两个词之间的空格，例如「debug 模式」「改 bug」「修 bug」「极简 模式」；普通正文交调度者判断。
DEBUG_ONLY_WORDS = frozenset({"debug", "debug模式", "改bug", "修bug"})
MINIMAL_WORDS = frozenset({"极简", "极简模式", "minimal"})
DEBUG_WORDS = DEBUG_ONLY_WORDS | MINIMAL_WORDS
# 发起 issue 的两种模式：对话 = 只读 + 评论答疑；交付 = 跑完整交付流程。指派后默认对话，/go 切到交付。
CHAT, DELIVER = "chat", "deliver"
CHAT_TAG = "【对话模式】"  # team-up 需求文本前缀，调度者据此只派人分析、不进入交付流程
# 与 find-scheduler.py TERMINAL_STATUS 保持一致：INDEX 状态已达终态即说明 wrapup.py 已收尾，无需因关单事件重复唤醒调度者。
TERMINAL_INDEX_STATUS = ("done", "delivered", "closed", "cancelled")
task_in_delivery_mode = GP.task_in_delivery_mode


def is_terminal_status(status: str | None) -> bool:
    """判断 find-scheduler --owner-of 返回的 INDEX 状态是否已由 wrapup.py 置为终态。"""
    if not status:
        return False
    cleaned = str(status).strip().lstrip("*`_~").strip().lower()
    return cleaned.startswith(TERMINAL_INDEX_STATUS)


def default_task_id(origin: Mapping[str, Any]) -> str | None:
    project = str(origin.get("project") or "").strip().strip("/")
    iid = origin.get("iid")
    if not project or iid is None:
        return None
    return f"{project.replace('/', '-')}-{iid}"
STATUS_WORDS = {"working": "正在干活", "idle": "空闲", "done": "空闲",
                "blocked": "卡在确认界面（需要到电脑上处理）", "unknown": "状态无法判断"}
# 参与 issue 按 updated_after 增量查询；往回多看一段，抵消本机与 GitLab 的时钟差，重复的评论靠 forwarded 去重。
FOLLOW_OVERLAP_S = 90
REOPEN_POLL_INTERVAL_S = 300
REOPEN_OVERLAP_S = 300
FOLLOWED_CAP = 100  # 用户 @ 过本账号的非发起 issue，一次 iids[] 查询能装下的量
FOLLOWED_CLOSED_RETENTION_S = 7 * 86400  # 已关闭满 7 天的跟进 issue 自动移出 followed，再次 @ 时会自动接回
FOLLOWED_PRUNE_INTERVAL_S = 3600  # 低频批量巡检久未更新的已关跟进单
WATCHED_PRUNE_INTERVAL_S = 600  # 秘书自己批量检测关单，收件箱只需低频清理。
USER_ASSIGNED_POLL_INTERVAL_S = 300  # 本人待办观测新事件，指派列表只做漏报兜底。
TRACKED_ISSUE_BATCH_SIZE = 60  # 跟踪和重开查询按项目合批，仍限制请求地址长度。
CLEAN_TMP_INTERVAL_S = 86400  # 每天低频触发一次 clean-tmp.py，回收过期 tmp 目录与干净/纯缓存卡死的旧 worktree
CLEAN_TMP_TIMEOUT_S = 120
MAX_IDLE_SCHEDULER_SESSION_BYTES = 30 * 1024 * 1024  # 完全空闲且无在途任务的调度者会话超过 30MB 时自动轮换
CLOSED_CAP = 200  # 已关闭的发起 issue 只为“用户重开后接着跟踪”保留，留最近的即可。
CLOSED_ORIGIN_RETENTION_S = 14 * 86400  # 关闭满 14 天的发起 issue 自动移出重开巡检；之后若重开并 @机器人 仍可接回
CLOSED_ORIGIN_QUERY_BATCH = GP.ISSUE_BATCH_SIZE  # 单次 iids[] 批量上限，防止超长 URL 引发 414 或超时
# 发起 issue 描述里指定调度者参数的行：`/model jc-gpt/gpt-6.1-sol`、`/thinking high`（2026-10-22 用户指示）。
PARAM_LINE = re.compile(r"^\s*/(model|thinking)\s+(\S+)\s*$", re.IGNORECASE)
# 卡住界面的单选题：选项行是「编号.」或「○ ●」开头，光标行前有「❯」等标记；外框「│」先去掉。
DIALOG_OPTION = re.compile(r"^(?P<cursor>[❯›▸➤>]\s*)?(?:(?P<num>\d{1,2})[.)]|[○●◯◉])\s+(?P<label>\S.*?)\s*$")
DIALOG_CHECKBOX = re.compile(r"^(?:[❯›▸➤>]\s*)?(?:\d{1,2}[.)]\s*)?(?:[☐☑☒]|\[[ xX✓✔]\])\s")  # 多选题，不远程作答
DIALOG_RULE = re.compile(r"^[─━═├┤╭╮╰╯┌┐└┘]")  # 分隔线、外框的上下边（可带标题，如「╭─ Ask ─╮」）
DIALOG_TYPING = re.compile(r"type your own|type something|tell claude what to do|自己输入|其他.*输入", re.IGNORECASE)
CHOICE_REPLY = re.compile(r"^(?:选(?:择)?\s*)?(?:第\s*)?(\d{1,2})\s*(?:项|个)?$")
FEISHU_SUFFIX = "_（来自飞书）_"
FEISHU_SUFFIXES = frozenset({FEISHU_SUFFIX, "_（来自飞书秘书）_"})
CHOICE_SETTLE_S = 3  # 按键后等界面刷新再读屏核对
STAGE_PREFIX = GP.STAGE_PREFIX
WAITING_LABEL = GP.WAITING_LABEL
_KIND_TAG_RE = re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*")
_AUTO_RECEIPT_SNIPPETS = (
    "已收到，已转交目标 issue",
    "已收到目标 issue",
    "开始跑交付流程",
    "已切到免打扰模式",
    "已切到详尽模式",
    "已清空调度者上下文",
    "这个 issue 已经在交付流程中了",
    "现在没有对应的交付",
    "**收尾回执**",
)
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")  # omp --thinking 可选值
# 每次投递都把通知规则放回上下文，避免调度者只在首次启动时读过、续跑后忘记。
# 成员 skill 与角色配置（roles.yaml / herdr/）同样决定在途交付行为，改动一并提醒在途调度者。
PROTOCOL_PATHS = ("PROTOCOL.md", "protocol/", "skills/", "roles.yaml", "herdr/")
NOTIFY_REMINDER = (
    "\n[通知] issue 评论只用 task-record.py note，发前按 ~/.hwf/protocol/communication.md「通知模式」「发布入口」核对；"
    "仅落实完用户新提问或修改指令时发一次 --kind answer，免打扰下严禁无新用户留言时用 --kind answer 播报中间进展。"
)


class InboxError(RuntimeError):
    pass


class DuplicateSubtaskError(InboxError):
    """父单下已存在同标题子单，阻止重复建单。"""
    pass


_EVENT_LOG_PATH: Path | None = None
_EVENT_LOG_MAX_BYTES = 2 * 1024 * 1024


def append_event_log(path: Path | None, line: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _EVENT_LOG_MAX_BYTES:
            tail = path.read_bytes()[-(_EVENT_LOG_MAX_BYTES // 2):]
            nl = tail.find(b"\n")
            path.write_bytes(tail[nl + 1:] if nl != -1 else tail)
        flat = " ".join(line.splitlines())
        with path.open("a", encoding="utf-8") as out:
            out.write(flat + "\n")
    except OSError:
        pass


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}"
    print(line, flush=True)
    append_event_log(_EVENT_LOG_PATH, line)


class Inbox:
    def __init__(self, config: Mapping[str, Any], state: dict[str, Any], run: GP.Runner = subprocess.run,
                 *, jev: Optional[JC.JevClient] = None):
        self.host: str = config["host"]
        self.allowed = set(config["allowed_users"])
        self.ignored_actors: set[str] = {
            str(u).strip().lower() for u in (config.get("ignored_actors") or []) if str(u).strip()
        }
        self.label: str = config.get("label", "herdr-auto")
        self.projects: dict[str, str] = dict(config.get("projects") or {})
        self.dynamic_projects: bool = (
            bool(config["dynamic_projects"]) if "dynamic_projects" in config else not bool(self.projects)
        )
        self.state = state
        state.setdefault("origins", {})      # issue URL → {project, iid, repo, initiator, last_note_id}
        state.setdefault("forwarded", [])    # 已转交的评论 id
        state.setdefault("launched_at", {})  # 任务标识或 issue URL → 最近一次走入口的时间戳
        state.setdefault("closed_origins", {})  # 用户关闭的发起 issue（含水位），重开时接回 origins
        state.setdefault("bad_params_notified", [])  # 已提示过模型参数写错的 issue，避免每轮重复评论
        state.setdefault("followed", {})     # 用户 @ 过本账号的 issue URL → {project, iid}
        state.setdefault("watched_issues", {})  # 跨项目登记给本人/机器人的待跟进 issue，供飞书秘书同步提醒
        state.setdefault("user_todo_watermark", None)
        state.setdefault("user_assigned_since", "")
        state.setdefault("subtasks", {})           # 子单规范 URL → 父子元数据与调度状态
        state.setdefault("split_step_failures", {})  # 父单规范 URL#步骤号 → 子单创建/拉起连续失败记录与升级标记
        state.setdefault("scheduler_sessions", {}) # 调度者 pane_id → {started_at, turns, last_activity_at, task, repo, url}
        self.run = run
        self.sleep: Callable[[float], None] = time.sleep
        self.now: Callable[[], float] = time.time
        self.me: str = ""
        self.me_id: int | None = None
        self.max_active_subtasks: int = max(1, int(config.get("max_active_subtasks", DEFAULT_MAX_ACTIVE_SUBTASKS)))
        self.max_idle_schedulers_per_repo: int = max(
            0, int(config.get("max_idle_schedulers_per_repo", DEFAULT_MAX_IDLE_SCHEDULERS_PER_REPO))
        )
        self.scheduler_max_turns: int = max(1, int(config.get("scheduler_max_turns", SCHEDULER_MAX_TURNS)))
        self.scheduler_max_dispatches: int = max(1, int(config.get("scheduler_max_dispatches", SCHEDULER_MAX_DISPATCHES)))
        self.scheduler_max_age_s: int = max(60, int(config.get("scheduler_max_age_s", SCHEDULER_MAX_AGE_S)))
        self.labels_seen: dict[str, list[str]] = {}  # 本轮查到的发起 issue 标签，省一次查询
        self.project_cache = GP.ProjectActivityCache()
        self.repo_resolver = GP.RepoResolver(
            self.host,
            self.projects,
            code_root=Path(config.get("code_root") or (Path.home() / "code")),
            hwf_home=HWF_HOME,
            local_config_path=Path(config.get("local_config_path") or LOCAL_CONFIG_PATH),
            run=run,
            log_fn=log,
        )
        self.auto_clone: bool = bool(config.get("auto_clone", self.dynamic_projects))
        self._user_token_spec = config.get("user_token")
        self._user_token_loaded = False
        self._user_token_value = ""
        self.jev = jev if jev is not None else JC.JevClient(
            config.get("typesafe") if "typesafe" in config else None
        )

    def is_ignored_actor(self, author: Mapping[str, Any] | None) -> bool:
        """跳过其他自动化机器人发起的待办（GitLab 原生 bot 或配置的 ignored_actors），防止被动登记单误拉调度。"""
        if not isinstance(author, Mapping):
            return False
        if bool(author.get("bot")):
            return True
        username = str(author.get("username") or "").strip().lower()
        return bool(username and username in self.ignored_actors)

    # ---- 外部命令 ----

    def _exec(self, argv: Sequence[str], *, cwd: str | None = None, timeout: int = CMD_TIMEOUT_S,
              env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        kw: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout, "cwd": cwd, "check": False}
        if env is not None:
            kw["env"] = dict(env)
        return self.run(list(argv), **kw)

    def api(
        self,
        path: str,
        method: str = "GET",
        *,
        env: Mapping[str, str] | None = None,
        payload: Mapping[str, Any] | None = None,
        polling: bool = False,
    ) -> Any:
        argv = ["glab", "api", "--hostname", self.host, "-X", method, path]
        if payload is not None:
            # 长正文与数组字段必须经 JSON 请求体发送（--input + Content-Type），避免拼进 URL 触发 HTTP/2 头超限（ENHANCE_YOUR_CALM）
            with tempfile.TemporaryDirectory(prefix="hwf-inbox-api-") as tmp:
                body_file = Path(tmp) / "payload.json"
                body_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                argv += ["--input", str(body_file), "-H", "Content-Type: application/json"]
                result = GP.run_glab_api(
                    argv,
                    method=method,
                    run=self.run,
                    timeout=CMD_TIMEOUT_S,
                    env=env,
                    sleep_fn=self.sleep,
                    log_fn=log,
                )
        else:
            result = GP.run_glab_api(
                argv,
                method=method,
                run=self.run,
                timeout=CMD_TIMEOUT_S,
                env=env,
                polling=polling,
                sleep_fn=self.sleep,
                log_fn=log,
            )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise InboxError(f"glab api {method} {path} failed: {detail}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def poll_api(self, path: str, *, env: Mapping[str, str] | None = None) -> Any:
        return self.api(path, env=env, polling=True)

    def _user_token(self) -> str:
        """按需读取本人只读 GitLab token，仅用于 GET 拉取指派/提及本人的 issue，绝不改本人待办状态。"""
        if self._user_token_loaded:
            return self._user_token_value
        self._user_token_loaded = True
        if self._user_token_spec is not None:
            self._user_token_value = str(self._user_token_spec).strip()
            return self._user_token_value
        if not self.dynamic_projects or self.run is not subprocess.run:
            return ""
        self._user_token_value = GP.read_keychain_token(GP.default_user_token_spec(HWF_HOME))
        return self._user_token_value

    def is_project_allowed(self, project: str) -> bool:
        if not project:
            return False
        if not self.dynamic_projects:
            return project in self.projects
        return self.project_cache.is_active(project, self.api)

    def ensure_repo(self, project: str) -> str:
        """解析本地代码仓；动态全项目模式下按需自动 clone 到 ~/code/<仓库名> 并写回本机配置。"""
        if not self.dynamic_projects:
            return self.projects.get(project, "")
        repo = self.projects.get(project, "")
        if repo and Path(repo).exists():
            return repo
        existing = self.repo_resolver.find_existing(project)
        if existing:
            self.projects[project] = existing
            return existing
        if repo:
            return repo
        if not self.auto_clone:
            return ""
        cloned = self.repo_resolver.ensure(project)
        if cloned:
            self.projects[project] = cloned
        return cloned

    def primary_allowed_user(self) -> str:
        return sorted(self.allowed)[0] if self.allowed else "pengjh"

    def register_watched_issue(
        self,
        *,
        url: str,
        project: str,
        project_id: Any,
        iid: int,
        title: str,
        kind: str,
        actor: str,
        event_key: str,
        status: str,
        note_url: str = "",
        excerpt: str = "",
    ) -> None:
        """登记指派或提及本人/机器人的 issue，供飞书秘书主动推送提醒与总览展示。"""
        canon_url = GP.canon_issue_url(url)
        watched: dict[str, Any] = self.state["watched_issues"]
        watched[canon_url] = {
            "url": canon_url,
            "project": project,
            "project_id": project_id,
            "iid": iid,
            "title": title,
            "kind": kind,
            "actor": actor,
            "event_key": event_key,
            "status": status,
            "note_url": note_url,
            "excerpt": excerpt[:200],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        # 避免跨项目长期积累无限膨胀，最多保留最近 200 条登记记录
        for stale in list(watched)[:-200]:
            del watched[stale]

    def promote_watched_active(self, url: str) -> bool:
        """已交由调度者接手或投递的 issue 解除旧 standby 状态；保留原 event_key 避免重弹飞书接活通知。"""
        canon_url = GP.canon_issue_url(url)
        item = self.state["watched_issues"].get(canon_url)
        if isinstance(item, dict) and item.get("status") == "standby":
            item["status"] = "active"
            item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return True
        return False

    def owner(self, repo: str, url: str) -> tuple[str | None, str | None]:
        """返回 (任务标识, 在线调度者 pane)，都可能为 None；发现失败抛错（fail closed）。"""
        info = self.owner_info(repo, url)
        return info["task"], info["pane"]

    def owner_info(self, repo: str, url: str) -> dict[str, Any]:
        result = self._exec([sys.executable, str(FIND_SCHEDULER), repo, "--owner-of", url])
        if result.returncode != 0:
            raise InboxError(f"find-scheduler exited {result.returncode}: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def _hc_list_terminals(self, *, detailed: bool = True) -> list[dict[str, Any]] | None:
        res = self._exec(["hc", "ls", "--json"])
        if res.returncode != 0 or not (res.stdout or "").strip():
            return None
        try:
            items = HR.parse_hc_list_payload(res.stdout)
        except ValueError:
            return None
        out: list[dict[str, Any]] = []
        for item in items:
            if item.get("state") == "finished":
                continue
            addr = str(item.get("pane_id") or "")
            if detailed and addr:
                detail_res = self._exec(["hc", "get", "--json", addr])
                if detail_res.returncode == 0 and (detail_res.stdout or "").strip():
                    try:
                        out.append(HR.parse_hc_get_payload(detail_res.stdout))
                        continue
                    except ValueError:
                        pass
            out.append(item)
        return out

    def _hc_list_agents(self, *, detailed: bool = True) -> list[dict[str, Any]] | None:
        terms = self._hc_list_terminals(detailed=detailed)
        if terms is None:
            return None
        return [t for t in terms if HR.is_agent_terminal(t)]

    def agent_state(self, pane: str) -> str:
        """只读会话进程状态；终端标题可能属于同一调度者的其他任务。"""
        result = self._exec(["hc", "get", "--json", pane])
        if result.returncode != 0 or not (result.stdout or "").strip():
            return "unknown"
        try:
            agent = HR.parse_hc_get_payload(result.stdout)
        except ValueError:
            return "unknown"
        return str(agent.get("agent_status") or "unknown")

    def status_text(self, repo: str, url: str, where: Mapping[str, Any]) -> str:
        """任务进度只读目标 issue；调度者进程状态另列，不能把共享会话当成任务进度。"""
        # 复用评论入口已经解析好的项目和编号，不从调度者任务名或其他 issue 的编号猜归属。
        issue = self.api(f"projects/{where['project_id']}/issues/{where['iid']}")
        state = issue.get("state")
        if state == "closed":
            progress = "已关闭（不代表已验收或交付完成）"
        elif state == "opened":
            labels = [label for label in issue.get("labels", []) if label.startswith("状态:")]
            progress = "打开中；" + ("、".join(labels) if labels else "未设置状态标签")
        else:
            raise InboxError(f"Issue state unavailable for {url}")
        result = f"目标 issue {url}：{progress}。"
        # 进度区的三行状态由 task-record.py progress 写在描述里，也来自目标 issue，一并带上（2026-11-19 #484）。
        area = re.search(r"<!-- hwf:start.*?<!-- hwf:end -->", issue.get("description") or "", re.S)
        lines = re.findall(r"^\*\*(现在|下一步|等你处理)\*\*：(.+?)\s*$", area.group(0) if area else "", re.M)
        if lines:
            result += "\n" + "\n".join(f"- {name}：{value}" for name, value in lines) + "\n"
        info = self.owner_info(repo, url)
        if info["task"] is None:
            return result + "会话状态：没有对应的调度者记录。"
        pane = info["live_pane"]
        if pane is None:
            return result + f"会话状态：负责的调度者 `{info['scheduler']}` 已退出。"
        status = self.agent_state(pane)
        status_word = STATUS_WORDS.get(status, status)
        if status in ("idle", "done"):
            bg_work = AL.blocking_reason(
                str(info.get("scheduler") or ""),
                pane,
                task=str(info.get("task") or ""),
                now=float(self.now()),
                ps_reader=self._read_ps_output,
                state_root=_state_root_dir(),
                screen_reader=self._read_pane_screen,
            )
            if bg_work:
                status_word = AL.describe_background_work(bg_work)
        other = "（它手上还有别的任务，新消息会交给空闲调度者接手）" if info["pane"] is None else ""
        return result + f"会话状态：调度者 `{info['scheduler']}` {status_word}{other}。"

    def _touch_scheduler_session(
        self,
        pane: str,
        *,
        task: str = "",
        repo: str = "",
        url: str = "",
        name: str = "",
        kind: str = "",
        increment_turns: bool = False,
    ) -> dict[str, Any]:
        sessions: dict[str, Any] = self.state.setdefault("scheduler_sessions", {})
        now = float(self.now())
        entry = sessions.get(pane)
        if not isinstance(entry, dict):
            entry = {"started_at": now, "turns": 0, "last_activity_at": now}
            sessions[pane] = entry
        if increment_turns:
            entry["turns"] = int(entry.get("turns") or 0) + 1
            entry["last_activity_at"] = now
            entry["needs_real_activity"] = False
        if task:
            entry["task"] = task
        if repo:
            entry["repo"] = repo
        if url:
            entry["url"] = url
        if name:
            entry["name"] = name
        if kind:
            entry["kind"] = kind
        return entry

    def _reset_scheduler_session_counter(
        self,
        pane: str,
        *,
        needs_real_activity: bool = False,
        clear_task: bool = False,
    ) -> None:
        sessions: dict[str, Any] = self.state.setdefault("scheduler_sessions", {})
        now = float(self.now())
        entry = sessions.get(pane) if isinstance(sessions.get(pane), dict) else {}
        next_entry: dict[str, Any] = {
            **entry,
            "started_at": now,
            "turns": 0,
            "last_activity_at": now,
            "needs_real_activity": bool(needs_real_activity),
        }
        if clear_task:
            # 空闲轮转后该窗格将承接新任务，清空上一个已结束任务的绑定避免后续自动清脑串台
            for stale_key in ("task", "repo", "url", "kind"):
                next_entry.pop(stale_key, None)
        sessions[pane] = next_entry

    def _count_scheduler_dispatches_since(
        self,
        scheduler_name: str,
        since_ts: float,
        *,
        task: str = "",
    ) -> int:
        """统计自 since_ts 以来归属该调度者在 role-ledger.jsonl 中的真实成员派发次数，衡量自治长任务真实上下文膨胀。"""
        ledger_path = _state_root_dir() / "role-ledger.jsonl"
        if not ledger_path.is_file() or not scheduler_name:
            return 0
        count = 0
        try:
            lines = ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(item, Mapping):
                continue
            sched = str(item.get("scheduler") or "").strip()
            if sched != scheduler_name:
                continue
            if task:
                entry_task = str(item.get("task") or "")
                entry_issue = str(item.get("issue") or "")
                iid_match = re.search(r"-(\d+)$", task)
                issue_tag = f"#{iid_match.group(1)}" if iid_match else ""
                if entry_task and task not in entry_task and not (issue_tag and entry_issue == issue_tag):
                    continue
            at_raw = str(item.get("at") or "").strip()
            if not at_raw:
                continue
            try:
                at_ts = datetime.fromisoformat(at_raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if at_ts >= since_ts:
                count += 1
        return count

    def _read_pane_screen(self, pane: str) -> str:
        """读取终端底部输出，兜底识别 agy 返回提示符后仍在运行的后台命令托盘。"""
        try:
            res = self._exec(["hc", "read", "--json", "--lines", "24", pane])
        except Exception:
            return ""
        if res.returncode != 0:
            return ""
        return HR.extract_read_text(res.stdout or "")

    def _read_ps_output(self) -> str:
        """经由 self._exec 读取进程表，便于单测隔离宿主进程。"""
        try:
            res = self._exec(["ps", "-axo", "pid,command"])
        except Exception:
            return ""
        return res.stdout if res.returncode == 0 else ""

    def _scheduler_has_active_members(
        self,
        scheduler_name: str,
        scheduler_pane: str,
        agents: Sequence[Mapping[str, Any]],
        *,
        task: str = "",
    ) -> bool:
        """检查归属该调度者的成员、后台等待/闭环（member-wait/settle/dev-review-loop/wait-pipeline）、退出冷却期或 agy 后台任务托盘（安全断点硬守卫）。"""
        if AL.blocking_reason(
            scheduler_name,
            scheduler_pane,
            agents=agents,
            task=task,
            now=float(self.now()),
            ps_reader=self._read_ps_output,
            state_root=_state_root_dir(),
            screen_reader=self._read_pane_screen,
        ):
            return True
        reg_path = _members_registry_path()
        registry: dict[str, Any] = {}
        if reg_path.is_file():
            try:
                loaded = json.loads(reg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    registry = loaded
            except (OSError, ValueError):
                registry = {}
        for agent in agents:
            pid = str(agent.get("pane_id") or "")
            if not pid or pid == scheduler_pane:
                continue
            status = str(agent.get("agent_status") or "")
            if status not in ("working", "blocked"):
                continue
            meta = registry.get(pid)
            if isinstance(meta, Mapping) and str(meta.get("scheduler") or "") == scheduler_name:
                return True
        return False

    def _busy_scheduler_names(self, agents: Sequence[Mapping[str, Any]], fs: Any) -> set[str]:
        """收集当前仍占用调度者的登记名：INDEX 未收尾行 + 仍打开的非 shared-subtask 发起 issue。"""
        repo_paths = set(self.projects.values()) | {
            str(origin.get("repo")) for origin in self.state["origins"].values() if origin.get("repo")
        } | {
            str(agent.get("cwd"))
            for agent in agents
            if str(agent.get("name") or "").startswith("delivery-scheduler-") and agent.get("cwd")
        }
        busy_names = {
            row.scheduler
            for repo_path in repo_paths
            for row in fs.active_rows(repo_path)
            if row.scheduler
        }
        for url, origin in self.state["origins"].items():
            # shared 子单合入父单 release 并 wrapup（INDEX 终态）后即完成，不再靠未关闭的子 issue 锁死调度者
            if origin.get("is_subtask") and str(origin.get("release_mode") or "").lower() == "shared":
                continue
            repo_path = origin.get("repo")
            if repo_path:
                try:
                    owner_sched = fs.owner_of(url, repo_path, agents).get("scheduler")
                except Exception:
                    owner_sched = None
                if owner_sched:
                    busy_names.add(str(owner_sched))
        return busy_names

    @staticmethod
    def _active_claimed_panes(fs: Any, now: float) -> set[str]:
        """读取 find-scheduler.py 仍在占座期内的 pane id，避免回收刚被入口选中或刚启动的调度者。"""
        claims_fn = getattr(fs, "claims_path", None)
        claims_path = claims_fn() if callable(claims_fn) else getattr(fs, "CLAIMS_PATH", None)
        ttl_s = float(getattr(fs, "CLAIM_TTL_S", 600))
        if not claims_path or not Path(claims_path).is_file():
            return set()
        try:
            raw = json.loads(Path(claims_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        if not isinstance(raw, dict):
            return set()
        claimed: set[str] = set()
        for pane, at in raw.items():
            try:
                if now - float(at) < ttl_s:
                    claimed.add(str(pane))
            except (TypeError, ValueError):
                continue
        return claimed

    def _known_subtask_tasks(self, fs: Any) -> set[str]:
        """收集收件箱已知的全部子单任务标识（涵盖在途、已关与 subtasks 索引）。"""
        tasks: set[str] = set()
        for bucket in ("origins", "closed_origins"):
            for url, origin in (self.state.get(bucket) or {}).items():
                if not isinstance(origin, Mapping) or not origin.get("is_subtask"):
                    continue
                tid = default_task_id(origin)
                if tid:
                    tasks.add(tid)
                url_tid = fs.task_id_for(str(url))
                if url_tid:
                    tasks.add(url_tid)
        for curl, meta in (self.state.get("subtasks") or {}).items():
            url_tid = fs.task_id_for(str(curl))
            if url_tid:
                tasks.add(url_tid)
            if isinstance(meta, Mapping):
                child_iid = meta.get("child_iid")
                parent_url = str(meta.get("parent_url") or "")
                project = GP.extract_project_from_web_url(parent_url) if parent_url else ""
                if project and child_iid is not None:
                    tasks.add(f"{project.replace('/', '-')}-{child_iid}")
        return tasks

    def _in_reap_launch_grace(self, now: float) -> bool:
        for ts in (self.state.get("launched_at") or {}).values():
            try:
                if 0 <= now - float(ts) < REAP_LAUNCH_GRACE_S:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def reap_idle_schedulers(self) -> list[str]:
        """自动关闭已完工的空闲调度者窗格（含子单与普通单；默认每仓保留 0 个，关闭单窗格 tab）。

        安全护栏：近期刚走入口（launch 宽限期）、仍在占座期、名下有未收尾任务或活跃成员/后台锁、
        名下仍有存活子代理、或所在 tab 含其他终端时一律跳过，绝不误关。
        """
        now = float(self.now())
        if self._in_reap_launch_grace(now):
            return []

        panes = self._hc_list_terminals(detailed=True)
        if panes is None:
            return []
        agents = [t for t in panes if HR.is_agent_terminal(t)]

        tab_pane_count: dict[str, int] = {}
        live_children_by_parent: dict[str, int] = {}
        for p in panes:
            tab_id = str(p.get("tab_id") or "")
            if tab_id:
                tab_pane_count[tab_id] = tab_pane_count.get(tab_id, 0) + 1
            parent_id = str(p.get("parent") or "")
            if parent_id:
                live_children_by_parent[parent_id] = live_children_by_parent.get(parent_id, 0) + 1

        fs = find_scheduler_module()
        busy_names = self._busy_scheduler_names(agents, fs)
        claimed = self._active_claimed_panes(fs, now)
        subtask_tasks = self._known_subtask_tasks(fs)

        latest_by_repo_sched: dict[tuple[str, str], Any] = {}
        repo_paths = {
            str(agent.get("cwd"))
            for agent in agents
            if str(agent.get("name") or "").startswith("delivery-scheduler-") and agent.get("cwd")
        }
        latest_fn = getattr(fs, "latest_rows", None) or getattr(fs, "read_index", None)
        if latest_fn is not None:
            for repo_path in repo_paths:
                real_repo = os.path.realpath(repo_path)
                for row in latest_fn(repo_path):
                    if row.scheduler:
                        latest_by_repo_sched[(real_repo, row.scheduler)] = row

        subtask_targets: list[tuple[Mapping[str, Any], str]] = []
        normal_by_repo: dict[str, list[tuple[Mapping[str, Any], str]]] = {}
        for agent in agents:
            name = str(agent.get("name") or "")
            pane = str(agent.get("pane_id") or "")
            status = str(agent.get("agent_status") or "")
            tab_id = str(agent.get("tab_id") or "")
            cwd = str(agent.get("cwd") or "")
            if not name.startswith("delivery-scheduler-") or not pane:
                continue
            if status not in ("idle", "done"):
                continue
            if pane in claimed or name in busy_names:
                continue
            if self._scheduler_has_active_members(name, pane, agents):
                continue
            if live_children_by_parent.get(pane, 0) > 0:
                continue
            if tab_id and tab_pane_count.get(tab_id, 0) > 1:
                continue
            real_cwd = os.path.realpath(cwd) if cwd else ""
            latest_row = latest_by_repo_sched.get((real_cwd, name)) if real_cwd else None
            if latest_row is not None and latest_row.open:
                continue
            last_task = str(latest_row.task) if latest_row is not None else ""
            if last_task and last_task in subtask_tasks:
                subtask_targets.append((agent, last_task))
            else:
                normal_by_repo.setdefault(real_cwd, []).append((agent, last_task))

        sessions: dict[str, Any] = self.state.get("scheduler_sessions") or {}
        close_plan: list[tuple[Mapping[str, Any], str, str]] = [
            (agent, "subtask", last_task) for agent, last_task in subtask_targets
        ]
        keep = self.max_idle_schedulers_per_repo
        for _repo_key, idle_items in normal_by_repo.items():
            if len(idle_items) <= keep:
                continue
            ordered = sorted(
                idle_items,
                key=lambda item: (
                    float((sessions.get(str(item[0].get("pane_id") or "")) or {}).get("last_activity_at") or 0.0),
                    str(item[0].get("pane_id") or ""),
                ),
            )
            surplus = ordered[:-keep] if keep > 0 else ordered
            reason_kind = "surplus" if keep > 0 else "finished"
            for agent, last_task in surplus:
                close_plan.append((agent, reason_kind, last_task))

        if not close_plan:
            return []

        closed: list[str] = []
        for agent, kind, last_task in close_plan:
            name = str(agent["name"])
            pane = str(agent["pane_id"])
            res = self._exec(["hc", "kill", "--json", pane])
            if res.returncode == 0:
                self._exec(["hc", "rm", "--json", pane])
                sessions.pop(pane, None)
                closed.append(name)
                log(f"closed idle {kind} scheduler {name} ({pane}, task={last_task or '-'})")
            else:
                log(f"failed to close idle {kind} scheduler {name} ({pane}): {(res.stderr or res.stdout).strip()[:160]}")
        if closed:
            save_state(self.state)
        return closed

    @staticmethod
    def _resolve_agent_session_file(agent: Mapping[str, Any]) -> str:
        """解析调度者底层会话文件路径；UUID 类（如 agy）返回空串改走轮次与派发判定。"""
        session_obj = agent.get("agent_session") if isinstance(agent.get("agent_session"), Mapping) else {}
        session_kind = str(session_obj.get("kind") or "")
        session_val = str(session_obj.get("value") or "")
        if session_val:
            if session_kind == "path" or (not session_kind and Path(session_val).is_absolute()):
                return session_val
            return ""
        # hc 终端未显式标 hwf.session 时，仅对纯文件型 Agent 在具备 created_ms 与 cwd 时按时间窗发现会话文件
        kind = str(agent.get("agent") or "").lower()
        if kind in ("omp", "codex", "droid") and agent.get("cwd") and agent.get("created_ms"):
            discovered = HR.discover_session(agent, use_lsof=False)
            if discovered and discovered[1] and Path(discovered[1]).is_absolute():
                return str(discovered[1])
        return ""

    def rotate_oversized_idle_schedulers(self) -> list[str]:
        """接新单或轮询收尾时，为名下无任何在途任务且超限/曾跑过活的空闲调度者自动开新会话（兼容 agy）。"""
        agents = self._hc_list_agents(detailed=True)
        if not agents:
            return []
        now = float(self.now())
        sessions: dict[str, Any] = self.state.get("scheduler_sessions") or {}
        candidates: list[tuple[dict[str, Any], str]] = []
        for agent in agents:
            name = str(agent.get("name") or "")
            pane = str(agent.get("pane_id") or "")
            status = str(agent.get("agent_status") or "")
            session_file = self._resolve_agent_session_file(agent)
            if not name.startswith("delivery-scheduler-") or not pane:
                continue
            if status == "working":
                entry = self._touch_scheduler_session(pane, name=name)
                # 刚由系统自动清脑投递接力提示词导致的短暂 working，不得伪造 turns=1 引发重复自激清脑
                if not entry.get("needs_real_activity") and int(entry.get("turns") or 0) == 0:
                    entry["turns"] = 1
                continue
            if status not in ("idle", "done"):
                continue
            if session_file:
                try:
                    size = Path(session_file).stat().st_size
                except OSError:
                    continue
                if size > MAX_IDLE_SCHEDULER_SESSION_BYTES:
                    candidates.append((agent, f"{size / (1024 * 1024):.1f}MB"))
            else:
                # agy 等无 agent_session 文件路径的空闲调度者：仅当确实产生过业务轮次或成员派发时才纳入空闲轮转
                meta = sessions.get(pane) if isinstance(sessions.get(pane), Mapping) else {}
                turns = int(meta.get("turns") or 0)
                started_at = float(meta.get("started_at") or now)
                dispatches = self._count_scheduler_dispatches_since(name, started_at)
                if not meta.get("needs_real_activity") and (turns > 0 or dispatches > 0):
                    candidates.append((agent, f"turns={turns}, dispatches={dispatches}"))
        if not candidates:
            return []
        fs = find_scheduler_module()
        busy_names = self._busy_scheduler_names(agents, fs)
        claimed = self._active_claimed_panes(fs, now)
        rotated: list[str] = []
        for agent, reason in candidates:
            name = str(agent["name"])
            pane = str(agent["pane_id"])
            if pane in claimed or name in busy_names:
                continue
            if self._scheduler_has_active_members(name, pane, agents):
                log(f"skip rotating scheduler {name} ({pane}): active member or background wait still running")
                continue
            res = self._exec([sys.executable, str(RESET_SESSION), pane])
            if res.returncode == 0:
                rotated.append(name)
                self._reset_scheduler_session_counter(pane, clear_task=True)
                save_state(self.state)
                log(f"rotated oversized idle scheduler {name} ({pane}, {reason}) -> {res.stdout.strip()}")
            else:
                log(f"skip rotating scheduler {name} ({pane}): {res.stderr.strip()}")
        return rotated

    def auto_clear_long_schedulers(self) -> list[str]:
        """长任务中途防爆兜底：按真实工作负载（外部轮次、成员派发量或会话体积）在安全断点瘦身 STATE 并 /clear 续跑。

        注意：不再使用过夜墙钟时长（4h）触发，防止等待用户回复的干净会话被反复误清或自激循环。
        """
        sessions: dict[str, Any] = self.state.get("scheduler_sessions") or {}
        if not sessions:
            return []
        agents = self._hc_list_agents(detailed=True)
        if not agents:
            return []

        now = float(self.now())
        agent_by_pane = {str(a.get("pane_id") or ""): a for a in agents if a.get("pane_id")}
        fs = find_scheduler_module()
        repo_paths = set(self.projects.values()) | {
            str(origin.get("repo")) for origin in self.state["origins"].values() if origin.get("repo")
        }
        origin_url_by_repo_task: dict[tuple[str, str], str] = {}
        for o_url, origin in self.state["origins"].items():
            if not isinstance(origin, Mapping):
                continue
            o_repo = str(origin.get("repo") or "")
            o_task = default_task_id(origin) or ""
            if o_repo and o_task:
                origin_url_by_repo_task[(os.path.realpath(o_repo), o_task)] = str(o_url)

        active_by_sched: dict[str, tuple[str, str, str]] = {}
        for repo_path in repo_paths:
            real_repo = os.path.realpath(repo_path)
            for row in fs.active_rows(repo_path):
                row_sched = str(getattr(row, "scheduler", "") or "")
                row_task = str(getattr(row, "task", "") or "")
                if row_sched and row_task:
                    row_url = origin_url_by_repo_task.get((real_repo, row_task), "")
                    active_by_sched[row_sched] = (repo_path, row_task, row_url)

        over_limit: dict[str, tuple[dict[str, Any], dict[str, Any], str, str, str]] = {}
        state_dirty = False
        for pane, meta in list(sessions.items()):
            if not isinstance(meta, dict):
                continue
            agent = agent_by_pane.get(pane)
            if not agent:
                continue
            name = str(agent.get("name") or "")
            status = str(agent.get("agent_status") or "")
            if not name.startswith("delivery-scheduler-"):
                continue

            repo = str(meta.get("repo") or "")
            task = str(meta.get("task") or "")
            if name in active_by_sched:
                active_repo, active_task, active_url = active_by_sched[name]
                # 以 INDEX.md 中真实活跃归属为准，自动纠正复用窗格残留的旧任务绑定
                if repo != active_repo or task != active_task or (active_url and str(meta.get("url") or "") != active_url):
                    meta["repo"] = active_repo
                    meta["task"] = active_task
                    if active_url:
                        meta["url"] = active_url
                    elif task != active_task:
                        meta.pop("url", None)
                    state_dirty = True
                repo, task = active_repo, active_task

            if status not in ("idle", "done"):
                continue

            turns = int(meta.get("turns") or 0)
            started_at = float(meta.get("started_at") or now)
            dispatches = self._count_scheduler_dispatches_since(name, started_at, task=task)
            if dispatches > 0 and meta.get("needs_real_activity"):
                meta["needs_real_activity"] = False
                state_dirty = True
            if meta.get("needs_real_activity"):
                continue

            session_file = self._resolve_agent_session_file(agent)
            session_size = 0
            if session_file:
                try:
                    session_size = Path(session_file).stat().st_size
                except OSError:
                    session_size = 0

            reason = ""
            if turns >= self.scheduler_max_turns:
                reason = f"turns={turns}>={self.scheduler_max_turns}"
            elif dispatches >= self.scheduler_max_dispatches:
                reason = f"dispatches={dispatches}>={self.scheduler_max_dispatches}"
            elif session_size > MAX_IDLE_SCHEDULER_SESSION_BYTES:
                reason = f"session_size={session_size / (1024 * 1024):.1f}MB"
            if reason:
                over_limit[pane] = (meta, agent, repo, task, reason)

        if state_dirty and not over_limit:
            save_state(self.state)
        if not over_limit:
            return []

        cleared: list[str] = []
        for pane, (meta, _agent, repo, task, reason) in over_limit.items():
            name = str(_agent.get("name") or "")
            # 安全断点守卫：名下仍有活跃/阻塞成员、后台等待或刚退出冷却期时绝不打断
            if self._scheduler_has_active_members(name, pane, agents, task=task):
                log(f"defer auto-clear for {name} ({pane}, {reason}): active member or background wait still running")
                continue
            if not repo or not task:
                continue
            state_file = Path(repo) / ".hwf" / "tmp" / task / "STATE.md"
            if not state_file.is_file():
                continue

            # 先归档瘦身 STATE.md，再安全清屏并重投精简接力指令
            self._exec([sys.executable, str(TASK_RECORD), "state-compact", "--repo", repo, "--task", task])
            reset_res = self._exec([sys.executable, str(RESET_SESSION), pane])
            if reset_res.returncode != 0:
                log(f"auto-clear reset failed for {name} ({pane}): {reset_res.stderr.strip()}")
                continue
            # 标记 needs_real_activity=True：在出现新外部消息或新成员派发前，禁止被接力唤醒再次触发清脑
            self._reset_scheduler_session_counter(pane, needs_real_activity=True)
            self._touch_scheduler_session(pane, task=task, repo=repo, url=str(meta.get("url") or ""), name=name)
            resume_text = (
                f"[GitLab 收件箱] 长任务上下文自动清脑续跑（{reason}），你已在新会话中。你是任务 {task} 的调度者："
                '先读 ~/.hwf/PROTOCOL.md，用 hc get "$HC_TERMINAL_ID" 核对登记身份（不要改名），再读取 '
                f"{state_file} 恢复状态并继续推进当前未完成工作；如当前正在等待用户回复或子单完成，保持等待即可，不要向用户发多余问候。"
            )
            self.prompt(pane, resume_text, count_turn=False)
            cleared.append(name)
            save_state(self.state)
            log(f"auto-cleared long scheduler {name} ({pane}, {reason}) -> {reset_res.stdout.strip()}")
        if state_dirty and not cleared:
            save_state(self.state)
        return cleared

    def launch(self, repo: str, task: str, key: str, url: str | None = None) -> bool:
        """走 team-up 入口；key（任务标识或 issue URL）冷却期内不重复走，返回是否已发出。

        url 是发起 issue 时带上它记录的模型与思考强度，接手的新调度者用同样参数。
        """
        if time.time() - self.state["launched_at"].get(key, 0) < LAUNCH_COOLDOWN_S:
            log(f"{key}: entry launched recently, waiting for scheduler to register")
            return False
        self.rotate_oversized_idle_schedulers()
        origin = self.state["origins"].get(url or "") or {}
        cmd = [
            sys.executable, str(START_SCHEDULER), "--launch",
            "--repo", repo,
            "--task", f"{task}{NOTIFY_REMINDER}",
        ]
        if origin.get("model"):
            cmd.extend(["--model", str(origin["model"])])
        if origin.get("thinking"):
            cmd.extend(["--thinking", str(origin["thinking"])])
        result = self._exec(cmd, cwd=repo, timeout=LAUNCH_TIMEOUT_S)
        if result.returncode != 0:
            raise InboxError(f"start-scheduler --launch failed: {result.stderr.strip() or result.stdout.strip()}")
        self.state["launched_at"][key] = time.time()
        save_state(self.state)
        return True

    def scheduler_params(self, description: str) -> tuple[str, str, str]:
        """从 issue 描述读 `/model <模型>`、`/thinking <强度>` 行，返回 (模型, 思考强度, 错误说明)。

        当调度者工具为 omp 时，用 `omp models find` 精确核验模型与可选思考档位；
        若在 roles.yaml 中把调度者切换为其他工具，则按通用思考档位核验并透传模型名。
        """
        found = {m.group(1).lower(): m.group(2) for line in (description or "").splitlines()
                 if (m := PARAM_LINE.match(line))}
        model, thinking = found.get("model", ""), found.get("thinking", "").lower()
        levels: Sequence[str] = THINKING_LEVELS
        sched_role = RC.resolve_team_role("scheduler", hwf_home=HWF_HOME) or {}
        sched_tool = str(sched_role.get("tool") or "omp").strip().lower()
        if model and sched_tool == "omp":
            result = self._exec(["omp", "models", "find", model, "--json"])
            if result.returncode != 0:
                raise InboxError(f"omp models find failed: {result.stderr.strip()}")
            candidates = json.loads(result.stdout)["models"]
            exact = [c for c in candidates if model in (c["selector"], c["id"])]
            if len(exact) != 1:
                hint = "、".join(f"`{c['selector']}`" for c in candidates[:5])
                return "", "", f"找不到唯一的模型 `{model}`。" + (f"相近的有：{hint}。" if hint else "")
            model, levels = exact[0]["selector"], exact[0].get("thinking") or THINKING_LEVELS
        if thinking and thinking not in levels:
            return "", "", f"思考强度 `{thinking}` 不可用，可选：{'、'.join(levels)}。"
        return model, thinking, ""

    def prompt(self, pane: str, text: str, *, count_turn: bool = True) -> bool:
        result = self._exec(["hc", "send", "--json", pane, text + NOTIFY_REMINDER])
        if result.returncode != 0:
            log(f"prompt to {pane} rejected: {result.stderr.strip()}")
            return False
        if count_turn:
            self._touch_scheduler_session(pane, increment_turns=True)
            save_state(self.state)
        return True

    def reset(self, pane: str, task: str) -> str | None:
        """调 reset-session.py 开新会话并让调度者接续；未确认换会话返回 None，由下一轮重试。"""
        result = self._exec([sys.executable, str(RESET_SESSION), pane])
        if result.returncode != 0:
            log(f"reset {task}: {result.stderr.strip()}; retry next round")
            return None
        self._reset_scheduler_session_counter(pane)
        save_state(self.state)
        self.prompt(pane, (
            f"[GitLab 收件箱] 用户要求清空上下文，你已在新会话中。你是任务 {task} 的调度者：先读 "
            '~/.hwf/PROTOCOL.md，用 hc get "$HC_TERMINAL_ID" 核对登记身份（不要改名），再按 .hwf/tmp/INDEX.md 与该任务 '
            "STATE.md 接续；在 STATE 记录新会话。结束回合或收到关闭通知前，按 ~/.hwf/PROTOCOL.md 门槛 3–4 核验交付证据与剩余工作。"),
            count_turn=False)
        return result.stdout

    def comment(self, where: Mapping[str, Any], body: str) -> None:
        """在 issue 下评论；where 只需 project_id 与 iid（发起 issue 记录和待办 target 都有）。"""
        self.api(
            f"projects/{where['project_id']}/issues/{where['iid']}/notes",
            "POST",
            payload={"body": body},
        )

    # ---- 投递 ----

    def _expected_task_id(self, url: str) -> str | None:
        task_id_for = getattr(find_scheduler_module(), "task_id_for", None)
        if callable(task_id_for):
            tid = task_id_for(url)
            if tid:
                return str(tid)
        origin = self.state["origins"].get(url)
        return default_task_id(origin) if isinstance(origin, Mapping) else None

    def deliver(self, repo: str, url: str, text: str, mode: str = CHAT) -> str | None:
        """发给负责该 issue 的调度者；没有在线负责人时把消息作为需求走入口（按 mode 决定对话还是交付）。

        已是独立发起 issue（在 `origins` 中，含刚收到 `/go` 登记的新单和拆单子单）时，只认本 issue 自身任务行，
        忽略其他任务 STATE.md 顺带提及返回的归属，避免被误塞进来源任务会话或卡进对方冷却锁；
        非发起 issue 命中离线借用归属走入口时，同样改用本 issue URL 作冷却键，避免同源多单互锁。

        返回给用户的回执（None 表示没送出，下一轮重试）。调度者在一个回合里时，agy 角色会在当前步骤后立即读入补充消息，
        其他按回合排队的执行体可能要等回合结束；回执只确认消息转交，不代表已执行或完成。
        """
        task, pane = self.owner(repo, url)
        expected_task = self._expected_task_id(url)
        same_task_fn = getattr(find_scheduler_module(), "is_same_issue_task", None)
        same_task = (
            bool(same_task_fn(task, expected_task))
            if (task and expected_task and callable(same_task_fn))
            else (task == expected_task)
        )
        borrowed_owner = bool(task and expected_task and not same_task)
        if borrowed_owner and url in self.state["origins"]:
            task, pane = None, None
            borrowed_owner = False
        if pane:
            if not self.prompt(pane, text):
                return None
            self._touch_scheduler_session(pane, task=task or "", repo=repo, url=url)
            self.promote_watched_active(url)
            save_state(self.state)
            return f"已收到，已转交目标 issue {url} 的消息，等待调度者回复。"
        launch_key = url if borrowed_owner else (task or url)
        if not self.launch(repo, self.entry_task(text, mode), launch_key, url):
            return None
        if self.promote_watched_active(url):
            save_state(self.state)
        return f"已收到目标 issue {url} 的消息。目前没有在线负责人，已转交调度入口，等待接手后回复。"

    @staticmethod
    def entry_task(text: str, mode: str) -> str:
        """入口需求文本：对话模式加前缀，team-up 的调度者据此只读答疑、不跑交付流程。"""
        return f"{CHAT_TAG}{text}" if mode == CHAT else text

    def mode_of(self, url: str) -> str:
        """发起 issue 的模式；旧记录没有 mode 字段，按当时的规则视为交付。非发起 issue 一律对话。"""
        origin = self.state["origins"].get(url)
        return str(origin.get("mode", DELIVER)) if origin is not None else CHAT

    def handle_reset(self, url: str, origin: Mapping[str, Any], note: Mapping[str, Any]) -> bool:
        """处理发起 issue 里的清空指令；返回 False 表示下一轮重试。"""
        task, pane = self.owner(origin["repo"], url)
        if task is None:
            self.comment(origin, f"@{note['author']['username']} 这个 issue 现在没有对应的交付记录，无需清空。")
            return True
        if pane is None:
            # 原调度者已退出或已在负责别的任务：走入口时本来就是新会话，按任务记录接续。
            text = f"{url}（GitLab 收件箱：用户要求清空上下文后接续，note_{note['id']}）"
            return self.launch(origin["repo"], self.entry_task(text, self.mode_of(url)), task, url)
        session = self.reset(pane, task)
        if session is None:
            return False
        self.comment(origin, f"@{note['author']['username']} 已清空调度者上下文（新会话 `{Path(session).stem}`），"
                             "它会按任务记录接着做。")
        return True

    def handle_notify(self, url: str, repo: str, note: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
        """`/免打扰`、`/详尽`：切换本交付的通知模式；返回 False 表示下一轮重试。"""
        user = note["author"]["username"]
        command = self.words(note["body"])[0].lower()
        mode = NOTIFY_COMMANDS[command]
        label, effect = NOTIFY_LABELS[mode]
        task, _ = self.owner(repo, url)
        if task is None:
            self.comment(where, f"@{user} 这个 issue 现在没有对应的交付，开工后再发 {command}。")
            return True
        text = (f"[GitLab 收件箱] 用户在 {url}#note_{note['id']} 发出 {command}：把本交付的通知模式切换为「{label}」，"
                "写进 STATE 顶部「通知模式」（附该 note 链接），之后按 ~/.hwf/protocol/communication.md「通知模式」执行。"
                "收件箱已在 issue 回复确认，你不要再发确认评论。")
        receipt = self.deliver(repo, url, text, self.mode_of(url))
        if receipt is None:
            return False
        origin = self.state["origins"].get(url)
        if origin is not None:
            origin["notify"] = mode
            save_state(self.state)
        self.comment(where, f"@{user} 已切到{label}模式，{effect}。{receipt}")
        return True

    @staticmethod
    def is_from_feishu(body: str) -> bool:
        lines = body.rstrip().rsplit("\n", 1)
        return bool(lines) and lines[-1].strip() in FEISHU_SUFFIXES

    def words(self, body: str) -> list[str]:
        """仅供命令解析：去掉末行飞书桥尾注和 @本账号，转交消息仍保留原文。"""
        lines = body.rstrip().rsplit("\n", 1)
        if len(lines) == 2 and lines[-1].strip() in FEISHU_SUFFIXES:
            body = lines[0]
        return [w for w in body.split() if w.lower() != f"@{self.me}".lower()]

    def is_command(self, body: str, commands: frozenset[str]) -> bool:
        """去掉 @本账号 后只剩一个指令词才算指令。"""
        words = self.words(body)
        return len(words) == 1 and words[0].lower() in commands

    @staticmethod
    def _body_has_question(body: str) -> bool:
        """去掉飞书尾注和 URL 后，判断用户回复是否包含显式问号（区分纯确认与带疑问的追问）。"""
        lines = body.rstrip().rsplit("\n", 1)
        if len(lines) == 2 and lines[-1].strip() in FEISHU_SUFFIXES:
            body = lines[0]
        no_urls = re.sub(r"https?://\S+", "", body)
        return "?" in no_urls or "？" in no_urls

    @staticmethod
    def _resume_stage_hint(resumed: str) -> str:
        match = re.search(r"已改回「([^」]+)」", resumed)
        return f"（已切回「{match.group(1)}」）" if match else ""

    def handle_go(self, url: str, repo: str, note: Mapping[str, Any], where: Mapping[str, Any],
                  *, natural_flow: str | None = None, resumed: str = "") -> bool:
        """`/go [模式] [补充说明]`、独立模式指令或 Jev 高把握识别的自然开工指令：切到交付，必要时登记发起 issue。"""
        user = note["author"]["username"]
        words = self.words(note["body"])
        if natural_flow in ("standard", "debug", "minimal"):
            flow_mode = natural_flow
            rest = words
            extra = " ".join(words)
            trigger_label = "明确开工指令"
        else:
            rest = words[1:] if words[0].lower() in GO_COMMANDS else words
            if len(rest) >= 2 and "".join(rest[:2]).lower() in DEBUG_WORDS:
                used = 2
                mode_token = "".join(rest[:2]).lower()
            elif rest and rest[0].lower() in DEBUG_WORDS:
                used = 1
                mode_token = rest[0].lower()
            else:
                used = 0
                mode_token = ""
            flow_mode = "minimal" if mode_token in MINIMAL_WORDS else ("debug" if used > 0 else "standard")
            extra = " ".join(rest[used:])
            trigger_label = "/go" if words[0].lower() in GO_COMMANDS else "独立模式指令"
        origin = self.state["origins"].get(url)
        if origin is not None and self.mode_of(url) == DELIVER:
            if flow_mode in ("debug", "minimal"):
                mode_name = "极简模式" if flow_mode == "minimal" else "debug 模式"
                mode_note = (
                    f"\n[模式切换] 用户已显式切入{mode_name}："
                    "按 ~/.hwf/PROTOCOL.md 免等用户确认验收条件，将验收清单与路径口径记入 STATE.md 后直接自动推进。"
                )
                forwarded = self.deliver(repo, url, self.message(url, note, True) + resumed + mode_note, DELIVER) is not None
            else:
                forwarded = bool(rest) and self.deliver(repo, url, self.message(url, note, True) + resumed, DELIVER) is not None
            self._ensure_delivery_labels(url, where, repo=repo, keep_waiting_stage=False)
            self.comment(where, f"@{user} 这个 issue 已经在交付流程中了。" + ("补充说明已转给调度者。" if forwarded else ""))
            return True
        if flow_mode == "debug":
            flow = ("用户明确要求 debug 模式：免等待用户确认验收条件与整项代码评审，直接自动推进——"
                    "按 ~/.hwf/PROTOCOL.md debug 短路径领取普通开发角色 dev/dev-fe/dev-be，"
                    "保留本地单元测试先红后绿留证；develop 部署后由独立 test 做真实自动化验收，"
                    "通过后提交 MR 到 release-<根编号>（不自动合并 main），按此流程")
        elif flow_mode == "minimal":
            flow = ("用户明确要求极简模式：免等待用户确认验收条件与整项代码评审，直接把验收清单与路径口径记入 STATE.md 并自动推进——"
                    "按 ~/.hwf/PROTOCOL.md 极简短路径领取普通开发角色 dev/dev-fe/dev-be，"
                    "保留本地单元测试与 semantic-lint；develop 部署后由独立 test 做真实自动化验收，"
                    "通过后提交 MR 到 release-<根编号>（不自动合并 main）；若动手发现超界或不可逆风险自动升级常规评审，按此流程")
        else:
            flow = ("按 ~/.hwf/PROTOCOL.md 进入自由交付（按门槛 1 轻读摸底分流："
                    "局部简单单进入极简短路径，免等用户确认验收条件直接自动推进；常规/复杂单确认验收卡后推进）")
        go = (f"[GitLab 收件箱] 用户在 {url}#note_{note['id']} 发出 {trigger_label}：从对话模式切换到交付流程，"
              f"{flow}交付这个 issue（发起人 @{user}）。"
              + (f"\n用户补充：{extra}" if extra else ""))
        if origin is None and where.get("state", "opened") != "opened":
            self.comment(where, f"@{user} 这个 issue 已关闭，重新打开后再发 /go。")
            return True
        created = origin is None
        if created:
            # 在普通 issue 上 /go：它就成了发起 issue，之后的评论和关闭都按发起 issue 处理。
            model, thinking, error = self.scheduler_params(where.get("description", ""))
            if error:
                self.comment(where, f"@{user} {error}改好 issue 描述里的 `/model`、`/thinking` 后再发 /go。")
                return True
            project = (
                where.get("project")
                or GP.extract_project_from_web_url(url)
                or next((p for p, r in self.projects.items() if r == repo), "")
            )
            origin = {"project": project,
                      "project_id": where["project_id"], "iid": where["iid"], "repo": repo,
                      "initiator": user, "last_note_id": note["id"], "model": model, "thinking": thinking}
            self.state["origins"][url] = origin  # 先登记，launch 才能按它的模型参数启动
        try:
            receipt = self.deliver(repo, url, go, DELIVER)
        except InboxError:
            if created:
                del self.state["origins"][url]
            raise
        if receipt is None:
            if created:
                del self.state["origins"][url]
            return False
        origin["mode"] = DELIVER
        self.promote_watched_active(url)
        self._ensure_delivery_labels(url, where, repo=repo, keep_waiting_stage=False)
        save_state(self.state)
        mode_hint = (
            "（debug 模式：免确认验收条件，普通开发角色保留单测，develop 部署后自动化验收，通过后提交 release MR）"
            if flow_mode == "debug"
            else "（极简模式：免确认验收条件，自动推进开发与单测，develop 部署后自动化验收，通过后提交 release MR）"
            if flow_mode == "minimal"
            else ""
        )
        if resumed:
            stage_hint = self._resume_stage_hint(resumed)
            self.comment(
                where,
                f"@{user} 已收到确认，开始跑交付流程{mode_hint}{stage_hint}，完成后直接交卷。\n\n<!-- hwf-kind:record -->",
            )
        else:
            self.comment(where, f"@{user} 开始跑交付流程{mode_hint}。{receipt}")
        return True

    def _ensure_delivery_labels(
        self,
        url: str,
        where: Mapping[str, Any],
        *,
        repo: str = "",
        labels: Sequence[str] | None = None,
        keep_waiting_stage: bool = True,
    ) -> None:
        """进入或推进交付流程时统一补齐标准类型标签（需求/子任务）与单进度标签，并清掉备忘或非标状态标签。"""
        base = f"projects/{where['project_id']}/issues/{where['iid']}"
        current: Sequence[str] | None = labels
        if current is None:
            current = where.get("labels")
        if current is None:
            current = self.labels_seen.get(url)
        if current is None:
            try:
                detail = self.api(base) or {}
            except InboxError as exc:
                log(f"read labels failed for {url}: {exc}")
                return
            if isinstance(detail, Mapping) and detail.get("state") == "closed":
                return
            raw = detail.get("labels") if isinstance(detail, Mapping) else None
            if not isinstance(raw, list):
                return
            current = raw
        if where.get("state") == "closed":
            return
        task_id = self._expected_task_id(url) or default_task_id(where)
        fallback_stage = (
            GP.infer_delivery_stage_from_task(repo, task_id) if repo and task_id else None
        ) or TODO_STAGE_LABEL
        add, remove, next_labels = GP.plan_stage_label_update(
            current,
            fallback_stage,
            ensure_type=True,
            remove_memo=True,
            keep_existing_stage=True,
            keep_waiting_stage=keep_waiting_stage,
        )
        if not add and not remove:
            self.labels_seen[url] = list(next_labels)
            return
        params: list[str] = []
        if remove:
            params.append(f"remove_labels={quote(','.join(remove))}")
        if add:
            params.append(f"add_labels={quote(','.join(add))}")
        try:
            self.api(f"{base}?{'&'.join(params)}", "PUT")
        except InboxError as exc:
            log(f"sync delivery labels failed for {url}: {exc}")
            return
        self.labels_seen[url] = list(next_labels)
        log(f"{url}: synced delivery labels (remove={','.join(remove) or '-'}, add={','.join(add) or '-'})")

    def _promote_memo_issue(self, url: str, where: Mapping[str, Any]) -> None:
        """兼容入口：备忘轻单与普通交付单统一走 _ensure_delivery_labels。"""
        self._ensure_delivery_labels(url, where, keep_waiting_stage=False)

    def _should_trigger_memo_note(self, note: Mapping[str, Any]) -> bool:
        """备忘轻单平时免打扰：仅当评论显式 @本账号，或发出 /go、debug 模式、/status 指令时才触发。"""
        body = str(note.get("body") or "")
        if f"@{self.me}".lower() in body.lower():
            return True
        if self.is_command(body, STATUS_COMMANDS):
            return True
        words = self.words(body)
        return bool(words and (
            words[0].lower() in GO_COMMANDS
            or (len(words) <= 2 and "".join(words).lower() in DEBUG_WORDS)
        ))

    def resume_stage(self, url: str, where: Mapping[str, Any]) -> str:
        """用户回复了「等你处理」的 issue：把进度标签改回进入等待前的阶段，返回给调度者的说明（没改返回空）。

        调度者常忘了在用户答复后改回（2026-11-13 #481 停在等你处理 40 分钟，秘书一直以为要用户处理），
        所以由收件箱兜底；用户的回复若只是追问、仍要他处理，调度者再改回 `状态:等你处理`。
        找不到之前的阶段（例如首建就是等你处理）就不动。失败只记日志，不影响转交。
        """
        labels = where.get("labels")
        if labels is None:
            labels = self.labels_seen.get(url)
        if labels is not None and WAITING_LABEL not in labels:
            return ""
        base = f"projects/{where['project_id']}/issues/{where['iid']}"
        try:
            if labels is None:
                labels = (self.api(base) or {}).get("labels", [])
                if WAITING_LABEL not in labels:
                    return ""
            stage = previous_stage(self.api(f"{base}/resource_label_events?per_page=100") or [])
            if stage is None:
                return ""
            self.api(f"{base}?add_labels={quote(stage)}&remove_labels={quote(WAITING_LABEL)}", "PUT")
        except InboxError as exc:
            log(f"resume stage failed for {url}: {exc}")
            return ""
        self.labels_seen[url] = [l for l in labels if l != WAITING_LABEL] + [stage]
        log(f"{url}: {WAITING_LABEL} -> {stage} after user reply")
        return (f"\n[标签] 已改回「{stage}」；仍需要用户处理，改回「{WAITING_LABEL}」，根 issue 按实际阶段同步。")

    def ensure_type_label(self, url: str, origin: Mapping[str, Any], labels: Sequence[str] | None) -> None:
        """打开中的交付发起单缺类型标签或标准进度标签时自动兜底补齐（对话模式不动）。"""
        if origin.get("mode", DELIVER) == CHAT:
            return
        self._ensure_delivery_labels(
            url,
            origin,
            repo=str(origin.get("repo") or ""),
            labels=list(labels or ()),
            keep_waiting_stage=True,
        )

    def clear_stage_labels(self, url: str, where: Mapping[str, Any], labels: Sequence[str] | None = None) -> None:
        """已关闭的发起 issue 若仍残留 `状态:*` 标签，自动调用 PUT 移除，防止看板与巡检误判。"""
        stale = [label for label in (labels or []) if label.startswith(STAGE_PREFIX)]
        if not stale:
            return
        base = f"projects/{where['project_id']}/issues/{where['iid']}"
        try:
            self.api(f"{base}?remove_labels={quote(','.join(stale))}", "PUT")
        except InboxError as exc:
            log(f"clear stage labels failed for {url}: {exc}")
            return
        self.labels_seen[url] = [label for label in (labels or []) if not label.startswith(STAGE_PREFIX)]
        log(f"{url}: cleared stale stage labels on closed issue: {', '.join(stale)}")
    def handle_note(
        self,
        url: str,
        repo: str,
        note: Mapping[str, Any],
        where: Mapping[str, Any],
        *,
        recent_notes: Sequence[Mapping[str, Any]] | None = None,
    ) -> bool:
        """评论统一入口。返回 False 表示下一轮重试。

        `/status` 允许任何人查询；`/go`、自然语言开工、`/new`、`/quiet`、拍板选项仅限白名单用户（本人）。
        其他同事 `@机器人` 只会作为只读讨论/背景转交调度者，绝不触发代码修改或交付授权。
        """
        origin = self.state["origins"].get(url)
        author = note["author"]["username"]
        authorized = author in self.allowed
        if self.is_command(note["body"], STATUS_COMMANDS):
            try:
                status = self.status_text(repo, url, where)
            except InboxError as exc:
                log(f"Status query failed for {url}: {exc}")
                status = f"目标 issue {url} 的状态查询失败，无法确认当前进度；请稍后重试 /status。"
            self.comment(where, f"@{author} {status}")
            return True
        if authorized and origin is not None and origin.get("blocked_dialog") and author == origin["initiator"]:
            number = self.choice_of(note["body"])
            if number is not None:
                self.resume_stage(url, where)
                return self.handle_choice(url, origin, note, number)
        words = self.words(note["body"])
        if authorized:
            if words and (words[0].lower() in GO_COMMANDS or
                          (len(words) <= 2 and "".join(words).lower() in DEBUG_WORDS)):
                resumed = self.resume_stage(url, where)
                return self.handle_go(url, repo, note, where, resumed=resumed)
            if origin is not None and self.is_command(note["body"], RESET_COMMANDS):
                return self.handle_reset(url, origin, note)
            if self.is_command(note["body"], frozenset(NOTIFY_COMMANDS)):
                return self.handle_notify(url, repo, note, where)
            if words and not words[0].startswith("/") and self.mode_of(url) == CHAT:
                prev_agent = (
                    self._previous_agent_note_body(where, int(note.get("id") or 0), recent_notes=recent_notes)
                    if self.jev is not None
                    else ""
                )
                natural_flow = self._detect_natural_go_flow(" ".join(words), previous_agent_note=prev_agent)
                if natural_flow is not None:
                    resumed = self.resume_stage(url, where)
                    return self.handle_go(url, repo, note, where, natural_flow=natural_flow, resumed=resumed)
        resumed = self.resume_stage(url, where) if authorized else ""
        receipt = self.deliver(
            repo, url, self.message(url, note, origin is not None, authorized=authorized) + resumed, self.mode_of(url)
        )
        if receipt is None:
            return False
        if resumed and not self._body_has_question(str(note.get("body") or "")):
            stage_hint = self._resume_stage_hint(resumed)
            self.comment(
                where,
                f"@{author} 已收到确认并开始执行{stage_hint}，完成后直接交卷。\n\n<!-- hwf-kind:record -->",
            )
        else:
            self.comment(where, receipt)
        return True

    def _previous_agent_note_body(
        self,
        where: Mapping[str, Any],
        before_note_id: int,
        *,
        recent_notes: Sequence[Mapping[str, Any]] | None = None,
    ) -> str:
        """找出当前评论之前最近一条机器人实质回复，供自然开工判定识别「同意」等承接答复。"""
        notes: Sequence[Mapping[str, Any]] | None = recent_notes
        if notes is None and where.get("project_id") is not None and where.get("iid") is not None:
            try:
                raw = self.poll_api(
                    f"projects/{where['project_id']}/issues/{where['iid']}/notes?sort=desc&per_page=10"
                )
                notes = raw if isinstance(raw, list) else []
            except InboxError:
                return ""
        if not notes:
            return ""
        candidates = sorted(
            (n for n in notes if isinstance(n, Mapping) and int(n.get("id") or 0) < before_note_id),
            key=lambda n: int(n.get("id") or 0),
            reverse=True,
        )
        for item in candidates:
            if item.get("system"):
                continue
            author = str((item.get("author") or {}).get("username") or "")
            if not self.me or author != self.me:
                continue
            body = str(item.get("body") or "").strip()
            if not body:
                continue
            tag = _KIND_TAG_RE.search(body)
            if tag and tag.group(1) in ("record", "stage"):
                continue
            if any(snippet in body for snippet in _AUTO_RECEIPT_SNIPPETS):
                continue
            return _KIND_TAG_RE.sub("", body).strip()
        return ""

    def _detect_natural_go_flow(self, clean_body: str, *, previous_agent_note: str = "") -> str | None:
        """仅在对话模式下判断评论是否明确下达开工指令（noul >= 0.90）；拿不准或不可用时一律保持对话模式。"""
        if self.jev is None or not clean_body.strip():
            return None
        state_payload: dict[str, Any] = {"comment_body": clean_body[:2000]}
        if previous_agent_note.strip():
            state_payload["previous_agent_message"] = previous_agent_note.strip()[:2000]
        try:
            res = self.jev.decide(
                state=state_payload,
                questions={
                    "go_authorized": JC.Noul(
                        instructions=(
                            "On a GitLab issue currently in read-only discussion (CHAT) mode, does `comment_body` "
                            "explicitly tell the coding team to start implementing code or fixing the bug NOW "
                            "(including instructions like 'fix it in debug mode', 'go ahead with option A', 'start coding', "
                            "OR replying '同意' / '确认' / '可以' directly approving an acceptance checklist / go-ahead request "
                            "just posted in `previous_agent_message`), "
                            "rather than asking questions, requesting read-only investigation, casual acknowledgement without a go-ahead prompt, or hesitating?"
                        ),
                        criteria={
                            "true": (
                                "Direct go-ahead to implement code or fix the bug now (standard/debug/minimal mode), "
                                "or explicit approval (e.g. '同意'/'可以') directly answering a start-implementation / acceptance-card confirmation request in `previous_agent_message`."
                            ),
                            "false": "Questions, discussion, read-only analysis request, casual agreement to a pure analysis note without an explicit start-coding confirmation prompt, hesitation, or no clear instruction to modify code now.",
                        },
                    ),
                    "flow": JC.Choice(
                        "If code changes are authorized, which workflow is requested?",
                        {
                            "standard": "Normal feature or engineering delivery without explicitly requesting debug or minimal mode.",
                            "debug": "Explicitly mentions debug mode or bug-fix fast-track mode.",
                            "minimal": "Explicitly mentions minimal mode or fast-track delivery without confirmation (e.g. 极简/极简模式/minimal).",
                        },
                    ),
                },
            )
            go_min = JG.threshold_of("inbox_natural_go_min", JEV_GO_AUTH_MIN)
            dbg_min = JG.threshold_of("inbox_debug_flow_min", JEV_DEBUG_FLOW_MIN)
            go_prob = res.noul("go_authorized")
            if go_prob < go_min:
                JG.record_gate_event(
                    "gate3_inbox_go",
                    "stay_chat",
                    rules_evaluated=["go_authorized"],
                    near_misses={"go_authorized": go_prob} if (go_min - 0.15) <= go_prob < go_min else None,
                )
                return None
            flow, _, probs = res.choice("flow")
            if flow == "minimal" and probs.get("minimal", 0.0) >= dbg_min:
                chosen = "minimal"
            elif flow == "debug" and probs.get("debug", 0.0) >= dbg_min:
                chosen = "debug"
            else:
                chosen = "standard"
            JG.record_gate_event(
                "gate3_inbox_go",
                f"go_{chosen}",
                rules_evaluated=["go_authorized"],
                rules_triggered={"go_authorized": go_prob},
            )
            return chosen
        except JC.JevUnavailableError:
            return None

    def message(self, url: str, note: Mapping[str, Any], origin: bool, *, authorized: bool = True) -> str:
        if origin:
            kind = "发起 issue 的回复"
        elif f"@{self.me}".lower() in note["body"].lower():
            kind = "@提及"
        else:
            kind = "本账号参与的 issue 下的回复"
        mode = (
            "交付模式"
            if self.mode_of(url) == DELIVER
            else "对话模式（只读，按 ~/.hwf/PROTOCOL.md 第 0 节先轻读摸底、按需升级 arch；/go 或明确开工才交付，STATE 已是交付模式时以 STATE 为准）"
        )
        auth_note = "" if authorized else "\n[权限] 发言人不是本人，仅限只读分析或补充背景，禁止视作 /go 改代码或合并授权。"
        return (
            f"[GitLab 收件箱] {kind}（{mode}）：@{note['author']['username']} 在 {url}#note_{note['id']} 评论：\n"
            f"{note['body']}{auth_note}\n"
            "[归属] 本条只属于上方 issue，授权不用于其他 issue；按 ~/.hwf/protocol/communication.md「GitLab 收件箱」"
            "处理，独立新需求按其「独立需求与拆单边界」另建。"
        )

    def remember(self, note_id: int) -> None:
        forwarded: list[int] = self.state["forwarded"]
        forwarded.append(note_id)
        del forwarded[:-FORWARDED_CAP]

    # ---- 三类事件 ----

    def handle_assignment(self, todo: Mapping[str, Any]) -> None:
        issue, url = todo["target"], GP.canon_issue_url(todo["target_url"])
        if url in self.state["origins"] or issue.get("state") != "opened":
            self.api(f"todos/{todo['id']}/mark_as_done", "POST")  # 重复指派或已关闭：不重复发起。
            return
        if not self.dynamic_projects and self.label not in issue.get("labels", []):
            return  # 显式单仓白名单模式下保留开关标签门禁
        project = todo["project"]["path_with_namespace"]
        repo = self.ensure_repo(project)
        if not repo:
            log(f"skip assignment for {url}: failed to resolve or clone local repo for {project}")
            return
        actor = todo["author"]["username"]
        initiator = actor if actor in self.allowed else self.primary_allowed_user()
        model, thinking, error = self.scheduler_params(issue.get("description", ""))
        if error:
            # 参数写错时不猜，也不标记待办：用户改好描述后下一轮自动发起。只提示一次。
            if url not in self.state["bad_params_notified"]:
                self.comment(issue, f"@{initiator} {error}改好 issue 描述里的 `/model`、`/thinking` 后会自动开始。")
                self.state["bad_params_notified"].append(url)
                save_state(self.state)
            return
        notes = self.api(f"projects/{issue['project_id']}/issues/{issue['iid']}/notes?sort=desc&per_page=1")
        # 先登记再走入口：launch 按登记的模型参数启动；入口失败就撤销登记，下一轮重来。
        self.state["origins"][url] = {
            "project": project, "project_id": issue["project_id"], "iid": issue["iid"],
            "repo": repo, "initiator": initiator, "mode": CHAT, "model": model, "thinking": thinking,
            "last_note_id": notes[0]["id"] if notes else 0,  # 已有评论由调度者自行读取，不重复转交。
        }
        # 指派只开只读对话分析，本人发 /go 或明确开工才跑交付。
        reason = f"@{actor} 指派给机器人" if self.dynamic_projects else f"@{actor} 指派并打开 {self.label}"
        task = (f"{url}（GitLab 收件箱：{reason}，发起 issue，发起人 @{initiator}；"
                "开工前严格只读，按 ~/.hwf/PROTOCOL.md 第 0 节轻读摸底与按需升级 arch）")
        try:
            launched = self.launch(repo, self.entry_task(task, CHAT), url, url)
        except InboxError:
            del self.state["origins"][url]
            raise
        if not launched:
            # 冷却期内：同一 issue 刚因 @提及走过入口，调度者正在路上，照常登记为发起 issue。
            log(f"{url}: entry already launched for this issue, tracking it as origin")
        if self.dynamic_projects:
            self.register_watched_issue(
                url=url, project=project, project_id=issue["project_id"], iid=issue["iid"],
                title=str(issue.get("title") or ""), kind="assigned_agent", actor=actor,
                event_key=f"todo:{todo['id']}", status="active",
            )
        else:
            self.promote_watched_active(url)
        save_state(self.state)
        self.api(f"todos/{todo['id']}/mark_as_done", "POST")
        if launched:
            log(f"launched team-up for {url}")

    def handle_body_mention(self, todo: Mapping[str, Any]) -> None:
        """在 issue 正文里直接 @机器人 时（无 note_id）：全项目模式下同样自动拉起只读分析并登记飞书提醒。"""
        issue = todo["target"]
        url = GP.canon_issue_url(todo["target_url"])
        if url in self.state["origins"] or issue.get("state") != "opened":
            self.api(f"todos/{todo['id']}/mark_as_done", "POST")
            return
        project = todo["project"]["path_with_namespace"]
        repo = self.ensure_repo(project)
        if not repo:
            log(f"skip body mention for {url}: failed to resolve or clone local repo for {project}")
            return
        actor = todo["author"]["username"]
        initiator = actor if actor in self.allowed else self.primary_allowed_user()
        model, thinking, error = self.scheduler_params(issue.get("description", ""))
        if error:
            if url not in self.state["bad_params_notified"]:
                self.comment(issue, f"@{initiator} {error}改好 issue 描述里的 `/model`、`/thinking` 后会自动开始。")
                self.state["bad_params_notified"].append(url)
                save_state(self.state)
            return
        notes = self.api(f"projects/{issue['project_id']}/issues/{issue['iid']}/notes?sort=desc&per_page=1")
        self.state["origins"][url] = {
            "project": project, "project_id": issue["project_id"], "iid": issue["iid"],
            "repo": repo, "initiator": initiator, "mode": CHAT, "model": model, "thinking": thinking,
            "last_note_id": notes[0]["id"] if notes else 0,
        }
        task = (f"{url}（GitLab 收件箱：@{actor} 在正文 @机器人，发起 issue，发起人 @{initiator}；"
                "开工前严格只读，按 ~/.hwf/PROTOCOL.md 第 0 节轻读摸底与按需升级 arch）")
        try:
            launched = self.launch(repo, self.entry_task(task, CHAT), url, url)
        except InboxError:
            del self.state["origins"][url]
            raise
        self.register_watched_issue(
            url=url, project=project, project_id=issue["project_id"], iid=issue["iid"],
            title=str(issue.get("title") or ""), kind="mentioned_agent", actor=actor,
            event_key=f"todo:{todo['id']}", status="active",
        )
        save_state(self.state)
        self.api(f"todos/{todo['id']}/mark_as_done", "POST")
        if launched:
            log(f"launched team-up for body mention {url}")

    def handle_mention(self, todo: Mapping[str, Any]) -> None:
        match = NOTE_RE.search(todo["target_url"])
        if not match:
            if self.dynamic_projects:
                self.handle_body_mention(todo)
            else:
                self.api(f"todos/{todo['id']}/mark_as_done", "POST")  # 写在正文里的 @，交付流程会读正文。
            return
        note_id = int(match.group(1))
        issue = todo["target"]
        url = GP.canon_issue_url(todo["target_url"])
        project = todo["project"]["path_with_namespace"]
        actor = todo["author"]["username"]
        is_closed = issue.get("state") == "closed"
        is_status_query = self.is_command(str(todo.get("body") or ""), STATUS_COMMANDS)
        if is_closed and url not in self.state["origins"] and not is_status_query:
            # 已关闭的历史旧单不再拉仓库、不在旧单留言，也不写入 watched_issues 误发飞书「已自动接手」提醒；
            # 同步写入 forwarded，防止同一条评论随后被 poll_followed 按 author_username 再次捡起复活。
            self.state["watched_issues"].pop(url, None)
            self.remember(note_id)
            save_state(self.state)
            log(f"skip mention on closed issue: {url}#note_{note_id}")
            self.api(f"todos/{todo['id']}/mark_as_done", "POST")
            return
        if note_id not in self.state["forwarded"]:
            note = self.api(f"projects/{issue['project_id']}/issues/{issue['iid']}/notes/{note_id}")
            note_body = str(note.get("body") or "")
            note_is_status = self.is_command(note_body, STATUS_COMMANDS)
            if is_closed and url not in self.state["origins"] and not note_is_status:
                self.state["watched_issues"].pop(url, None)
                self.remember(note_id)
                save_state(self.state)
                log(f"skip mention on closed issue: {url}#note_{note_id}")
                self.api(f"todos/{todo['id']}/mark_as_done", "POST")
                return
            was_tracked = (
                url in self.state["origins"]
                or url in self.state["followed"]
                or (self.state["watched_issues"].get(url) or {}).get("status") == "active"
            )
            repo = self.ensure_repo(project)
            if not repo:
                log(f"skip mention for {url}#note_{note_id}: failed to resolve or clone local repo for {project}")
                return
            where = dict(issue)
            where.setdefault("project", project)
            if not self.handle_note(url, repo, note, where):
                return
            self.remember(note_id)
            if not is_closed:
                self.follow(url, project, issue["iid"])
                # 只对「首次在 GitLab 接手」且非飞书自己发出的评论登记接活提醒；在途单后续 @ 与飞书回流评论不重复弹接活通知。
                if self.dynamic_projects and not note_is_status and not was_tracked and not self.is_from_feishu(note_body):
                    self.register_watched_issue(
                        url=url, project=project, project_id=issue["project_id"], iid=issue["iid"],
                        title=str(issue.get("title") or ""), kind="mentioned_agent", actor=actor,
                        event_key=f"todo:{todo['id']}", status="active",
                        note_url=f"{url}#note_{note_id}", excerpt=note_body,
                    )
                elif not note_is_status:
                    self.promote_watched_active(url)
            save_state(self.state)
        self.api(f"todos/{todo['id']}/mark_as_done", "POST")

    def follow(self, url: str, project: str, iid: int) -> None:
        """记下用户 @ 过本账号的 issue：之后这里的评论不 @ 也转交。"""
        followed: dict[str, Any] = self.state["followed"]
        followed.pop(url, None)
        followed[url] = {"project": project, "iid": iid}
        for stale in list(followed)[:-FOLLOWED_CAP]:
            del followed[stale]

    def poll_followed(self, shared: Mapping[str, list[dict[str, Any]]] | None = None) -> None:
        """本账号参与的非发起 issue：白名单用户的新评论不要求 @ 也转交（事件 4）。

        每个项目查询上一轮以来有更新的参与 issue（本账号建的 + 用户 @ 过的），再取其中的新评论。
        首轮只记下时间，不回放历史评论。有评论转交失败就不推进水位，下一轮重试；已转交的靠 forwarded 去重。
        """
        now = time.time()
        since = self.state.get("follow_since")
        if since is None:
            self.state["follow_since"] = now
            save_state(self.state)
            return
        floor = since - FOLLOW_OVERLAP_S
        after = quote(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(floor)))
        if not self.dynamic_projects:
            for project, repo in self.projects.items():
                base = f"projects/{quote(project, safe='')}/issues?scope=all&updated_after={after}&per_page=100"
                issues = list(self.poll_api(f"{base}&author_username={self.me}"))
                iids = [f["iid"] for f in self.state["followed"].values() if f["project"] == project]
                if iids:
                    issues += self.poll_api(base + "".join(f"&iids[]={iid}" for iid in iids))
                seen: set[str] = set()
                for issue in issues:
                    url = issue["web_url"]
                    if url in seen or url in self.state["origins"]:
                        continue  # 发起 issue 由 poll_origin 按评论水位处理。
                    seen.add(url)
                    if not self.poll_followed_issue(url, repo, issue, floor):
                        return
                    if issue.get("state") == "closed":
                        if self.state["watched_issues"].pop(GP.canon_issue_url(url), None) is not None:
                            log(f"evicted closed watched issue: {url}")
                    if url in self.state["followed"] and self._should_evict_followed_issue(url, issue, now):
                        self.state["followed"].pop(url, None)
                        self.state["watched_issues"].pop(GP.canon_issue_url(url), None)
                        log(f"evicted closed followed issue: {url}")
        else:
            seen: set[str] = set()
            issues = list(self.poll_api(f"issues?scope=all&updated_after={after}&author_username={self.me}&per_page=100") or [])
            shared = shared or {}
            for rows in shared.values():
                issues.extend(issue for issue in rows
                              if issue.get("updated_at") and parse_time(issue["updated_at"]) >= floor)
            by_proj: dict[str, list[int]] = {}
            for meta in self.state["followed"].values():
                if isinstance(meta, dict) and meta.get("project") and meta.get("iid") is not None:
                    by_proj.setdefault(str(meta["project"]), []).append(int(meta["iid"]))
            for project, iids in by_proj.items():
                if project in shared or not self.is_project_allowed(project):
                    continue
                base = f"projects/{quote(project, safe='')}/issues?scope=all&updated_after={after}&per_page=100"
                issues += self.poll_api(base + "".join(f"&iids[]={iid}" for iid in sorted(set(iids)))) or []
            for issue in issues:
                url = GP.canon_issue_url(str(issue.get("web_url") or ""))
                if not url or url in seen or url in self.state["origins"]:
                    continue
                project = GP.extract_project_from_web_url(url)
                if not self.is_project_allowed(project):
                    continue
                seen.add(url)
                if not self.poll_followed_issue(url, "", issue, floor, project=project):
                    return
                if issue.get("state") == "closed":
                    if self.state["watched_issues"].pop(GP.canon_issue_url(url), None) is not None:
                        log(f"evicted closed watched issue: {url}")
                if url in self.state["followed"] and self._should_evict_followed_issue(url, issue, now):
                    self.state["followed"].pop(url, None)
                    self.state["watched_issues"].pop(GP.canon_issue_url(url), None)
                    log(f"evicted closed followed issue: {url}")
        self.prune_closed_followed(now)
        self.promote_followed_deliveries()
        self.state["follow_since"] = now
        save_state(self.state)

    def _known_local_repo(self, project: str) -> str:
        """仅解析本机已有仓库路径，不触发新 clone，供跟进单交付态本地巡检使用。"""
        repo = self.projects.get(project, "")
        if repo and Path(repo).exists():
            return repo
        if self.dynamic_projects:
            existing = self.repo_resolver.find_existing(project)
            if existing:
                self.projects[project] = existing
                return existing
        return repo if repo and Path(repo).exists() else ""

    @staticmethod
    def _index_task_is_terminal(repo: str, task_id: str) -> bool:
        try:
            rows = [row for row in find_scheduler_module().read_index(repo) if row.task == task_id]
        except Exception:
            return False
        return bool(rows and not rows[-1].open)

    def promote_followed_deliveries(self) -> int:
        """兜底补登：跟进单若已被调度者自行切入交付模式（如回复「同意」绕过 /go），自动升格为交付发起单并补齐标签。"""
        promoted = 0
        for raw_url, meta in list(self.state["followed"].items()):
            url = GP.canon_issue_url(raw_url)
            if url in self.state["origins"] or not isinstance(meta, Mapping):
                continue
            project = str(meta.get("project") or GP.extract_project_from_web_url(url) or "")
            iid = meta.get("iid")
            if not project or iid is None or not self.is_project_allowed(project):
                continue
            repo = self._known_local_repo(project)
            if not repo:
                continue
            task_id = f"{project.replace('/', '-')}-{iid}"
            if not task_in_delivery_mode(repo, task_id) or self._index_task_is_terminal(repo, task_id):
                continue
            try:
                issue = self.poll_api(f"projects/{quote(project, safe='')}/issues/{iid}")
            except InboxError as exc:
                log(f"inspect followed delivery issue failed for {url}: {exc}")
                continue
            if not isinstance(issue, Mapping) or issue.get("state") != "opened":
                continue
            project_id = issue.get("project_id")
            if project_id is None:
                continue
            try:
                latest = self.poll_api(f"projects/{project_id}/issues/{iid}/notes?sort=desc&per_page=1") or []
            except InboxError:
                latest = []
            last_note_id = int(latest[0]["id"]) if latest and isinstance(latest[0], Mapping) else 0
            origin = {
                "project": project,
                "project_id": project_id,
                "iid": int(iid),
                "repo": repo,
                "initiator": self.primary_allowed_user(),
                "last_note_id": last_note_id,
                "model": "",
                "thinking": "",
                "mode": DELIVER,
                "note_stamp": GP.issue_stamp(issue, with_state=False),
            }
            self.state["origins"][url] = origin
            self.promote_watched_active(url)
            self.ensure_type_label(url, origin, issue.get("labels"))
            promoted += 1
            log(f"promoted followed delivery issue to origin from local STATE: {url}")
        if promoted:
            save_state(self.state)
        return promoted

    def _should_evict_followed_issue(self, url: str, issue: Mapping[str, Any], now: float) -> bool:
        """已关闭满 7 天的跟进单移出 followed；刚关闭不足 7 天的保留以承接尾随评论。"""
        entry = self.state["followed"].get(url)
        if not isinstance(entry, dict):
            return False
        if issue.get("state") != "closed":
            entry.pop("closed_since", None)
            return False
        closed_raw = issue.get("closed_at") or issue.get("updated_at")
        closed_ts: float | None = None
        if isinstance(closed_raw, str) and closed_raw.strip():
            try:
                closed_ts = parse_time(closed_raw)
            except ValueError:
                closed_ts = None
        if closed_ts is None:
            closed_ts = float(entry.setdefault("closed_since", now))
        return (now - closed_ts) >= FOLLOWED_CLOSED_RETENTION_S

    def prune_closed_followed(self, now: float) -> list[str]:
        """按小时低频巡检久未更新的 followed 列表，把关闭已满 7 天的老工单清理掉。"""
        if not self.state["followed"]:
            return []
        last_pruned = self.state.get("followed_pruned_at")
        if last_pruned is None:
            self.state["followed_pruned_at"] = now
            return []
        if (now - float(last_pruned)) < FOLLOWED_PRUNE_INTERVAL_S:
            return []
        evicted: list[str] = []
        followed_projects = {
            str(meta["project"])
            for meta in self.state["followed"].values()
            if isinstance(meta, dict) and meta.get("project")
        }
        projects_to_check = sorted(followed_projects) if self.dynamic_projects else list(self.projects)
        for project in projects_to_check:
            entries = {
                int(meta["iid"]): url
                for url, meta in list(self.state["followed"].items())
                if isinstance(meta, dict) and meta.get("project") == project and meta.get("iid") is not None
            }
            if not entries:
                continue
            query = (
                f"projects/{quote(project, safe='')}/issues?state=closed&per_page=100"
                + "".join(f"&iids[]={iid}" for iid in sorted(entries))
            )
            closed_issues = self.poll_api(query)
            if not isinstance(closed_issues, list):
                continue
            for issue in closed_issues:
                if not isinstance(issue, Mapping) or issue.get("state") != "closed":
                    continue
                raw_url = issue.get("web_url")
                url = GP.canon_issue_url(raw_url) if raw_url else entries.get(int(issue.get("iid") or -1))
                if url and self.state["watched_issues"].pop(GP.canon_issue_url(url), None) is not None:
                    log(f"evicted closed watched issue: {url}")
                if url and url in self.state["followed"] and self._should_evict_followed_issue(url, issue, now):
                    self.state["followed"].pop(url, None)
                    evicted.append(url)
                    log(f"pruned stale closed followed issue: {url}")
        self.state["followed_pruned_at"] = now
        return evicted

    def _evict_watched_keys(
        self,
        watched: dict[str, Any],
        raw_keys: Sequence[str],
        fallback_label: str,
        reason: str,
        *,
        drop_followed: bool = False,
    ) -> list[str]:
        removed_any = False
        for key in raw_keys:
            if watched.pop(key, None) is not None:
                removed_any = True
            if drop_followed:
                followed = self.state.get("followed")
                if isinstance(followed, dict):
                    followed.pop(key, None)
                    followed.pop(GP.canon_issue_url(key), None)
        if not removed_any:
            return []
        label_url = GP.canon_issue_url(raw_keys[0]) if raw_keys else fallback_label
        log(f"evicted {reason} watched issue: {label_url}")
        return [label_url]

    def prune_closed_watched(self, now: float) -> list[str]:
        """批量核对非发起 watched_issues，关闭或已删除（404）立即移出，不再让失效单长期滞留。"""
        watched: dict[str, Any] = self.state["watched_issues"]
        if not watched:
            return []
        last_pruned = float(self.state.get("watched_pruned_at") or 0.0)
        if last_pruned > 0 and (now - last_pruned) < WATCHED_PRUNE_INTERVAL_S:
            return []
        origin_urls = {GP.canon_issue_url(u) for u in self.state["origins"]}
        by_proj: dict[str, dict[int, list[str]]] = {}
        for raw_url, meta in list(watched.items()):
            canon_url = GP.canon_issue_url(raw_url)
            if canon_url in origin_urls:
                continue  # 发起单由 poll_origin 每轮直接核对关闭状态
            if not isinstance(meta, Mapping):
                continue
            project = str(meta.get("project") or GP.extract_project_from_web_url(canon_url) or "")
            iid = meta.get("iid")
            if not project or not isinstance(iid, int):
                continue
            by_proj.setdefault(project, {}).setdefault(iid, []).append(raw_url)
        if not by_proj:
            return []
        evicted: list[str] = []
        ok_all = True
        for project, iid_map in sorted(by_proj.items()):
            pid = quote(project, safe="")
            all_iids = sorted(iid_map)
            for idx in range(0, len(all_iids), 100):
                batch = all_iids[idx:idx + 100]
                query = (
                    f"projects/{pid}/issues?state=all&per_page=100"
                    + "".join(f"&iids[]={iid}" for iid in batch)
                )
                try:
                    found_issues = self.poll_api(query)
                except InboxError as exc:
                    if GP.is_gitlab_not_found_error(exc):
                        for iid in batch:
                            evicted.extend(
                                self._evict_watched_keys(
                                    watched, iid_map.get(iid, ()), f"{project}#{iid}", "missing project (404)",
                                    drop_followed=True,
                                )
                            )
                        continue
                    log(f"prune watched_issues failed for {project}: {exc}")
                    ok_all = False
                    break
                if not isinstance(found_issues, list):
                    continue
                seen_iids: set[int] = set()
                for issue in found_issues:
                    if not isinstance(issue, Mapping):
                        continue
                    iid = issue.get("iid")
                    if isinstance(iid, int):
                        seen_iids.add(iid)
                    if issue.get("state") != "closed":
                        continue
                    raw_keys = list(iid_map.get(int(iid), ())) if isinstance(iid, int) else []
                    web_url = GP.canon_issue_url(str(issue.get("web_url") or ""))
                    if web_url and web_url not in raw_keys:
                        raw_keys.append(web_url)
                    evicted.extend(
                        self._evict_watched_keys(watched, raw_keys, web_url or f"{project}#{iid}", "closed")
                    )
                for missing_iid in batch:
                    if missing_iid in seen_iids:
                        continue
                    try:
                        info = self.poll_api(f"projects/{pid}/issues/{missing_iid}")
                    except InboxError as exc:
                        if GP.is_gitlab_not_found_error(exc):
                            evicted.extend(
                                self._evict_watched_keys(
                                    watched, iid_map.get(missing_iid, ()), f"{project}#{missing_iid}", "missing (404)",
                                    drop_followed=True,
                                )
                            )
                        else:
                            log(f"verify missing watched issue {project}#{missing_iid} failed: {exc}")
                            ok_all = False
                        continue
                    if isinstance(info, Mapping) and info.get("state") == "closed":
                        raw_keys = list(iid_map.get(missing_iid, ()))
                        web_url = GP.canon_issue_url(str(info.get("web_url") or ""))
                        if web_url and web_url not in raw_keys:
                            raw_keys.append(web_url)
                        evicted.extend(
                            self._evict_watched_keys(watched, raw_keys, web_url or f"{project}#{missing_iid}", "closed")
                        )
        if ok_all:
            self.state["watched_pruned_at"] = now
        if evicted or ok_all:
            save_state(self.state)
        return evicted

    def poll_followed_issue(
        self, url: str, repo: str, issue: Mapping[str, Any], floor: float, *, project: str = ""
    ) -> bool:
        processed = self.state.setdefault("follow_processed", {})
        updated_at = issue.get("updated_at")
        if updated_at and processed.get(url) == updated_at:
            return True
        notes = self.poll_api(f"projects/{issue['project_id']}/issues/{issue['iid']}/notes?sort=desc&per_page=100")
        fresh = sorted((n for n in notes
                        if not n.get("system") and n["author"]["username"] in self.allowed
                        and n["id"] not in self.state["forwarded"] and parse_time(n["created_at"]) >= floor),
                       key=lambda n: n["id"])
        if issue.get("state") == "closed" and url not in self.state["origins"] and fresh:
            # 与 handle_mention 保持同一口径：已关闭且非在途发起单的 issue 只允许 /status 查询，
            # 其余评论一律跳过并记入 forwarded，防止已关闭子单（author=机器人）被误拉起新调度者。
            kept_closed = []
            for note in fresh:
                if self.is_command(str(note.get("body") or ""), STATUS_COMMANDS):
                    kept_closed.append(note)
                else:
                    self.remember(note["id"])
                    log(f"skip comment on closed issue: {url}#note_{note['id']}")
            if len(kept_closed) != len(fresh):
                save_state(self.state)
            fresh = kept_closed
        if MEMO_LABEL in (issue.get("labels") or []) and fresh:
            kept = []
            for note in fresh:
                if self._should_trigger_memo_note(note):
                    kept.append(note)
                else:
                    self.remember(note["id"])
            if len(kept) != len(fresh):
                save_state(self.state)
            fresh = kept
        if fresh and not repo and project:
            repo = self.ensure_repo(project)
            if not repo:
                log(f"skip followed issue {url}: failed to resolve or clone local repo for {project}")
                return False
        where = dict(issue)
        if project:
            where.setdefault("project", project)
        for note in fresh:
            if not self.handle_note(url, repo, note, where, recent_notes=notes):
                return False
            self.remember(note["id"])
            save_state(self.state)
        if updated_at:
            processed.pop(url, None)
            processed[url] = updated_at
            if len(processed) > FORWARDED_CAP:
                del processed[next(iter(processed))]
        return True

    def prune_closed_origins(self, now: float) -> None:
        """为旧版未记录关闭时间的 closed_origins 补齐时间戳，并剔除关闭满 14 天的旧单避免重开查询膨胀。"""
        closed: dict[str, Any] = self.state["closed_origins"]
        if not closed:
            return
        changed = False
        missing_by_proj: dict[str, list[tuple[str, int]]] = {}
        for url, origin in list(closed.items()):
            if not isinstance(origin, dict):
                del closed[url]
                changed = True
                continue
            if "closed_at" not in origin:
                proj = origin.get("project") or GP.extract_project_from_web_url(url)
                iid = origin.get("iid")
                if self.dynamic_projects and proj and isinstance(iid, int) and self.is_project_allowed(proj):
                    missing_by_proj.setdefault(proj, []).append((url, iid))
                else:
                    origin["closed_at"] = now
                    changed = True

        # 存量未带 closed_at 的历史关闭单仅补查一次真实关闭/更新时间，避免旧单滞留重开巡检。
        for project, items in missing_by_proj.items():
            iid_to_urls: dict[int, list[str]] = {}
            for url, iid in items:
                iid_to_urls.setdefault(iid, []).append(url)
            all_iids = sorted(iid_to_urls)
            for idx in range(0, len(all_iids), CLOSED_ORIGIN_QUERY_BATCH):
                chunk = all_iids[idx : idx + CLOSED_ORIGIN_QUERY_BATCH]
                try:
                    rows = self.poll_api(
                        f"projects/{quote(project, safe='')}/issues?state=closed&per_page=100"
                        + "".join(f"&iids[]={iid}" for iid in chunk)
                    ) or []
                except InboxError as exc:
                    log(f"backfill closed_origins failed for {project}: {exc}")
                    rows = []
                seen_iids: set[int] = set()
                for row in rows:
                    iid = row.get("iid")
                    if not isinstance(iid, int) or iid not in iid_to_urls:
                        continue
                    seen_iids.add(iid)
                    ts_text = str(row.get("closed_at") or row.get("updated_at") or "").strip()
                    try:
                        ts_val = parse_time(ts_text) if ts_text else now
                    except ValueError:
                        ts_val = now
                    for url in iid_to_urls[iid]:
                        if url in closed:
                            closed[url]["closed_at"] = ts_val
                            changed = True
                for iid in chunk:
                    if iid not in seen_iids:
                        for url in iid_to_urls[iid]:
                            if url in closed and "closed_at" not in closed[url]:
                                closed[url]["closed_at"] = now
                                changed = True

        evicted = 0
        for url, origin in list(closed.items()):
            try:
                closed_at = float(origin.get("closed_at"))
            except (TypeError, ValueError):
                closed_at = now
                origin["closed_at"] = now
                changed = True
            if now - closed_at >= CLOSED_ORIGIN_RETENTION_S:
                del closed[url]
                evicted += 1
                changed = True
        if changed:
            save_state(self.state)
            if evicted:
                log(f"pruned {evicted} closed_origins older than {CLOSED_ORIGIN_RETENTION_S // 86400}d")

    def track_reopened(self) -> None:
        """把被用户重新打开的发起 issue 接回跟踪（关闭时移到 closed_origins 保留水位）。"""
        now = time.time()
        last_check = self.state.get("last_reopen_poll")
        if last_check is not None and now - last_check < REOPEN_POLL_INTERVAL_S:
            return
        self.state["last_reopen_poll"] = now
        self.prune_closed_origins(now)
        if not self.dynamic_projects:
            for project, repo in self.projects.items():
                issues = self.poll_api(f"projects/{quote(project, safe='')}/issues?state=opened&assignee_username={self.me}"
                                  f"&labels={quote(self.label)}&per_page=100")
                for issue in issues:
                    url = issue["web_url"]
                    self.restore_reopened_origin(url)
            return
        by_proj: dict[str, list[int]] = {}
        for url, origin in self.state["closed_origins"].items():
            if url in self.state["origins"] or not isinstance(origin, dict):
                continue
            proj = origin.get("project") or GP.extract_project_from_web_url(url)
            iid = origin.get("iid")
            if proj and isinstance(iid, int):
                by_proj.setdefault(proj, []).append(iid)
        if not by_proj:
            if "reopen_since" not in self.state:
                self.state["reopen_since"] = now
                save_state(self.state)
            return
        since = self.state.get("reopen_since")
        after_param = ""
        if isinstance(since, (int, float)) and since > 0:
            after_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(0.0, float(since) - REOPEN_OVERLAP_S)))
            after_param = f"&updated_after={quote(after_iso)}"
        for project, iids in by_proj.items():
            if not self.is_project_allowed(project):
                continue
            unique_iids = sorted(set(iids))
            for idx in range(0, len(unique_iids), TRACKED_ISSUE_BATCH_SIZE):
                chunk = unique_iids[idx : idx + TRACKED_ISSUE_BATCH_SIZE]
                issues = self.poll_api(
                    f"projects/{quote(project, safe='')}/issues?state=opened&per_page=100{after_param}"
                    + "".join(f"&iids[]={iid}" for iid in chunk)
                ) or []
                for issue in issues:
                    url = GP.canon_issue_url(str(issue.get("web_url") or ""))
                    self.restore_reopened_origin(url)
        self.state["reopen_since"] = now
        save_state(self.state)

    def restore_reopened_origin(self, url: str) -> None:
        if not url or url in self.state["origins"]:
            return
        origin = self.state["closed_origins"].pop(url, None)
        if origin is None:
            return
        origin.pop("closed_at", None)
        self.state["origins"][url] = origin
        save_state(self.state)
        log(f"origin reopened by user: {url}")

    def poll_origins(self) -> dict[str, list[dict[str, Any]]]:
        origins = list(self.state["origins"].items())
        refs = [(str(origin["project_id"]), origin["iid"]) for _, origin in origins]
        shared_refs: dict[str, set[GP.IssueRef]] = {}
        if self.dynamic_projects and self.state.get("follow_since") is not None:
            project_ids = {
                origin.get("project") or GP.extract_project_from_web_url(url): str(origin["project_id"])
                for url, origin in origins
            }
            for meta in self.state["followed"].values():
                if not isinstance(meta, dict) or meta.get("iid") is None:
                    continue
                project = str(meta.get("project") or "")
                if project in project_ids:
                    shared_refs.setdefault(project, set()).add((project_ids[project], int(meta["iid"])))
        shared_refs = {project: items for project, items in shared_refs.items() if self.is_project_allowed(project)}
        for items in shared_refs.values():
            refs.extend(items)
        # 发起单每轮需要读状态，跟进单复用结果，仍按更新时间筛评论。
        issues = GP.batch_issues(
            self.poll_api, refs,
            batch_size=TRACKED_ISSUE_BATCH_SIZE if shared_refs else GP.ISSUE_BATCH_SIZE,
        )
        for url, origin in origins:
            # 父单在本轮关单时会连带把 shared 子单移出 origins，快照里排在后面的子单不能再处理一遍。
            if url not in self.state["origins"]:
                continue
            self.poll_origin(url, origin, issues.get((str(origin["project_id"]), origin["iid"])))
        return {project: [issues[ref] for ref in sorted(refs) if ref in issues]
                for project, refs in shared_refs.items()}

    def poll_origin(self, url: str, origin: dict[str, Any], issue: dict[str, Any] | None = None) -> None:
        base = f"projects/{origin['project_id']}/issues/{origin['iid']}"
        try:
            if issue is None:
                # 批量缺席时复核单条 404，再清理本地的跟踪记录。
                issue = self.poll_api(base)
        except InboxError as exc:
            if GP.is_gitlab_not_found_error(exc):
                canon_url = GP.canon_issue_url(url)
                self.state["origins"].pop(url, None)
                self.state["watched_issues"].pop(canon_url, None)
                self.state["watched_issues"].pop(url, None)
                self.state["subtasks"].pop(url, None)
                self.state["subtasks"].pop(canon_url, None)
                save_state(self.state)
                log(f"origin missing (404), evicted from tracking: {url}")
                return
            raise
        if issue is None:
            raise InboxError(f"empty GitLab issue response: {base}")
        self.labels_seen[url] = list(issue.get("labels") or [])
        # 调度者自行收到用户开工确认后会在 STATE.md / notes.jsonl 切入交付；同步滞后的 CHAT 模式，避免后续转发或关单沿用对话提示。
        if origin.get("mode") == CHAT and task_in_delivery_mode(origin["repo"], default_task_id(origin)):
            origin["mode"] = DELIVER
            save_state(self.state)
            log(f"origin mode synced chat -> deliver from local STATE: {url}")
        # 先处理新评论再看是否关闭：GitLab「评论并关闭」会同时产生评论和关闭，先关会丢掉这条评论
        # （例如 `/new`）。评论没处理完就不做关闭收尾，下一轮接着来，调度者在此期间保持占用。
        stamp = GP.issue_stamp(issue, with_state=False)
        notes = []
        if origin.get("note_stamp") != stamp or origin.get("note_retry"):
            notes = GP.notes_since(self.poll_api, base, origin["last_note_id"])
        fresh = sorted((n for n in notes if n["id"] > origin["last_note_id"]), key=lambda n: n["id"])
        for note in fresh:
            wanted = (not note.get("system") and note["author"]["username"] in self.allowed
                      and note["id"] not in self.state["forwarded"])
            if wanted:
                origin["note_retry"] = True
                if not self.handle_note(url, origin["repo"], note, origin, recent_notes=notes):
                    return  # 水位停在这里，下一轮从这条继续。
                self.remember(note["id"])
            origin["last_note_id"] = note["id"]
            save_state(self.state)
        origin["note_stamp"] = stamp
        origin.pop("note_retry", None)
        if issue.get("state") != "opened":
            self.clear_stage_labels(url, origin, issue.get("labels"))
            # 关闭是平台状态，不是交付结论；若 INDEX 已由 wrapup.py 置为终态则静默迁入 closed_origins，避免重复唤醒调度者。
            owner = self.owner_info(origin["repo"], url)
            pane = owner.get("pane")
            task = owner.get("task")
            index_status = owner.get("status")
            if is_terminal_status(index_status):
                log(f"origin closed (already wrapped up: {index_status}): {url}")
            elif pane:
                effective_mode = origin.get("mode", DELIVER)
                if effective_mode == CHAT and task_in_delivery_mode(origin["repo"], task):
                    effective_mode = DELIVER
                    origin["mode"] = DELIVER
                    log(f"origin mode synced chat -> deliver from STATE before close: {url}")
                if effective_mode == CHAT:
                    self.prompt(
                        pane,
                        f"[GitLab 收件箱] 检测到发起 issue 已关闭 {url}（收件箱记录为对话模式）。先核对本任务 STATE.md、分支与 worktree："
                        "若尚未收到开工授权、未进入交付流程且无代码改动或未合并分支，用户关闭发起 issue 即视为取消本次只读咨询，"
                        f"直接运行 wrapup.py --status \"cancelled（对话模式未开工，用户已关闭 issue）\" --no-issue-note 静默释放成员并更新 INDEX，"
                        "禁止在 issue 发追问评论、禁止发待办 ntfy；"
                        "仅当 STATE.md 已切入交付流程且确有未完成交付工作时，才按 ~/.hwf/PROTOCOL.md 门槛 3–4 核验缺项并处理。",
                    )
                else:
                    self.prompt(pane, f"[GitLab 收件箱] 检测到发起 issue 已关闭 {url}。先按 ~/.hwf/PROTOCOL.md "
                                      "红线 1 与门槛 3–4 核验交付证据和剩余工作；关闭事件本身不代表验收或交付完成。"
                                      "仍有未完成项且用户未明确取消时，在原 issue 说明缺项，请用户重开继续或明确取消，"
                                      "INDEX 保持 blocked，保留成员与 worktree；测试服务仍按每轮规则清理。"
                                      "只有确认交付完成或用户明确取消后，才按 ~/.hwf/PROTOCOL.md 门槛 4 执行 wrapup.py 收尾并回执。")
            closed: dict[str, Any] = self.state["closed_origins"]
            closed_origin = self.state["origins"].pop(url)
            closed_origin["closed_at"] = time.time()
            closed[url] = closed_origin  # 保留水位：用户重开后接着处理关闭后的评论。
            canon_url = GP.canon_issue_url(url)
            self.state["watched_issues"].pop(canon_url, None)
            self.state["subtasks"].pop(url, None)
            self.state["subtasks"].pop(canon_url, None)
            if not closed_origin.get("is_subtask"):
                _, all_children_closed = self._close_shared_subtasks_for_parent(url, closed_origin)
                if all_children_closed:
                    self._unregister_split_plan(url)
                    self._clear_split_step_failure(canon_url)
            for stale in list(closed)[:-CLOSED_CAP]:
                del closed[stale]
            save_state(self.state)
            log(f"origin closed: {url}")
            return
        self.ensure_type_label(url, origin, issue.get("labels"))
        self.watch_blocked(url, origin)

    def watch_blocked(self, url: str, origin: dict[str, Any]) -> None:
        """调度者卡在审批/提问界面时，它自己无法发评论，由收件箱在发起 issue @发起人。

        读得出单选题就贴出题目和编号选项，发起人回数字即可远程作答；题目换了（同一次卡住里出了下一题）再贴一次。
        读不出就只提醒一次去电脑上处理。恢复后清除，下次卡住再提醒。
        """
        _, pane = self.owner(origin["repo"], url)
        status = self.agent_state(pane) if pane else ""
        if status != "blocked":
            if origin.get("blocked_notified") or origin.get("blocked_dialog"):
                origin["blocked_notified"] = False
                origin.pop("blocked_dialog", None)
                save_state(self.state)
            return
        dialog = parse_dialog(self.read_screen(pane)) if pane else None
        if dialog is not None:
            known = origin.get("blocked_dialog") or {}
            if known.get("fingerprint") != dialog["fingerprint"]:
                self.comment(origin, f"@{origin['initiator']} ⚠️ 调度者在等你选择，选好之前它收不到新评论。\n\n"
                                     + self.dialog_text(dialog))
                origin["blocked_dialog"] = dialog
                origin["blocked_notified"] = True
                save_state(self.state)
            return
        if not origin.get("blocked_notified"):
            self.comment(origin, f"@{origin['initiator']} ⚠️ 调度者停在一个需要人工确认的界面，自己没法继续，"
                                 "也收不到新评论。请到电脑上打开它的窗口处理。")
            origin["blocked_notified"] = True
            save_state(self.state)

    @staticmethod
    def dialog_text(dialog: Mapping[str, Any]) -> str:
        lines = [f"**{dialog['question']}**", ""] if dialog["question"] else []
        for i, option in enumerate(dialog["options"], 1):
            typing = "（要打字，只能到电脑上选）" if option["typing"] else ""
            lines.append(f"{i}. {option['label']}{typing}")
            if option["detail"]:
                lines.append(f"   {option['detail']}")
        lines += ["", "直接回复编号（例如 `1`）就会替你选上。"]
        return "\n".join(lines)

    def read_screen(self, pane: str) -> str:
        result = self._exec(["hc", "read", "--json", "--lines", "0", pane])
        return HR.extract_read_text(result.stdout or "") if result.returncode == 0 else ""

    def choice_of(self, body: str) -> int | None:
        """评论是不是「选第几项」：只有一个数字（可带「选」「第」「项」，可带 @本账号 与飞书来源尾巴）。"""
        text = " ".join(self.words(body.replace(FEISHU_SUFFIX, "")))
        match = CHOICE_REPLY.match(text.strip())
        return int(match.group(1)) if match else None

    def handle_choice(self, url: str, origin: dict[str, Any], note: Mapping[str, Any], number: int) -> bool:
        """发起人回数字：核对调度者仍卡在同一道题，再按方向键移到该项并回车；结果回帖。不重试按键。"""
        user = note["author"]["username"]
        _, pane = self.owner(origin["repo"], url)
        if not pane or self.agent_state(pane) != "blocked":
            origin.pop("blocked_dialog", None)
            save_state(self.state)
            self.comment(origin, f"@{user} 调度者已经不在选择界面了，这次没有按键。要它做什么请直接说。")
            return True
        dialog = parse_dialog(self.read_screen(pane))
        known = origin.get("blocked_dialog") or {}
        if dialog is None or dialog["fingerprint"] != known.get("fingerprint"):
            if dialog is None:
                self.comment(origin, f"@{user} 界面变了，读不出选项，这次没有按键。请到电脑上处理。")
                origin.pop("blocked_dialog", None)
            else:
                self.comment(origin, f"@{user} 界面上的题目已经换了，这次没有按键。新的题目：\n\n" + self.dialog_text(dialog))
                origin["blocked_dialog"] = dialog
            origin["blocked_notified"] = True
            save_state(self.state)
            return True
        options = dialog["options"]
        if not 1 <= number <= len(options):
            self.comment(origin, f"@{user} 没有第 {number} 项，请回复 1 到 {len(options)} 之间的数字。")
            return True
        option = options[number - 1]
        if option["typing"]:
            self.comment(origin, f"@{user} 「{option['label']}」要打字回答，只能到电脑上选。")
            return True
        steps = number - 1 - dialog["cursor"]
        keys = ["down"] * steps if steps > 0 else ["up"] * -steps
        result = self._exec(["hc", "keys", "--json", pane, *keys, "enter"])
        if result.returncode != 0:
            log(f"send-keys to {pane} failed: {result.stderr.strip()}")
            self.comment(origin, f"@{user} 按键没发出去（{result.stderr.strip()[:100]}），请到电脑上选。")
            return True
        log(f"{url}: chose option {number} for {user} on {pane}")
        self.sleep(CHOICE_SETTLE_S)
        still = self.agent_state(pane) == "blocked" and (parse_dialog(self.read_screen(pane)) or {}).get(
            "fingerprint") == dialog["fingerprint"]
        if still:
            self.comment(origin, f"@{user} 已按第 {number} 项「{option['label']}」，但界面还停在这道题上，"
                                 "可能没生效，请到电脑上看看。")
            return True
        origin.pop("blocked_dialog", None)
        save_state(self.state)
        self.comment(origin, f"@{user} 已替你选了第 {number} 项：{option['label']}。")
        return True

    # ---- 协议更新 ----

    def protocol_rev(self) -> str:
        result = self._exec(["git", "-C", str(HWF_HOME), "log", "-1", "--format=%H", "--", *PROTOCOL_PATHS])
        return result.stdout.strip() if result.returncode == 0 else ""

    def busy_schedulers(self) -> list[str]:
        """名下有未收尾交付、仍在线的调度者 pane。"""
        fs = find_scheduler_module()
        repo_paths = set(self.projects.values()) | {
            str(origin.get("repo")) for origin in self.state["origins"].values() if origin.get("repo")
        }
        names = {row.scheduler for repo in repo_paths for row in fs.active_rows(repo) if row.scheduler}
        if not names:
            return []
        agents = self._hc_list_agents(detailed=True)
        if agents is None:
            raise InboxError("hc ls failed")
        return sorted(a["pane_id"] for a in agents if a.get("name") in names and a.get("pane_id"))

    def notify_protocol_change(self) -> None:
        """入口或主题有新提交时提醒在跑的调度者重读改动。
        继续沿用提交 SHA 水位，旧 state 无需迁移；查询或投递失败时保留旧版本供下一轮重试。"""
        rev = self.protocol_rev()
        old = self.state.get("protocol_rev")
        if not rev or rev == old:
            return
        if old:
            try:
                panes = self.busy_schedulers()
            except Exception as exc:  # 提醒是附带的，任何失败都不能拖垮这一轮收件箱
                log(f"protocol change notice skipped this round: {exc!r}")
                return
            text = (f"[GitLab 收件箱] ~/.hwf 的协议、成员 skill 或角色配置有更新（{old[:8]} → {rev[:8]}），你启动时读的是旧版。"
                    f"当前这一步告一段落后，运行 `git -C ~/.hwf diff {old} {rev} -- {' '.join(PROTOCOL_PATHS)}` 看改了什么，"
                    "之后按新规则继续本交付（涉及 roles.yaml / herdr/ 角色变更时，下次派该角色前运行 member-start.py 切换到最新配置；STATE 需补字段一并补上）。这条提醒不用发评论。")
            delivered = True
            for pane in panes:
                if not self.prompt(pane, text):
                    delivered = False
            if not delivered:
                return
            log(f"protocol {old[:8]} → {rev[:8]}: notified {panes}")
        self.state["protocol_rev"] = rev
        save_state(self.state)
    def poll_user_items(self) -> None:
        """只读拉取指派或 @ 本人的 issue，仅登记到 state['watched_issues'] 推飞书提醒，不 clone 也不启动调度者。"""
        user_token = self._user_token()
        if not user_token:
            return
        env = {**os.environ, "GITLAB_TOKEN": user_token}
        changed = False
        try:
            todos = self.poll_api("todos?state=pending&type=Issue&per_page=100", env=env) or []
        except InboxError as exc:
            if PB.is_transient_network_error(exc):
                raise
            log(f"poll user todos failed: {exc}")
            todos = []
        origins_canon = {GP.canon_issue_url(u) for u in self.state["origins"]}
        followed_canon = {GP.canon_issue_url(u) for u in self.state["followed"]}
        watermark = self.state.get("user_todo_watermark")
        ids = [int(t["id"]) for t in todos if isinstance(t, dict) and isinstance(t.get("id"), int)]
        if watermark is None:
            self.state["user_todo_watermark"] = max(ids, default=0)
            changed = True
        else:
            max_seen = int(watermark)
            for item in sorted((t for t in todos if isinstance(t, dict) and isinstance(t.get("id"), int)),
                               key=lambda t: int(t["id"])):
                tid = int(item["id"])
                if tid <= watermark:
                    continue
                max_seen = max(max_seen, tid)
                action = item.get("action_name", "")
                if action not in ("assigned", "mentioned", "directly_addressed"):
                    continue
                actor = ((item.get("author") or {}).get("username") or "").strip()
                if actor == self.me:
                    continue
                target = item.get("target") or {}
                if target.get("state") and target.get("state") != "opened":
                    continue
                raw_url = str(target.get("web_url") or item.get("target_url") or "")
                url = GP.canon_issue_url(raw_url)
                if (
                    not url
                    or url in origins_canon
                    or url in followed_canon
                    or (self.state["watched_issues"].get(url) or {}).get("status") == "active"
                ):
                    continue
                project = ((item.get("project") or {}).get("path_with_namespace")
                           or GP.extract_project_from_web_url(url))
                if not self.is_project_allowed(project):
                    continue
                iid = target.get("iid")
                if not isinstance(iid, int):
                    continue
                kind = "assigned_user" if action == "assigned" else "mentioned_user"
                note_url = str(item.get("target_url") or url) if action != "assigned" else ""
                self.register_watched_issue(
                    url=url, project=project, project_id=target.get("project_id", ""), iid=iid,
                    title=str(target.get("title") or ""), kind=kind, actor=actor,
                    event_key=f"user-todo:{tid}", status="standby",
                    note_url=note_url, excerpt=str(item.get("body") or ""),
                )
                changed = True
            if max_seen != watermark:
                self.state["user_todo_watermark"] = max_seen
                changed = True

        now = self.now()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        assigned_since = str(self.state.get("user_assigned_since") or "")
        last_check = self.state.get("user_assigned_checked_at")
        if not assigned_since:
            self.state["user_assigned_since"] = now_iso
            self.state["user_assigned_checked_at"] = now
            changed = True
        elif last_check is None or now - last_check >= USER_ASSIGNED_POLL_INTERVAL_S:
            # 失败只记尝试时间，保留查询水位，下一次补查仍覆盖该时段。
            self.state["user_assigned_checked_at"] = now
            changed = True
            ok_all = True
            for user in sorted(self.allowed):
                try:
                    issues = self.poll_api(
                        f"issues?scope=all&state=opened&assignee_username={quote(user)}"
                        f"&updated_after={quote(assigned_since)}&per_page=100",
                        env=env,
                    ) or []
                except InboxError as exc:
                    log(f"poll user assigned issues failed for {user}: {exc}")
                    ok_all = False
                    continue
                for issue in issues:
                    if not isinstance(issue, dict) or issue.get("state") != "opened":
                        continue
                    url = GP.canon_issue_url(str(issue.get("web_url") or ""))
                    if (
                        not url
                        or url in origins_canon
                        or url in followed_canon
                        or url in self.state["watched_issues"]
                    ):
                        continue
                    project = GP.extract_project_from_web_url(url)
                    if not self.is_project_allowed(project):
                        continue
                    author = ((issue.get("author") or {}).get("username") or "").strip()
                    if author == self.me:
                        continue
                    iid = issue.get("iid")
                    if not isinstance(iid, int):
                        continue
                    self.register_watched_issue(
                        url=url, project=project, project_id=issue.get("project_id", ""), iid=iid,
                        title=str(issue.get("title") or ""), kind="assigned_user", actor=author or user,
                        event_key=f"user-assigned:{url}", status="standby",
                    )
                    changed = True
            if ok_all:
                self.state["user_assigned_since"] = now_iso
        if changed:
            save_state(self.state)

    def maybe_clean_tmp(self, now: float) -> None:
        """每天低频执行一次 clean-tmp.py，回收过期任务目录与可安全清理的旧 worktree；任何异常均不影响收件箱。"""
        last = self.state.get("clean_tmp_last_run")
        if last is None:
            self.state["clean_tmp_last_run"] = now
            save_state(self.state)
            return
        if now - float(last) < CLEAN_TMP_INTERVAL_S:
            return
        self.state["clean_tmp_last_run"] = now
        save_state(self.state)
        if not CLEAN_TMP.is_file():
            return
        repo_paths: list[str] = []
        seen_real: set[str] = set()
        candidates = list(self.projects.values()) + [
            str(origin.get("repo")) for origin in self.state["origins"].values() if origin.get("repo")
        ]
        for raw in candidates:
            if not raw:
                continue
            p = Path(str(raw))
            if not (p / ".git").exists():
                continue
            real = os.path.realpath(p)
            if real not in seen_real:
                seen_real.add(real)
                repo_paths.append(real)
        if not repo_paths:
            return
        removed_total = 0
        skipped_summary = ""
        for idx, repo in enumerate(sorted(repo_paths)):
            cmd = [sys.executable, str(CLEAN_TMP), repo]
            if idx > 0:
                cmd.append("--no-worktrees")  # 首个仓库已跨全量 ~/.herdr/worktrees 扫描，其余只清自身 .hwf/tmp
            try:
                res = self._exec(cmd, timeout=CLEAN_TMP_TIMEOUT_S)
            except Exception as exc:
                log(f"daily clean-tmp failed for {repo}: {exc!r}")
                continue
            out_lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
            removed_total += sum(1 for line in out_lines if line.startswith("removed "))
            for line in out_lines:
                if line.startswith("skipped worktrees "):
                    skipped_summary = line
            if res.returncode != 0:
                err = (res.stderr or "").strip()[:160]
                log(f"daily clean-tmp exited {res.returncode} for {repo}: {err}")
        if removed_total or skipped_summary:
            suffix = f" ({skipped_summary})" if skipped_summary else ""
            log(f"daily clean-tmp finished across {len(repo_paths)} repo(s): removed={removed_total}{suffix}")

    # ---- 父子单受控拆解与自动编排 ----

    @staticmethod
    @contextmanager
    def _progress_file_lock(path: Path) -> Iterator[None]:
        """与 task-record.py 共用 <任务目录>/progress.lock 互斥锁，避免并发读写 progress.json 互相覆盖。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _atomic_write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _norm_step_title(title: Any) -> str:
        return " ".join(str(title or "").split())

    @classmethod
    def _extract_subtask_step_title(cls, issue_title: Any, parent_iid: int) -> str:
        """从子单标题 `[父#<parent_iid> · 子<N>] <标题>` 中提取规范化步骤标题。"""
        raw = cls._norm_step_title(issue_title)
        m = re.match(rf"^\[父#{parent_iid}\s*[·・\-]\s*子\d+\]\s*(.+)$", raw)
        return cls._norm_step_title(m.group(1)) if m else ""

    def _save_progress_plan(
        self,
        progress_path: Path,
        plan: Mapping[str, Any],
        *,
        orig_raw: str | None,
        step_updates: Sequence[dict[str, Any]],
        set_parent_notified_at: str | None = None,
    ) -> dict[str, Any]:
        """持锁写回 progress.json；若期间被 task-record.py 外部更新，则在最新文件上增量合并而不整体覆盖。"""
        with self._progress_file_lock(progress_path):
            latest_raw: str | None = None
            latest: Any = None
            if progress_path.is_file():
                try:
                    latest_raw = progress_path.read_text(encoding="utf-8")
                    latest = json.loads(latest_raw)
                except (OSError, ValueError):
                    latest = None
            if orig_raw is None or latest_raw == orig_raw or not isinstance(latest, dict) or not isinstance(latest.get("steps"), list):
                self._atomic_write_json(progress_path, plan)
                return dict(plan)

            # 文件在本轮网络调用期间已被外部修改：保留最新结构，仅安全合入本轮收件箱产生的增量状态
            latest_steps = latest["steps"]
            for upd in step_updates:
                kind = str(upd.get("kind") or "")
                target_step: dict[str, Any] | None = None
                upd_child = upd.get("child")
                upd_title = self._norm_step_title(upd.get("title"))
                upd_idx = int(upd.get("step_index") or 0)

                if kind == "mark_done" and upd_child:
                    for s in latest_steps:
                        if isinstance(s, dict) and s.get("child") == upd_child:
                            target_step = s
                            break
                if target_step is None and upd_title:
                    for s in latest_steps:
                        if isinstance(s, dict) and self._norm_step_title(s.get("title")) == upd_title:
                            target_step = s
                            break
                if target_step is None and 1 <= upd_idx <= len(latest_steps) and isinstance(latest_steps[upd_idx - 1], dict):
                    cand = latest_steps[upd_idx - 1]
                    if not upd_title or self._norm_step_title(cand.get("title")) == upd_title:
                        target_step = cand
                if target_step is None:
                    continue

                if kind == "mark_done":
                    target_step["state"] = "done"
                    target_step["status"] = "已完成"
                    for flag_key in ("merged_to_release", "merged_to_main"):
                        if flag_key in upd:
                            target_step[flag_key] = upd[flag_key]
                elif kind in ("created", "launched"):
                    # 若外部已将该步锁为 done 或绑定到其他历史 child，绝不覆盖
                    cur_state = str(target_step.get("state") or "pending")
                    cur_child = target_step.get("child")
                    if cur_state == "done" or (cur_child and upd_child and cur_child != upd_child):
                        continue
                    if upd_child:
                        target_step["child"] = upd_child
                    if upd.get("child_url"):
                        target_step["child_url"] = upd["child_url"]
                    if kind == "launched":
                        target_step["state"] = "running"
                        target_step["status"] = "进行中"

            if set_parent_notified_at and latest_steps and all(
                isinstance(s, Mapping) and str(s.get("state") or "") == "done" for s in latest_steps
            ):
                latest["parent_notified_at"] = set_parent_notified_at

            self._atomic_write_json(progress_path, latest)
            return latest

    @staticmethod
    def _as_str_list(raw: Any) -> list[str]:
        """将拆单步骤中的字符串或列表统一转为非空字符串列表，避免字符串被逐字符遍历拆碎。"""
        if raw is None:
            return []
        if isinstance(raw, str):
            return [line.strip() for line in raw.splitlines() if line.strip()]
        if isinstance(raw, (list, tuple)):
            return [str(x).strip() for x in raw if str(x).strip()]
        text = str(raw).strip()
        return [text] if text else []

    @staticmethod
    def _unregister_split_plan(parent_url: str) -> bool:
        """从 $HWF_STATE_DIR/split-plans.json 原子移除已完结或已关闭父单的拆解索引。"""
        reg_path = _split_plans_path()
        if not reg_path.is_file():
            return False
        canon = GP.canon_issue_url(parent_url)
        removed = False
        with reg_path.with_suffix(".lock").open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                data = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() else {}
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            for k in [key for key in data if GP.canon_issue_url(str(key)) == canon]:
                del data[k]
                removed = True
            if removed:
                tmp = reg_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, reg_path)
        return removed

    def _find_closed_origin(self, canon_url: str) -> dict[str, Any] | None:
        closed = self.state.get("closed_origins") or {}
        if canon_url in closed and isinstance(closed[canon_url], dict):
            return closed[canon_url]
        for k, v in closed.items():
            if GP.canon_issue_url(str(k)) == canon_url and isinstance(v, dict):
                return v
        return None

    def _close_shared_subtasks_for_parent(
        self,
        parent_url: str,
        parent_origin: Mapping[str, Any] | None = None,
        plan: Mapping[str, Any] | None = None,
    ) -> tuple[int, bool]:
        """父单关闭后联动收口全部 shared 子单：清阶段标签、关闭 GitLab 子 issue 并移出 origins/subtasks。"""
        canon_parent = GP.canon_issue_url(parent_url)
        if plan is None and parent_origin:
            repo = str(parent_origin.get("repo") or "")
            task = default_task_id(parent_origin) or ""
            if repo and task:
                pf = Path(repo) / ".hwf" / "tmp" / task / "progress.json"
                if pf.is_file():
                    try:
                        loaded = json.loads(pf.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            plan = loaded
                    except (OSError, ValueError):
                        pass

        children: dict[str, dict[str, Any]] = {}
        default_project = str((parent_origin or {}).get("project") or GP.extract_project_from_web_url(canon_parent) or "")
        default_project_id = (parent_origin or {}).get("project_id") or (quote(default_project, safe="") if default_project else "")

        for curl, orig in list(self.state["origins"].items()):
            if not isinstance(orig, Mapping) or not orig.get("is_subtask"):
                continue
            if str(orig.get("release_mode") or "").lower() != "shared":
                continue
            if GP.canon_issue_url(str(orig.get("parent_url") or "")) != canon_parent:
                continue
            canon_child = GP.canon_issue_url(curl)
            children[canon_child] = {
                "origin_key": curl,
                "project_id": orig.get("project_id") or default_project_id,
                "iid": orig.get("iid"),
            }

        for curl, meta in list(self.state["subtasks"].items()):
            if not isinstance(meta, Mapping):
                continue
            if str(meta.get("release_mode") or "").lower() != "shared":
                continue
            if GP.canon_issue_url(str(meta.get("parent_url") or "")) != canon_parent:
                continue
            canon_child = GP.canon_issue_url(curl)
            entry = children.setdefault(canon_child, {"origin_key": curl, "project_id": default_project_id, "iid": None})
            entry.setdefault("subtask_key", curl)
            if not entry.get("iid") and meta.get("child_iid"):
                entry["iid"] = meta.get("child_iid")

        if isinstance(plan, Mapping) and str(plan.get("release_mode") or "").lower() == "shared":
            base = canon_parent.split("/-/issues/")[0] if "/-/issues/" in canon_parent else f"https://{self.host}/{default_project}"
            for step in plan.get("steps") or []:
                if not isinstance(step, Mapping):
                    continue
                child_iid = step.get("child")
                raw_curl = str(step.get("child_url") or "")
                if not raw_curl and child_iid:
                    raw_curl = f"{base}/-/issues/{child_iid}"
                if not raw_curl:
                    continue
                canon_child = GP.canon_issue_url(raw_curl)
                entry = children.setdefault(canon_child, {"origin_key": canon_child, "project_id": default_project_id, "iid": child_iid})
                if not entry.get("iid") and child_iid:
                    entry["iid"] = child_iid

        closed_count = 0
        all_ok = True
        closed_map: dict[str, Any] = self.state["closed_origins"]
        for canon_child, info in children.items():
            project_id = info.get("project_id")
            child_iid = info.get("iid")
            if project_id and child_iid:
                where = {"project_id": project_id, "iid": child_iid}
                try:
                    issue = self.api(f"projects/{project_id}/issues/{child_iid}")
                except InboxError as exc:
                    log(f"fetch shared subtask #{child_iid} before auto-close failed: {exc}")
                    all_ok = False
                    continue
                if isinstance(issue, dict):
                    self.clear_stage_labels(canon_child, where, issue.get("labels"))
                    if issue.get("state") == "opened":
                        try:
                            self.api(f"projects/{project_id}/issues/{child_iid}?state_event=close", "PUT")
                        except InboxError as exc:
                            log(f"auto-close shared subtask #{child_iid} failed: {exc}")
                            all_ok = False
                            continue
                        closed_count += 1
                        log(f"auto-closed shared subtask #{child_iid} after parent closed: {canon_child}")

            for k in (info.get("origin_key"), canon_child):
                if k and k in self.state["origins"]:
                    popped = self.state["origins"].pop(k)
                    popped["closed_at"] = time.time()
                    closed_map[canon_child] = popped
            self.state["watched_issues"].pop(canon_child, None)
            for k in (info.get("subtask_key"), info.get("origin_key"), canon_child):
                if k:
                    self.state["subtasks"].pop(k, None)

        for stale in list(closed_map)[:-CLOSED_CAP]:
            del closed_map[stale]
        return closed_count, all_ok

    def _collect_split_plans(self) -> tuple[list[tuple[Path, dict[str, Any], dict[str, Any]]], list[tuple[str, dict[str, Any], dict[str, Any]]]]:
        """收集所有已获用户批准的父子单拆分计划：返回 (活跃计划列表, 已关闭父单待善后列表)。"""
        candidates: list[tuple[Path, str, str, str]] = []
        seen: set[str] = set()

        reg_path = _split_plans_path()
        if reg_path.is_file():
            try:
                reg = json.loads(reg_path.read_text(encoding="utf-8"))
                if isinstance(reg, dict):
                    for parent_url, item in reg.items():
                        if not isinstance(item, dict):
                            continue
                        # 兼容 task-record.py 写入的 progress_file 与历史 progress_path 键名
                        raw_path = str(item.get("progress_file") or item.get("progress_path") or "").strip()
                        if not raw_path:
                            self._unregister_split_plan(str(parent_url))
                            continue
                        p = Path(raw_path)
                        if not p.is_file():
                            self._unregister_split_plan(str(parent_url))
                            continue
                        key = str(p)
                        if key not in seen:
                            seen.add(key)
                            candidates.append((p, str(parent_url), str(item.get("repo") or ""), str(item.get("task") or "")))
            except (OSError, ValueError):
                pass

        for url, origin in list(self.state["origins"].items()):
            if origin.get("is_subtask"):
                continue
            repo = str(origin.get("repo") or "")
            task = default_task_id(origin) or ""
            if not repo or not task:
                continue
            p = Path(repo) / ".hwf" / "tmp" / task / "progress.json"
            key = str(p)
            if p.is_file() and key not in seen:
                seen.add(key)
                candidates.append((p, url, repo, task))

        collected: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
        closed_plans: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        raw_snapshots: dict[Path, str] = {}
        for path, parent_url, repo, task in candidates:
            try:
                with self._progress_file_lock(path):
                    raw_text = path.read_text(encoding="utf-8")
                plan = json.loads(raw_text)
            except (OSError, ValueError):
                continue
            if not isinstance(plan, dict):
                continue
            raw_snapshots[path] = raw_text
            release_mode = str(plan.get("release_mode") or "").strip().lower()
            steps = plan.get("steps")
            approved_by = str(plan.get("approved_by") or "").strip()
            if release_mode not in ("shared", "independent") or not isinstance(steps, list) or len(steps) < 2:
                continue
            if not approved_by:
                continue
            canon_parent = GP.canon_issue_url(str(plan.get("issue") or parent_url))
            origin = self.state["origins"].get(canon_parent) or self.state["origins"].get(parent_url)
            if not origin:
                closed_parent = self._find_closed_origin(canon_parent)
                if closed_parent is not None:
                    plan.setdefault("issue", canon_parent)
                    plan.setdefault("repo", repo or str(closed_parent.get("repo") or ""))
                    plan.setdefault("task", task or default_task_id(closed_parent) or "")
                    closed_plans.append((canon_parent, plan, closed_parent))
                    continue
                # 允许从注册表补齐最小 parent_origin（如非收件箱入口登记的计划）
                project = GP.extract_project_from_web_url(canon_parent)
                m = re.search(r"/issues/(\d+)$", canon_parent)
                if not project or not m or not repo:
                    continue
                origin = {
                    "project": project,
                    "project_id": quote(project, safe=""),
                    "iid": int(m.group(1)),
                    "repo": repo,
                    "initiator": next(iter(self.allowed), ""),
                    "mode": DELIVER,
                    "notify": QUIET,
                }
            plan.setdefault("issue", canon_parent)
            plan.setdefault("repo", repo or str(origin.get("repo") or ""))
            plan.setdefault("task", task or default_task_id(origin) or "")
            collected.append((path, plan, origin))
        self._last_split_plan_raws = raw_snapshots
        return collected, closed_plans

    def _gitlab_commit_in_branch(self, project_id: Any, commit: str, branch: str) -> bool:
        try:
            res = self.api(
                f"projects/{project_id}/repository/merge_base?refs[]={quote(commit)}&refs[]={quote(branch)}"
            )
        except InboxError:
            return False
        return isinstance(res, dict) and str(res.get("id") or "").startswith(commit)

    def _step_merged_in_gitlab(
        self,
        parent_origin: Mapping[str, Any],
        plan: Mapping[str, Any],
        step: Mapping[str, Any],
        merged_mr_cache: dict[tuple[str, str], list[dict[str, Any]]],
    ) -> bool:
        """核对子单是否真正完成并合入对应目标分支（shared -> release-<父>，independent -> main）。"""
        release_mode = str(plan.get("release_mode") or "shared")
        main_branch = str(plan.get("main_branch") or "main")
        parent_iid = parent_origin.get("iid")
        project_id = parent_origin.get("project_id") or quote(str(parent_origin.get("project") or ""), safe="")
        child_iid = step.get("child")

        if release_mode == "shared":
            if step.get("merged_to_release"):
                return True
            target_branch = f"release-{parent_iid}"
        else:
            if step.get("merged_to_main"):
                return True
            target_branch = main_branch

        commits = [str(c).strip() for c in (step.get("commits") or []) if str(c).strip()]
        if commits:
            if all(self._gitlab_commit_in_branch(project_id, sha, target_branch) for sha in commits):
                return True

        if not child_iid:
            return False

        cache_key = (str(project_id), target_branch)
        if cache_key not in merged_mr_cache:
            try:
                mrs = self.api(
                    f"projects/{project_id}/merge_requests?state=merged&target_branch={quote(target_branch)}&per_page=100"
                ) or []
            except InboxError:
                mrs = []
            merged_mr_cache[cache_key] = [m for m in mrs if isinstance(m, dict)]

        child_str = str(child_iid)
        child_branch_tokens = (
            f"release-{child_str}",
            f"issue-{child_str}",
            f"subtask-{child_str}",
            f"child-{child_str}",
        )

        def is_child_branch(src: str) -> bool:
            if release_mode == "independent":
                return src == f"release-{child_str}"
            return any(tok in src for tok in child_branch_tokens)

        issue_ref_re = re.compile(rf"(?<!\d)#{re.escape(child_str)}(?!\d)")
        for mr in merged_mr_cache[cache_key]:
            src = str(mr.get("source_branch") or "")
            title = str(mr.get("title") or "")
            desc = str(mr.get("description") or "")
            if is_child_branch(src) or issue_ref_re.search(title) or issue_ref_re.search(desc):
                return True

        # 子单代码可能合在父单以外的项目（如后端仓），上面的本项目列表查不到，再查子单的跨项目关联 MR。
        # 关联关系含评论里编号撞车的无关 MR，所以这里只认子单分支名，不认「提到过子单」。
        try:
            related = self.api(f"projects/{project_id}/issues/{child_iid}/related_merge_requests?per_page=100") or []
        except InboxError:
            related = []
        for mr in related:
            if not isinstance(mr, dict):
                continue
            if mr.get("state") != "merged" or str(mr.get("target_branch") or "") != target_branch:
                continue
            if is_child_branch(str(mr.get("source_branch") or "")):
                return True
        return False

    def _subtask_occupies_slot(
        self,
        child_url: str,
        sub_meta: Mapping[str, Any],
        issue_cache: dict[str, dict[str, Any] | None],
    ) -> bool:
        """判断运行中的子单是否仍占用本机活跃并发槽；已关闭或已交卷（状态:待上线）不再占槽。"""
        if sub_meta.get("status") != "running":
            return False
        origin = self.state["origins"].get(child_url)
        if not origin:
            return False
        if child_url not in issue_cache:
            try:
                issue = self.api(f"projects/{origin['project_id']}/issues/{origin['iid']}")
                issue_cache[child_url] = issue if isinstance(issue, dict) else None
            except InboxError:
                issue_cache[child_url] = None
        issue = issue_cache.get(child_url)
        if not issue:
            return True
        if issue.get("state") == "closed":
            return False
        labels = set(issue.get("labels") or [])
        if READY_TO_SHIP_LABEL in labels:
            return False
        return True

    def _find_existing_subtask_issue(
        self,
        parent_origin: Mapping[str, Any],
        step: Mapping[str, Any],
        existing_cache: dict[tuple[Any, int], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        """建子单前核查同一父单下是否已存在同目标标题的子单（含已关闭历史子单），防 progress 丢 child 时重复建单。"""
        target_title = self._norm_step_title(step.get("title"))
        if not target_title:
            return None
        project = str(parent_origin["project"])
        project_id = parent_origin.get("project_id") or quote(project, safe="")
        parent_iid = int(parent_origin["iid"])
        cache_key = (project_id, parent_iid)
        rows: list[dict[str, Any]] | None = existing_cache.get(cache_key) if existing_cache is not None else None
        if rows is None:
            query = (
                f"projects/{project_id}/issues?state=all"
                f"&labels={quote(SUBTASK_LABEL, safe='')}"
                f"&search={quote(f'[父#{parent_iid}', safe='')}"
                f"&in=title&per_page=100"
            )
            fetched = self.api(query)
            rows = [item for item in fetched if isinstance(item, dict)] if isinstance(fetched, list) else []
            if existing_cache is not None:
                existing_cache[cache_key] = rows
        for item in rows:
            item_title = self._extract_subtask_step_title(item.get("title"), parent_iid)
            if item_title and item_title == target_title:
                return item
        return None

    def _ensure_child_issue(
        self,
        parent_origin: Mapping[str, Any],
        plan: Mapping[str, Any],
        step: dict[str, Any],
        step_idx: int,
        existing_subtasks_cache: dict[tuple[Any, int], list[dict[str, Any]]] | None = None,
    ) -> tuple[int, str]:
        """确保步骤对应的 GitLab 子 issue 存在，返回 (child_iid, canon_child_url)；建单失败抛 InboxError。"""
        project = str(parent_origin["project"])
        project_id = parent_origin.get("project_id") or quote(project, safe="")
        parent_iid = parent_origin["iid"]
        parent_url = str(plan.get("issue") or "")
        release_mode = str(plan.get("release_mode") or "shared")

        existing_iid = step.get("child")
        if existing_iid:
            existing_url = str(step.get("child_url") or "")
            if not existing_url:
                base = parent_url.split("/-/issues/")[0] if "/-/issues/" in parent_url else f"https://{self.host}/{project}"
                existing_url = f"{base}/-/issues/{existing_iid}"
                step["child_url"] = GP.canon_issue_url(existing_url)
            return int(existing_iid), GP.canon_issue_url(step["child_url"])

        if not step.get("allow_duplicate"):
            dup = self._find_existing_subtask_issue(parent_origin, step, existing_subtasks_cache)
            if dup is not None and dup.get("iid"):
                dup_iid = int(dup["iid"])
                dup_state = str(dup.get("state") or "unknown")
                dup_url = GP.canon_issue_url(
                    str(dup.get("web_url") or f"https://{self.host}/{project}/-/issues/{dup_iid}")
                )
                msg = (
                    f"父单 #{parent_iid} 已存在同标题子单 #{dup_iid}（state={dup_state}，{dup_url}），"
                    "已阻止重复建单；请核查 progress.json 回填原 child 并校准状态，或调整标题；"
                    "如确需重跑请在步骤设置 allow_duplicate=true。"
                )
                log(f"blocked duplicate child issue for parent #{parent_iid} step {step_idx}: existing #{dup_iid} ({dup_state})")
                raise DuplicateSubtaskError(msg)

        mode_cn = "分开上线（独立 release 分支）" if release_mode == "independent" else f"一起上线（合入根 release-{parent_iid}）"
        title = f"[父#{parent_iid} · 子{step_idx}] {step.get('title') or f'子任务 {step_idx}'}"
        deps = step.get("blocked_by") or []
        dep_text = "、".join(f"子{d}" for d in deps) if deps else "无"
        files = self._as_str_list(step.get("writable_files"))
        files_text = "、".join(f"`{f}`" for f in files) if files else "由子单范围自定（不越权改其他子单模块）"
        acc = self._as_str_list(step.get("acceptance"))
        acc_lines = "\n".join(f"- {a}" for a in acc) if acc else "- 参见父单对应验收条目"
        deploy_dev = bool(step.get("deploy_develop", release_mode == "independent"))
        body = (
            f"父单：{parent_url}\n"
            f"发布模式：{mode_cn}\n"
            f"父单批准依据：{plan.get('approved_by')}\n"
            f"前置子单：{dep_text}\n"
            f"可写文件边界：{files_text}\n"
            f"是否单独进 develop 录屏：{'是' if deploy_dev else '否（合并至 release-' + str(parent_iid) + ' 后由父单统一全链路真机验收）'}\n\n"
            f"## 本子单验收条目\n{acc_lines}\n"
        )
        payload: dict[str, Any] = {
            "title": title,
            "description": body,
            "labels": f"{SUBTASK_LABEL},状态:待开始",
        }
        if self.me_id:
            payload["assignee_ids"] = [self.me_id]
        try:
            created = self.api(f"projects/{project_id}/issues", "POST", payload=payload)
        except InboxError as exc:
            log(f"create child issue failed for parent #{parent_iid} step {step_idx}: {exc}")
            raise
        if not isinstance(created, dict) or not created.get("iid"):
            err = f"invalid create child issue response: {str(created)[:200]}"
            log(f"create child issue failed for parent #{parent_iid} step {step_idx}: {err}")
            raise InboxError(err)
        child_iid = int(created["iid"])
        child_url = GP.canon_issue_url(
            str(created.get("web_url") or f"https://{self.host}/{project}/-/issues/{child_iid}")
        )
        step["child"] = child_iid
        step["child_url"] = child_url
        if existing_subtasks_cache is not None:
            existing_subtasks_cache.setdefault((project_id, int(parent_iid)), []).append({
                "iid": child_iid,
                "state": str(created.get("state") or "opened"),
                "title": str(created.get("title") or title),
                "web_url": child_url,
            })
        log(f"created child issue #{child_iid} for parent #{parent_iid} step {step_idx} ({release_mode})")
        return child_iid, child_url

    def _build_subtask_prompt(
        self,
        parent_origin: Mapping[str, Any],
        plan: Mapping[str, Any],
        step: Mapping[str, Any],
        step_idx: int,
        child_iid: int,
        child_url: str,
        progress_path: Path,
    ) -> str:
        parent_iid = parent_origin["iid"]
        parent_url = str(plan.get("issue") or "")
        release_mode = str(plan.get("release_mode") or "shared")
        main_branch = str(plan.get("main_branch") or "main")
        deploy_dev = bool(step.get("deploy_develop", release_mode == "independent"))
        files = ", ".join(self._as_str_list(step.get("writable_files"))) or "按子单范围"
        acc = "; ".join(self._as_str_list(step.get("acceptance"))) or "见父单对应验收条目"

        if release_mode == "shared":
            branch_rule = (
                f"发布方式：一起上线（共用父单 release-{parent_iid}）。"
                f"请基于 origin/release-{parent_iid}（若尚不存在先从 origin/{main_branch} 创建并推送 release-{parent_iid}）"
                f"切开发分支完成编码、真实单测与独立 code-review，合并回 release-{parent_iid} 后更新父单进度文件 "
                f"{progress_path}（填入本子单 commits 并标记 merged_to_release=true），在子单用 --kind step-done 留档并执行 wrapup 释放窗格。"
                + (
                    "本子单显式要求单独进 develop 验证，请补做 develop 冒烟录屏。"
                    if deploy_dev
                    else "本子单免单独合 develop 录屏与免开到 main 的 MR，等全部子单齐活后由父单统一进 develop 做全链路真机录屏验收。"
                )
            )
        else:
            branch_rule = (
                f"发布方式：分开上线（独立 release-{child_iid}）。"
                f"请基于最新 origin/{main_branch} 创建 release-{child_iid}，走完整交付流程（含独立 code-review、合 develop 真机录屏、"
                f"release-check），开 release-{child_iid} → {main_branch} MR 并用 --kind delivery-done 交卷。"
            )

        child_task = default_task_id({"project": parent_origin.get("project"), "iid": child_iid}) or f"{child_iid}"
        return (
            f"[子任务自动派单] 源 issue：{child_url}（父单 {parent_url} #{parent_iid} 的第 {step_idx} 号子单，"
            f"父单已获用户批准：{plan.get('approved_by')}，免重复走门槛 1 验收卡确认，直接进入开发交付）。\n"
            f"任务标识：{child_task}（登记 INDEX.md、STATE.md 与收尾时 --task 固定传此值）\n"
            f"子单目标：{step.get('title')}\n"
            f"可写文件边界：{files}\n"
            f"验收条目：{acc}\n"
            f"角色记录：所有成员一律经 member-start.py 领取（自动登记 role-ledger.jsonl，父单最终交付会跨子单校验开发≠评审）。\n"
            f"{branch_rule}"
        )

    def _sync_parent_progress_issue(self, plan: Mapping[str, Any]) -> None:
        repo = str(plan.get("repo") or "")
        task = str(plan.get("task") or "")
        issue = str(plan.get("issue") or "")
        if not repo or not task or not issue:
            return
        res = self._exec([
            sys.executable, str(TASK_RECORD), "progress",
            "--repo", repo, "--task", task, "--issue", issue,
        ])
        if res.returncode != 0:
            log(f"sync parent progress failed for {task}: {(res.stderr or res.stdout).strip()[:160]}")

    def _resolve_subtask_key(self, parent_url: str, step: Mapping[str, Any]) -> str:
        """解析步骤在 state['subtasks'] 中的键：优先 child_url，缺失时按 parent_url + child_iid 匹配。"""
        raw_curl = str(step.get("child_url") or "").strip()
        if raw_curl:
            if raw_curl in self.state["subtasks"]:
                return raw_curl
            canon = GP.canon_issue_url(raw_curl)
            if canon in self.state["subtasks"]:
                return canon
        child_iid = step.get("child")
        if child_iid is not None:
            canon_parent = GP.canon_issue_url(parent_url)
            for k, meta in self.state["subtasks"].items():
                if not isinstance(meta, Mapping):
                    continue
                if GP.canon_issue_url(str(meta.get("parent_url") or "")) == canon_parent and str(meta.get("child_iid")) == str(child_iid):
                    return k
        return ""

    @staticmethod
    def _split_step_failure_key(parent_url: str, step_idx: int) -> str:
        return f"{GP.canon_issue_url(parent_url)}#{step_idx}"

    def _clear_split_step_failure(self, parent_url: str, step_idx: int | None = None) -> bool:
        """清除单个步骤或整张父单的连续建单/拉起失败计数，返回是否有实际清理。"""
        failures: dict[str, Any] = self.state["split_step_failures"]
        if step_idx is not None:
            return failures.pop(self._split_step_failure_key(parent_url, step_idx), None) is not None
        prefix = f"{GP.canon_issue_url(parent_url)}#"
        removed = False
        for k in [key for key in failures if key.startswith(prefix)]:
            failures.pop(k, None)
            removed = True
        return removed

    def _record_split_step_failure(
        self,
        parent_origin: Mapping[str, Any],
        plan: Mapping[str, Any],
        progress_path: Path,
        step: Mapping[str, Any],
        step_idx: int,
        *,
        stage: str,
        error: str,
    ) -> bool:
        """累计子单创建/拉起连续失败次数；达阈值后唤醒一次父调度者兜底，避免静默卡死且不重复刷屏。"""
        parent_url = str(plan.get("issue") or "")
        parent_repo = str(plan.get("repo") or parent_origin.get("repo") or "")
        parent_iid = parent_origin["iid"]
        key = self._split_step_failure_key(parent_url, step_idx)
        now = float(self.now())
        brief_err = " ".join((error or "unknown error").split())[:300]
        failures: dict[str, Any] = self.state["split_step_failures"]
        prev = failures.get(key)
        # 切换失败阶段（例如建单恢复后改在拉起阶段失败）按新阶段重新累计与升级
        if isinstance(prev, dict) and prev.get("stage") == stage:
            count = int(prev.get("count") or 0) + 1
            first_at = float(prev.get("first_at") or now)
            escalated_at = prev.get("escalated_at")
        else:
            count = 1
            first_at = now
            escalated_at = None
        entry: dict[str, Any] = {
            "parent_url": GP.canon_issue_url(parent_url),
            "parent_iid": parent_iid,
            "step_index": step_idx,
            "child_iid": step.get("child"),
            "stage": stage,
            "count": count,
            "error": brief_err,
            "first_at": first_at,
            "last_at": now,
            "escalated_at": escalated_at,
        }
        failures[key] = entry
        threshold = 1 if stage == "duplicate" else SUBTASK_FAIL_ESCALATE_THRESHOLD
        if count < threshold or escalated_at:
            return False
        if not parent_repo or not parent_url:
            return False
        child_iid = step.get("child")
        child_url = str(step.get("child_url") or "")
        child_hint = f"（子单 #{child_iid} {child_url}）".strip() if child_iid else ""
        step_title = str(step.get("title") or f"子任务 {step_idx}")
        if stage == "duplicate":
            headline = (
                f"[子任务编排阻塞] 父单 #{parent_iid} 第 {step_idx} 号子单「{step_title}」{child_hint}"
                "命中已有同标题子单，已阻止自动重复建单，请立即核查并修正："
            )
        else:
            stage_cn = "创建子单 issue" if stage == "create" else f"拉起子单 #{child_iid} 独立调度者"
            headline = (
                f"[子任务编排阻塞] 父单 #{parent_iid} 第 {step_idx} 号子单「{step_title}」{child_hint}"
                f"连续 {count} 次{stage_cn}失败，请立即排查并接手推进："
            )
        escalation = (
            f"{headline}\n"
            f"- 失败阶段：{stage}\n"
            f"- 最近错误：{brief_err}\n"
            f"- 父单进度文件：{progress_path}\n"
            "请核查失败原因并处置（例如补建/回填进度文件后由收件箱继续拉起，或无法自动恢复时用 "
            "task-record.py note --kind risk 通知用户并按规则发 ntfy）。"
        )
        try:
            delivered = self.deliver(parent_repo, parent_url, escalation, DELIVER)
        except InboxError as exc:
            log(f"escalate split-plan parent #{parent_iid} step {step_idx} {stage} failure failed: {exc}")
            return False
        if delivered is None:
            log(f"escalate split-plan parent #{parent_iid} step {step_idx} {stage} failure deferred: deliver returned None")
            return False
        entry["escalated_at"] = now
        log(f"escalated split-plan parent #{parent_iid} step {step_idx} {stage} failure ({count}x) to parent scheduler")
        return True

    def orchestrate_split_plans(self) -> int:
        """巡检已批准的父子单拆解计划：同步子单完成态、按依赖与并发上限解锁新子单、齐活后唤醒父单。"""
        plans, closed_plans = self._collect_split_plans()
        state_changed = False
        actions = 0

        # 对已关闭但仍滞留在 split-plans.json 中的父单做善后收口（联动关闭 shared 子单并摘除注册表项）
        for canon_parent, closed_plan, closed_parent_origin in closed_plans:
            before_origins = len(self.state["origins"])
            before_subtasks = len(self.state["subtasks"])
            closed_n, all_ok = self._close_shared_subtasks_for_parent(canon_parent, closed_parent_origin, closed_plan)
            if closed_n > 0 or len(self.state["origins"]) != before_origins or len(self.state["subtasks"]) != before_subtasks:
                state_changed = True
                actions += max(1, closed_n)
            if all_ok:
                if self._clear_split_step_failure(canon_parent):
                    state_changed = True
                if self._unregister_split_plan(canon_parent):
                    actions += 1
                    log(f"pruned closed parent split-plan registry entry: {canon_parent}")

        if not plans:
            if state_changed:
                save_state(self.state)
            return actions

        merged_mr_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        issue_cache: dict[str, dict[str, Any] | None] = {}
        existing_subtasks_cache: dict[tuple[Any, int], list[dict[str, Any]]] = {}
        raw_snapshots: dict[Path, str] = getattr(self, "_last_split_plan_raws", {})

        # 第一遍：先刷新所有计划中 done/running 步骤的真实完成态，避免已完结子单滞留 running 占槽或空打 API
        plan_dirty: dict[Path, bool] = {}
        plan_updates: dict[Path, list[dict[str, Any]]] = {}
        for progress_path, plan, parent_origin in plans:
            dirty = False
            updates = plan_updates.setdefault(progress_path, [])
            parent_url = str(plan.get("issue") or "")
            steps: list[dict[str, Any]] = plan["steps"]
            for idx, step in enumerate(steps, 1):
                st = str(step.get("state") or "pending")
                if st in ("running", "done") and self._clear_split_step_failure(parent_url, idx):
                    state_changed = True
                sub_key = self._resolve_subtask_key(parent_url, step)
                if st == "done":
                    if sub_key and isinstance(self.state["subtasks"].get(sub_key), dict):
                        if self.state["subtasks"][sub_key].get("status") != "done":
                            self.state["subtasks"][sub_key]["status"] = "done"
                            state_changed = True
                            actions += 1
                            log(
                                f"split-plan parent #{parent_origin['iid']} step {idx} "
                                f"(child #{step.get('child')}) synced subtask status -> done"
                            )
                    continue
                if st == "running" and self._step_merged_in_gitlab(parent_origin, plan, step, merged_mr_cache):
                    step["state"] = "done"
                    step["status"] = "已完成"
                    done_patch: dict[str, Any] = {
                        "kind": "mark_done",
                        "step_index": idx,
                        "title": step.get("title"),
                        "child": step.get("child"),
                    }
                    if plan.get("release_mode") == "shared":
                        step["merged_to_release"] = True
                        done_patch["merged_to_release"] = True
                    else:
                        step["merged_to_main"] = True
                        done_patch["merged_to_main"] = True
                    updates.append(done_patch)
                    if sub_key and isinstance(self.state["subtasks"].get(sub_key), dict):
                        self.state["subtasks"][sub_key]["status"] = "done"
                        state_changed = True
                    dirty = True
                    actions += 1
                    log(
                        f"split-plan parent #{parent_origin['iid']} step {idx} "
                        f"(child #{step.get('child')}) marked done"
                    )
            plan_dirty[progress_path] = dirty

        # 统计当前全局真正在占并发槽的子单数量
        active_slots = sum(
            1 for curl, meta in list(self.state["subtasks"].items())
            if isinstance(meta, Mapping) and self._subtask_occupies_slot(curl, meta, issue_cache)
        )

        # 第二遍：按依赖解锁待办子单（受并发上限保护）或在全部完成后唤醒父调度者
        for progress_path, plan, parent_origin in plans:
            dirty = plan_dirty.get(progress_path, False)
            updates = plan_updates.setdefault(progress_path, [])
            set_parent_notified_at: str | None = None
            steps = plan["steps"]
            plan_cap = min(self.max_active_subtasks, max(1, int(plan.get("max_concurrency") or self.max_active_subtasks)))
            done_indices = {idx for idx, s in enumerate(steps, 1) if str(s.get("state") or "") == "done"}

            for idx, step in enumerate(steps, 1):
                if str(step.get("state") or "pending") != "pending":
                    continue
                deps = [int(d) for d in (step.get("blocked_by") or [])]
                if not all(d in done_indices for d in deps):
                    continue
                if active_slots >= plan_cap:
                    log(
                        f"split-plan parent #{parent_origin['iid']} step {idx} queued: "
                        f"active_slots={active_slots} >= cap={plan_cap}"
                    )
                    break
                try:
                    child_iid, child_url = self._ensure_child_issue(
                        parent_origin, plan, step, idx, existing_subtasks_cache=existing_subtasks_cache
                    )
                except DuplicateSubtaskError as exc:
                    if self._record_split_step_failure(
                        parent_origin,
                        plan,
                        progress_path,
                        step,
                        idx,
                        stage="duplicate",
                        error=str(exc),
                    ):
                        actions += 1
                    state_changed = True
                    continue
                except InboxError as exc:
                    if self._record_split_step_failure(
                        parent_origin,
                        plan,
                        progress_path,
                        step,
                        idx,
                        stage="create",
                        error=str(exc),
                    ):
                        actions += 1
                    state_changed = True
                    continue
                parent_url = str(plan.get("issue") or "")
                child_repo = str(parent_origin["repo"])
                child_origin = self.state["origins"].setdefault(child_url, {
                    "project": parent_origin["project"],
                    "project_id": parent_origin.get("project_id") or quote(str(parent_origin["project"]), safe=""),
                    "iid": child_iid,
                    "repo": child_repo,
                    "initiator": parent_origin.get("initiator") or next(iter(self.allowed), ""),
                    "last_note_id": 0,
                    "mode": DELIVER,
                    "notify": parent_origin.get("notify", QUIET),
                    "model": parent_origin.get("model", ""),
                    "thinking": parent_origin.get("thinking", ""),
                    "is_subtask": True,
                    "parent_url": parent_url,
                    "parent_iid": parent_origin["iid"],
                    "parent_task": str(plan.get("task") or ""),
                    "release_mode": str(plan.get("release_mode") or "shared"),
                    "step_index": idx,
                    "step_title": str(step.get("title") or ""),
                })
                child_task = default_task_id(child_origin) or child_url
                prompt_text = self._build_subtask_prompt(
                    parent_origin, plan, step, idx, child_iid, child_url, progress_path
                )
                launch_err = ""
                try:
                    launched = self.launch(child_repo, prompt_text, child_task, child_url)
                except InboxError as exc:
                    log(f"launch child #{child_iid} failed: {exc}")
                    launch_err = str(exc)
                    launched = False
                if launched:
                    step["state"] = "running"
                    step["status"] = "进行中"
                    updates.append({
                        "kind": "launched",
                        "step_index": idx,
                        "title": step.get("title"),
                        "child": child_iid,
                        "child_url": child_url,
                    })
                    self.state["subtasks"][child_url] = {
                        "parent_url": parent_url,
                        "parent_iid": parent_origin["iid"],
                        "child_iid": child_iid,
                        "step_index": idx,
                        "release_mode": str(plan.get("release_mode") or "shared"),
                        "status": "running",
                        "launched_at": float(self.now()),
                    }
                    self._clear_split_step_failure(parent_url, idx)
                    active_slots += 1
                    dirty = True
                    state_changed = True
                    actions += 1
                    log(
                        f"launched child #{child_iid} (parent #{parent_origin['iid']} step {idx}, "
                        f"active_slots={active_slots}/{plan_cap})"
                    )
                else:
                    # 仍先落盘已创建的 child issue 编号，避免下一轮重复建单
                    updates.append({
                        "kind": "created",
                        "step_index": idx,
                        "title": step.get("title"),
                        "child": child_iid,
                        "child_url": child_url,
                    })
                    dirty = True
                    state_changed = True
                    if self._record_split_step_failure(
                        parent_origin,
                        plan,
                        progress_path,
                        step,
                        idx,
                        stage="launch",
                        error=launch_err or f"launch child #{child_iid} returned False (entry cooldown or rejected)",
                    ):
                        actions += 1

            # 全部步骤已完成 → 唤醒一次父调度者收口
            if steps and all(str(s.get("state") or "") == "done" for s in steps) and not plan.get("parent_notified_at"):
                parent_url = str(plan.get("issue") or "")
                parent_repo = str(plan.get("repo") or parent_origin.get("repo") or "")
                parent_iid = parent_origin["iid"]
                release_mode = str(plan.get("release_mode") or "shared")
                summary_lines = [
                    f"- 子{i}（#{s.get('child')}）{s.get('title')}：已完成"
                    for i, s in enumerate(steps, 1)
                ]
                if release_mode == "shared":
                    wakeup = (
                        f"[子任务全部就绪] 父单 #{parent_iid} 的全部 {len(steps)} 个子单已合并进 release-{parent_iid}：\n"
                        + "\n".join(summary_lines)
                        + f"\n请立即统一把 release-{parent_iid} 合入 develop，执行全链路真机录屏验收、跑 release-check "
                        f"与跨子单角色独立性校验，并开唯一的 release-{parent_iid} → {plan.get('main_branch') or 'main'} MR 交卷。"
                    )
                else:
                    wakeup = (
                        f"[子任务全部上线] 父单 #{parent_iid} 的全部 {len(steps)} 个独立子单均已合入 "
                        f"{plan.get('main_branch') or 'main'}：\n"
                        + "\n".join(summary_lines)
                        + "\n请更新根 issue 进度汇总并回复用户确认总需求已完成、是否关闭父单。"
                    )
                try:
                    delivered = self.deliver(parent_repo, parent_url, wakeup, DELIVER)
                except InboxError as exc:
                    log(f"wake parent #{parent_iid} failed: {exc}")
                    delivered = None
                if delivered is not None:
                    set_parent_notified_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now()))
                    plan["parent_notified_at"] = set_parent_notified_at
                    dirty = True
                    actions += 1
                    log(f"woke parent scheduler for #{parent_iid} ({release_mode}): all {len(steps)} subtasks done")

            if dirty:
                saved_plan = self._save_progress_plan(
                    progress_path,
                    plan,
                    orig_raw=raw_snapshots.get(progress_path),
                    step_updates=updates,
                    set_parent_notified_at=set_parent_notified_at,
                )
                self._sync_parent_progress_issue(saved_plan)

        if state_changed:
            save_state(self.state)
        return actions

    # ---- 一轮 ----

    def poll(self) -> None:
        if not self.me:
            user_info = self.api("user")
            self.me = user_info["username"]
            if isinstance(user_info.get("id"), int):
                self.me_id = user_info["id"]
        self.notify_protocol_change()
        first_error: Exception | None = None
        try:
            # 先接回重开的发起 issue：同一轮里的 @ 待办（如 `/new @本账号`）才会按发起 issue 处理。
            self.track_reopened()
            todos = self.poll_api("todos?state=pending&type=Issue&per_page=100")
            for todo in todos:
                author = todo.get("author") if isinstance(todo.get("author"), Mapping) else {}
                actor = str(author.get("username") or "")
                project = todo["project"]["path_with_namespace"]
                if self.is_ignored_actor(author):
                    continue  # 跳过自动化机器人触发的待办，避免被动登记单误拉调度。
                if self.dynamic_projects:
                    # 全项目模式：任何非机器人同事指派/@机器人都允许自动拉起只读分析，但权限敏感指令仍在 handle_note 限制仅本人。
                    relevant = actor != self.me and self.is_project_allowed(project)
                else:
                    relevant = actor in self.allowed and project in self.projects
                if not relevant:
                    continue  # 非范围项目或自指派：不处理也不标记，留给人看。
                action = todo["action_name"]
                if (todo.get("target") or {}).get("state") == "opened":
                    self.restore_reopened_origin(GP.canon_issue_url(todo["target_url"]))
                if action == "assigned":
                    self.handle_assignment(todo)
                elif action in ("mentioned", "directly_addressed"):
                    self.handle_mention(todo)
            shared = self.poll_origins()
            self.orchestrate_split_plans()
            self.poll_followed(shared)
        except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            first_error = exc
        # 本人待办与指派单扫描不依赖前面的多项目查询结果：偶发网络抖动或单项目失败时仍补扫登记，
        # 避免新登记待处理单被连带跳过；仅在服务端 429/5xx 过载时跳过，避免继续加压。
        if first_error is None or not PB.is_server_overload_error(first_error):
            try:
                self.poll_user_items()
            except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        self.prune_closed_watched(time.time())
        self.reap_idle_schedulers()
        # 默认不留空闲调度者（keep=0）时，启动宽限期内暂缓轮转，避免马上要关闭的空闲 tab 被白白 /clear。
        if not (self.max_idle_schedulers_per_repo == 0 and self._in_reap_launch_grace(float(self.now()))):
            self.rotate_oversized_idle_schedulers()
        self.auto_clear_long_schedulers()
        self.maybe_clean_tmp(time.time())


def parse_dialog(screen: str) -> dict[str, Any] | None:
    """从屏幕文字读出最下面那道单选题：{question, options[{label, detail, typing}], cursor, fingerprint}。

    认 omp 的 Ask 框（「○」选项、外框「│」）和 Claude Code 的编号选项（「1. Yes」）；光标行带「❯」。
    读不出、少于两个选项、编号不连续或是多选题时返回 None，交给人到电脑上处理，不猜。
    """
    lines = [line.strip().strip("│┃").strip() for line in screen.splitlines()]
    last = next((i for i in range(len(lines) - 1, -1, -1) if DIALOG_OPTION.match(lines[i])), None)
    if last is None:
        return None
    start = last  # 往上找到这一组的顶：遇到空行或分隔线为止
    while start > 0 and lines[start - 1] and not DIALOG_RULE.match(lines[start - 1]):
        start -= 1
    block = lines[start:last + 1]
    if any(DIALOG_CHECKBOX.match(line) for line in block):
        return None
    first = next(i for i, line in enumerate(block) if DIALOG_OPTION.match(line))
    question = block[:first]
    if not question:  # omp：题目在分隔线上面
        top = start - 1
        while top > 0 and lines[top] and DIALOG_RULE.match(lines[top]):
            top -= 1
        while top >= 0 and lines[top] and not DIALOG_RULE.match(lines[top]) and len(question) < 4:
            question.insert(0, lines[top])
            top -= 1
    options: list[dict[str, Any]] = []
    cursor, numbers = 0, []
    for line in block[first:]:
        match = DIALOG_OPTION.match(line)
        if match:
            if match.group("cursor"):
                cursor = len(options)
            if match.group("num"):
                numbers.append(int(match.group("num")))
            label = match.group("label")
            options.append({"label": label, "detail": "", "typing": bool(DIALOG_TYPING.search(label))})
        else:
            options[-1]["detail"] = f"{options[-1]['detail']} {line}".strip()
    if len(options) < 2 or (numbers and numbers != list(range(1, len(options) + 1))):
        return None
    text = " ".join(question)
    fingerprint = json.dumps([text, [o["label"] for o in options]], ensure_ascii=False)
    return {"question": text, "options": options, "cursor": cursor, "fingerprint": fingerprint}


def previous_stage(events: Sequence[Mapping[str, Any]]) -> str | None:
    """按标签历史找进入最近一次「等你处理」之前的进度阶段；之前没有别的进度标签就返回 None。"""
    last_other: str | None = None
    before_wait: str | None = None
    for event in sorted(events, key=lambda e: (e.get("created_at") or "", e.get("id") or 0)):
        name = ((event.get("label") or {}).get("name")) or ""
        if not name.startswith(STAGE_PREFIX) or event.get("action") != "add":
            continue
        if name == WAITING_LABEL:
            before_wait = last_other
        else:
            last_other = name
    return before_wait

_FIND_SCHEDULER: Any = None


def find_scheduler_module() -> Any:
    global _FIND_SCHEDULER
    if _FIND_SCHEDULER is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("find_scheduler", Path(__file__).with_name("find-scheduler.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("find_scheduler", module)  # dataclass 要从 sys.modules 找到所在模块
        spec.loader.exec_module(module)
        _FIND_SCHEDULER = module
    return _FIND_SCHEDULER


def parse_time(text: str) -> float:
    """GitLab 时间（如 2026-10-27T09:00:00.123Z 或带 +08:00）转时间戳。"""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def load_json(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def load_config(shared_path: Path = CONFIG_PATH, local_path: Path = LOCAL_CONFIG_PATH) -> dict[str, Any] | None:
    """合并入库配置与本机配置；shared 未配置 projects 时启用全项目动态监听。"""
    shared = load_json(shared_path, None)
    if shared is None:
        return None
    local = load_json(local_path, {})
    paths = dict(local.get("projects", {}))
    merged = {**shared, **{k: v for k, v in local.items() if k != "projects"}}
    if "ignored_actors" in shared or "ignored_actors" in local:
        merged["ignored_actors"] = sorted(
            {
                str(u).strip()
                for src in (shared.get("ignored_actors") or [], local.get("ignored_actors") or [])
                if isinstance(src, list)
                for u in src
                if str(u).strip()
            }
        )
    merged["local_projects"] = dict(paths)
    if "projects" not in shared or shared.get("projects") in (None, []):
        merged["dynamic_projects"] = True
        merged["projects"] = dict(paths)
        return merged
    wanted = shared.get("projects", [])
    if isinstance(wanted, dict):  # 旧格式：入库文件里直接写了路径
        paths = {**wanted, **paths}
        wanted = list(wanted)
    merged["dynamic_projects"] = False
    merged["projects"] = {p: paths[p] for p in wanted if p in paths}
    for p in wanted:
        if p not in paths:
            log(f"skip {p}: no local repo path in {local_path.name}")
    return merged


def save_state(state: Mapping[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(STATE_PATH)  # 原子替换，避免中途退出留下半截状态。


def watched_scripts(base_dir: Path | None = None) -> tuple[Path, ...]:
    root = base_dir or Path(__file__).resolve().parent
    return tuple(
        root / name
        for name in (
            "gitlab-inbox.py", "herdr_runtime.py", "start-scheduler.py", "active_locks.py", "gitlab_projects.py",
            "find-scheduler.py", "proactive.py", "retrospect.py", "jev_client.py", "jev_gates.py",
            "poll_backoff.py", "role_config.py",
        )
    )


def snapshot_mtimes(paths: Sequence[Path]) -> dict[Path, int]:
    return {p: p.stat().st_mtime_ns for p in paths if p.exists()}


def reloadable_changes(baseline: Mapping[Path, int], paths: Sequence[Path]) -> list[Path]:
    """检测常驻进程依赖的本地脚本是否已更新；存在语法错误或半截写入时暂缓重载。"""
    current = snapshot_mtimes(paths)
    changed = [p for p in paths if baseline.get(p) != current.get(p)]
    if not changed:
        return []
    for p in paths:
        if p.exists():
            try:
                compile(p.read_bytes(), str(p), "exec")
            except (OSError, SyntaxError) as error:
                log(f"skip hot-reload due to invalid syntax in {p.name}: {error}")
                return []
    return changed


MAX_POLL_BACKOFF_S = PB.MAX_POLL_BACKOFF_S
FAILURE_HEARTBEAT_EVERY = PB.FAILURE_HEARTBEAT_EVERY
compute_poll_backoff = PB.compute_poll_backoff
PollFailureTracker = PB.PollFailureTracker


def scout_busy(scout: Any) -> bool:
    thread = getattr(scout, "_thread", None)
    return bool(thread is not None and thread.is_alive())


def main(argv: Sequence[str] | None = None) -> int:
    global _EVENT_LOG_PATH
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="run a single polling round")
    args = parser.parse_args(argv)
    watched = watched_scripts()
    baseline = snapshot_mtimes(watched)
    config = load_config()
    if config is None:
        print(f"missing config {CONFIG_PATH}", file=sys.stderr)
        return 1
    if not args.once:
        _EVENT_LOG_PATH = STATE_PATH.parent / "gitlab-inbox-events.log"
    inbox = Inbox(config, load_json(STATE_PATH, {}))
    scout = start_scout(config) if not args.once else None
    retro = start_retrospect(config) if not args.once else None
    tracker = PollFailureTracker()
    base_interval = int(config.get("interval_seconds", 60))
    while True:
        round_started = time.monotonic()
        poll_ok = False
        try:
            inbox.poll()
            poll_ok = True
            recovered = tracker.record_success()
            if recovered:
                log(recovered)
        except (InboxError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            # 单轮失败（网络、glab、herdr）不退出常驻进程；--once 时如实返回失败。
            notice = tracker.record_failure(error)
            if notice:
                log(notice)
            if args.once:
                return 1
        if args.once:
            return 0
        if not scout_busy(scout) and not scout_busy(retro):
            changed = reloadable_changes(baseline, watched)
            if changed:
                names = ", ".join(p.name for p in changed)
                log(f"reloading gitlab-inbox after code update: {names}")
                os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
        if poll_ok:
            if scout is not None:
                scout.tick_in_background()  # 主动接活（observe 档）仅在收件箱连通轮次后台触发
            if retro is not None:
                retro.tick_in_background()  # 周期复盘（周二/周五 12:00）在连通轮次后台触发
        wait_s = compute_poll_backoff(base_interval, tracker.consecutive_failures)
        # 正常轮次按开始时间对齐，避免每轮请求耗时累加到 60 秒间隔上。
        elapsed = time.monotonic() - round_started if poll_ok else 0.0
        time.sleep(max(0.0, wait_s - elapsed))


def start_scout(config: Mapping[str, Any]) -> Any:
    """加载同目录的 proactive.py（主动接活）；没有规则文件或加载失败就不启用，收件箱照常工作。"""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("proactive", Path(__file__).resolve().parent / "proactive.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not module.RULES_PATH.exists():
            log(f"proactive off: no {module.RULES_PATH.name}")
            return None
        scout_config = dict(config)
        if config.get("dynamic_projects"):
            scout_config["projects"] = []
            scout_config.setdefault("local_projects", dict(config.get("projects") or {}))
        return module.Scout(scout_config)
    except Exception as error:  # 主动接活起不来不能影响收件箱
        log(f"proactive off: {error!r}")
        return None


def start_retrospect(config: Mapping[str, Any]) -> Any:
    """加载同目录的 retrospect.py（周二/周五 12:00 周期复盘）；加载失败不影响收件箱。"""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("retrospect", Path(__file__).resolve().parent / "retrospect.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not dict(config.get("retrospect") or {}).get("enabled", True):
            log("retrospect off: disabled in config")
            return None
        return module.Retrospect(config)
    except Exception as error:
        log(f"retrospect off: {error!r}")
        return None


if __name__ == "__main__":
    sys.exit(main())
