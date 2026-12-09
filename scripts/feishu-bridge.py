#!/usr/bin/env python3
"""飞书桥：把飞书对话和 GitLab issue 双向同步。Agent 团队仍只认 GitLab，本脚本不碰 Herdr。

    python3 ~/.hwf/scripts/feishu-bridge.py            # 常驻（建议放在 Herdr Desktop 一个常驻标签页里）
    python3 ~/.hwf/scripts/feishu-bridge.py --check    # 只检查配置、令牌与飞书连接后退出

分工（2026-11-02 用户指示，方案 A：每人一个飞书应用，桥跑在自己电脑上）：
  飞书 → GitLab：本脚本（收消息、建 issue、转发私聊与群聊回复为 issue 评论）
  GitLab → Agent：原有的 gitlab-inbox.py（不改）
  GitLab → 飞书：轮询新评论；私聊统一由秘书主窗口通知（不新建话题），群聊保留原话题回复
桥负责识别入口与搬运；实际分析、交付仍由 GitLab 收件箱处理。

飞书里怎么用（只认 users 白名单里的人）：
  直接说「希望增加…」「帮我修这个 bug」→ 新功能默认先分析，明确修复请求走 /go debug；缺信息时先追问
  「需求：<内容>」或「/需求 <内容>」  → 在 default_project 建 issue（打开关标签、指派给 Agent 账号）；私聊普通回复并纳入秘书跟进，群聊保留话题同步
  「#123 <可选内容>」或贴 issue 链接   → 关联已有 issue 并把补充写成评论（带 @Agent 以便转交）；私聊普通回复由秘书跟进，群聊保留话题同步
  私聊里对秘书消息点「回复」或带编号  → 写成那个需求 issue 的评论；/go、/status、/new、/免打扰、/详尽 等指令原样生效（历史老话题仍兼容回复）
  私聊里的其他话                     → 「进度」回总览，「帮助」回用法；讨论只回答，不建单或开工
  群里自然说需求或回复话题           → 同样识别意图，但每条都必须 @机器人；引用与已有话题前文只是背景，不算执行授权
发到 GitLab 的内容用用户自己的 GitLab 令牌（钥匙串里取），这样收件箱才认得是用户本人在说话。

依赖：lark-cli（首次使用按引导建好机器人应用，只用机器人身份）、glab。
接入步骤见 docs/feishu-setup.md。配置：~/.hwf/feishu-bridge.local.json（本机，不入库；open_id 每个应用不同，所以整份放本机），例：
  {
    "default_project": "frontend/web-v1",
    "users": {"ou_xxx": "pengjh"},
    "gitlab_token_keychain": {"service": "hwf-feishu-bridge", "account": "pengjh"}
  }
  可选：gitlab_host（默认取 gitlab-inbox.config.json 的 host）、agent_account（默认 glab 当前账号）、
        label（默认 herdr-auto）、poll_seconds（默认 30）。
状态：~/.hwf/state/feishu-bridge.json。
恢复：启动、消息连接恢复后自动补读；运行时每分钟查漏。只查上次读完之后的消息，按消息 ID 去重。
电脑休眠期间不能实时收信，醒来后补收；补收会照常执行积压指令。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import fcntl
import html
import json
import os
from pathlib import Path
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote
import urllib.request
import uuid

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import gitlab_projects as GP
import poll_backoff as PB

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
CONFIG_PATH = HWF_HOME / "feishu-bridge.local.json"
INBOX_CONFIG_PATH = HWF_HOME / "gitlab-inbox.config.json"
STATE_PATH = HWF_HOME / "state" / "feishu-bridge.json"
MEDIA_DIR = HWF_HOME / "state" / "feishu-media"  # 飞书图片/文件下载的中转目录（lark-cli 只许写到当前目录下）

CMD_TIMEOUT_S = 60
TRANSFER_TIMEOUT_S = 300  # 下载/上传附件可能是几十 MB 的文件，单独放宽
SEEN_CAP = 2000
HISTORY_POLL_S = 60
HISTORY_OVERLAP_MS = 120_000  # 历史接口时间只精确到分钟，重读边界以免漏掉同一分钟的消息
STALE_THREAD_DAYS = 14
STALE_THREAD_S = STALE_THREAD_DAYS * 86400
POLL_BACKOFF_STEPS = (30, 60, 180)
HISTORY_BACKOFF_STEPS = (60, 120, 180)
HELP_COOLDOWN_S = 600
NOTE_RETRIES = 3  # 一条评论连续发送失败几次后改发 GitLab 链接
FEISHU_TEXT_CAP = 2500  # 超过就截断并附 GitLab 原文链接
CONTEXT_TEXT_CAP = 6000  # 建单时带上的话题前文总字数上限，超出只留最近的
# 秘书或话题同步搬到飞书的 GitLab 评论，首行带该评论链接。
RELAYED_NOTE_HEAD = re.compile(r"^[^\n]*?\((https?://[^\s()]+/-/(?:issues|work_items)/\d+#note_\d+)\)")
# 机器人在私聊发出的「已建 / 已关联 / 已转给」回执只作路由把手，用户引用它续聊时不重复抄进 GitLab 评论。
BRIDGE_RECEIPT_HEAD = re.compile(r"^(?:已建|已关联|已转给)\s+\[")
FOLDED = re.compile(r"<details>.*?</details>", re.S)  # 评论里折叠的全文
KIND_TAG = re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*")  # task-record 附的类别注释，飞书会原样显示故渲染前剥离
CREATE_RE = re.compile(r"^\s*(?:/需求|/issue|需求\s*[:：])\s*", re.I)
# lark-cli 把消息里的附件渲染成这些标记（见 lark-im 文档 messages-resources-download）：
#   图片：实时事件「[Image: img_xxx]」，历史记录「![Image](img_xxx)」→ 下载用 --type image
#   文件/视频/音频：「<file key="file_xxx" name="a.zip"/>」「<video key=… name=…/>」「<audio key=… duration=…/>」→ --type file
#   文件夹：「<folder key=… name=…>」里展开一层子文件（子项也是 <file …/>），文件夹标签本身只去掉不下载
IMAGE_KEY_RE = re.compile(r"\[Image: (img_[^\]\s]+)\]|!\[Image\]\((img_[^)\s]+)\)")
FILE_TAG_RE = re.compile(r"<(?:file|video|audio)\b[^>]*?\bkey=\"([^\"]+)\"[^>]*?/?>")
NAME_ATTR_RE = re.compile(r"\bname=\"([^\"]*)\"")
FOLDER_TAG_RE = re.compile(r"</?folder\b[^>]*>")
PENDING_INTENT_TTL_S = 30 * 60  # 待澄清/失败请求在这段时间内，后续消息才当作对它的补充
PENDING_INTENT_MAX_S = 24 * 3600  # 超过这么久即使点「回复」也不再承接，直接清掉
PENDING_IMAGE_S = 600  # 单独发的图片/文件在这段时间内会自动带进下一条「需求：」/「#编号」
IMAGE_HINT = "收到附件。10 分钟内接着说要做什么，或发「#编号」关联已有 issue，我会把附件一起带上。"
# 链接尾巴只吃 URL 里的 ASCII 字符，免得把紧跟的「，处理这个…」吞掉；同时支持 #123、group/repo#123 与完整 issue 链接
BIND_RE = re.compile(
    r"^\s*(?:#(\d+)|([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)|https?://\S+?/-/(?:issues|work_items)/(\d+)(?:[/?#][!-~]*)?)[\s,，。:：;；]*"
)
QUALIFIED_ISSUE_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#([1-9][0-9]*)(?![0-9])")
# 中文可紧贴任务编号；数字只用于查候选，不代表已获转告授权。
ISSUE_NUMBER_RE = re.compile(r"(?<![0-9A-Za-z_./])[1-9][0-9]*(?![0-9])")
FAILED_TEXT = "这条没处理成功，请重发。"
# 秘书自己答了某张任务的现状时附一句：答得不对或想听调度者亲口说，回复这条就能转过去。
ANSWER_FOOTER = "\n_（秘书按现有记录作答；回复这条消息可转给调度者）_"
# 白名单外的人找机器人时随机回一句（2026-11-09 用户指定前两句，其余为配套编写）
DENY_TEXTS = (
    "给钱我主人，我帮你干活",
    "我是牛马，阿巴阿巴阿巴.......",
    "牛马正在吃草，有事请找我主人",
    "牛马今日工位已满，请找我主人排队",
    "我是有主的牛马，不接私活",
    "想使唤我？先问问我主人同不同意",
    "本牛马只吃主人喂的草",
    "你 @ 我也没用，我的缰绳在主人手里",
    "对不起，你不在我的饲料名单上",
    "牛马已读，但牛马不回（除非主人发话）",
)
HELP_TEXT = (
    "用法：\n"
    "1. 直接说要做什么（也支持「需求：<要做的事>」）→ 新需求默认先分析；明确说「帮我修这个 bug」会进入修复流程\n"
    "2. 发「#123 <补充>」→ 关联已有 issue 并同步评论；私聊直接在秘书窗口跟进，群聊保留话题同步\n"
    "3. 引用任务消息或带编号说「开始修复」/「开工」即可交付，也支持 /go、/status 看进度、/new 重开会话\n"
    "4. 嫌消息多就回复 /免打扰（只在需要你处理、答复提问和交付完成时发），想看每一步就回复 /详尽\n"
    "5. 私聊窗口就是秘书：各需求的进度都会转到这里，对消息点「回复」就能回给那个需求，发「进度」看总览，问「#编号 现在什么情况」我直接答现状；"
    "已暂停的需求可发「/暂停巡检 #编号」或直接说「把 #编号 移出巡检」，发「/恢复巡检」查看或恢复，其他话直接问\n"
    "在群里每句话（包括话题里的回复）都要 @我，我才收得到"
)

HELP_WORDS = frozenset({"帮助", "用法", "/help", "help"})

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
Uploader = Callable[[str, Path], str]  # (project, 本地文件) → 可直接放进评论的 Markdown


# 飞书 IM 机器人已被移出群聊（230002）或群已解散（230019）属于永久不可达错误，不能与普通无权限（230027）混同重试。
RETIRED_CHAT_ERROR_RE = re.compile(
    r"""(?ix)
    ["']code["']\s*:\s*(?:230002|230019)\b
    | can\s+not\s+be\s+out\s+of\s+the\s+chat
    | chat\s+is\s+disbanded
    | chat\s+does\s+not\s+exist
    """
)


class BridgeError(Exception):
    pass


def is_retired_chat_error(error: BaseException) -> bool:
    return bool(RETIRED_CHAT_ERROR_RE.search(str(error)))


_EVENT_LOG_PATH: Optional[Path] = None
_EVENT_LOG_MAX_BYTES = 2 * 1024 * 1024


def append_event_log(path: Optional[Path], line: str) -> None:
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


def load_json(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(data, out, ensure_ascii=False, indent=1)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)  # 原子替换
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def lock_bridge(state_path: Path) -> Any:
    """文件句柄须保持到进程退出，防止两个桥同时消费或覆盖运行状态。"""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock = state_path.with_suffix(".lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise BridgeError("已有飞书桥运行，不能启动第二个消费者") from None
    return lock


def cap_list(items: list, cap: int = SEEN_CAP) -> list:
    return items[-cap:]


def find_attachments(text: str) -> list[dict[str, str]]:
    """按出现顺序列出消息里的附件：{key, kind: image|file, name}（图片没有文件名）。"""
    found: list[tuple[int, dict[str, str]]] = []
    for m in IMAGE_KEY_RE.finditer(text):
        found.append((m.start(), {"key": m.group(1) or m.group(2), "kind": "image", "name": ""}))
    for m in FILE_TAG_RE.finditer(text):
        name = NAME_ATTR_RE.search(m.group(0))
        found.append((m.start(), {"key": m.group(1), "kind": "file",
                                  "name": html.unescape(name.group(1)) if name else ""}))
    return [a for _, a in sorted(found, key=lambda x: x[0])]


def strip_attachments(text: str) -> str:
    return FOLDER_TAG_RE.sub("", FILE_TAG_RE.sub("", IMAGE_KEY_RE.sub("", text))).strip()


def safe_filename(name: str, fallback: str) -> str:
    """飞书里的文件名可能带路径分隔符或以点开头，落盘前只保留最后一段。"""
    name = name.replace("\\", "/").split("/")[-1].strip().lstrip(".")
    return name or fallback


class Bridge:
    help_text = HELP_TEXT  # 秘书回答「怎么用」时当材料

    def __init__(self, config: dict[str, Any], state: dict[str, Any], run: Runner = subprocess.run,
                 user_token: str = "", now: Callable[[], float] = time.time,
                 upload: Optional[Uploader] = None, media_dir: Path = MEDIA_DIR,
                 persist: Optional[Callable[[], None]] = None):
        self.cfg, self.state, self.run, self.now = config, state, run, now
        self.sleep: Callable[[float], None] = time.sleep
        self.upload = upload or self.http_upload
        self.persist = persist or (lambda: None)
        self.relay_summary: Optional[str] = None
        self.media_dir = media_dir
        self.host: str = config["gitlab_host"]
        self.project: str = config["default_project"]
        self.label: str = config.get("label", "herdr-auto")
        self.users: dict[str, str] = dict(config["users"])
        self.user_token = user_token
        self.agent: str = config.get("agent_account") or self.api("user")["username"]
        self.project_cache = GP.ProjectActivityCache()
        # 默认项目直接预标为活跃，避免单仓日常轮询多发 GET projects/<pid>。
        self.project_cache.mark(self.project, True)
        state.setdefault("threads", {})      # 话题根消息 id → {project, iid, chat_id, last_note, closed}
        state.setdefault("seen", [])         # 已处理的飞书消息 id
        state.setdefault("posted_notes", []) # 桥自己发到 GitLab 的评论 id（不再搬回飞书）
        state.setdefault("chats", {})        # chat_id → 上次看到消息的时间戳（毫秒）
        # 实时收到新消息不代表之前的历史已读完，两种进度必须分开。
        state.setdefault("history_cursors", {f"chat:{chat}": ms for chat, ms in state["chats"].items()})
        state.setdefault("history_seen", {})  # chat_id → 尚在补读窗口内的消息 ID/时间，不能被 SEEN_CAP 淘汰
        state.setdefault("help_sent", {})    # chat_id → 上次发用法说明的时间戳（秒）
        state.setdefault("group_chats", [])  # 收到过群消息的 chat_id（补漏时群里只处理 @ 机器人的）
        state.setdefault("thread_ids", {})   # 飞书话题 thread_id → threads 的键（话题里任何一条消息都带 thread_id）
        state.setdefault("pending_images", {})  # chat_id → [{mid, key, kind, name, ts}] 单独发、还没用上的图片/文件
        state.setdefault("pending_intents", {})  # 会话/用户/话题隔离的待补充需求，保留原话而非模型摘要
        state.setdefault("recent_targets", {})  # 只记用户实际交互的目标，后台播报不改变焦点
        self._secretary: Any = None
        self._bot_app_id: Optional[str] = None  # 只缓存当前 CLI 身份，不能把任意 cli_ 作者当成本机器人。
        self.delivered: Optional[dict[str, Any]] = None  # 处理当前这条消息时已代用户写进评论的 issue（project、iid）
        self.history_requested = threading.Event()
        self.next_history_poll = 0.0
        self._history_tracker = PB.PollFailureTracker(heartbeat_every=0, label="catch-up")

    log = staticmethod(log)

    @property
    def secretary(self) -> Any:
        """秘书（私聊窗口，见 secretary.py）；按需创建。"""
        if self._secretary is None:
            self._secretary = secretary_module().Secretary(self)
        return self._secretary

    def is_private_chat(self, chat: str, msg: Optional[dict[str, Any]] = None) -> bool:
        """判断消息是否属于私聊窗口（私聊不主动创建飞书话题，群聊保留话题）。"""
        if msg and msg.get("chat_type") == "group":
            return False
        return bool(chat) and chat not in self.state["group_chats"]

    def is_project_allowed(self, project: str) -> bool:
        """校验 GitLab 项目是否机器人有权限且未归档；默认项目免查。"""
        if not project:
            return False
        if project == self.project:
            return True
        return self.project_cache.is_active(project, self.api)

    def issue_ref(self, project: str, iid: int) -> str:
        return GP.format_issue_ref(project, iid, self.project)

    # ---------- 外部命令 ----------
    def sh(self, cmd: list[str], stdin: Optional[str] = None, env: Optional[dict] = None,
           cwd: Optional[Path] = None, timeout: int = CMD_TIMEOUT_S) -> str:
        # 卡住或起不来和返回非 0 一样算一次普通失败：记日志、下一轮再试，不能让常驻进程退出
        try:
            r = self.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
        except subprocess.TimeoutExpired as e:
            raise BridgeError(f"{' '.join(cmd[:4])} 超时（{timeout} 秒没返回）") from e
        except OSError as e:
            raise BridgeError(f"{' '.join(cmd[:4])} 启动失败：{e}") from e
        if r.returncode != 0:
            raise BridgeError(f"{' '.join(cmd[:4])} 失败：{(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    def api(self, path: str, method: str = "GET", fields: Optional[dict[str, str]] = None,
            as_user: bool = False, *, polling: bool = False) -> Any:
        cmd = ["glab", "api", "--hostname", self.host, "-X", method, path]
        for k, v in (fields or {}).items():
            cmd += ["-f", f"{k}={v}"]
        env = None
        if as_user:
            if not self.user_token:
                raise BridgeError("没有用户 GitLab 令牌，不能代用户发言")
            env = {**os.environ, "GITLAB_TOKEN": self.user_token}
        try:
            r = GP.run_glab_api(
                cmd,
                method=method,
                run=self.run,
                timeout=CMD_TIMEOUT_S,
                env=env,
                polling=polling,
                sleep_fn=self.sleep,
                log_fn=log,
            )
        except subprocess.TimeoutExpired as e:
            raise BridgeError(f"{' '.join(cmd[:4])} 超时（{CMD_TIMEOUT_S} 秒没返回）") from e
        except OSError as e:
            raise BridgeError(f"{' '.join(cmd[:4])} 启动失败：{e}") from e
        if r.returncode != 0:
            raise BridgeError(f"{' '.join(cmd[:4])} 失败：{(r.stderr or r.stdout).strip()[:300]}")
        out = r.stdout
        return json.loads(out) if out.strip() else None

    def lark(self, args: list[str], stdin: Optional[str] = None, cwd: Optional[Path] = None,
             timeout: int = CMD_TIMEOUT_S) -> Any:
        out = self.sh(["lark-cli", *args, "--as", "bot"], stdin=stdin, cwd=cwd, timeout=timeout)
        data = json.loads(out) if out.strip() else {}
        if isinstance(data, dict) and data.get("ok") is False:
            raise BridgeError(f"lark-cli {args[:2]} 失败：{data.get('error')}")
        return data

    def reply(self, message_id: str, markdown: str, key: Optional[str] = None, in_thread: bool = True) -> Optional[str]:
        args = ["im", "+messages-reply", "--message-id", message_id, "--markdown", "-"]
        if in_thread:
            args.insert(4, "--reply-in-thread")
        if key:
            args += ["--idempotency-key", key[:50]]
        return (self.lark(args, stdin=markdown).get("data") or {}).get("message_id")

    def http_upload(self, project: str, path: Path) -> str:
        """以用户身份把文件传到 GitLab 项目附件（glab api 不支持上传文件），返回 Markdown。"""
        if not self.user_token:
            raise BridgeError("没有用户 GitLab 令牌，不能上传附件")
        boundary = uuid.uuid4().hex
        filename = path.name.replace('"', "'")
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + \
            f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"https://{self.host}/api/v4/projects/{quote(project, safe='')}/uploads", data=body, method="POST",
            headers={"PRIVATE-TOKEN": self.user_token, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=TRANSFER_TIMEOUT_S) as r:
                return json.loads(r.read())["markdown"]
        except (OSError, ValueError, KeyError) as e:
            raise BridgeError(f"上传附件失败：{e}") from e

    def take_pending_images(self, chat: str) -> list[tuple[str, list[dict[str, str]]]]:
        """取出这个会话里 10 分钟内单独发的附件（图片或文件）。旧状态里只有图片，没有 kind。"""
        fresh = [p for p in self.state["pending_images"].pop(chat, []) if self.now() - p["ts"] <= PENDING_IMAGE_S]
        return [(p["mid"], [{"key": p["key"], "kind": p.get("kind", "image"), "name": p.get("name", "")}])
                for p in fresh]

    def recover_reply(self, msg: dict[str, Any]) -> None:
        """CLI 的紧凑消息会丢引用字段；只对已授权的指令补读原生关系，不改话题归属。"""
        if msg.get("reply_to"):
            return
        mid = msg["message_id"]
        try:
            data = self.lark(["api", "GET", f"/open-apis/im/v1/messages/{mid}"])
            item = next((m for m in (data.get("data") or {}).get("items", []) if m.get("message_id") == mid), None)
            if item is None:
                raise BridgeError("message metadata unavailable")
            msg["reply_to"] = item.get("parent_id") or ""
            msg["root_id"] = item.get("root_id") or msg.get("root_id") or ""
        except BridgeError as e:
            log(f"read reply metadata {mid} failed: {e}")
            msg["context_warning"] = "_（未能读取飞书引用关系，可能缺少上下文。）_"

    def _is_pending_reply(self, msg: dict[str, Any], quoted: str) -> bool:
        """判断引用目标是否是当前待澄清/已关闭拦截链路里的机器人提示或被拒原消息。"""
        chat = msg.get("chat_id", "")
        sender = msg.get("sender_id")
        for item in self.state["pending_intents"].values():
            if item.get("chat") != chat or item.get("sender") != sender:
                continue
            original_ids = {
                m["message_id"] for m in item.get("messages", [])
                if isinstance(m, dict) and m.get("message_id")
            }
            if quoted in (item.get("reply_ids") or ()) and quoted not in original_ids:
                return True
            if item.get("rejected_closed_url") and quoted in original_ids:
                return True
        return False

    def recover_task_reply(self, msg: dict[str, Any]) -> Optional[str]:
        """恢复可信引用的目标，不替用户决定回答、转交还是另起需求。"""
        if self.secretary.patrol_targets(msg):
            return None
        quoted = msg.get("reply_to") or ""
        if (not quoted or quoted == msg["message_id"]) and not msg.get("context_warning"):
            return None
        if quoted and self._is_pending_reply(msg, quoted):
            return None
        try:
            if not quoted:
                raise BridgeError("reply relationship unavailable")
            items = (self.lark(["im", "+messages-mget", "--message-ids", quoted,
                                "--no-reactions"]).get("data") or {}).get("messages", [])
            item = next((m for m in items if m.get("message_id") == quoted), None)
            if item is None or item.get("deleted"):
                raise BridgeError("quoted message unavailable")
            if item.get("chat_id") and item["chat_id"] != msg.get("chat_id"):
                raise BridgeError("quoted message belongs to another chat")
            content = self.clean_text(normalize_history(item))
            sender = item.get("sender") or {}
            # 普通引用仍只是背景，不改变原有讨论/建单入口。
            if not re.search(r"/-/(?:issues|work_items)/", content):
                if re.search(r"(?<![\w/])#[1-9][0-9]*\b", content):
                    msg["unresolved_task_reference"] = True
                return None
            own_bot = False
            if sender.get("sender_type") in ("app", "bot"):
                configured = self.cfg.get("bot_open_id")
                if configured:
                    own_bot = configured in (sender.get("id"), sender.get("open_bot_id"))
                else:
                    if self._bot_app_id is None:
                        identity = self.lark(["whoami"])
                        if identity.get("identity") != "bot" or identity.get("available") is not True \
                                or not identity.get("appId"):
                            raise BridgeError("current bot identity unavailable")
                        self._bot_app_id = identity["appId"]
                    own_bot = sender.get("id") == self._bot_app_id
            target = self.secretary.single_task_url(content) if own_bot else None
            if target is None and own_bot:
                patrol_urls = self.secretary.patrol_message_urls(content)
                if patrol_urls:
                    msg["patrol_target_urls"] = patrol_urls
                    return None
            if target:
                project, iid = GP.parse_issue_url(self.host, target)
                if not self.is_project_allowed(project):
                    raise BridgeError("quoted project archived or inaccessible")
                issue = self.api(f"projects/{quote(project, safe='')}/issues/{iid}")
                if not issue or issue.get("iid") != iid:
                    raise BridgeError("quoted task unavailable")
        except (BridgeError, ValueError) as e:
            log(f"recover quoted task {quoted} failed: {e}")
            target = None
        if target:
            return target
        msg["unresolved_task_reference"] = True
        return None

    def message_context(self, msg: dict[str, Any], project: str,
                        extra: Optional[list[tuple[str, list[dict[str, str]]]]] = None,
                        *, include_thread: bool = False, exclude_related: tuple[str, ...] = (),
                        upload: bool = True, full: bool = False, done: Optional[set[str]] = None,
                        covered: Optional[set[str]] = None, history_text: bool = True,
                        seen_related: Optional[set[str]] = None) -> str:
        """收集背景；分类阶段只读文字和附件标记，确定任务后才搬附件。

        full 时话题前文不截断（建单用）；covered 收集已写进前文的消息 ID；
        history_text=False 时调用方自己写追问原话，这里只补它们各自的背景；
        seen_related 跨多轮待澄清历史共享已收录的引用/原话 ID，避免同一条引用消息被重复搬运。"""
        context, context_files, seen = self.thread_context(msg, full=full) if include_thread else ("", [], set())
        done = set() if done is None else done
        seen_related = set() if seen_related is None else seen_related
        if covered is not None:
            covered.update(seen)
        seen_related.update(seen)
        seen_related.update((msg["message_id"], *exclude_related))
        history = msg.get("intent_history", [])
        seen_related.update(p["message_id"] for p in history if p.get("message_id"))
        seen_related.update(rid for rid in msg.get("intent_reply_ids", ()) if rid)
        sources = [(msg["message_id"], find_attachments(msg.get("content") or ""))] + (extra or []) + context_files
        parts = [p for p in (context, msg.get("context_warning")) if p]
        for previous in history:
            if previous["message_id"] in seen:
                # 已在话题前文里；再展开会让前文重复、同一张图重复上传
                continue
            if history_text:
                parts.append("**此前的用户原话**：\n\n" + self.clean_text(previous))
            previous_context = self.message_context(previous, project, include_thread=True, upload=upload,
                                                    full=full, done=done, covered=covered,
                                                    exclude_related=exclude_related, seen_related=seen_related)
            if previous_context:
                parts.append(previous_context)
        for related in dict.fromkeys((msg.get("reply_to") or "", msg.get("root_id") or "")):
            if not related or related in seen_related:
                continue
            seen_related.add(related)
            try:
                items = (self.lark(["im", "+messages-mget", "--message-ids", related, "--no-reactions"]).get("data") or {}).get("messages", [])
                item = next((m for m in items if m.get("message_id") == related), None)
                if item is None or item.get("deleted"):
                    raise BridgeError("quoted message unavailable")
                raw = self.clean_text(normalize_history(item))
                sources.append((related, find_attachments(raw)))
                body = strip_attachments(raw).strip()
                is_bot = (item.get("sender") or {}).get("sender_type") in ("app", "bot")
                relayed = RELAYED_NOTE_HEAD.match(body) if is_bot else None
                if relayed:
                    # 机器人搬来的 GitLab 评论，接收方能直接打开原评论，附全文只会重复。
                    parts.append(f"**引用的消息**：{relayed.group(1)}")
                elif is_bot and BRIDGE_RECEIPT_HEAD.match(body):
                    # 机器人自己的建单/关联/转交回执仅作引用路由锚点，不必抄回 GitLab 评论。
                    pass
                elif body:
                    if len(body) > CONTEXT_TEXT_CAP:
                        body = body[:CONTEXT_TEXT_CAP] + "\n（引用内容较长，后文省略。）"
                    parts.append("**引用的消息**（从飞书原样搬来）：\n\n" +
                                 "\n".join("> " + line if line else ">" for line in body.splitlines()))
            except BridgeError as e:
                log(f"read quoted message {related} failed: {e}")
                parts.append(f"_（未能读取引用消息 {related}，请补充这段上下文。）_")
        for mid, items in sources:
            for a in items:
                if a["key"] in done:
                    continue
                done.add(a["key"])
                parts.append(self.transfer(project, mid, a) if upload else
                             ("[图片]" if a["kind"] == "image" else f"[文件 {a['name'] or '未命名'}]"))
        return "\n\n".join(parts)

    def transfer(self, project: str, mid: str, a: dict[str, str]) -> str:
        """下载一个飞书附件再传到 GitLab；失败时返回一句说明，不影响建单/评论。"""
        # 每个附件一个子目录，文件按原名落盘，GitLab 里显示的就是原文件名
        workdir = self.media_dir / a["key"]
        try:
            return self.upload(project, self.download(mid, a, workdir, TRANSFER_TIMEOUT_S))
        except BridgeError as e:
            log(f"{a['kind']} {a['key']} of {mid} failed: {e}")
            what = "张图片" if a["kind"] == "image" else f"个文件{'「' + a['name'] + '」' if a['name'] else ''}"
            return f"_（有一{what}没搬过来：{e}）_"
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def download(self, mid: str, a: dict[str, str], workdir: Path, timeout: int) -> Path:
        """把一个飞书附件下载到 workdir（lark-cli 只许写到当前目录下），返回落盘路径。"""
        workdir.mkdir(parents=True, exist_ok=True)
        out = a["key"] if a["kind"] == "image" else safe_filename(a["name"], a["key"])
        data = self.lark(["im", "+messages-resources-download", "--message-id", mid, "--file-key", a["key"],
                          "--type", a["kind"], "--output", out], cwd=workdir, timeout=timeout)
        path = Path((data.get("data") or {}).get("saved_path") or "")
        return path if path.is_absolute() else workdir / path

    # ---------- 飞书 → GitLab ----------
    def handle(self, msg: dict[str, Any]) -> None:
        """处理一条飞书消息（实时事件或补漏拉到的历史，字段已统一）。"""
        mid, chat = msg["message_id"], msg.get("chat_id", "")
        pending_seen = self.state["history_seen"].setdefault(chat, {})
        already_seen = mid in self.state["seen"] or mid in pending_seen
        pending_seen[mid] = int(msg.get("create_ms") or self.now() * 1000)
        if already_seen:
            return
        self.state["seen"] = cap_list(self.state["seen"] + [mid])
        pending = list(self.state["pending_images"].get(msg.get("chat_id", ""), []))
        self.delivered = None
        self.relay_summary = None
        try:
            self.dispatch(msg)
        except Exception as e:  # 消息已记为处理过，不会自动重试，无论什么错都要让发消息的人知道
            log(f"handle {mid} failed: {e!r}")
            self.report_failure(msg, pending)

    def report_failure(self, msg: dict[str, Any], pending: list[dict[str, Any]]) -> None:
        """告诉发消息的人结果。话题已记录或评论已写进 issue 说明事情办成了，只是回帖失败，这时重发会重复。"""
        mid, chat = msg["message_id"], msg.get("chat_id", "")
        t = self.state["threads"].get(mid) or self.delivered
        if not t:  # 没办成：把单独发的附件放回去，重发时还能带上
            if pending:
                self.state["pending_images"][chat] = pending
            else:
                self.state["pending_images"].pop(chat, None)
        if msg.get("sender_type") != "user" or msg.get("sender_id") not in self.users:
            return
        private = self.is_private_chat(chat, msg)
        text = f"[#{t['iid']}]({self.issue_url(t['project'], t['iid'])}) 已收到这条消息，只是回执没发出去，不用重发。" if t else FAILED_TEXT
        if t and t.get("execution_pending"):
            hint = "请回复这条消息或带编号说「开始修复」/「开工」。" if private else "请在这条消息下回复「开始修复」或「开工」。"
            text = f"[#{t['iid']}]({self.issue_url(t['project'], t['iid'])}) 已建单，但开工指令未发送成功。不要重发需求；{hint}"
        if self.relay_summary:
            text = self.relay_summary
        # 主聊天区的引用回复也带 root_id（被引用那条），但不是话题；只有真在话题里才用话题回，否则会凭空开出一个话题
        in_thread = bool(mid in self.state["threads"] or msg.get("thread_id")
                         or msg.get("root_id") in self.state["threads"])
        try:
            reply_id = self.reply(mid, text, f"failed-{mid}", in_thread=in_thread)
            if private and t and reply_id:
                self.secretary.remember_message(reply_id, self.issue_url(t["project"], t["iid"]))
        except (BridgeError, ValueError) as e:
            log(f"tell failure of {mid} failed: {e}")

    def dispatch(self, msg: dict[str, Any]) -> None:
        mid = msg["message_id"]
        chat = msg.get("chat_id", "")
        if chat:
            self.state["history_cursors"].setdefault(
                f"chat:{chat}", self.state["chats"].get(chat, int(msg.get("create_ms") or self.now() * 1000)))
            self.state["chats"][chat] = max(int(msg.get("create_ms") or 0), self.state["chats"].get(chat, 0))
            if msg.get("chat_type") == "group" and chat not in self.state["group_chats"]:
                self.state["group_chats"].append(chat)
        if msg.get("sender_type") != "user":
            return  # 机器人（含自己）发的不处理，避免来回刷屏
        mentioned = any(map(self.is_bot_mention, msg.get("mentions") or []))
        user = self.users.get(msg.get("sender_id", ""))
        if msg.get("chat_type") == "group" and not mentioned:
            # 应用开了「获取群组中所有消息」权限后，群里每句话都会推过来；没 @ 机器人的不是对它说的，
            # 一律不回（否则会给同事回「没有使用权限」或用法说明，在群里刷屏）。2026-11-08
            return
        private = self.is_private_chat(chat, msg)
        if not user:
            # 白名单外的人不会有后续对话：本来就在话题里才留在话题内回，否则每次 @ 都会凭空开出一个话题
            self.reply(mid, random.choice(DENY_TEXTS), f"deny-{mid}", in_thread=bool(msg.get("thread_id")))
            return
        self.recover_reply(msg)
        text = self.clean_text(msg)
        if private:
            self.secretary.learn(chat)
        root, tid = msg.get("root_id") or "", msg.get("thread_id") or ""
        linked = self.state["thread_ids"].get(tid) if tid else None
        if not linked and root and root != mid and root in self.state["threads"]:
            linked = root
        if linked and self.state["threads"][linked].get("chat_id") != chat:
            linked = None
        target = self.secretary.target(msg) if private else None
        if target:
            try:
                t_proj, _ = GP.parse_issue_url(self.host, target)
                if not self.is_project_allowed(t_proj):
                    target = None
            except ValueError:
                target = None
        command_text = self.strip_images(text)
        patrol_cmd = self._parse_patrol_command(command_text)
        if patrol_cmd is not None:
            if self.handle_patrol_command(msg, patrol_cmd[0], patrol_cmd[1],
                                          linked=linked, target=target, private=private):
                return
            # 携带非编号自然语言名称（如「/暂停巡检 画布同步」）时交统一意图识别解析目标，不转发到 GitLab。
            target = target or (None if linked else self.recover_task_reply(msg))
            self.natural_entry(msg, text, user, linked=linked, target=target)
            return
        if text.startswith("/") and (linked or target):
            if linked:
                self.follow_up(linked, msg, text)
            else:
                self.secretary.relay(target, msg, text)
            return
        # 只有开头明确选另一个 issue 才分流；普通正文提到编号仍是当前话题的回复。
        c = CREATE_RE.match(command_text)
        candidate = command_text[c.end():] if c else command_text
        m = BIND_RE.match(candidate)
        rest_after_bind = candidate[m.end():].strip() if m else ""
        if m and not c and (
            self.pending_keys(msg)
            or len(set(ISSUE_NUMBER_RE.findall(command_text))) > 1
            or self._is_patrol_natural_text(rest_after_bind)
        ):
            # 补充编号、多目标句子或巡检移出/恢复诉求须走统一意图识别，不能直接绑定并向 GitLab 发评论。
            target = target or (None if linked else self.recover_task_reply(msg))
            self.natural_entry(msg, text, user, linked=linked, target=target)
            return
        bind_project: Optional[str] = None
        bind_iid: Optional[int] = None
        err_in_thread = bool(linked or msg.get("thread_id") or not private)
        if m:
            if m.group(4):
                url = next(iter(GP.find_issue_urls(m.group(0))), m.group(0).strip())
                try:
                    bind_project, bind_iid = GP.parse_issue_url(self.host, url)
                except ValueError:
                    self.reply(mid, "该链接不是当前 GitLab 实例的合法 issue 链接；这条消息未转发。",
                               f"wrong-project-{mid}", in_thread=err_in_thread)
                    return
                if not self.is_project_allowed(bind_project):
                    self.reply(mid, f"项目 {bind_project} 已归档或机器人没有权限；这条消息未转发。",
                               f"wrong-project-{mid}", in_thread=err_in_thread)
                    return
            elif m.group(2) and m.group(3):
                bind_project, bind_iid = m.group(2), int(m.group(3))
                if not self.is_project_allowed(bind_project):
                    self.reply(mid, f"项目 {bind_project} 已归档或机器人没有权限；这条消息未转发。",
                               f"wrong-project-{mid}", in_thread=err_in_thread)
                    return
            else:
                bind_iid = int(m.group(1))
            if linked:
                cur_t = self.state["threads"][linked]
                eff_proj = bind_project or cur_t["project"]
                if (eff_proj, bind_iid) != (cur_t["project"], cur_t["iid"]):
                    self.redirect_other_issue(linked, msg, bind_iid, project=bind_project or self.project)
                    return
        # 引用回复（主对话里的「回复 xxx」）不算话题，按普通消息处理；真在话题里但还没关联的，发「需求：」也认
        # 「需求：」后面紧跟已有 issue 的链接或 #编号，是让 Agent 处理那张单，关联它而不是新建
        # 图文消息可能先放附件；命令只看文字，上传仍从原始 msg 提取附件。
        if m and bind_iid is not None:
            if linked:
                self.follow_up(linked, msg, text)
                self.remember_target(msg, self.state["threads"][linked])
            else:
                rest = m.string[m.end():].strip()
                answered, status = (False, "") if c or not private else \
                    self.answer_bound_question(msg, text, bind_project, bind_iid, rest)
                if not answered:
                    self.bind(mid, chat, bind_iid, rest, user, msg, project=bind_project, status=status)
            return
        if c and (command_text[c.end():].strip() or find_attachments(text)):
            self.create(mid, chat, command_text[c.end():].strip(), user, msg.get("sender_name") or user, msg)
            return
        # 未关联话题也能直接说需求，不再要求命令前缀。
        attachments = find_attachments(text)
        if attachments and not self.strip_images(text):
            if linked:
                self.follow_up(linked, msg, text)
                return
            target = target or self.recover_task_reply(msg)
            if target:
                t_proj, t_iid = GP.parse_issue_url(self.host, target)
                issue = self.api(f"projects/{quote(t_proj, safe='')}/issues/{t_iid}")
                if issue.get("state") == "closed":
                    self.reject_closed_target(msg, t_proj, t_iid, in_thread=bool(msg.get("thread_id")))
                else:
                    self.secretary.relay(target, msg, text)
                return
            # 单独发图片/文件：记下来等下一条需求带上；提示用引用回复，不开话题，免得多出一个空话题
            self.state["pending_images"].setdefault(chat, []).extend(
                {"mid": mid, "ts": self.now(), **a} for a in attachments)
            self.reply(mid, IMAGE_HINT, f"img-hint-{mid}", in_thread=False)
            return
        if not c and command_text.strip().lower() not in HELP_WORDS:
            target = target or (None if linked else self.recover_task_reply(msg))
            if text.startswith("/"):
                if target:
                    self.secretary.relay(target, msg, text)
                else:
                    self.reply(mid, "请先用 #编号 选择任务，再发送这条指令。", f"command-target-{mid}",
                               in_thread=bool(msg.get("thread_id")))
                return
            self.natural_entry(msg, text, user, linked=linked, target=target)
            return
        if private:
            self.reply(mid, HELP_TEXT, f"help-{mid}", in_thread=False)
            return
        last = self.state["help_sent"].get(chat, 0)
        if self.now() - last >= HELP_COOLDOWN_S:
            self.state["help_sent"][chat] = self.now()
            self.reply(mid, HELP_TEXT, f"help-{mid}")

    def answer_bound_question(self, msg: dict[str, Any], text: str, project: Optional[str], iid: int,
                              rest: str) -> tuple[bool, str]:
        """私聊「#编号 + 一句话」：秘书正在跟进这张任务、且这句话只是问现状时，直接回答，不打扰调度者。
        返回 (已回答, 现状)：没回答时由调用方照旧关联并转交，现状（可能为空）附在转交回执里。"""
        rest = self.strip_images(rest)
        if not rest or rest.startswith("/"):
            return False, ""
        if project is None:
            tracked = sorted({str(item["project"]) for item in self.secretary.known_tasks().values()
                              if item.get("iid") == iid and item.get("project")})
            project = tracked[0] if len(tracked) == 1 else self.project
        url = self.issue_url(project, iid)
        if not self.secretary.is_tracking(url):
            return False, ""
        try:
            candidates = self.intent_candidates(msg, text, None)
            intent = self.classify_message(msg, text, candidates=candidates, recent=self.recent_targets(msg))
        except BridgeError as e:
            log(f"status answer for {project}#{iid} skipped: {e}")
            return False, ""
        if not intent or intent.get("issue") != iid or intent.get("action") not in ("answer", "relay") \
                or self.resolve_relay_project(iid, intent, candidates, None, None) != project:
            return False, ""
        reply = self.secretary.linkify(str(intent.get("reply") or "").strip())
        if intent["action"] == "relay":
            return False, reply
        mid = msg["message_id"]
        reply_id = self.reply(mid, reply + ANSWER_FOOTER, f"intent-{mid}", in_thread=bool(msg.get("thread_id")))
        self.secretary.remember_message(mid, url)
        self.secretary.remember_message(reply_id, url)
        self.remember_target(msg, next((c for c in candidates if c.get("iid") == iid
                                        and str(c.get("project") or self.project) == project),
                                       {"iid": iid, "project": project, "title": ""}))
        log(f"answered status of {project}#{iid} for {mid}")
        return True, ""

    @staticmethod
    def intent_scope(msg: dict[str, Any]) -> str:
        return json.dumps([msg.get("chat_id", ""), msg.get("sender_id"), msg.get("thread_id") or "main"])

    def recent_targets(self, msg: dict[str, Any]) -> list[dict]:
        scopes = self.state["recent_targets"]
        for key in list(scopes):
            scopes[key] = [item for item in scopes[key] if self.now() - item["ts"] <= 1800]
            if not scopes[key]:
                del scopes[key]
        return scopes.get(self.intent_scope(msg), [])

    def remember_target(self, msg: dict[str, Any], issue: dict) -> None:
        recent = self.recent_targets(msg)
        key = self.intent_scope(msg)
        proj = str(issue.get("project") or self.project)
        self.state["recent_targets"].pop(key, None)
        self.state["recent_targets"][key] = (
            [item for item in recent if (item.get("project") or self.project, item["iid"]) != (proj, issue["iid"])]
            + [{"iid": issue["iid"], "title": issue.get("title", ""),
                "project": proj, "ts": self.now(),
                "time": datetime.fromtimestamp(self.now()).isoformat(timespec="seconds")}]
        )[-20:]
        for old in list(self.state["recent_targets"])[:-200]:
            del self.state["recent_targets"][old]

    @staticmethod
    def _is_patrol_natural_text(text: str) -> bool:
        return any(token in (text or "") for token in secretary_module().PATROL_NATURAL_HINTS)

    def _parse_patrol_command(self, text: str) -> Optional[tuple[str, str]]:
        """识别秘书本地巡检斜杠命令：支持「/暂停巡检 ...」「/恢复巡检 ...」以及「#编号 /暂停巡检」。"""
        stripped = (text or "").strip()
        if not stripped:
            return None
        sec_mod = secretary_module()
        if stripped.startswith("/"):
            parts = stripped.split(None, 1)
            head = parts[0].lower()
            rest = parts[1].strip() if len(parts) > 1 else ""
            if head in sec_mod.PATROL_PAUSE_COMMANDS:
                return "pause", rest
            if head in sec_mod.PATROL_RESUME_COMMANDS:
                return "resume", rest
            return None
        bm = BIND_RE.match(stripped)
        if bm:
            tail = stripped[bm.end():].strip()
            if tail.startswith("/"):
                parts = tail.split(None, 1)
                head = parts[0].lower()
                rest = parts[1].strip() if len(parts) > 1 else ""
                prefix = stripped[:bm.end()].strip()
                combined = f"{prefix} {rest}".strip() if rest else prefix
                if head in sec_mod.PATROL_PAUSE_COMMANDS:
                    return "pause", combined
                if head in sec_mod.PATROL_RESUME_COMMANDS:
                    return "resume", combined
        return None

    def _resolve_command_iid_project(self, iid: int, *, private: bool, chat: str) -> tuple[Optional[str], list[str]]:
        """按当前聊天权限范围把裸编号解析成唯一项目；多项目同名编号时返回歧义列表。"""
        projs: set[str] = set()
        if private:
            for item in self.secretary.known_tasks().values():
                if item.get("iid") == iid and item.get("project"):
                    projs.add(str(item["project"]))
            for _, item in self.secretary.patrol_paused_items():
                if item.get("iid") == iid and item.get("project"):
                    projs.add(str(item["project"]))
        else:
            for item in self.state["threads"].values():
                proj = str(item.get("project") or self.project)
                if item.get("chat_id") == chat and item.get("iid") == iid and self.is_project_allowed(proj):
                    projs.add(proj)
        if len(projs) == 1:
            return next(iter(projs)), []
        if len(projs) > 1:
            return None, sorted(projs)
        return self.project, []

    def handle_patrol_command(
        self,
        msg: dict[str, Any],
        op: str,
        args_text: str,
        *,
        linked: Optional[str] = None,
        target: Optional[str] = None,
        private: bool = True,
    ) -> bool:
        """执行秘书本地巡检暂停/恢复命令；返回 False 表示参数为任务名称需转交自然语言意图解析。"""
        mid, chat = msg["message_id"], msg.get("chat_id", "")
        in_thread = bool(msg.get("thread_id"))
        sec_mod = secretary_module()
        raw_args = (args_text or "").strip()
        items: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, int]] = set()

        def add_item(project: str, iid: int) -> None:
            if (project, iid) not in seen_keys:
                seen_keys.add((project, iid))
                items.append({"op": op, "project": project, "iid": iid})

        if raw_args:
            # 依次解析完整 URL、项目路径#编号与裸编号；每类命中后剥离文本，剩余若有实质名称则交自然语言解析。
            remaining = raw_args
            for raw_url in GP.ISSUE_URL_IN_TEXT_RE.findall(raw_args):
                url = GP.canon_issue_url(raw_url)
                try:
                    proj, iid = GP.parse_issue_url(self.host, url)
                except ValueError:
                    self.reply(mid, "该链接不是当前 GitLab 实例的合法 issue 链接，巡检状态未变更。",
                               f"patrol-bad-url-{mid}", in_thread=in_thread)
                    return True
                if not self.is_project_allowed(proj):
                    self.reply(mid, f"项目 {proj} 已归档或机器人没有权限，巡检状态未变更。",
                               f"patrol-bad-proj-{mid}", in_thread=in_thread)
                    return True
                add_item(proj, iid)
                remaining = remaining.replace(raw_url, " ")
            for qm in QUALIFIED_ISSUE_RE.finditer(remaining):
                proj, iid = qm.group(1), int(qm.group(2))
                if not self.is_project_allowed(proj):
                    self.reply(mid, f"项目 {proj} 已归档或机器人没有权限，巡检状态未变更。",
                               f"patrol-bad-proj-{mid}", in_thread=in_thread)
                    return True
                add_item(proj, iid)
            remaining = QUALIFIED_ISSUE_RE.sub(" ", remaining)
            for nm in re.finditer(r"(?<![0-9A-Za-z_./])#?([1-9][0-9]*)(?![0-9A-Za-z_])", remaining):
                iid = int(nm.group(1))
                proj, ambig = self._resolve_command_iid_project(iid, private=private, chat=chat)
                if ambig:
                    self.reply(
                        mid,
                        f"多个项目都有 #{iid}（{'、'.join(ambig)}），请写明 `项目路径#{iid}` 或贴出完整链接。",
                        f"patrol-ambig-{mid}",
                        in_thread=in_thread,
                    )
                    return True
                assert proj is not None
                add_item(proj, iid)
            leftover = re.sub(r"(?<![0-9A-Za-z_./])#?[1-9][0-9]*(?![0-9A-Za-z_])", "", remaining)
            leftover = re.sub(r"[\s,，、。:：;；/]+", "", leftover)
            if not items:
                if raw_args.lower() in sec_mod.PATROL_ALL_WORDS:
                    if op == "pause":
                        if private:
                            for url, info in sorted(
                                self.secretary.state["issues"].items(),
                                key=lambda kv: (kv[1].get("project", ""), int(kv[1]["iid"])),
                            ):
                                proj = str(info.get("project") or "")
                                iid = info.get("iid")
                                if info.get("state") == "closed" or not proj or not isinstance(iid, int):
                                    continue
                                if self.is_project_allowed(proj) and not self.secretary.is_patrol_paused(url):
                                    add_item(proj, iid)
                        else:
                            for t in self.state["threads"].values():
                                proj = str(t.get("project") or self.project)
                                if t.get("chat_id") == chat and not t.get("closed") and self.is_project_allowed(proj):
                                    url = self.issue_url(proj, int(t["iid"]))
                                    if not self.secretary.is_patrol_paused(url):
                                        add_item(proj, int(t["iid"]))
                        if not items:
                            self.reply(mid, "当前没有可移出巡检的进行中任务。", f"patrol-none-{mid}", in_thread=in_thread)
                            return True
                    else:
                        if private:
                            for _, info in self.secretary.patrol_paused_items():
                                add_item(str(info["project"]), int(info["iid"]))
                        else:
                            chat_keys = {
                                (str(t.get("project") or self.project), int(t["iid"]))
                                for t in self.state["threads"].values()
                                if t.get("chat_id") == chat
                            }
                            for _, info in self.secretary.patrol_paused_items():
                                key_pair = (str(info["project"]), int(info["iid"]))
                                if key_pair in chat_keys:
                                    add_item(*key_pair)
                        if not items:
                            self.reply(mid, "当前没有已暂停巡检的任务。", f"patrol-none-{mid}", in_thread=in_thread)
                            return True
                else:
                    return False
            elif leftover:
                # 既带编号又带自然语言补充（极少见），仍按解析到的明确编号执行。
                pass
        else:
            if linked:
                t = self.state["threads"][linked]
                add_item(str(t.get("project") or self.project), int(t["iid"]))
            else:
                if not target and not self.secretary.patrol_targets(msg):
                    target = self.recover_task_reply(msg)
                if target:
                    proj, iid = GP.parse_issue_url(self.host, target)
                    add_item(proj, iid)
                else:
                    for u in self.secretary.patrol_targets(msg):
                        try:
                            proj, iid = GP.parse_issue_url(self.host, u)
                        except ValueError:
                            continue
                        add_item(proj, iid)
            if not items:
                paused_urls = [u for u, _ in self.secretary.patrol_paused_items()] if private else []
                body = (
                    (self.secretary.format_paused_list() + "\n\n" if private else "")
                    + "用法：发「/暂停巡检 #编号」或直接回复某条巡检/任务消息发「/暂停巡检」移出巡检；"
                    "发「/恢复巡检 #编号」或「/恢复巡检 全部」恢复。"
                )
                reply_id = self.reply(mid, body, f"patrol-list-{mid}", in_thread=in_thread)
                if reply_id and paused_urls:
                    self.secretary.remember_patrol_msg(reply_id, paused_urls)
                return True

        self.apply_patrol_actions(msg, items, send_reply=True)
        return True

    def apply_patrol_actions(
        self,
        msg: dict[str, Any],
        items: list[dict[str, Any]],
        *,
        send_reply: bool = True,
    ) -> list[str]:
        """执行已校验的秘书本地暂停/恢复巡检动作，不向 GitLab 写入任何评论，避免唤醒空闲或已退出调度者。"""
        sec_mod = secretary_module()
        known_tasks = self.secretary.known_tasks()
        paused_map = self.secretary.state.get("patrol_paused", {})
        lines: list[str] = []
        affected_urls: list[str] = []
        any_paused = False
        for item in items:
            op = item["op"]
            proj = str(item.get("project") or self.project)
            iid = int(item["iid"])
            url = sec_mod.canon(self.issue_url(proj, iid))
            ref = self.issue_ref(proj, iid)
            known = known_tasks.get(url) or paused_map.get(url)
            title = str((known or {}).get("title") or "")
            if op == "pause":
                if known is None:
                    try:
                        fetched = self.api(f"projects/{quote(proj, safe='')}/issues/{iid}")
                    except BridgeError:
                        lines.append(f"{ref}：没找到这张任务，未加入暂停列表。")
                        continue
                    if not fetched or fetched.get("iid") != iid:
                        lines.append(f"{ref}：没找到这张任务，未加入暂停列表。")
                        continue
                    if fetched.get("state") == "closed":
                        lines.append(f"[{ref}]({url})：已关闭，本来就不在巡检中。")
                        continue
                    title = str(fetched.get("title") or "")
                elif known.get("state") == "closed":
                    lines.append(f"[{ref}]({url})：已关闭，本来就不在巡检中。")
                    continue
                newly, entry = self.secretary.pause_patrol(url, project=proj, iid=iid, title=title)
                t_text = f" {entry['title']}" if entry.get("title") else ""
                if newly:
                    any_paused = True
                    lines.append(f"[{ref}]({url}){t_text}：已暂停移出巡检。")
                else:
                    lines.append(f"[{ref}]({url}){t_text}：本来就已暂停巡检。")
                affected_urls.append(url)
                self.remember_target(msg, {"project": proj, "iid": iid, "title": entry.get("title", "")})
            else:
                resumed, entry = self.secretary.resume_patrol(url)
                t_val = (entry or {}).get("title") or title
                t_text = f" {t_val}" if t_val else ""
                if resumed:
                    lines.append(f"[{ref}]({url}){t_text}：已恢复巡检。")
                else:
                    lines.append(f"[{ref}]({url}){t_text}：当前本来就在巡检中（未暂停）。")
                affected_urls.append(url)
                self.remember_target(msg, {"project": proj, "iid": iid, "title": t_val})
        if any_paused:
            lines.append("后续半小时巡检与空转告警不再提醒这些任务；发「/恢复巡检」或直接给任务发消息即可恢复。")
        self.persist()
        if send_reply:
            mid = msg["message_id"]
            reply_id = self.reply(
                mid,
                "\n".join(lines) or "巡检状态未变更。",
                f"patrol-act-{mid}",
                in_thread=bool(msg.get("thread_id")),
            )
            if reply_id and affected_urls:
                self.secretary.remember_patrol_msg(reply_id, affected_urls)
        return lines

    def intent_candidates(
        self,
        msg: dict[str, Any],
        text: str,
        linked_issue: Optional[int],
        linked_project: Optional[str] = None,
        *,
        extra_urls: Optional[list[str]] = None,
    ) -> list[dict]:
        """编号仅扩大只读候选，不等于转交许可；群候选绝不从私聊全量登记取。"""
        group = msg.get("chat_type") == "group" or msg.get("chat_id") in self.state["group_chats"]
        known: dict[tuple[str, int], dict] = {}
        if not group:
            for item in self.secretary.known_tasks().values():
                proj = str(item.get("project") or self.project)
                known[(proj, int(item["iid"]))] = dict(item, project=proj)
            for _, item in self.secretary.patrol_paused_items():
                proj = str(item.get("project") or self.project)
                known.setdefault((proj, int(item["iid"])), dict(item, project=proj))
        for item in self.state["threads"].values():
            if item.get("closed"):
                continue  # 已关闭话题默认不进路由候选；若用户显式点名编号或回复原消息，下方 explicit_refs 会再查回。
            proj = str(item.get("project") or self.project)
            if item.get("chat_id") == msg.get("chat_id") and self.is_project_allowed(proj):
                known[(proj, int(item["iid"]))] = dict(item, project=proj)
        for item in self.recent_targets(msg):
            proj = str(item.get("project") or self.project)
            if self.is_project_allowed(proj):
                known.setdefault((proj, int(item["iid"])), dict(item, project=proj))

        # 解析跨项目 URL 与 group/repo#iid 显式引用
        explicit_refs: set[tuple[str, int]] = set()
        for url in (extra_urls or []):
            try:
                proj, iid = GP.parse_issue_url(self.host, url)
            except ValueError:
                continue
            if self.is_project_allowed(proj):
                explicit_refs.add((proj, iid))
        for url in GP.find_issue_urls(text):
            try:
                proj, iid = GP.parse_issue_url(self.host, url)
            except ValueError:
                continue
            if self.is_project_allowed(proj):
                explicit_refs.add((proj, iid))
        for m in QUALIFIED_ISSUE_RE.finditer(text):
            proj, iid = m.group(1), int(m.group(2))
            if self.is_project_allowed(proj):
                explicit_refs.add((proj, iid))
        if linked_issue:
            explicit_refs.add((linked_project or self.project, linked_issue))

        # 裸数字只在尚未以跨项目显式引用命中时，补查默认项目
        qualified_iids = {iid for _, iid in explicit_refs}
        for n in ISSUE_NUMBER_RE.findall(text):
            iid = int(n)
            if iid not in qualified_iids:
                explicit_refs.add((self.project, iid))

        for proj, iid in explicit_refs:
            try:
                issue = self.api(f"projects/{quote(proj, safe='')}/issues/{iid}")
            except BridgeError:
                continue
            if issue and issue.get("iid") == iid:
                known[(proj, iid)] = {**issue, "project": proj}
        return [dict(item, iid=iid, project=proj) for (proj, iid), item in known.items()]

    def resolve_relay_project(
        self,
        iid: int,
        action_item: dict[str, Any],
        candidates: list[dict],
        linked_project: Optional[str],
        linked_issue: Optional[int],
        *,
        linked_projects_by_iid: Optional[dict[int, str]] = None,
    ) -> Optional[str]:
        """根据引用来源与候选任务确定唯一目标项目；跨项目同号无法唯一确定时返回 None。"""
        ref = action_item.get("reference")
        ev = str(action_item.get("evidence") or "")
        if ref == "linked":
            if linked_project and linked_issue == iid:
                return linked_project
            if linked_projects_by_iid and iid in linked_projects_by_iid:
                return linked_projects_by_iid[iid]
        for url in GP.find_issue_urls(ev):
            try:
                proj, url_iid = GP.parse_issue_url(self.host, url)
                if url_iid == iid:
                    return proj
            except ValueError:
                pass
        for m in QUALIFIED_ISSUE_RE.finditer(ev):
            if int(m.group(2)) == iid:
                return m.group(1)
        matched_projects = sorted({str(c.get("project") or self.project) for c in candidates if c.get("iid") == iid})
        if len(matched_projects) == 1:
            return matched_projects[0]
        if len(matched_projects) > 1:
            return None
        return linked_project if linked_issue == iid and linked_project else self.project

    def forget_closed_target(self, msg: dict[str, Any], project: str, iid: int) -> None:
        """实时查到任务已关闭时立即清理本地过期缓存，避免后续消息继续误匹配。"""
        url = self.issue_url(project, iid)
        if hasattr(self.secretary, "_drop_issue"):
            self.secretary._drop_issue(url)
        key = self.intent_scope(msg)
        recent_list = self.state["recent_targets"].get(key)
        if recent_list:
            kept = [item for item in recent_list if (item.get("project") or self.project, item["iid"]) != (project, iid)]
            if kept:
                self.state["recent_targets"][key] = kept
            else:
                self.state["recent_targets"].pop(key, None)

    def reject_closed_target(
        self,
        msg: dict[str, Any],
        project: str,
        iid: int,
        *,
        key: Optional[str] = None,
        previous: Optional[dict] = None,
        in_thread: bool = False,
    ) -> None:
        """拦截发往已关闭任务的消息，同时保留原话进待澄清状态，方便用户直接回复「独立新需求」或改指其他任务。"""
        self.forget_closed_target(msg, project, iid)
        mid = msg["message_id"]
        if key is None:
            matches = self.pending_keys(msg)
            key = matches[0] if len(matches) == 1 else self.intent_scope(msg)
            if previous is None and len(matches) == 1:
                previous = self.state["pending_intents"].get(key)
        ref = self.issue_ref(project, iid)
        q = f"这张任务（{ref}）已关闭，未转交。请明确要继续处理的未关闭任务，或回复「独立新需求」按原内容新建任务。"
        item = self.save_pending_intent(
            key, msg, previous, linked_issue=None, linked_project=None, status="clarify", question=q,
            rejected_closed_url=secretary_module().canon(self.issue_url(project, iid)),
        )
        self.persist()
        reply_id = self.reply(mid, q, f"closed-{mid}", in_thread=in_thread)
        if reply_id:
            item["reply_ids"].append(reply_id)

    def classify_message(self, msg: dict[str, Any], text: str, *, candidates: list[dict],
                         linked_issue: Optional[int] = None, recent: list[dict],
                         linked_issues: Optional[set[int]] = None) -> Optional[dict]:
        # 在拼装候选最近评论前先剔除收件箱已关闭旧单，避免旧单评论与标题继续污染本次意图分类。
        if hasattr(self.secretary, "_prepare_routing_candidates"):
            candidates, recent, _ = self.secretary._prepare_routing_candidates(text, candidates, linked_issue, recent)
        context = self.message_context(msg, self.project, include_thread=True, upload=False)
        if msg.get("intent_question"):
            context += "\n\n机器人上次追问（仅作背景）：\n" + msg["intent_question"]
        if msg.get("unresolved_task_reference"):
            context += "\n引用的任务无法核实；不能把它当作新需求，需追问目标。"
        if msg.get("relay_plan"):
            context += "\n\n本次转告的逐项状态（sent 已成功，不要重复；其余仍待处理）：\n" + json.dumps(
                msg["relay_plan"], ensure_ascii=False)
        paused_lines = self.secretary.paused_summary_lines(candidates=candidates)
        if paused_lines:
            context += "\n\n## 当前已暂停巡检的任务\n" + "\n".join(paused_lines)
        known_iids = {item.get("iid") for item in candidates}
        quantity = secretary_module()._INTENT._QUANTITY_SUFFIX_RE
        plain = self.strip_images(text)
        missing = list(dict.fromkeys(
            int(m.group(0)) for m in ISSUE_NUMBER_RE.finditer(plain)
            if int(m.group(0)) not in known_iids and not quantity.match(plain[m.end():])))[:5]
        if missing:
            context += ("\n\n## 未找到的编号\n原话里的数字 " + "、".join(map(str, missing))
                        + " 如果是任务编号：默认项目和秘书跟进清单里都没有这张任务。")
        facts = self.secretary.status_facts(text, candidates, linked_issue=linked_issue, recent=recent,
                                            linked_issues=linked_issues)
        if facts:
            context += "\n\n" + facts
        context += "\n\n## 机器人用法\n" + HELP_TEXT
        context += "\n\n## 候选任务最近评论\n" + "\n".join(self.secretary.recent_notes(candidates=candidates))
        kwargs: dict[str, Any] = {"candidates": candidates, "linked_issue": linked_issue, "recent": recent}
        if linked_issues:
            kwargs["linked_issues"] = linked_issues
        return self.secretary.classify_intent(text, context, **kwargs)

    @staticmethod
    def _pending_ts(item: dict) -> float:
        """待澄清请求最后一次更新的时间；升级前的旧记录没有 ts，退回最后一条用户消息的发送时间。"""
        if item.get("ts"):
            return float(item["ts"])
        last = next((m for m in reversed(item.get("messages") or []) if isinstance(m, dict)), {})
        return float(last.get("create_ms") or 0) / 1000

    def pending_keys(self, msg: dict[str, Any]) -> list[str]:
        """按存量记录的范围匹配，旧版引用 ID 作键也不影响重启后承接。"""
        now = self.now()
        pending = self.state["pending_intents"]
        for key in [k for k, item in pending.items() if now - self._pending_ts(item) > PENDING_INTENT_MAX_S]:
            del pending[key]
        scoped, direct = [], []
        for key, item in pending.items():
            if item["chat"] != msg.get("chat_id", "") or item["sender"] != msg.get("sender_id"):
                continue
            # 没点「回复」的新消息只在短时间内算作补充：隔了很久的话不能再拼到旧请求上。
            if (item.get("thread") or "") == (msg.get("thread_id") or "") \
                    and now - self._pending_ts(item) <= PENDING_INTENT_TTL_S:
                scoped.append(key)
            original_ids = {message["message_id"] for message in item["messages"]}
            if msg.get("reply_to") and msg["reply_to"] in item["reply_ids"] \
                    and msg["reply_to"] not in original_ids:
                direct.append(key)
        return direct or scoped

    def save_pending_intent(self, key: str, msg: dict, previous: Optional[dict], *,
                            linked_issue: Optional[int], status: str, question: str = "",
                            linked_project: Optional[str] = None,
                            rejected_closed_url: Optional[str] = None) -> dict:
        item = {**(previous or {}), "chat": msg.get("chat_id", ""), "sender": msg.get("sender_id"),
                "thread": msg.get("thread_id") or "", "linked_issue": linked_issue,
                "linked_project": linked_project or (previous.get("linked_project") if previous and linked_issue is not None else None),
                "status": status, "question": question, "ts": self.now(),
                "messages": (previous["messages"] if previous else []) + [dict(msg)],
                "reply_ids": list(previous["reply_ids"] if previous else [])}
        if rejected_closed_url:
            item["rejected_closed_url"] = rejected_closed_url
        elif linked_issue is not None:
            item.pop("rejected_closed_url", None)
        self.state["pending_intents"][key] = item
        return item

    def natural_entry(self, msg: dict[str, Any], text: str, user: str, *,
                      linked: Optional[str] = None, target: Optional[str] = None) -> None:
        mid, chat = msg["message_id"], msg.get("chat_id", "")
        pending = self.state["pending_intents"]
        key = self.intent_scope(msg)
        matches = self.pending_keys(msg)
        if len(matches) > 1:
            self.reply(mid, "这里还有多项未完成请求，请直接回复你想继续的那条消息。尚未新建或转交。",
                       f"pending-choice-{mid}", in_thread=bool(msg.get("thread_id")))
            return
        if matches:
            key = matches[0]
        else:
            pending.pop(key, None)  # 同一范围里剩下的只会是已过期的旧请求
        previous = pending.get(key)
        if previous and previous.get("rejected_closed_url"):
            reply_to = msg.get("reply_to") or ""
            pending_mids = set(previous.get("reply_ids") or ()) | {
                m.get("message_id") for m in (previous.get("messages") or ()) if isinstance(m, dict)
            }
            rejected_url = previous["rejected_closed_url"]
            if target and secretary_module().canon(target) == rejected_url and reply_to in pending_mids:
                # 回复「任务已关闭」提示或被拒原消息时，Feishu 的 root_id 仍会指向已关闭旧单，不能再自动绑回旧单。
                target = None
            if linked and linked in self.state["threads"]:
                t = self.state["threads"][linked]
                linked_url = secretary_module().canon(self.issue_url(str(t.get("project") or self.project), int(t["iid"])))
                if linked_url == rejected_url and (
                    reply_to in pending_mids
                    or (msg.get("thread_id") or "") == (previous.get("thread") or "")
                ):
                    linked = None
        earlier = tuple(previous["messages"]) if previous else ()
        earlier_ids = {m.get("message_id") for m in earlier if isinstance(m, dict)}
        bot_replies = tuple(
            rid for rid in (previous.get("reply_ids") or ())
            if rid and rid not in earlier_ids
        ) if previous else ()
        source = {**msg, "intent_history": previous["messages"], "intent_question": previous["question"],
                  "intent_reply_ids": bot_replies,
                  "relay_plan": previous.get("relay_plan", [])} if previous else dict(msg)
        request = text
        if previous:
            request = ("同一次待澄清请求的用户原话：\n"
                       + "\n\n".join(self.clean_text(item) for item in previous["messages"])
                       + "\n\n本次用户补充（若改变或撤销原意，以本次为准）：\n" + text)
        linked_project: Optional[str] = None
        linked_issue: Optional[int] = None
        if linked:
            linked_project = str(self.state["threads"][linked].get("project") or self.project)
            linked_issue = int(self.state["threads"][linked]["iid"])
        elif target:
            linked_project, linked_issue = GP.parse_issue_url(self.host, target)
        if linked_issue is None and previous:
            linked_issue = previous.get("linked_issue")
            linked_project = previous.get("linked_project")
        in_thread = bool(msg.get("thread_id"))
        for url in GP.find_issue_urls(text):
            try:
                u_proj, _ = GP.parse_issue_url(self.host, url)
            except ValueError:
                self.reply(mid, "该链接不是当前 GitLab 实例的合法 issue 链接，这条消息未转发。", f"wrong-project-{mid}", in_thread=in_thread)
                return
            if not self.is_project_allowed(u_proj):
                self.reply(mid, f"项目 {u_proj} 已归档或机器人没有权限，这条消息未转发。", f"wrong-project-{mid}", in_thread=in_thread)
                return
        patrol_urls = self.secretary.patrol_targets(msg) if not linked else []
        parsed_patrol: list[tuple[str, int]] = []
        for u in patrol_urls:
            try:
                parsed_patrol.append(GP.parse_issue_url(self.host, u))
            except ValueError:
                continue
        linked_issues: set[int] = set()
        linked_projects_by_iid: dict[int, str] = {}
        if linked_issue is None and len(parsed_patrol) == 1:
            linked_project, linked_issue = parsed_patrol[0]
        elif len(parsed_patrol) >= 2:
            linked_issues = {i for _, i in parsed_patrol}
            by_iid: dict[int, set[str]] = {}
            for p, i in parsed_patrol:
                by_iid.setdefault(i, set()).add(p)
            linked_projects_by_iid = {i: next(iter(ps)) for i, ps in by_iid.items() if len(ps) == 1}

        candidates = self.intent_candidates(msg, request, linked_issue, linked_project, extra_urls=patrol_urls)
        recent = self.recent_targets(msg)
        excluded_closed: set[tuple[str, int]] = set()
        target_project: Optional[str] = None
        while True:
            intent = self.classify_message(source, request, candidates=candidates, linked_issue=linked_issue,
                                           recent=recent, linked_issues=linked_issues or None)
            if intent is None:
                # 内部故障不等于用户没说清，也不能擅自转给引用里的另一张任务。
                reason = self.secretary.intent_error or "invalid_decision"
                log(f"intent failed mid={mid} reason={reason}")
                item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                linked_project=linked_project, status="failed")
                self.persist()
                reply_id = self.reply(mid, "这次消息处理失败，尚未新建或启动任务，也未新增转告。原请求已保留，请回复“重试”。",
                                      f"intent-failed-{mid}", in_thread=in_thread)
                if reply_id:
                    item["reply_ids"].append(reply_id)
                return
            if intent["action"] == "create" and source.get("unresolved_task_reference"):
                intent = {"action": "clarify", "issue": None, "mode": "analyze",
                          "reply": "没能确认引用对应哪张任务，尚未新建或转交。请写明任务编号或链接。"}
            if intent["action"] == "batch" or intent["action"] == "relay" and previous and previous.get("relay_plan"):
                if intent["action"] == "batch":
                    patrol_batch: list[dict[str, Any]] = []
                    relay_batch: list[dict[str, Any]] = []
                    for act in intent["actions"]:
                        resolved_proj = self.resolve_relay_project(
                            act["issue"], act, candidates, linked_project, linked_issue,
                            linked_projects_by_iid=linked_projects_by_iid,
                        )
                        if resolved_proj is None:
                            act_iid = act["issue"]
                            projs = "、".join(sorted({str(c.get("project") or self.project) for c in candidates if c.get("iid") == act_iid}))
                            q = f"多个项目都有 #{act_iid}（{projs}），请写明 `项目路径#{act_iid}` 或贴出完整链接。"
                            item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                            linked_project=linked_project, status="clarify", question=q)
                            self.persist()
                            reply_id = self.reply(mid, q, f"intent-ambig-{mid}", in_thread=in_thread)
                            if reply_id:
                                item["reply_ids"].append(reply_id)
                            return
                        if act["action"] in ("pause_patrol", "resume_patrol"):
                            patrol_batch.append({
                                "op": "pause" if act["action"] == "pause_patrol" else "resume",
                                "project": resolved_proj,
                                "iid": act["issue"],
                            })
                        else:
                            relay_batch.append({**act, "project": resolved_proj})
                    if patrol_batch and not relay_batch:
                        self.apply_patrol_actions(msg, patrol_batch, send_reply=True)
                        pending.pop(key, None)
                        self.persist()
                        return
                    prefix_lines = self.apply_patrol_actions(msg, patrol_batch, send_reply=False) if patrol_batch else []
                    actions = relay_batch
                else:
                    prefix_lines = []
                    old = next((item for item in previous["relay_plan"] if item["issue"] == intent["issue"]), None)
                    directive = (old["text"] + "\n\n用户补充（以本次为准）：\n" + text) if old else text
                    proj = (old.get("project") if old else None) or self.resolve_relay_project(
                        intent["issue"], intent, candidates, linked_project, linked_issue,
                        linked_projects_by_iid=linked_projects_by_iid) or self.project
                    actions = [{**intent, "text": directive, "project": proj}]
                item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                linked_project=linked_project, status="partial")
                self.deliver_relay_plan(key, source, actions, item, prefix_lines=prefix_lines)
                return
            answer_url = ""
            if intent["action"] == "answer" and intent["issue"]:
                answer_project = self.resolve_relay_project(
                    intent["issue"], intent, candidates, linked_project, linked_issue,
                    linked_projects_by_iid=linked_projects_by_iid)
                answer_url = self.issue_url(answer_project, intent["issue"]) if answer_project else ""
                if not answer_url or not self.secretary.is_tracking(answer_url):
                    # 秘书没在跟进这张任务，手里没有可靠现状：不凭评论猜，照旧交给调度者回答。
                    intent = {**intent, "action": "relay", "mode": "analyze", "reply": ""}
            action, mode, iid = intent["action"], intent["mode"], intent["issue"]
            if action in ("pause_patrol", "resume_patrol"):
                target_project = self.resolve_relay_project(
                    iid, intent, candidates, linked_project, linked_issue,
                    linked_projects_by_iid=linked_projects_by_iid,
                )
                if not target_project:
                    projs = "、".join(sorted({str(c.get("project") or self.project) for c in candidates if c.get("iid") == iid}))
                    q = f"多个项目都有 #{iid}（{projs}），请写明 `项目路径#{iid}` 或贴出完整链接。"
                    item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                    linked_project=linked_project, status="clarify", question=q)
                    self.persist()
                    reply_id = self.reply(mid, q, f"intent-ambig-{mid}", in_thread=in_thread)
                    if reply_id:
                        item["reply_ids"].append(reply_id)
                    return
                op = "pause" if action == "pause_patrol" else "resume"
                self.apply_patrol_actions(msg, [{"op": op, "project": target_project, "iid": iid}], send_reply=True)
                pending.pop(key, None)
                self.persist()
                return
            if action in ("answer", "clarify"):
                if action == "clarify":
                    item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                    linked_project=linked_project, status="clarify", question=intent["reply"])
                    self.persist()
                reply_text = self.secretary.linkify(intent["reply"]) + (ANSWER_FOOTER if answer_url else "")
                reply_id = self.reply(mid, reply_text, f"intent-{mid}", in_thread=in_thread)
                if action == "clarify":
                    if reply_id:
                        item["reply_ids"].append(reply_id)
                else:
                    pending.pop(key, None)
                    if answer_url:
                        # 回答过哪张任务就记住：用户接着对这条答复点「回复」时，能直接转给那张任务。
                        self.secretary.remember_message(reply_id, answer_url)
                        self.remember_target(msg, next(
                            (c for c in candidates if self.issue_url(str(c.get("project") or self.project), c["iid"]) == answer_url),
                            {"iid": iid, "project": GP.parse_issue_url(self.host, answer_url)[0], "title": ""}))
                return
            if action == "relay":
                target_project = self.resolve_relay_project(
                    iid, intent, candidates, linked_project, linked_issue,
                    linked_projects_by_iid=linked_projects_by_iid,
                )
                if not target_project:
                    projs = "、".join(sorted({str(c.get("project") or self.project) for c in candidates if c.get("iid") == iid}))
                    q = f"多个项目都有 #{iid}（{projs}），请写明 `项目路径#{iid}` 或贴出完整链接。"
                    item = self.save_pending_intent(key, msg, previous, linked_issue=linked_issue,
                                                    linked_project=linked_project, status="clarify", question=q)
                    self.persist()
                    reply_id = self.reply(mid, q, f"intent-ambig-{mid}", in_thread=in_thread)
                    if reply_id:
                        item["reply_ids"].append(reply_id)
                    return
                issue = self.api(f"projects/{quote(target_project, safe='')}/issues/{iid}")
                if issue.get("state") == "closed":
                    is_fuzzy_name = (
                        intent.get("reference") == "name"
                        and not (linked_issue == iid and (linked_project or self.project) == target_project)
                    )
                    if is_fuzzy_name and len(excluded_closed) < 2 and (target_project, iid) not in excluded_closed:
                        # 用户未显式点名或引用该旧单，仅因本地缓存尚未同步关单导致名称撞单：剔除后立即重判一次。
                        self.forget_closed_target(msg, target_project, iid)
                        excluded_closed.add((target_project, iid))
                        candidates = [
                            c for c in candidates
                            if (str(c.get("project") or self.project), c.get("iid")) != (target_project, iid)
                        ]
                        recent = [
                            r for r in recent
                            if (str(r.get("project") or self.project), r.get("iid")) != (target_project, iid)
                        ]
                        continue
                    self.reject_closed_target(msg, target_project, iid, key=key, previous=previous, in_thread=in_thread)
                    return
            break
        try:
            if action == "relay":
                assert target_project is not None
                if linked and (target_project, iid) == (self.state["threads"][linked]["project"], self.state["threads"][linked]["iid"]):
                    self.follow_up(linked, source, request, mode=mode)
                else:
                    self.secretary.relay(self.issue_url(target_project, iid), source, request, mode=mode,
                                         status=self.secretary.linkify(str(intent.get("reply") or "")))
            else:
                # request 是给模型看的拼接稿；正文只放用户原话，source 已附带 intent_reply_ids 过滤机器人追问/报错回执。
                self.create(mid, chat, text, user, msg.get("sender_name") or user, source, mode=mode,
                            title=intent["reply"], earlier=earlier)
        finally:
            # 写入成功即收束追问；回执失败不能让下一句重复建单或转交。
            delivered = self.state["threads"].get(mid) or self.delivered
            if delivered:
                pending.pop(key, None)
                d_proj = str(delivered.get("project") or self.project)
                issue = next(
                    (item for item in candidates if item["iid"] == delivered["iid"] and str(item.get("project") or self.project) == d_proj),
                    {"iid": delivered["iid"], "project": d_proj, "title": delivered.get("title") or self.strip_images(text)[:60]},
                )
                self.remember_target(msg, issue)

    def deliver_relay_plan(
        self,
        key: str,
        source: dict,
        actions: list[dict],
        pending: dict,
        *,
        prefix_lines: Optional[list[str]] = None,
    ) -> None:
        plan = pending.setdefault("relay_plan", [])
        by_issue = {(item.get("project") or self.project, item["issue"]): item for item in plan}
        for action in actions:
            proj = str(action.get("project") or self.project)
            iid = action["issue"]
            old = by_issue.get((proj, iid))
            if old and old["status"] in ("sent", "sending", "unknown"):
                continue
            if old:
                old.update(text=action["text"], mode=action["mode"])
            else:
                item = {"project": proj, "issue": iid, "text": action["text"], "mode": action["mode"], "status": "pending"}
                plan.append(item)
                by_issue[(proj, iid)] = item
        pending.setdefault("origin", source["message_id"])
        self.persist()
        # 附件只上传一次；续接使用已保存背景，不重复搬运。
        if "context" not in pending:
            first_proj = str(plan[0].get("project") or self.project) if plan else self.project
            pending["context"] = self.message_context(source, first_proj,
                                                       self.take_pending_images(source.get("chat_id", "")))
            self.persist()
        selected = {(str(item.get("project") or self.project), item["issue"]) for item in actions}
        for item in plan:
            proj = str(item.get("project") or self.project)
            iid = item["issue"]
            marker = f"<!-- hwf-relay:{pending['origin']}:{iid} -->"
            if item["status"] in ("sending", "unknown"):
                # 写入超时可能已成功；只核对，不盲目重发。
                item["status"] = "unknown"
                try:
                    for page in range(1, 6):
                        notes = self.api(f"projects/{quote(proj, safe='')}/issues/{iid}/notes"
                                         f"?sort=desc&per_page=100&page={page}")
                        found = next((n for n in notes if marker in (n.get("body") or "")), None)
                        if found:
                            item.update(status="sent", note_id=found["id"])
                            self.state["posted_notes"] = cap_list(self.state["posted_notes"] + [found["id"]])
                            break
                        if len(notes) < 100:
                            break
                except (BridgeError, ValueError):
                    log(f"relay reconciliation failed mid={pending['origin']} issue={proj}#{iid}")
                self.persist()
            if item["status"] != "pending" or (proj, iid) not in selected:
                continue
            try:
                issue = self.api(f"projects/{quote(proj, safe='')}/issues/{iid}")
                if issue.get("state") == "closed":
                    item["error"] = "closed"
                    continue
                body = self.secretary.relay_body(source, item["text"], mode=item["mode"],
                                                  project=proj, context=pending["context"])
                if not body:
                    item["error"] = "empty"
                    continue
                item["status"] = "sending"
                self.persist()
                note_id = self.note_as_user(proj, iid, f"@{self.agent} {body}\n\n{marker}")
                item.update(status="sent", note_id=note_id)
                if self.secretary.auto_resume_patrol(self.issue_url(proj, iid), item["text"]):
                    item["patrol_resumed"] = True
                self.remember_target(source, {**issue, "project": proj})
                self.secretary.track(self.issue_url(proj, iid), {**issue, "project": proj},
                                     last_note=note_id)
            except (BridgeError, ValueError):
                if item["status"] == "sending":
                    item["status"] = "unknown"
                item["error"] = "delivery_failed"
                log(f"relay failed mid={pending['origin']} issue={proj}#{iid} status={item['status']}")
            finally:
                self.persist()
        lines = list(prefix_lines or [])
        for item in plan:
            proj = str(item.get("project") or self.project)
            iid = item["issue"]
            label = f"[{self.issue_ref(proj, iid)}]({self.issue_url(proj, iid)})"
            resumed_note = "（已自动恢复巡检）" if item.get("patrol_resumed") else ""
            result = (f"已转交{resumed_note}" if item["status"] == "sent" else
                      "发送结果待核实，请先查看任务评论，不要重复发送" if item["status"] == "unknown" else
                      "任务已关闭，未转交" if item.get("error") == "closed" else "未转交")
            lines.append(f"{label}：{result}。")
        if any(item["status"] == "pending" for item in plan):
            lines.append("未完成项已保留，处理后可回复“重试未完成项”；已成功的不会重复发送。")
        if all(item["status"] == "sent" for item in plan):
            self.state["pending_intents"].pop(key, None)
        self.persist()
        self.relay_summary = "\n".join(lines)
        reply_id = self.reply(source["message_id"], self.relay_summary,
                              f"relay-plan-{source['message_id']}", in_thread=bool(source.get("thread_id")))
        if reply_id and key in self.state["pending_intents"]:
            pending["reply_ids"].append(reply_id)

    def clean_text(self, msg: dict[str, Any]) -> str:
        # 事件里的 content 已渲染成「@名字」，原始接口里是「@_user_1」占位符，两种都要处理；
        # 机器人在 mentions 里可能是 open_id，也可能是应用 ID（cli_ 开头）
        text = msg.get("content") or ""
        for m in msg.get("mentions") or []:
            key, name = m.get("key") or "", m.get("name") or ""
            if self.is_bot_mention(m):
                for token in (key, f"@{name}" if name else ""):
                    if token:
                        text = text.replace(token, "")
            elif key:
                text = text.replace(key, f"@{name}")
        return text.strip()

    @staticmethod
    def strip_images(text: str) -> str:
        return strip_attachments(text)

    def is_bot_mention(self, m: dict[str, Any]) -> bool:
        mid = m.get("id") or ""
        return bool(mid) and (mid == self.cfg.get("bot_open_id") or mid.startswith("cli_"))

    def note_as_user(self, project: str, iid: int, body: str) -> int:
        note = self.api(f"projects/{quote(project, safe='')}/issues/{iid}/notes", "POST",
                        {"body": body}, as_user=True)
        self.state["posted_notes"] = cap_list(self.state["posted_notes"] + [note["id"]])
        prev_title = (
            self.delivered.get("title")
            if isinstance(self.delivered, dict)
            and self.delivered.get("project") == project
            and self.delivered.get("iid") == iid
            else None
        )
        self.delivered = {"project": project, "iid": iid, **({"title": prev_title} if prev_title else {})}
        return note["id"]

    def issue_url(self, project: str, iid: int) -> str:
        return f"https://{self.host}/{project}/-/issues/{iid}"

    def link_thread(self, mid: str, key: str) -> None:
        """回帖后这条消息就在一个话题里了，记下 thread_id，之后话题里的消息都按它找到 issue。"""
        try:
            items = (self.lark(["im", "+messages-mget", "--message-ids", mid]).get("data") or {}).get("messages")
        except BridgeError as e:
            log(f"read thread of {mid} failed: {e}")
            return
        tid = (items or [{}])[0].get("thread_id")
        if tid:
            self.state["thread_ids"][tid] = key

    def thread_context(self, msg: dict[str, Any], *, full: bool = False
                       ) -> tuple[str, list[tuple[str, list[dict[str, str]]]], set[str]]:
        """收集当前指令之前的话题前文，返回已收集的消息 ID，避免与直接引用重复。"""
        tid = msg.get("thread_id") or ""
        if not tid:
            return "", [], set()
        try:
            data = self.lark(["im", "+threads-messages-list", "--thread", tid, "--order", "asc",
                              "--no-reactions", "--page-all", "--page-limit", "20" if full else "4"])
        except BridgeError as e:
            log(f"read thread context {tid} failed: {e}")
            return "", [], set()
        lines: list[tuple[str, str]] = []
        attachments: list[tuple[str, list[dict[str, str]]]] = []
        seen: set[str] = set()
        for item in (data.get("data") or {}).get("messages", []):
            m = normalize_history(item)
            if m["message_id"] == msg["message_id"]:
                break
            if m["sender_type"] != "user":
                continue
            raw = self.clean_text(m)
            found = find_attachments(raw)
            if found:
                attachments.append((m["message_id"], found))
            marks = ["[图片]" if a["kind"] == "image" else f"[文件 {a['name'] or '未命名'}]" for a in found]
            body = " ".join([strip_attachments(raw), *marks]).strip()
            if not body:
                continue
            when = (item.get("create_time") or "").strip()
            head = f"**{m['sender_name'] or m['sender_id'] or '?'}**" + (f"（{when}）" if when else "")
            lines.append((m["message_id"], "\n".join(f"> {l}" if l else ">" for l in f"{head}：{body}".splitlines())))
        if not lines:
            return "", attachments, seen
        kept: list[str] = []
        total = 0
        for mid, line in reversed(lines):
            total += len(line)
            if kept and not full and total > CONTEXT_TEXT_CAP:
                kept.append("> …更早的消息省略")
                break
            kept.append(line)
            # 只有实际保留的前文才去重；被截掉的旧消息仍可能是用户本次明确引用的对象。
            seen.add(mid)
        return "**话题里的前文**（从飞书原样搬来）：\n\n" + "\n>\n".join(reversed(kept)), attachments, seen

    def redirect_other_issue(self, linked: str, msg: dict[str, Any], iid: int, project: Optional[str] = None) -> None:
        """在已绑定话题里点名另一张 issue 时不悄悄改绑，也不把消息和附件写进错误 issue。"""
        target_project = project or self.project
        matches = [(root, t) for root, t in self.state["threads"].items()
                   if t["project"] == target_project and t["iid"] == iid and t["chat_id"] == msg["chat_id"]]
        link = ""
        if len(matches) == 1:
            root, target = matches[0]
            link = target.get("message_app_link", "")
            if not link:
                data = self.lark(["im", "+messages-mget", "--message-ids", root, "--no-reactions"])
                link = next((m.get("message_app_link", "") for m in (data.get("data") or {}).get("messages", [])
                             if m.get("message_id") == root), "")
        target_ref = self.issue_ref(target_project, iid)
        cur_thread = self.state["threads"][linked]
        cur_ref = self.issue_ref(cur_thread["project"], cur_thread["iid"])
        destination = (f"请到 [{target_ref} 的话题]({link})继续。" if link
                       else f"请回主聊天或私聊秘书发「{target_ref}」继续。")
        self.reply(msg["message_id"], f"本话题仍关联 {cur_ref}。{destination}"
                   "这条消息和附件未转发，请到目标处重新发送。", f"redirect-{msg['message_id']}")

    def create(self, mid: str, chat: str, text: str, user: str, name: str,
               msg: Optional[dict[str, Any]] = None, *, mode: str = "analyze", title: str = "",
               earlier: tuple[dict[str, Any], ...] = ()) -> None:
        private = self.is_private_chat(chat, msg)
        in_thread = (not private) or bool(msg and msg.get("thread_id"))
        # issue 正文要带上触发句之前的全部对话，不能沿用分类时的字数截断
        covered: set[str] = set()
        context = self.message_context(msg, self.project, self.take_pending_images(chat), include_thread=True,
                                       full=True, covered=covered, history_text=False) if msg else ""
        said = [self.clean_text(m) for m in earlier if m["message_id"] not in covered]
        text = "\n\n".join(x for x in (*map(self.strip_images, said), self.strip_images(text)) if x.strip()) \
            or "（见附件）"
        title = (title.strip() or text.splitlines()[0]).strip()
        title = title[:60] + ("…" if len(title) > 60 else "")
        agent_id = self.api(f"users?username={quote(self.agent)}")[0]["id"]
        footer = (
            "这里的评论会同步回飞书秘书，在私聊里引用回复或带 #编号 即可继续沟通。"
            if private else
            "在飞书话题里回复会同步成这里的评论，这里的评论也会同步回飞书。"
        )
        desc = (f"{text}\n\n{context + chr(10) + chr(10) if context else ''}"
                f"---\n来自飞书（{name}，{datetime.fromtimestamp(self.now()):%Y-%m-%d %H:%M}）。{footer}")
        issue = self.api(f"projects/{quote(self.project, safe='')}/issues", "POST", {
            "title": title, "description": desc, "labels": self.label, "assignee_id": str(agent_id)},
            as_user=True)
        iid = issue["iid"]
        url = self.issue_url(self.project, iid)
        self.delivered = {"project": self.project, "iid": iid, "title": title}
        known: Optional[dict[str, Any]] = None
        if private:
            # 私聊不再主动创建飞书话题：直接登记进秘书跟进清单，并用原消息/回执 ID 做引用路由。
            self.secretary.learn(chat)
            known = self.secretary.follow(
                url, {"project": self.project, "iid": iid, "title": title},
                last_note=0, origin_mid=mid,
            )
            self.secretary.remember_message(mid, url)
        else:
            self.state["threads"][mid] = {"project": self.project, "iid": iid, "chat_id": chat,
                                          "title": title, "last_note": 0, "closed": False,
                                          "last_active_at": int(self.now())}
        if msg:
            self.remember_target(msg, {"iid": iid, "title": title})
        if mode in ("deliver", "debug"):
            # 先记录建单，再发已有开工协议；开工失败与回执失败必须分开，避免重复建单。
            self.delivered["execution_pending"] = mode
            if not private:
                self.state["threads"][mid]["execution_pending"] = mode
            note_id = self.note_as_user(self.project, iid, self.execution_body(text, mode))
            self.delivered.pop("execution_pending", None)
            if not private:
                self.state["threads"][mid].pop("execution_pending", None)
            elif known is not None:
                known["last_note"] = max(int(known.get("last_note", 0)), note_id)
        if private:
            status = ("已发送修复开工指令（debug），后续进展会由秘书发到这里。" if mode == "debug" else
                      "已发送交付开工指令，后续进展会由秘书发到这里。" if mode == "deliver" else
                      "Agent 会先只读分析；回复这条消息或带编号说「开始修复」/「开工」即可正式交付。")
            reply_id = self.reply(mid, f"已建 [#{iid}]({url})：{title}\n{status}",
                                  f"created-{mid}", in_thread=in_thread)
            self.secretary.remember_message(reply_id, url)
        else:
            status = ("已发送修复开工指令（debug），后续进展会回到这里。" if mode == "debug" else
                      "已发送交付开工指令，后续进展会回到这里。" if mode == "deliver" else
                      "Agent 会先只读分析；在这里说「开始修复」或「开工」即可正式交付。")
            self.reply(mid, f"已建 [#{iid}]({url})：{title}\n{status}",
                       f"created-{mid}", in_thread=True)
            self.link_thread(mid, mid)
        log(f"created {self.project}#{iid} from {mid} by {user}")

    def bind(self, mid: str, chat: str, iid: int, rest: str, user: str,
             msg: Optional[dict[str, Any]] = None, *, mode: str = "analyze",
             project: Optional[str] = None, status: str = "") -> None:
        private = self.is_private_chat(chat, msg)
        in_thread = (not private) or bool(msg and msg.get("thread_id"))
        target_project = project or self.project
        issue: Optional[dict[str, Any]] = None
        if project is not None:
            if not self.is_project_allowed(target_project):
                self.reply(mid, f"项目 {target_project} 已归档或机器人没有权限，无法关联。",
                           f"bind-miss-{mid}", in_thread=in_thread)
                return
            try:
                issue = self.api(f"projects/{quote(target_project, safe='')}/issues/{iid}")
            except BridgeError:
                issue = None
        else:
            # 未指定项目名时：先查默认项目；查不到再看秘书已登记的跨项目任务是否唯一命中该编号。
            try:
                issue = self.api(f"projects/{quote(target_project, safe='')}/issues/{iid}")
            except BridgeError:
                matches = [
                    str(item["project"])
                    for item in self.secretary.known_tasks().values()
                    if item.get("iid") == iid and item.get("project") and item["project"] != self.project
                ]
                unique_projects = sorted(set(matches))
                if len(unique_projects) == 1:
                    target_project = unique_projects[0]
                    try:
                        issue = self.api(f"projects/{quote(target_project, safe='')}/issues/{iid}")
                    except BridgeError:
                        issue = None
                elif len(unique_projects) > 1:
                    projs = "、".join(unique_projects)
                    self.reply(mid, f"多个项目都有 #{iid}（{projs}），请用「项目路径#{iid}」或贴完整链接关联。",
                               f"bind-ambig-{mid}", in_thread=in_thread)
                    return
        if not issue:
            ref = self.issue_ref(target_project, iid)
            self.reply(mid, f"没找到 {ref}（如需关联其他项目，请发「项目路径#{iid}」或贴完整 issue 链接）。",
                       f"bind-miss-{mid}", in_thread=in_thread)
            return
        pid = quote(target_project, safe="")
        notes = self.api(f"projects/{pid}/issues/{iid}/notes?sort=desc&per_page=1")
        context = self.message_context(msg, target_project, self.take_pending_images(chat), include_thread=True) if msg else ""
        rest = self.strip_images(rest)
        auto_resumed = False
        posted_id: Optional[int] = None
        url = self.issue_url(target_project, iid)
        if rest or context:
            # 已有 issue 未必在收件箱跟踪范围内，@Agent 保证转交。
            body = "\n\n".join(x for x in (rest, context) if x)
            body = self.execution_body(body, mode)
            posted_id = self.note_as_user(target_project, iid, f"@{self.agent} {body}\n\n_（来自飞书）_")
            auto_resumed = self.secretary.auto_resume_patrol(url, rest or body)
        self.delivered = {"project": target_project, "iid": iid, "title": issue["title"]}
        if msg:
            self.remember_target(msg, {**issue, "project": target_project})
        ref = self.issue_ref(target_project, iid)
        resume_note = "\n已自动恢复巡检。" if auto_resumed else ""
        if private:
            # 私聊直接由秘书跟进，不新建飞书话题；跳过关联前的历史旧评论。
            self.secretary.learn(chat)
            last_note = posted_id if posted_id is not None else (notes[0]["id"] if notes else 0)
            self.secretary.follow(url, {**issue, "project": target_project}, last_note=last_note)
            self.secretary.remember_message(mid, url)
            if issue.get("state") == "closed":
                reply_text = f"已关联 [{ref}]({url})：{issue['title']}（该 issue 已关闭）。{resume_note}"
            else:
                # 带着话来关联的，要明说这句话已经转出去了，否则用户以为只做了关联又重发一遍。
                relayed = "你的话已转给调度者，它的回复会由秘书发到这里；" if posted_id is not None else "后续进展会由秘书发到这里，"
                reply_text = (f"已关联 [{ref}]({url})：{issue['title']}\n"
                              f"{relayed}回复这条消息或带编号即可继续。{resume_note}"
                              + (f"\n{status.strip()}" if status.strip() and posted_id is not None else ""))
            reply_id = self.reply(mid, reply_text, f"bound-{mid}", in_thread=in_thread)
            self.secretary.remember_message(reply_id, url)
        else:
            # 评论发出去才算关联成功：失败时要用户重发，不能留一个半截的话题
            self.state["threads"][mid] = {"project": target_project, "iid": iid, "chat_id": chat,
                                          "last_note": notes[0]["id"] if notes else 0,
                                          "title": issue["title"], "closed": issue["state"] == "closed", "bound": True,
                                          "last_active_at": int(self.now())}
            self.reply(mid, f"已关联 [{ref}]({url})：{issue['title']}\n"
                            f"之后在这个话题里回复会同步成评论，issue 里的新评论也会发到这里。{resume_note}",
                       f"bound-{mid}", in_thread=True)
            self.link_thread(mid, mid)
        log(f"bound {mid} → {target_project}#{iid} by {user}")

    @staticmethod
    def execution_body(text: str, mode: str) -> str:
        """沿用收件箱 /go 协议；原文保留，分类摘要绝不能替代授权。"""
        if mode not in ("deliver", "debug"):
            return text
        command = "/go debug" if mode == "debug" else "/go"
        return f"{command}\n\n用户原话：{text}"

    def follow_up(self, root: str, msg: dict[str, Any], text: str, *, mode: str = "analyze") -> None:
        mid = msg["message_id"]
        t = self.state["threads"][root]
        if t.get("closed"):
            if t.get("archived_stale"):
                issue = self.api(f"projects/{quote(t['project'], safe='')}/issues/{t['iid']}")
                if issue.get("state") != "closed":
                    # 仅因久未活跃停止后台轮询的话题，用户重新发言且工单仍开着时自动恢复同步。
                    t["closed"] = False
                    t.pop("archived_stale", None)
            if t.get("closed"):
                self.reply(mid, "这张 issue 已关闭，这里只保留归档。要继续请回主聊天说新的需求，或发「#编号」继续其他任务。", f"closed-{mid}")
                return
        # /go、/status、/new 这类指令要整条只有指令，收件箱才认得，所以不加尾注。
        if text.startswith("/"):
            body = text
        else:
            # 根消息已在 issue 中；仅补充本条明确回复的其他消息，不重复搬根附件。
            context = self.message_context(msg, t["project"], exclude_related=(root, msg.get("root_id") or ""))
            text = self.strip_images(text)
            body = "\n\n".join(x for x in (text, context) if x) + "\n\n_（来自飞书）_"
            body = self.execution_body(body, mode)
        if t.get("bound"):
            body = f"@{self.agent} {body}"
        self.note_as_user(t["project"], t["iid"], body)
        t["last_active_at"] = int(self.now())
        if mode in ("deliver", "debug"):
            t.pop("execution_pending", None)
        if self.secretary.auto_resume_patrol(self.issue_url(t["project"], t["iid"]), text):
            self.reply(mid, "已自动恢复该任务的巡检。", f"patrol-auto-resume-{mid}", in_thread=True)

    @staticmethod
    def _parse_gitlab_iso(raw: Any) -> Optional[float]:
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    # ---------- GitLab → 飞书 ----------
    def gitlab_poll_snapshot(self, watched: dict[str, Any]) -> GP.IssuePoll:
        targets = []
        time_floors: dict[GP.IssueRef, float] = {}
        for t in self.state["threads"].values():
            if not t.get("closed"):
                targets.append(((t["project"], t["iid"]), t.get("last_note", 0)))
        for url, item in (self.secretary.state["issues"] | watched).items():
            known = self.secretary.state["issues"].get(url) or {}
            ref = (item["project"], item["iid"])
            targets.append((ref, known.get("last_note")))
            if not item.get("standby") and not self.secretary.is_patrol_paused(url):
                since = self.secretary.standby_note_since(known)
                if since is not None:
                    time_floors[ref] = min(since, time_floors.get(ref, since))
        snapshot = GP.IssuePoll(lambda path: self.api(path, polling=True), targets, time_floors=time_floors)
        for project, err in snapshot.project_errors.items():
            log(f"GitLab issue batch failed for {project}: {err}")
        return snapshot

    def poll_gitlab(
        self, snapshot: Optional[GP.IssuePoll] = None, watched: Optional[dict[str, Any]] = None,
    ) -> None:
        watched_issues = watched if watched is not None else (
            self.secretary.watched() if self.secretary.chat else {}
        )
        if snapshot is None:
            snapshot = self.gitlab_poll_snapshot(watched_issues)
        now = self.now()
        for root, t in list(self.state["threads"].items()):
            if t.get("closed"):
                continue
            ref = (t["project"], t["iid"])
            if ref[0] in snapshot.project_errors:
                continue
            issue = snapshot.issues.get(ref)
            if issue is None:
                t["closed"] = True
                self.state["history_cursors"].pop(f"thread:{root}", None)
                log(f"closed thread {root} for missing issue: {t['project']}#{t['iid']}")
                continue
            url = GP.canon_issue_url(self.issue_url(*ref))
            private = t["chat_id"] == self.secretary.chat and t["chat_id"] not in self.state["group_chats"]
            stamp = GP.issue_stamp(issue)
            notes = []
            if not private or (
                not self.secretary.is_patrol_paused(url) and not watched_issues.get(url, {}).get("standby")
            ):
                if t.get("note_stamp") != stamp:
                    try:
                        notes = [n for n in snapshot.notes_for(ref) if n["id"] > t.get("last_note", 0)]
                    except BridgeError as err:
                        if not GP.is_gitlab_not_found_error(err):
                            raise
                        t["closed"] = True
                        self.state["history_cursors"].pop(f"thread:{root}", None)
                        continue
                if private:
                    self.secretary.forward_private_notes(t, notes, issue, watched_issues.get(url))
                if notes:
                    t["last_active_at"] = int(now)
                for n in sorted(notes, key=lambda x: x["id"]):
                    if n["id"] <= t.get("last_note", 0):
                        continue
                    if not n.get("system") and n["id"] not in self.state["posted_notes"]:
                        if not self.forward_note(root, t, n):
                            break  # 评论发送失败时保留旧签名和水位，后续按顺序重试。
                    t["last_note"] = n["id"]
                    t.pop("fails", None)
                else:
                    t["note_stamp"] = stamp
                if t.get("note_stamp") != stamp:
                    continue
            if issue["state"] == "closed":
                t["closed"] = True
                self.state["history_cursors"].pop(f"thread:{root}", None)
                if not private:
                    self.reply(root, f"#{t['iid']} 已关闭，这个话题不再同步。", f"gl-closed-{t['iid']}-{root[-12:]}")
                continue
            updated_ts = self._parse_gitlab_iso(issue.get("updated_at"))
            last_active = float(t.get("last_active_at") or updated_ts or 0)
            if last_active <= 0:
                t["last_active_at"] = int(now)
                continue
            if updated_ts is not None and updated_ts > last_active:
                last_active = updated_ts
                t["last_active_at"] = int(updated_ts)
            if not notes and (now - last_active) >= STALE_THREAD_S:
                t["closed"] = True
                t["archived_stale"] = True
                self.state["history_cursors"].pop(f"thread:{root}", None)
                log(f"archived stale thread {root} ({t['project']}#{t['iid']}) after {STALE_THREAD_DAYS}d inactivity")

    def retire_chat(self, chat: str, reason: str) -> None:
        """机器人已被移出群聊或群已解散时，摘除补读记录并关闭关联话题，避免每分钟重复刷 230002。"""
        cursors = self.state["history_cursors"]
        self.state["chats"].pop(chat, None)
        if chat in self.state["group_chats"]:
            self.state["group_chats"] = [c for c in self.state["group_chats"] if c != chat]
        cursors.pop(f"chat:{chat}", None)
        self.state["history_seen"].pop(chat, None)
        self.state["help_sent"].pop(chat, None)
        self.state["pending_images"].pop(chat, None)
        for root, thread in self.state["threads"].items():
            if thread.get("chat_id") == chat:
                thread["closed"] = True
                cursors.pop(f"thread:{root}", None)
        flat_reason = " ".join(reason.split())
        log(f"retired unreachable chat {chat}: {flat_reason[:240]}")
        self.persist()

    def forward_note(self, root: str, t: dict[str, Any], n: dict[str, Any]) -> bool:
        """把一条 GitLab 评论发到飞书话题；成功（或已放弃）返回 True。幂等键保证重试不会重复发。"""
        key = f"gl-{t['iid']}-{n['id']}"
        try:
            self.reply(root, self.render_note(t, n), key)
            return True
        except BridgeError as e:
            if is_retired_chat_error(e):
                t["closed"] = True
                if t.get("chat_id"):
                    self.retire_chat(str(t["chat_id"]), str(e))
                else:
                    log(f"closed unreachable thread {root}: {' '.join(str(e).split())[:240]}")
                    self.persist()
                return True
            t["fails"] = t.get("fails", 0) + 1
            log(f"forward #{t['iid']} note {n['id']} failed ({t['fails']}/{NOTE_RETRIES}): {e}")
            if t["fails"] < NOTE_RETRIES:
                return False
        # 连续失败多次（多半是内容飞书不收），改发一句带链接的短消息，不卡住后面的评论
        url = f"{self.issue_url(t['project'], t['iid'])}#note_{n['id']}"
        try:
            self.reply(root, f"#{t['iid']} 有一条新评论没能搬过来，请到 [GitLab]({url}) 查看。", f"{key}-link")
        except BridgeError as e:
            log(f"forward #{t['iid']} note {n['id']} link failed: {e}")
            return False
        return True

    def render_note(self, t: dict[str, Any], n: dict[str, Any]) -> str:
        body = KIND_TAG.sub("", (n.get("body") or "")).strip()
        url = f"{self.issue_url(t['project'], t['iid'])}#note_{n['id']}"
        # 飞书不认折叠标签，会把全文连同标签一起显示；这里只留摘要，全文给链接
        body = FOLDED.sub(f"[查看完整内容]({url})", body)
        if len(body) > FEISHU_TEXT_CAP:
            body = body[:FEISHU_TEXT_CAP].rstrip() + f"\n\n…内容较长，全文见 [GitLab]({url})"
        who = n.get("author", {}).get("name") or n.get("author", {}).get("username", "?")
        ref = self.issue_ref(t["project"], t["iid"])
        return f"**{who}**（[{ref}]({url})）：\n{body}"

    # ---------- 补漏 ----------
    def poll_history(self) -> None:
        """只由主循环调用；连接线程只发通知，不与实时消息并发写状态或发评论。"""
        if not self.history_requested.is_set() and self.now() < self.next_history_poll:
            return
        self.history_requested.clear()  # 补读期间再重连，通知留给下一轮，不能在结束时清掉
        try:
            self.catch_up()
        except BridgeError as error:
            if PB.is_transient_network_error(error):
                notice = self._history_tracker.record_failure(error)
                if notice:
                    log(notice)
                wait_s = PB.compute_step_backoff(
                    HISTORY_POLL_S, self._history_tracker.consecutive_failures, HISTORY_BACKOFF_STEPS
                )
                self.next_history_poll = self.now() + wait_s
                return
            self.next_history_poll = self.now() + HISTORY_POLL_S
            raise
        recovered = self._history_tracker.record_success()
        if recovered:
            log(recovered)
        self.next_history_poll = self.now() + HISTORY_POLL_S

    def catch_up(self) -> None:
        """增量补读已知聊天和未关闭话题；单聊/单话题权限失败跳过，瞬时断网立即中止本轮避免连刷几十条。"""
        until_ms = int(self.now()) * 1000
        cursors = self.state["history_cursors"]
        for chat, last_ms in list(self.state["chats"].items()):
            key = f"chat:{chat}"
            since_ms = max(cursors.setdefault(key, last_ms) - HISTORY_OVERLAP_MS, 0) // 60_000 * 60_000
            start = datetime.fromtimestamp(since_ms / 1000).astimezone().isoformat(timespec="seconds")
            end = datetime.fromtimestamp(until_ms / 1000).astimezone().isoformat(timespec="seconds")
            try:
                self.read_history(["im", "+chat-messages-list", "--chat-id", chat, "--order", "asc",
                                   "--start", start, "--end", end], chat)
            except (BridgeError, KeyError, ValueError) as e:
                if is_retired_chat_error(e):
                    self.retire_chat(chat, str(e))
                elif isinstance(e, BridgeError) and PB.is_transient_network_error(e):
                    raise
                else:
                    log(f"catch-up skip chat {chat}: {e}")
                continue
            cursors[key] = until_ms

        # 话题接口不支持时间过滤：从最新一页向前读，遇到已覆盖的时间边界就停。
        roots = [(root, t["chat_id"]) for root, t in self.state["threads"].items() if not t.get("closed")]
        for root, chat in roots:
            key = f"thread:{root}"
            since_ms = max(cursors.get(key, 0) - HISTORY_OVERLAP_MS, 0) // 60_000 * 60_000
            try:
                self.read_history(["im", "+threads-messages-list", "--thread", root, "--order", "desc"],
                                  chat, root, since_ms)
            except (BridgeError, KeyError, ValueError) as e:
                if is_retired_chat_error(e):
                    if chat:
                        self.retire_chat(chat, str(e))
                    else:
                        self.state["threads"][root]["closed"] = True
                        cursors.pop(key, None)
                        log(f"closed unreachable thread {root}: {' '.join(str(e).split())[:240]}")
                        self.persist()
                elif isinstance(e, BridgeError) and PB.is_transient_network_error(e):
                    raise
                else:
                    log(f"catch-up skip thread {root}: {e}")
                continue
            cursors[key] = until_ms

        for chat, seen in self.state["history_seen"].items():
            covered = [cursors.get(f"chat:{chat}", 0)]
            covered.extend(cursors.get(f"thread:{root}", 0) for root, cid in roots if cid == chat)
            cutoff = (min(covered) - HISTORY_OVERLAP_MS) // 60_000 * 60_000
            self.state["history_seen"][chat] = {mid: ms for mid, ms in seen.items() if ms >= cutoff}

    def read_history(self, args: list[str], chat: str, root: str = "", since_ms: int = 0) -> None:
        """逐页读取，不把分页上限当作读完；话题倒序拉取、正序处理，保持指令先后顺序。"""
        token = ""
        used_tokens: set[str] = set()
        replies: list[dict[str, Any]] = []
        while True:
            page_args = args + ["--no-reactions", "--page-size", "50"]
            if token:
                page_args += ["--page-token", token]
            data = self.lark(page_args).get("data") or {}
            reached_boundary = False
            for item in data.get("messages", []):
                msg = normalize_history(item, default_root=root)
                msg["chat_id"] = chat
                if root and 0 < msg["create_ms"] < since_ms:
                    reached_boundary = True
                    continue
                if chat in self.state["group_chats"]:
                    msg["chat_type"] = "group"
                if root:
                    replies.append(msg)
                else:
                    self.handle(msg)
            if reached_boundary or not data.get("has_more"):
                break
            token = data.get("page_token") or ""
            if not token or token in used_tokens:
                raise BridgeError("history pagination did not advance")
            used_tokens.add(token)
        for msg in reversed(replies):
            self.handle(msg)


_SECRETARY: Any = None


def secretary_module() -> Any:
    global _SECRETARY
    if _SECRETARY is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("secretary", Path(__file__).resolve().parent / "secretary.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("secretary", module)
        spec.loader.exec_module(module)
        _SECRETARY = module
    return _SECRETARY


def normalize_event(e: dict[str, Any]) -> dict[str, Any]:
    return {"message_id": e.get("message_id") or e.get("id"), "chat_id": e.get("chat_id"),
            "chat_type": e.get("chat_type"), "sender_id": e.get("sender_id"),
            "sender_name": e.get("sender_name") or "",
            "sender_type": e.get("sender_type"), "content": e.get("content") or "",
            "mentions": e.get("mentions") or [], "root_id": e.get("root_id") or "",
            "reply_to": e.get("reply_to") or e.get("parent_id") or "", "message_type": e.get("message_type") or "",
            "thread_id": e.get("thread_id") or "",
            "create_ms": int(e.get("create_time") or 0)}


def normalize_history(m: dict[str, Any], default_root: str = "") -> dict[str, Any]:
    sender = m.get("sender") or {}
    ct = m.get("create_time") or ""
    try:
        ms = int(datetime.strptime(ct, "%Y-%m-%d %H:%M").timestamp() * 1000)
    except ValueError:
        ms = int(ct) if str(ct).isdigit() else 0
    root = default_root if default_root and m.get("message_id") != default_root else (m.get("root_id") or "")
    return {"message_id": m.get("message_id"), "chat_id": m.get("chat_id"),
            "sender_id": sender.get("id"), "sender_name": sender.get("name"),
            "sender_type": "user" if sender.get("sender_type") == "user" else "bot",
            "content": m.get("content") or "", "mentions": m.get("mentions") or [],
            "root_id": root, "reply_to": m.get("parent_id") or m.get("reply_to") or "",
            "message_type": m.get("msg_type") or "", "thread_id": m.get("thread_id") or "", "create_ms": ms}


# ---------- 运行 ----------
def keychain_token(spec: Optional[dict[str, str]]) -> str:
    if os.environ.get("HWF_GITLAB_USER_TOKEN"):
        return os.environ["HWF_GITLAB_USER_TOKEN"]
    if not spec:
        return ""
    r = subprocess.run(["security", "find-generic-password", "-s", spec["service"], "-a", spec["account"], "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def load_config() -> dict[str, Any]:
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        raise BridgeError(f"缺少配置 {CONFIG_PATH}")
    cfg.setdefault("gitlab_host", (load_json(INBOX_CONFIG_PATH, {}) or {}).get("host"))
    for key in ("gitlab_host", "default_project", "users"):
        if not cfg.get(key):
            raise BridgeError(f"配置缺少 {key}")
    return cfg


CHILDREN: list[subprocess.Popen] = []


def terminate_children() -> None:
    """温和关掉 lark-cli（SIGTERM，让它清理服务端订阅），供退出信号和热重载复用。"""
    for p in CHILDREN:
        if p.poll() is None:
            p.terminate()
    for p in CHILDREN:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


def stop_children(*_: Any) -> None:
    terminate_children()
    sys.exit(0)


def watched_scripts(base_dir: Optional[Path] = None) -> tuple[Path, ...]:
    root = base_dir or Path(__file__).resolve().parent
    return tuple(root / name for name in (
        "feishu-bridge.py", "active_locks.py", "gitlab_projects.py", "secretary.py", "task_intent.py",
        "jev_client.py", "jev_gates.py", "poll_backoff.py", "role_config.py",
    ))


def snapshot_mtimes(paths: tuple[Path, ...]) -> dict[Path, int]:
    return {p: p.stat().st_mtime_ns for p in paths if p.exists()}


def reloadable_changes(baseline: dict[Path, int], paths: tuple[Path, ...]) -> list[Path]:
    """检测桥及其依赖模块是否有落盘更新；遇到语法错误暂缓重载，避免重启即崩。"""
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


def read_event_status(lines: Any, history_requested: threading.Event) -> None:
    """连接恢复只安排补读；实际补读仍在主线程执行，与消息处理共用去重状态。"""
    for line in lines:
        status = line.strip()
        log(f"lark: {status}")
        if (status == "[source] feishu-websocket: connected"
                or status == "[event] ready event_key=im.message.receive_v1"):
            history_requested.set()


def consume_events(out: "queue.Queue[dict]", history_requested: threading.Event) -> None:
    """常驻 lark-cli event consume；stdin 保持不关（关了它会退出），挂了就退避重启。"""
    backoff = 5
    while True:
        CHILDREN[:] = [c for c in CHILDREN if c.poll() is None]
        p = subprocess.Popen(["lark-cli", "event", "consume", "im.message.receive_v1", "--as", "bot"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        CHILDREN.append(p)
        threading.Thread(target=read_event_status, args=(p.stderr, history_requested), daemon=True).start()
        for line in p.stdout:  # type: ignore[union-attr]
            line = line.strip()
            if line:
                try:
                    out.put(json.loads(line))
                    backoff = 5
                except ValueError:
                    log(f"bad event line: {line[:200]}")
        log(f"lark-cli event consume exited rc={p.wait()}, restart in {backoff}s")
        time.sleep(backoff)
        backoff = min(backoff * 2, 300)


def main(argv: Optional[list[str]] = None) -> int:
    global _EVENT_LOG_PATH
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="检查配置、令牌与飞书机器人后退出")
    args = ap.parse_args(argv)
    try:
        cfg = load_config()
        # --check 不抢占锁；常驻桥必须先拿锁，再读取运行状态。
        consumer_lock = lock_bridge(STATE_PATH) if not args.check else None
        token = keychain_token(cfg.get("gitlab_token_keychain"))
        state = load_json(STATE_PATH, {})
        bridge = Bridge(cfg, state, user_token=token, persist=lambda: save_json(STATE_PATH, state))
        bot = bridge.lark(["api", "GET", "/open-apis/bot/v3/info"])
        cfg.setdefault("bot_open_id", (bot.get("data") or {}).get("open_id"))
        who = bridge.api("user", as_user=True)["username"] if token else None
    except BridgeError as e:
        print(f"失败：{e}", file=sys.stderr)
        return 1
    print(f"GitLab {cfg['gitlab_host']}，新 issue 建在 {cfg['default_project']}，指派给 {bridge.agent}；"
          f"代你发言的账号：{who or '（未配置令牌）'}；机器人：{(bot.get('data') or {}).get('app_name')}")
    if who and who not in bridge.users.values():
        print(f"注意：令牌账号 {who} 不在 users 白名单的 GitLab 账号里", file=sys.stderr)
    if args.check:
        return 0 if who else 1
    if not who:
        print("没有用户 GitLab 令牌，见脚本开头说明", file=sys.stderr)
        return 1
    _EVENT_LOG_PATH = STATE_PATH.parent / "feishu-bridge-events.log"
    signal.signal(signal.SIGTERM, stop_children)
    signal.signal(signal.SIGINT, stop_children)
    events: "queue.Queue[dict]" = queue.Queue()
    threading.Thread(target=consume_events, args=(events, bridge.history_requested), daemon=True).start()
    # 搬附件用的中转目录正常情况下用完即删；上次被强杀可能留下半截文件，启动时清空
    shutil.rmtree(MEDIA_DIR, ignore_errors=True)
    try:
        bridge.poll_history()
    except BridgeError as e:
        log(f"catch-up failed: {e}")
    save_json(STATE_PATH, state)
    watched = watched_scripts()
    baseline = snapshot_mtimes(watched)
    poll = int(cfg.get("poll_seconds", 30))
    next_poll = 0.0
    poll_tracker = PB.PollFailureTracker(heartbeat_every=0, label="poll")
    while True:
        try:
            e = events.get(timeout=1)
            bridge.handle(normalize_event(e))
            save_json(STATE_PATH, state)
        except queue.Empty:
            pass
        except (BridgeError, KeyError, ValueError) as err:
            log(f"handle failed: {err}")
            save_json(STATE_PATH, state)
        try:
            bridge.poll_history()
        except (BridgeError, KeyError, ValueError) as err:
            log(f"catch-up failed: {err}")
        if time.time() >= next_poll:
            poll_err: Optional[BaseException] = None
            snapshot = None
            watched_issues: dict[str, Any] = {}
            try:
                watched_issues = bridge.secretary.watched() if bridge.secretary.chat else {}
                snapshot = bridge.gitlab_poll_snapshot(watched_issues)
                bridge.poll_gitlab(snapshot, watched_issues)
            except (BridgeError, KeyError, ValueError) as err:
                poll_err = err
            # 批量读取失败时，秘书等下一轮再读，避免请求立即翻倍。
            if snapshot is not None and (poll_err is None or not PB.is_transient_network_error(poll_err)):
                try:
                    bridge.secretary.poll(snapshot=snapshot, watched=watched_issues)
                except Exception as err:  # 秘书出错不能拖垮桥本身
                    if PB.is_transient_network_error(err):
                        poll_err = err
                    else:
                        log(f"secretary failed: {err!r}")
                if poll_err is None or not PB.is_transient_network_error(poll_err):
                    try:
                        bridge.secretary.patrol()
                    except Exception as err:
                        if PB.is_transient_network_error(err):
                            poll_err = err
                        else:
                            log(f"secretary patrol failed: {err!r}")
            if poll_err is not None:
                notice = poll_tracker.record_failure(poll_err)
                if notice:
                    log(notice)
                wait_s = (
                    PB.compute_step_backoff(poll, poll_tracker.consecutive_failures, POLL_BACKOFF_STEPS)
                    if PB.is_transient_network_error(poll_err)
                    else poll
                )
                next_poll = time.time() + wait_s
            else:
                recovered = poll_tracker.record_success()
                if recovered:
                    log(recovered)
                next_poll = time.time() + poll
            save_json(STATE_PATH, state)
            if events.empty():
                changed = reloadable_changes(baseline, watched)
                if changed:
                    names = ", ".join(p.name for p in changed)
                    log(f"reloading feishu-bridge after code update: {names}")
                    terminate_children()
                    if consumer_lock is not None:
                        consumer_lock.close()
                    os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
