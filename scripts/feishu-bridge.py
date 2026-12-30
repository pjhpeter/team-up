#!/usr/bin/env python3
"""飞书桥：把飞书对话和 GitLab issue 双向同步，Agent 团队仍只认 GitLab。"""

import argparse, fcntl, html, json, os, queue, random, re, shutil, signal
import subprocess, sys, threading, time, urllib.request, uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import gitlab_projects as GP, poll_backoff as PB
from hwf_core.io import (
    BoundedListIndex, append_event_log as _hwf_log, atomic_write_text,
    iso_local, load_script, parse_iso_ts, read_keychain,
    reloadable_changes as _core_reloadable_changes, snapshot_mtimes,
)
from hwf_core.version import runtime_version_display

_REPO_ROOT = Path(__file__).resolve().parents[1]
HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
CONFIG_PATH, INBOX_CONFIG_PATH = HWF_HOME / "feishu-bridge.local.json", HWF_HOME / "gitlab-inbox.config.json"
STATE_PATH, MEDIA_DIR = HWF_HOME / "state" / "feishu-bridge.json", HWF_HOME / "state" / "feishu-media"
CMD_TIMEOUT_S, SEEN_CAP, STALE_THREAD_DAYS = 60, 2000, 14
NOTE_RETRIES, CONTEXT_TEXT_CAP = 3, 6000
PENDING_INTENT_TTL_S, PENDING_INTENT_MAX_S = 1800, 86400
RECALL_WATCH_S, RECALL_POLL_S = 180, 5
_RECALL_NOTE_TAG = "_（来自飞书撤回同步）_"
_RELAY_HEAD = re.compile(r"^[^\n]*?\((https?://[^\s()]+/-/(?:issues|work_items)/\d+#note_\d+)\)")
_RCPT_HEAD, _FOLD = re.compile(r"^(?:已建|已关联|已在跟进|已转给)\s+\["), re.compile(r"<details>.*?</details>", re.S)
_CRE_RE = re.compile(r"^\s*(?:/需求|/issue|需求\s*[:：])\s*", re.I)
_IMG_RE = re.compile(r"\[Image: (img_[^\]\s]+)\]|!\[Image\]\((img_[^)\s]+)\)")
_FILE_RE = re.compile(r'<(?P<t>file|video|audio)\b[^>]*?\bkey="([^"]+)"[^>]*?/?>')
_NAME_RE, _FLD_RE = re.compile(r'\bname="([^"]*)"'), re.compile(r"</?folder\b[^>]*>")
_BIND_RE = re.compile(
    r"^\s*(?:#(\d+)|([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)"
    r"|https?://\S+?/-/(?:issues|work_items)/(\d+)(?:[/?#][!-~]*)?)[\s,，。:：;；]*"
)
_QUAL_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#([1-9][0-9]*)(?![0-9])")
_INUM_RE = re.compile(r"(?<![0-9A-Za-z_./])[1-9][0-9]*(?![0-9])")
_CIID_RE = re.compile(r"(?<![0-9A-Za-z_./])#?([1-9][0-9]*)(?![0-9A-Za-z_])")
_RET_RE = re.compile(
    r'(?ix)["\']code["\']\s*:\s*(?:230002|230019)\b'
    r"|can\s+not\s+be\s+out\s+of\s+the\s+chat|chat\s+is\s+disbanded|chat\s+does\s+not\s+exist"
)
_WITHDRAWN_RE = re.compile(r'(?ix)["\']code["\']\s*:\s*230011\b|message\s+was\s+withdrawn')
_FILE_GONE_RE = re.compile(r'(?ix)["\']code["\']\s*:\s*234003\b|file\s+not\s+in\s+msg')
_IMG_HINT = "收到附件。10 分钟内接着说要做什么，或发「#编号」关联已有 issue，我会把附件一起带上。"
FAILED_TEXT = "这条没处理成功，请重发。"
_ANS_FT = "\n_（秘书按现有记录作答；回复这条消息可转给调度者）_"
DENY_TEXTS = (
    "给钱我主人，我帮你干活", "我是有主的牛马，不接私活", "牛马工位已满，请找主人排队",
    "本牛马只吃主人喂的草", "缰绳在主人手里，@我没用", "你不在我的饲料名单上",
    "想使唤我？先向主人交草料", "非主人指令一律装死", "主人没点头，我一动不动", "私活免谈，找我主人去",
)
_HELP_BODY = (
    "我可以帮你管 GitLab 研发任务、跟进巡检、读写共用长期记忆，也能直接拉起本机 Agent 干活或做双脑讨论。\n\n"
    "【1. 提需求 & 跟进 GitLab 任务】\n"
    "- 直接说要做什么（或「需求：<内容>」）→ 建单并默认先只读分析；明确说「修 bug」进入修复\n"
    "- 发 `#123 <补充>`、`项目#123` 或贴 issue 链接 → 关联并同步评论\n"
    "- 常用任务指令：`/go`（开工）、`/go 极简`、`/go debug`、`/status`、`/new`、`/免打扰`、`/详尽`\n"
    "- 重开已关单：直接说「重新打开 #123」（可附带新问题直接转交）\n\n"
    "【2. 私聊智能秘书 & 巡检控制】\n"
    "- 直接自然对话：问进度、批量传话、设临时静音（如「停止巡查到明早9点」）或读写长期记忆（如「记住：……」「查一下 XX 记忆」）\n"
    "- 巡检指令：`/暂停巡检 #编号`、`/恢复巡检 [#编号|全部]`、`/取消跟踪 #编号`（彻底移出，不关 issue）\n\n"
    "【3. 私聊直连本机 Agent（不建单、不走交付流程）】\n"
    "- 轻量修改/运维/问答：`/agent <工作区> <指令>` 或直接 `/agent <任意消息>`\n"
    "- 跨模型建议/方案讨论：`/agent @discuss [工作区] <议题>`（或直接说「在 XX 开个建议讨论聊聊 …」；默认 2 人讨论，需要多人讨论时可直接要求加角色/视角，用完自动清窗格）\n"
    "- 会话管理：`/agent 列表`、`/agent 查看 [会话ID]`、`/agent 清空 [会话ID]`、`/agent 关闭 <会话ID|全部>`（引用直连消息可续聊，回 `/clear` 原地清空上下文）\n\n"
    "【提示】随时发 `/help` 查看本说明；群聊每句话（含话题内）都要 `@我`。"
)


def format_help_text(version=None, *, root=None) -> str:
    ver = str(version).strip() if version else runtime_version_display(root or _REPO_ROOT)
    return f"team-up 当前版本：{ver}\n\n{_HELP_BODY}"


HELP_TEXT = format_help_text(root=_REPO_ROOT)
_HELP_CMDS = frozenset({"/help", "/帮助"})
_HELP_W = frozenset("帮助 用法 /help /帮助 help".split())
_ELOG, _DCACHE, _SEC, _SA, _DA, CHILDREN = None, {}, None, None, None, []


class BridgeError(Exception):
    pass


class RecalledMessageError(BridgeError):
    pass


def _req(c, m):
    if not c:
        raise BridgeError(m)


def _try(fn, d=None):
    with suppress(Exception):
        return fn()
    return d


is_retired_chat_error = lambda e: bool(_RET_RE.search(str(e)))
is_withdrawn_error = lambda e: bool(_WITHDRAWN_RE.search(str(e)))
is_file_not_in_msg_error = lambda e: bool(_FILE_GONE_RE.search(str(e)))
load_json = lambda p, d: json.loads(p.read_text()) if p.exists() else d
save_json = lambda p, d: atomic_write_text(p, json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n")
strip_attachments = lambda t: _FLD_RE.sub("", _FILE_RE.sub("", _IMG_RE.sub("", t))).strip()
safe_filename = lambda n, fb: n.replace("\\", "/").split("/")[-1].strip().lstrip(".") or fb
_atag = lambda a: "[图片]" if a["kind"] == "image" else f"[文件 {a['name'] or '未命名'}]"
_qlines = lambda s: "\n".join(f"> {l}" if l else ">" for l in s.splitlines())
_ip = lambda p, tail="": f"projects/{quote(p, safe='')}/issues{tail}"
_fname = lambda s: html.unescape(m.group(1)) if (m := _NAME_RE.search(s)) else ""


def log(msg):
    ln = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
    print(ln, flush=True)
    _ELOG is not None and _try(lambda: _hwf_log(_ELOG, " ".join(ln.splitlines()), max_bytes=2097152, keep_bytes=1048576))


def lock_bridge(sp):
    sp.parent.mkdir(parents=True, exist_ok=True)
    lk = sp.with_suffix(".lock").open("a")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lk.close()
        raise BridgeError("已有飞书桥运行，不能启动第二个消费者") from None
    return lk


def find_attachments(text):
    return [a for _, a in sorted([
        *((m.start(), {"key": m.group(1) or m.group(2), "kind": "image", "name": ""}) for m in _IMG_RE.finditer(text)),
        *((m.start(), {"key": m.group(2), "kind": "file", "name": _fname(m.group(0))}) for m in _FILE_RE.finditer(text)),
    ], key=lambda x: x[0])]


def _fms(ct):
    if isinstance(ct, str) and len(ct) >= 16 and ct[4] == "-" and ct[7] == "-" and ct[10] == " " and ct[13] == ":":
        if (b := _DCACHE.get(d := ct[:10])) is None:
            if (b := _try(lambda: datetime.fromisoformat(f"{d}T00:00:00").timestamp())) is None:
                return 0
            len(_DCACHE) > 256 and _DCACHE.clear()
            _DCACHE[d] = b
        return _try(lambda: int((b + int(ct[11:13]) * 3600 + int(ct[14:16]) * 60 + (int(ct[17:19]) if len(ct) >= 19 and ct[16] == ":" else 0)) * 1000), 0)
    return int(ct) if str(ct or "").isdigit() else 0


class Bridge:
    help_text, log, strip_images = HELP_TEXT, staticmethod(log), staticmethod(strip_attachments)
    current_help_text = staticmethod(lambda: format_help_text(root=_REPO_ROOT))
    find_attachments = staticmethod(find_attachments)
    intent_scope = staticmethod(
        lambda m: json.dumps([m.get("chat_id", ""), m.get("sender_id"), m.get("thread_id") or "main"])
    )
    execution_body = staticmethod(
        lambda t, m: f"{'/go debug' if m == 'debug' else '/go'}\n\n用户原话：{t}" if m in ("deliver", "debug") else t
    )
    _pj = lambda self, it: str((it or {}).get("project") or self.project)
    is_private_chat = lambda self, c, m=None: (
        False if (m and m.get("chat_type") == "group") else (bool(c) and c not in self.state["group_chats"])
    )
    is_project_allowed = lambda self, p: bool(p) and (p == self.project or self.project_cache.is_active(p, self.api))
    issue_ref = lambda self, p, i: GP.format_issue_ref(p, i, self.project)
    issue_url = lambda self, p, i: f"https://{self.host}/{p}/-/issues/{i}"
    _rtgt = lambda self, m, lk, tg: tg or (None if lk else self.recover_task_reply(m))
    _purl = lambda self, u: _try(lambda: GP.parse_issue_url(self.host, u))
    _tapi = lambda self, p: _try(lambda: self.api(p))
    _r = lambda self, mid, tx, k, th=False: self.reply(mid, tx, f"{k}-{mid}", in_thread=th)

    @staticmethod
    def _pending_ts(it):
        if it.get("ts"):
            return float(it["ts"])
        last = next((m for m in reversed(it.get("messages") or ()) if isinstance(m, dict)), {})
        return float(last.get("create_ms") or 0) / 1000

    def _mget_many(self, mids):
        ids, out = list(dict.fromkeys(m for m in mids if m)), {}
        for i in range(0, len(ids), 50):
            batch = ids[i:i + 50]
            its = (self.lark(["im", "+messages-mget", "--message-ids", ",".join(batch), "--no-reactions"]).get("data") or {}).get("messages", ())
            for it in its:
                if mid := it.get("message_id"):
                    out[mid] = it
        return out

    def _mget(self, mid):
        return self._mget_many([mid]).get(mid)

    def _try_mget_many(self, mids):
        return _try(lambda: self._mget_many(mids), {}) or {}

    def is_recalled(self, mid):
        if not mid:
            return False
        try:
            it = self._mget(mid)
        except BridgeError as e:
            return is_withdrawn_error(e)
        return bool(it and it.get("deleted"))

    def ensure_not_recalled(self, mid):
        if mid and self.is_recalled(mid):
            raise RecalledMessageError(f"message {mid} was recalled")

    def take_pending_images(self, c):
        now = self.now()
        alive = [p for p in self.state["pending_images"].pop(c, []) if now - p["ts"] <= 600]
        if not alive:
            return []
        meta = _try(lambda: self._mget_many([p["mid"] for p in alive]), {}) or {}
        return [
            (p["mid"], [{"key": p["key"], "kind": p.get("kind", "image"), "name": p.get("name", "")}])
            for p in alive if not (meta.get(p["mid"]) or {}).get("deleted")]

    def is_bot_mention(self, m):
        mid, c = str(m.get("id") or ""), self.cfg
        ids = (c.get("bot_open_id"), c.get("bot_app_id"), c.get("app_id"), getattr(self, "_bot_app_id", None))
        return bool(mid) and mid in {v for v in ids if v}

    def __init__(self, config, state, run=subprocess.run, user_token="", now=time.time,
                 upload=None, media_dir=MEDIA_DIR, persist=None):
        [state.setdefault(k, {}) for k in (
            "threads", "chats", "history_seen", "help_sent", "thread_ids",
            "pending_images", "pending_intents", "recent_targets", "recent_deliveries", "secretary_chat",
            "direct_sessions", "direct_msgs")]
        [state.setdefault(k, []) for k in ("seen", "posted_notes", "group_chats")]
        state.setdefault("history_cursors", {f"chat:{c}": ms for c, ms in state["chats"].items()})
        pc = GP.ProjectActivityCache()
        pc.mark(config["default_project"], True)
        self.__dict__.update(
            cfg=config, state=state, run=run, now=now, sleep=time.sleep, log=log, upload=upload or self.http_upload,
            persist=persist or (lambda: None), media_dir=media_dir, relay_summary=None, _secretary=None, _agent=None,
            _direct_agents=None, _bot_app_id=None, delivered=None, _current_mid="", host=config["gitlab_host"],
            project=config["default_project"], label=config.get("label", "herdr-auto"), users=dict(config["users"]),
            user_token=user_token, project_cache=pc, _seen_idx=BoundedListIndex(state["seen"], SEEN_CAP),
            _posted_idx=BoundedListIndex(state["posted_notes"], SEEN_CAP),
            history_requested=threading.Event(), next_history_poll=0.0, next_recall_poll=0.0,
            _history_tracker=PB.PollFailureTracker(heartbeat_every=0, label="catch-up"))
        self.agent = config.get("agent_account") or self.api("user")["username"]

    @property
    def secretary(self):
        if self._secretary is None:
            self._secretary = secretary_module().Secretary(self, home=HWF_HOME)
        return self._secretary

    @property
    def agent_runner(self):
        if self._agent is None:
            self._agent = secretary_agent_module().SecretaryAgent(self)
        return self._agent

    @property
    def direct_agents(self):
        if self._direct_agents is None:
            home = getattr(self._secretary, "home", HWF_HOME) if self._secretary is not None else HWF_HOME
            self._direct_agents = direct_agent_module().DirectAgentManager(self, home=home)
        return self._direct_agents

    def poll_direct_sessions(self, *, force=False):
        if not self.state.get("direct_sessions"):
            return 0
        return self.direct_agents.poll(force=force)

    def _exec(self, cmd, fn, timeout=CMD_TIMEOUT_S):
        pfx = " ".join(cmd[:4])
        try:
            r = fn()
        except subprocess.TimeoutExpired as e:
            raise BridgeError(f"{pfx} 超时（{timeout} 秒没返回）") from e
        except OSError as e:
            raise BridgeError(f"{pfx} 启动失败：{e}") from e
        _req(r.returncode == 0, f"{pfx} 失败：{(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    def sh(self, cmd, stdin=None, env=None, cwd=None, timeout=CMD_TIMEOUT_S):
        return self._exec(
            cmd, lambda: self.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd),
            timeout)

    def api(self, path, method="GET", fields=None, as_user=False, *, polling=False):
        cmd = ["glab", "api", "--hostname", self.host, "-X", method, path,
               *(x for k, v in (fields or {}).items() for x in ("-f", f"{k}={v}"))]
        env = None
        if as_user:
            _req(bool(self.user_token), "没有用户 GitLab 令牌，不能代用户发言")
            env = {**os.environ, "GITLAB_TOKEN": self.user_token}
        out = self._exec(cmd, lambda: GP.run_glab_api(
            cmd, method=method, run=self.run, timeout=CMD_TIMEOUT_S, env=env,
            polling=polling, sleep_fn=self.sleep, log_fn=log))
        return json.loads(out) if out.strip() else None

    def lark(self, args, stdin=None, cwd=None, timeout=CMD_TIMEOUT_S):
        o = self.sh(["lark-cli", *args, "--as", "bot"], stdin=stdin, cwd=cwd, timeout=timeout)
        d = json.loads(o) if o.strip() else {}
        _req(not (isinstance(d, dict) and d.get("ok") is False), f"lark-cli {args[:2]} 失败：{d.get('error')}")
        return d

    def reply(self, mid, md, key=None, in_thread=True):
        args = ["im", "+messages-reply", "--message-id", mid, *(("--reply-in-thread",) if in_thread else ()),
                "--markdown", "-", *(("--idempotency-key", key[:50]) if key else ())]
        return (self.lark(args, stdin=md).get("data") or {}).get("message_id")

    def send_chat(self, ch, md, key=None):
        args = ["im", "+messages-send", "--chat-id", ch, "--markdown", "-",
                *(("--idempotency-key", key[:50]) if key else ())]
        return str((self.lark(args, stdin=md).get("data") or {}).get("message_id") or "")

    def http_upload(self, proj, path):
        _req(bool(self.user_token), "没有用户 GitLab 令牌，不能上传附件")
        b, fn = uuid.uuid4().hex, path.name.replace('"', "'")
        hd = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{fn}"\r\n'
              "Content-Type: application/octet-stream\r\n\r\n")
        req = urllib.request.Request(
            f"https://{self.host}/api/v4/projects/{quote(proj, safe='')}/uploads", method="POST",
            data=hd.encode() + path.read_bytes() + f"\r\n--{b}--\r\n".encode(),
            headers={"PRIVATE-TOKEN": self.user_token, "Content-Type": f"multipart/form-data; boundary={b}"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read())["markdown"]
        except (OSError, ValueError, KeyError) as e:
            raise BridgeError(f"上传附件失败：{e}") from e

    def recover_reply(self, msg):
        if msg.get("reply_to"):
            return
        mid = msg["message_id"]
        try:
            its = (self.lark(["api", "GET", f"/open-apis/im/v1/messages/{mid}"]).get("data") or {}).get("items", ())
            _req((it := next((m for m in its if m.get("message_id") == mid), None)) is not None, "message metadata unavailable")
            msg["reply_to"], msg["root_id"] = it.get("parent_id") or "", it.get("root_id") or msg.get("root_id") or ""
            if it.get("deleted"):
                msg["deleted"] = True
        except BridgeError as e:
            log(f"read reply metadata {mid} failed: {e}")
            msg["context_warning"] = "_（未能读取飞书引用关系，可能缺少上下文。）_"

    def recover_task_reply(self, msg):
        q, s = msg.get("reply_to") or "", self.secretary
        if s.patrol_targets(msg) or ((not q or q == msg["message_id"]) and not msg.get("context_warning")):
            return None
        if q and any(
            it.get("chat") == msg.get("chat_id", "") and it.get("sender") == msg.get("sender_id")
            and ((q in (it.get("reply_ids") or ()) and q not in orig) or (it.get("rejected_closed_url") and q in orig))
            for it in self.state["pending_intents"].values()
            for orig in ({m["message_id"] for m in it.get("messages", ()) if isinstance(m, dict) and m.get("message_id")},)
        ):
            return None
        tgt = None
        try:
            _req(bool(q), "reply relationship unavailable")
            _req((it := self._mget(q)) is not None and not it.get("deleted"), "quoted message unavailable")
            _req(not it.get("chat_id") or it["chat_id"] == msg.get("chat_id"), "quoted message belongs to another chat")
            tx, snd = self.clean_text(normalize_history(it)), it.get("sender") or {}
            if not re.search(r"/-/(?:issues|work_items)/", tx):
                re.search(r"(?<![\w/])#[1-9][0-9]*\b", tx) and msg.__setitem__("unresolved_task_reference", True)
                return None
            own = False
            if snd.get("sender_type") in ("app", "bot"):
                if cid := self.cfg.get("bot_open_id"):
                    own = cid in (snd.get("id"), snd.get("open_bot_id"))
                else:
                    if self._bot_app_id is None:
                        ide = self.lark(["whoami"])
                        _req(ide.get("identity") == "bot" and ide.get("available") is True and ide.get("appId"),
                             "current bot identity unavailable")
                        self._bot_app_id = ide["appId"]
                    own = snd.get("id") == self._bot_app_id
            tgt = s.single_task_url(tx) if own else None
            if tgt is None and own and (pu := s.patrol_message_urls(tx)):
                msg["patrol_target_urls"] = pu
                return None
            if tgt:
                p, i = GP.parse_issue_url(self.host, tgt)
                _req(self.is_project_allowed(p), "quoted project archived or inaccessible")
                _req((iss := self.api(_ip(p, f"/{i}"))) and iss.get("iid") == i, "quoted task unavailable")
        except (BridgeError, ValueError) as e:
            log(f"recover quoted task {q} failed: {e}")
            tgt = None
        not tgt and msg.__setitem__("unresolved_task_reference", True)
        return tgt

    def message_context(self, msg, proj, extra=None, *, include_thread=False, exclude_related=(),
                        upload=True, full=False, done=None, covered=None, history_text=True, seen_related=None):
        ctx, cf, sn = self.thread_context(msg, full=full) if include_thread else ("", [], set())
        done, srel = (set() if done is None else done), (set() if seen_related is None else seen_related)
        covered is not None and covered.update(sn)
        hist = msg.get("intent_history", ())
        srel.update((*sn, msg["message_id"], *exclude_related,
                     *(p["message_id"] for p in hist if p.get("message_id")), *(r for r in msg.get("intent_reply_ids", ()) if r)))
        srcs = [(msg["message_id"], find_attachments(msg.get("content") or "")), *(extra or ()), *cf]
        parts = [p for p in (ctx, msg.get("context_warning")) if p]
        for prev in (p for p in hist if p["message_id"] not in sn):
            history_text and parts.append("**此前的用户原话**：\n\n" + self.clean_text(prev))
            (pc := self.message_context(prev, proj, include_thread=True, upload=upload, full=full, done=done,
                                        covered=covered, exclude_related=exclude_related, seen_related=srel)) and parts.append(pc)
        for rel in dict.fromkeys((msg.get("reply_to") or "", msg.get("root_id") or "")):
            if not rel or rel in srel:
                continue
            srel.add(rel)
            try:
                _req((it := self._mget(rel)) is not None and not it.get("deleted"), "quoted message unavailable")
                raw = self.clean_text(normalize_history(it))
                srcs.append((rel, find_attachments(raw)))
                bd, ib = strip_attachments(raw).strip(), (it.get("sender") or {}).get("sender_type") in ("app", "bot")
                if ib and (rm := _RELAY_HEAD.match(bd)):
                    parts.append(f"**引用的消息**：{rm.group(1)}")
                elif bd and not (ib and _RCPT_HEAD.match(bd)):
                    bd = bd[:CONTEXT_TEXT_CAP] + "\n（引用内容较长，后文省略。）" if len(bd) > CONTEXT_TEXT_CAP else bd
                    parts.append("**引用的消息**（从飞书原样搬来）：\n\n" + _qlines(bd))
            except BridgeError as e:
                log(f"read quoted message {rel} failed: {e}")
                parts.append(f"_（未能读取引用消息 {rel}，请补充这段上下文。）_")
        if upload and self._current_mid and any(items for _, items in srcs):
            self.ensure_not_recalled(self._current_mid)
        for mid, items in srcs:
            for a in items:
                if a["key"] not in done:
                    done.add(a["key"])
                    parts.append(self.transfer(proj, mid, a) if upload else _atag(a))
        return "\n\n".join(parts)

    def transfer(self, proj, mid, a):
        wd = self.media_dir / a["key"]
        try:
            return self.upload(proj, self.download(mid, a, wd, 300))
        except BridgeError as e:
            if is_file_not_in_msg_error(e) and mid == self._current_mid and self.is_recalled(mid):
                raise RecalledMessageError(f"message {mid} was recalled") from e
            log(f"{a['kind']} {a['key']} of {mid} failed: {e}")
            w = "张图片" if a["kind"] == "image" else f"个文件{'「' + a['name'] + '」' if a['name'] else ''}"
            return f"_（有一{w}没搬过来：{e}）_"
        finally:
            shutil.rmtree(wd, ignore_errors=True)

    def download(self, mid, a, wd, timeout):
        wd.mkdir(parents=True, exist_ok=True)
        out = a["key"] if a["kind"] == "image" else safe_filename(a["name"], a["key"])
        d = self.lark(["im", "+messages-resources-download", "--message-id", mid, "--file-key", a["key"],
                       "--type", a["kind"], "--output", out], cwd=wd, timeout=timeout)
        p = Path((d.get("data") or {}).get("saved_path") or "")
        return p if p.is_absolute() else wd / p

    def record_delivery(self, mid, msg, item):
        if not mid:
            return
        rd, ch = self.state["recent_deliveries"], (msg or {}).get("chat_id", "")
        ent = rd.setdefault(mid, {
            "chat_id": ch, "private": self.is_private_chat(ch, msg),
            "thread_id": (msg or {}).get("thread_id") or "", "root_id": (msg or {}).get("root_id") or "",
            "sender_id": (msg or {}).get("sender_id") or "", "ts": float(self.now()), "reply_ids": [], "items": [],
        })
        ent["ts"] = float(self.now())
        ent["items"].append(item)

    def record_delivery_reply(self, mid, rid):
        if mid and rid and (ent := self.state["recent_deliveries"].get(mid)):
            rid not in ent["reply_ids"] and ent["reply_ids"].append(rid)

    def _drop_recalled_pending(self, mid):
        pend = self.state["pending_intents"]
        for k, it in list(pend.items()):
            msgs = [m for m in (it.get("messages") or ()) if not (isinstance(m, dict) and m.get("message_id") == mid)]
            if len(msgs) == len(it.get("messages") or ()):
                continue
            if not msgs or it.get("origin") == mid:
                pend.pop(k, None)
            else:
                it["messages"] = msgs

    def _handle_recalled_abort(self, mid, ch, pend):
        self._drop_recalled_pending(mid)
        _try(lambda: secretary_agent_module().drop_recalled_from_chat(self.state, mid))
        if mid in self.state["recent_deliveries"]:
            self.rollback_recalled(mid)
        else:
            self.state["pending_images"].__setitem__(ch, pend) if pend else self.state["pending_images"].pop(ch, None)

    def _notify_rollback(self, mid, ent, lines):
        ch = ent.get("chat_id") or ""
        if not ch or not lines:
            return
        body = "已检测到你撤回消息，已自动处理：\n" + "\n".join(f"- {ln}" for ln in lines)
        key, rt = f"recalled-{mid}", ent.get("root_id") or ""
        if not ent.get("private") and rt and rt != mid:
            try:
                self.reply(rt, body, key, in_thread=True)
                return
            except BridgeError as e:
                log(f"rollback thread notify {rt} failed: {e}")
        try:
            self.send_chat(ch, body, key)
        except BridgeError as e:
            log(f"rollback chat notify {ch} failed: {e}")

    def _delete_gitlab_note(self, proj, iid, note_id):
        try:
            self.api(_ip(proj, f"/{iid}/notes/{note_id}"), "DELETE", as_user=True)
            return True
        except BridgeError as e:
            if GP.is_gitlab_not_found_error(e):
                return True
            log(f"delete recalled note {proj}#{iid}#note_{note_id} failed: {e}")
            return False

    def _rollback_item(self, mid, ent, item):
        if item.get("kind") == "memory":
            from hwf_core import memory as _MEM
            try:
                done, line = _MEM.rollback_memory_change(item)
            except Exception as e:
                log(f"rollback recalled memory {item.get('project')}/{item.get('file')} failed: {e}")
                return None
            if not done:
                return None
            log(f"rolled back recalled memory {item.get('project')}/{item.get('file')} op={item.get('op')}")
            return line
        p, i = item["project"], int(item["iid"])
        u, ref = item.get("url") or self.issue_url(p, i), self.issue_ref(p, i)
        canon = secretary_module().canon
        cu, inb = canon(u), self.secretary._inb()
        if item["kind"] == "note":
            nid = int(item["note_id"])
            fwd = nid in set(inb.get("forwarded") or ())
            if not self._delete_gitlab_note(p, i, nid):
                return None
            if (br := item.get("bind_root")) and br in self.state["threads"]:
                self._close_th(br, self.state["threads"][br])
            sm = self.secretary.state.get("msgs") or {}
            sm.pop(mid, None)
            # 删评后再复查一次收件箱状态，防止并发轮询刚好在删评前转发走。
            fwd = fwd or (nid in set(self.secretary._inb().get("forwarded") or ()))
            if not fwd:
                log(f"rolled back recalled note {p}#{i}#note_{nid} before inbox delivery")
                return f"[{ref}]({u})：已删除对应评论（调度者尚未收到）。"
            notified = self.secretary.notify_recalled(cu, p, i, note_id=nid, is_issue=False)
            if not notified:
                body = (f"@{self.agent} ⚠️ 用户已撤回刚才从飞书发出的上一条消息（原 #note_{nid} 已删除），"
                        f"请忽略那条消息，不要按它执行或回复。\n\n{_RECALL_NOTE_TAG}")
                try:
                    self.note_as_user(p, i, body)
                except BridgeError as e:
                    log(f"post recall fallback note {p}#{i} failed: {e}")
                    return f"[{ref}]({u})：已删除对应评论，但调度者已开始读取且补发撤回通知失败，请手动告知调度者忽略。"
            log(f"rolled back recalled note {p}#{i}#note_{nid} and notified scheduler (direct={notified})")
            return f"[{ref}]({u})：已删除对应评论，因调度者已开始读取，已通知调度者忽略。"
        if item["kind"] == "reopen":
            reopen_ts = float(item.get("reopened_at") or ent.get("ts") or 0.0)
            base_nid = int(item.get("last_note_id") or 0)
            tid_r = f"{p.replace('/', '-')}-{i}"
            conflict_reason = ""
            # 1) 核查收件箱是否已在重开后新启动或接手该任务的调度者
            launched_map = inb.get("launched_at") if isinstance(inb.get("launched_at"), dict) else {}
            launched_ts = max(
                float(launched_map.get(cu) or 0.0),
                float(launched_map.get(tid_r) or 0.0),
            )
            if reopen_ts > 0 and launched_ts > reopen_ts:
                conflict_reason = "收件箱已重新拉起调度者接手该任务"
            if not conflict_reason:
                origins_map = inb.get("origins") if isinstance(inb.get("origins"), dict) else {}
                for ok_k, ov in origins_map.items():
                    if canon(str(ok_k)) == cu and isinstance(ov, dict):
                        ov_ts = max(
                            float(ov.get("reopened_at") or 0.0),
                            float(ov.get("launched_at") or 0.0),
                            float(ov.get("updated_at") or 0.0),
                        )
                        if reopen_ts > 0 and ov_ts > reopen_ts:
                            conflict_reason = "任务已重新进入活跃调度跟踪"
                            break
            # 2) 关单前现查 GitLab 当前状态与新增评论/独立重开事件（瞬时 API 失败则留待下轮重试，避免盲关）
            already_closed = False
            if not conflict_reason:
                try:
                    cur_iss = self.api(_ip(p, f"/{i}"))
                except BridgeError as e:
                    if GP.is_gitlab_not_found_error(e):
                        already_closed = True
                    else:
                        log(f"check recalled reopened issue {p}#{i} before close failed: {e}")
                        return None
                else:
                    if isinstance(cur_iss, dict) and cur_iss.get("state") == "closed":
                        already_closed = True
            if not conflict_reason and not already_closed:
                try:
                    recent_notes = self.api(_ip(p, f"/{i}/notes?sort=desc&per_page=20"))
                except BridgeError as e:
                    if not GP.is_gitlab_not_found_error(e):
                        log(f"check notes of recalled reopened issue {p}#{i} before close failed: {e}")
                        return None
                    recent_notes = []
                own_nids = {
                    int(x["note_id"])
                    for x in (ent.get("items") or ())
                    if isinstance(x, dict) and x.get("kind") == "note"
                    and x.get("project") == p and int(x.get("iid") or 0) == i and x.get("note_id")
                }
                for n in (recent_notes if isinstance(recent_notes, list) else ()):
                    if not isinstance(n, dict):
                        continue
                    nid_n = int(n.get("id") or 0)
                    body_n = str(n.get("body") or "")
                    if nid_n in own_nids or _RECALL_NOTE_TAG in body_n:
                        continue
                    nts = parse_iso_ts(str(n.get("created_at") or ""))
                    is_newer_id = base_nid > 0 and nid_n > base_nid
                    is_newer_ts = nts is not None and reopen_ts > 0 and nts > reopen_ts + 0.5
                    if not (is_newer_id or is_newer_ts):
                        continue
                    if not n.get("system"):
                        who = str((n.get("author") or {}).get("username") or (n.get("author") or {}).get("name") or "他人")
                        conflict_reason = f"期间出现新评论（{who}）"
                        break
                    if re.search(r"\breopened\b|重新打开|\bassigned\b", body_n, re.I):
                        # 若为系统自动补记且无更新的时间戳超过 3 秒、或由其他用户触发，则视为新的独立重开/接手
                        author_u = str((n.get("author") or {}).get("username") or "")
                        our_user = str((self.cfg.get("users") or {}).get(ent.get("sender_id") or "") or "")
                        same_self_just_now = (
                            not is_newer_id
                            and bool(our_user and author_u == our_user)
                            and nts is not None
                            and abs(nts - reopen_ts) <= 3.0
                        )
                        if not same_self_just_now:
                            conflict_reason = f"期间存在新的独立重开或指派变更（{author_u or '系统'}）"
                            break
            if conflict_reason:
                log(f"keep recalled reopened issue {p}#{i} open due to concurrent activity: {conflict_reason}")
                return f"[{ref}]({u})：撤回期间检测到新的独立活动（{conflict_reason}），为避免误关他人重开或已接手任务，已保留打开状态，请按需手动处理。"
            if not already_closed:
                try:
                    self.api(_ip(p, f"/{i}"), "PUT", {"state_event": "close"}, as_user=True)
                except BridgeError as e:
                    if not GP.is_gitlab_not_found_error(e):
                        log(f"close recalled reopened issue {p}#{i} failed: {e}")
                        return None
            if (tr := item.get("thread_root")) and tr in self.state["threads"]:
                self._close_th(tr, self.state["threads"][tr])
            stub = {"chat_id": ent.get("chat_id", ""), "sender_id": ent.get("sender_id") or "", "thread_id": ent.get("thread_id") or ""}
            self._forget_closed(stub, p, i)
            sm = self.secretary.state.get("msgs") or {}
            for rid in (mid, *(ent.get("reply_ids") or ())):
                if rid in sm and canon(sm[rid]) == cu:
                    sm.pop(rid, None)
            log(f"rolled back recalled reopen {p}#{i}")
            return f"[{ref}]({u})：已自动恢复关闭状态。"
        tid = f"{p.replace('/', '-')}-{i}"
        _is_launched = lambda d: (
            any(canon(str(k)) == cu for k in (d.get("origins") or ()))
            or any(canon(str(k)) == cu or str(k) == tid for k in (d.get("launched_at") or ()))
        )
        launched = _is_launched(inb)
        if go_nid := item.get("note_id"):
            self._delete_gitlab_note(p, i, int(go_nid))
        try:
            self.api(_ip(p, f"/{i}"), "PUT", {"state_event": "close", "remove_labels": self.label}, as_user=True)
        except BridgeError as e:
            if not GP.is_gitlab_not_found_error(e):
                log(f"close recalled issue {p}#{i} failed: {e}")
                return None
        if (tr := item.get("thread_root")) and tr in self.state["threads"]:
            self._close_th(tr, self.state["threads"][tr])
        stub = {"chat_id": ent.get("chat_id", ""), "sender_id": ent.get("sender_id") or "", "thread_id": ent.get("thread_id") or ""}
        self._forget_closed(stub, p, i)
        sm = self.secretary.state.get("msgs") or {}
        for rid in (mid, *(ent.get("reply_ids") or ())):
            if rid in sm and canon(sm[rid]) == cu:
                sm.pop(rid, None)
        launched = launched or _is_launched(self.secretary._inb())
        if not launched:
            log(f"closed recalled issue {p}#{i} before inbox launch")
            return f"[{ref}]({u})：已自动关闭该误建任务（调度者尚未启动）。"
        self.secretary.notify_recalled(cu, p, i, is_issue=True)
        log(f"closed recalled issue {p}#{i} and notified scheduler")
        return f"[{ref}]({u})：已自动关闭该误建任务并通知调度者停止。"

    def rollback_recalled(self, mid):
        rd = self.state.get("recent_deliveries") or {}
        if (ent := rd.get(mid)) is None:
            return []
        ent["recalled"] = True
        lines, pending = list(ent.get("done_lines") or ()), False
        # 同条消息同时包含重开与评论时，先回滚评论再把 issue 关回原状；
        # 同一任务的删评失败时跳过该任务的关单并留待重试（不阻断批内其他任务），防止评论残留却把 issue 关回。
        ordered = sorted(ent.get("items") or (), key=lambda x: 1 if x.get("kind") == "reopen" else 0)
        failed_issues: set[tuple[str, int]] = set()
        for it in ordered:
            if it.get("rolled_back"):
                continue
            ikey = (
                (str(it.get("project") or ""), int(it.get("iid") or 0))
                if (it.get("project") and it.get("iid"))
                else None
            )
            if it.get("kind") == "reopen" and ikey and ikey in failed_issues:
                log(f"defer reopen rollback for {ikey[0]}#{ikey[1]} because note rollback failed")
                pending = True
                continue
            if (ln := self._rollback_item(mid, ent, it)) is None:
                pending = True
                if ikey:
                    failed_issues.add(ikey)
            else:
                it["rolled_back"] = True
                lines.append(ln)
        ent["done_lines"] = lines
        if pending:
            self.persist()
            return lines
        rd.pop(mid, None)
        self.persist()
        self._notify_rollback(mid, ent, lines)
        return lines

    def poll_recalls(self):
        rd = self.state.get("recent_deliveries")
        if not rd:
            return []
        now = self.now()
        for mid in [m for m, e in list(rd.items()) if now - float(e.get("ts") or 0) > RECALL_WATCH_S]:
            del rd[mid]
        if not rd or now < self.next_recall_poll:
            return []
        self.next_recall_poll = now + RECALL_POLL_S
        recalled = [mid for mid, e in list(rd.items()) if e.get("recalled")]
        to_check = [mid for mid, e in rd.items() if not e.get("recalled")]
        if to_check:
            try:
                items = self._mget_many(to_check)
            except BridgeError as e:
                log(f"recall poll failed: {e}")
                items = {}
            recalled.extend(mid for mid in to_check if (it := items.get(mid)) and it.get("deleted"))
        for mid in recalled:
            self.rollback_recalled(mid)
        return recalled

    def handle(self, msg):
        mid, ch, st = msg["message_id"], msg.get("chat_id", ""), self.state
        ps = st["history_seen"].setdefault(ch, {})
        sn = self._seen_idx.contains(st["seen"], mid) or mid in ps
        ps[mid] = msg.get("create_ms") or int(self.now() * 1000)
        if sn:
            return
        self._seen_idx.add(st["seen"], mid)
        if msg.get("deleted"):
            log(f"skip recalled message {mid}")
            return
        pend, self.delivered, self.relay_summary, self._current_mid = (
            list(st["pending_images"].get(ch, ())), None, None, mid)
        try:
            self.dispatch(msg)
        except RecalledMessageError:
            log(f"skip recalled message {mid}")
            self._handle_recalled_abort(mid, ch, pend)
        except Exception as e:
            if is_withdrawn_error(e):
                log(f"message {mid} withdrawn during handling: {e}")
                self._handle_recalled_abort(mid, ch, pend)
                return
            log(f"handle {mid} failed: {e!r}")
            self.report_failure(msg, pend)
        finally:
            self._current_mid = ""

    def report_failure(self, msg, pend):
        mid, ch, th = msg["message_id"], msg.get("chat_id", ""), self.state["threads"]
        t = th.get(mid) or self.delivered
        if not t:
            self.state["pending_images"].__setitem__(ch, pend) if pend else self.state["pending_images"].pop(ch, None)
        if msg.get("sender_type") != "user" or msg.get("sender_id") not in self.users:
            return
        priv, url = self.is_private_chat(ch, msg), self.issue_url(t["project"], t["iid"]) if t else ""
        ref = self.issue_ref(t["project"], t["iid"]) if t else ""
        hint = "请回复这条消息或带编号说「开始修复」/「开工」。" if priv else "请在这条消息下回复「开始修复」或「开工」。"
        txt = self.relay_summary or (
            f"[{ref}]({url}) 已建单，但开工指令未发送成功。不要重发需求；{hint}" if t and t.get("execution_pending")
            else f"[{ref}]({url}) 已收到这条消息，只是回执没发出去，不用重发。" if t else FAILED_TEXT
        )
        in_th = bool(mid in th or msg.get("thread_id") or msg.get("root_id") in th)
        try:
            (rid := self._r(mid, txt, "failed", in_th)) and priv and t and self.secretary.remember_message(rid, url)
        except (BridgeError, ValueError) as e:
            log(f"tell failure of {mid} failed: {e}")

    def _rpend(self, k, msg, prev, q, *, li, lp, st="clarify", ik="intent-ambig", it=False, rcu=None):
        e = self.save_pending_intent(
            k, msg, prev, linked_issue=li, linked_project=lp, status=st,
            question=q if st == "clarify" else "", rejected_closed_url=rcu)
        self.persist()
        if rid := self._r(msg["message_id"], q, ik, it):
            e["reply_ids"].append(rid)
            self.persist()

    def _rambig(self, k, msg, prev, iid, cands, *, li, lp, it):
        ps = "、".join(sorted({self._pj(c) for c in cands if c.get("iid") == iid}))
        self._rpend(k, msg, prev, f"多个项目都有 #{iid}（{ps}），请写明 `项目路径#{iid}` 或贴出完整链接。", li=li, lp=lp, it=it)

    def _ok_url(self, mid, url, sfx, *, it):
        if not (pu := self._purl(url)):
            return self._r(mid, f"该链接不是当前 GitLab 实例的合法 issue 链接{sfx}", "wrong-project", it) and None
        if not self.is_project_allowed(pu[0]):
            return self._r(mid, f"项目 {pu[0]} 已归档或机器人没有权限{sfx}", "wrong-project", it) and None
        return pu

    def _bind_ref(self, m):
        if m.group(4):
            return self._purl(next(iter(GP.find_issue_urls(m.group(0))), m.group(0).strip()))
        if m.group(2) and m.group(3):
            return m.group(2), int(m.group(3))
        return self.project, int(m.group(1))

    def _rem_c(self, msg, cands, p, i, fb=""):
        self.remember_target(
            msg, next((c for c in cands if c.get("iid") == i and self._pj(c) == p), {"iid": i, "project": p, "title": fb})
        )

    def dispatch(self, msg):
        mid, ch, st, s = msg["message_id"], msg.get("chat_id", ""), self.state, self.secretary
        if ch:
            cms = int(msg.get("create_ms") or 0)
            st["history_cursors"].setdefault(f"chat:{ch}", st["chats"].get(ch, cms or int(self.now() * 1000)))
            st["chats"][ch] = max(cms, st["chats"].get(ch, 0))
            msg.get("chat_type") == "group" and ch not in st["group_chats"] and st["group_chats"].append(ch)
        if (msg.get("sender_type") != "user"
                or (msg.get("chat_type") == "group" and not any(map(self.is_bot_mention, msg.get("mentions") or ())))):
            return
        priv, in_th = self.is_private_chat(ch, msg), bool(msg.get("thread_id"))
        if not (user := self.users.get(msg.get("sender_id", ""))):
            return self._r(mid, random.choice(DENY_TEXTS), "deny", in_th)
        self.recover_reply(msg)
        if msg.get("deleted"):
            raise RecalledMessageError(f"message {mid} was recalled")
        text = self.clean_text(msg)
        priv and s.learn(ch)
        rt, tid = msg.get("root_id") or "", msg.get("thread_id") or ""
        lk = (st["thread_ids"].get(tid) if tid else None) or (rt if rt and rt != mid and rt in st["threads"] else None)
        lk = lk if lk and st["threads"][lk].get("chat_id") == ch else None
        tg = s.target(msg) if priv else None
        tg = tg if tg and (pu := self._purl(tg)) and self.is_project_allowed(pu[0]) else None
        cmd = self.strip_images(text)
        if cmd.strip().lower() in _HELP_CMDS:
            return self._r(mid, self.current_help_text(), "help", in_th)
        dsid = self.direct_agents.target_session(msg) if priv else None
        if self.direct_agents.handle_command(msg, cmd, private=priv, replied_sid=dsid):
            return
        if dsid and not lk:
            return self.direct_agents.handle_reply_to_session(dsid, msg, text)
        if (pc := self._parse_patrol_command(cmd)) is not None:
            return None if self.handle_patrol_command(msg, *pc, linked=lk, target=tg, private=priv) else (
                self.natural_entry(msg, text, user, linked=lk, target=self._rtgt(msg, lk, tg)))
        if text.startswith("/") and (lk or tg):
            return self.follow_up(lk, msg, text) if lk else s.relay(tg, msg, text)
        c = _CRE_RE.match(cmd)
        cand = cmd[c.end():] if c else cmd
        m = _BIND_RE.match(cand)
        if m and not c and (self.pending_keys(msg, target_ref=self._bind_ref(m), allow_unlinked=True)
                            or (not cand[m.end():].strip() and secretary_agent_module().has_unconsumed_clarification(
                                self.state, self.intent_scope(msg), now=float(self.now())))
                            or len(set(_INUM_RE.findall(cmd))) > 1
                            or any(tok in cand[m.end():] for tok in secretary_module().PATROL_NATURAL_HINTS)
                            or any(tok in cand[m.end():] for tok in secretary_module().REOPEN_NATURAL_HINTS)):
            return self.natural_entry(msg, text, user, linked=lk, target=self._rtgt(msg, lk, tg))
        if m:
            eth, bp = bool(lk or in_th or not priv), None
            if m.group(4):
                u0 = next(iter(GP.find_issue_urls(m.group(0))), m.group(0).strip())
                if not (pu := self._ok_url(mid, u0, "；这条消息未转发。", it=eth)):
                    return
                bp, bi = pu
            elif m.group(2) and m.group(3):
                bp, bi = m.group(2), int(m.group(3))
                if not self.is_project_allowed(bp):
                    return self._r(mid, f"项目 {bp} 已归档或机器人没有权限；这条消息未转发。", "wrong-project", eth)
            else:
                bi = int(m.group(1))
            if lk:
                ct = st["threads"][lk]
                if ((bp or ct["project"]), bi) != (ct["project"], ct["iid"]):
                    return self._redir(lk, msg, bi, bp or self.project)
                return self.follow_up(lk, msg, text) or self.remember_target(msg, ct)
            rest = m.string[m.end():].strip()
            ans = False if c or not priv else self._ans_bound(msg, text, user, bp, bi, rest)
            return None if ans else self.bind(mid, ch, bi, rest, user, msg, project=bp)
        if c and (cand.strip() or find_attachments(text)):
            return self.create(mid, ch, cand.strip(), user, msg.get("sender_name") or user, msg)
        if (atts := find_attachments(text)) and not cmd:
            if lk:
                return self.follow_up(lk, msg, text)
            if tg := self._rtgt(msg, None, tg):
                tp, ti = GP.parse_issue_url(self.host, tg)
                return (self.reject_closed_target(msg, tp, ti, in_thread=in_th)
                        if self.api(_ip(tp, f"/{ti}")).get("state") == "closed" else s.relay(tg, msg, text))
            self.ensure_not_recalled(mid)
            st["pending_images"].setdefault(ch, []).extend({"mid": mid, "ts": self.now(), **a} for a in atts)
            return self._r(mid, _IMG_HINT, "img-hint")
        if not c and cmd.strip().lower() not in _HELP_W:
            tg = self._rtgt(msg, lk, tg)
            if text.startswith("/"):
                return s.relay(tg, msg, text) if tg else self._r(mid, "请先用 #编号 选择任务，再发送这条指令。", "command-target", in_th)
            return self.natural_entry(msg, text, user, linked=lk, target=tg)
        if priv or self.now() - st["help_sent"].get(ch, 0) >= 600:
            not priv and st["help_sent"].__setitem__(ch, self.now())
            self._r(mid, self.current_help_text(), "help", not priv)

    def _ans_bound(self, msg, text, user, proj, iid, rest):
        s, rest = self.secretary, self.strip_images(rest)
        if not rest or rest.startswith("/"):
            return False
        if proj is None:
            tr = sorted({str(i["project"]) for i in s.known_tasks().values() if i.get("iid") == iid and i.get("project")})
            proj = tr[0] if len(tr) == 1 else self.project
        if not s.is_tracking(url := self.issue_url(proj, iid)):
            return False
        try:
            return bool(self.agent_runner.run(
                msg, text, user, linked=None, target=url, private=True, fallback_on_model_error=True,
            ))
        except BridgeError:
            return False

    def recent_targets(self, msg):
        sc, now = self.state["recent_targets"], self.now()
        for k in list(sc):
            kept = [it for it in sc[k] if now - it["ts"] <= 1800]
            sc.__setitem__(k, kept) if kept else sc.pop(k, None)
        return sc.get(self.intent_scope(msg), [])

    def remember_target(self, msg, iss):
        rec, key, p, now = self.recent_targets(msg), self.intent_scope(msg), self._pj(iss), self.now()
        rt = self.state["recent_targets"]
        rt.pop(key, None)
        rt[key] = ([it for it in rec if (self._pj(it), it["iid"]) != (p, iss["iid"])] + [{
            "iid": iss["iid"], "title": iss.get("title", ""), "project": p, "ts": now,
            "time": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        }])[-20:]
        for old in list(rt)[:-200]:
            del rt[old]

    def _parse_patrol_command(self, text):
        s, sm, pre = (text or "").strip(), secretary_module(), ""
        if not s:
            return None
        if not s.startswith("/"):
            if not (bm := _BIND_RE.match(s)) or not (tl := s[bm.end():].strip()).startswith("/"):
                return None
            pre, s = s[:bm.end()].strip(), tl
        ps = s.split(None, 1)
        hd, cb = ps[0].lower(), f"{pre} {ps[1].strip() if len(ps) > 1 else ''}".strip()
        if hd in sm.UNTRACK_COMMANDS:
            return ("untrack", cb)
        return ("pause", cb) if hd in sm.PATROL_PAUSE_COMMANDS else (("resume", cb) if hd in sm.PATROL_RESUME_COMMANDS else None)

    def handle_patrol_command(self, msg, op, args_text, *, linked=None, target=None, private=True):
        mid, ch, in_th, s = msg["message_id"], msg.get("chat_id", ""), bool(msg.get("thread_id")), self.secretary
        sm, raw, items, sn = secretary_module(), (args_text or "").strip(), [], set()
        add = lambda p, i: None if (p, i) in sn else (sn.add((p, i)), items.append({"op": op, "project": p, "iid": i}))
        if raw:
            rem = raw
            for ru in GP.ISSUE_URL_IN_TEXT_RE.findall(raw):
                if not (pu := self._ok_url(mid, GP.canon_issue_url(ru), "，巡检状态未变更。", it=in_th)):
                    return True
                add(*pu)
                rem = rem.replace(ru, " ")
            for qm in _QUAL_RE.finditer(rem):
                if not self.is_project_allowed(p := qm.group(1)):
                    return self._r(mid, f"项目 {p} 已归档或机器人没有权限，巡检状态未变更。", "patrol-bad-proj", in_th) or True
                add(p, int(qm.group(2)))
            for nm in _CIID_RE.finditer(_QUAL_RE.sub(" ", rem)):
                iid = int(nm.group(1))
                src = ((*s.known_tasks().values(), *(i for _, i in s.patrol_paused_items())) if private
                       else (t for t in self.state["threads"].values() if t.get("chat_id") == ch and self.is_project_allowed(self._pj(t))))
                ps = sorted({str(it["project"]) if private else self._pj(it) for it in src
                             if it.get("iid") == iid and (not private or it.get("project"))})
                if len(ps) > 1:
                    return self._r(mid, f"多个项目都有 #{iid}（{'、'.join(ps)}），请写明 `项目路径#{iid}` 或贴出完整链接。", "patrol-ambig", in_th) or True
                add(ps[0] if ps else self.project, iid)
            if not items:
                if raw.lower() not in sm.PATROL_ALL_WORDS:
                    return False
                if op == "untrack":
                    return self._r(mid, "停止跟踪必须明确指定任务编号，不支持一次性移出全部任务。", "untrack-all-denied", in_th) or True
                ths = [t for t in self.state["threads"].values() if t.get("chat_id") == ch]
                ck = None if private else {(self._pj(t), int(t["iid"])) for t in ths}
                if op == "pause":
                    cs = sorted(s.state["issues"].values(), key=lambda x: (x.get("project", ""), int(x["iid"]))) if private else ths
                    for inf in cs:
                        p, i = (str(inf.get("project") or ""), inf.get("iid")) if private else (self._pj(inf), int(inf["iid"]))
                        cl = inf.get("state") == "closed" if private else bool(inf.get("closed"))
                        not cl and p and isinstance(i, int) and self.is_project_allowed(p) and not s.is_patrol_paused(self.issue_url(p, i)) and add(p, i)
                else:
                    for _, inf in s.patrol_paused_items():
                        kp = (str(inf["project"]), int(inf["iid"]))
                        (ck is None or kp in ck) and add(*kp)
                if not items:
                    tx = "当前没有可移出巡检的进行中任务。" if op == "pause" else "当前没有已暂停巡检的任务。"
                    return self._r(mid, tx, "patrol-none", in_th) or True
        else:
            if linked:
                t = self.state["threads"][linked]
                add(self._pj(t), int(t["iid"]))
            else:
                target = target or (None if s.patrol_targets(msg) else self.recover_task_reply(msg))
                [(pu := self._purl(u)) and add(*pu) for u in ([target] if target else s.patrol_targets(msg))]
            if not items:
                if op == "untrack":
                    bd = "请指明要移出跟踪清单的任务编号，如「/取消跟踪 #494」（也可对任务消息点回复发送）。"
                    return self._r(mid, bd, "untrack-usage", in_th) or True
                pu = [u for u, _ in s.patrol_paused_items()] if private else []
                bd = (s.format_paused_list() + "\n\n" if private else "") + "用法：「/暂停巡检 #编号」移出，「/恢复巡检 #编号」或「/恢复巡检 全部」恢复；「/取消跟踪 #编号」彻底移出跟踪清单。"
                (rid := self._r(mid, bd, "patrol-list", in_th)) and pu and s.remember_patrol_msg(rid, pu)
                return True
        if op == "untrack":
            self.apply_untrack_actions(msg, items, send_reply=True)
            return True
        self.apply_patrol_actions(msg, items, send_reply=True)
        return True

    def apply_untrack_actions(self, msg, items, *, send_reply=True):
        self.ensure_not_recalled(msg["message_id"])
        s, sm = self.secretary, secretary_module()
        kt, pm, ut = s.known_tasks(), s.state.get("patrol_paused", {}), s.state.get("untracked", {})
        ls, changed_any = [], False
        rt_map, sc = self.state["recent_targets"], self.intent_scope(msg)
        for it in items:
            p, i = self._pj(it), int(it["iid"])
            u, ref = sm.canon(self.issue_url(p, i)), self.issue_ref(p, i)
            kn = kt.get(u) or pm.get(u) or ut.get(u)
            tl = str((kn or {}).get("title") or "")
            if kn is None:
                if not (kn := self._tapi(_ip(p, f"/{i}"))) or kn.get("iid") != i:
                    ls.append(f"{ref}：没找到这张任务，未移出跟踪清单。")
                    continue
                tl = str(kn.get("title") or "")
            for rt, th in list(self.state["threads"].items()):
                if not th.get("closed") and (self._pj(th), int(th["iid"])) == (p, i):
                    self._close_th(rt, th)
            if rl := rt_map.get(sc):
                kp = [x for x in rl if (self._pj(x), x["iid"]) != (p, i)]
                rt_map.__setitem__(sc, kp) if kp else rt_map.pop(sc, None)
            ch_flag, ent = s.untrack(u, project=p, iid=i, title=tl)
            changed_any |= ch_flag
            ts = ent.get("title", "")
            nt = "已移出跟踪清单。" if ch_flag else "本来就已移出跟踪清单。"
            ls.append(f"[{ref}]({u}){' ' + ts if ts else ''}：{nt}")
        changed_any and ls.append(
            "后续不再巡检、不再转发评论，也不会在「恢复巡检」时重新拉回（GitLab issue 保持不关闭；日后如需再跟进，在 GitLab 重新 @机器人 或在此发 #编号 消息即可恢复）。"
        )
        self.persist()
        if send_reply:
            rep_txt = "\n".join(ls) or "跟踪清单未变更。"
            self._r(msg["message_id"], rep_txt, "untrack-act", bool(msg.get("thread_id")))
            self._log_direct_turn(msg, rep_txt, [self.issue_ref(self._pj(it), int(it["iid"])) for it in items])
        return ls

    def apply_patrol_actions(self, msg, items, *, send_reply=True):
        self.ensure_not_recalled(msg["message_id"])
        s, sm = self.secretary, secretary_module()
        kt, pm, ls, aff, ap = s.known_tasks(), s.state.get("patrol_paused", {}), [], [], False
        for it in items:
            op, p, i = it["op"], self._pj(it), int(it["iid"])
            u, ref = sm.canon(self.issue_url(p, i)), self.issue_ref(p, i)
            kn = kt.get(u) or pm.get(u)
            tl = str((kn or {}).get("title") or "")
            if op == "pause":
                if kn is None:
                    if not (kn := self._tapi(_ip(p, f"/{i}"))) or kn.get("iid") != i:
                        ls.append(f"{ref}：没找到这张任务，未加入暂停列表。")
                        continue
                    tl = str(kn.get("title") or "")
                if kn.get("state") == "closed":
                    ls.append(f"[{ref}]({u})：已关闭，本来就不在巡检中。")
                    continue
                nw, ent = s.pause_patrol(u, project=p, iid=i, title=tl)
                ap |= nw
                ts, nt = ent.get("title", ""), "已暂停移出巡检。" if nw else "本来就已暂停巡检。"
            else:
                rs, ent = s.resume_patrol(u)
                ts, nt = (ent or {}).get("title") or tl, "已恢复巡检。" if rs else "当前本来就在巡检中（未暂停）。"
            ls.append(f"[{ref}]({u}){' ' + ts if ts else ''}：{nt}")
            aff.append(u)
            self.remember_target(msg, {"project": p, "iid": i, "title": ts})
        ap and ls.append("后续半小时巡检与空转告警不再提醒这些任务（交卷、待办、风险与回复仍会照常转发）；发「/恢复巡检」或直接给任务发消息即可恢复。")
        self.persist()
        if send_reply:
            rep_txt = "\n".join(ls) or "巡检状态未变更。"
            rid = self._r(msg["message_id"], rep_txt, "patrol-act", bool(msg.get("thread_id")))
            rid and aff and s.remember_patrol_msg(rid, aff)
            self._log_direct_turn(msg, rep_txt, [self.issue_ref(self._pj(it), int(it["iid"])) for it in items])
        return ls

    def _log_direct_turn(self, msg, reply_text, refs=(), actions=()):
        if not msg or not msg.get("chat_id"):
            return
        now, sc = float(self.now()), self.intent_scope(msg)
        ut = self.strip_images(self.clean_text(msg)) or "（附件）"
        _try(lambda: (
            secretary_agent_module().record_chat_turn(self.state, sc, "user", ut, now=now, msg_id=msg.get("message_id") or "", issue_refs=refs),
            secretary_agent_module().record_chat_turn(self.state, sc, "assistant", reply_text, now=now, actions=actions, issue_refs=refs),
        ))

    def intent_candidates(self, msg, text, li, lp=None, *, extra_urls=None):
        s, st = self.secretary, self.state
        grp, kn = msg.get("chat_type") == "group" or msg.get("chat_id") in st["group_chats"], {}
        put = lambda it, ov=True: (p := self._pj(it), (kn.__setitem__ if ov else kn.setdefault)((p, int(it["iid"])), dict(it, project=p)))
        if not grp:
            [put(it) for it in s.known_tasks().values()]
            [put(it, False) for _, it in s.patrol_paused_items()]
        [put(it) for it in st["threads"].values() if not it.get("closed") and it.get("chat_id") == msg.get("chat_id") and self.is_project_allowed(self._pj(it))]
        [put(it, False) for it in self.recent_targets(msg) if self.is_project_allowed(self._pj(it))]
        exp = {pu for u in (*(extra_urls or ()), *GP.find_issue_urls(text)) if (pu := self._purl(u)) and self.is_project_allowed(pu[0])}
        exp.update((m.group(1), int(m.group(2))) for m in _QUAL_RE.finditer(text) if self.is_project_allowed(m.group(1)))
        li and exp.add((lp or self.project, li))
        qi = {i for _, i in exp}
        exp.update((self.project, int(n)) for n in _INUM_RE.findall(text) if int(n) not in qi)
        for p, i in exp:
            (iss := self._tapi(_ip(p, f"/{i}"))) and iss.get("iid") == i and kn.__setitem__((p, i), {**iss, "project": p})
        return [dict(it, iid=i, project=p) for (p, i), it in kn.items()]

    def _res_proj(self, iid, act, cs, lp, li, *, lpbi=None):
        ev = str(act.get("evidence") or "")
        if act.get("reference") == "linked":
            if lp and li == iid:
                return lp
            if lpbi and iid in lpbi:
                return lpbi[iid]
        for u in GP.find_issue_urls(ev):
            if (pu := self._purl(u)) and pu[1] == iid:
                return pu[0]
        if m := next((m for m in _QUAL_RE.finditer(ev) if int(m.group(2)) == iid), None):
            return m.group(1)
        ms = sorted({self._pj(c) for c in cs if c.get("iid") == iid})
        return ms[0] if len(ms) == 1 else (None if len(ms) > 1 else (lp if li == iid and lp else self.project))

    def _forget_closed(self, msg, p, i):
        hasattr(self.secretary, "_drop_issue") and self.secretary._drop_issue(self.issue_url(p, i))
        rt, k = self.state["recent_targets"], self.intent_scope(msg)
        if rl := rt.get(k):
            kp = [it for it in rl if (self._pj(it), it["iid"]) != (p, i)]
            rt.__setitem__(k, kp) if kp else rt.pop(k, None)

    def reject_closed_target(self, msg, p, i, *, key=None, previous=None, in_thread=False):
        self._forget_closed(msg, p, i)
        if key is None:
            ms = self.pending_keys(msg, target_ref=(p, i))
            key = ms[0] if len(ms) == 1 else self._pending_scope(msg, p, i)
            previous = self.state["pending_intents"].get(key) if previous is None and len(ms) == 1 else previous
        q = f"这张任务（{self.issue_ref(p, i)}）已关闭，未转交。请明确要继续处理的未关闭任务，或回复「独立新需求」按原内容新建任务。"
        self._rpend(key, msg, previous, q, li=None, lp=None, ik="closed", it=in_thread, rcu=secretary_module().canon(self.issue_url(p, i)))

    def classify_message(self, msg, text, *, candidates, linked_issue=None, recent, linked_issues=None):
        s = self.secretary
        if hasattr(s, "_prepare_routing_candidates"):
            candidates, recent, _ = s._prepare_routing_candidates(text, candidates, linked_issue, recent)
        ps = [self.message_context(msg, self.project, include_thread=True, upload=False)]
        msg.get("intent_question") and ps.append("机器人上次追问（仅作背景）：\n" + msg["intent_question"])
        if msg.get("unresolved_task_reference"):
            ps[-1] += "\n引用的任务无法核实；不能把它当作新需求，需追问目标。"
        msg.get("relay_plan") and ps.append("本次转告的逐项状态（sent 已成功，不要重复；其余仍待处理）：\n" + json.dumps(msg["relay_plan"], ensure_ascii=False))
        (pl := s.paused_summary_lines(candidates=candidates)) and ps.append("## 当前已暂停巡检的任务\n" + "\n".join(pl))
        ki, qty, plain = {i.get("iid") for i in candidates}, secretary_module()._INTENT._QUANTITY_SUFFIX_RE, self.strip_images(text)
        if miss := list(dict.fromkeys(int(m.group(0)) for m in _INUM_RE.finditer(plain) if int(m.group(0)) not in ki and not qty.match(plain[m.end():])))[:5]:
            ps.append(f"## 未找到的编号\n原话里的数字 {'、'.join(map(str, miss))} 如果是任务编号：默认项目和秘书跟进清单里都没有这张任务。")
        (f := s.status_facts(text, candidates, linked_issue=linked_issue, recent=recent, linked_issues=linked_issues)) and ps.append(f)
        ps += ["## 机器人用法\n" + self.current_help_text(), "## 候选任务最近评论\n" + "\n".join(s.recent_notes(candidates=candidates))]
        return s.classify_intent(
            text, "\n\n".join(ps), candidates=candidates, linked_issue=linked_issue,
            recent=recent, **({"linked_issues": linked_issues} if linked_issues else {}))

    def _pending_scope(self, msg, lp=None, li=None):
        if msg.get("thread_id") or li is None:
            return self.intent_scope(msg)
        return json.dumps([msg.get("chat_id", ""), msg.get("sender_id"), f"issue:{lp or self.project}#{li}"])

    def _pending_matches_target(self, it, target_refs, *, allow_unlinked=False):
        if not target_refs:
            return True
        li = it.get("linked_issue")
        if li is not None:
            return (it.get("linked_project") or self.project, li) in target_refs
        if rcu := it.get("rejected_closed_url"):
            canon = secretary_module().canon
            return any(canon(self.issue_url(p, i)) == rcu for p, i in target_refs)
        return allow_unlinked

    def pending_keys(self, msg, *, target_ref=None, target_refs=None, allow_unlinked=False):
        now, pend = self.now(), self.state["pending_intents"]
        for k in [k for k, it in pend.items() if now - self._pending_ts(it) > PENDING_INTENT_MAX_S]:
            del pend[k]
        trefs = set(target_refs or ())
        target_ref is not None and trefs.add(target_ref)
        sc, dr, rto = [], [], msg.get("reply_to") or ""
        for k, it in pend.items():
            if it["chat"] != msg.get("chat_id", "") or it["sender"] != msg.get("sender_id"):
                continue
            orig = {m["message_id"] for m in it["messages"]}
            if rto and rto in it["reply_ids"] and rto not in orig:
                dr.append(k)
            if ((it.get("thread") or "") == (msg.get("thread_id") or "")
                    and now - self._pending_ts(it) <= PENDING_INTENT_TTL_S
                    and self._pending_matches_target(it, trefs, allow_unlinked=allow_unlinked)):
                sc.append(k)
        return dr or sc

    def save_pending_intent(self, key, msg, prev, *, linked_issue, status, question="", linked_project=None, rejected_closed_url=None):
        it = {
            **(prev or {}), "chat": msg.get("chat_id", ""), "sender": msg.get("sender_id"), "thread": msg.get("thread_id") or "",
            "linked_issue": linked_issue, "status": status, "question": question, "ts": self.now(),
            "linked_project": linked_project or (prev.get("linked_project") if prev and linked_issue is not None else None),
            "messages": (prev["messages"] if prev else []) + [dict(msg)], "reply_ids": list(prev["reply_ids"] if prev else ()),
        }
        rejected_closed_url and it.__setitem__("rejected_closed_url", rejected_closed_url)
        not rejected_closed_url and linked_issue is not None and it.pop("rejected_closed_url", None)
        self.state["pending_intents"][key] = it
        return it

    def natural_entry(self, msg, text, user, *, linked=None, target=None):
        priv = self.is_private_chat(msg.get("chat_id", ""), msg)
        return self.agent_runner.run(msg, text, user, linked=linked, target=target, private=priv)

    def clean_text(self, msg):
        tx = msg.get("content") or ""
        for m in msg.get("mentions") or ():
            k, nm = m.get("key") or "", m.get("name") or ""
            if self.is_bot_mention(m):
                for tk in (k, f"@{nm}" if nm else ""):
                    if tk:
                        tx = tx.replace(tk, "")
            elif k:
                tx = tx.replace(k, f"@{nm}")
        return tx.strip()

    def _add_pn(self, nid):
        idx = getattr(self, "_posted_idx", None)
        idx.add(self.state["posted_notes"], nid) if idx is not None else self.state["posted_notes"].append(nid)

    def note_as_user(self, proj, iid, body):
        n = self.api(_ip(proj, f"/{iid}/notes"), "POST", {"body": body}, as_user=True)
        self._add_pn(n["id"])
        dv = self.delivered if isinstance(self.delivered, dict) else {}
        pt = dv.get("title") if dv.get("project") == proj and dv.get("iid") == iid else None
        self.delivered = {"project": proj, "iid": iid, **({"title": pt} if pt else {})}
        return n["id"]

    def link_thread(self, mid, key):
        try:
            its = (self.lark(["im", "+messages-mget", "--message-ids", mid]).get("data") or {}).get("messages")
            (tid := (its or [{}])[0].get("thread_id")) and self.state["thread_ids"].__setitem__(tid, key)
        except BridgeError as e:
            log(f"read thread of {mid} failed: {e}")

    def thread_context(self, msg, *, full=False):
        if not (tid := msg.get("thread_id") or ""):
            return "", [], set()
        try:
            lim = "20" if full else "4"
            d = self.lark(["im", "+threads-messages-list", "--thread", tid, "--order", "asc",
                           "--no-reactions", "--page-all", "--page-limit", lim])
        except BridgeError as e:
            return (log(f"read thread context {tid} failed: {e}"), "", [], set())[1:]
        ls, atts, sn = [], [], set()
        for it in (d.get("data") or {}).get("messages", ()):
            if it.get("deleted"):
                continue
            m = normalize_history(it)
            if m["message_id"] == msg["message_id"]:
                break
            if m["sender_type"] != "user":
                continue
            raw = self.clean_text(m)
            (fd := find_attachments(raw)) and atts.append((m["message_id"], fd))
            if not (bd := " ".join([strip_attachments(raw), *map(_atag, fd)]).strip()):
                continue
            wh = (it.get("create_time") or "").strip()
            who = m["sender_name"] or m["sender_id"] or "?"
            ls.append((m["message_id"], _qlines(f"**{who}**{f'（{wh}）' if wh else ''}：{bd}")))
        if not ls:
            return "", atts, sn
        kp, tot = [], 0
        for mid, ln in reversed(ls):
            tot += len(ln)
            if kp and not full and tot > CONTEXT_TEXT_CAP:
                kp.append("> …更早的消息省略")
                break
            kp.append(ln)
            sn.add(mid)
        return "**话题里的前文**（从飞书原样搬来）：\n\n" + "\n>\n".join(reversed(kp)), atts, sn

    def _redir(self, lk, msg, iid, tp):
        ms = [(r, t) for r, t in self.state["threads"].items()
              if (t["project"], t["iid"], t["chat_id"]) == (tp, iid, msg["chat_id"])]
        lnk = (ms[0][1].get("message_app_link", "") or ((self._mget(ms[0][0]) or {}).get("message_app_link") or "")
               ) if len(ms) == 1 else ""
        tr, ct = self.issue_ref(tp, iid), self.state["threads"][lk]
        dst = f"请到 [{tr} 的话题]({lnk})继续。" if lnk else f"请回主聊天或私聊发「{tr}」继续。"
        self._r(msg["message_id"],
                f"本话题仍关联 {self.issue_ref(ct['project'], ct['iid'])}。{dst}消息未转发。", "redirect", True)

    def _attach(self, mid, ch, priv, tp, iid, title, url, ln, *, msg=None, iss=None, bound=False, omid=""):
        meta = {**(iss or {}), "iid": iid, "title": title, "project": tp}
        self.delivered = {"project": tp, "iid": iid, "title": title}
        msg and self.remember_target(msg, meta)
        if priv:
            s = self.secretary
            s.learn(ch)
            kn = s.follow(url, meta, last_note=ln, origin_mid=omid)
            s.remember_message(mid, url)
            return kn
        self.state["threads"][mid] = dict(
            project=tp, iid=iid, chat_id=ch, title=title, last_note=ln,
            closed=bool(iss and iss.get("state") == "closed"), last_active_at=int(self.now()),
            **({"bound": True} if bound else {}))
        return None

    def create_issue_record(self, mid, ch, text, user, name, msg=None, *, mode="analyze", title="", earlier=(), send_reply=True):
        self.ensure_not_recalled(mid)
        priv = self.is_private_chat(ch, msg)
        in_th, cov = (not priv) or bool(msg and msg.get("thread_id")), set()
        ctx = self.message_context(msg, self.project, self.take_pending_images(ch),
                                   include_thread=True, full=True, covered=cov, history_text=False) if msg else ""
        said = [self.clean_text(m) for m in earlier if m["message_id"] not in cov]
        text = "\n\n".join(x for x in (*map(self.strip_images, said), self.strip_images(text)) if x.strip()) or "（见附件）"
        t0 = (title.strip() or text.splitlines()[0]).strip()
        title = t0[:60] + ("…" if len(t0) > 60 else "")
        aid = self.api(f"users?username={quote(self.agent)}")[0]["id"]
        ctx_b = f"{ctx}\n\n" if ctx else ""
        desc = f"{text}\n\n{ctx_b}---\n来自飞书（{name}，{datetime.fromtimestamp(self.now()):%Y-%m-%d %H:%M}）。"
        self.ensure_not_recalled(mid)
        iid = self.api(_ip(self.project), "POST",
                       {"title": title, "description": desc, "labels": self.label, "assignee_id": str(aid)},
                       as_user=True)["iid"]
        url = self.issue_url(self.project, iid)
        ref = self.issue_ref(self.project, iid)
        issue_rec = {"kind": "issue", "project": self.project, "iid": iid, "url": url,
                     **({"thread_root": mid} if not priv else {})}
        self.record_delivery(mid, msg or {"chat_id": ch}, issue_rec)
        kn = self._attach(mid, ch, priv, self.project, iid, title, url, 0, msg=msg, omid=mid)
        if mode in ("deliver", "debug"):
            self.delivered["execution_pending"] = mode
            not priv and self.state["threads"][mid].__setitem__("execution_pending", mode)
            self.ensure_not_recalled(mid)
            nid = self.note_as_user(self.project, iid, self.execution_body(text, mode))
            issue_rec["note_id"] = nid
            self.delivered.pop("execution_pending", None)
            not priv and self.state["threads"][mid].pop("execution_pending", None)
            priv and kn is not None and kn.__setitem__("last_note", max(int(kn.get("last_note", 0)), nid))
        log(f"created {self.project}#{iid} from {mid} by {user}")
        if send_reply:
            st = ("已发修复指令（debug）。" if mode == "debug" else
                  "已发交付指令。" if mode == "deliver" else "Agent 会先只读分析；回复「开工」即可交付。")
            rep = f"已建 [{ref}]({url})：{title}\n{st}"
            rid = self._r(mid, rep, "created", in_th if priv else True)
            self.record_delivery_reply(mid, rid)
            self.secretary.remember_message(rid, url) if priv else self.link_thread(mid, mid)
            self._log_direct_turn(msg, rep, (ref,))
        return {"project": self.project, "iid": iid, "ref": ref, "url": url, "title": title, "mode": mode}

    def create(self, mid, ch, text, user, name, msg=None, *, mode="analyze", title="", earlier=()):
        return self.create_issue_record(mid, ch, text, user, name, msg, mode=mode, title=title, earlier=earlier, send_reply=True)

    def bind(self, mid, ch, iid, rest, user, msg=None, *, mode="analyze", project=None, status=""):
        self.ensure_not_recalled(mid)
        priv, s = self.is_private_chat(ch, msg), self.secretary
        in_th, tp = (not priv) or bool(msg and msg.get("thread_id")), project or self.project
        if project is not None and not self.is_project_allowed(tp):
            return self._r(mid, f"项目 {tp} 已归档或机器人没有权限，无法关联。", "bind-miss", in_th)
        if not (iss := self._tapi(_ip(tp, f"/{iid}"))) and project is None:
            uq = sorted({str(i["project"]) for i in s.known_tasks().values()
                         if i.get("iid") == iid and i.get("project") and i["project"] != self.project})
            if len(uq) > 1:
                return self._r(mid, f"多项目有 #{iid}（{'、'.join(uq)}），请写项目路径#{iid}。", "bind-ambig", in_th)
            if len(uq) == 1:
                tp, iss = uq[0], self._tapi(_ip(uq[0], f"/{iid}"))
        if not iss:
            return self._r(mid, f"没找到 {self.issue_ref(tp, iid)}，请发项目路径#{iid}或链接。", "bind-miss", in_th)
        ns = self.api(_ip(tp, f"/{iid}/notes?sort=desc&per_page=1"))
        ctx = self.message_context(msg, tp, self.take_pending_images(ch), include_thread=True) if msg else ""
        rest, res, pid, url = self.strip_images(rest), False, None, self.issue_url(tp, iid)
        # 在 _attach 写入前判断是否原本就已由秘书跟进，避免模型兜底或显式 #编号续聊误回「已关联」。
        was_tracked = priv and s.is_tracking(url)
        self.ensure_not_recalled(mid)
        s.retrack(url)
        if rest or ctx:
            bd = self.execution_body("\n\n".join(x for x in (rest, ctx) if x), mode)
            pid = self.note_as_user(tp, iid, f"@{self.agent} {bd}\n\n_（来自飞书）_")
            self.record_delivery(mid, msg or {"chat_id": ch}, {
                "kind": "note", "project": tp, "iid": iid, "note_id": pid, "url": url,
                **({"bind_root": mid} if not priv else {}),
            })
            res = s.auto_resume_patrol(url, rest or bd)
        ln, ref, rn = (ns[0]["id"] if ns else 0), self.issue_ref(tp, iid), ("\n已自动恢复巡检。" if res else "")
        kn = self._attach(mid, ch, priv, tp, iid, iss["title"], url,
                          pid if (priv and pid is not None) else ln, msg=msg, iss=iss, bound=True)
        if priv and pid is not None and isinstance(kn, dict) and not kn.get("closed"):
            kn["relayed_from_feishu"] = True
        log_verb = "bound"
        if priv:
            cl = "（该 issue 已关闭）" if iss.get("state") == "closed" else ""
            ex = f"\n{status.strip()}" if not cl and status.strip() and pid is not None else ""
            if was_tracked:
                if not cl and pid is not None:
                    tx = f"已转给 [{ref}]({url}) {iss['title']}。{rn}{ex}"
                    rkey, log_verb = "relayed", "relayed"
                elif not cl:
                    tx = f"已在跟进 [{ref}]({url})：{iss['title']}，直接回复即可转给调度者。{rn}"
                    rkey, log_verb = "bound", "already tracking"
                else:
                    tx = f"[{ref}]({url})：{iss['title']}{cl}{rn}"
                    rkey, log_verb = "bound", "already tracking"
            else:
                rl = "\n你的话已转给调度者。" if not cl and pid is not None else ""
                tx = f"已关联 [{ref}]({url})：{iss['title']}{cl}{rl}{rn}{ex}"
                rkey = "bound"
            rid = self._r(mid, tx, rkey, in_th)
            self.record_delivery_reply(mid, rid)
            s.remember_message(rid, url)
            acts = (f"转交 {ref}({mode})",) if (not cl and pid is not None) else ()
            self._log_direct_turn(msg, tx, (ref,), actions=acts)
        else:
            rid = self._r(mid, f"已关联 [{ref}]({url})：{iss['title']}，后续将同步评论。{rn}", "bound", True)
            self.record_delivery_reply(mid, rid)
            self.link_thread(mid, mid)
        log(f"{log_verb} {mid} → {tp}#{iid} by {user}")

    def follow_up(self, root, msg, text, *, mode="analyze"):
        mid, t = msg["message_id"], self.state["threads"][root]
        self.ensure_not_recalled(mid)
        if t.get("closed"):
            if t.get("archived_stale") and self.api(_ip(t["project"], f"/{t['iid']}")).get("state") != "closed":
                t.pop("archived_stale", None)
                t["closed"] = False
            if t.get("closed"):
                return self._r(mid, "这张 issue 已关闭，请回主聊天新开或发 #编号。", "closed", True)
        p, i = t["project"], t["iid"]
        self.secretary.retrack(self.issue_url(p, i))
        ctx = "" if text.startswith("/") else self.message_context(msg, p, exclude_related=(root, msg.get("root_id") or ""))
        body = "\n\n".join(x for x in (self.strip_images(text), ctx) if x) + "\n\n_（来自飞书）_"
        bd = text if text.startswith("/") else self.execution_body(body, mode)
        self.ensure_not_recalled(mid)
        nid = self.note_as_user(p, i, f"@{self.agent} {bd}" if t.get("bound") else bd)
        self.record_delivery(mid, {**msg, "root_id": msg.get("root_id") or root},
                             {"kind": "note", "project": p, "iid": i, "note_id": nid, "url": self.issue_url(p, i), "thread_root": root})
        t["last_active_at"] = int(self.now())
        mode in ("deliver", "debug") and t.pop("execution_pending", None)
        self.secretary.auto_resume_patrol(self.issue_url(p, i), text) and self._r(
            mid, "已自动恢复巡检。", "patrol-auto-resume", True)

    def _close_th(self, rt, t, stale=False):
        t.update(closed=True, **({"archived_stale": True} if stale else {}))
        self.state["history_cursors"].pop(f"thread:{rt}", None)

    def gitlab_poll_snapshot(self, watched):
        s = self.secretary
        tgts = [((t["project"], t["iid"]), t.get("last_note", 0))
                for t in self.state["threads"].values() if not t.get("closed")]
        fls = {}
        for u, it in (s.state["issues"] | watched).items():
            kn, rf = s.state["issues"].get(u) or {}, (it["project"], it["iid"])
            tgts.append((rf, kn.get("last_note")))
            if not it.get("standby") and (st := s.standby_note_since(kn)) is not None:
                fls[rf] = min(st, fls.get(rf, st))
        snap = GP.IssuePoll(lambda p: self.api(p, polling=True), tgts, time_floors=fls)
        [log(f"GitLab issue batch failed for {p}: {err}") for p, err in snap.project_errors.items()]
        return snap

    def poll_gitlab(self, snapshot=None, watched=None):
        s, st = self.secretary, self.state
        wi = watched if watched is not None else (s.watched() if s.chat else {})
        snap, now = self.gitlab_poll_snapshot(wi) if snapshot is None else snapshot, self.now()
        for rt, t in list(st["threads"].items()):
            if t.get("closed") or t["project"] in snap.project_errors:
                continue
            rf = (t["project"], t["iid"])
            if (iss := snap.issues.get(rf)) is None:
                self._close_th(rt, t)
                continue
            u, priv = GP.canon_issue_url(self.issue_url(*rf)), t["chat_id"] == s.chat and t["chat_id"] not in st["group_chats"]
            stp, ns = GP.issue_stamp(iss), []
            if not priv or not wi.get(u, {}).get("standby"):
                if t.get("note_stamp") != stp:
                    try:
                        ns = [n for n in snap.notes_for(rf) if n["id"] > t.get("last_note", 0)]
                    except BridgeError as err:
                        if not GP.is_gitlab_not_found_error(err):
                            raise
                        self._close_th(rt, t)
                        continue
                priv and s.forward_private_notes(t, ns, iss, wi.get(u))
                ns and t.__setitem__("last_active_at", int(now))
                for n in sorted(ns, key=lambda x: x["id"]):
                    if n["id"] <= t.get("last_note", 0):
                        continue
                    if (not n.get("system") and not self._posted_idx.contains(st["posted_notes"], n["id"])
                            and not self.forward_note(rt, t, n)):
                        break
                    t["last_note"] = n["id"]
                    t.pop("fails", None)
                else:
                    t["note_stamp"] = stp
                if t.get("note_stamp") != stp:
                    continue
            if iss["state"] == "closed":
                self._close_th(rt, t)
                not priv and self.reply(rt, f"{self.issue_ref(t['project'], t['iid'])} 已关闭。", f"gl-closed-{t['iid']}-{rt[-12:]}")
                continue
            uts = parse_iso_ts(iss.get("updated_at")) if isinstance(iss.get("updated_at"), str) else None
            la = max(float(t.get("last_active_at") or 0), uts or 0)
            if la <= 0 or (uts is not None and uts >= la):
                t["last_active_at"] = int(uts if uts and uts >= la else now)
            if la > 0 and not ns and now - la >= STALE_THREAD_DAYS * 86400:
                self._close_th(rt, t, stale=True)

    def retire_chat(self, ch, rsn):
        st = self.state
        [st[k].pop(ch, None) for k in ("chats", "history_seen", "help_sent", "pending_images")]
        ch in st["group_chats"] and st["group_chats"].remove(ch)
        st["history_cursors"].pop(f"chat:{ch}", None)
        [self._close_th(rt, th) for rt, th in st["threads"].items() if th.get("chat_id") == ch]
        log(f"retired unreachable chat {ch}: {' '.join(str(rsn).split())[:240]}")
        self.persist()

    def _ret_or_close(self, rt, t, err):
        self.retire_chat(str(t["chat_id"]), err) if t.get("chat_id") else (self._close_th(rt, t), self.persist())

    def forward_note(self, rt, t, n):
        k, url = f"gl-{t['iid']}-{n['id']}", f"{self.issue_url(t['project'], t['iid'])}#note_{n['id']}"
        try:
            self.reply(rt, self.render_note(t, n), k)
            return True
        except BridgeError as e:
            if is_retired_chat_error(e):
                t["closed"] = True
                self._ret_or_close(rt, t, e)
                return True
            t["fails"] = t.get("fails", 0) + 1
            if t["fails"] < NOTE_RETRIES:
                return False
        return bool(_try(lambda: (self.reply(rt, f"{self.issue_ref(t['project'], t['iid'])} 有新评论没能搬过来，见 [GitLab]({url})。", f"{k}-link"), True)[1], False))

    def render_note(self, t, n):
        url = f"{self.issue_url(t['project'], t['iid'])}#note_{n['id']}"
        bd = _FOLD.sub(f"[查看完整内容]({url})", secretary_module().strip_kind_tag(n.get("body") or "")[0])
        bd = bd[:2500].rstrip() + f"\n\n…全文见 [GitLab]({url})" if len(bd) > 2500 else bd
        who = n.get("author", {}).get("name") or n.get("author", {}).get("username", "?")
        return f"**{who}**（[{self.issue_ref(t['project'], t['iid'])}]({url})）：\n{bd}"

    def poll_history(self):
        if not self.history_requested.is_set() and self.now() < self.next_history_poll:
            return
        self.history_requested.clear()
        try:
            self.catch_up()
        except BridgeError as err:
            if PB.is_transient_network_error(err):
                (nt := self._history_tracker.record_failure(err)) and log(nt)
                self.next_history_poll = self.now() + PB.compute_step_backoff(
                    60, self._history_tracker.consecutive_failures, (60, 120, 180))
                return
            self.next_history_poll = self.now() + 60
            raise
        (rc := self._history_tracker.record_success()) and log(rc)
        self.next_history_poll = self.now() + 60

    def catch_up(self):
        ums, st = int(self.now()) * 1000, self.state
        cur, eiso = st["history_cursors"], iso_local(ums / 1000)
        def run_j(kd, ch, rt, k, args, sms=0):
            try:
                self._read_hist(args, ch, rt, sms)
                cur[k] = ums
            except (BridgeError, KeyError, ValueError) as e:
                if is_retired_chat_error(e):
                    self.retire_chat(ch, e) if kd == "chat" else self._ret_or_close(rt, st["threads"][rt], e)
                elif isinstance(e, BridgeError) and PB.is_transient_network_error(e):
                    raise
                else:
                    log(f"catch-up skip {kd} {rt or ch}: {e}")
        for c, ms in list(st["chats"].items()):
            s = max(cur.setdefault(f"chat:{c}", ms) - 120_000, 0) // 60_000 * 60_000
            run_j("chat", c, "", f"chat:{c}",
                  ["im", "+chat-messages-list", "--chat-id", c, "--order", "asc", "--start", iso_local(s / 1000), "--end", eiso])
        rts = [(r, t["chat_id"]) for r, t in st["threads"].items() if not t.get("closed")]
        for r, c in rts:
            s = max(cur.get(f"thread:{r}", 0) - 120_000, 0) // 60_000 * 60_000
            run_j("thread", c, r, f"thread:{r}", ["im", "+threads-messages-list", "--thread", r, "--order", "desc"], s)
        for ch, sn in st["history_seen"].items():
            cut = (min([cur.get(f"chat:{ch}", 0), *(cur.get(f"thread:{r}", 0) for r, c in rts if c == ch)]) - 120_000) // 60_000 * 60_000
            st["history_seen"][ch] = {mid: ms for mid, ms in sn.items() if ms >= cut}

    def _read_hist(self, args, ch, rt="", sms=0):
        tk, used, reps = "", set(), []
        while True:
            ext = ["--no-reactions", "--page-size", "50", *(["--page-token", tk] if tk else ())]
            d, hit = (self.lark(args + ext).get("data") or {}), False
            for it in d.get("messages", ()):
                m = normalize_history(it, default_root=rt)
                m["chat_id"] = ch
                if rt and 0 < m["create_ms"] < sms:
                    hit = True
                    continue
                ch in self.state["group_chats"] and m.__setitem__("chat_type", "group")
                reps.append(m) if rt else self.handle(m)
            if hit or not d.get("has_more"):
                break
            tk = d.get("page_token") or ""
            _req(bool(tk) and tk not in used, "history pagination did not advance")
            used.add(tk)
        [self.handle(m) for m in reversed(reps)]


def secretary_module():
    global _SEC
    _SEC = _SEC or load_script("secretary.py")
    return _SEC


def secretary_agent_module():
    global _SA
    _SA = _SA or load_script("secretary_agent.py")
    return _SA


def direct_agent_module():
    global _DA
    _DA = _DA or load_script("direct_agent.py")
    return _DA


normalize_event = lambda e: dict(
    message_id=e.get("message_id") or e.get("id"), chat_id=e.get("chat_id"), chat_type=e.get("chat_type"),
    sender_id=e.get("sender_id"), sender_name=e.get("sender_name") or "", sender_type=e.get("sender_type"),
    content=e.get("content") or "", mentions=e.get("mentions") or [], root_id=e.get("root_id") or "",
    reply_to=e.get("reply_to") or e.get("parent_id") or "", message_type=e.get("message_type") or "",
    thread_id=e.get("thread_id") or "", create_ms=int(e.get("create_time") or 0),
)


def normalize_history(m, default_root=""):
    s = m.get("sender") or {}
    return dict(
        message_id=m.get("message_id"), chat_id=m.get("chat_id"), sender_id=s.get("id"), sender_name=s.get("name"),
        sender_type="user" if s.get("sender_type") == "user" else "bot", content=m.get("content") or "",
        mentions=m.get("mentions") or [], reply_to=m.get("parent_id") or m.get("reply_to") or "",
        root_id=default_root if default_root and m.get("message_id") != default_root else (m.get("root_id") or ""),
        message_type=m.get("msg_type") or "", thread_id=m.get("thread_id") or "", create_ms=_fms(m.get("create_time")),
        deleted=bool(m.get("deleted")),
    )


_ktok = lambda sp: os.environ.get("HWF_GITLAB_USER_TOKEN") or (read_keychain(sp["service"], sp["account"]) if sp else "")
def watched_scripts(bd=None):
    root = bd or Path(__file__).resolve().parent
    core = tuple(sorted((root / "hwf_core").glob("*.py"))) if (root / "hwf_core").is_dir() else ()
    return tuple(root / n for n in (
        "feishu-bridge.py active_locks.py direct_agent.py gitlab_projects.py secretary.py secretary_agent.py task_intent.py "
        "jev_client.py jev_gates.py poll_backoff.py role_config.py"
    ).split()) + core
def _term_kids(*_):
    [p.terminate() for p in CHILDREN if p.poll() is None]
    for p in CHILDREN:
        _try(lambda p=p: p.wait(timeout=10)) is None and p.poll() is None and p.kill()


def reload_targets(bd=None) -> tuple[tuple[Path, tuple[str, ...]], ...]:
    root = bd or Path(__file__).resolve().parent
    return (
        (root / "feishu-bridge.py", (
            "Bridge.handle", "Bridge.poll_gitlab", "Bridge.gitlab_poll_snapshot",
            "Bridge.poll_history", "Bridge.poll_recalls", "main", "watched_scripts",
        )),
        (root / "secretary.py", ("Secretary.poll", "Secretary.patrol", "Secretary.watched")),
        (root / "secretary_agent.py", ("SecretaryAgent.run",)),
        (root / "direct_agent.py", ("DirectAgentManager.start_or_send", "DirectAgentManager.poll")),
        (root / "task_intent.py", ("validate_intent",)),
    )


def reloadable_changes(base, paths, *, verify=(), lock_path=None):
    return _core_reloadable_changes(base, paths, verify=verify, logger=log, lock_path=lock_path)


def read_event_status(lines, hreq):
    for ln in lines:
        log(f"lark: {(s := ln.strip())}")
        s in ("[source] feishu-websocket: connected", "[event] ready event_key=im.message.receive_v1") and hreq.set()


def _consume(out, hreq):
    bo = 5
    while True:
        CHILDREN[:] = [c for c in CHILDREN if c.poll() is None]
        p = subprocess.Popen(["lark-cli", "event", "consume", "im.message.receive_v1", "--as", "bot"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        CHILDREN.append(p)
        threading.Thread(target=read_event_status, args=(p.stderr, hreq), daemon=True).start()
        for ln in p.stdout:
            if (s := ln.strip()) and (obj := _try(lambda s=s: json.loads(s))) is not None:
                out.put(obj)
                bo = 5
            elif s:
                log(f"bad event line: {s[:200]}")
        log(f"lark-cli exited rc={p.wait()}, retry {bo}s")
        time.sleep(bo)
        bo = min(bo * 2, 300)


def main(argv=None):
    global _ELOG
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="检查配置与机器人后退出")
    args = ap.parse_args(argv)
    try:
        _req((cfg := load_json(CONFIG_PATH, None)) is not None, f"缺少配置 {CONFIG_PATH}")
        cfg.setdefault("gitlab_host", (load_json(INBOX_CONFIG_PATH, {}) or {}).get("host"))
        _req(all(cfg.get(k) for k in ("gitlab_host", "default_project", "users")), "配置缺少必填项")
        lk = None if args.check else lock_bridge(STATE_PATH)
        tok, st = _ktok(cfg.get("gitlab_token_keychain")), load_json(STATE_PATH, {})
        br = Bridge(cfg, st, user_token=tok, persist=lambda: save_json(STATE_PATH, st))
        bd = br.lark(["api", "GET", "/open-apis/bot/v3/info"]).get("data") or {}
        cfg.setdefault("bot_open_id", bd.get("open_id"))
        bd.get("app_id") and cfg.setdefault("bot_app_id", bd["app_id"])
        who = br.api("user", as_user=True)["username"] if tok else None
    except BridgeError as e:
        return print(f"失败：{e}", file=sys.stderr) or 1
    print(f"GitLab {cfg['gitlab_host']} {cfg['default_project']} agent={br.agent} user={who or '无'} bot={bd.get('app_name')}")
    if args.check or not who:
        return 0 if (args.check and who) else 1
    _ELOG = STATE_PATH.parent / "feishu-bridge-events.log"
    [signal.signal(sig, lambda *_: (_term_kids(), sys.exit(0))) for sig in (signal.SIGTERM, signal.SIGINT)]
    evs = queue.Queue()
    threading.Thread(target=_consume, args=(evs, br.history_requested), daemon=True).start()
    shutil.rmtree(MEDIA_DIR, ignore_errors=True)
    _try(br.poll_history)
    save_json(STATE_PATH, st)
    ws, poll, npoll = watched_scripts(), int(cfg.get("poll_seconds", 30)), 0.0
    base, ptr = snapshot_mtimes(ws), PB.PollFailureTracker(heartbeat_every=0, label="poll")
    while True:
        try:
            br.handle(normalize_event(evs.get(timeout=1)))
            save_json(STATE_PATH, st)
        except queue.Empty:
            pass
        except (BridgeError, KeyError, ValueError) as err:
            log(f"handle failed: {err}")
            save_json(STATE_PATH, st)
        _try(br.poll_history)
        if _try(br.poll_recalls):
            save_json(STATE_PATH, st)
        if _try(br.poll_direct_sessions):
            save_json(STATE_PATH, st)
        if time.time() < npoll:
            continue
        perr, snap, wi = None, None, {}
        try:
            wi = br.secretary.watched() if br.secretary.chat else {}
            snap = br.gitlab_poll_snapshot(wi)
            br.poll_gitlab(snap, wi)
        except (BridgeError, KeyError, ValueError) as err:
            perr = err
        if snap is not None and not (perr and PB.is_transient_network_error(perr)):
            for lbl, fn in (("secretary", lambda: br.secretary.poll(snapshot=snap, watched=wi)),
                            ("patrol", br.secretary.patrol)):
                try:
                    fn()
                except Exception as err:
                    if PB.is_transient_network_error(err):
                        perr = err
                        break
                    log(f"{lbl} failed: {err!r}")
        if perr is not None:
            (nt := ptr.record_failure(perr)) and log(nt)
            dl = PB.compute_step_backoff(poll, ptr.consecutive_failures, (30, 60, 180)) if PB.is_transient_network_error(perr) else poll
            npoll = time.time() + dl
        else:
            (rc := ptr.record_success()) and log(rc)
            npoll = time.time() + poll
        save_json(STATE_PATH, st)
        if evs.empty() and (
            ch := reloadable_changes(base, ws, verify=reload_targets(), lock_path=STATE_PATH.with_name("updating.lock"))
        ):
            log(f"reloading: {', '.join(p.name for p in ch)}")
            _term_kids()
            lk is not None and lk.close()
            os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
