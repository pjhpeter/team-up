"""秘书：私聊统一窗口，负责转达交付消息、白天每半小时巡检、现状问答与用户快速回复转发。"""

import hashlib, json, os, re, subprocess, sys, time
from contextlib import suppress
from pathlib import Path
from urllib.parse import quote, urlsplit

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import herdr_runtime as _HR
from hwf_core import memory as _MEM
from hwf_core.io import BoundedListIndex, JSON_CACHE, atomic_write_json, load_script
from hwf_core.state_docs import (
    NO_USER_TODO_RE as _NO_TD, TERMINAL_STATUS, is_active_delivery_status,
    is_cancelled_status, is_no_user_todo, is_terminal_status, parent_subtask_wait, read_state_top,
)

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
STALE_FOLLOW_DAYS = 14
_FWD_CAP = 2000
BOOT_ERROR_GRACE_S, BOOT_STALL_S = 60, 600
WAITING_LABEL, SHIP_LABEL = "状态:等你处理", "状态:待上线"
PATROL_PAUSE_COMMANDS = frozenset("/暂停巡检 /移出巡检 /暂停跟踪 /mute-patrol /patrol-pause".split())
PATROL_RESUME_COMMANDS = frozenset("/恢复巡检 /加入巡检 /恢复跟踪 /unmute-patrol /patrol-resume".split())
UNTRACK_COMMANDS = frozenset("/取消跟踪 /停止跟踪 /移出跟踪 /踢出跟踪 /untrack".split())
PATROL_ALL_WORDS = frozenset("全部 所有 all *".split())
PATROL_NATURAL_HINTS = (
    "巡检", "巡查", "取消跟踪", "停止跟踪", "移出跟踪", "踢出跟踪", "提出跟踪",
    "移出清单", "踢出清单", "恢复跟踪", "停止跟进", "不再跟进", "取消跟进",
    "不再跟踪", "别再跟踪", "不要再跟踪", "别跟踪", "不用跟踪", "不用再巡查", "不再巡查",
)
REOPEN_NATURAL_HINTS = ("重新打开", "重开", "再次打开", "重新开启")
_NO_RES_CMD = frozenset("/status /免打扰 /quiet /详尽 /verbose".split())
_PMARK = ("半小时巡检", "已暂停巡检", "移出巡检", "暂停巡检", "恢复巡检")
_ST_TX = {"working": "正在干活", "idle": "空闲", "done": "空闲", "blocked": "卡在确认界面", "error": "报错停住", "unknown": "状态不明"}
_ROLE = {
    "arch": "架构师", "arch-lite": "方案作者", "precheck": "取证", "code-review": "代码评审",
    "test-writer": "写用例", "test": "测试", "test-desktop": "桌面测试", "test-herdr": "测试",
    "dev": "开发", "dev-fe": "前端开发", "dev-be": "后端开发",
}
_DEF_MDL = {"tool": "pi", "model": "jc-gpt/gpt-6.1-terra", "thinking": "medium", "timeout_s": 120}
_QFWD = frozenset("todo risk answer delivery-done".split())
KIND_TAG = re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*")
RECEIPT = re.compile(
    r"^(@\S+\s+)?已收到(，已转交目标 issue \S+ 的消息，等待调度者回复。"
    r"|目标 issue \S+ 的消息。目前没有在线负责人，已转交调度入口，等待接手后回复。)$"
)
INBOX_ACK = re.compile(
    r"^(@\S+\s+)?(?:开始跑交付流程[^\n]*?。已收到(?:，已转交目标 issue \S+|目标 issue \S+)[^\n]*"
    r"|已切到(?:免打扰|详尽)模式，[^\n]*|已清空调度者上下文（新会话\s+`[^`]+`），它会按任务记录接着做。)$"
)
QUIET_ARCHIVE_NOTE = re.compile(
    r"^(?:#+\s*|\*\*)?(?:步骤\s*\d+[a-zA-Z]?\s*完成(?:[:：\s*]|$)|待定清单(?:\s|$)"
    r"|\d{4}-\d{2}-\d{2}\s*·\s*来自\s*#\d+|(?:已评审(?:验收|测试)?用例|测试用例（已评审）|"
    r"\d+\s*最终技术方案[^\n]*（已确认）)|(?:根\s*issue\s*)?汇总分支(?:基线|创建|记录)"
    r"|本轮[^\n]{1,40}通过，整项需求尚未完成|(?:代码|方案|用例)评审通过(?:\s|$|[：:，。*])"
    r"|(?:国内|国际|海外|测试环境)?冒烟(?:首轮|第\s*[0-9一二三四五六七八九十]+\s*轮))"
)
_UACT = re.compile(r"需要你决定|等你确认|待你确认|请确认|请回复|请授权|请合并|请测试|请处理|选一个")
_ST_VB = re.compile(r"^- 通知模式：详尽", re.M)
_WSTAGE = re.compile(r"待上线|等待?(?:用户|发起人)|等你处理|待用户|对话模式|只读分析|已交付|已关闭|已取消|收尾完成")
_FOLD, _BARE = re.compile(r"<details>.*?</details>", re.S), re.compile(r"(?<![\[\w/&])#(\d+)(?!\d)")
_LINKIFY_RE = re.compile(
    r"\[[^\]]*\]\([^)\s]+\)"
    r"|\[父[^\]\n]*\]"
    r"|https?://[^\s<>()\[\]\"'，。；！？、]+"
    r"|(?<![\w./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)(?!\d)"
    r"|(?<![\[\w/&])#(\d+)(?!\d)"
)
_MDLNK = re.compile(r"\[([^\]]*)\]\(https?://[^)\s]+\)")
_UST = re.compile(r"[（(]\s*https?://[^\s（）()]+\s*[）)]|https?://[^\s（）()，。；]+")
_LPFX = re.compile(r"^(?:[#>*\-\s]+|@\S+\s+)+")
_UTAIL = re.compile(r"https?://[^/\s]+/(.+?)/-/(?:issues|work_items)/(\d+)")
INTRO = (
    "我是你的秘书，所有需求在此跟进：拍板/提问/交卷实时转发（默认免打扰，/详尽 全转）；"
    "白天半小时巡检，直接说话就能查进度、转达调度者、暂停/恢复巡检、设临时静音（如「停止巡查到明早9点」）、读写长期记忆，"
    "也可直接拉起本机配置好的 Agent 处理轻量修改/运维任务（如 `/agent <仓库> <指令>`）。"
)
_LAZY = dict(
    _AL="active_locks.py", _GP="gitlab_projects.py", _INTENT="task_intent.py",
    _JC="jev_client.py", _JG="jev_gates.py", _PB="poll_backoff.py", _RC="role_config.py",
    _SA="secretary_agent.py",
)
_FS, _UNSET, _EXP_CACHE = None, object(), ("", frozenset())


def __getattr__(name):
    if fn := _LAZY.get(name):
        globals()[name] = mod = load_script(fn)
        return mod
    raise AttributeError(name)


_mod = lambda n: globals()[n] if n in globals() else __getattr__(n)
_isd = lambda x: isinstance(x, dict)
_ts = lambda v: _mod("_GP").gitlab_timestamp(v)
canon = lambda u: _mod("_GP").canon_issue_url(u)
_s = lambda v: str(v or "").strip()
_uref = lambda u: (m.group(1), int(m.group(2))) if (m := _UTAIL.match(u)) else None
strip_kind_tag = lambda t: (KIND_TAG.sub("", t).strip(), m.group(1) if (m := KIND_TAG.search(t)) else None)
_ip = lambda p, i, tail="": f"projects/{quote(p, safe='')}/issues/{i}{tail}"
_act_own = lambda o: bool(o.get("task")) and is_active_delivery_status(o.get("status"))
_ago = lambda s: (
    "刚刚" if s < 90 else f"{int(s // 60)} 分钟前" if s < 5400
    else f"{int(s // 3600)} 小时前" if s < 172800 else f"{int(s // 86400)} 天前"
)
_trim = lambda mp, lim: [mp.pop(k, None) for k in (list(mp)[:-lim] if len(mp) > lim else ())]


def _try(fn, d=None):
    with suppress(Exception):
        return fn()
    return d


def find_scheduler():
    global _FS
    _FS = _FS or load_script("find-scheduler.py")
    return _FS


def _exp_iids(text):
    global _EXP_CACHE
    if not text:
        return frozenset()
    if _EXP_CACHE[0] != text:
        _EXP_CACHE = (text, frozenset(_mod("_INTENT").extract_explicit_iids(text, filter_quantity=True)))
    return _EXP_CACHE[1]


class Secretary:
    AGENT_RETRY_DELAYS = (1.0, 2.0)
    _log = lambda self, m: fn(m) if callable(fn := getattr(self.bridge, "log", None)) else None
    _canon = staticmethod(canon)
    _fmt_ago = staticmethod(_ago)
    _is_receipt = staticmethod(lambda body: bool(RECEIPT.match(strip_kind_tag(body or "")[0])))
    _clean_note_excerpt = staticmethod(lambda body, cap=320: _FOLD.sub("", strip_kind_tag(body or "")[0]).strip()[:cap])
    ref = lambda self, p, i: _mod("_GP").format_issue_ref(p, i, getattr(self.bridge, "project", ""))
    chat = property(lambda self: str(self.state.get("chat_id") or ""))
    is_patrol_paused = lambda self, u: canon(u) in self.state.get("patrol_paused", {})
    is_untracked = lambda self, u: canon(u) in self.state.get("untracked", {})
    is_tracking = lambda self, u: canon(u) in self.state["issues"]
    auto_resume_patrol = lambda self, u, t="": bool(
        (not t or self.should_auto_resume_text(t)) and self.resume_patrol(u)[0])
    task_line = lambda self, u, iss: st["line"] if (st := self._task_status(u, iss)) else ""
    should_auto_resume_text = staticmethod(
        lambda t: bool(s := _s(t)) and s.split(None, 1)[0].lower() not in _NO_RES_CMD)
    pending_review_count = staticmethod(lambda ls: sum(
        "你已回复，等调度者接着处理" not in l and any(k in l for k in ("等你处理", "卡在确认界面", "已待上线，但调度者没 @你", "状态:待上线"))
        for l in ls))
    is_patrol_quiet_hours = staticmethod(lambda now: (h := time.localtime(now).tm_hour) >= 23 or h < 9)

    def active_quiet_mode(self, now=None):
        q = self.state.get("quiet_mode")
        if not _isd(q):
            return None
        cur = float(self.bridge.now() if now is None else now)
        until = q.get("until")
        if until is not None and cur >= float(until):
            self.state.pop("quiet_mode", None)
            return None
        return dict(q)

    def set_quiet_mode(self, *, until=None, scope="patrol", reason=""):
        ent = {
            "until": float(until) if until is not None else None,
            "scope": "all" if scope == "all" else "patrol",
            "set_at": float(self.bridge.now()),
            "reason": _s(reason),
        }
        self.state["quiet_mode"] = ent
        return dict(ent)

    def clear_quiet_mode(self):
        return self.state.pop("quiet_mode", None) is not None

    def is_patrol_silenced(self, now=None):
        cur = float(self.bridge.now() if now is None else now)
        return self.is_patrol_quiet_hours(cur) or self.active_quiet_mode(cur) is not None

    def is_all_silenced(self, now=None):
        q = self.active_quiet_mode(now)
        return bool(q and q.get("scope") == "all")

    def quiet_mode_summary(self, now=None):
        q = self.active_quiet_mode(now)
        if not q:
            return "未开启临时静音（默认夜间 23:00–09:00 自动静音巡检与空转告警）。"
        sc = "全量免打扰（暂停所有主动通知，到期或解除后补发）" if q.get("scope") == "all" else "仅静音巡检与空转告警（任务新提问/交卷照常转达）"
        ut = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(q["until"]))) if q.get("until") is not None else "手动解除前"
        return f"已开启临时静音：{sc}，持续至 {ut}。"

    def flush_held(self):
        if self.is_all_silenced():
            return 0
        held, issues, sent = self.state.get("held") or {}, self.state.get("issues") or {}, 0
        for u in list(held):
            pend = list(held.get(u) or ())
            if not pend:
                held.pop(u, None)
                continue
            kn = issues.get(u) or self.watched().get(u)
            if not _isd(kn):
                held.pop(u, None)
                continue
            self.flush(u, kn, pend)
            sent += len(pend)
        return sent
    review_load_banner = classmethod(lambda cls, ls: (
        f"⚠️ 当前有 {p} 个需求同时等你拍板或确认上线（达到审核提醒阈值 3），建议先集中批处理完再开新任务。"
        if (p := cls.pending_review_count(ls)) >= 3 else ""
    ))
    standby_note_since = staticmethod(lambda k: None if "last_note" in k else (
        float(s) if (s := k.get("standby_since") or (k.get("last_agent_at") if k.get("standby") else None))
        else None
    ))
    target = lambda self, m: next(
        (canon(self.state["msgs"][k]) for k in (m.get("reply_to"), m.get("root_id"))
         if k and k in self.state["msgs"]), None
    )

    def __init__(self, bridge, home=HWF_HOME, memory_root=None, team_memory_root=None):
        st = bridge.state.setdefault("secretary", {})
        [st.setdefault(k, {}) for k in (
            "issues", "followed", "msgs", "held", "announced", "patrol_paused", "patrol_msgs", "untracked",
        )]
        st.setdefault("recent", [])
        st.setdefault("forwarded_notes", [])
        bcfg = getattr(bridge, "cfg", None) or {}
        # 测试或调用方显式指定隔离 memory_root 且未指定 team_memory_root 时，禁用默认宿主机 team-memory 防串读
        eff_team_root = "" if (memory_root is not None and team_memory_root is None) else team_memory_root
        self.__dict__.update(
            bridge=bridge, home=home, state=st, _ipth=home / "state" / "gitlab-inbox.json",
            _upth=home / "state" / "untracked-issues.json",
            _fwd_idx=BoundedListIndex(st["forwarded_notes"], _FWD_CAP),
            _lo_u=[], _lo_e=[], _ic=(None, set(), set(), set()), _kc=(None, {}, {}),
            _ecfg=dict(bcfg.get("secretary") or {}), _explicit_memory_root=memory_root,
            _explicit_team_memory_root=eff_team_root,
            intent_error=None, intent_diag="",
            jev=getattr(bridge, "jev", None) or _mod("_JC").JevClient(
                bcfg.get("typesafe") if "typesafe" in bcfg else None))
        self._merge_links()
        self._mcfg()

    @property
    def memory_root(self):
        return _MEM.resolve_memory_root(self._explicit_memory_root)

    @property
    def team_memory_root(self):
        return _MEM.resolve_team_memory_root(self._explicit_team_memory_root)

    _inb = lambda self: raw if _isd(raw := JSON_CACHE.get(self._ipth, default={}, copy=False)) else {}
    _repos = lambda self: dict(raw.get("projects") or {}) if _isd(
        raw := JSON_CACHE.get(self.home / "gitlab-inbox.local.json", default={}, copy=False)) else {}

    def _is_forwarded(self, nid):
        fn = self.state.setdefault("forwarded_notes", [])
        return self._fwd_idx.contains(fn, nid)

    def _mark_forwarded(self, nid):
        if isinstance(nid, int):
            fn = self.state.setdefault("forwarded_notes", [])
            self._fwd_idx.add(fn, nid)

    def _inbox_health(self):
        raw = JSON_CACHE.get(self._ipth, default=None, copy=False)
        if raw is None:
            return ({}, "unreadable" if self._ipth.exists() else "missing")
        if not _isd(raw):
            return ({}, "invalid")
        host = _s(getattr(self.bridge, "host", "")).lower()
        if host:
            hosts = {
                nl for b in ("origins", "watched_issues")
                for u in (raw.get(b) or ())
                if isinstance(u, str) and (nl := urlsplit(u.strip()).netloc.lower())
            }
            if hosts and host not in hosts:
                return (raw, f"foreign-host:{','.join(sorted(hosts))}")
        return (raw, "ok")

    def _mcfg(self):
        self.cfg = _mod("_RC").resolve_service_role(
            "secretary", overrides=self._ecfg, defaults=_DEF_MDL, hwf_home=self.home)
        return self.cfg

    def _dref(self, iss):
        p, i = str(iss.get("project") or "").strip().strip("/"), int(iss["iid"])
        if pid := iss.get("parent_iid"):
            pp = _mod("_GP").extract_project_from_web_url(str(iss.get("parent_url") or ""))
            if pp and p and pp != p:
                return f"父 {pp}#{pid} → 子 {p}#{i}"
            return f"{f'{p} ' if p else ''}父#{pid} → 子#{i}"
        return self.ref(p, i)

    def _ok_proj(self, p):
        fn = getattr(self.bridge, "is_project_allowed", None)
        return bool(p) and (bool(fn(p)) if callable(fn) else p == getattr(self.bridge, "project", ""))

    def _merge_links(self):
        st = self.state
        for u in [k for k in st["issues"] if canon(k) != k]:
            old, cu = st["issues"].pop(u), canon(u)
            if cu not in st["issues"] or old.get("last_note", 0) > st["issues"][cu].get("last_note", 0):
                st["issues"][cu] = old
        for u in [k for k in st["held"] if canon(k) != k]:
            cu, sn = canon(u), set()
            st["held"][cu] = [e for e in sorted(st["held"].get(cu, []) + st["held"].pop(u), key=lambda x: x["id"])
                              if not (e["id"] in sn or sn.add(e["id"]))]
        st["msgs"] = {m: canon(u) for m, u in st["msgs"].items()}
        for b in ("followed", "patrol_paused", "untracked"):
            mp = st.setdefault(b, {})
            [mp.setdefault(canon(u), mp.pop(u)) for u in [k for k in mp if canon(k) != k]]
        pm = st.setdefault("patrol_msgs", {})
        [pm.__setitem__(m, list(dict.fromkeys(canon(str(u)) for u in us if u)))
         for m, us in list(pm.items()) if isinstance(us, list)]

    def learn(self, chat):
        if chat and chat != self.chat:
            first = not self.chat
            self.state.update(chat_id=chat, last_patrol=self.bridge.now(), last_digest="")
            first and self.say(INTRO, f"sec-intro-{chat}")

    def _record_push(self, mid, text, issue_refs=()):
        if not self.chat or not text:
            return
        users = getattr(self.bridge, "users", None) or {}
        if not users:
            return
        _try(lambda: _mod("_SA").record_bot_push(
            self.bridge.state, self.chat, text, now=float(self.bridge.now()),
            msg_id=str(mid or ""), issue_refs=issue_refs, owner_senders=list(users.keys()),
        ))

    def say(self, md, key):
        d = self.bridge.lark(["im", "+messages-send", "--chat-id", self.chat,
                              "--markdown", "-", "--idempotency-key", key[:50]], stdin=md)
        return str((d.get("data") or {}).get("message_id") or "")

    known_tasks = lambda self: {
        cu: it for u, it in {**self.watched(), **self.state["issues"]}.items()
        if (p := str(it.get("project") or "")) and isinstance(i := it.get("iid"), int)
        and self._ok_proj(p) and (cu := canon(u)) == canon(self.bridge.issue_url(p, i))
    }

    def single_task_url(self, text):
        gp = _mod("_GP")
        if len(ls := set(gp.find_issue_urls(text))) == 1:
            u = next(iter(ls))
            with suppress(ValueError):
                p, i = gp.parse_issue_url(self.bridge.host, u)
                if self._ok_proj(p) and all(m.group(1) == str(i) for m in _BARE.finditer(text)):
                    return u
        return None

    def remember_message(self, mid, url):
        mid and url and (self.state["msgs"].__setitem__(mid, canon(url)), _trim(self.state["msgs"], 500))

    remember_reply = lambda self, mid, text: (
        mid and (u := self.single_task_url(text)) and u in self.known_tasks() and self.remember_message(mid, u)
    )

    def _write_untracked_mirror(self):
        ut = self.state.get("untracked") or {}
        with suppress(OSError):
            atomic_write_json(self._upth, ut, compact=True)

    def _untrack_revived(self, cu, inb):
        ut = (self.state.get("untracked") or {}).get(cu)
        if not _isd(ut):
            return False
        uat, old_ek = float(ut.get("untracked_at") or 0.0), _s(ut.get("event_key"))
        for ru, it in (inb.get("watched_issues") or {}).items():
            if not _isd(it) or canon(ru) != cu:
                continue
            ek = _s(it.get("event_key"))
            uts = _ts(it.get("updated_at") or "")
            if ek and ek != old_ek and not ek.startswith("user-assigned:") and (uts <= 0 or uts > uat - 2.0):
                return True
        la_map = inb.get("launched_at") or {}
        if _isd(la_map):
            proj, iid = _s(ut.get("project")), ut.get("iid")
            tid = f"{proj.replace('/', '-')}-{iid}" if proj and iid is not None else ""
            for k, v in la_map.items():
                if ((canon(str(k)) == cu or (tid and str(k) == tid))
                        and isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > uat + 1.0):
                    return True
        return False

    def untrack(self, url, *, project="", iid=None, title=""):
        cu, st = canon(url), self.state
        kn = st["issues"].get(cu) or st.get("patrol_paused", {}).get(cu) or self.watched().get(cu) or {}
        if (not project or iid is None) and kn.get("project") and isinstance(kn.get("iid"), int):
            project, iid = project or str(kn["project"]), int(kn["iid"]) if iid is None else iid
        elif (not project or iid is None) and hasattr(self.bridge, "host"):
            pp, pi = _mod("_GP").parse_issue_url(self.bridge.host, cu)
            project, iid = project or pp, pi if iid is None else iid
        if not project or iid is None:
            raise ValueError(f"cannot determine project/iid for untrack: {url}")
        rt = title or str(kn.get("title") or "")
        inb, ek = self._inb(), ""
        for ru, it in (inb.get("watched_issues") or {}).items():
            if _isd(it) and canon(ru) == cu:
                ek = _s(it.get("event_key"))
                rt = rt or _s(it.get("title"))
                break
        ut = st.setdefault("untracked", {})
        was_tracked = (
            cu in st["issues"] or cu in st.get("patrol_paused", {})
            or cu in st.get("followed", {}) or cu in self.watched()
        )
        already = cu in ut and not was_tracked
        now = float(self.bridge.now() if hasattr(self.bridge, "now") else time.time())
        self._drop_issue(cu)
        ent = ut[cu] = {
            "project": project, "iid": int(iid), "title": rt, "untracked_at": now,
            **({"event_key": ek} if ek else {}),
        }
        self._write_untracked_mirror()
        return (not already), ent

    def retrack(self, url):
        cu, ut = canon(url), self.state.get("untracked")
        if _isd(ut) and ut.pop(cu, None) is not None:
            self._write_untracked_mirror()
            return True
        return False

    def watched(self):
        fd, rp, inb, b = {}, self._repos(), self._inb(), self.bridge
        ut = self.state.get("untracked") or {}
        if ut:
            for cu in list(ut):
                if self._untrack_revived(cu, inb):
                    self.retrack(cu)
            ut = self.state.get("untracked") or {}
        for u, o in (inb.get("origins") or {}).items():
            cu = canon(u)
            if cu in ut:
                continue
            sub = (dict(is_subtask=True, parent_iid=int(o["parent_iid"]), parent_url=str(o.get("parent_url") or ""),
                        release_mode=str(o.get("release_mode") or "")) if o.get("parent_iid") else {})
            reop = {}
            if (isinstance(o.get("reopened_at"), (int, float)) and not isinstance(o.get("reopened_at"), bool)
                    and float(o["reopened_at"]) > 0):
                reop["reopened_at"] = float(o["reopened_at"])
                if _s(o.get("reopen_actor")):
                    reop["reopen_actor"] = _s(o.get("reopen_actor"))
                if _s(o.get("reopen_excerpt")):
                    reop["reopen_excerpt"] = _s(o.get("reopen_excerpt"))
            fd[cu] = dict(project=o["project"], iid=int(o["iid"]), repo=o.get("repo") or rp.get(o["project"], ""),
                          notify=o.get("notify", ""), initiator=o.get("initiator", ""), standby=False, **sub, **reop)
        fu, iss_d = {canon(u) for u in (inb.get("followed") or ())}, self.state["issues"]
        for is_w, src in ((True, inb.get("watched_issues") or {}), (False, self.state.get("followed") or {})):
            for u, it in src.items():
                if _isd(it) and (cu := canon(u)) not in fd and cu not in ut and (p := str(it.get("project") or "")) and isinstance(i := it.get("iid"), int):
                    wx = (dict(watch_kind=str(it.get("kind") or ""), watch_actor=str(it.get("actor") or ""),
                               **({"reopen_excerpt": _s(it.get("excerpt"))}
                                  if str(it.get("kind") or "") == "reopened" and _s(it.get("excerpt")) else {}))
                          if is_w else {})
                    fd[cu] = dict(project=p, iid=i, repo=rp.get(p, ""), title=str(it.get("title") or ""),
                                  standby=bool(is_w and it.get("status") == "standby" and cu not in fu
                                               and not iss_d.get(cu, {}).get("relayed_from_feishu")), **wx)
        for t in b.state.get("threads", {}).values():
            if not t.get("closed") and (cu := canon(b.issue_url(t["project"], t["iid"]))) not in ut:
                fd.setdefault(cu, {"project": t["project"], "iid": int(t["iid"]), "repo": rp.get(t["project"], "")})
        return fd

    def _gl_err(self, err, u, lbl, on_404):
        if _mod("_GP").is_gitlab_not_found_error(err):
            return bool(on_404()) and False
        if _mod("_PB").is_transient_network_error(err):
            raise err
        self._log(f"secretary {lbl} failed for {u}: {err}")
        return True

    def announce_watched_issues(self, snapshot=None):
        if not self.chat or self.is_all_silenced():
            return
        ann, pp = self.state.setdefault("announced", {}), self.state["patrol_paused"]
        mk = lambda u, ek, dr=False: (ann.__setitem__(u, ek), _trim(ann, 300), dr and pp.pop(u, None))
        vb_m = {"assigned_user": "指派给了你", "mentioned_user": "提及了你", "assigned_agent": "指派给了机器人"}
        for ru, it in (self._inb().get("watched_issues") or {}).items():
            if not _isd(it):
                continue
            u, ek, p, i = canon(ru), str(it.get("event_key") or ""), str(it.get("project") or ""), it.get("iid")
            if (not ek or ann.get(u) == ek or not p or not isinstance(i, int)
                    or (snapshot is not None and ((p, i) not in snapshot.floors or p in snapshot.project_errors))):
                continue
            if self.is_untracked(u):
                if self._untrack_revived(u, self._inb()):
                    self.retrack(u)
                else:
                    mk(u, ek)
                    continue
            if self.is_patrol_paused(u):
                mk(u, ek)
                continue
            try:
                info = self.bridge.api(_ip(p, i)) if snapshot is None else snapshot.issues.get((p, i))
            except Exception as err:
                self._gl_err(err, u, "announce check", lambda: mk(u, ek, True))
                continue
            if info is None or info.get("state") == "closed":
                mk(u, ek, True)
                continue
            kd, lnk = str(it.get("kind") or ""), str(it.get("note_url") or u)
            if kd == "reopened":
                fe = self.state.get("followed", {}).get(u)
                freop = float(fe.get("feishu_reopened_at") or 0.0) if _isd(fe) else 0.0
                actor_s = _s(it.get("actor"))
                allowed = {str(v).strip() for v in (getattr(self.bridge, "users", None) or {}).values() if str(v).strip()}
                if (freop > 0 and float(self.bridge.now()) - freop < 600
                        and not _s(it.get("excerpt"))
                        and (not actor_s or not allowed or actor_s in allowed)):
                    mk(u, ek)
                    continue
            ex = f"\n> {s[:160]}" if (s := _s(it.get("excerpt"))) else ""
            if kd == "parent_ready":
                pu = _s(it.get("parent_url"))
                pl = f"上游 `{it.get('actor') or ''}` 已关闭（{pu}）" if pu else f"上游 `{it.get('actor') or ''}` 已关闭"
                tx = (f"🔔 **上游已完成，关联单可开工：[{self.ref(p, i)}]({lnk}) {it.get('title') or ''}**\n"
                      f"{pl}\n"
                      "暂未自动拉起 Agent，引用回复 `/go` 即可开工，或回复做只读分析。")
            elif kd == "reopened":
                who = f"@{it['actor']} 重新打开了该任务" if _s(it.get("actor")) else "该任务已重新打开"
                ex_lines = "\n".join(
                    f"> {ln.lstrip('> ').strip()}"
                    for ln in _s(it.get("excerpt"))[:240].splitlines()
                    if ln.lstrip("> ").strip()
                )
                ex_blk = f"\n{ex_lines}" if ex_lines else ""
                tx = (f"🔄 **已重新打开：[{self.ref(p, i)}]({lnk}) {it.get('title') or ''}**\n"
                      f"{who}（已自动恢复跟踪）{ex_blk}\n"
                      "暂未自动拉起调度者，直接回复说明处理方式或 `/go` 重新开工。")
            else:
                st_w, ad = str(it.get("status") or ""), it.get("auto_analyze_delay_s")
                if kd in ("assigned_user", "mentioned_user") and st_w != "active":
                    hd = "📌 **新登记待你处理"
                    if kd == "assigned_user" and isinstance(ad, int) and not isinstance(ad, bool) and ad > 0:
                        dtxt = _mod("_GP").format_delay_zh(ad)
                        ft = f"暂未拉起 Agent，约 {dtxt}无人处理将自动拉起只读分析；也可直接回复或 `/go` 开工。"
                    else:
                        ft = "暂未拉起 Agent，回复做只读分析或 `/go` 开工。"
                else:
                    hd, ft = "🤖 **已自动接手只读分析", "已自动只读分析（改代码仍等 `/go`）。"
                tx = f"{hd}：[{self.ref(p, i)}]({lnk}) {it.get('title') or ''}**\n@{it.get('actor') or ''} {vb_m.get(kd, '提及了机器人')}{ex}\n{ft}"
            mid = self.say(tx, f"sec-watch-{hashlib.sha256(f'{u}:{ek}'.encode()).hexdigest()[:16]}")
            mk(u, ek)
            self.remember_message(mid, u)
            self._record_push(mid, tx, (self.ref(p, i),))

    def poll(self, forward=True, *, snapshot=None, watched=None):
        if not self.chat:
            return
        gp, b, st = _mod("_GP"), self.bridge, self.state
        all_quiet = self.is_all_silenced()
        _, inb_status = self._inbox_health()
        inbox_suspect = inb_status not in ("ok", "missing")
        watched = self.watched() if watched is None else watched
        if inbox_suspect:
            self._log(f"secretary ignored {inb_status} gitlab-inbox.json to preserve tracked issues")
            if inb_status.startswith("foreign-host:") and (host := _s(getattr(b, "host", "")).lower()):
                watched = {u: it for u, it in watched.items() if urlsplit(u).netloc.lower() == host}
        snapshot = b.gitlab_poll_snapshot(watched) if snapshot is None else snapshot
        not inbox_suspect and self.announce_watched_issues(snapshot)
        iss_d, held, fol = st["issues"], st["held"], st["followed"]
        posted, ferr = set(b.state.get("posted_notes") or ()), None
        for u, it in (iss_d | watched).items():
            kn, rf = iss_d.get(u), (it["project"], it["iid"])
            if rf[0] in snapshot.project_errors:
                continue
            iss = snapshot.issues.get(rf)
            try:
                if iss is None or (kn is None and iss.get("state") == "closed"):
                    self._drop_issue(u)
                    continue
                stp, lbs = gp.issue_stamp(iss), list(iss.get("labels") or ())
                if kn is None:
                    kn = iss_d[u] = {"last_agent_at": b.now(), "waiting_user": WAITING_LABEL in lbs,
                                     **({"private_thread": True} if u in fol else {})}
                sn = self.standby_note_since(kn)
                "last_note" not in kn and (sn is not None or it.get("standby")) and kn.__setitem__(
                    "standby_since", sn if sn is not None else int(b.now()))
                kn.update(it, title=iss.get("title") or it.get("title", ""), state=iss.get("state", "opened"))
                if "reopened_at" not in it:
                    for rk in ("reopened_at", "reopen_actor"):
                        kn.pop(rk, None)
                    if it.get("watch_kind") != "reopened":
                        kn.pop("reopen_excerpt", None)
                if "watch_kind" not in it:
                    kn.pop("watch_kind", None)
                self._sync_issue_labels(kn, lbs)
                # 暂停巡检仅关闭半小时巡检与空转告警，不截断实时评论（交卷/待办/风险/答复）的拉取与转发。
                if not it.get("standby"):
                    ns = []
                    if kn.get("note_stamp") != stp or "last_note" not in kn:
                        ns = snapshot.notes_for(rf)
                        if "last_note" not in kn:
                            if sn is not None:
                                lt = max((n["id"] for n in ns), default=0)
                                ns = [n for n in ns if _ts(n.get("created_at")) >= sn]
                                kn["last_note"] = 0 if ns else lt
                            else:
                                # 已转发的 Agent 评论也计入初始水位锚点，避免单据重建或重开时倒退回旧用户评论重推历史回复。
                                fwd_ids = set(st.get("forwarded_notes") or ())
                                anchors = [n["id"] for n in ns if n["id"] in posted or n["id"] in fwd_ids]
                                kn["last_note"] = max(anchors or [n["id"] for n in ns], default=0)
                            kn.pop("standby_since", None)
                    pn = kn["last_note"]
                    pend = held.get(u, []) + self.fresh_entries(u, kn, ns, forward)
                    kn["note_stamp"] = stp
                    if all_quiet:
                        if pend:
                            held[u] = pend
                    else:
                        self.flush(u, kn, pend)
                    u in fol and kn["last_note"] > pn and fol[u].__setitem__("last_active_at", int(b.now()))
                elif held.get(u) and not all_quiet:
                    self.flush(u, kn, held[u])
            except Exception as err:
                self._gl_err(err, u, "poll", lambda: self._drop_issue(u)) and (ferr := ferr or err)
                continue
            if iss.get("state") == "closed" or (not inbox_suspect and u not in watched):
                self._drop_issue(u)
            elif u in fol:
                now = b.now()
                la = max(float(fol[u].get("last_active_at") or 0), _ts(iss.get("updated_at") or ""))
                fol[u]["last_active_at"] = int(la or now)
                if la and now - la >= STALE_FOLLOW_DAYS * 86400:
                    fol.pop(u, None)
                    u not in self.watched() and self._drop_issue(u)
        if ferr is not None:
            raise ferr

    def _drop_issue(self, url):
        cu = canon(url)
        [(self.state[b].pop(cu, None), self.state[b].pop(url, None))
         for b in ("issues", "followed", "held", "patrol_paused")]

    def forward_private_notes(self, th, ns, info, w):
        u = canon(self.bridge.issue_url(th["project"], th["iid"]))
        kn = self.track(u, {**info, "project": th["project"], "iid": th["iid"]}, last_note=th.get("last_note", 0))
        kn.update(**(w or {}), private_thread=True)
        pend = self.state["held"].get(u, []) + self.fresh_entries(u, kn, ns, True)
        if self.is_all_silenced():
            if pend:
                self.state["held"][u] = pend
        else:
            self.flush(u, kn, pend)
        th["last_note"] = max([th.get("last_note", 0), *(n["id"] for n in ns)])

    def flush(self, u, iss, pend):
        for i, e in enumerate(pend):
            if self._is_forwarded(e["id"]):
                continue
            try:
                self.forward(u, iss, e)
            except Exception:
                self.state["held"][u] = pend[i:]
                raise
        self.state["held"].pop(u, None)

    def track(self, url, iss, last_note=None):
        cu = canon(url)
        if (k := self.state["issues"].get(cu)) is None:
            k = self.state["issues"][cu] = dict(
                project=iss["project"], iid=int(iss["iid"]), title=iss.get("title", ""),
                last_agent_at=self.bridge.now(), **({"last_note": last_note} if last_note is not None else {}))
        elif last_note is not None and "last_note" not in k:
            k["last_note"] = last_note
        return k

    def follow(self, url, iss, *, last_note=None, origin_mid=""):
        cu, p, i, t = canon(url), str(iss["project"]), int(iss["iid"]), str(iss.get("title") or "")
        if iss.get("state") == "closed":
            return {"project": p, "iid": i, "title": t, "closed": True}
        self.retrack(cu)
        self.state["followed"][cu] = {
            **(self.state["followed"].get(cu) or {}), "project": p, "iid": i,
            "last_active_at": int(self.bridge.now()), **({"title": t} if t else {}),
            **({"origin_mid": origin_mid} if origin_mid else {})}
        k = self.track(cu, {"project": p, "iid": i, "title": t}, last_note=last_note)
        k.update(title=k.get("title") or t, private_thread=True)
        return k

    def _is_vb(self, iss):
        if (n := _s(iss.get("notify")).lower()) in ("verbose", "quiet"):
            return n == "verbose"
        r, p, i = iss.get("repo"), iss.get("project"), iss.get("iid")
        return bool(r and p and i and _try(
            lambda: _ST_VB.search((Path(str(r)) / ".hwf/tmp" / f"{str(p).replace('/', '-')}-{i}/STATE.md").read_text())))

    @staticmethod
    def _sync_issue_labels(kn, lbs):
        was_wait, now_wait = bool(kn.get("waiting_user")), WAITING_LABEL in lbs
        kn["labels"], kn["waiting_user"] = lbs, now_wait
        if was_wait and not now_wait:
            kn.pop("last_question", None)
            kn.pop("last_question_at", None)

    def fresh_entries(self, url, kn, ns, forward):
        if "last_note" not in kn:
            kn["last_note"] = max((n["id"] for n in ns), default=0)
            return []
        fr, vb, b, gp = [], self._is_vb(kn), self.bridge, _mod("_GP")
        for n in sorted((n for n in ns if n["id"] > kn["last_note"]), key=lambda x: x["id"]):
            cl, kd = strip_kind_tag(n.get("body") or "")
            if not n.get("system") and not RECEIPT.match(cl):
                au = (n.get("author") or {}).get("username")
                if au == b.agent:
                    now = kn["last_agent_at"] = b.now()
                    stx = _FOLD.sub("", cl).strip()
                    if kd in ("todo", "risk") or _UACT.search(stx) or "?" in stx or "？" in stx:
                        kn["last_question_at"], kn["last_question"] = now, self.brief(stx)
                elif not gp.is_addressed_to_others(cl, b.agent):
                    kn.pop("last_question", None)
                    kn.pop("last_question_at", None)
            if forward and self.should_forward(n, include_users=kn.get("private_thread", False), verbose=vb, issue=kn):
                bd = _FOLD.sub("", cl).strip()
                self.state["recent"] = (self.state["recent"] + [f"{self._dref(kn)} {kn.get('title', '')}：{bd[:200]}"])[-20:]
                fr.append({"id": n["id"], "body": bd})
            kn["last_note"] = n["id"]
        return fr

    def _parent_is_active(self, issue):
        """判断子单所属父单是否仍在途（未关闭），用于将子单最终验收归口父单。"""
        if not _isd(issue) or not issue.get("parent_iid"):
            return False
        pu = canon(_s(issue.get("parent_url")))
        if not pu:
            return False
        inb = self._inb()
        if any(canon(str(k)) == pu for k in (inb.get("closed_origins") or ())):
            return False
        piss = self.state.get("issues", {}).get(pu)
        if _isd(piss) and _s(piss.get("state")).lower() == "closed":
            return False
        return True

    def should_forward(self, n, include_users=False, verbose=False, issue=None):
        if n.get("system") or n["id"] in self.bridge.state.get("posted_notes", ()) or self._is_forwarded(n["id"]):
            return False
        if (n.get("author") or {}).get("username") != self.bridge.agent:
            return include_users
        bd, kd = strip_kind_tag(n.get("body") or "")
        if RECEIPT.match(bd):
            return False
        if verbose:
            return True
        if issue and issue.get("parent_iid"):
            rm = str(issue.get("release_mode") or "").lower()
            if rm == "shared":
                return kd in ("todo", "risk")
            # 无论同仓还是跨仓，分开上线子单的交卷统一由父单汇总验收，不从子单直刷飞书（阻塞与直接答复照常透传）。
            if rm == "independent" and self._parent_is_active(issue):
                if kd in ("delivery-done", "step-done", "record", "stage"):
                    return False
                if kd in ("todo", "risk", "answer"):
                    return True
        if kd is not None:
            return kd in _QFWD
        if INBOX_ACK.match(bd):
            return False
        if bd.startswith("**收尾回执**"):
            return "**残留**" in bd
        sm = _FOLD.sub("", bd).strip()
        if QUIET_ARCHIVE_NOTE.match(sm) and not _UACT.search(sm):
            return False
        return True if (_UACT.search(sm) or ((m := self._mre()) and m.search(sm))) else self._jev_att(sm)

    def _jev_att(self, sm):
        if not sm or self.jev is None:
            return True
        jc, jg = _mod("_JC"), _mod("_JG")
        try:
            pb = self.jev.decide(
                state={"agent_comment": sm[:4000]},
                questions={"attention": jc.Noul("Push quiet agent_comment to user?", {"true": "Action/risk/answer/done.", "false": "Routine."})},
            ).noul("attention")
        except jc.JevUnavailableError:
            return True
        cut = jg.threshold_of("secretary_quiet_attention_min", 0.50, self.home)
        fwd = pb >= cut
        jg.record_gate_event(
            "gate2_quiet_filter", "forward" if fwd else "archive", rules_evaluated=["attention"],
            rules_triggered={"attention": pb} if fwd else None,
            near_misses={"attention": pb} if cut - 0.12 <= pb < cut else None)
        return fwd

    def forward(self, url, iss, ent):
        bd = ent["body"]
        bd = bd[:600].rstrip() + "…" if len(bd) > 600 else bd
        pt = hashlib.sha256(str(iss.get("project") or "").encode()).hexdigest()[:6]
        k = f"sec-{iss['iid']}-{ent['id']}" if iss.get("project") == getattr(self.bridge, "project", "") else f"sec-{pt}-{iss['iid']}-{ent['id']}"
        tx = f"**[{self._dref(iss)}]({url}#note_{ent['id']}) {iss.get('title', '')}**\n{bd}"
        mid = self.say(tx, k)
        self._mark_forwarded(ent["id"])
        self.remember_message(mid, url)
        self._record_push(mid, tx, (self.ref(str(iss.get("project") or ""), int(iss["iid"])),))

    def pause_patrol(self, url, *, project="", iid=None, title=""):
        cu, st = canon(url), self.state
        kn = st["issues"].get(cu) or self.watched().get(cu) or {}
        if (not project or iid is None) and kn.get("project") and isinstance(kn.get("iid"), int):
            project, iid = project or str(kn["project"]), int(kn["iid"]) if iid is None else iid
        elif (not project or iid is None) and hasattr(self.bridge, "host"):
            pp, pi = _mod("_GP").parse_issue_url(self.bridge.host, cu)
            project, iid = project or pp, pi if iid is None else iid
        if not project or iid is None:
            raise ValueError(f"cannot determine project/iid for patrol pause: {url}")
        rt, psd = title or str(kn.get("title") or ""), st.setdefault("patrol_paused", {})
        if (ex := psd.get(cu)) is not None:
            ex["title"] = ex.get("title") or rt
            return False, ex
        now = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        ent = psd[cu] = {"project": project, "iid": int(iid), "title": rt, "paused_at": now}
        cu in st["issues"] and st["issues"][cu].pop("stall_alerted_activity", None)
        return True, ent

    def _paused_child_urls(self, parent_url):
        """查找属于 parent_url 且当前仍处于暂停巡检状态的活跃子单链接。"""
        pu = canon(parent_url)
        psd = self.state.get("patrol_paused") or {}
        if not pu or not psd:
            return []
        inb = self._inb()
        closed_keys = {canon(str(k)) for k in (inb.get("closed_origins") or ())}
        iss_d = self.state.get("issues") or {}
        matched = set()
        for src in (iss_d, inb.get("subtasks") or {}, inb.get("origins") or {}):
            if not _isd(src):
                continue
            for raw_u, item in src.items():
                if not _isd(item):
                    continue
                if canon(_s(item.get("parent_url"))) == pu:
                    matched.add(canon(str(raw_u)))
        reg = JSON_CACHE.get(self.home / "state" / "split-plans.json", default={}, copy=False)
        if _isd(reg):
            ent = next((v for k, v in reg.items() if _isd(v) and canon(str(k)) == pu), None)
            pf = _s(ent.get("progress_file") or ent.get("progress_path")) if _isd(ent) else ""
            if pf and _isd(pl := JSON_CACHE.get(Path(pf), default={}, copy=False)):
                gp, host = _mod("_GP"), str(getattr(self.bridge, "host", "") or "")
                p_proj = ""
                with suppress(ValueError):
                    if host:
                        p_proj = gp.parse_issue_url(host, pu)[0]
                for sp in pl.get("steps") or ():
                    if not _isd(sp):
                        continue
                    if scu := _s(sp.get("child_url")):
                        matched.add(canon(scu))
                    elif (ch := sp.get("child")) is not None and str(ch).isdigit() and host:
                        s_proj = _s(sp.get("project")) or p_proj
                        if s_proj:
                            matched.add(canon(f"https://{host}/{s_proj}/-/issues/{int(ch)}"))
        out = []
        for raw_u in list(psd.keys()):
            cu = canon(str(raw_u))
            if cu not in matched or cu in closed_keys:
                continue
            if _isd(iss_d.get(cu)) and _s(iss_d[cu].get("state")).lower() == "closed":
                continue
            out.append(cu)
        return sorted(out)

    def _resume_single_patrol(self, cu, now):
        st = self.state
        psd = st.setdefault("patrol_paused", {})
        if (ent := psd.pop(cu, None)) is None:
            return None
        cu in st["issues"] and (st["issues"][cu].update(last_active_at=now, patrol_resumed_at=now),
                                st["issues"][cu].pop("stall_alerted_activity", None))
        return ent

    def resume_patrol(self, url, *, cascade_children=True):
        cu = canon(url)
        now = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        ent = self._resume_single_patrol(cu, now)
        resumed_kids = []
        if cascade_children:
            for kid_u in self._paused_child_urls(cu):
                if (ke := self._resume_single_patrol(kid_u, now)) is not None:
                    resumed_kids.append(ke)
        if ent is not None:
            return True, ent
        if resumed_kids:
            return True, resumed_kids[0]
        return False, None

    patrol_paused_items = lambda self: sorted(
        ((canon(u), dict(i)) for u, i in self.state.get("patrol_paused", {}).items()
         if _isd(i) and (p := str(i.get("project") or "")) and isinstance(i.get("iid"), int) and self._ok_proj(p)),
        key=lambda kv: (kv[1].get("project", ""), int(kv[1]["iid"])))

    def format_paused_list(self):
        its = self.patrol_paused_items()
        return "\n".join(["当前已暂停巡检的任务：", *(
            f"- [{self.ref(str(i['project']), int(i['iid']))}]({u})" + (f" {i['title']}" if i.get("title") else "")
            for u, i in its
        )]) if its else "当前没有已暂停巡检的任务。"

    def paused_summary_lines(self, *, candidates=None):
        its, dp = self.patrol_paused_items(), getattr(self.bridge, "project", "") or ""
        if its and candidates is not None:
            ok = {(str(c.get("project") or dp), c["iid"]) for c in candidates if type(c.get("iid")) is int and c["iid"] > 0}
            its = [(u, i) for u, i in its if (str(i.get("project") or ""), int(i["iid"])) in ok]
        return [f"- {self.ref(str(i['project']), int(i['iid']))}{(' ' + i['title']) if i.get('title') else ''}（已暂停巡检）"
                for _, i in its]

    def remember_patrol_msg(self, mid, urls):
        if mid and (cl := list(dict.fromkeys(canon(u) for u in urls if u))):
            pm = self.state.setdefault("patrol_msgs", {})
            pm[mid] = cl
            _trim(pm, 50)

    def _furls(self, raw):
        if not raw or not hasattr(self.bridge, "host"):
            return []
        gp, out = _mod("_GP"), []
        for r in raw:
            with suppress(ValueError):
                p, _ = gp.parse_issue_url(self.bridge.host, cu := canon(str(r)))
                self._ok_proj(p) and cu not in out and out.append(cu)
        return out

    patrol_targets = lambda self, msg: self._furls(
        next((list(self.state.get("patrol_msgs", {})[k]) for k in (msg.get("reply_to"), msg.get("root_id"))
              if k and k in self.state.get("patrol_msgs", {})), [])
        or (list(msg["patrol_target_urls"]) if isinstance(msg.get("patrol_target_urls"), list) else []))
    patrol_message_urls = lambda self, text: self._furls(_mod("_GP").find_issue_urls(text)) if text and any(m in text for m in _PMARK) else []

    def patrol(self, force=False):
        st, b = self.state, self.bridge
        if not self.chat or (not force and self.is_patrol_silenced(b.now())):
            return None
        now = b.now()
        if not force and now - float(st.get("last_patrol") or 0) < 1800:
            self.check_idle_stalls()
            return None
        st["last_patrol"] = st["last_stall_check"] = now
        ls, ents, purls = self.overview(), list(self._lo_e), list(self._lo_u)
        st["status_snapshot"] = {
            "at": now,
            "lines": {e["url"]: str(e["line"]) + (f"\n  要你处理：{'；'.join(e['asks'])}" if e.get("asks") else "") for e in ents},
        }
        ban, pn = self.review_load_banner(ls), len(self.patrol_paused_items())
        dg = "\n".join([ban, *ls] if ban else ls)
        if not force and (not dg or dg == st.get("last_digest")):
            if not dg:
                st["last_digest"] = ""
                st["patrol_lines"] = {}
            return None
        prev, st["last_digest"], st["patrol_lines"] = st.get("patrol_lines") or {}, dg, {e["url"]: e["line"] for e in ents}
        emp = f"现在没有巡检中的需求（另有 {pn} 个已暂停巡检，发「/恢复巡检」恢复）。" if pn else "现在没有在跑的需求。"
        ask, rest = [e for e in ents if e.get("asks")], [e for e in ents if not e.get("asks")]
        shw = [e for e in rest if force or e.get("alerts") or prev.get(e["url"]) != e["line"]]
        qui = [e for e in rest if e not in shw]
        out = [ban] if ban else []
        ask and out.extend([f"**等你处理 {len(ask)} 件**", *(
            f"- [{e['ref']}]({e['url']}) {e['title']}：{'；'.join(e['asks'])}"
            + (f"\n  ⚠️ {'；'.join(e['other_alerts'])}" if e.get("other_alerts") else "") for e in ask)])
        shw and out.extend([f"**{'其他在跑' if force else '有变化或异常'} {len(shw)} 件**", *(str(e["line"]) for e in shw)])
        if qui:
            refs = "、".join(f"[{e['ref']}]({e['url']})" for e in qui)
            out.append(f"其余 {len(qui)} 个没有变化：{refs}")
        txt = f"**半小时巡检（{time.strftime('%H:%M', time.localtime(now))}）**\n" + ("\n".join(out) or emp)
        mid = self.say(txt, f"sec-patrol-{int(now)}")
        mid and purls and self.remember_patrol_msg(mid, purls)
        self._record_push(mid, txt, [e["ref"] for e in ents])
        return txt

    def _nudge(self, iss, pane, la, now):
        ref, mins = self.ref(str(iss.get("project") or ""), int(iss["iid"])), max(1, int((now - la) // 60))
        tx = (f"[秘书巡检催办] {ref} 标签仍进行中，但你已空闲约 {mins} 分钟且无成员干活。"
              "请按 STATE.md 推进；等用户请打「状态:等你处理」并记 todo；已完成请收尾。"
              "本条仅为提醒，不构成任何开工、合并或上线授权。")
        try:
            _HR.send_text(pane, tx, runner=self.bridge.run, sleep_fn=self.bridge.sleep)
        except Exception as err:
            return bool(self._log(f"secretary nudge to {pane} for {ref} failed: {str(err)[:200]}")) and False
        iss["stall_nudged_at"] = now
        return True

    def _nnote(self, iss, now, la=0.0):
        n = float(iss.get("stall_nudged_at") or 0)
        if not n or now - n >= 7200:
            return ""
        hh = time.strftime("%H:%M", time.localtime(n))
        return f"{hh} 催过一次，之后它动过又停了" if la > n else f"{hh} 催过一次仍没恢复"

    def _inspect(self, pane, own, now, sbox=None, *, bg_if_nb=False):
        st = self.agent_status(pane)
        sbox is not None and sbox[0] is _UNSET and sbox.__setitem__(0, self._asnap())
        sn = sbox[0] if sbox is not None else self._asnap()
        busy = self._busy(pane, agents=sn)
        bg = self._bgw(pane, own, now, sn) if st in ("idle", "done") and (not bg_if_nb or not busy) else None
        return st, busy, bg

    _stall_ph = staticmethod(lambda iss, now: (
        "nudge" if (na := now - float(iss.get("stall_nudged_at") or 0)) >= 7200
        else ("waiting" if na < 900 else "alert")
    ))

    def check_idle_stalls(self, force=False):
        b, st = self.bridge, self.state
        if not self.chat or (not force and (self.is_patrol_silenced(now := b.now()) or now - float(st.get("last_stall_check") or 0) < 300)):
            return []
        st["last_stall_check"], alr, sbox, obox, pcache = (now := b.now()), [], [_UNSET], [_UNSET], {}
        for u, iss in sorted(st["issues"].items(), key=lambda kv: (kv[1].get("project", ""), kv[1]["iid"])):
            if iss.get("state") == "closed" or not iss.get("repo") or self.is_patrol_paused(u):
                continue
            own = _try(lambda: (None if (r := self._stby_own(u, iss, _oc=obox))[0] else (
                r[1] if r[1] is not None else self.owner(iss.get("repo") or "", u, _oc=obox))))
            if not own or self._completed_shared_subtask(u, iss, own):
                continue
            if not own.get("task"):
                bf, banchor, bmsg = self._boot_stall_info(u, iss, now, _ac=sbox)
                if not bf or iss.get("stall_alerted_activity") == banchor:
                    continue
                if (info := _try(lambda: b.api(_ip(iss["project"], iss["iid"])))) is None:
                    continue
                pcache[canon(u)] = str(info.get("state") or "")
                al = list(info.get("labels") or ())
                iss["state"] = info.get("state") or iss.get("state", "")
                self._sync_issue_labels(iss, al)
                ls = [l for l in al if l.startswith("状态:")]
                if info.get("state") != "opened" or WAITING_LABEL in al or SHIP_LABEL in al:
                    continue
                if not self._is_delivery_task(u, iss, own, ls) and self._open_prerequisites(u, iss, info, _pc=pcache):
                    continue
                ref = self.ref(str(iss.get("project") or ""), int(iss["iid"]))
                tx = (f"⚠️ **调度者启动未开工：[{ref}]({u}) {iss.get('title', '')}**\n标签：{'、'.join(ls) or '无'}；"
                      f"{bmsg}。\n回复本条可重新拉起或排查。")
                mid = self.say(tx, f"sec-boot-{hashlib.sha256(f'{u}:{int(banchor)}'.encode()).hexdigest()[:16]}")
                iss["stall_alerted_activity"] = banchor
                self.remember_message(mid, u)
                self._record_push(mid, tx, (ref,))
                alr.append(tx)
                continue
            if not (pane := own.get("live_pane")):
                continue
            ast, busy, bg = self._inspect(pane, own, now, sbox, bg_if_nb=True)
            rec_map = self._inb().get("scheduler_recoveries") or {}
            srec = rec_map.get(pane) if _isd(rec_map) and _isd(rec_map.get(pane)) else None
            esc_at = float(srec.get("escalated_at") or 0) if srec else 0.0
            if esc_at > 0 and iss.get("stall_alerted_activity") != esc_at:
                if (info := _try(lambda: b.api(_ip(iss["project"], iss["iid"])))) is None:
                    continue
                al = list(info.get("labels") or ())
                iss["state"] = info.get("state") or iss.get("state", "")
                self._sync_issue_labels(iss, al)
                if info.get("state") == "opened" and WAITING_LABEL not in al:
                    ls = [l for l in al if l.startswith("状态:")]
                    ref = self.ref(str(iss.get("project") or ""), int(iss["iid"]))
                    ereason = _s(srec.get("reason")) or "调度者报错中断且自动续跑未恢复"
                    tx = (f"⚠️ **调度者异常中断：[{ref}]({u}) {iss.get('title', '')}**\n"
                          f"标签：{'、'.join(ls) or '无'}；{ereason}。\n回复本条可让调度者继续或排查。")
                    mid = self.say(tx, f"sec-err-{hashlib.sha256(f'{u}:{int(esc_at)}'.encode()).hexdigest()[:16]}")
                    iss["stall_alerted_activity"] = esc_at
                    self.remember_message(mid, u)
                    self._record_push(mid, tx, (ref,))
                    alr.append(tx)
                    continue
            stld, la = self._eval_idle_stall(iss, own, ast, busy, now, url=u, background_work=bg)
            ph = self._stall_ph(iss, now)
            if not stld or iss.get("stall_alerted_activity") == la or ph == "waiting":
                continue
            if (info := _try(lambda: b.api(_ip(iss["project"], iss["iid"])))) is None:
                continue
            pcache[canon(u)] = str(info.get("state") or "")
            al = list(info.get("labels") or ())
            iss["state"] = info.get("state") or iss.get("state", "")
            self._sync_issue_labels(iss, al)
            if info.get("state") != "opened" or WAITING_LABEL in al or SHIP_LABEL in al:
                continue
            ls = [l for l in al if l.startswith("状态:")]
            if not self._is_delivery_task(u, iss, own, ls) and (
                self._is_chat_waiting(u, iss, own, ls) or self._open_prerequisites(u, iss, info, _pc=pcache)
            ):
                continue
            if ph == "nudge" and self._nudge(iss, pane, la, now):
                continue
            ref, nd = self.ref(str(iss.get("project") or ""), int(iss["iid"])), self._nnote(iss, now, la)
            tx = (f"⚠️ **调度者疑似空转：[{ref}]({u}) {iss.get('title', '')}**\n标签：{'、'.join(ls) or '无'}；"
                  f"已静默 {max(1, int((now - la) // 60))} 分钟。\n"
                  + (f"我已直接催过调度者：{nd}。\n" if nd else "") + "回复本条可让调度者继续。")
            mid = self.say(tx, f"sec-stall-{hashlib.sha256(f'{u}:{int(la)}'.encode()).hexdigest()[:16]}")
            iss["stall_alerted_activity"] = la
            self.remember_message(mid, u)
            self._record_push(mid, tx, (ref,))
            alr.append(tx)
        return alr

    def overview(self, *, include_paused=False):
        ls, us, ents, sbox, obox, pcache = [], [], [], [_UNSET], [_UNSET], {}
        for u, it in sorted(self.state["issues"].items(), key=lambda kv: (kv[1].get("project", ""), kv[1]["iid"])):
            if not include_paused and self.is_patrol_paused(u):
                continue
            ref = self.ref(str(it.get("project") or ""), int(it["iid"]))
            try:
                st = self._task_status(u, it, _ac=sbox, _oc=obox, _pc=pcache)
            except Exception as e:
                st = dict(url=canon(u), ref=ref, title=str(it.get("title") or ""), asks=[], alerts=["这次没查到"],
                          other_alerts=[], line=f"- [{ref}]({u}) {it.get('title', '')}：这次没查到（{str(e)[:80]}）")
            if st and not st.get("hide_in_patrol"):
                include_paused and self.is_patrol_paused(u) and st.__setitem__("line", st["line"] + "（已暂停巡检）")
                ls.append(st["line"])
                us.append(canon(u))
                ents.append(st)
        self._lo_u, self._lo_e = us, ents
        return ls

    def _stby_own(self, u, iss, *, _oc=None):
        if not iss.get("standby") or not (r := iss.get("repo") or ""):
            return bool(iss.get("standby")), None
        own = self.owner(r, u, _oc=_oc)
        lv = bool(own.get("task")) and (bool(own.get("live_pane")) or not is_terminal_status(own.get("status")))
        lv and _isd(iss) and iss.__setitem__("standby", False)
        return (not lv), own

    _sttop = staticmethod(lambda r, t: _try(lambda: read_state_top((Path(r) / ".hwf/tmp" / t / "STATE.md").read_text(encoding="utf-8")), {}) if r and t else {})

    @staticmethod
    def brief(text, cap=80):
        ls = [ln for raw in (text or "").splitlines() if (
            ln := _LPFX.sub("", _UST.sub("", _MDLNK.sub(r"\1", raw))).replace("**", "").strip())][:2]
        f = "" if not ls else (f"{ls[0].rstrip('：:')}：{ls[1]}" if len(ls[0]) < 12 and len(ls) > 1 else ls[0])
        return f[:cap].rstrip() + ("…" if len(f) > cap else "")

    def user_todo(self, iss, task=""):
        td = self._sttop(str(iss.get("repo") or ""),
                         task or f"{str(iss.get('project') or '').replace('/', '-')}-{iss.get('iid')}").get("待用户事项", "").strip()
        return self.brief(td) if not is_no_user_todo(td) else str(iss.get("last_question") or "")

    def _parent_subtask_wait(self, u, iss, own):
        b = self.bridge
        cu = canon(u) if u else (canon(b.issue_url(str(iss["project"]), int(iss["iid"])))
                                 if iss.get("project") and isinstance(iss.get("iid"), int) and hasattr(b, "issue_url") else "")
        return parent_subtask_wait(
            cu,
            repo=_s(iss.get("repo")),
            task=_s(own.get("task")),
            project=str(iss.get("project") or ""),
            iid=iss.get("iid") if type(iss.get("iid")) is int else None,
            host=str(getattr(b, "host", "") or ""),
            inbox=self._inb(),
            state_dir=self.home / "state",
        )

    def _eval_idle_stall(self, iss, own, status, busy, now, *, url="", subtask_wait=None, background_work=None):
        def _clr(tc=False):
            _isd(iss) and (tc and iss.__setitem__("last_active_at", now), iss.pop("stall_alerted_activity", None))
            return False, 0.0
        if status == "working" or (busy is not None and len(busy) > 0) or background_work:
            return _clr(True)
        if not _act_own(own) or status not in ("idle", "done") or busy is None:
            return False, 0.0
        f = self._sttop(iss.get("repo") or "", str(own["task"]))
        if not is_no_user_todo(_s(f.get("待用户事项"))) or _WSTAGE.search(f.get("当前阶段", "")):
            return _clr()
        wi = subtask_wait if subtask_wait is not None else self._parent_subtask_wait(url, iss, own)
        if wi.get("waiting"):
            return _clr(True)
        mt = _try(lambda: (Path(iss.get("repo") or "") / ".hwf/tmp" / str(own["task"]) / "STATE.md").stat().st_mtime, 0.0)
        la = max(float(iss.get("last_agent_at") or 0), float(iss.get("last_active_at") or 0), float(wi.get("anchor_at") or 0), mt)
        return (now - la >= 900), la

    def _boot_stall_info(self, url, iss, now, *, _ac=None):
        """已派单却从未建档（无 INDEX/STATE）的异常检测，避免启动即撞风控/退出时静默漏检。"""
        if not _isd(iss) or iss.get("standby") or iss.get("state", "opened") != "opened":
            return False, 0.0, ""
        cu, inb = canon(url), self._inb()
        proj, iid = str(iss.get("project") or ""), iss.get("iid")
        tid = f"{proj.replace('/', '-')}-{iid}" if proj and iid is not None else ""
        if (repo := _s(iss.get("repo"))) and tid and (Path(repo) / ".hwf/tmp" / tid / "STATE.md").is_file():
            return False, 0.0, ""
        subs = inb.get("subtasks") or {}
        sm = subs.get(cu) if _isd(subs.get(cu)) else next(
            (m for k, m in subs.items() if _isd(m) and canon(str(k)) == cu), {})
        if _s(sm.get("status")).lower() == "done":
            return False, 0.0, ""
        # 优先呈现收件箱已熔断升级的子单阻塞信息
        pu = canon(str(iss.get("parent_url") or ""))
        for fl in (inb.get("split_step_failures") or {}).values():
            if not (_isd(fl) and fl.get("escalated_at") and iid is not None and fl.get("child_iid") == iid):
                continue
            fpu = canon(str(fl.get("parent_url") or ""))
            if (pu and fpu and fpu != pu) or (not pu and proj and fpu and f"/{proj}/-/" not in fpu):
                continue
            ea, err = float(fl["escalated_at"]), _s(fl.get("error"))[:120]
            return True, ea, (f"启动或编排已熔断阻塞：{err}" if err else "启动或编排已熔断阻塞，请检查终端")
        origs = inb.get("origins") or {}
        orig = origs.get(cu) if _isd(origs.get(cu)) else next(
            (o for k, o in origs.items() if _isd(o) and canon(str(k)) == cu), {})
        la_map = inb.get("launched_at") or {}
        lt = max((float(x) for x in (sm.get("launched_at"), la_map.get(cu), la_map.get(tid) if tid else 0)
                  if isinstance(x, (int, float)) and not isinstance(x, bool) and float(x) > 0), default=0.0)
        rat = float(iss.get("reopened_at") or 0.0)
        if rat > 0 and lt < rat:
            return False, 0.0, ""
        if lt <= 0 or now - lt < BOOT_ERROR_GRACE_S:
            return False, 0.0, ""
        # 纯对话模式且 issue 已有非系统评论时，不把轻量问答误报为未建档开工
        ns_cnt = iss.get("note_stamp")[1] if isinstance(iss.get("note_stamp"), list) and len(iss["note_stamp"]) > 1 else 0
        if _s(orig.get("mode")).lower() == "chat" and not iss.get("is_subtask") and isinstance(ns_cnt, int) and ns_cnt > 0:
            return False, 0.0, ""
        lt_map = inb.get("launch_targets") or {}
        lrec = (lt_map.get(cu) if _isd(lt_map.get(cu))
                else lt_map.get(tid) if tid and _isd(lt_map.get(tid))
                else next((v for k, v in lt_map.items() if _isd(v) and canon(str(k)) == cu), {}))
        lpane = _s(sm.get("pane_id")) or _s(orig.get("launch_pane")) or _s(lrec.get("pane_id"))
        ltgt = (_s(sm.get("scheduler")) or _s(sm.get("launch_target")) or _s(orig.get("launch_target"))
                or _s(lrec.get("scheduler")) or _s(lrec.get("launch_target")))
        if lpane:
            rec_map = inb.get("scheduler_recoveries") or {}
            srec = rec_map.get(lpane) if _isd(rec_map) and _isd(rec_map.get(lpane)) else None
            esc_at = float(srec.get("escalated_at") or 0) if srec else 0.0
            if esc_at > 0:
                return True, esc_at, _s(srec.get("reason")) or "调度者启动报错中断且自动续跑未恢复"
        if lpane or ltgt:
            _ac is not None and _ac[0] is _UNSET and _ac.__setitem__(0, self._asnap())
            sn = _ac[0] if _ac is not None else self._asnap()
            if sn is not None:
                lp = next((a for a in sn if (lpane and a.get("pane_id") == lpane)
                           or (ltgt and ltgt in (a.get("pane_id"), a.get("name")))), None)
                if lp is not None:
                    ast = str(lp.get("agent_status") or "")
                    if ast == "working":
                        return False, 0.0, ""
                    if ast == "error":
                        return True, lt, "已派单但调度者启动报错停住（未建档），请检查终端或重派"
                    if ast == "blocked":
                        return True, lt, "已派单但调度者启动时卡在确认界面（未建档），请到电脑上处理"
                else:
                    cis = str(iid) if iid is not None else ""
                    rep = any(cis and _s((a.get("labels") or {}).get("hwf.issue")) == cis
                              and str(a.get("agent_status") or "") == "working" for a in sn)
                    if not rep:
                        return True, lt, "已派单但调度者尚未建档就已退出，请重新拉起"
        if now - lt >= BOOT_STALL_S:
            mins = max(1, int((now - lt) // 60))
            return True, lt, f"已派单 {mins} 分钟仍未建档开工（调度者可能启动失败、撞风控或已退出）"
        return False, 0.0, ""

    def _completed_shared_subtask(self, url, iss, own=None):
        """判断是否为已合入父单发布分支并完成的 shared 子单；若是则返回父单引用信息。"""
        if not _isd(iss):
            return None
        cu, inb = canon(url), self._inb()
        subs, origs = inb.get("subtasks") or {}, inb.get("origins") or {}
        sm = subs.get(cu) if _isd(subs.get(cu)) else next(
            (m for k, m in subs.items() if _isd(m) and canon(str(k)) == cu), {})
        orig = origs.get(cu) if _isd(origs.get(cu)) else next(
            (o for k, o in origs.items() if _isd(o) and canon(str(k)) == cu), {})
        is_sub = bool(iss.get("is_subtask") or iss.get("parent_iid") or sm or orig.get("is_subtask") or orig.get("parent_iid"))
        rm = (_s(iss.get("release_mode")) or _s(sm.get("release_mode")) or _s(orig.get("release_mode"))).lower()
        if not (is_sub and rm == "shared"):
            return None
        pu = canon(_s(iss.get("parent_url")) or _s(sm.get("parent_url")) or _s(orig.get("parent_url")))
        pi = iss.get("parent_iid") or sm.get("parent_iid") or orig.get("parent_iid")
        done_flag = _s(sm.get("status")).lower() == "done"
        if not done_flag and _isd(own):
            ost = own.get("status")
            done_flag = is_terminal_status(ost) and not is_cancelled_status(ost)
        if not done_flag and pu:
            reg = JSON_CACHE.get(self.home / "state" / "split-plans.json", default={}, copy=False)
            ent = next((v for k, v in (reg.items() if _isd(reg) else ()) if _isd(v) and canon(str(k)) == pu), None)
            pf = _s(ent.get("progress_file") or ent.get("progress_path")) if _isd(ent) else ""
            if pf:
                pl = JSON_CACHE.get(Path(pf), default={}, copy=False)
                ci = iss.get("iid")
                for sp in (pl.get("steps") or () if _isd(pl) else ()):
                    if not _isd(sp) or _s(sp.get("state")).lower() != "done":
                        continue
                    scu = canon(_s(sp.get("child_url")))
                    if (scu and scu == cu) or (ci is not None and str(sp.get("child") or "") == str(ci)):
                        done_flag = True
                        break
        if not done_flag:
            return None
        return {"parent_iid": pi, "parent_url": pu}

    def _delivered_independent_subtask(self, url, iss, al, own=None):
        """判断是否为已交卷待上线/已完成的 independent 子单（且父单仍在途），以便巡检归口父单统一验收。"""
        if not _isd(iss) or WAITING_LABEL in al:
            return None
        cu, inb = canon(url), self._inb()
        subs, origs = inb.get("subtasks") or {}, inb.get("origins") or {}
        sm = subs.get(cu) if _isd(subs.get(cu)) else next(
            (m for k, m in subs.items() if _isd(m) and canon(str(k)) == cu), {})
        orig = origs.get(cu) if _isd(origs.get(cu)) else next(
            (o for k, o in origs.items() if _isd(o) and canon(str(k)) == cu), {})
        is_sub = bool(iss.get("is_subtask") or iss.get("parent_iid") or sm or orig.get("is_subtask") or orig.get("parent_iid"))
        rm = (_s(iss.get("release_mode")) or _s(sm.get("release_mode")) or _s(orig.get("release_mode"))).lower()
        if not (is_sub and rm == "independent"):
            return None
        pu = canon(_s(iss.get("parent_url")) or _s(sm.get("parent_url")) or _s(orig.get("parent_url")))
        pi = iss.get("parent_iid") or sm.get("parent_iid") or orig.get("parent_iid")
        if not self._parent_is_active({"parent_iid": pi, "parent_url": pu}):
            return None
        delivered = (
            SHIP_LABEL in al
            or _s(sm.get("status")).lower() == "done"
            or (_isd(own) and is_terminal_status(own.get("status")) and not is_cancelled_status(own.get("status")))
        )
        if not delivered:
            return None
        return {"parent_iid": pi, "parent_url": pu}

    def _origin_entry(self, url):
        cu, origs = canon(url), self._inb().get("origins") or {}
        if _isd(origs.get(cu)):
            return origs[cu]
        return next((o for k, o in origs.items() if _isd(o) and canon(str(k)) == cu), {})

    def _is_delivery_task(self, url, iss, own, ls):
        orig = self._origin_entry(url)
        if orig and str(orig.get("mode", "deliver")).lower() == "deliver":
            return True
        if any(l in ("状态:方案中", "状态:开发中", "状态:测试中", "状态:待上线") for l in (ls or ())):
            return True
        ow = own if _isd(own) else {}
        repo, task = _s(iss.get("repo")), _s(ow.get("task"))
        return bool(repo and task and _mod("_GP").task_in_delivery_mode(repo, task))

    def _is_chat_waiting(self, url, iss, own, ls):
        if self._is_delivery_task(url, iss, own, ls):
            return False
        orig = self._origin_entry(url)
        if orig and str(orig.get("mode") or "").lower() == "chat":
            return True
        ow = own if _isd(own) else {}
        repo, task = _s(iss.get("repo")), _s(ow.get("task"))
        st_txt = ""
        if repo and task:
            st_txt = _try(lambda: (Path(repo) / ".hwf/tmp" / task / "STATE.md").read_text(encoding="utf-8"), "")
        return _mod("_GP").is_chat_waiting_state(ow.get("status"), st_txt)

    def _open_prerequisites(self, url, iss, info, *, _pc=None):
        """检查 issue 显式声明的前置依赖/上游单中仍处于打开状态的列表，避免前置未完时误报阻塞或退出警告。"""
        gp, b, cu = _mod("_GP"), self.bridge, canon(url)
        proj = str(iss.get("project") or "")
        purls = list(gp.extract_prerequisite_urls(
            info if _isd(info) else {}, host=str(getattr(b, "host", "") or ""), project=proj, include_title=True,
        ))
        wi = (self._inb().get("watched_issues") or {}).get(cu)
        for lp in ((wi.get("linked_parents") or ()) if _isd(wi) else ()):
            if (lcu := canon(str(lp))) and lcu != cu and lcu not in purls:
                purls.append(lcu)
        if not purls:
            return []
        cache = _pc if _pc is not None else {}
        open_refs = []
        for pu in purls:
            if pu in cache:
                st_p = cache[pu]
            else:
                try:
                    pp, pi = gp.parse_issue_url(str(getattr(b, "host", "") or ""), pu)
                except ValueError:
                    continue
                pinfo = _try(lambda p=pp, i=pi: b.api(_ip(p, i)))
                st_p = str(pinfo.get("state") or "") if _isd(pinfo) else ""
                cache[pu] = st_p
            if st_p != "opened":
                continue
            try:
                pp, pi = gp.parse_issue_url(str(getattr(b, "host", "") or ""), pu)
                open_refs.append(f"#{pi}" if pp == proj else f"{pp}#{pi}")
            except ValueError:
                open_refs.append(pu)
        return open_refs

    def _task_status(self, url, iss, *, act=True, _ac=None, _oc=None, _pc=None):
        b = self.bridge
        info = b.api(_ip(iss["project"], iss["iid"]))
        if _pc is not None and _isd(info):
            _pc[canon(url)] = str(info.get("state") or "")
        al = list(info.get("labels") or ())
        if _isd(iss):
            iss["state"] = info.get("state") or iss.get("state", "")
            self._sync_issue_labels(iss, al)
        if info.get("state") == "closed":
            self.state["patrol_paused"].pop(canon(url), None)
            return None
        ls, ref, ttl = [l for l in al if l.startswith("状态:")], self.ref(str(iss.get("project") or ""), int(iss["iid"])), str(iss.get("title") or "")
        asks, aal = [], []
        done = lambda ps, als, t="", **kw: dict(
            url=canon(url), ref=ref, title=ttl, parts=ps, alerts=als, asks=asks, task=t,
            other_alerts=[a for a in als if a not in aal],
            line=f"- [{ref}]({url}) {ttl}：{'；'.join(ps)}" + (f"\n  ⚠️ {'；'.join(als)}" if als else ""),
            **kw)
        sb, own = self._stby_own(url, iss, _oc=_oc)
        if sb:
            if iss.get("watch_kind") == "reopened":
                asks.append(self.brief(str(iss.get("reopen_excerpt") or "")) or "已重新打开，请确认处理方式或 /go 开工")
                return done([*(["、".join(ls)] if ls else []), "已重新打开，暂未拉起 Agent"], [])
            return done(["、".join(ls) or "待你发话启动", *(["暂未拉起 Agent"] if info.get("state") == "opened" else [])], [])
        own = own if own is not None else self.owner(iss.get("repo") or "", url, _oc=_oc)
        task = str(own.get("task") or "")
        comp_shared = self._completed_shared_subtask(url, iss, own) if WAITING_LABEL not in ls else None
        if comp_shared is not None:
            pane = own.get("live_pane")
            if not pane or self.agent_status(pane) not in ("blocked", "error"):
                pi = comp_shared.get("parent_iid")
                pp = _mod("_GP").extract_project_from_web_url(str(comp_shared.get("parent_url") or "")) or str(iss.get("project") or "")
                msg = f"已合入父单 {self.ref(pp, int(pi))} 发布分支，待父单统一上线" if pi else "已合入父单发布分支，待父单统一上线"
                return done([msg], [], task, hide_in_patrol=True)
        deliv_indep = self._delivered_independent_subtask(url, iss, al, own)
        if deliv_indep is not None:
            pane = own.get("live_pane")
            if not pane or self.agent_status(pane) not in ("blocked", "error"):
                pi = deliv_indep.get("parent_iid")
                pp = _mod("_GP").extract_project_from_web_url(str(deliv_indep.get("parent_url") or "")) or str(iss.get("project") or "")
                msg = f"已交卷待上线，统一在父单 {self.ref(pp, int(pi))} 验收" if pi else "已交卷待上线，统一在父单验收"
                return done([msg], [], task, hide_in_patrol=True)
        ps, als, wa, sa = ["、".join(ls) or "没有进度标签"], [], False, False
        add_a = lambda m: (als.append(m), aal.append(m), asks.append(m))
        if WAITING_LABEL in ls:
            ps.append("你已回复，等调度者接着处理") if self._uspk(iss) else (als.append("等你处理"), aal.append("等你处理"), (wa := True))
        if SHIP_LABEL in ls and info.get("state") == "opened" and not self._uspk(iss) and deliv_indep is None and comp_shared is None:
            add_a("已待上线，但调度者没 @你 请求授权合并") if self._ship_nr(iss, info) else (sa := True)
        wa and asks.insert(0, self.user_todo(iss, task) or "看最新评论并答复")
        sa and asks.append(self.user_todo(iss, task) or "验收后授权合并上线")
        in_deliv = self._is_delivery_task(url, iss, own, ls)
        open_prereqs = [] if (in_deliv or WAITING_LABEL in ls or SHIP_LABEL in ls) else self._open_prerequisites(url, iss, info, _pc=_pc)
        if open_prereqs:
            pr_txt = f"等待前置 {'、'.join(open_prereqs)} 完成"
            if task and (pane := own.get("live_pane")):
                st, busy, bg = self._inspect(pane, own, b.now(), _ac)
                ps.append(pr_txt)
                if bg:
                    ps.append(f"调度者{_mod('_AL').describe_background_work(bg)}")
                elif st == "working" or busy:
                    ps.append(f"调度者{_ST_TX.get(st, st)}")
                    busy and ps.append(f"{'、'.join(busy)}正在干活")
                elif st == "blocked":
                    ps.append(f"调度者{_ST_TX.get(st, st)}")
                    add_a("调度者卡在确认界面，要到电脑上处理")
                elif st == "error":
                    ps.append(f"调度者{_ST_TX.get(st, st)}")
                    add_a("调度者报错停住，请检查终端或发送「继续」恢复")
                else:
                    ps[-1] = f"{pr_txt}（暂未开工）"
            else:
                ps.append(f"{pr_txt}（暂未开工）")
            return done(ps, als, task)
        chat_wait = (not in_deliv) and self._is_chat_waiting(url, iss, own, ls)
        if task:
            mt = _try(lambda: (Path(iss.get("repo") or "") / ".hwf/tmp" / task / "STATE.md").stat().st_mtime, 0.0)
            sw = (
                self._parent_subtask_wait(url, iss, own)
                if not is_terminal_status(own.get("status"))
                else {"waiting": False, "summary": "", "anchor_at": 0.0}
            )
            if pane := own.get("live_pane"):
                st, busy, bg = self._inspect(pane, own, now := b.now(), _ac)
                if bg:
                    ps.append(f"调度者{_mod('_AL').describe_background_work(bg)}")
                elif sw["waiting"] and sw["summary"] and st in ("idle", "done"):
                    ps.append(f"调度者{sw['summary']}")
                elif chat_wait and st in ("idle", "done") and not busy:
                    ps.append("对话模式空闲（待你回复或 /go）")
                else:
                    ps.append(f"调度者{_ST_TX.get(st, st)}")
                busy and ps.append(f"{'、'.join(busy)}正在干活")
                if sw["waiting"] and sw["summary"] and (bg or st not in ("idle", "done")):
                    ps.append(sw["summary"])
                st == "blocked" and add_a("调度者卡在确认界面，要到电脑上处理")
                st == "error" and add_a("调度者报错停住，请检查终端或发送「继续」恢复")
                if info.get("state") == "opened" and WAITING_LABEL not in ls and SHIP_LABEL not in ls and not chat_wait:
                    stld, la = self._eval_idle_stall(iss, own, st, busy, now, url=url, subtask_wait=sw, background_work=bg)
                    if stld:
                        ph = self._stall_ph(iss, now)
                        if ph == "nudge" and act and _isd(iss):
                            ph = "waiting" if self._nudge(iss, pane, la, now) else "alert"
                        if ph == "alert":
                            nd = self._nnote(iss, now, la)
                            als.append("进行中但调度者空闲且无活跃成员，已超过 15 分钟没有动静" + (f"（{nd}）" if nd else ""))
                            act and _isd(iss) and iss.__setitem__("stall_alerted_activity", la)
                        else:
                            at = time.strftime("%H:%M", time.localtime(float(iss.get("stall_nudged_at") or now)))
                            ps.append(f"停了超过 15 分钟，我 {at} 已催它一次" if ph == "waiting" else "没有成员在干活，已超过 15 分钟没有动静")
            elif not is_terminal_status(own.get("status")):
                if chat_wait:
                    ps.append("已只读分析，待你 /go 开工")
                else:
                    sw["waiting"] and sw["summary"] and ps.append(sw["summary"])
                    als.append("调度者已退出，任务还没做完")
            elif (rat := float(iss.get("reopened_at") or 0.0)) > 0 and mt < rat + 1.0:
                ps.append("已重新打开，暂未拉起新调度者")
                asks.append(self.brief(str(iss.get("reopen_excerpt") or "")) or "已重新打开，请确认处理方式或 /go 重新开工")
            elif is_cancelled_status(own.get("status")):
                ps.append("调度已取消")
            else:
                ps.append("已收尾")
            lt = max(float(iss.get("last_agent_at") or 0), float(iss.get("patrol_resumed_at") or 0), float(sw.get("anchor_at") or 0), mt)
            (info.get("state") == "opened" and WAITING_LABEL not in ls and SHIP_LABEL not in ls and not sw["waiting"]
             and not chat_wait and not is_terminal_status(own.get("status")) and b.now() - lt > 10800 and als.append("超过 3 小时没有动静"))
        elif info.get("state") == "opened" and WAITING_LABEL not in ls and SHIP_LABEL not in ls:
            if float(iss.get("reopened_at") or 0.0) > 0 or iss.get("watch_kind") == "reopened":
                ps.append("已重新打开，暂未拉起新调度者")
                asks.append(self.brief(str(iss.get("reopen_excerpt") or "")) or "已重新打开，请确认处理方式或 /go 重新开工")
            else:
                bf, _, bmsg = self._boot_stall_info(url, iss, b.now(), _ac=_ac)
                bf and als.append(bmsg)
        return done(ps, als, task)

    def status_facts(self, text, candidates, *, linked_issue=None, recent=None, linked_issues=None):
        b, st = self.bridge, self.state
        now, exp, ri = b.now(), _exp_iids(text), {it.get("iid") for it in (recent or ())}
        dp, lis = getattr(b, "project", ""), linked_issues or ()
        trk = [
            (u, it, iid == linked_issue or iid in exp or iid in lis or iid in ri)
            for c in candidates if type(iid := c.get("iid")) is int and iid > 0 and (p := str(c.get("project") or dp))
            if (it := st["issues"].get(u := canon(b.issue_url(p, iid)))) is not None and not self.is_patrol_paused(u)
        ]
        if not trk:
            return ""
        fu = [u for u, _, f in trk if f][:3] or ([u for u, _, _ in trk] if len(trk) <= 3 else [])
        sn, fr, stl, sbox, obox = st.get("status_snapshot") or {}, [], [], [_UNSET], [_UNSET]
        sls = sn.get("lines") or {}
        for u, iss, _ in trk:
            ref = self.ref(str(iss.get("project") or ""), int(iss["iid"]))
            if u not in fu:
                stl.append(sls.get(u) or f"- {ref} {iss.get('title', '')}：无快照")
                continue
            try:
                ts = self._task_status(u, iss, act=False, _ac=sbox, _oc=obox)
            except Exception as err:
                fr.append(f"- {ref} {iss.get('title', '')}：查状态失败（{str(err)[:60]}）")
                continue
            if ts is None:
                fr.append(f"- {ref} {iss.get('title', '')}：issue 已关闭")
                continue
            t = ts.get("task") or ""
            fs = self._sttop(str(iss.get("repo") or ""), t)
            rec = [f"{k}={fs[k][:160]}" for k in ("当前阶段", "下一动作", "待用户事项") if fs.get(k)]
            mt = _try(lambda: (Path(str(iss.get("repo") or "")) / ".hwf/tmp" / t / "STATE.md").stat().st_mtime, 0.0) if t else 0.0
            ex = [
                *([f"要用户处理：{'；'.join(ts['asks'])}"] if ts["asks"] else []),
                *(["调度者任务记录：" + "，".join(rec)] if rec else []),
                *([f"Agent 最近一次在 issue 发言：{_ago(now - float(iss['last_agent_at']))}"] if iss.get("last_agent_at") else []),
                *([f"任务记录最近更新：{_ago(now - mt)}"] if mt else [])]
            fr.append(ts["line"] + "".join(f"\n  {x}" for x in ex))
        at = float(sn.get("at") or 0)
        at_s = time.strftime("%m-%d %H:%M", time.localtime(at)) if at else "未知时间"
        return "\n\n".join([
            *([f"## 任务实时状态（秘书 {time.strftime('%H:%M', time.localtime(now))} 刚查到的事实）\n" + "\n".join(fr)] if fr else []),
            *([f"## 其余任务（{at_s} 巡检时的快照）\n" + "\n".join(stl)] if stl else [])])

    def _uspk(self, iss):
        ns = self.bridge.api(_ip(iss["project"], iss["iid"], "/notes?sort=desc&order_by=created_at&per_page=10"))
        gp, ag = _mod("_GP"), self.bridge.agent
        for n in ns:
            if n.get("system") or RECEIPT.match(bd := _s(n.get("body"))):
                continue
            au = (n.get("author") or {}).get("username")
            if au != ag and gp.is_addressed_to_others(bd, ag):
                continue
            return au != ag
        return False

    def _ship_nr(self, iss, info):
        b, ad = self.bridge, 0.0
        for pg in range(1, 6):
            if (evs := _try(lambda p=pg: b.api(_ip(iss["project"], iss["iid"], f"/resource_label_events?per_page=100&page={p}")) or ())) is None:
                return False
            ad = max([ad, *(_ts(e.get("created_at")) for e in evs if e.get("action") == "add" and (e.get("label") or {}).get("name") == SHIP_LABEL)])
            if len(evs) < 100:
                break
        if not ad:
            return False
        mre = self._mre((info.get("author") or {}).get("username") or "")
        for n in b.api(_ip(iss["project"], iss["iid"], "/notes?sort=desc&order_by=created_at&per_page=50")):
            if not n.get("system") and (n.get("author") or {}).get("username") == b.agent:
                if _ts(n.get("created_at")) < ad - 900:
                    break
                if mre and mre.search(n.get("body") or ""):
                    return False
        return True

    def _mre(self, *ex):
        ppl = ({u for u in self.bridge.users.values() if u} | set(ex)) - {"", self.bridge.agent}
        return re.compile("|".join(rf"@{re.escape(p)}(?![\w.-])" for p in sorted(ppl))) if ppl else None

    def _owner_agents(self):
        return _HR.list_agents(
            binary=os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc",
            detailed=False, timeout=10,
        )

    def owner(self, repo, url, *, _oc=None):
        if not repo:
            return {}
        if getattr(self.bridge, "run", None) is subprocess.run and "sh" not in getattr(self.bridge, "__dict__", {}):
            if _oc is not None:
                if _oc[0] is _UNSET:
                    _oc[0] = self._owner_agents()
                ags = _oc[0]
            else:
                ags = self._owner_agents()
            return find_scheduler().owner_of(url, repo, ags)
        return json.loads(self.bridge.sh([sys.executable, str(Path(__file__).with_name("find-scheduler.py")), repo, "--owner-of", url]))

    def agent_status(self, pane: str) -> str:
        def _fetch() -> str:
            info = _HR.parse_hc_get_payload(self.bridge.sh(["hc", "get", "--json", pane]))
            if _HR.is_agy_approve_plan_status(info):
                scr = _try(lambda: _HR.extract_read_text(self.bridge.sh(["hc", "read", "--json", "--lines", "0", pane])), "")
                return _HR.resolve_effective_status(info, screen_text=scr)
            return str(info.get("agent_status") or "unknown")
        return _try(_fetch, "unknown")

    def _asnap(self):
        det = lambda it: _HR.parse_hc_get_payload(raw) if it.get("pane_id") and (
            raw := _try(lambda: self.bridge.sh(["hc", "get", "--json", str(it["pane_id"])]), "")) else it
        return _try(lambda: [d for it in _HR.parse_hc_list_payload(self.bridge.sh(["hc", "ls", "--json"]))
                             if it.get("state") != "finished" and _HR.is_agent_terminal(d := det(it))])

    def _bgw(self, pane, own, now, ags):
        b, hit = self.bridge, next((a for a in (ags or ()) if str(a.get("pane_id") or "") == pane), {})
        return _mod("_AL").blocking_reason(
            str(own.get("scheduler") or "") or str(hit.get("name") or ""), pane,
            agents=ags, task=str(own.get("task") or ""), now=now, state_root=self.home / "state",
            ps_reader=lambda: _try(lambda: b.sh(["ps", "-axo", "pid,command"]), ""),
            screen_reader=lambda p: _HR.extract_read_text(_try(lambda: b.sh(["hc", "read", "--json", "--lines", "24", p]), "")),
            agent_kind=str(hit.get("agent") or hit.get("kind") or ""))

    def _busy(self, sp, *, agents=None):
        if (al := list(agents) if agents is not None else self._asnap()) is None:
            return None
        bp, mf = {a.get("pane_id"): a for a in al}, self.home / "state" / "members.json"
        if not mf.exists() or not (nm := (bp.get(sp) or {}).get("name")):
            return []
        if (ms := _try(lambda: json.loads(mf.read_text()))) is None:
            return None
        return sorted({r for p, m in ms.items() if m.get("scheduler") == nm
                       and (bp.get(p) or {}).get("agent_status") == "working"
                       and (r := _ROLE.get(m.get("profile", ""), m.get("profile", "")))})

    def relay_body(self, msg, text, *, mode="analyze", context=None, project=None, exclude_related=()):
        b = self.bridge
        if context is None:
            src = {**msg, "reply_to": "", "root_id": "", "context_warning": ""} if text.startswith("/") else dict(msg)
            context = b.message_context(src, project or b.project, b.take_pending_images(msg.get("chat_id", "")), exclude_related=exclude_related)
        if not (text := b.strip_images(text)) and not context:
            return ""
        bd = text if text.startswith("/") and not context else "\n\n".join(x for x in (text, context) if x) + "\n\n_（来自飞书秘书）_"
        return b.execution_body(bd, mode)

    def notify_recalled(self, url, project, iid, *, note_id=None, is_issue=False):
        cu = canon(url)
        repo = str((self.watched().get(cu) or {}).get("repo") or self._repos().get(project) or "")
        own = (_try(lambda: self.owner(repo, cu), {}) or {}) if repo else {}
        pane = own.get("pane") if "pane" in own else own.get("live_pane")
        if not pane and is_issue:
            orig = (self._inb().get("origins") or {}).get(cu)
            pane = _s(orig.get("launch_pane")) if _isd(orig) else ""
        if not pane:
            return False
        ref = self.ref(project, int(iid))
        tx = (
            f"[飞书撤回通知] {ref}（{cu}）用户已撤回建单消息，该任务已自动关闭。"
            "请立即停止处理并清理现场，无需在 GitLab 回复。"
            if is_issue else
            f"[飞书撤回通知] {ref}（{cu}）用户刚刚撤回了发给你的上一条飞书消息"
            f"（原 #note_{note_id} 已从 GitLab 删除）。请立即忽略那条消息，不要按它改代码、执行或回复；"
            "若此前尚未回复则无需在 GitLab 回复。本条仅作撤回通知，不构成任何新指令。"
        )
        try:
            _HR.send_text(pane, tx, runner=self.bridge.run, sleep_fn=self.bridge.sleep)
            return True
        except Exception as err:
            self._log(f"secretary recall notify to {pane} for {ref} failed: {str(err)[:200]}")
            return False

    def relay(self, url, msg, text, ack="", *, mode="analyze", status=""):
        b, st = self.bridge, self.state
        mid, th, cu = msg["message_id"], bool(msg.get("thread_id")), canon(url)
        hasattr(b, "ensure_not_recalled") and b.ensure_not_recalled(mid)
        iss = st["issues"].get(cu) or st["issues"].get(url)
        p, i = (str(iss["project"]), int(iss["iid"])) if iss else _try(
            lambda: _mod("_GP").parse_issue_url(b.host, cu), (b.project, int(cu.rsplit("/", 1)[-1])))
        fe = st.get("followed", {}).get(cu)
        omid = str(fe.get("origin_mid") or "") if _isd(fe) else ""
        if not (bd := self.relay_body(msg, text, mode=mode, project=p, exclude_related=(omid,) if omid else ())):
            return b.reply(mid, "这条没有内容，没转。", f"sec-empty-{mid}", in_thread=th)
        hasattr(b, "ensure_not_recalled") and b.ensure_not_recalled(mid)
        self.retrack(cu)
        nid = b.note_as_user(p, i, f"@{b.agent} {bd}")
        hasattr(b, "record_delivery") and b.record_delivery(
            mid, msg, {"kind": "note", "project": p, "iid": i, "note_id": nid, "url": cu})
        _isd(fe) and fe.__setitem__("last_active_at", int(b.now()))
        iss = iss if iss is not None else self.track(cu, {**(self.watched().get(cu) or {}), "project": p, "iid": i})
        isinstance(nid, int) and (iss.setdefault("last_note", nid), iss.pop("standby_since", None))
        iss["relayed_from_feishu"] = True
        if self.auto_resume_patrol(cu, text) and "恢复巡检" not in ack:
            ack = f"{ack}已自动恢复巡检。"
        ttl = f" {iss['title']}" if iss and iss.get("title") else ""
        rc = f"已转给 [{self.ref(p, i)}]({url}){ttl}。{ack}" + (f"\n{status.strip()}" if status.strip() else "")
        rid = b.reply(mid, rc, f"sec-relayed-{mid}", in_thread=th)
        hasattr(b, "record_delivery_reply") and b.record_delivery_reply(mid, rid)
        self.remember_message(rid, cu)

    def linkify(self, text):
        bi, br = {}, {}
        for u, it in self.state["issues"].items():
            if not _isd(it) or it.get("iid") is None:
                continue
            p, sid = str(it.get("project") or "").strip().strip("/"), str(it["iid"])
            bi.setdefault(sid, []).append((p, u))
            if p:
                br[(p.lower(), sid)] = (p, u)
        us = {k: v[0] for k, v in bi.items() if len(v) == 1}

        def _rep(m):
            if m.group(1) and m.group(2):
                if hit := br.get((m.group(1).lower(), m.group(2))):
                    return f"[{self.ref(hit[0], int(m.group(2)))}]({hit[1]})"
                return m.group(0)
            if sid := m.group(3):
                if hit := us.get(sid):
                    return f"[{self.ref(hit[0], int(sid))}]({hit[1]})"
            return m.group(0)

        return _LINKIFY_RE.sub(_rep, text)

    def recent_notes(self, *, candidates=None):
        b, out = self.bridge, []
        src = self.state["issues"].values() if candidates is None else candidates
        for it in sorted(src, key=lambda x: (x.get("project", ""), x["iid"])):
            if not (ns := _try(lambda x=it: b.api(_ip(x["project"], x["iid"], "/notes?sort=desc&order_by=created_at&per_page=10")))):
                continue
            kp = [n for n in ns if not n.get("system") and not RECEIPT.match(strip_kind_tag(n.get("body") or "")[0])][:3]
            ref = self.ref(str(it.get("project") or ""), int(it["iid"]))
            for n in reversed(kp):
                au = (n.get("author") or {}).get("username") or (n.get("author") or {}).get("name") or ""
                bd = _FOLD.sub("", strip_kind_tag(n.get("body") or "")[0]).strip()[:400]
                out.append(f"- {ref} {'Agent' if au == b.agent else '用户'}（{str(n.get('created_at') or '')[:16]}）：{bd}")
        return out

    @staticmethod
    def _ambiguous_iids(cands):
        bi = {}
        [bi.setdefault(i, set()).add(str(it.get("project") or "")) for it in cands if type(i := it.get("iid")) is int and i > 0]
        return {i for i, ps in bi.items() if len(ps) > 1}

    def _is_candidate_closed(self, item, *, closed_urls, active_urls):
        if item.get("closed") is True or _s(item.get("state")).lower() == "closed":
            return True
        p, i = str(item.get("project") or getattr(self.bridge, "project", "") or ""), item.get("iid")
        cu = (canon(str(item["url"])) if item.get("url") else
              canon(self.bridge.issue_url(p, i)) if p and type(i) is int and hasattr(self.bridge, "issue_url") else "")
        return bool(cu and cu in closed_urls and cu not in active_urls)

    def _tsets(self):
        inb = self._inb()
        sig = (id(inb), len(inb.get("origins") or ()), len(inb.get("watched_issues") or ()), len(inb.get("closed_origins") or ()))
        if self._ic[0] != sig:
            ia = {canon(u) for u in (inb.get("origins") or ())} | {canon(u) for u in (inb.get("watched_issues") or ())}
            ic = {canon(u) for u in (inb.get("closed_origins") or ())}
            self._ic = (sig, ic, ia, {r for u in (ic - ia) if (r := _uref(u)) is not None})
        ic, ia, ir = self._ic[1:]
        if not (ths := self.bridge.state.get("threads")):
            return ic, ia, ir
        cu_s, au_s, cr_s = set(ic), set(ia), set(ir)
        for th in ths.values():
            if _isd(th) and (p := th.get("project")) and (i := th.get("iid")):
                u, k = canon(self.bridge.issue_url(str(p), int(i))), (str(p), int(i))
                if th.get("closed"):
                    cu_s.add(u)
                    u not in au_s and cr_s.add(k)
                elif u not in ic:
                    au_s.add(u)
                    cr_s.discard(k)
        return cu_s, au_s, cr_s

    def _prepare_routing_candidates(self, text, candidates, linked_issue, recent):
        _, _, cr = self._tsets()
        exp, dp = _exp_iids(text), getattr(self.bridge, "project", "") or ""
        id_, pd = self.state.get("issues", {}), self.state.get("patrol_paused")
        isig = (id(id_), len(id_))
        if self._kc[0] != isig:
            kbk, kbi = {}, {}
            for inf in id_.values():
                if _isd(inf) and type(i := inf.get("iid")) is int:
                    kbk[(str(inf.get("project") or dp), i)] = inf
                    kbi.setdefault(i, inf)
            self._kc = (isig, kbk, kbi)
        kbk, kbi = self._kc[1], self._kc[2]
        pr = ({(str(v.get("project") or ""), int(v["iid"])) for v in pd.values()
               if _isd(v) and type(v.get("iid")) is int} if pd else ())
        now = self.bridge.now() if hasattr(self.bridge, "now") else time.time()
        qcut, WL, hk, hc, hp = now - 7200, WAITING_LABEL, bool(kbk), bool(cr), bool(pr)
        c0, c1, c2, i0, i1, i2 = [], [], [], [], [], []
        ac1, ac2, ai1, ai2 = c1.append, c2.append, i1.append, i2.append
        ca, ia, drop, fast = (c0.append, ac1, ac2), (i0.append, ai1, ai2), set(), not (hk or hc or hp)
        for it in candidates:
            if fast:
                try:
                    if it["state"] == "opened" and "closed" not in it and "last_question_at" not in it and "waiting_user" not in it:
                        ls = it["labels"]
                        if ls and WL in ls:
                            ac1(it)
                            ai1({"iid": it["iid"], "title": it["title"], "project": it["project"], "waiting_user": True, "priority": "high"})
                        else:
                            ac2(it)
                            ai2({"iid": it["iid"], "title": it["title"], "project": it["project"]})
                        continue
                except KeyError:
                    pass
            iid = it["iid"] if "iid" in it else None
            is_i = type(iid) is int
            if (hc or ("state" in it and it["state"] != "opened") or ("closed" in it and it["closed"] is True)) and not (
                is_i and (iid == linked_issue or iid in exp)):
                st = it["state"] if "state" in it else None
                if (("closed" in it and it["closed"] is True)
                        or (st is not None and (st == "closed" or str(st).strip().lower() == "closed"))
                        or (hc and is_i and (it.get("project") or dp, iid) in cr)):
                    is_i and drop.add(iid)
                    continue
            kn = (kbk.get((it.get("project") or dp, iid)) or kbi.get(iid)) if (hk and is_i) else None
            ls = (it["labels"] if "labels" in it else None) or (kn.get("labels") if kn else None)
            w = (bool(ls) and WL in ls) or ("waiting_user" in it and bool(it["waiting_user"])) or bool(kn and kn.get("waiting_user"))
            lq = (it["last_question_at"] if "last_question_at" in it else 0) or (kn.get("last_question_at") if kn else 0)
            rq = bool(lq) and float(lq) >= qcut
            ide = {k: it[k] for k in ("iid", "title", "project") if k in it}
            w and ide.update(waiting_user=True, priority="high")
            rq and ide.update(recent_question=True, priority="high")
            hp and is_i and (it.get("project") or dp, iid) in pr and ide.__setitem__("patrol_paused", True)
            ca[(bi := 2 - w - rq)](it)
            ia[bi](ide)
        frec = [it for it in recent if (type(i := it.get("iid")) is int and (i == linked_issue or i in exp)) or not (
            (type(i) is int and i in drop) or ("closed" in it and it["closed"] is True)
            or ("state" in it and str(it["state"] or "").strip().lower() == "closed")
            or (hc and type(i) is int and (it.get("project") or dp, i) in cr))]
        return c0 + c1 + c2, frec, i0 + i1 + i2

    def classify_intent(self, text, context="", *, candidates=None, linked_issue=None, recent=None, linked_issues=None):
        self.intent_error = None
        cands, recent, idents = self._prepare_routing_candidates(
            text, list(self.known_tasks().values()) if candidates is None else candidates, linked_issue, recent or [])
        amb = self._ambiguous_iids(cands)
        aw = {it["iid"] for it in idents if it.get("waiting_user") and type(it.get("iid")) is int}
        pay = dict(current_message=text, context=context, candidates=idents, linked_issue=linked_issue,
                   recent=recent, **({"linked_issues": sorted(linked_issues)} if linked_issues else {}))
        if (resp := self.ask_model(json.dumps(pay, ensure_ascii=False))) is None:
            self.intent_error = self.intent_error or "no_response"
            return None
        if (it := _try(lambda: json.loads(resp))) is None:
            self.intent_error = "invalid_json"
            return None
        res = _mod("_INTENT").validate_intent(
            it, text, cands, linked_issue, recent, ambiguous_issues=amb, linked_issues=linked_issues, awaiting_issues=aw)
        self.intent_error = "invalid_intent" if res is None else None
        return res

    _RETRYABLE_AGENT_ERRORS = frozenset({"timeout", "process_exit", "process_error", "empty_response", "interrupted_turn"})

    def native_tools_extension_path(self):
        """定位飞书秘书 pi 原生受控工具扩展路径（仅当 tool=pi 且扩展文件存在时返回）。"""
        if str(self._mcfg().get("tool") or "").strip().lower() != "pi":
            return None
        for cand in (
            Path(self.home) / "omp-extensions/pi-secretary-tools.mjs",
            Path(__file__).resolve().parents[1] / "omp-extensions/pi-secretary-tools.mjs",
        ):
            if cand.is_file():
                return cand
        return None

    def supports_native_tools(self):
        return self.native_tools_extension_path() is not None

    def run_agent_turn(
        self,
        material,
        *,
        system_prompt="",
        before_retry=None,
        retry=True,
        mode="no_tools",
        forbid_tools=True,
        extra_args=(),
        extra_env=None,
    ):
        self.intent_error, self.intent_diag, rc, cfg = None, "", _mod("_RC"), self._mcfg()
        model = str(cfg.get("model") or "")
        delays = tuple(getattr(self, "agent_retry_delays", self.AGENT_RETRY_DELAYS)) if retry else ()
        sleep_fn = getattr(self.bridge, "sleep", time.sleep)
        total = 1 + len(delays)
        for attempt in range(total):
            if attempt > 0:
                callable(before_retry) and before_retry()
                if (delay := float(delays[attempt - 1])) > 0:
                    sleep_fn(delay)
                callable(before_retry) and before_retry()
            t0 = time.monotonic()
            try:
                rep, _, err, diag = rc.run_headless(
                    "secretary", prompt=material, system_prompt=system_prompt, mode=mode,
                    forbid_tools=forbid_tools, overrides=cfg, defaults=_DEF_MDL, hwf_home=self.home,
                    timeout_s=int(cfg["timeout_s"]),
                    extra_args=extra_args, extra_env=extra_env,
                    run=lambda *a, **kw: self.bridge.run(*a, stdin=subprocess.DEVNULL, **kw))
            except rc.RoleConfigError as e:
                self.intent_error, self.intent_diag = "start_error", str(e)[:300]
                self._log(f"secretary run_agent_turn config error (model={model}): {str(e)[:300]}")
                return None
            except subprocess.SubprocessError as e:
                err, diag, rep = "process_error", str(e), None
            else:
                if not err and rep:
                    self.intent_error, self.intent_diag = None, ""
                    return rep
                err = "start_error" if err == "exec_error" else (err or "empty_response")
            elapsed = time.monotonic() - t0
            self.intent_error, self.intent_diag = err, str(diag or "")
            detail = f": {str(diag)[:300]}" if diag else ""
            self._log(
                f"secretary run_agent_turn failed (attempt {attempt + 1}/{total}, "
                f"model={model}, err={err}, elapsed={elapsed:.1f}s){detail}"
            )
            if err not in self._RETRYABLE_AGENT_ERRORS:
                return None
        return None

    def ask_model(self, material):
        return self.run_agent_turn(material, system_prompt=_mod("_INTENT").INTENT_PROMPT, retry=False)
