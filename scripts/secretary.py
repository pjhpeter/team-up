"""秘书：和机器人的私聊窗口就是秘书，统一转达各交付的消息、白天每半小时巡检（23:00-次日 09:00 停止巡检播报）、凭已掌握的现状回答进度提问、转发用户的快速回复。

问题：同时跑多个交付时，按单建话题不仅没人点进去看，过程存档还会把真正要拍板的消息淹没。
办法：私聊窗口统一由秘书承接，建单和关联只做普通回复（不新建飞书话题），免打扰模式下只把需要用户决定、实质答复和整项交卷马上发到私聊主窗口（过程存档与步骤汇总留 GitLab，发 /详尽 则每条都转），巡检有变化或异常才汇报。
自然消息由一次模型决策识别新需求、已有任务转达、问答或追问，代码核验目标来源后由桥执行，避免背景被误作授权。
私聊建单/关联的 issue 直接登记进秘书跟进清单（历史遗留话题仍兼容回复）；群聊建单/关联保留群话题同步，秘书同时私聊转达。

只由 feishu-bridge.py 调用（同一进程、同一份飞书连接与状态文件），不单独运行：
  开启：白名单用户第一次在私聊里说话，桥就记下这个私聊窗口，之后的转达和巡检都发到这里，不需要命令。
  自然消息（包括对转达的回复、名称指代、进度提问）统一走 classify_intent：
    create / relay / answer / clarify → 桥分别负责建单、原文转达、只读答复或追问。
    问某张任务的现状（进度、在干什么、卡在哪）由秘书按现查的事实直接答；原因、取舍、指令和授权仍原文转给调度者，拿不准时转交并附现状。
    mode 只表达本次授权；引用、附件和历史不能让普通查询升级成开工指令。
    结构或目标校验失败返回 None，由桥告知用户尚未执行，不回退旧语义入口。
  明确的斜杠指令和帮助入口由桥处理；模型 runner 与消息转达继续共用秘书现有实现。
看哪些 issue：收件箱登记的发起/关注 issue（state/gitlab-inbox.json 的 origins 与 watched_issues）、私聊直接关注的 issue（followed），加上飞书桥里还没关闭的群聊/历史话题。
免打扰下 Agent 评论按 hwf-kind 标记与已知过程回执过滤，只推待办/风险/实质答复/整项交付完成；私聊关注的 issue 也保留其他人评论。详尽模式除固定转交回执外全转。
巡检只读：GitLab GET、find-scheduler --owner-of、hc get、本机 INDEX/STATE 修改时间。
唯一的写动作是催办：进行中任务停工满 15 分钟时用 hc send 往调度者终端发一条提醒（不写 GitLab），再过 15 分钟仍没恢复才告警用户。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

_SEC_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SEC_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SEC_SCRIPTS_DIR)
import herdr_runtime as _HR

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
PATROL_S = 30 * 60  # 白天每半小时巡检一次
PATROL_QUIET_START_HOUR = 23  # 夜间静默起始（当地时间 23:00 起停止巡检与空转播报）
PATROL_QUIET_END_HOUR = 9  # 夜间静默结束（当地时间 09:00 起恢复）
IDLE_ALERT_S = 3 * 3600  # 在途交付超过这么久没有任何动静，巡检里标出来
STALL_ALERT_S = 15 * 60  # 进行中交付的调度者空闲且 0 活跃成员超过此时长，发出空转告警
STALL_CHECK_S = 5 * 60  # 未到定时巡检时，按 5 分钟间隔快检调度者空转
STALL_NUDGE_COOLDOWN_S = 2 * 3600  # 同一任务两次催办至少隔这么久；冷却期内再停工直接告警用户，避免催办和应答来回空转
FACTS_FRESH_CAP = 3  # 回答提问时最多现查这么多张任务，其余用上次巡检的快照
REVIEW_WIP_LIMIT = 3  # 同时等待用户拍板或确认上线的任务达到此阈值时，在总览与巡检顶部发出审核过载提醒
MSG_MAP_CAP = 500
PATROL_MSG_CAP = 50
RECENT_CAP = 20
STALE_FOLLOW_DAYS = 14  # 私聊主动关注但长时间无活动的工单自动停止后台轮询，与群话题保持一致
STALE_FOLLOW_S = STALE_FOLLOW_DAYS * 86400
PATROL_PAUSE_COMMANDS = frozenset({"/暂停巡检", "/移出巡检", "/暂停跟踪", "/mute-patrol", "/patrol-pause"})
PATROL_RESUME_COMMANDS = frozenset({"/恢复巡检", "/加入巡检", "/恢复跟踪", "/unmute-patrol", "/patrol-resume"})
PATROL_ALL_WORDS = frozenset({"全部", "所有", "all", "*"})
# 自然语言触发巡检移出/恢复的共享词干，供飞书桥分流与 Jev 快转回退共用，避免各写一套。
PATROL_NATURAL_HINTS = ("巡检", "巡查", "取消跟踪", "停止跟踪", "移出跟踪", "恢复跟踪", "不再跟踪", "别再跟踪", "不要再跟踪", "别跟踪", "不用跟踪")
# 纯查询或切通知粒度的斜杠命令不代表恢复推进，不自动解除暂停巡检。
NON_RESUMING_SLASH_COMMANDS = frozenset({"/status", "/免打扰", "/quiet", "/详尽", "/verbose"})
PATROL_MSG_MARKERS = ("半小时巡检", "已暂停巡检", "移出巡检", "暂停巡检", "恢复巡检")
SUMMARY_CAP = 600  # 转达只放开头一段，全文给链接
# 只认 gitlab-inbox.py deliver() 的两种整条回执；调度者以「已收到」开头的实质答复（#483 note_25889）照常转
RECEIPT = re.compile(r"^(@\S+\s+)?已收到(，已转交目标 issue \S+ 的消息，等待调度者回复。"
                     r"|目标 issue \S+ 的消息。目前没有在线负责人，已转交调度入口，等待接手后回复。)$")
# task-record.py note 附在评论末尾的类别标签；飞书不隐藏 HTML 注释，转发和拼摘要前必须剥掉。
KIND_TAG = re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*")
QUIET_FORWARD_KINDS = frozenset({"todo", "risk", "answer", "delivery-done"})
# 免打扰下无 hwf-kind 标签时的已知非待办噪音（收件箱纯命令确认回执、正常 wrapup 收尾回执、步骤汇总/存档备案/中途阶段播报）。
INBOX_ACK = re.compile(
    r"^(@\S+\s+)?(?:"
    r"开始跑交付流程[^\n]*?。已收到(?:，已转交目标 issue \S+|目标 issue \S+)[^\n]*"
    r"|已切到(?:免打扰|详尽)模式，[^\n]*"
    r"|已清空调度者上下文（新会话\s+`[^`]+`），它会按任务记录接着做。"
    r")$"
)
QUIET_ARCHIVE_NOTE = re.compile(
    r"^(?:#+\s*|\*\*)?(?:"
    r"步骤\s*\d+[a-zA-Z]?\s*完成(?:[:：\s*]|$)"
    r"|待定清单(?:\s|$)"
    r"|\d{4}-\d{2}-\d{2}\s*·\s*来自\s*#\d+"
    r"|(?:已评审(?:验收|测试)?用例|测试用例（已评审）|\d+\s*最终技术方案[^\n]*（已确认）)"
    r"|(?:根\s*issue\s*)?汇总分支(?:基线|创建|记录)"
    r"|本轮[^\n]{1,40}通过，整项需求尚未完成"
    r"|(?:代码|方案|用例)评审通过(?:\s|$|[：:，。*])"
    r"|(?:国内|国际|海外|测试环境)?冒烟(?:首轮|第\s*[0-9一二三四五六七八九十]+\s*轮)"
    r")"
)
USER_ACTION_HINT = re.compile(r"需要你决定|等你确认|待你确认|请确认|请回复|请授权|请合并|请测试|请处理|选一个")
STATE_VERBOSE_RE = re.compile(r"^- 通知模式：详尽", re.M)
STATE_TOP_OPEN_RE = re.compile(r"<!--\s*hwf:top\b[^>]*-->")
STATE_TOP_CLOSE = "<!-- /hwf:top -->"
NO_USER_TODO_RE = re.compile(r"^(?:无|暂无|none|n/a|-)(?:[。.;；\s]|（[^）]*）|\([^)]*\))*$", re.I)
WAITING_STAGE_RE = re.compile(r"待上线|等待?(?:用户|发起人)|等你处理|待用户|对话模式|只读分析|已交付|已关闭|已取消|收尾完成")
FOLDED = re.compile(r"<details>.*?</details>", re.S)
BARE_ISSUE = re.compile(r"(?<![\[\w/&])#(\d+)(?!\d)")  # 已在链接里的「[#12]」、网址里的不算
WAITING_LABEL = "状态:等你处理"
SHIP_LABEL = "状态:待上线"
SHIP_ASK_GRACE_S = 15 * 60  # 调度者常先发「请授权合并」再改标签，往前放宽这么久都算
LABEL_EVENT_PAGES = 5
NOTES_PER_ISSUE = 3
NOTE_CAP = 400
STATUS_TEXT = {"working": "正在干活", "idle": "空闲", "done": "空闲", "blocked": "卡在确认界面", "unknown": "状态不明"}
ROLE_TEXT = {"arch": "架构师", "arch-lite": "方案作者", "precheck": "取证", "code-review": "代码评审", "test-writer": "写用例",
             "test": "测试", "test-desktop": "桌面测试", "test-herdr": "测试", "dev": "开发", "dev-fe": "前端开发", "dev-be": "后端开发"}
DEFAULT_MODEL = {"tool": "omp", "model": "jc-gpt/gpt-6-luna", "thinking": "medium", "timeout_s": 120}

INTRO = (
    "以后我也是你的秘书，所有在跑的需求都在这个窗口跟进：\n"
    "1. 需要你拍板、答复你的问题和整项交卷的消息，我马上转到这里（默认免打扰，步骤汇总与过程存档留 GitLab；发 /详尽 则每条都转）\n"
    "2. 白天每半小时看一遍总览：等你处理的事排最前，其余只报有变化或卡住的（23:00-次日 09:00 停止巡检播报）；调度者停工我先直接催它一次，催不动再告诉你；已暂停的需求可发「/暂停巡检 #编号」或直接说「把 #编号 移出巡检」，发「/恢复巡检」恢复\n"
    "3. 对某条转达点「回复」，我把你的话转给那个需求；也可以发「#编号 内容」\n"
    "4. 问某个需求的进度、在干什么、卡在哪（如「481 现在什么情况」），我按查到的现状直接答；要调度者才能回答的（为什么、怎么取舍）和各种指令，我原话转给它，回复会转到这里\n"
    "5. 发「进度」看总览，发「帮助」看用法，其他话直接问我"
)


def strip_kind_tag(text: str) -> tuple[str, Optional[str]]:
    """剥离评论里的 hwf-kind HTML 注释标记，避免飞书原样渲染出原始注释标签。"""
    match = KIND_TAG.search(text)
    return KIND_TAG.sub("", text).strip(), (match.group(1) if match else None)


def _load(name: str, file: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


_FS: Any = None
_AL = _load("active_locks", "active_locks.py")
_GP = _load("gitlab_projects", "gitlab_projects.py")
_INTENT = _load("hwf_task_intent", "task_intent.py")
_JC = _load("jev_client", "jev_client.py")
_JG = _load("jev_gates", "jev_gates.py")
_PB = _load("poll_backoff", "poll_backoff.py")
_RC = _load("role_config", "role_config.py")

JEV_RELAY_PROB_MIN = 0.76
JEV_AUTH_NOW_MIN = 0.85
JEV_QUIET_FORWARD_MIN = 0.50
RECENT_QUESTION_WINDOW_S = 2 * 3600  # 最近 2 小时内向用户提问/发待办的在途单在路由时优先权重更高


def _ts(value: Any) -> float:
    """GitLab 时间（2026-11-12T10:00:00.000+08:00 / …Z）转成秒；认不出就当 0。"""
    return _GP.gitlab_timestamp(value)


def canon(url: str) -> str:
    """GitLab 同一张 issue 有 issues、work_items 两种链接，统一成 issues 才不会当成两个需求。"""
    return _GP.canon_issue_url(url)


def find_scheduler() -> Any:
    global _FS
    if _FS is None:
        _FS = _load("find_scheduler", "find-scheduler.py")
    return _FS


class Secretary:
    def __init__(self, bridge: Any, home: Path = HWF_HOME):
        self.bridge, self.home = bridge, home
        self.state: dict[str, Any] = bridge.state.setdefault("secretary", {})
        self.state.setdefault("issues", {})   # issue URL → {project, iid, repo, title, last_note, last_agent_at}
        self.state.setdefault("followed", {})  # 私聊建单/关联直接关注的 issue：canon URL → {project, iid, title, last_active_at}
        self.state.setdefault("msgs", {})     # 私聊里的消息 id → issue URL（引用回复直达该任务）
        self.state.setdefault("held", {})     # issue URL → 飞书没发出去、下一轮重发的 Agent 发言
        self.state.setdefault("recent", [])   # 最近转达的摘要，回答提问时当材料
        self.state.setdefault("announced", {})  # 已推送到飞书的新登记提醒：canon URL → event_key
        self.state.setdefault("patrol_paused", {})  # canon URL → {project, iid, title, paused_at}（移出定时巡检与空转告警）
        self.state.setdefault("patrol_msgs", {})  # 巡检/暂停列表消息 id → [canon URL, ...]（供直接引用回复批量操作）
        self._last_overview_urls: list[str] = []
        self._last_overview_entries: list[dict[str, Any]] = []
        self.merge_link_forms()
        self._explicit_cfg: dict[str, Any] = dict(bridge.cfg.get("secretary") or {})
        self.cfg = self.effective_model_cfg()
        bridge_cfg = getattr(bridge, "cfg", None) or {}
        self.jev = getattr(bridge, "jev", None) or _JC.JevClient(
            bridge_cfg.get("typesafe") if "typesafe" in bridge_cfg else None
        )
        self.intent_error: str | None = None

    def effective_model_cfg(self) -> dict[str, Any]:
        """每次调用前热读 roles.yaml 的 services.secretary，本地显式覆盖优先，修改后免重启生效。"""
        cfg = _RC.resolve_service_role(
            "secretary",
            overrides=self._explicit_cfg,
            defaults=DEFAULT_MODEL,
            hwf_home=self.home,
        )
        self.cfg = cfg
        return cfg

    def _log(self, message: str) -> None:
        log_fn = getattr(self.bridge, "log", None)
        if callable(log_fn):
            log_fn(message)

    def ref(self, project: str, iid: int) -> str:
        return _GP.format_issue_ref(project, iid, getattr(self.bridge, "project", ""))

    def display_ref(self, issue: Mapping[str, Any]) -> str:
        """子单统一格式化为「父#X → 子#Y」（跨项目时带项目前缀），普通单沿用 ref()。"""
        project = str(issue.get("project") or "")
        iid = int(issue["iid"])
        parent_iid = issue.get("parent_iid")
        if parent_iid:
            default_proj = getattr(self.bridge, "project", "")
            prefix = f"{project} " if project and default_proj and project != default_proj else ""
            return f"{prefix}父#{parent_iid} → 子#{iid}"
        return self.ref(project, iid)

    def _project_allowed(self, project: str) -> bool:
        if not project:
            return False
        checker = getattr(self.bridge, "is_project_allowed", None)
        if callable(checker):
            return bool(checker(project))
        return project == getattr(self.bridge, "project", "")

    def merge_link_forms(self) -> None:
        """旧状态里同一需求可能按两种链接各记了一份：合成一份，攒着的发言按评论 id 去重。"""
        issues, held, msgs = self.state["issues"], self.state["held"], self.state["msgs"]
        for url in [u for u in issues if canon(u) != u]:
            old, new = issues.pop(url), issues.get(canon(url))
            if new is None or old.get("last_note", 0) > new.get("last_note", 0):
                issues[canon(url)] = old
        for url in [u for u in held if canon(u) != u]:
            merged = held.get(canon(url), []) + held.pop(url)
            seen: set[Any] = set()
            held[canon(url)] = [e for e in sorted(merged, key=lambda e: e["id"]) if not (e["id"] in seen or seen.add(e["id"]))]
        for mid, url in list(msgs.items()):
            msgs[mid] = canon(url)
        followed = self.state.setdefault("followed", {})
        for url in [u for u in followed if canon(u) != u]:
            old = followed.pop(url)
            followed.setdefault(canon(url), old)
        paused = self.state.setdefault("patrol_paused", {})
        for url in [u for u in paused if canon(u) != u]:
            old = paused.pop(url)
            paused.setdefault(canon(url), old)
        patrol_msgs = self.state.setdefault("patrol_msgs", {})
        for mid, urls in list(patrol_msgs.items()):
            if isinstance(urls, list):
                patrol_msgs[mid] = list(dict.fromkeys(canon(str(u)) for u in urls if u))

    # ---------- 私聊窗口 ----------
    @property
    def chat(self) -> str:
        return str(self.state.get("chat_id") or "")

    def learn(self, chat: str) -> None:
        """白名单用户在私聊里说话时调用：记下（或换成）这个私聊窗口；第一次记下时发一段说明。"""
        if not chat or chat == self.chat:
            return
        first = not self.chat
        self.state.update(chat_id=chat, last_patrol=self.bridge.now(), last_digest="")
        if first:
            self.say(INTRO, f"sec-intro-{chat}")

    def target(self, msg: Mapping[str, Any]) -> Optional[str]:
        """对某条转达点了「回复」（引用回复或在它下面开的话题）就返回那个需求的 issue URL。"""
        msgs = self.state["msgs"]
        for key in (msg.get("reply_to"), msg.get("root_id")):
            if key and key in msgs:
                return canon(msgs[key])
        return None

    def is_relay(self, msg: Mapping[str, Any]) -> bool:
        return msg.get("chat_id") == self.chat and self.target(msg) is not None

    def say(self, markdown: str, key: str) -> str:
        data = self.bridge.lark(["im", "+messages-send", "--chat-id", self.chat, "--markdown", "-",
                                 "--idempotency-key", key[:50]], stdin=markdown)
        return str((data.get("data") or {}).get("message_id") or "")

    # ---------- 看哪些 issue ----------
    def known_tasks(self) -> dict[str, dict[str, Any]]:
        """返回允许访问的未归档项目下的全部已登记任务（跨项目按规范化 URL 去重）。"""
        tasks: dict[str, dict[str, Any]] = {}
        for url, issue in {**self.watched(), **self.state["issues"]}.items():
            project = str(issue.get("project") or "")
            iid = issue.get("iid")
            if not project or not isinstance(iid, int) or not self._project_allowed(project):
                continue
            canonical = canon(url)
            if canonical == canon(self.bridge.issue_url(project, iid)):
                tasks[canonical] = issue
        return tasks

    def single_task_url(self, text: str) -> Optional[str]:
        """解析单一可访问且未归档项目的 issue 链接；引用作者和任务存在性由调用方另行验证。"""
        task_links = set(_GP.find_issue_urls(text))
        if len(task_links) != 1:
            return None
        url = next(iter(task_links))
        try:
            project, iid = _GP.parse_issue_url(self.bridge.host, url)
        except ValueError:
            return None
        if not self._project_allowed(project):
            return None
        # 回答里还提到另一任务（即使没有链接）也不能偷偷选第一张。
        if any(m.group(1) != str(iid) for m in BARE_ISSUE.finditer(text)):
            return None
        return url

    def remember_message(self, message_id: Optional[str], url: str) -> None:
        """登记私聊消息 ID 到目标任务的映射，供后续引用回复直接路由。"""
        if not message_id or not url:
            return
        msgs = self.state["msgs"]
        msgs[message_id] = canon(url)
        for old in list(msgs)[:-MSG_MAP_CAP]:
            del msgs[old]

    def remember_reply(self, message_id: Optional[str], text: str) -> None:
        url = self.single_task_url(text)
        if not message_id or not url or url not in self.known_tasks():
            return
        self.remember_message(message_id, url)

    def repos(self) -> dict[str, str]:
        local = self.home / "gitlab-inbox.local.json"
        try:
            return dict((json.loads(local.read_text()) or {}).get("projects") or {})
        except (OSError, ValueError):
            return {}

    def _inbox_state(self) -> dict[str, Any]:
        try:
            return json.loads((self.home / "state" / "gitlab-inbox.json").read_text())
        except (OSError, ValueError):
            return {}

    def watched(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        repos = self.repos()
        inbox = self._inbox_state()
        origins = inbox.get("origins") or {}
        for url, o in origins.items():
            entry: dict[str, Any] = {
                "project": o["project"], "iid": int(o["iid"]), "repo": o.get("repo") or repos.get(o["project"], ""),
                "notify": o.get("notify", ""), "initiator": o.get("initiator", ""), "standby": False,
            }
            if o.get("parent_iid"):
                entry["is_subtask"] = True
                entry["parent_iid"] = int(o["parent_iid"])
                entry["parent_url"] = str(o.get("parent_url") or "")
                entry["release_mode"] = str(o.get("release_mode") or "")
            found[canon(url)] = entry
        watched_issues = inbox.get("watched_issues") or {}
        followed_urls = {canon(u) for u in (inbox.get("followed") or {})}
        for url, item in watched_issues.items():
            if not isinstance(item, Mapping):
                continue
            cu = canon(url)
            if cu in found:
                continue
            project = str(item.get("project") or "")
            iid = item.get("iid")
            if not project or not isinstance(iid, int):
                continue
            found[cu] = {
                "project": project, "iid": iid, "repo": repos.get(project, ""),
                "title": str(item.get("title") or ""),
                "standby": (item.get("status") == "standby" and cu not in followed_urls
                            and not self.state["issues"].get(cu, {}).get("relayed_from_feishu")),
                "watch_kind": str(item.get("kind") or ""),
                "watch_actor": str(item.get("actor") or ""),
            }
        for url, item in self.state.get("followed", {}).items():
            if not isinstance(item, Mapping):
                continue
            cu = canon(url)
            if cu in found:
                continue
            project = str(item.get("project") or "")
            iid = item.get("iid")
            if not project or not isinstance(iid, int):
                continue
            found[cu] = {
                "project": project, "iid": iid, "repo": repos.get(project, ""),
                "title": str(item.get("title") or ""),
                "standby": False,
            }
        for t in self.bridge.state.get("threads", {}).values():
            if t.get("closed"):
                continue
            url = canon(self.bridge.issue_url(t["project"], t["iid"]))
            found.setdefault(url, {"project": t["project"], "iid": int(t["iid"]), "repo": repos.get(t["project"], "")})
        return found

    def announce_watched_issues(self, snapshot: Any = None) -> None:
        """向私聊推送收件箱新登记的跨项目事项：指派/提及本人先提醒等你发话，指派/提及机器人同步告知已自动启动只读分析。"""
        if not self.chat:
            return
        watched_issues = self._inbox_state().get("watched_issues") or {}
        announced: dict[str, str] = self.state.setdefault("announced", {})
        for raw_url, item in watched_issues.items():
            if not isinstance(item, Mapping):
                continue
            url = canon(raw_url)
            event_key = str(item.get("event_key") or "")
            if not event_key or announced.get(url) == event_key:
                continue
            project = str(item.get("project") or "")
            iid = item.get("iid")
            if not project or not isinstance(iid, int):
                continue
            if snapshot is not None and ((project, iid) not in snapshot.floors or project in snapshot.project_errors):
                continue  # 本轮没有查到这条登记的结果，留待下轮确认。
            if self.is_patrol_paused(url):
                # 已手动移出巡检的任务不因新事件键反复弹 standby 提醒，避免打扰。
                announced[url] = event_key
                for old in list(announced)[:-300]:
                    del announced[old]
                continue
            ref = self.ref(project, iid)
            pid = quote(project, safe="")
            try:
                info = (self.bridge.api(f"projects/{pid}/issues/{iid}") if snapshot is None
                        else snapshot.issues.get((project, iid)))
            except Exception as err:
                if _GP.is_gitlab_not_found_error(err):
                    announced[url] = event_key
                    for old in list(announced)[:-300]:
                        del announced[old]
                    self.state["patrol_paused"].pop(url, None)
                    self._log(f"secretary skipped missing watched issue (404): {url}")
                    continue
                if _PB.is_transient_network_error(err):
                    raise
                self._log(f"secretary announce check failed for {url}: {err}")
                continue
            if info is None or info.get("state") == "closed":
                announced[url] = event_key
                for old in list(announced)[:-300]:
                    del announced[old]
                self.state["patrol_paused"].pop(url, None)
                continue
            title = str(item.get("title") or "")
            actor = str(item.get("actor") or "")
            kind = str(item.get("kind") or "")
            link = str(item.get("note_url") or url)
            excerpt = str(item.get("excerpt") or "").strip()
            excerpt_line = f"\n> {excerpt[:160]}" if excerpt else ""
            if kind in ("assigned_user", "mentioned_user"):
                reason = f"@{actor} 指派给了你" if kind == "assigned_user" else f"@{actor} 提及了你"
                text = (
                    f"📌 **新登记待你处理：[{ref}]({link}) {title}**\n"
                    f"来源：{reason}{excerpt_line}\n"
                    "暂未拉起 Agent。直接回复本条消息即可让我先做只读分析，或回复 `/go` 开始改代码。"
                )
            else:
                reason = f"@{actor} 指派给了机器人" if kind == "assigned_agent" else f"@{actor} 提及了机器人"
                text = (
                    f"🤖 **已自动接手只读分析：[{ref}]({link}) {title}**\n"
                    f"来源：{reason}{excerpt_line}\n"
                    "已自动拉起只读分析（改代码仍等你发 `/go`）；回复本条消息可直接跟进。"
                )
            mid = self.say(text, f"sec-watch-{hashlib.sha256(f'{url}:{event_key}'.encode()).hexdigest()[:16]}")
            announced[url] = event_key
            for old in list(announced)[:-300]:
                del announced[old]
            if mid:
                msgs = self.state["msgs"]
                msgs[mid] = url
                for old in list(msgs)[:-MSG_MAP_CAP]:
                    del msgs[old]

    # ---------- 转达 ----------
    @staticmethod
    def standby_note_since(known: Mapping[str, Any]) -> float | None:
        if "last_note" in known:
            return None
        # 旧版只记了首次看到的时间，也能用它补收待命期间的新评论。
        since = known.get("standby_since") or (known.get("last_agent_at") if known.get("standby") else None)
        return float(since) if since else None

    def poll(self, forward: bool = True, *, snapshot: Any = None, watched: Any = None) -> None:
        """转发新评论；从跟踪名单消失时，补发关单前的最后几条。"""
        if not self.chat:
            return
        if watched is None:
            watched = self.watched()
        if snapshot is None:
            snapshot = self.bridge.gitlab_poll_snapshot(watched)
        self.announce_watched_issues(snapshot)
        issues, held = self.state["issues"], self.state["held"]
        followed = self.state["followed"]
        posted_notes = set(self.bridge.state.get("posted_notes") or [])
        first_err: Optional[Exception] = None
        for url, item in (issues | watched).items():
            known = issues.get(url)
            ref = (item["project"], item["iid"])
            if ref[0] in snapshot.project_errors:
                continue
            issue = snapshot.issues.get(ref)
            try:
                if issue is not None:
                    if known is None and issue.get("state") == "closed":
                        self._drop_issue(url)
                        continue
                    stamp = _GP.issue_stamp(issue)
                    metadata = {**item, "title": issue.get("title") or item.get("title", ""),
                                "state": issue.get("state", "opened"), "labels": list(issue.get("labels") or [])}
                    if known is None:
                        known = issues[url] = {"last_agent_at": self.bridge.now()}
                        if url in followed:
                            known["private_thread"] = True
                        known["waiting_user"] = WAITING_LABEL in metadata["labels"]
                    since = self.standby_note_since(known)
                    if "last_note" not in known and (since is not None or item.get("standby")):
                        known["standby_since"] = since if since is not None else int(self.bridge.now())
                    known.update(metadata)
                    notes = []
                    if not self.is_patrol_paused(url) and not item.get("standby"):
                        if known.get("note_stamp") != stamp or "last_note" not in known:
                            notes = snapshot.notes_for(ref)
                            if "last_note" not in known:
                                if since is not None:
                                    # 转正后只补发待命登记以来的评论，跳过旧历史。
                                    latest = max((n["id"] for n in notes), default=0)
                                    notes = [n for n in notes if _ts(n.get("created_at")) >= since]
                                    known["last_note"] = 0 if notes else latest
                                else:
                                    posted = [n["id"] for n in notes if n["id"] in posted_notes]
                                    known["last_note"] = max(posted or [n["id"] for n in notes], default=0)
                                known.pop("standby_since", None)
                        prev_note = known["last_note"]
                        pending = held.get(url, []) + self.fresh_entries(url, known, notes, forward)
                        known["note_stamp"] = stamp
                        self.flush(url, known, pending)
                        if url in followed and known["last_note"] > prev_note:
                            followed[url]["last_active_at"] = int(self.bridge.now())
                    elif held.get(url):
                        self.flush(url, known, held[url])
                else:
                    self._drop_issue(url)
                    continue
            except Exception as err:
                if _GP.is_gitlab_not_found_error(err):
                    self._drop_issue(url)
                    continue
                if _PB.is_transient_network_error(err):
                    raise
                self._log(f"secretary poll failed for {url}: {err}")
                if first_err is None:
                    first_err = err
                continue
            if issue.get("state") == "closed" or url not in watched:
                self._drop_issue(url)
            elif url in followed:
                entry = followed[url]
                last_active = max(float(entry.get("last_active_at") or 0), _ts(issue.get("updated_at") or ""))
                now = self.bridge.now()
                entry["last_active_at"] = int(last_active or now)
                if last_active and now - last_active >= STALE_FOLLOW_S:
                    followed.pop(url, None)
                    self._log(f"secretary archived stale followed issue {url} after {STALE_FOLLOW_DAYS}d inactivity")
                    if url not in self.watched():
                        self._drop_issue(url)
        if first_err is not None:
            raise first_err

    def _drop_issue(self, url: str) -> None:
        cu = canon(url)
        for bucket in ("issues", "followed", "held", "patrol_paused"):
            self.state[bucket].pop(cu, None)
            if cu != url:
                self.state[bucket].pop(url, None)

    def forward_private_notes(
        self, thread: dict[str, Any], notes: list[dict[str, Any]], info: Mapping[str, Any],
        watched: Optional[Mapping[str, Any]],
    ) -> None:
        """私聊话题与秘书共用同一进度、待发队列和消息 ID。"""
        url = canon(self.bridge.issue_url(thread["project"], thread["iid"]))
        known = self.track(url, {**info, "project": thread["project"], "iid": thread["iid"]},
                           last_note=thread.get("last_note", 0))
        if watched:
            known.update(watched)
        known["private_thread"] = True
        pending = self.state["held"].get(url, []) + self.fresh_entries(url, known, notes, True)
        self.flush(url, known, pending)
        thread["last_note"] = max([thread.get("last_note", 0)] + [n["id"] for n in notes])

    def flush(self, url: str, issue: Mapping[str, Any], pending: list[dict[str, Any]]) -> None:
        """逐条发出；飞书发送失败时，没发出去的留在 held 里下一轮重发（水位已推进，丢了就再也找不回来）。"""
        held = self.state["held"]
        for i, entry in enumerate(pending):
            try:
                self.forward(url, issue, entry)
            except Exception:
                held[url] = pending[i:]
                raise
        held.pop(url, None)

    def track(self, url: str, issue: Mapping[str, Any], last_note: int | None = None) -> dict[str, Any]:
        """登记要跟进的任务；已有记录保留水位，不能被整张 GitLab issue 覆盖。"""
        canon_url = canon(url)
        known = self.state["issues"].get(canon_url)
        if known is None:
            known = {"project": issue["project"], "iid": int(issue["iid"]), "title": issue.get("title", ""),
                     "last_agent_at": self.bridge.now()}
            if last_note is not None:
                known["last_note"] = last_note
            self.state["issues"][canon_url] = known
        elif last_note is not None and "last_note" not in known:
            known["last_note"] = last_note
        return known

    def follow(
        self,
        url: str,
        issue: Mapping[str, Any],
        *,
        last_note: int | None = None,
        origin_mid: str = "",
    ) -> dict[str, Any]:
        """私聊建单或关联后直接纳入秘书跟进，不再创建飞书话题；保留非 Agent 评论转发能力。"""
        canon_url = canon(url)
        project = str(issue["project"])
        iid = int(issue["iid"])
        title = str(issue.get("title") or "")
        if issue.get("state") == "closed":
            return {"project": project, "iid": iid, "title": title, "closed": True}
        followed = self.state["followed"]
        entry = dict(followed.get(canon_url) or {})
        entry.update(project=project, iid=iid, last_active_at=int(self.bridge.now()))
        if title:
            entry["title"] = title
        if origin_mid:
            entry["origin_mid"] = origin_mid
        followed[canon_url] = entry
        known = self.track(canon_url, {"project": project, "iid": iid, "title": title}, last_note=last_note)
        if title and not known.get("title"):
            known["title"] = title
        # 与此前私聊话题一致：在秘书单出口中同时转发同事在 GitLab 的评论（用户经桥发出的已由 posted_notes 去重）。
        known["private_thread"] = True
        return known

    def is_verbose(self, issue: Mapping[str, Any]) -> bool:
        """优先看收件箱登记的 notify；未显式写 quiet 时兜底读本机 STATE.md，兼容用户在终端里直接切详尽模式。"""
        notify = str(issue.get("notify") or "").strip().lower()
        if notify == "verbose":
            return True
        if notify == "quiet":
            return False
        repo, project, iid = issue.get("repo") or "", issue.get("project") or "", issue.get("iid")
        if repo and project and iid:
            state_file = Path(str(repo)) / ".hwf" / "tmp" / f"{str(project).replace('/', '-')}-{iid}" / "STATE.md"
            try:
                return bool(STATE_VERBOSE_RE.search(state_file.read_text(encoding="utf-8")))
            except OSError:
                return False
        return False

    def fresh_entries(self, url: str, known: dict[str, Any], notes: list[dict[str, Any]], forward: bool) -> list[dict[str, Any]]:
        """水位之后要转的发言，同时推进水位；免打扰被拦下的过程评论仍刷新活跃时间，避免误报静默超时。"""
        if "last_note" not in known:
            # 只登记了身份、还没有水位：按第一次看到处理，不回放旧评论。
            known["last_note"] = max([n["id"] for n in notes] or [0])
            return []
        fresh = []
        verbose = self.is_verbose(known)
        for n in sorted((n for n in notes if n["id"] > known["last_note"]), key=lambda n: n["id"]):
            clean_body, kind = strip_kind_tag(n.get("body") or "")
            if not n.get("system") and (n.get("author") or {}).get("username") == self.bridge.agent and not RECEIPT.match(clean_body):
                now_ts = self.bridge.now()
                known["last_agent_at"] = now_ts
                summary_text = FOLDED.sub("", clean_body).strip()
                if (
                    kind in ("todo", "risk")
                    or USER_ACTION_HINT.search(summary_text)
                    or "?" in summary_text
                    or "？" in summary_text
                ):
                    known["last_question_at"] = now_ts
                    known["last_question"] = self.brief(summary_text)
            if forward and self.should_forward(
                n, include_users=known.get("private_thread", False), verbose=verbose, issue=known
            ):
                fresh.append(n)
            known["last_note"] = n["id"]
        return [self.held_entry(url, known, n) for n in fresh]

    def held_entry(self, url: str, issue: Mapping[str, Any], n: Mapping[str, Any]) -> dict[str, Any]:
        clean_body, _ = strip_kind_tag(n.get("body") or "")
        body = FOLDED.sub("", clean_body).strip()
        ref = self.display_ref(issue)
        self.state["recent"] = (self.state["recent"] + [f"{ref} {issue.get('title', '')}：{body[:200]}"])[-RECENT_CAP:]
        return {"id": n["id"], "body": body}

    def should_forward(
        self,
        n: Mapping[str, Any],
        include_users: bool = False,
        verbose: bool = False,
        issue: Mapping[str, Any] | None = None,
    ) -> bool:
        if n.get("system") or n["id"] in self.bridge.state.get("posted_notes", []):
            return False
        author = (n.get("author") or {}).get("username")
        if author != self.bridge.agent:
            return include_users
        body, kind = strip_kind_tag(n.get("body") or "")
        if RECEIPT.match(body):
            return False
        if verbose:
            return True
        # 一起上线模式（shared）的子单默认只留在 GitLab 归档不刷飞书，仅在真正需要人介入的 todo/risk 阻塞时透传
        if issue and issue.get("parent_iid") and str(issue.get("release_mode") or "") == "shared":
            return kind in ("todo", "risk")
        if kind is not None:
            return kind in QUIET_FORWARD_KINDS
        if INBOX_ACK.match(body):
            return False
        if body.startswith("**收尾回执**") and "**残留**" not in body:
            return False
        if body.startswith("**收尾回执**"):
            return True
        summary = FOLDED.sub("", body).strip()
        if QUIET_ARCHIVE_NOTE.match(summary) and not USER_ACTION_HINT.search(summary):
            return False
        if USER_ACTION_HINT.search(summary):
            return True
        mention = self.mention_re()
        if mention and mention.search(summary):
            return True
        return self._jev_needs_user_attention(summary)

    def _jev_needs_user_attention(self, summary: str) -> bool:
        """无 hwf-kind 标签且未命中固定归档模板的 Agent 评论，用 Jev 区分待办/实质答复与内部进度噪音；不可用时默认放行。"""
        if not summary or self.jev is None:
            return True
        try:
            res = self.jev.decide(
                state={"agent_comment": summary[:4000]},
                questions={
                    "attention": _JC.Noul(
                        instructions=(
                            "In quiet notification mode, should `agent_comment` be pushed immediately to the user's "
                            "private chat instead of staying silently archived in GitLab?"
                        ),
                        criteria={
                            "true": (
                                "Requires a user decision, confirmation, authorization, credential/action, reports a "
                                "blocker/risk/residual issue, answers a question the user asked, or announces final "
                                "delivery/readiness to ship."
                            ),
                            "false": (
                                "Routine internal progress update, intermediate step completion, test/review pass "
                                "note while overall work continues, or archival artifact link requiring no user action."
                            ),
                        },
                    )
                },
            )
            prob = res.noul("attention")
            cutoff = _JG.threshold_of("secretary_quiet_attention_min", JEV_QUIET_FORWARD_MIN, self.home)
            forward = prob >= cutoff
            _JG.record_gate_event(
                "gate2_quiet_filter",
                "forward" if forward else "archive",
                rules_evaluated=["attention"],
                rules_triggered={"attention": prob} if forward else None,
                near_misses={"attention": prob} if (cutoff - 0.12) <= prob < cutoff else None,
            )
            return forward
        except _JC.JevUnavailableError:
            return True

    def forward(self, url: str, issue: Mapping[str, Any], entry: Mapping[str, Any]) -> None:
        link = f"{url}#note_{entry['id']}"
        body = entry["body"]
        if len(body) > SUMMARY_CAP:
            body = body[:SUMMARY_CAP].rstrip() + "…"
        ref = self.display_ref(issue)
        head = f"**[{ref}]({link}) {issue.get('title', '')}**"
        proj_tag = hashlib.sha256(str(issue.get("project") or "").encode()).hexdigest()[:6]
        key = f"sec-{issue['iid']}-{entry['id']}" if issue.get("project") == getattr(self.bridge, "project", "") else f"sec-{proj_tag}-{issue['iid']}-{entry['id']}"
        mid = self.say(f"{head}\n{body}", key)
        if mid:
            self.remember_message(mid, url)

    # ---------- 巡检暂停与恢复 ----------
    def is_patrol_paused(self, url: str) -> bool:
        return canon(url) in self.state.get("patrol_paused", {})

    @staticmethod
    def should_auto_resume_text(text: str) -> bool:
        """用户向已暂停任务发出实质指令时自动恢复巡检；纯查询状态或切通知粒度不解除暂停。"""
        stripped = (text or "").strip()
        if not stripped:
            return False
        first = stripped.split(None, 1)[0].lower()
        return first not in NON_RESUMING_SLASH_COMMANDS

    def pause_patrol(
        self,
        url: str,
        *,
        project: str = "",
        iid: Optional[int] = None,
        title: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """把指定任务移出半小时巡检与空转快检，不向 GitLab 发评论，不唤醒空闲/已退出调度者。"""
        cu = canon(url)
        known = self.state["issues"].get(cu) or self.watched().get(cu) or {}
        if not project or iid is None:
            if known.get("project") and isinstance(known.get("iid"), int):
                project = project or str(known["project"])
                iid = iid if iid is not None else int(known["iid"])
            elif hasattr(self.bridge, "host"):
                parsed_proj, parsed_iid = _GP.parse_issue_url(self.bridge.host, cu)
                project = project or parsed_proj
                iid = iid if iid is not None else parsed_iid
        if not project or iid is None:
            raise ValueError(f"cannot determine project/iid for patrol pause: {url}")
        resolved_title = title or str(known.get("title") or "")
        paused = self.state.setdefault("patrol_paused", {})
        existing = paused.get(cu)
        if existing is not None:
            if resolved_title and not existing.get("title"):
                existing["title"] = resolved_title
            return False, existing
        now_ts = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        entry = {"project": project, "iid": int(iid), "title": resolved_title, "paused_at": now_ts}
        paused[cu] = entry
        if cu in self.state["issues"]:
            self.state["issues"][cu].pop("stall_alerted_activity", None)
        self._log(f"secretary paused patrol for {project}#{iid}")
        return True, entry

    def resume_patrol(self, url: str) -> tuple[bool, Optional[dict[str, Any]]]:
        """将已暂停巡检的任务恢复纳入巡检，并刷新活跃基线避免刚恢复就立刻触发静默或空转误报。"""
        cu = canon(url)
        entry = self.state.setdefault("patrol_paused", {}).pop(cu, None)
        if entry is None:
            return False, None
        now_ts = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        if cu in self.state["issues"]:
            issue = self.state["issues"][cu]
            issue["last_active_at"] = now_ts
            issue["patrol_resumed_at"] = now_ts
            issue.pop("stall_alerted_activity", None)
        self._log(f"secretary resumed patrol for {entry.get('project', '')}#{entry.get('iid', '')}")
        return True, entry

    def auto_resume_patrol(self, url: str, text: str = "") -> bool:
        if text and not self.should_auto_resume_text(text):
            return False
        resumed, _ = self.resume_patrol(url)
        return resumed

    def patrol_paused_items(self) -> list[tuple[str, dict[str, Any]]]:
        items: list[tuple[str, dict[str, Any]]] = []
        for url, info in self.state.get("patrol_paused", {}).items():
            if not isinstance(info, Mapping):
                continue
            project = str(info.get("project") or "")
            iid = info.get("iid")
            if not project or not isinstance(iid, int) or not self._project_allowed(project):
                continue
            items.append((canon(url), dict(info)))
        items.sort(key=lambda kv: (kv[1].get("project", ""), int(kv[1]["iid"])))
        return items

    def format_paused_list(self) -> str:
        items = self.patrol_paused_items()
        if not items:
            return "当前没有已暂停巡检的任务。"
        lines = ["当前已暂停巡检的任务："]
        for url, info in items:
            ref = self.ref(str(info["project"]), int(info["iid"]))
            title = f" {info['title']}" if info.get("title") else ""
            lines.append(f"- [{ref}]({url}){title}")
        return "\n".join(lines)

    def paused_summary_lines(self, *, candidates: list[dict] | None = None) -> list[str]:
        """按调用方可见候选范围汇总已暂停巡检的任务，避免群聊泄露私聊登记。"""
        paused_map = {canon(u): info for u, info in self.patrol_paused_items()}
        if not paused_map:
            return []
        if candidates is not None:
            allowed_keys = {
                (str(item.get("project") or getattr(self.bridge, "project", "") or ""), item.get("iid"))
                for item in candidates
                if type(item.get("iid")) is int and item["iid"] > 0
            }
            entries = [
                (url, info)
                for url, info in paused_map.items()
                if (str(info.get("project") or ""), int(info["iid"])) in allowed_keys
            ]
        else:
            entries = list(paused_map.items())
        entries.sort(key=lambda kv: (kv[1].get("project", ""), int(kv[1]["iid"])))
        out = []
        for url, info in entries:
            ref = self.ref(str(info["project"]), int(info["iid"]))
            title = f" {info['title']}" if info.get("title") else ""
            out.append(f"- {ref}{title}（已暂停巡检）")
        return out

    def remember_patrol_msg(self, message_id: Optional[str], urls: list[str]) -> None:
        if not message_id:
            return
        cleaned = list(dict.fromkeys(canon(u) for u in urls if u))
        if not cleaned:
            return
        patrol_msgs = self.state.setdefault("patrol_msgs", {})
        patrol_msgs[message_id] = cleaned
        for old in list(patrol_msgs)[:-PATROL_MSG_CAP]:
            del patrol_msgs[old]

    def patrol_targets(self, msg: Mapping[str, Any]) -> list[str]:
        """解析回复某条巡检消息或暂停列表消息所对应的已核实任务 URL 列表。"""
        patrol_msgs = self.state.get("patrol_msgs", {})
        raw_urls: list[str] = []
        for key in (msg.get("reply_to"), msg.get("root_id")):
            if key and key in patrol_msgs:
                raw_urls = list(patrol_msgs[key])
                break
        if not raw_urls and isinstance(msg.get("patrol_target_urls"), list):
            raw_urls = list(msg["patrol_target_urls"])
        if not raw_urls or not hasattr(self.bridge, "host"):
            return []
        verified: list[str] = []
        for raw in raw_urls:
            cu = canon(str(raw))
            try:
                proj, _ = _GP.parse_issue_url(self.bridge.host, cu)
            except ValueError:
                continue
            if self._project_allowed(proj) and cu not in verified:
                verified.append(cu)
        return verified

    def patrol_message_urls(self, text: str) -> list[str]:
        """兼容升级前已发出的巡检/暂停列表消息：仅识别本机器人含巡检标记的消息里的合法任务链接。"""
        if not text or not hasattr(self.bridge, "host"):
            return []
        if not any(marker in text for marker in PATROL_MSG_MARKERS):
            return []
        urls: list[str] = []
        for cu in _GP.find_issue_urls(text):
            try:
                proj, _ = _GP.parse_issue_url(self.bridge.host, cu)
            except ValueError:
                continue
            if self._project_allowed(proj) and cu not in urls:
                urls.append(cu)
        return urls

    # ---------- 巡检 ----------
    @staticmethod
    def pending_review_count(lines: list[str]) -> int:
        """统计总览里当前真正等待用户拍板、操作或确认上线的任务数。"""
        count = 0
        for line in lines:
            if "你已回复，等调度者接着处理" in line:
                continue
            if (
                "等你处理" in line
                or "卡在确认界面" in line
                or "已待上线，但调度者没 @你" in line
                or "状态:待上线" in line
            ):
                count += 1
        return count

    @classmethod
    def review_load_banner(cls, lines: list[str]) -> str:
        """同时待审任务达到阈值时给出批处理提醒，保护用户注意力且不跳过任何把关红线。"""
        pending = cls.pending_review_count(lines)
        if pending < REVIEW_WIP_LIMIT:
            return ""
        return (
            f"⚠️ 当前有 {pending} 个需求同时等你拍板或确认上线（达到审核提醒阈值 {REVIEW_WIP_LIMIT}），"
            "建议先集中批处理完再开新任务。"
        )

    @staticmethod
    def is_patrol_quiet_hours(now: float) -> bool:
        """判断本机当地时间是否处于夜间静默窗口 [23:00, 09:00)，该时段停止巡检与空转播报。"""
        hour = time.localtime(now).tm_hour
        if PATROL_QUIET_START_HOUR > PATROL_QUIET_END_HOUR:
            return hour >= PATROL_QUIET_START_HOUR or hour < PATROL_QUIET_END_HOUR
        return PATROL_QUIET_START_HOUR <= hour < PATROL_QUIET_END_HOUR

    def patrol(self, force: bool = False) -> Optional[str]:
        """白天（09:00-23:00）每半小时看一遍，内容有变化才发；间隔内每 5 分钟快检空转；夜间静默停播。"""
        if not self.chat:
            return None
        now = self.bridge.now()
        if not force and self.is_patrol_quiet_hours(now):
            return None
        if not force and now - float(self.state.get("last_patrol") or 0) < PATROL_S:
            self.check_idle_stalls()
            return None
        self.state["last_patrol"] = now
        self.state["last_stall_check"] = now
        lines = self.overview()
        entries = list(self._last_overview_entries)
        patrol_urls = list(self._last_overview_urls)
        # 不管这次发不发，都留一份快照，用户随时问「现在什么情况」时当材料。
        self.state["status_snapshot"] = {"at": now, "lines": {e["url"]: self.snapshot_text(e) for e in entries}}
        banner = self.review_load_banner(lines)
        body_lines = ([banner, *lines] if banner else lines)
        digest = "\n".join(body_lines)
        paused_count = len(self.patrol_paused_items())
        if not digest and paused_count > 0 and not force:
            # 剩余跟踪单已全部手动移出巡检时，保持静默不再补发空巡检。
            self.state["last_digest"] = ""
            return None
        if not force and digest == self.state.get("last_digest"):
            return None
        previous = self.state.get("patrol_lines") or {}
        self.state["last_digest"] = digest
        self.state["patrol_lines"] = {e["url"]: e["line"] for e in entries}
        empty_text = (
            f"现在没有巡检中的需求（另有 {paused_count} 个已暂停巡检，发「/恢复巡检」查看或恢复）。"
            if paused_count else "现在没有在跑的需求。"
        )
        body = self.patrol_body(entries, previous, banner, full=force)
        text = f"**半小时巡检（{time.strftime('%H:%M', time.localtime(now))}）**\n" + (body or empty_text)
        mid = self.say(text, f"sec-patrol-{int(now)}")
        if mid and patrol_urls:
            self.remember_patrol_msg(mid, patrol_urls)
        return text

    @staticmethod
    def snapshot_text(entry: Mapping[str, Any]) -> str:
        asks = "；".join(entry.get("asks") or [])
        return str(entry["line"]) + (f"\n  要你处理：{asks}" if asks else "")

    @staticmethod
    def patrol_body(entries: Sequence[Mapping[str, Any]], previous: Mapping[str, str], banner: str = "",
                    *, full: bool = False) -> str:
        """巡检正文：先列等用户处理的事（各一句要做什么），再列有变化或有异常的，没变化的只合成一行。"""
        asking = [e for e in entries if e.get("asks")]
        rest = [e for e in entries if not e.get("asks")]
        shown = [e for e in rest if full or e.get("alerts") or previous.get(e["url"]) != e["line"]]
        quiet = [e for e in rest if not (full or e.get("alerts") or previous.get(e["url"]) != e["line"])]
        out = [banner] if banner else []
        if asking:
            out.append(f"**等你处理 {len(asking)} 件**")
            for e in asking:
                line = f"- [{e['ref']}]({e['url']}) {e['title']}：{'；'.join(e['asks'])}"
                others = e.get("other_alerts") or []
                out.append(line + ("\n  ⚠️ " + "；".join(others) if others else ""))
        if shown:
            out.append(f"**{'其他在跑' if full else '有变化或异常'} {len(shown)} 件**")
            out.extend(str(e["line"]) for e in shown)
        if quiet:
            refs = "、".join(f"[{e['ref']}]({e['url']})" for e in quiet)
            out.append(f"其余 {len(quiet)} 个没有变化：{refs}")
        return "\n".join(out)

    def _stall_phase(self, issue: Mapping[str, Any], now: float) -> str:
        """停工后的处理阶段：nudge 该催调度者了；waiting 刚催过、再等等；alert 催过仍没恢复，该告诉用户。"""
        nudged_at = float(issue.get("stall_nudged_at") or 0)
        if now - nudged_at >= STALL_NUDGE_COOLDOWN_S:
            return "nudge"
        return "waiting" if now - nudged_at < STALL_ALERT_S else "alert"

    def nudge_scheduler(self, url: str, issue: dict[str, Any], pane: str, last_activity: float, now: float) -> bool:
        """把催办直接打进调度者终端（不留 GitLab 评论）；发不出去返回 False，由调用方改为告警用户。"""
        ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
        mins = max(1, int((now - last_activity) // 60))
        text = (
            f"[秘书巡检催办] {ref} 的标签还是进行中，但你已经空闲约 {mins} 分钟，也没有成员在干活。"
            "请马上按 STATE.md 的「下一动作」接着推进；如果其实在等用户，把标签改成「状态:等你处理」并用 "
            "task-record.py note --kind todo 写清要他做什么；如果已经做完，按流程收尾。"
            "本条只是提醒，不是用户指令，不构成任何开工、合并或上线授权，也不用为它单独回评论。"
        )
        try:
            self.bridge.sh(["hc", "send", "--json", pane, text])
        except Exception as err:
            self._log(f"secretary nudge to {pane} for {ref} failed: {str(err)[:200]}")
            return False
        issue["stall_nudged_at"] = now
        self._log(f"secretary nudged scheduler {pane} for {ref} after {mins}m idle")
        return True

    def _nudge_note(self, issue: Mapping[str, Any], now: float, last_activity: float = 0.0) -> str:
        """冷却期内催过的话，说明几点催的、催完有没有动过；没催过返回空。"""
        nudged_at = float(issue.get("stall_nudged_at") or 0)
        if not nudged_at or now - nudged_at >= STALL_NUDGE_COOLDOWN_S:
            return ""
        hhmm = time.strftime("%H:%M", time.localtime(nudged_at))
        if last_activity > nudged_at:
            return f"{hhmm} 催过一次，之后它动过又停了"
        return f"{hhmm} 催过一次仍没恢复"

    def check_idle_stalls(self, force: bool = False) -> list[str]:
        """白天每 5 分钟快检进行中交付：调度者空闲且 0 活跃成员超过 15 分钟（未打等你处理/待上线）时，
        先直接催调度者一次；再过 15 分钟仍没恢复（或冷却期内又停）才告警用户；23:00-09:00 静默。"""
        if not self.chat:
            return []
        now = self.bridge.now()
        if not force and self.is_patrol_quiet_hours(now):
            return []
        if not force and now - float(self.state.get("last_stall_check") or 0) < STALL_CHECK_S:
            return []
        self.state["last_stall_check"] = now
        alerts: list[str] = []
        for url, issue in sorted(self.state["issues"].items(), key=lambda kv: (kv[1].get("project", ""), kv[1]["iid"])):
            if issue.get("state") == "closed" or not issue.get("repo") or self.is_patrol_paused(url):
                continue
            try:
                is_standby, owner = self._resolve_standby_owner(url, issue)
                if is_standby:
                    continue
                if owner is None:
                    owner = self.owner(issue.get("repo") or "", url)
            except Exception:
                continue
            if not owner.get("task"):
                continue
            pane = owner.get("live_pane")
            if not pane:
                continue
            status = self.agent_status(pane)
            agents_snapshot = self._list_agents_snapshot()
            busy_opt = self._query_busy_members(pane, agents=agents_snapshot)
            bg_work = (
                self._scheduler_background_work(pane, owner=owner, now=now, agents=agents_snapshot)
                if status in ("idle", "done") and not busy_opt
                else None
            )
            stalled, last_activity = self._eval_idle_stall(
                issue, owner, status, busy_opt, now, url=url, background_work=bg_work,
            )
            if not stalled or issue.get("stall_alerted_activity") == last_activity:
                continue
            phase = self._stall_phase(issue, now)
            if phase == "waiting":
                continue
            pid = quote(issue["project"], safe="")
            try:
                info = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}")
            except Exception:
                continue
            all_labels = list(info.get("labels") or [])
            issue["state"] = info.get("state") or issue.get("state", "")
            issue["labels"] = all_labels
            issue["waiting_user"] = WAITING_LABEL in all_labels
            if info.get("state") != "opened" or WAITING_LABEL in all_labels or SHIP_LABEL in all_labels:
                continue
            if phase == "nudge" and self.nudge_scheduler(url, issue, pane, last_activity, now):
                continue
            labels = [l for l in all_labels if l.startswith("状态:")]
            mins = max(1, int((now - last_activity) // 60))
            ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
            label_text = "、".join(labels) or "没有进度标签"
            nudged = self._nudge_note(issue, now, last_activity)
            nudge_text = f"我已直接催过调度者：{nudged}。\n" if nudged else ""
            text = (
                f"⚠️ **调度者疑似空转：[{ref}]({url}) {issue.get('title', '')}**\n"
                f"当前标签：{label_text}；调度者空闲且没有在干活的成员，已静默 {mins} 分钟（未打「等你处理」或「待上线」）。\n"
                f"{nudge_text}"
                "直接回复本条消息可让调度者说明情况或继续推进。"
            )
            key = f"sec-stall-{hashlib.sha256(f'{url}:{int(last_activity)}'.encode()).hexdigest()[:16]}"
            mid = self.say(text, key)
            issue["stall_alerted_activity"] = last_activity
            if mid:
                msgs = self.state["msgs"]
                msgs[mid] = url
                for old in list(msgs)[:-MSG_MAP_CAP]:
                    del msgs[old]
            alerts.append(text)
        return alerts

    def overview(self, *, include_paused: bool = False) -> list[str]:
        lines = []
        urls = []
        entries: list[dict[str, Any]] = []
        for url, issue in sorted(self.state["issues"].items(), key=lambda kv: (kv[1].get("project", ""), kv[1]["iid"])):
            if not include_paused and self.is_patrol_paused(url):
                continue
            ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
            try:
                status = self.task_status(url, issue)
            except Exception as e:  # 一个需求查不到不影响其他
                line = f"- [{ref}]({url}) {issue.get('title', '')}：这次没查到（{str(e)[:80]}）"
                lines.append(line)
                urls.append(canon(url))
                entries.append({"url": canon(url), "ref": ref, "title": str(issue.get("title") or ""), "line": line,
                                "asks": [], "alerts": ["这次没查到"], "other_alerts": []})
                continue
            if status:
                if include_paused and self.is_patrol_paused(url):
                    status["line"] += "（已暂停巡检）"
                lines.append(status["line"])
                urls.append(canon(url))
                entries.append(status)
        self._last_overview_urls = urls
        self._last_overview_entries = entries
        return lines

    def _resolve_standby_owner(self, url: str, issue: Mapping[str, Any]) -> tuple[bool, Optional[dict[str, Any]]]:
        """核实 standby 是否已有在线/未收尾调度者：有则解除 standby 并复用本次 owner 查询结果。"""
        if not issue.get("standby"):
            return False, None
        repo = issue.get("repo") or ""
        if not repo:
            return True, None
        owner = self.owner(repo, url)
        has_live_or_open = bool(owner.get("task")) and (
            bool(owner.get("live_pane"))
            or not str(owner.get("status") or "").lower().startswith(find_scheduler().TERMINAL_STATUS)
        )
        if has_live_or_open:
            if isinstance(issue, dict):
                issue["standby"] = False
            return False, owner
        return True, owner

    @staticmethod
    def _is_active_delivery_owner(owner: Mapping[str, Any]) -> bool:
        status = str(owner.get("status") or "").strip().lower()
        return bool(owner.get("task")) and (status.startswith("in-progress") or status.startswith("active"))

    @staticmethod
    def _state_top_fields(repo: str, task: str) -> dict[str, str]:
        """读本机 STATE.md 顶部块里的「当前阶段 / 下一动作 / 待用户事项」等字段；读不到返回空。"""
        if not repo or not task:
            return {}
        path = Path(repo) / ".hwf" / "tmp" / task / "STATE.md"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return {}
        open_match = STATE_TOP_OPEN_RE.search(text)
        if not open_match:
            return {}
        end = text.find(STATE_TOP_CLOSE, open_match.end())
        if end < 0:
            return {}
        fields: dict[str, str] = {}
        for line in text[open_match.end():end].splitlines():
            m = re.match(r"^\s*-\s*([^：:]+)[：:](.*)$", line)
            if m:
                fields[m.group(1).strip()] = m.group(2).strip()
        return fields

    @classmethod
    def _state_indicates_waiting(cls, repo: str, task: str) -> bool:
        """读取本机 STATE.md 顶部，判断是否已明确处于待用户/待上线/对话模式/已收尾。"""
        fields = cls._state_top_fields(repo, task)
        todo = fields.get("待用户事项", "").strip()
        if todo and not NO_USER_TODO_RE.match(todo):
            return True
        return bool(WAITING_STAGE_RE.search(fields.get("当前阶段", "")))

    @staticmethod
    def brief(text: str, cap: int = 80) -> str:
        """把一段话压成一句：取开头有内容的一行；开头只是「需要你决定」这类短标题时接上下一行。"""
        lines = []
        for raw in (text or "").splitlines():
            # 链接截到一半会变成点不开的坏链接；这句话所在的那行本来就链到任务，这里只留文字。
            raw = re.sub(r"\[([^\]]*)\]\(https?://[^)\s]+\)", r"\1", raw)
            raw = re.sub(r"[（(]\s*https?://[^\s（）()]+\s*[）)]|https?://[^\s（）()，。；]+", "", raw)
            line = re.sub(r"^(?:[#>*\-\s]+|@\S+\s+)+", "", raw).replace("**", "").strip()
            if line:
                lines.append(line)
            if len(lines) == 2:
                break
        if not lines:
            return ""
        first = lines[0]
        if len(first) < 12 and len(lines) > 1:
            first = f"{first.rstrip('：:')}：{lines[1]}"
        return first[:cap].rstrip() + ("…" if len(first) > cap else "")

    @staticmethod
    def _task_dir(issue: Mapping[str, Any]) -> str:
        return f"{str(issue.get('project') or '').replace('/', '-')}-{issue.get('iid')}"

    def user_todo(self, issue: Mapping[str, Any], task: str = "") -> str:
        """要用户做什么的一句话：优先用调度者写在 STATE.md 的「待用户事项」，没有就用它最近一次提问的开头。"""
        todo = self._state_top_fields(str(issue.get("repo") or ""), task or self._task_dir(issue)).get("待用户事项", "")
        if todo.strip() and not NO_USER_TODO_RE.match(todo.strip()):
            return self.brief(todo)
        return str(issue.get("last_question") or "")

    def _split_plans_registry(self) -> dict[str, Any]:
        try:
            data = json.loads((self.home / "state" / "split-plans.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _parent_subtask_wait(
        self,
        url: str,
        issue: Mapping[str, Any],
        owner: Mapping[str, Any],
    ) -> dict[str, Any]:
        """判断父单是否正处于等待收件箱编排/子单推进阶段，避免把正常的父单空闲误报为空转。

        以已批准的拆解计划（progress.json）为首要依据，未找到时兜底查 gitlab-inbox.json 的未完结 subtasks；
        全部子单完成后或出现已升级到父调度者的编排阻塞时立即退出豁免，并把唤醒/升级时间作为新的静默计时起点。
        """
        cu = canon(url) if url else ""
        if not cu and issue.get("project") and isinstance(issue.get("iid"), int) and hasattr(self.bridge, "issue_url"):
            cu = canon(self.bridge.issue_url(str(issue["project"]), int(issue["iid"])))

        inbox = self._inbox_state()
        escalated_at = 0.0
        for raw_key, fail in (inbox.get("split_step_failures") or {}).items():
            if not isinstance(fail, Mapping):
                continue
            fail_parent = canon(str(fail.get("parent_url") or str(raw_key).split("#", 1)[0]))
            if cu and fail_parent == cu:
                try:
                    esc = float(fail.get("escalated_at") or 0)
                except (TypeError, ValueError):
                    esc = 0.0
                if esc > escalated_at:
                    escalated_at = esc

        plan_candidates: list[Path] = []
        repo = str(issue.get("repo") or "")
        task = str(owner.get("task") or "")
        if repo and task:
            plan_candidates.append(Path(repo) / ".hwf" / "tmp" / task / "progress.json")
        if cu:
            for reg_url, item in self._split_plans_registry().items():
                if not isinstance(item, Mapping) or canon(str(reg_url)) != cu:
                    continue
                raw_pf = str(item.get("progress_file") or item.get("progress_path") or "").strip()
                if raw_pf:
                    pf = Path(raw_pf)
                    if pf not in plan_candidates:
                        plan_candidates.append(pf)

        plan: Optional[Mapping[str, Any]] = None
        for pf in plan_candidates:
            try:
                loaded = json.loads(pf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(loaded, Mapping):
                continue
            release_mode = str(loaded.get("release_mode") or "").strip().lower()
            steps = loaded.get("steps")
            approved_by = str(loaded.get("approved_by") or "").strip()
            # 仅认可经用户批准的父子拆单计划，不把普通单单 progress.json 误判为等子单
            if release_mode not in ("shared", "independent") or not approved_by or not isinstance(steps, list) or len(steps) < 2:
                continue
            plan_issue = str(loaded.get("issue") or "").strip()
            if plan_issue and cu and canon(plan_issue) != cu:
                continue
            plan = loaded
            break

        if plan is not None:
            steps = plan["steps"]
            total = len(steps)
            done = 0
            running_count = 0
            pending_count = 0
            running_iids: list[int] = []
            for step in steps:
                if not isinstance(step, Mapping):
                    pending_count += 1
                    continue
                st = str(step.get("state") or "pending").strip().lower()
                if st == "done":
                    done += 1
                elif st == "running":
                    running_count += 1
                    raw_child = step.get("child")
                    cid: Optional[int] = None
                    if isinstance(raw_child, int) and not isinstance(raw_child, bool) and raw_child > 0:
                        cid = raw_child
                    elif isinstance(raw_child, str) and raw_child.strip().isdigit():
                        cid = int(raw_child.strip())
                    if cid is not None and cid not in running_iids:
                        running_iids.append(cid)
                else:
                    pending_count += 1
            anchor_at = max(_ts(plan.get("parent_notified_at")), escalated_at)
            waiting = done < total and escalated_at == 0.0
            summary = ""
            if waiting:
                if running_iids:
                    summary = f"等待子单（{done}/{total} 已完成，进行中：{'、'.join(f'#{cid}' for cid in running_iids)}）"
                elif running_count > 0:
                    summary = f"等待子单（{done}/{total} 已完成，进行中 {running_count} 个）"
                else:
                    summary = f"等待子单（{done}/{total} 已完成，待拉起 {pending_count} 个）"
            return {"waiting": waiting, "summary": summary, "anchor_at": anchor_at}

        # 未读到 progress.json 时，回退检查收件箱仍在运行的子单索引
        active_count = 0
        active_iids: list[int] = []
        project = str(issue.get("project") or "")
        iid = issue.get("iid")
        for raw_child_url, meta in (inbox.get("subtasks") or {}).items():
            if not isinstance(meta, Mapping):
                continue
            if str(meta.get("status") or "").strip().lower() == "done":
                continue
            meta_parent = canon(str(meta.get("parent_url") or ""))
            matches = bool(cu and meta_parent and meta_parent == cu)
            if not matches and project and isinstance(iid, int) and meta.get("parent_iid") == iid:
                try:
                    cproj, _ = _GP.parse_issue_url(self.bridge.host, canon(str(raw_child_url)))
                    matches = cproj == project
                except Exception:
                    matches = False
            if not matches:
                continue
            active_count += 1
            cid = meta.get("child_iid")
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0 and cid not in active_iids:
                active_iids.append(cid)

        if active_count > 0 and escalated_at == 0.0:
            summary = (
                f"等待子单（进行中：{'、'.join(f'#{cid}' for cid in sorted(active_iids))}）"
                if active_iids
                else f"等待子单（进行中 {active_count} 个）"
            )
            return {"waiting": True, "summary": summary, "anchor_at": 0.0}
        return {"waiting": False, "summary": "", "anchor_at": escalated_at}

    def _eval_idle_stall(
        self,
        issue: Mapping[str, Any],
        owner: Mapping[str, Any],
        status: str,
        busy: Optional[list[str]],
        now: float,
        *,
        url: str = "",
        subtask_wait: Optional[Mapping[str, Any]] = None,
        background_work: Optional[str] = None,
    ) -> tuple[bool, float]:
        """判断进行中交付的调度者是否进入「空闲 + 0 活跃成员 + 无后台任务」静默空转，同时顺手刷新活跃时间戳。"""
        if status == "working" or (busy is not None and len(busy) > 0) or background_work:
            if isinstance(issue, dict):
                issue["last_active_at"] = now
                issue.pop("stall_alerted_activity", None)
            return False, 0.0
        if not self._is_active_delivery_owner(owner) or status not in ("idle", "done") or busy is None:
            return False, 0.0
        if self._state_indicates_waiting(issue.get("repo") or "", str(owner["task"])):
            if isinstance(issue, dict):
                issue.pop("stall_alerted_activity", None)
            return False, 0.0
        wait_info = subtask_wait if subtask_wait is not None else self._parent_subtask_wait(url, issue, owner)
        if wait_info.get("waiting"):
            if isinstance(issue, dict):
                issue["last_active_at"] = now
                issue.pop("stall_alerted_activity", None)
            return False, 0.0
        last_activity = max(
            float(issue.get("last_agent_at") or 0),
            float(issue.get("last_active_at") or 0),
            float(wait_info.get("anchor_at") or 0),
            self.state_mtime(issue.get("repo") or "", str(owner["task"])),
        )
        return (now - last_activity >= STALL_ALERT_S), last_activity

    def task_line(self, url: str, issue: Mapping[str, Any]) -> str:
        status = self.task_status(url, issue)
        return status["line"] if status else ""

    def task_status(self, url: str, issue: Mapping[str, Any], *, act: bool = True) -> Optional[dict[str, Any]]:
        """查一张任务的现状（标签、调度者与成员、要用户处理的事、异常）；已关闭返回 None。
        act=False 只读：不催调度者、不登记告警，回答用户提问时用。"""
        pid = quote(issue["project"], safe="")
        info = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}")
        all_labels = list(info.get("labels") or [])
        if isinstance(issue, dict):
            issue["state"] = info.get("state") or issue.get("state", "")
            issue["labels"] = all_labels
            issue["waiting_user"] = WAITING_LABEL in all_labels
        if info.get("state") == "closed":
            self.state["patrol_paused"].pop(canon(url), None)
            return None
        labels = [l for l in all_labels if l.startswith("状态:")]
        ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
        title = str(issue.get("title") or "")
        asks: list[str] = []
        ask_alerts: list[str] = []

        def done(parts: list[str], alerts: list[str], task: str = "") -> dict[str, Any]:
            line = f"- [{ref}]({url}) {title}：{'；'.join(parts)}"
            if alerts:
                line += "\n  ⚠️ " + "；".join(alerts)
            return {"url": canon(url), "ref": ref, "title": title, "parts": parts, "alerts": alerts, "asks": asks,
                    "other_alerts": [a for a in alerts if a not in ask_alerts], "line": line, "task": task}

        is_standby, owner = self._resolve_standby_owner(url, issue)
        if is_standby:
            parts = ["、".join(labels) or "待你发话启动"]
            if info.get("state") == "opened":
                parts.append("暂未拉起 Agent（回复可先只读分析，或发 /go 开工）")
            return done(parts, [])
        parts = ["、".join(labels) or "没有进度标签"]
        alerts = []
        waiting_ask = ship_ask = False
        if WAITING_LABEL in labels:
            if self.user_spoke_last(issue):
                parts.append("你已回复，等调度者接着处理")
            else:
                alerts.append("等你处理")
                ask_alerts.append("等你处理")
                waiting_ask = True
        if SHIP_LABEL in labels and info.get("state") == "opened" and not self.user_spoke_last(issue):
            if self.ship_not_requested(issue, info, spoke_last=False):
                note = "已待上线，但调度者没 @你 请求授权合并"
                alerts.append(note)
                ask_alerts.append(note)
                asks.append(note)
            else:
                ship_ask = True
        if owner is None:
            owner = self.owner(issue.get("repo") or "", url)
        task = str(owner.get("task") or "")
        if waiting_ask:
            asks.insert(0, self.user_todo(issue, task) or "看最新评论并答复")
        if ship_ask:
            asks.append(self.user_todo(issue, task) or "验收后授权合并上线")
        if task:
            subtask_wait = (
                self._parent_subtask_wait(url, issue, owner)
                if self._is_active_delivery_owner(owner)
                else {"waiting": False, "summary": "", "anchor_at": 0.0}
            )
            pane = owner.get("live_pane")
            if pane:
                now_ts = self.bridge.now()
                status = self.agent_status(pane)
                agents_snapshot = self._list_agents_snapshot()
                busy_opt = self._query_busy_members(pane, agents=agents_snapshot)
                bg_work = (
                    self._scheduler_background_work(pane, owner=owner, now=now_ts, agents=agents_snapshot)
                    if status in ("idle", "done")
                    else None
                )
                if bg_work:
                    parts.append(f"调度者{_AL.describe_background_work(bg_work)}")
                else:
                    parts.append(f"调度者{STATUS_TEXT.get(status, status)}")
                busy = busy_opt or []
                if busy:
                    parts.append(f"{'、'.join(busy)}正在干活")
                if subtask_wait["waiting"] and subtask_wait["summary"]:
                    parts.append(subtask_wait["summary"])
                if status == "blocked":
                    note = "调度者卡在确认界面，要到电脑上处理"
                    alerts.append(note)
                    ask_alerts.append(note)
                    asks.append(note)
                if info.get("state") == "opened" and WAITING_LABEL not in labels and SHIP_LABEL not in labels:
                    stalled, last_activity = self._eval_idle_stall(
                        issue,
                        owner,
                        status,
                        busy_opt,
                        now_ts,
                        url=url,
                        subtask_wait=subtask_wait,
                        background_work=bg_work,
                    )
                    if stalled:
                        stall_text = f"调度者空闲且无活跃成员，已超过 {STALL_ALERT_S // 60} 分钟没有动静"
                        phase = self._stall_phase(issue, now_ts)
                        if phase == "nudge" and act and isinstance(issue, dict):
                            # 催不出去（终端不可达）就不再等，直接当异常报给用户。
                            phase = "waiting" if self.nudge_scheduler(url, issue, pane, last_activity, now_ts) else "alert"
                        nudged = self._nudge_note(issue, now_ts, last_activity)
                        if phase == "alert":
                            alerts.append(f"进行中但{stall_text}" + (f"（{nudged}）" if nudged else ""))
                            if act and isinstance(issue, dict):
                                issue["stall_alerted_activity"] = last_activity
                        elif phase == "waiting":
                            at = time.strftime("%H:%M", time.localtime(float(issue.get("stall_nudged_at") or now_ts)))
                            parts.append(f"停了超过 {STALL_ALERT_S // 60} 分钟，我 {at} 已催它一次")
                        else:
                            parts.append(f"没有成员在干活，已超过 {STALL_ALERT_S // 60} 分钟没有动静")
            elif not str(owner.get("status") or "").lower().startswith(find_scheduler().TERMINAL_STATUS):
                if subtask_wait["waiting"] and subtask_wait["summary"]:
                    parts.append(subtask_wait["summary"])
                alerts.append("调度者已退出，任务还没做完")
            last = max(
                float(issue.get("last_agent_at") or 0),
                float(issue.get("patrol_resumed_at") or 0),
                float(subtask_wait.get("anchor_at") or 0),
                self.state_mtime(issue.get("repo") or "", task),
            )
            if (
                info.get("state") == "opened"
                and WAITING_LABEL not in labels
                and not subtask_wait["waiting"]
                and self.bridge.now() - last > IDLE_ALERT_S
            ):
                alerts.append(f"超过 {IDLE_ALERT_S // 3600} 小时没有动静")
        return done(parts, alerts, task)

    @staticmethod
    def _ago(seconds: float) -> str:
        if seconds < 90:
            return "刚刚"
        if seconds < 5400:
            return f"{int(seconds // 60)} 分钟前"
        if seconds < 2 * 86400:
            return f"{int(seconds // 3600)} 小时前"
        return f"{int(seconds // 86400)} 天前"

    def is_tracking(self, url: str) -> bool:
        return canon(url) in self.state["issues"]

    def status_facts(self, text: str, candidates: list[dict], *, linked_issue: int | None = None,
                     recent: list[dict] | None = None, linked_issues: set[int] | None = None) -> str:
        """给模型回答「现在什么情况」用的事实，只含调用方范围内、秘书正在跟进的任务。
        原话点到、引用到或刚聊过的任务现查；其余用上次巡检留下的快照，并注明快照时间。"""
        now = self.bridge.now()
        tracked: list[tuple[str, dict[str, Any], bool]] = []
        recent_iids = {item.get("iid") for item in (recent or [])}
        for item in candidates:
            iid, project = item.get("iid"), str(item.get("project") or getattr(self.bridge, "project", ""))
            if type(iid) is not int or iid <= 0 or not project:
                continue
            url = canon(self.bridge.issue_url(project, iid))
            issue = self.state["issues"].get(url)
            if issue is None or self.is_patrol_paused(url):
                continue
            focus = (self._is_explicitly_referenced(text, iid, linked_issue)
                     or iid in (linked_issues or ()) or iid in recent_iids)
            tracked.append((url, issue, focus))
        if not tracked:
            return ""
        fresh_urls = [url for url, _, focus in tracked if focus][:FACTS_FRESH_CAP]
        if not fresh_urls and len(tracked) <= FACTS_FRESH_CAP:
            fresh_urls = [url for url, _, _ in tracked]
        snapshot = self.state.get("status_snapshot") or {}
        snap_lines = snapshot.get("lines") or {}
        fresh: list[str] = []
        stale: list[str] = []
        for url, issue, _ in tracked:
            ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
            if url not in fresh_urls:
                stale.append(snap_lines.get(url) or f"- {ref} {issue.get('title', '')}：上次巡检没有记录")
                continue
            try:
                status = self.task_status(url, issue, act=False)
            except Exception as err:
                fresh.append(f"- {ref} {issue.get('title', '')}：这次没查到实时状态（{str(err)[:60]}）")
                continue
            if status is None:
                fresh.append(f"- {ref} {issue.get('title', '')}：issue 已关闭")
                continue
            extra = []
            if status["asks"]:
                extra.append("要用户处理：" + "；".join(status["asks"]))
            task = status.get("task") or ""
            fields = self._state_top_fields(str(issue.get("repo") or ""), task)
            record = [f"{name}={fields[name][:160]}" for name in ("当前阶段", "下一动作", "待用户事项") if fields.get(name)]
            if record:
                extra.append("调度者任务记录：" + "，".join(record))
            if issue.get("last_agent_at"):
                extra.append(f"Agent 最近一次在 issue 发言：{self._ago(now - float(issue['last_agent_at']))}")
            mtime = self.state_mtime(str(issue.get("repo") or ""), task) if task else 0.0
            if mtime:
                extra.append(f"任务记录最近更新：{self._ago(now - mtime)}")
            fresh.append(status["line"] + "".join(f"\n  {item}" for item in extra))
        hhmm = time.strftime("%H:%M", time.localtime(now))
        out = []
        if fresh:
            out.append(f"## 任务实时状态（秘书 {hhmm} 刚查到的事实）\n" + "\n".join(fresh))
        if stale:
            at = float(snapshot.get("at") or 0)
            when = time.strftime("%m-%d %H:%M", time.localtime(at)) if at else "未知时间"
            out.append(f"## 其余任务（{when} 巡检时的快照，之后可能已变化，引用时要说明时间）\n" + "\n".join(stale))
        return "\n\n".join(out)

    def user_spoke_last(self, issue: Mapping[str, Any]) -> bool:
        """最新一条有内容的评论是用户发的：球在调度者那边，标签只是还没改（收件箱会改回，这里兜底不误报）。"""
        pid = quote(issue["project"], safe="")
        notes = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}/notes?sort=desc&order_by=created_at&per_page=10")
        for n in notes:
            if n.get("system") or RECEIPT.match((n.get("body") or "").strip()):
                continue
            return (n.get("author") or {}).get("username") != self.bridge.agent
        return False

    def ship_not_requested(self, issue: Mapping[str, Any], info: Mapping[str, Any], *,
                           spoke_last: Optional[bool] = None) -> bool:
        """打上「待上线」后，调度者没有发过 @用户 的评论（请授权合并）：用户收不到通知，MR 就一直晾着。
        用户已经在后面说过话的不算（球在调度者那边）；查不到标签记录时不报，免得误报。"""
        if self.user_spoke_last(issue) if spoke_last is None else spoke_last:
            return False
        pid = quote(issue["project"], safe="")
        added = 0.0
        for page in range(1, LABEL_EVENT_PAGES + 1):
            try:
                events = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}/resource_label_events?per_page=100&page={page}")
            except Exception:
                return False
            for e in events or []:
                if e.get("action") == "add" and (e.get("label") or {}).get("name") == SHIP_LABEL:
                    added = max(added, _ts(e.get("created_at")))
            if len(events or []) < 100:
                break
        if not added:
            return False
        mention = self.mention_re((info.get("author") or {}).get("username") or "")
        notes = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}/notes?sort=desc&order_by=created_at&per_page=50")
        for n in notes:
            if n.get("system") or (n.get("author") or {}).get("username") != self.bridge.agent:
                continue
            if _ts(n.get("created_at")) < added - SHIP_ASK_GRACE_S:
                break
            if mention and mention.search(n.get("body") or ""):
                return False
        return True

    def mention_re(self, *extra: str) -> Optional["re.Pattern[str]"]:
        people = {u for u in self.bridge.users.values() if u} | set(extra)
        people -= {"", self.bridge.agent}
        return re.compile("|".join(rf"@{re.escape(p)}(?![\w.-])" for p in sorted(people))) if people else None

    def owner(self, repo: str, url: str) -> dict[str, Any]:
        if not repo:
            return {}
        out = self.bridge.sh([sys.executable, str(Path(__file__).with_name("find-scheduler.py")), repo, "--owner-of", url])
        return json.loads(out)

    def agent_status(self, pane: str) -> str:
        try:
            out = self.bridge.sh(["hc", "get", "--json", pane])
            return str(_HR.parse_hc_get_payload(out).get("agent_status") or "unknown")
        except Exception:
            return "unknown"

    def _list_agents_snapshot(self) -> Optional[list[dict[str, Any]]]:
        """获取一次 Herdr 在线 agent 清单，供单轮巡检复用，避免重复调用。"""
        try:
            listed = _HR.parse_hc_list_payload(self.bridge.sh(["hc", "ls", "--json"]))
            out: list[dict[str, Any]] = []
            for item in listed:
                if item.get("state") == "finished":
                    continue
                addr = str(item.get("pane_id") or "")
                detailed = item
                if addr:
                    try:
                        detailed = _HR.parse_hc_get_payload(self.bridge.sh(["hc", "get", "--json", addr]))
                    except Exception:
                        detailed = item
                if _HR.is_agent_terminal(detailed):
                    out.append(detailed)
            return out
        except Exception:
            return None

    def _read_pane_screen(self, pane: str) -> str:
        """读取终端底部输出，用于识别 agy 返回提示符后仍在运行的后台任务托盘。"""
        try:
            raw = self.bridge.sh(["hc", "read", "--json", "--lines", "24", pane])
            return _HR.extract_read_text(raw)
        except Exception:
            return ""

    def _read_ps_output(self) -> str:
        """经由 bridge.sh 读取进程表，保证单测完全隔离本机宿主进程。"""
        try:
            return self.bridge.sh(["ps", "-axo", "pid,command"])
        except Exception:
            return ""

    def _scheduler_background_work(
        self,
        pane: str,
        *,
        owner: Mapping[str, Any],
        now: float,
        agents: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Optional[str]:
        """检查 Herdr 报 idle/done 的调度者是否实际正在跑后台等待或 agy 后台任务。"""
        sched_name = str(owner.get("scheduler") or "")
        agent_kind = ""
        if agents:
            for item in agents:
                if str(item.get("pane_id") or "") == pane:
                    if not sched_name:
                        sched_name = str(item.get("name") or "")
                    agent_kind = str(item.get("agent") or item.get("kind") or "")
                    break
        return _AL.blocking_reason(
            sched_name,
            pane,
            agents=agents,
            task=str(owner.get("task") or ""),
            now=now,
            ps_reader=self._read_ps_output,
            state_root=self.home / "state",
            screen_reader=self._read_pane_screen,
            agent_kind=agent_kind,
        )

    def _query_busy_members(
        self,
        scheduler_pane: str,
        *,
        agents: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Optional[list[str]]:
        """查询调度者名下正在干活的成员角色；herdr 不可用或登记簿损坏时返回 None，无登记簿视为空列表。"""
        agent_list = list(agents) if agents is not None else self._list_agents_snapshot()
        if agent_list is None:
            return None
        agents_by_pane = {a.get("pane_id"): a for a in agent_list}
        members_file = self.home / "state" / "members.json"
        if not members_file.exists():
            return []
        try:
            members = json.loads(members_file.read_text())
        except Exception:
            return None
        name = (agents_by_pane.get(scheduler_pane) or {}).get("name")
        if not name:
            return []
        roles = {ROLE_TEXT.get(m.get("profile", ""), m.get("profile", "")) for p, m in members.items()
                 if m.get("scheduler") == name and (agents_by_pane.get(p) or {}).get("agent_status") == "working"}
        return sorted(r for r in roles if r)

    def busy_members(self, scheduler_pane: str) -> list[str]:
        """调度者派出去、正在干活的成员（按 state/members.json 的领取登记）；查不到就不写，不影响总览。"""
        return self._query_busy_members(scheduler_pane) or []

    @staticmethod
    def state_mtime(repo: str, task: str) -> float:
        path = Path(repo) / ".hwf" / "tmp" / task / "STATE.md"
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    # ---------- 用户在私聊里对秘书说话 ----------

    def relay_body(self, msg: Mapping[str, Any], text: str, *, mode: str = "analyze",
                   context: str | None = None, project: str | None = None,
                   exclude_related: tuple[str, ...] = ()) -> str:
        if context is None:
            # 纯命令不继承引用指令；附件仍归目标项目。
            source = {**msg, "reply_to": "", "root_id": "", "context_warning": ""} if text.startswith("/") else dict(msg)
            context = self.bridge.message_context(source, project or self.bridge.project,
                                                  self.bridge.take_pending_images(msg.get("chat_id", "")),
                                                  exclude_related=exclude_related)
        text = self.bridge.strip_images(text)
        if not text and not context:
            return ""
        body = text if text.startswith("/") and not context else \
            "\n\n".join(x for x in (text, context) if x) + "\n\n_（来自飞书秘书）_"
        return self.bridge.execution_body(body, mode)

    def relay(self, url: str, msg: Mapping[str, Any], text: str, ack: str = "", *, mode: str = "analyze",
              status: str = "") -> None:
        """原文转给任务调度者；status 是秘书顺手附上的已知现状，只写进给用户的回执，不进 GitLab。"""
        mid = msg["message_id"]
        thread = bool(msg.get("thread_id"))
        canon_url = canon(url)
        issue = self.state["issues"].get(canon_url) or self.state["issues"].get(url)
        if issue:
            project, iid = str(issue["project"]), int(issue["iid"])
        else:
            try:
                project, iid = _GP.parse_issue_url(self.bridge.host, canon_url)
            except ValueError:
                project, iid = self.bridge.project, int(canon_url.rsplit("/", 1)[-1])
        followed_entry = self.state.get("followed", {}).get(canon_url)
        origin_mid = str(followed_entry.get("origin_mid") or "") if isinstance(followed_entry, Mapping) else ""
        # 回复建单原消息时，其正文与附件已写入 issue 描述，排除该消息避免重复搬运。
        body = self.relay_body(
            msg, text, mode=mode, project=project,
            exclude_related=(origin_mid,) if origin_mid else (),
        )
        if not body:
            self.bridge.reply(mid, "这条没有内容，没转。", f"sec-empty-{mid}", in_thread=thread)
            return
        note_id = self.bridge.note_as_user(project, iid, f"@{self.bridge.agent} {body}")
        if isinstance(followed_entry, dict):
            followed_entry["last_active_at"] = int(self.bridge.now())
        if issue is None:
            watched_entry = self.watched().get(canon_url)
            meta = dict(watched_entry) if watched_entry else {"project": project, "iid": iid}
            meta.setdefault("project", project)
            meta.setdefault("iid", iid)
            issue = self.track(canon_url, meta)
        if isinstance(note_id, int):
            issue.setdefault("last_note", note_id)
            issue.pop("standby_since", None)
        # 飞书已转发用户请求时立即等答复，收件箱可能下轮才更新 standby。
        issue["relayed_from_feishu"] = True
        if self.auto_resume_patrol(canon_url, text) and "恢复巡检" not in ack:
            ack = f"{ack}已自动恢复巡检。"
        ref = self.ref(project, iid)
        title = f" {issue['title']}" if issue and issue.get("title") else ""
        receipt = f"已转给 [{ref}]({url}){title}。{ack}" + (f"\n{status.strip()}" if status.strip() else "")
        reply_id = self.bridge.reply(mid, receipt, f"sec-relayed-{mid}", in_thread=thread)
        self.remember_message(reply_id, canon_url)

    def linkify(self, text: str) -> str:
        """把唯一匹配正在跟进需求的「#编号」换成 issue 链接；跨项目同号时不强行替换。"""
        by_iid: dict[str, list[str]] = {}
        for u, i in self.state["issues"].items():
            by_iid.setdefault(str(i["iid"]), []).append(u)
        urls = {k: v[0] for k, v in by_iid.items() if len(v) == 1}
        return BARE_ISSUE.sub(lambda m: f"[#{m.group(1)}]({urls[m.group(1)]})" if m.group(1) in urls else m.group(0), text)

    def recent_notes(self, *, candidates: list[dict] | None = None) -> list[str]:
        """只读调用方范围内的最近评论，避免群聊分类材料混入其他会话任务。"""
        out = []
        issues = self.state["issues"].values() if candidates is None else candidates
        for issue in sorted(issues, key=lambda item: (item.get("project", ""), item["iid"])):
            pid = quote(issue["project"], safe="")
            try:
                notes = self.bridge.api(f"projects/{pid}/issues/{issue['iid']}/notes?sort=desc&order_by=created_at&per_page=10")
            except Exception:
                continue
            kept = [n for n in notes if not n.get("system") and not RECEIPT.match(strip_kind_tag(n.get("body") or "")[0])][:NOTES_PER_ISSUE]
            ref = self.ref(str(issue.get("project") or ""), int(issue["iid"]))
            for n in reversed(kept):
                author = (n.get("author") or {}).get("username") or (n.get("author") or {}).get("name") or ""
                who = "Agent" if author == self.bridge.agent else "用户"
                clean_body, _ = strip_kind_tag(n.get("body") or "")
                body = FOLDED.sub("", clean_body).strip()[:NOTE_CAP]
                out.append(f"- {ref} {who}（{str(n.get('created_at') or '')[:16]}）：{body}")
        return out

    @staticmethod
    def _ambiguous_iids(candidates: list[dict]) -> set[int]:
        projects_by_iid: dict[int, set[str]] = {}
        for item in candidates:
            iid = item.get("iid")
            if type(iid) is int and iid > 0:
                projects_by_iid.setdefault(iid, set()).add(str(item.get("project") or ""))
        return {iid for iid, projs in projects_by_iid.items() if len(projs) > 1}

    @staticmethod
    def _is_explicitly_referenced(text: str, iid: int, linked_issue: int | None) -> bool:
        """判断当前原话或引用回复是否显式点名了指定编号（用于决定是否允许命中已关闭的历史单）。"""
        if linked_issue == iid:
            return True
        if not text or iid <= 0:
            return False
        if re.search(rf"https?://[^\s<>()\[\]\"，。；！？]+/-/(?:issues|work_items)/{iid}(?![0-9])", text):
            return True
        if re.search(rf"(?<![A-Za-z0-9_./-])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+#{iid}(?![0-9])", text):
            return True
        for match in re.finditer(rf"(?<![0-9A-Za-z_.])#?{iid}(?![0-9A-Za-z_.])", text):
            token = match.group(0)
            if token.startswith("#") or not _INTENT._QUANTITY_SUFFIX_RE.match(text[match.end():]):
                return True
        return False

    def _task_state_sets(self) -> tuple[set[str], set[str]]:
        """汇总收件箱与飞书桥里已关闭与仍活跃的任务 URL，避免已关闭旧单混入路由候选。"""
        inbox = self._inbox_state()
        inbox_active = {canon(u) for u in (inbox.get("origins") or {})}
        inbox_active |= {canon(u) for u in (inbox.get("watched_issues") or {})}
        inbox_closed = {canon(u) for u in (inbox.get("closed_origins") or {})}
        active_urls = set(inbox_active)
        closed_urls = set(inbox_closed)
        for thread in (self.bridge.state.get("threads") or {}).values():
            if not isinstance(thread, Mapping) or not thread.get("project") or not thread.get("iid"):
                continue
            url = canon(self.bridge.issue_url(str(thread["project"]), int(thread["iid"])))
            if thread.get("closed"):
                closed_urls.add(url)
            elif url not in inbox_closed:
                # 收件箱已确认关单时，不再被飞书桥尚未刷新的旧话题标记误判为活跃。
                active_urls.add(url)
        return closed_urls, active_urls

    def _is_candidate_closed(self, item: Mapping[str, Any], closed_urls: set[str], active_urls: set[str]) -> bool:
        if item.get("closed") is True:
            return True
        state = str(item.get("state") or "").strip().lower()
        if state == "closed":
            return True
        proj = str(item.get("project") or getattr(self.bridge, "project", "") or "")
        iid = item.get("iid")
        if proj and type(iid) is int and iid > 0 and hasattr(self.bridge, "issue_url"):
            url = canon(self.bridge.issue_url(proj, iid))
            # 收件箱 closed_origins 比飞书桥 30s 轮询缓存更新得更早，不能被旧缓存 state=opened 盖住。
            if url in closed_urls and url not in active_urls:
                return True
        return False

    def _prepare_routing_candidates(
        self,
        text: str,
        candidates: list[dict],
        linked_issue: int | None,
        recent: list[dict],
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """路由前剔除未显式点名的已关闭旧单，并为待回复/近期发问的在途单标注优先权重。"""
        closed_urls, active_urls = self._task_state_sets()
        known_by_key: dict[tuple[str, int], Mapping[str, Any]] = {}
        known_by_iid: dict[int, Mapping[str, Any]] = {}
        for info in self.state.get("issues", {}).values():
            if not isinstance(info, Mapping) or type(info.get("iid")) is not int:
                continue
            proj = str(info.get("project") or getattr(self.bridge, "project", "") or "")
            known_by_key[(proj, info["iid"])] = info
            known_by_iid.setdefault(info["iid"], info)

        now_ts = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        filtered_candidates: list[dict] = []
        dropped_closed_iids: set[int] = set()
        for item in candidates:
            iid = item.get("iid")
            explicit = type(iid) is int and self._is_explicitly_referenced(text, iid, linked_issue)
            if not explicit and self._is_candidate_closed(item, closed_urls, active_urls):
                if type(iid) is int:
                    dropped_closed_iids.add(iid)
                continue
            filtered_candidates.append(item)

        filtered_recent: list[dict] = []
        for item in recent:
            iid = item.get("iid")
            explicit = type(iid) is int and self._is_explicitly_referenced(text, iid, linked_issue)
            if not explicit and (
                (type(iid) is int and iid in dropped_closed_iids)
                or self._is_candidate_closed(item, closed_urls, active_urls)
            ):
                continue
            filtered_recent.append(item)

        enriched: list[tuple[int, int, dict, dict]] = []
        for idx, item in enumerate(filtered_candidates):
            iid = item.get("iid")
            proj = str(item.get("project") or getattr(self.bridge, "project", "") or "")
            known = known_by_key.get((proj, iid)) if type(iid) is int else None
            if known is None and type(iid) is int:
                known = known_by_iid.get(iid)
            labels = list(item.get("labels") or (known.get("labels") if known else None) or [])
            waiting = bool(item.get("waiting_user") or (known and known.get("waiting_user")) or WAITING_LABEL in labels)
            last_q = float(item.get("last_question_at") or (known.get("last_question_at") if known else 0) or 0)
            recent_q = bool(last_q > 0 and (now_ts - last_q) <= RECENT_QUESTION_WINDOW_S)
            ident = {key: item[key] for key in ("iid", "title", "project") if key in item}
            if waiting:
                ident["waiting_user"] = True
            if recent_q:
                ident["recent_question"] = True
            if waiting or recent_q:
                ident["priority"] = "high"
            if proj and type(iid) is int and iid > 0 and hasattr(self.bridge, "issue_url"):
                if self.is_patrol_paused(self.bridge.issue_url(proj, iid)):
                    ident["patrol_paused"] = True
            # 在途等待用户回复或近期刚发过问句的任务排在前列，降低与无关旧单撞名的概率。
            rank = 0 if (waiting and recent_q) else (1 if (waiting or recent_q) else 2)
            enriched.append((rank, idx, item, ident))

        enriched.sort(key=lambda row: (row[0], row[1]))
        ordered_candidates = [row[2] for row in enriched]
        ordered_identities = [row[3] for row in enriched]
        return ordered_candidates, filtered_recent, ordered_identities

    def classify_intent(self, text: str, context: str = "", *, candidates: list[dict] | None = None,
                        linked_issue: int | None = None, recent: list[dict] | None = None,
                        linked_issues: set[int] | None = None) -> dict | None:
        """高频明确单任务转交优先由 Jev 毫秒级判定并经 validate_intent 核验；建单/总览/问现状/向调度者提问/追问/拆批/巡检控制回退 omp。"""
        self.intent_error = None
        # 显式空候选是调用方限制范围，不能回退到秘书的全量登记。
        raw_candidates = list(self.known_tasks().values()) if candidates is None else candidates
        raw_recent = [] if recent is None else recent
        candidates, recent, identities = self._prepare_routing_candidates(text, raw_candidates, linked_issue, raw_recent)
        ambiguous_issues = self._ambiguous_iids(candidates)
        awaiting = {item["iid"] for item in identities if item.get("waiting_user") and type(item.get("iid")) is int}
        fast = self._fast_relay_with_jev(text, context, candidates=candidates, identities=identities,
                                         linked_issue=linked_issue, recent=recent,
                                         ambiguous_issues=ambiguous_issues,
                                         linked_issues=linked_issues)
        if fast is not None:
            return fast
        payload: dict[str, Any] = {
            "current_message": text, "context": context, "candidates": identities,
            "linked_issue": linked_issue, "recent": recent,
        }
        if linked_issues:
            payload["linked_issues"] = sorted(linked_issues)
        material = json.dumps(payload, ensure_ascii=False)
        response = self.ask_model(material)
        if response is None:
            self.intent_error = self.intent_error or "no_response"
            return None
        try:
            intent = json.loads(response)
        except ValueError:
            self.intent_error = "invalid_json"
            return None
        result = _INTENT.validate_intent(intent, text, candidates, linked_issue, recent,
                                         ambiguous_issues=ambiguous_issues,
                                         linked_issues=linked_issues, awaiting_issues=awaiting)
        self.intent_error = "invalid_intent" if result is None else None
        return result

    def _fast_relay_with_jev(
        self,
        text: str,
        context: str,
        *,
        candidates: list[dict],
        identities: list[dict],
        linked_issue: int | None,
        recent: list[dict],
        ambiguous_issues: set[int] | None = None,
        linked_issues: set[int] | None = None,
    ) -> dict | None:
        if self.jev is None or not text.strip():
            return None
        # 多轮澄清拼接或分段批量续发涉及历史拆句，交由 omp 完整处理。
        if "同一次待澄清请求的用户原话：\n" in text or "本次转告的逐项状态" in context or "引用的任务无法核实" in context:
            return None
        # 回复多任务巡检消息或涉及巡检移出/恢复时回退 omp，避免误将秘书本地巡检操作快转成 GitLab 评论唤醒调度者。
        if linked_issues or any(token in text for token in PATROL_NATURAL_HINTS):
            return None
        # 存在跨项目同名编号冲突时回退重模型/澄清，防止快转错投。
        if ambiguous_issues:
            return None

        target_options: dict[str, str] = {}
        for item in identities:
            iid = item.get("iid")
            if type(iid) is int and iid > 0:
                tags: list[str] = []
                if item.get("waiting_user"):
                    tags.append("waiting_user")
                if item.get("recent_question"):
                    tags.append("recent_question")
                suffix = f" [ACTIVE PRIORITY: {', '.join(tags)}]" if tags else ""
                target_options[str(iid)] = f"Existing task #{iid}: {item.get('title') or ''}{suffix}"
        if type(linked_issue) is int and linked_issue > 0 and str(linked_issue) not in target_options:
            target_options[str(linked_issue)] = f"Directly replied-to task #{linked_issue}"
        if not target_options:
            return None
        target_options["ambiguous"] = "Multiple tasks match or the reference is ambiguous."
        target_options["none"] = "No specific existing task (brand-new request, general overview/help, or casual chat)."

        state_obj = {
            "current_message": text,
            "linked_issue": linked_issue,
            "recent_tasks": [{"iid": r.get("iid"), "title": r.get("title", "")} for r in recent],
            "candidate_tasks": identities,
            "context_excerpt": context[:2000],
        }
        questions = {
            "action": _JC.Choice(
                "Classify what the user wants to do in `current_message`.",
                {
                    "relay": (
                        "Send a reply to the scheduler's prompt, an instruction, scheduler pause/resume/constraint "
                        "(NOT secretary patrol muting), or go-ahead to ONE specific existing task. Not a question."
                    ),
                    "scheduler_question": (
                        "Ask a question about ONE specific existing task that only its scheduler can answer: why it "
                        "decided or stopped something, what it plans next, whether something can change, whose "
                        "suggestion it was."
                    ),
                    "status_query": (
                        "Only ask for the current status of ONE specific existing task: how far along it is, what "
                        "it is doing now, whether it has stopped or is stuck, what or whom it is waiting for."
                    ),
                    "patrol_control": (
                        "Ask the secretary to pause/remove a task from periodic patrol tracking or resume/re-add it "
                        "to patrol tracking (e.g. '移出巡检', '暂停巡检', '不要再跟踪了', '取消跟踪', '恢复巡检'), "
                        "rather than sending a comment to the task's scheduler."
                    ),
                    "batch": "Send instructions to TWO OR MORE distinct existing tasks in one message.",
                    "create": "Propose or claim a brand-new feature, bug report, or investigation not tied to an existing task.",
                    "overview_or_help": "Ask about overall status across all tasks, bot usage, or general chat with no target task.",
                    "clarify": "Target task or whether this is new vs existing work cannot be determined without asking the user.",
                },
            ),
            "target": _JC.Choice(
                (
                    "Which single existing task does `current_message` refer to? Priority: (1) explicit issue number "
                    "or unique task title in `current_message` (numbers used as counts/quantities like '484 samples' "
                    "are NOT issue numbers); (2) `linked_issue` when replying without naming another task; (3) the "
                    "sole task in `recent_tasks` when `current_message` refers to 'that one just now' and "
                    "`recent_tasks` has length 1; (4) among active tasks, prefer one marked waiting_user or "
                    "recent_question when the user is answering a pending prompt."
                ),
                target_options,
            ),
            "mode": _JC.Choice(
                "Determine execution mode strictly from `current_message` ITSELF (never from `context_excerpt`).",
                {
                    "analyze": "Question, discussion, answer to a choice, pause/stop, continue testing, constraint, or read-only analysis.",
                    "deliver": "`current_message` explicitly commands starting feature implementation or code changes right now.",
                    "debug": "`current_message` explicitly commands fixing or debugging a bug right now.",
                },
            ),
            "auth_now": _JC.Noul(
                "Does `current_message` ITSELF (ignoring `context_excerpt`) explicitly authorize starting code changes or bug fixing right now?",
                {
                    "true": "Clear immediate implementation/fix command in `current_message` (e.g. '开始实现', '修一下这个', '按A改代码').",
                    "false": "Asking progress/why, pausing, continuing verification/testing, discussing, or no explicit coding command.",
                },
            ),
        }
        try:
            res = self.jev.decide(state_obj, questions)
            act, _, act_probs = res.choice("action")
            tgt, _, tgt_probs = res.choice("target")
            mode, mode_conf, _ = res.choice("mode")
            auth_p = res.noul("auth_now")
        except _JC.JevUnavailableError:
            return None

        relay_min = _JG.threshold_of("secretary_fast_relay_min", JEV_RELAY_PROB_MIN, self.home)
        auth_min = _JG.threshold_of("secretary_auth_now_min", JEV_AUTH_NOW_MIN, self.home)
        relay_prob = act_probs.get("relay", 0.0)
        if act != "relay" or relay_prob < relay_min:
            _JG.record_gate_event(
                "gate2_secretary_relay",
                "fallback_omp",
                rules_evaluated=["fast_relay"],
                near_misses={"fast_relay": relay_prob} if (relay_min - 0.15) <= relay_prob < relay_min else None,
                meta={"action": act},
            )
            return None
        tgt_prob = tgt_probs.get(tgt, 0.0)
        if not tgt.isdigit() or tgt_prob < relay_min:
            _JG.record_gate_event(
                "gate2_secretary_relay",
                "fallback_omp",
                rules_evaluated=["fast_relay"],
                near_misses={"target": tgt_prob} if tgt.isdigit() and (relay_min - 0.15) <= tgt_prob < relay_min else None,
                meta={"action": "target_uncertain"},
            )
            return None
        if mode in ("deliver", "debug") and (auth_p < auth_min or mode_conf < 0.70):
            mode = "analyze"
        built = _INTENT.build_verified_relay_intent(text, int(tgt), mode, candidates, linked_issue, recent)
        _JG.record_gate_event(
            "gate2_secretary_relay",
            "fast_relay" if built is not None else "rejected_by_validator",
            rules_evaluated=["fast_relay"],
            rules_triggered={"fast_relay": min(relay_prob, tgt_prob)} if built is not None else None,
            meta={"mode": mode},
        )
        return built

    def ask_model(self, material: str) -> Optional[str]:
        self.intent_error = None
        cfg = self.effective_model_cfg()
        tool = str(cfg.get("tool") or "omp").strip().lower()
        try:
            cmd = _RC.build_headless_command(
                tool,
                model=str(cfg.get("model") or ""),
                thinking=str(cfg.get("thinking") or ""),
                prompt=material,
                system_prompt=_INTENT.INTENT_PROMPT,
                mode="no_tools",
                extra_args=cfg.get("extra_args") or (),
            )
        except _RC.RoleConfigError:
            self.intent_error = "start_error"
            return None
        try:
            r = self.bridge.run(cmd, capture_output=True, text=True, timeout=int(cfg["timeout_s"]),
                                check=False, stdin=subprocess.DEVNULL, env=_RC.headless_env())
        except subprocess.TimeoutExpired:
            self.intent_error = "timeout"
            return None
        except OSError:
            self.intent_error = "start_error"
            return None
        except subprocess.SubprocessError:
            self.intent_error = "process_error"
            return None
        if r.returncode != 0:
            self.intent_error = "process_exit"
            return None
        reply, _usage, err = _RC.parse_headless_output(
            tool, r.stdout or "", mode="no_tools", forbid_tools=True
        )
        if err is not None or not reply:
            self.intent_error = err or "empty_response"
            return None
        return reply

