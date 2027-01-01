#!/usr/bin/env python3
"""飞书秘书直连 Agent：按 roles.yaml 预设在指定本地仓库拉起独立 Herdr 交互终端，不走 GitLab 交付流程。"""

from __future__ import annotations

from contextlib import suppress
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import active_locks as _AL
import herdr_runtime as _HR
import role_config as _RC
from hwf_core.io import JSON_CACHE, atomic_write_text, load_script

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
START_TIMEOUT_S = 90.0
SEND_RETRY_DELAY_S = 1.5
DIRECT_POLL_INTERVAL_S = 5.0
DEFAULT_IDLE_TTL_MINUTES = 120.0
REPLY_CHAR_LIMIT = 3000
IDLE_FALLBACK_GRACE_S = 4.0
DRAFT_NUDGE_AFTER_S = 12.0
NO_RESPONSE_WARN_S = 90.0
CLEAR_POLL_ATTEMPTS = 12
MAX_CLOSED_HISTORY = 30
MAX_MSG_LINKS = 500
DEFAULT_WORKSPACE_ROOTS = ("~/code",)
DIRECT_COMMANDS = frozenset({"/agent", "/direct"})

_SESSION_ID_RE = re.compile(r"^#?(d[1-9][0-9]*)$", re.I)
_PRESET_TOKEN_RE = re.compile(r"^@([A-Za-z0-9][A-Za-z0-9._-]{0,31})$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NORM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_ALL_WORDS = frozenset({"all", "全部", "所有", "*"})
_LIST_SUBS = frozenset({"list", "ls", "status", "列表", "状态", "help", "帮助"})
_CLOSE_SUBS = frozenset({"close", "stop", "kill", "end", "关闭", "结束", "停止", "退出"})
_CLEAR_SUBS = frozenset({"clear", "reset", "清空", "清脑", "重置"})
_REPLY_CLEAR_CMDS = frozenset({"/clear", "/new", "/reset"})
_INSPECT_SUBS = frozenset({"screen", "show", "view", "log", "inspect", "查看", "看屏", "进度", "状态查看"})
_NEW_SUBS = frozenset({"new", "新开", "新建"})
_VERIFY_RE = re.compile(r"Verification Required|VALIDATION_REQUIRED", re.I)
_VERIFY_TAIL_OK_RE = re.compile(
    r"^(?:Error ID:|Verify your account|https?://|[─━\s-]+$|[>❯]\s*$|⚠?\s*Verification Required\b)", re.I,
)
_STATUS_ZH = {
    "working": "运行中",
    "idle": "空闲待命",
    "done": "空闲待命",
    "blocked": "等待确认",
    "error": "异常停住",
    "closed": "已关闭",
    "unknown": "状态不明",
}

_SETTLE_MOD = None


def _settle():
    global _SETTLE_MOD
    if _SETTLE_MOD is None:
        _SETTLE_MOD = load_script("member-settle.py", module_name="hwf_member_settle")
    return _SETTLE_MOD


def _s(val: Any) -> str:
    return "" if val is None else str(val).strip()


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()[:16]


def _norm_key(text: str) -> str:
    return _NORM_RE.sub("", _s(text).lower())


def _is_verification_required(screen: str) -> bool:
    lines = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()][-6:]
    for idx in range(len(lines) - 1, -1, -1):
        if _VERIFY_RE.search(lines[idx]):
            return all(_VERIFY_TAIL_OK_RE.match(after) for after in lines[idx + 1 :])
    return False


def _clean_screen_excerpt(screen: str, *, max_lines: int = 40, max_chars: int = 1600) -> str:
    lines = [ln.rstrip() for ln in (screen or "").splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    tail = "\n".join(lines[-max_lines:]).strip()
    if len(tail) > max_chars:
        tail = "…\n" + tail[-max_chars:].lstrip()
    return tail


def _trim_dict(mapping: dict[str, Any], limit: int) -> None:
    while len(mapping) > limit:
        mapping.pop(next(iter(mapping)), None)


def _format_reply_for_feishu(reply: str, *, saved_path: Path | None = None) -> str:
    text = (reply or "").strip()
    if not text:
        return "（本轮未捕获到文本输出，可在 Herdr 终端查看。）"
    if len(text) <= REPLY_CHAR_LIMIT:
        return text
    head = text[:1400].rstrip()
    tail = text[-1200:].lstrip()
    omitted = max(0, len(text) - len(head) - len(tail))
    note = f"完整内容已保存至 `{saved_path}`" if saved_path else "可在 Herdr 终端查看全文"
    return f"{head}\n\n…（中间省略约 {omitted} 字，{note}）…\n\n{tail}"


def _render_prompt_prefix(preset_name: str, preset_spec: Mapping[str, Any], *, hwf_home: Path) -> str:
    raw = _s(preset_spec.get("prompt_prefix") or preset_spec.get("system_prompt"))
    has_rounds_cfg = preset_spec.get("max_rounds") is not None
    if not raw:
        if has_rounds_cfg:
            eff = _RC.resolve_discuss_max_rounds(direct_preset=preset_name, hwf_home=hwf_home)
            return f"当前配置的讨论阶段汇报轮次上限：max_rounds={eff}（按信息增量收敛，达到该轮次未收敛时先清窗格并向用户汇报阶段性共识与剩余分歧）。"
        return ""
    if "{max_rounds}" in raw or preset_name.lower() == "discuss" or has_rounds_cfg:
        eff = _RC.resolve_discuss_max_rounds(direct_preset=preset_name, hwf_home=hwf_home)
        if "{max_rounds}" in raw:
            return raw.replace("{max_rounds}", str(eff))
        if has_rounds_cfg:
            return f"{raw}\n当前配置的讨论阶段汇报轮次上限：max_rounds={eff}（按信息增量收敛，达到该轮次未收敛时先清窗格并向用户汇报阶段性共识与剩余分歧）。"
    return raw


def _build_initial_prompt(
    *,
    sid: str,
    workspace: str,
    repo: str,
    preset: str,
    kind: str,
    model: str,
    instruction: str,
    prompt_prefix: str = "",
    is_hwf_home: bool = False,
) -> str:
    lines = [
        f"【飞书秘书直连会话 {sid}】",
        f"工作目录：{repo}（工作区：{workspace}）",
        f"配置预设：{preset}（{kind}/{model or '默认'}）",
        "说明：这是用户通过飞书私聊直接拉起的本机直连会话，**不走** GitLab issue 或 team-up 交付流程"
        "（不要建单、不要维护 .hwf/tmp/INDEX.md 或 STATE.md）。"
        "请直接响应下方用户消息（日常对话、问答、查资料、改代码或运维操作均可），用简洁清晰的中文回复；"
        "如涉及文件改动或命令执行，附带简要结果与验证情况；"
        "如遇需要拍板或未明确授权的不可逆高风险操作，请停下来说明选项并等待用户回复。",
    ]
    if is_hwf_home:
        lines.append(
            "目录提示：当前目录为 team-up 运行目录（~/.hwf），可直接修改本机私有配置"
            "（如 roles.local.yaml、feishu-bridge.local.json、gitlab-inbox.local.json 等）或执行运维/更新操作；"
            "如需修改受追踪源码，请在独立开发仓（如 ~/code/team-up）中改动。"
        )
    if extra := _s(prompt_prefix):
        lines.append(extra)
    lines.extend(["", "用户消息：", instruction.strip()])
    return "\n".join(lines)


def _format_attachments_block(paths: Sequence[Path]) -> str:
    if not paths:
        return ""
    items = "\n".join(f"- `{p}`" for p in paths)
    return f"\n\n用户附带的本机文件（可直接读取查看）：\n{items}"


def _is_forbidden_path(path: Path) -> bool:
    try:
        rp = path.resolve()
    except OSError:
        return True
    return rp == Path("/") or rp == Path.home().resolve()


def _load_local_bridge_cfg(home: Path, fallback_cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = dict(fallback_cfg or {})
    disk = JSON_CACHE.get(home / "feishu-bridge.local.json", default=None, copy=False)
    if isinstance(disk, dict):
        for k in ("workspaces", "workspace_roots", "direct_agent_default", "direct_default_workspace", "direct_idle_ttl_minutes"):
            if k in disk:
                merged[k] = disk[k]
    return merged


def discover_workspaces(
    *,
    home: Path = HWF_HOME,
    bridge_cfg: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """合并显式 workspaces、gitlab-inbox.local.json 与 workspace_roots 扫描目录，返回去重工作区列表。"""
    cfg = _load_local_bridge_cfg(home, bridge_cfg)
    by_name: dict[str, dict[str, Any]] = {}
    by_real: dict[str, str] = {}

    def register(
        name: str,
        raw_path: Any,
        *,
        source: str,
        aliases: Sequence[str] = (),
        default_agent: str = "",
        gitlab_project: str = "",
        allow_override: bool = False,
    ) -> None:
        clean_name = _s(name)
        raw_str = _s(raw_path)
        if not clean_name or not raw_str:
            return
        p = Path(raw_str).expanduser()
        if not p.is_dir() or _is_forbidden_path(p):
            return
        real = str(p.resolve())
        extra_aliases = [_s(a) for a in aliases if _s(a)]
        if gitlab_project:
            extra_aliases.append(gitlab_project)
            tail = gitlab_project.rsplit("/", 1)[-1]
            if tail and tail != clean_name:
                extra_aliases.append(tail)
        if p.name and p.name != clean_name:
            extra_aliases.append(p.name)

        if existing_name := by_real.get(real):
            ent = by_name[existing_name]
            for a in (clean_name, *extra_aliases):
                if a and a != ent["name"] and a not in ent["aliases"]:
                    ent["aliases"].append(a)
            if default_agent and (allow_override or not ent.get("default_agent")):
                ent["default_agent"] = default_agent
            if gitlab_project and not ent.get("gitlab_project"):
                ent["gitlab_project"] = gitlab_project
            return

        if clean_name in by_name and not allow_override:
            return
        ent = {
            "name": clean_name,
            "path": real,
            "source": source,
            "aliases": list(dict.fromkeys(a for a in extra_aliases if a != clean_name)),
            **({"default_agent": default_agent} if default_agent else {}),
            **({"gitlab_project": gitlab_project} if gitlab_project else {}),
        }
        by_name[clean_name] = ent
        by_real[real] = clean_name

    # 1. feishu-bridge.local.json 显式 workspaces（最高优先级）
    raw_ws = cfg.get("workspaces")
    if isinstance(raw_ws, Mapping):
        for wname, spec in raw_ws.items():
            if isinstance(spec, str):
                register(str(wname), spec, source="config", allow_override=True)
            elif isinstance(spec, Mapping):
                register(
                    str(wname),
                    spec.get("path") or spec.get("dir") or spec.get("repo"),
                    source="config",
                    aliases=spec.get("aliases") if isinstance(spec.get("aliases"), list) else (),
                    default_agent=_s(spec.get("agent") or spec.get("preset")),
                    allow_override=True,
                )

    # 2. gitlab-inbox.local.json 已接入仓库
    inbox_local = JSON_CACHE.get(home / "gitlab-inbox.local.json", default={}, copy=False)
    if isinstance(inbox_local, Mapping) and isinstance(projs := inbox_local.get("projects"), Mapping):
        for gp, rpath in projs.items():
            gp_s = _s(gp)
            rp_s = _s(rpath)
            if gp_s and rp_s:
                base = Path(rp_s).expanduser().name or gp_s.rsplit("/", 1)[-1]
                register(base, rp_s, source="gitlab-inbox", gitlab_project=gp_s)

    # 3. workspace_roots 扫描一级目录（默认 ~/code；显式配 [] 可关闭）
    roots = cfg.get("workspace_roots")
    if roots is None:
        roots = list(DEFAULT_WORKSPACE_ROOTS)
    if isinstance(roots, (list, tuple)):
        for root_raw in roots:
            rdir = Path(_s(root_raw)).expanduser()
            if not rdir.is_dir():
                continue
            with suppress(OSError):
                for child in sorted(rdir.iterdir(), key=lambda x: x.name.lower()):
                    if child.name.startswith(".") or not child.is_dir():
                        continue
                    register(child.name, str(child), source="root")

    # 4. 自动纳入 ~/.hwf（便于随时修改本机配置、开关与运维）
    if home.is_dir():
        register("hwf", str(home), source="builtin", aliases=(".hwf", "~/.hwf"))

    return sorted(by_name.values(), key=lambda item: (item["source"] != "config", item["name"].lower()))


def resolve_workspace(
    query: str,
    workspaces: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """根据用户输入的工作区名称/别名定位唯一目录；歧义或未找到返回结构化错误。"""
    q = _s(query)
    if not q:
        return None, {"ok": False, "error": "missing_workspace", "detail": "请指明要在哪个本地仓库/工作区运行。"}
    ql = q.lower()
    qn = _norm_key(q)

    # 1. 主名精确匹配
    exact_name = [dict(w) for w in workspaces if _s(w.get("name")).lower() == ql]
    if len(exact_name) == 1:
        return exact_name[0], None

    # 2. 别名 / GitLab 路径 / 目录 basename 精确匹配
    exact_alias = [
        dict(w) for w in workspaces
        if any(_s(a).lower() == ql for a in (w.get("aliases") or ()))
        or _s(w.get("gitlab_project")).lower() == ql
        or Path(_s(w.get("path"))).name.lower() == ql
    ]
    if len(exact_alias) == 1:
        return exact_alias[0], None
    if len(exact_alias) > 1:
        names = "、".join(w["name"] for w in exact_alias[:8])
        return None, {
            "ok": False, "error": "ambiguous_workspace", "candidates": [w["name"] for w in exact_alias],
            "detail": f"「{q}」同时匹配到多个工作区（{names}），请写全名称。",
        }

    # 3. 归一化精确匹配（忽略 - / _）
    if qn:
        norm_hits = [
            dict(w) for w in workspaces
            if _norm_key(w.get("name")) == qn
            or any(_norm_key(a) == qn for a in (w.get("aliases") or ()))
        ]
        if len(norm_hits) == 1:
            return norm_hits[0], None
        if len(norm_hits) > 1:
            names = "、".join(w["name"] for w in norm_hits[:8])
            return None, {
                "ok": False, "error": "ambiguous_workspace", "candidates": [w["name"] for w in norm_hits],
                "detail": f"「{q}」同时匹配到多个工作区（{names}），请写全名称。",
            }

    # 4. 唯一子串匹配（至少 3 个字符，防短词误命中）
    if len(qn) >= 3:
        sub_hits = [
            dict(w) for w in workspaces
            if qn in _norm_key(w.get("name"))
            or any(qn in _norm_key(a) for a in (w.get("aliases") or ()))
        ]
        if len(sub_hits) == 1:
            return sub_hits[0], None
        if len(sub_hits) > 1:
            names = "、".join(w["name"] for w in sub_hits[:8])
            return None, {
                "ok": False, "error": "ambiguous_workspace", "candidates": [w["name"] for w in sub_hits],
                "detail": f"「{q}」同时匹配到多个工作区（{names}），请写全名称。",
            }

    sample = "、".join(w["name"] for w in workspaces[:12])
    suffix = f"（当前可用：{sample}{' 等' if len(workspaces) > 12 else ''}）" if sample else "（当前未发现可用工作区，可在 feishu-bridge.local.json 配置 workspaces 或 workspace_roots）"
    return None, {
        "ok": False, "error": "workspace_not_found",
        "available": [w["name"] for w in workspaces[:20]],
        "detail": f"没找到名为「{q}」的本地工作区{suffix}。",
    }


def default_workspace(
    *,
    home: Path = HWF_HOME,
    bridge_cfg: Mapping[str, Any] | None = None,
    workspaces: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """用户未指定仓库（如 `/agent 你好` 或跨仓问答）时的默认工作目录：优先配置 -> 首个扫描根目录（如 ~/code）-> ~/.hwf。"""
    cfg = _load_local_bridge_cfg(home, bridge_cfg)
    ws_list = list(workspaces) if workspaces is not None else discover_workspaces(home=home, bridge_cfg=cfg)

    if pref := _s(cfg.get("direct_default_workspace")):
        hit, _ = resolve_workspace(pref, ws_list)
        if hit is not None:
            return hit
        p = Path(pref).expanduser()
        if p.is_dir() and not _is_forbidden_path(p):
            return {"name": p.name or "default", "path": str(p.resolve()), "source": "default", "aliases": []}

    roots = cfg.get("workspace_roots")
    if roots is None:
        roots = list(DEFAULT_WORKSPACE_ROOTS)
    if isinstance(roots, (list, tuple)):
        for root_raw in roots:
            rdir = Path(_s(root_raw)).expanduser()
            if rdir.is_dir() and not _is_forbidden_path(rdir):
                return {"name": rdir.name or "code", "path": str(rdir.resolve()), "source": "default", "aliases": []}

    if home.is_dir() and not _is_forbidden_path(home):
        return {"name": "hwf", "path": str(home.resolve()), "source": "default", "aliases": [".hwf", "~/.hwf"]}
    return ws_list[0] if ws_list else None


def parse_direct_command(text: str) -> dict[str, Any] | None:
    """解析 /agent 或 /direct 显式命令；不匹配时返回 None。"""
    raw = _s(text)
    if not raw:
        return None
    parts = raw.split(None, 1)
    head = parts[0].lower()
    if head not in DIRECT_COMMANDS:
        return None
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not rest:
        return {"action": "list"}

    tokens = rest.split(None, 1)
    sub = tokens[0].lower()
    tail = tokens[1].strip() if len(tokens) > 1 else ""
    if sub in _LIST_SUBS:
        return {"action": "list"}
    if sub in _CLOSE_SUBS:
        return {"action": "close", "target": tail}
    if sub in _CLEAR_SUBS:
        return {"action": "clear", "target": tail}
    if sub in _INSPECT_SUBS:
        return {"action": "inspect", "target": tail}

    new_session = False
    work = rest
    if sub in _NEW_SUBS:
        new_session = True
        work = tail
        if not work:
            return {"action": "usage", "detail": "用法：`/agent 新开 [@预设] <工作区> <指令>`"}

    preset = ""
    t2 = work.split(None, 1)
    if m := _PRESET_TOKEN_RE.match(t2[0]):
        preset = m.group(1)
        work = t2[1].strip() if len(t2) > 1 else ""
        if not work:
            return {"action": "usage", "detail": f"已指定预设 `@{preset}`，请补充 `<工作区> <指令>`。"}

    t3 = work.split(None, 1)
    target = t3[0]
    instruction = t3[1].strip() if len(t3) > 1 else ""

    if not new_session and not preset and (sm := _SESSION_ID_RE.match(target)):
        sid = sm.group(1).lower()
        if not instruction:
            return {"action": "usage", "detail": f"请补充要发给 `{sid}` 的内容，例如：`/agent {sid} 继续`。"}
        if instruction.lower() in _REPLY_CLEAR_CMDS:
            return {"action": "clear", "target": sid}
        return {"action": "send", "session_id": sid, "instruction": instruction}
    return {
        "action": "run",
        "workspace": target,
        "preset": preset,
        "instruction": instruction,
        "raw": work,
        "new_session": new_session,
    }


class DirectAgentManager:
    """管理飞书秘书拉起的本机直连 Herdr 交互式 Agent 会话。"""

    def __init__(self, bridge: Any, *, home: Path = HWF_HOME, hr: Any = _HR) -> None:
        self.bridge = bridge
        self.home = Path(home)
        self.hr = hr
        self.next_poll_at = 0.0
        st = bridge.state
        st.setdefault("direct_sessions", {})
        st.setdefault("direct_msgs", {})
        st.setdefault("direct_seq", 0)

    @property
    def sessions(self) -> dict[str, dict[str, Any]]:
        return self.bridge.state.setdefault("direct_sessions", {})

    @property
    def msg_map(self) -> dict[str, str]:
        return self.bridge.state.setdefault("direct_msgs", {})

    def _log(self, msg: str) -> None:
        fn = getattr(self.bridge, "log", None)
        if callable(fn):
            fn(msg)

    def _now(self) -> float:
        return float(self.bridge.now())

    def _hr_kw(self) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        run_fn = getattr(self.bridge, "run", None)
        if run_fn is not None and run_fn is not subprocess.run:
            kw["runner"] = run_fn
        return kw

    def _sleep(self, sec: float) -> None:
        fn = getattr(self.bridge, "sleep", time.sleep)
        fn(sec)

    def _idle_ttl_seconds(self) -> float:
        raw = _load_local_bridge_cfg(self.home, getattr(self.bridge, "cfg", None)).get("direct_idle_ttl_minutes")
        if raw is None:
            return DEFAULT_IDLE_TTL_MINUTES * 60.0
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_IDLE_TTL_MINUTES * 60.0
        return max(0.0, minutes * 60.0)

    def list_presets(self) -> list[dict[str, Any]]:
        presets = _RC.resolve_direct_agents(hwf_home=self.home)
        out: list[dict[str, Any]] = []
        for name, spec in presets.items():
            out.append({
                "name": name,
                "tool": _s(spec.get("tool")),
                "model": _s(spec.get("model")),
                "thinking": _s(spec.get("thinking") or spec.get("reasoning_effort")),
                "yolo": bool(spec.get("yolo", True)),
                "description": _s(spec.get("description")),
            })
        return out

    def list_workspaces(self) -> list[dict[str, Any]]:
        return discover_workspaces(home=self.home, bridge_cfg=getattr(self.bridge, "cfg", None))

    def active_sessions(self) -> list[dict[str, Any]]:
        items = [dict(s) for s in self.sessions.values() if isinstance(s, dict) and s.get("status") != "closed"]
        items.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
        return items

    def prompt_context(self) -> dict[str, Any]:
        """构造极简上下文供秘书模型做自然语言路由，不浪费 token。"""
        ws = self.list_workspaces()
        presets = self.list_presets()
        active = self.active_sessions()
        return {
            "direct_workspaces": [
                {"name": w["name"], **({"aliases": w["aliases"][:4]} if w.get("aliases") else {})}
                for w in ws[:40]
            ],
            "direct_presets": [
                {
                    "name": p["name"], "tool": p["tool"], "model": p["model"],
                    **({"description": p["description"][:80]} if p.get("description") else {}),
                }
                for p in presets[:12]
            ],
            **(
                {
                    "direct_sessions": [
                        {
                            "id": s["id"],
                            "workspace": s["workspace"],
                            "agent": s["preset"],
                            "status": s.get("status", "unknown"),
                            "awaiting_reply": bool(s.get("awaiting_reply")),
                            "last_prompt": _s(s.get("last_prompt"))[:120],
                        }
                        for s in active[:10]
                    ]
                }
                if active else {}
            ),
        }

    def remember_message(self, mid: str, sid: str) -> None:
        if mid and sid:
            self.msg_map[mid] = sid
            _trim_dict(self.msg_map, MAX_MSG_LINKS)

    def target_session(self, msg: Mapping[str, Any]) -> str | None:
        mp = self.msg_map
        for key in (msg.get("reply_to"), msg.get("root_id")):
            if key and key in mp:
                return mp[str(key)]
        return None

    def _next_session_id(self) -> str:
        seq = int(self.bridge.state.get("direct_seq") or 0) + 1
        while f"d{seq}" in self.sessions:
            seq += 1
        self.bridge.state["direct_seq"] = seq
        return f"d{seq}"

    def _prune_closed_history(self) -> None:
        closed = [
            (sid, float(s.get("closed_at") or s.get("updated_at") or 0))
            for sid, s in self.sessions.items()
            if isinstance(s, dict) and s.get("status") == "closed"
        ]
        if len(closed) <= MAX_CLOSED_HISTORY:
            return
        closed.sort(key=lambda x: x[1])
        for sid, _ in closed[:-MAX_CLOSED_HISTORY]:
            self.sessions.pop(sid, None)

    def _download_attachments_for_session(self, sid: str, msg: Mapping[str, Any] | None, extra: Sequence[Any] = ()) -> list[Path]:
        if not msg:
            return []
        b = self.bridge
        raw = msg.get("content") or ""
        finder = getattr(b, "find_attachments", None)
        atts = list(finder(raw)) if callable(finder) else []
        srcs: list[tuple[str, list[dict[str, Any]]]] = []
        if atts and msg.get("message_id"):
            srcs.append((str(msg["message_id"]), atts))
        srcs.extend(extra or ())
        if not srcs:
            return []
        saved: list[Path] = []
        base_dir = self.home / "state" / "direct-media" / sid
        seen_keys: set[str] = set()
        for src_mid, items in srcs:
            for a in items:
                k = str(a.get("key") or "")
                if not k or k in seen_keys:
                    continue
                seen_keys.add(k)
                wd = base_dir / k
                try:
                    p = b.download(src_mid, a, wd, 300)
                    saved.append(p)
                except Exception as exc:
                    self._log(f"direct_agent download attachment {k} failed: {exc}")
        return saved

    def _send_initial_prompt(self, pane_id: str, text: str) -> None:
        kw = self._hr_kw()
        try:
            self.hr.send_text(pane_id, text, sleep_fn=self._sleep, **kw)
            return
        except _HR.HerdrRuntimeError as exc:
            if exc.kind != "not_started":
                raise
            info = self.hr.get_terminal(pane_id, **kw)
            st = _s(info.get("agent_status")).lower()
            turn = info.get("turn")
            if info.get("state") == "live" and (st == "working" or (isinstance(turn, int) and turn > 0)):
                return
            if info.get("state") == "live" and st in ("idle", "done") and (not isinstance(turn, int) or turn == 0):
                self._sleep(SEND_RETRY_DELAY_S)
                self.hr.send_text(pane_id, text, sleep_fn=self._sleep, **kw)
                return
            raise

    def _resolve_existing_session(self, *, session_id: str = "", workspace: str = "") -> tuple[dict[str, Any] | None, str]:
        sid = _s(session_id).lstrip("#").lower()
        if sid:
            s = self.sessions.get(sid)
            if not isinstance(s, dict):
                return None, f"没找到直连会话 `{sid}`。"
            if s.get("status") == "closed":
                reason = "因空闲超时已自动关闭" if s.get("close_reason") == "idle_timeout" else "已关闭"
                return None, f"直连会话 `{sid}`（{s.get('workspace', '')}）{reason}；如需继续，请重新拉起。"
            return s, ""
        active = self.active_sessions()
        if workspace:
            ws_list = self.list_workspaces()
            ws, _ = resolve_workspace(workspace, ws_list)
            wname = ws["name"] if ws else _s(workspace)
            hits = [s for s in active if s.get("workspace", "").lower() == wname.lower()]
            if len(hits) == 1:
                return self.sessions[hits[0]["id"]], ""
            if len(hits) > 1:
                ids = "、".join(f"`{h['id']}`" for h in hits)
                return None, f"工作区 `{wname}` 有多个存活会话（{ids}），请指明会话 ID。"
            return None, f"工作区 `{wname}` 当前没有存活的直连会话。"
        if len(active) == 1:
            return self.sessions[active[0]["id"]], ""
        if not active:
            return None, "当前没有存活的直连 Agent 会话。"
        ids = "、".join(f"`{s['id']}`({s['workspace']})" for s in active[:8])
        return None, f"当前有多个存活的直连会话（{ids}），请指明会话 ID 或工作区。"

    def _verify_session_live(self, sess: dict[str, Any]) -> dict[str, Any] | None:
        try:
            info = self.hr.get_terminal(sess["pane_id"], **self._hr_kw())
        except _HR.HerdrRuntimeError as exc:
            if _HR.is_not_found_error(exc):
                sess["status"] = "closed"
                sess["awaiting_reply"] = False
                sess["closed_at"] = self._now()
                return None
            raise
        if info.get("state") == "finished":
            sess["status"] = "closed"
            sess["awaiting_reply"] = False
            sess["closed_at"] = self._now()
            return None
        return info

    def _effective_status(self, info: Mapping[str, Any], *, visible_screen: str | None = None) -> tuple[str, str]:
        """返回直连会话真实有效状态；将 agy 产物落盘引发的假 Approve plan 阻塞归并为 idle。"""
        ast = _s(info.get("agent_status")).lower() or "unknown"
        vis = visible_screen if visible_screen is not None else ""
        if ast == "blocked" and _HR.is_agy_approve_plan_status(info):
            if visible_screen is None and (pane := _s(info.get("pane_id") or info.get("address"))):
                with suppress(Exception):
                    vis = self.hr.read_screen(pane, lines=30, visible_only=True, **self._hr_kw())
            if _HR.is_agy_artifact_review_idle(info, vis):
                return "idle", vis
        return ast, vis

    def send_to_session(
        self,
        session_id: str,
        instruction: str,
        *,
        msg: Mapping[str, Any] | None = None,
        extra_attachments: Sequence[Any] = (),
        chat_id: str = "",
    ) -> dict[str, Any]:
        sess, err = self._resolve_existing_session(session_id=session_id)
        if err or sess is None:
            return {"ok": False, "error": "session_not_found", "detail": err or f"没找到直连会话 {session_id}"}
        info = self._verify_session_live(sess)
        if info is None:
            self.bridge.persist()
            return {
                "ok": False, "error": "session_closed", "session_id": sess["id"], "workspace": sess["workspace"],
                "detail": f"直连会话 `{sess['id']}`（{sess['workspace']}）终端已关闭，请重新拉起。",
            }
        att_paths = self._download_attachments_for_session(sess["id"], msg, extra_attachments)
        body = _s(instruction) + _format_attachments_block(att_paths)
        if not body.strip():
            return {"ok": False, "error": "empty_instruction", "detail": "指令内容为空，未发送。"}
        kw = self._hr_kw()
        send_kw: dict[str, Any] = {"sleep_fn": self._sleep, **kw}
        if _s(info.get("agent_status")).lower() == "blocked":
            # 用户在飞书明确回复 blocked 会话时需 --force 穿过 hc exit 9 拦截；假 Approve plan 仍校验启动
            eff_ast, _ = self._effective_status(info)
            send_kw["force"] = True
            if eff_ast == "idle":
                send_kw["verify_started"] = True
        try:
            self.hr.send_text(sess["pane_id"], body, **send_kw)
        except _HR.HerdrRuntimeError as exc:
            return {"ok": False, "error": "send_failed", "session_id": sess["id"],
                    "detail": f"向直连会话 `{sess['id']}` 发送失败：{exc}"}
        now = self._now()
        if chat_id:
            sess["chat_id"] = chat_id
        sess.update(
            status="working",
            awaiting_reply=True,
            seen_working=False,
            sent_at=now,
            updated_at=now,
            base_turn=info.get("turn"),
            last_prompt=_s(instruction)[:240],
            blocked_hash="",
            error_hash="",
            draft_nudged_at=0.0,
            idle_since=0.0,
        )
        self.next_poll_at = 0.0
        self.bridge.persist()
        return {
            "ok": True,
            "action": "sent",
            "session_id": sess["id"],
            "workspace": sess["workspace"],
            "repo": sess["repo"],
            "preset": sess["preset"],
            "tool": sess["tool"],
            "model": sess["model"],
            "pane_id": sess["pane_id"],
            "attachments": len(att_paths),
        }

    def start_or_send(
        self,
        *,
        workspace: str = "",
        instruction: str = "",
        agent_name: str = "",
        session_id: str = "",
        new_session: bool = False,
        chat_id: str = "",
        msg: Mapping[str, Any] | None = None,
        extra_attachments: Sequence[Any] = (),
    ) -> dict[str, Any]:
        """拉起新的直连 Agent 交互终端，或复用指定会话/同工作区空闲会话并发送指令。"""
        clean_inst = _s(instruction)
        if not clean_inst and not extra_attachments and not (msg and msg.get("content")):
            return {"ok": False, "error": "empty_instruction", "detail": "请说明需要直连 Agent 执行的具体内容。"}

        # 若明确指定 session_id，直接续发
        if _s(session_id) and not new_session:
            return self.send_to_session(
                session_id, clean_inst, msg=msg, extra_attachments=extra_attachments, chat_id=chat_id,
            )

        ws_list = self.list_workspaces()
        if _s(workspace):
            ws, ws_err = resolve_workspace(workspace, ws_list)
            if ws_err or ws is None:
                return ws_err or {"ok": False, "error": "workspace_not_found", "detail": "未能定位目标工作区。"}
        else:
            ws = default_workspace(home=self.home, bridge_cfg=getattr(self.bridge, "cfg", None), workspaces=ws_list)
            if ws is None:
                return {"ok": False, "error": "workspace_not_found", "detail": "当前没有可用的默认工作目录，请先指定工作区。"}

        want_preset = _s(agent_name) or _s(ws.get("default_agent")) or _s(
            _load_local_bridge_cfg(self.home, getattr(self.bridge, "cfg", None)).get("direct_agent_default")
        )
        resolved_preset = _RC.resolve_direct_agent(want_preset, hwf_home=self.home)
        if resolved_preset is None:
            avail = "、".join(p["name"] for p in self.list_presets())
            return {
                "ok": False, "error": "preset_not_found",
                "available_presets": [p["name"] for p in self.list_presets()],
                "detail": f"没找到名为 `{want_preset}` 的直连 Agent 预设（当前可用：{avail}）。",
            }
        preset_name, preset_spec = resolved_preset

        # 未要求新开时，优先复用同一工作区且同预设的空闲存活会话
        if not new_session:
            for cand in self.active_sessions():
                if cand.get("workspace") == ws["name"] and cand.get("preset") == preset_name and not cand.get("awaiting_reply"):
                    live = self._verify_session_live(self.sessions[cand["id"]])
                    if live is not None and self._effective_status(live)[0] in ("idle", "done"):
                        res = self.send_to_session(
                            cand["id"], clean_inst, msg=msg, extra_attachments=extra_attachments, chat_id=chat_id,
                        )
                        if res.get("ok"):
                            res["reused"] = True
                            return res

        # 启动全新独立 Herdr 交互终端
        repo_path = ws["path"]
        try:
            comp = _RC.compile_direct_agent(preset_name, preset_spec, cwd=repo_path, repo=repo_path, hwf_home=self.home)
        except _RC.RoleConfigError as exc:
            return {"ok": False, "error": "config_error", "detail": f"直连 Agent 预设配置有误：{exc}"}

        kind, args = comp["kind"], comp["args"]
        model = _s(preset_spec.get("model"))
        sid = self._next_session_id()
        slug = _SLUG_RE.sub("-", ws["name"].lower()).strip("-")[:16] or "ws"
        term_name = f"direct-{slug}-{sid}"[:32]
        tab_id = self.hr.new_tab_id()
        tab_label = f"direct {ws['name']} {sid}"
        kw = self._hr_kw()
        try:
            space_id = (
                _HR.DEFAULT_SPACE_ID if (self.hr is _HR and "runner" in kw)
                else self.hr.find_space_for_scheduler(repo_path)
            )
        except Exception:
            space_id = _HR.DEFAULT_SPACE_ID

        labels = {
            "herdr.space": space_id,
            "herdr.tab": tab_id,
            "hwf.role": "direct",
            "hwf.direct_agent": preset_name,
            "hwf.direct_session": sid,
            "hwf.kind": kind,
            "hwf.repo": repo_path,
            "hwf.tab_label": tab_label,
        }
        try:
            created = self.hr.start_terminal(
                argv=[kind, *args],
                cwd=repo_path,
                name=term_name,
                no_parent=True,
                keep=True,
                no_notify=True,
                outlive_parent=True,
                labels=labels,
                terminal_env=_HR.team_terminal_env(),
                **kw,
            )
            pane_id = _s(created.get("address") or created.get("pane_id"))
            if not pane_id:
                raise _HR.HerdrRuntimeError("hc run returned no terminal address")
        except Exception as exc:
            return {"ok": False, "error": "launch_failed", "detail": f"启动直连 Agent（{kind}）失败：{exc}"}

        if not (self.hr is _HR and "runner" in kw):
            with suppress(Exception):
                self.hr.rename_tab(tab_id, tab_label, space_id=space_id, layout_terminal_id=pane_id)

        att_paths = self._download_attachments_for_session(sid, msg, extra_attachments)
        is_hwf_home = False
        with suppress(OSError):
            is_hwf_home = Path(repo_path).resolve() == self.home.resolve()
        prompt_text = _build_initial_prompt(
            sid=sid,
            workspace=ws["name"],
            repo=repo_path,
            preset=preset_name,
            kind=kind,
            model=model,
            instruction=clean_inst + _format_attachments_block(att_paths),
            prompt_prefix=_render_prompt_prefix(preset_name, preset_spec, hwf_home=self.home),
            is_hwf_home=is_hwf_home,
        )
        try:
            ready_info = self.hr.wait_until_ready(
                pane_id, timeout_s=START_TIMEOUT_S, kind=kind, ready_settle_s=6.0, sleep_fn=self._sleep, **kw,
            )
            self._send_initial_prompt(pane_id, prompt_text)
        except Exception as exc:
            with suppress(Exception):
                self.hr.close_terminal(pane_id, **kw)
            return {"ok": False, "error": "start_failed", "detail": f"直连 Agent 启动或发送首条指令失败：{exc}"}

        now = self._now()
        self.sessions[sid] = {
            "id": sid,
            "workspace": ws["name"],
            "repo": repo_path,
            "preset": preset_name,
            "tool": kind,
            "model": model,
            "pane_id": pane_id,
            "term_name": term_name,
            "tab_id": tab_id,
            "chat_id": chat_id or self.bridge.secretary.chat,
            "status": "working",
            "awaiting_reply": True,
            "seen_working": False,
            "created_at": now,
            "updated_at": now,
            "sent_at": now,
            "base_turn": ready_info.get("turn") if isinstance(ready_info, Mapping) else None,
            "last_prompt": clean_inst[:240],
            "last_reply_hash": "",
            "last_reply_at": 0.0,
            "blocked_hash": "",
            "error_hash": "",
            "draft_nudged_at": 0.0,
            "idle_since": 0.0,
            "session_id": "",
        }
        self._prune_closed_history()
        self.next_poll_at = 0.0
        self.bridge.persist()
        return {
            "ok": True,
            "action": "created",
            "reused": False,
            "session_id": sid,
            "workspace": ws["name"],
            "repo": repo_path,
            "preset": preset_name,
            "tool": kind,
            "model": model,
            "pane_id": pane_id,
            "attachments": len(att_paths),
        }

    def inspect_session(self, *, session_id: str = "", workspace: str = "", lines: int = 40) -> dict[str, Any]:
        sess, err = self._resolve_existing_session(session_id=session_id, workspace=workspace)
        if err or sess is None:
            return {"ok": False, "error": "session_not_found", "detail": err or "没找到对应的直连会话。"}
        kw = self._hr_kw()
        info = self._verify_session_live(sess)
        if info is None:
            self.bridge.persist()
            return {
                "ok": True, "session_id": sess["id"], "workspace": sess["workspace"],
                "status": "closed", "detail": f"直连会话 `{sess['id']}`（{sess['workspace']}）已关闭。",
            }
        screen = ""
        with suppress(Exception):
            screen = self.hr.read_screen(sess["pane_id"], lines=max(10, min(int(lines), 120)), visible_only=False, **kw)
        ast, _ = self._effective_status(info, visible_screen=screen if screen else None)
        sess["status"] = "working" if ast == "working" else ("blocked" if ast == "blocked" else ("error" if ast == "error" else "idle"))
        return {
            "ok": True,
            "session_id": sess["id"],
            "workspace": sess["workspace"],
            "repo": sess["repo"],
            "preset": sess["preset"],
            "tool": sess["tool"],
            "model": sess["model"],
            "status": sess["status"],
            "status_zh": _STATUS_ZH.get(sess["status"], sess["status"]),
            "awaiting_reply": bool(sess.get("awaiting_reply")),
            "last_prompt": _s(sess.get("last_prompt")),
            "screen_excerpt": _clean_screen_excerpt(screen, max_lines=max(10, min(int(lines), 60))),
        }

    def _close_ephemeral_children(self, parent_pane_id: str) -> list[str]:
        """级联清理该直连会话名下的全部 hwf.ephemeral=1 临时子窗格（如 discuss-peer 对手），防止漏关残留。"""
        if not parent_pane_id:
            return []
        list_fn = getattr(self.hr, "list_terminals", None)
        if not callable(list_fn):
            return []
        kw = self._hr_kw()
        try:
            terms = list_fn(all_states=True, **kw)
        except Exception:  # noqa: BLE001
            return []
        closed: list[str] = []
        for item in terms or ():
            if not isinstance(item, Mapping):
                continue
            labels = item.get("labels") if isinstance(item.get("labels"), Mapping) else {}
            if _s(labels.get("hwf.ephemeral")) != "1":
                continue
            owner_match = (
                _s(item.get("parent")) == parent_pane_id
                or _s(labels.get("hwf.parent")) == parent_pane_id
            )
            cid = _s(item.get("pane_id") or item.get("address"))
            if owner_match and cid and cid != parent_pane_id:
                with suppress(Exception):
                    self.hr.close_terminal(cid, **kw)
                    closed.append(_s(item.get("name")) or cid)
        return closed

    def close_session(self, *, session_id: str = "", workspace: str = "") -> dict[str, Any]:
        raw_id = _s(session_id).lower()
        targets: list[dict[str, Any]] = []
        if raw_id in _ALL_WORDS or _s(workspace).lower() in _ALL_WORDS:
            targets = [self.sessions[s["id"]] for s in self.active_sessions()]
            if not targets:
                return {"ok": True, "closed": [], "detail": "当前没有存活的直连 Agent 会话。"}
        else:
            sess, err = self._resolve_existing_session(session_id=session_id, workspace=workspace)
            if err or sess is None:
                return {"ok": False, "error": "session_not_found", "detail": err or "没找到对应的直连会话。"}
            targets = [sess]

        kw = self._hr_kw()
        closed_refs: list[str] = []
        now = self._now()
        for sess in targets:
            self._close_ephemeral_children(_s(sess.get("pane_id")))
            with suppress(Exception):
                self.hr.close_terminal(sess["pane_id"], **kw)
            sess["status"] = "closed"
            sess["awaiting_reply"] = False
            sess["closed_at"] = now
            sess["updated_at"] = now
            closed_refs.append(f"`{sess['id']}`（{sess['workspace']}）")
            # 清理该会话下载的临时附件
            shutil.rmtree(self.home / "state" / "direct-media" / sess["id"], ignore_errors=True)
        self._prune_closed_history()
        self.bridge.persist()
        return {
            "ok": True,
            "closed": [t["id"] for t in targets],
            "detail": f"已关闭直连会话：{'、'.join(closed_refs)}。",
        }

    def clear_session(self, *, session_id: str = "", workspace: str = "") -> dict[str, Any]:
        """原地清空存活直连会话的对话上下文（agy/claude 发 /clear，其余发 /new），保留原 Herdr 窗口与会话 ID。"""
        sess, err = self._resolve_existing_session(session_id=session_id, workspace=workspace)
        if err or sess is None:
            return {"ok": False, "error": "session_not_found", "detail": err or "没找到对应的直连会话。"}
        kw = self._hr_kw()
        info = self._verify_session_live(sess)
        if info is None:
            self.bridge.persist()
            return {
                "ok": False, "error": "session_closed", "session_id": sess["id"], "workspace": sess["workspace"],
                "detail": f"直连会话 `{sess['id']}`（{sess['workspace']}）终端已关闭，请重新拉起。",
            }
        sid = sess["id"]
        pane = sess["pane_id"]
        raw_ast = _s(info.get("agent_status")).lower() or "unknown"
        ast, vis = self._effective_status(info)
        if ast not in ("idle", "done"):
            zh = _STATUS_ZH.get(ast, ast)
            return {
                "ok": False, "error": "session_busy", "session_id": sid, "workspace": sess["workspace"],
                "detail": f"直连会话 `{sid}`（{sess['workspace']}）当前处于{zh}状态，请等本轮完成后再清空（或直接 `/agent 关闭 {sid}`）。",
            }
        if not vis:
            with suppress(Exception):
                vis = self.hr.read_screen(pane, lines=30, visible_only=True, **kw)
        if _AL.detect_agy_background_task(vis):
            return {
                "ok": False, "error": "session_busy", "session_id": sid, "workspace": sess["workspace"],
                "detail": f"直连会话 `{sid}`（{sess['workspace']}）还有后台任务在运行，请等完成后再清空。",
            }

        kind = _s(info.get("agent") or sess.get("tool")).lower()
        clear_cmd = "/clear" if kind in ("agy", "claude") else "/new"
        old_agent_sid = _s((info.get("agent_session") or {}).get("value")) if isinstance(info.get("agent_session"), Mapping) else ""
        old_agent_sid = old_agent_sid or _s(sess.get("session_id"))

        try:
            clear_kw: dict[str, Any] = {"verify_started": False, "sleep_fn": self._sleep, **kw}
            if raw_ast == "blocked":
                clear_kw["force"] = True
            self.hr.send_text(pane, clear_cmd, **clear_kw)
        except _HR.HerdrRuntimeError as exc:
            return {
                "ok": False, "error": "clear_failed", "session_id": sid,
                "detail": f"清空直连会话 `{sid}` 上下文失败（发送 `{clear_cmd}` 出错）：{exc}",
            }

        cur = info
        new_agent_sid = ""
        for attempt in range(CLEAR_POLL_ATTEMPTS):
            self._sleep(0.5)
            with suppress(Exception):
                cur = self.hr.get_terminal(pane, **kw)
            cur_st = _s(cur.get("agent_status")).lower()
            cur_sid = _s((cur.get("agent_session") or {}).get("value")) if isinstance(cur.get("agent_session"), Mapping) else ""
            if cur_sid and cur_sid != old_agent_sid:
                new_agent_sid = cur_sid
                if not (self.hr is _HR and "runner" in kw):
                    with suppress(Exception):
                        self.hr.persist_session_label(pane, cur_sid)
                break
            if cur_st in ("idle", "done"):
                if kind == "agy":
                    scr = ""
                    with suppress(Exception):
                        scr = self.hr.read_screen(pane, lines=40, visible_only=True, **kw)
                    if "Antigravity CLI" in scr or attempt >= 1:
                        break
                elif not old_agent_sid or attempt >= 1:
                    break

        now = self._now()
        cur_turn = cur.get("turn") if isinstance(cur, Mapping) else None
        sess.update(
            status="idle",
            awaiting_reply=False,
            seen_working=False,
            updated_at=now,
            base_turn=cur_turn,
            last_turn=cur_turn,
            last_prompt="",
            last_reply_hash="",
            blocked_hash="",
            error_hash="",
            draft_nudged_at=0.0,
            idle_since=0.0,
            session_id=new_agent_sid,
        )
        self.bridge.persist()
        return {
            "ok": True,
            "action": "cleared",
            "session_id": sid,
            "workspace": sess["workspace"],
            "preset": sess["preset"],
            "tool": kind or sess.get("tool", ""),
            "command": clear_cmd,
            "detail": (
                f"🧹 已清空直连会话 `{sid}`（**{sess['workspace']}** · `{sess['preset']}`）的上下文"
                f"（已发送 `{clear_cmd}`），原窗口保留，可直接发新指令。"
            ),
        }

    def _push_to_user(self, sess: dict[str, Any], md: str, key: str) -> str:
        chat = _s(sess.get("chat_id")) or self.bridge.secretary.chat
        if not chat:
            return ""
        mid = self.bridge.send_chat(chat, md, key=key)
        if mid:
            self.remember_message(mid, sess["id"])
        self.bridge.secretary._record_push(mid, md, (f"direct:{sess['id']}:{sess['workspace']}",))
        return mid

    def _extract_reply(self, sess: dict[str, Any], info: Mapping[str, Any], screen: str) -> tuple[str | None, str]:
        settle = _settle()
        eff_info = dict(info)
        if sid := _s(sess.get("session_id")):
            lbls = dict(eff_info.get("labels") or {})
            lbls.setdefault("hwf.session", sid)
            eff_info["labels"] = lbls
        reply, source = settle.read_reply(eff_info, screen, min_reply_ts=float(sess.get("sent_at") or 0.0))
        if reply is not None:
            if resolved_sid := settle.resolve_session_id(eff_info, reply, source):
                sess["session_id"] = resolved_sid
                if "runner" not in self._hr_kw() and not (info.get("labels") or {}).get("hwf.session"):
                    with suppress(Exception):
                        self.hr.persist_session_label(sess["pane_id"], resolved_sid)
        return reply, source

    def _save_full_reply(self, sid: str, reply: str, now: float) -> Path | None:
        if len(reply) <= REPLY_CHAR_LIMIT:
            return None
        path = self.home / "state" / "direct-replies" / f"{sid}-{int(now)}.md"
        with suppress(OSError):
            atomic_write_text(path, reply.rstrip() + "\n")
            return path
        return None

    def poll(self, *, force: bool = False) -> int:
        """轮询所有存活直连会话：完成后自动提取回复回传飞书，卡确认或报错即时提醒。"""
        active = self.active_sessions()
        if not active:
            return 0
        now = self._now()
        if not force and now < self.next_poll_at:
            return 0
        self.next_poll_at = now + DIRECT_POLL_INTERVAL_S
        kw = self._hr_kw()
        pushed = 0
        dirty = False

        for snap in active:
            sid = snap["id"]
            sess = self.sessions.get(sid)
            if not isinstance(sess, dict) or sess.get("status") == "closed":
                continue
            pane = sess["pane_id"]
            try:
                info = self.hr.get_terminal(pane, **kw)
            except _HR.HerdrRuntimeError as exc:
                if _HR.is_not_found_error(exc):
                    self._close_ephemeral_children(pane)
                    was_waiting = bool(sess.get("awaiting_reply"))
                    sess.update(status="closed", awaiting_reply=False, closed_at=now, updated_at=now)
                    dirty = True
                    if was_waiting:
                        self._push_to_user(
                            sess,
                            f"⚠️ **直连 Agent `{sid}`（{sess['workspace']}）已意外退出**\n终端已关闭且未捕获到完成回复。",
                            f"dir-gone-{sid}-{int(now)}",
                        )
                        pushed += 1
                else:
                    self._log(f"direct_agent poll {sid} failed: {exc}")
                continue

            if info.get("state") == "finished":
                self._close_ephemeral_children(pane)
                was_waiting = bool(sess.get("awaiting_reply"))
                sess.update(status="closed", awaiting_reply=False, closed_at=now, updated_at=now)
                dirty = True
                if was_waiting:
                    reply, _ = self._extract_reply(sess, info, "")
                    if reply and _sha(reply) != sess.get("last_reply_hash"):
                        saved = self._save_full_reply(sid, reply, now)
                        body = _format_reply_for_feishu(reply, saved_path=saved)
                        self._push_to_user(
                            sess,
                            f"✅ **直连 Agent `{sid}`（{sess['workspace']}）已完成并退出**\n\n{body}",
                            f"dir-fin-{sid}-{_sha(reply)[:8]}",
                        )
                    else:
                        self._push_to_user(
                            sess,
                            f"⚠️ **直连 Agent `{sid}`（{sess['workspace']}）已退出**（未获取到新回复）。",
                            f"dir-fin-{sid}-{int(now)}",
                        )
                    pushed += 1
                continue

            if isinstance(asess := info.get("agent_session"), Mapping) and (sv := _s(asess.get("value"))):
                if sess.get("session_id") != sv:
                    sess["session_id"] = sv
                    dirty = True

            ast = _s(info.get("agent_status")).lower() or "unknown"
            turn = info.get("turn")
            base_turn = sess.get("base_turn")
            turn_advanced = isinstance(turn, int) and isinstance(base_turn, int) and turn > base_turn
            if isinstance(turn, int) and turn != sess.get("last_turn"):
                # 用户回到电脑直接在 Herdr 终端续聊时，同步刷新活跃时间以重置空闲计时
                if sess.get("last_turn") is not None and not sess.get("awaiting_reply"):
                    sess["updated_at"] = now
                sess["last_turn"] = turn
                dirty = True

            if ast == "working":
                if sess.get("status") != "working" or not sess.get("seen_working"):
                    sess.update(status="working", seen_working=True, updated_at=now, blocked_hash="", error_hash="", idle_since=0.0)
                    dirty = True
                continue

            if ast == "blocked":
                vis = ""
                with suppress(Exception):
                    vis = self.hr.read_screen(pane, lines=30, visible_only=True, **kw)
                if _HR.is_agy_artifact_review_idle(info, vis):
                    # agy 产物落盘后上报的 Approve plan 假阻塞：终端实已回到 > 提示符，按正常空闲/完成处理
                    ast = "idle"
                else:
                    excerpt = _clean_screen_excerpt(vis, max_lines=25, max_chars=1200)
                    bh = _sha(excerpt or "blocked")
                    if sess.get("status") != "blocked" or sess.get("blocked_hash") != bh:
                        sess.update(status="blocked", blocked_hash=bh, updated_at=now, idle_since=0.0)
                        dirty = True
                        msg_md = (
                            f"⏸️ **直连 Agent `{sid}`（{sess['workspace']}）等待你确认**\n"
                            + (f"```\n{excerpt}\n```\n" if excerpt else "")
                            + "直接回复本条消息即可把你的选择或说明发给它。"
                        )
                        self._push_to_user(sess, msg_md, f"dir-blk-{sid}-{bh[:8]}")
                        pushed += 1
                    continue

            if ast == "error":
                vis = ""
                with suppress(Exception):
                    vis = self.hr.read_screen(pane, lines=30, visible_only=True, **kw)
                excerpt = _clean_screen_excerpt(vis, max_lines=20, max_chars=1000)
                eh = _sha(excerpt or "error")
                if sess.get("status") != "error" or sess.get("error_hash") != eh:
                    sess.update(status="error", error_hash=eh, updated_at=now, idle_since=0.0)
                    dirty = True
                    msg_md = (
                        f"⚠️ **直连 Agent `{sid}`（{sess['workspace']}）报错停住**\n"
                        + (f"```\n{excerpt}\n```\n" if excerpt else "")
                        + "回复本条消息发「继续」或新指令可尝试恢复。"
                    )
                    self._push_to_user(sess, msg_md, f"dir-err-{sid}-{eh[:8]}")
                    pushed += 1
                continue

            if ast in ("idle", "done"):
                if not sess.get("awaiting_reply"):
                    if sess.get("status") != "idle":
                        sess.update(status="idle", updated_at=now)
                        dirty = True
                    ttl_s = self._idle_ttl_seconds()
                    last_active = max(
                        float(sess.get("last_reply_at") or 0.0),
                        float(sess.get("updated_at") or 0.0),
                        float(sess.get("sent_at") or 0.0),
                        float(sess.get("created_at") or 0.0),
                    )
                    if ttl_s > 0 and now - last_active >= ttl_s:
                        vis_chk = ""
                        with suppress(Exception):
                            vis_chk = self.hr.read_screen(pane, lines=40, visible_only=True, **kw)
                        if _AL.detect_agy_background_task(vis_chk):
                            sess.update(status="working", updated_at=now)
                            dirty = True
                            continue
                        self._close_ephemeral_children(pane)
                        with suppress(Exception):
                            self.hr.close_terminal(pane, **kw)
                        sess.update(
                            status="closed",
                            awaiting_reply=False,
                            closed_at=now,
                            updated_at=now,
                            close_reason="idle_timeout",
                        )
                        shutil.rmtree(self.home / "state" / "direct-media" / sid, ignore_errors=True)
                        self._log(f"direct_agent auto-closed idle session {sid} ({sess['workspace']}) after {int(now - last_active)}s")
                        dirty = True
                    continue

                vis = ""
                with suppress(Exception):
                    vis = self.hr.read_screen(pane, lines=60, visible_only=True, **kw)

                # agy 后台命令仍在执行时继续等待
                if _AL.detect_agy_background_task(vis):
                    if not sess.get("seen_working") or sess.get("status") != "working":
                        sess.update(status="working", seen_working=True, updated_at=now, idle_since=0.0)
                        dirty = True
                    continue

                # 账号风控验证中断提醒
                if _is_verification_required(vis):
                    excerpt = _clean_screen_excerpt(vis, max_lines=16, max_chars=900)
                    eh = _sha("verify:" + excerpt)
                    if sess.get("error_hash") != eh:
                        sess.update(status="error", error_hash=eh, updated_at=now)
                        dirty = True
                        self._push_to_user(
                            sess,
                            f"⚠️ **直连 Agent `{sid}`（{sess['workspace']}）触发验证中断**\n"
                            f"```\n{excerpt}\n```\n完成验证后回复本条发「继续」即可接着执行。",
                            f"dir-ver-{sid}-{eh[:8]}",
                        )
                        pushed += 1
                    continue

                screen = vis
                with suppress(Exception):
                    full_scr = self.hr.read_screen(pane, lines=200, visible_only=False, **kw)
                    if full_scr:
                        screen = full_scr

                reply, _ = self._extract_reply(sess, info, screen)
                rhash = _sha(reply) if reply else ""
                if reply and rhash != sess.get("last_reply_hash"):
                    saved = self._save_full_reply(sid, reply, now)
                    body = _format_reply_for_feishu(reply, saved_path=saved)
                    sess.update(
                        status="idle",
                        awaiting_reply=False,
                        seen_working=False,
                        last_reply_hash=rhash,
                        last_reply_at=now,
                        updated_at=now,
                        blocked_hash="",
                        error_hash="",
                        idle_since=0.0,
                    )
                    dirty = True
                    md = (
                        f"✅ **直连 Agent `{sid}`（{sess['workspace']} · {sess['preset']}）回复**\n\n"
                        f"{body}\n\n"
                        f"_（回复本条可继续对话；发 `/agent 关闭 {sid}` 结束会话）_"
                    )
                    self._push_to_user(sess, md, f"dir-rep-{sid}-{rhash[:8]}")
                    pushed += 1
                    continue

                # 已观测到实际干活（seen_working 或 turn 增长），但暂未解析到会话文件：宽限一轮再退回读屏
                if sess.get("seen_working") or turn_advanced:
                    idle_since = float(sess.get("idle_since") or 0.0)
                    if idle_since <= 0.0:
                        sess["idle_since"] = now
                        dirty = True
                        continue
                    if now - idle_since >= IDLE_FALLBACK_GRACE_S:
                        excerpt = _clean_screen_excerpt(screen, max_lines=45, max_chars=2200)
                        eh = _sha("screen:" + excerpt)
                        sess.update(
                            status="idle",
                            awaiting_reply=False,
                            seen_working=False,
                            last_reply_hash=eh,
                            last_reply_at=now,
                            updated_at=now,
                            idle_since=0.0,
                        )
                        dirty = True
                        md = (
                            f"✅ **直连 Agent `{sid}`（{sess['workspace']} · {sess['preset']}）已完成**\n"
                            f"（未能从会话文件提取原文，以下为终端最近输出）\n"
                            f"```\n{excerpt}\n```\n"
                            f"_（回复本条可继续对话；发 `/agent 关闭 {sid}` 结束会话）_"
                        )
                        self._push_to_user(sess, md, f"dir-scr-{sid}-{eh[:8]}")
                        pushed += 1
                    continue

                # 尚未进入 working：检查 agy 未提交草稿或长时间无响应
                elapsed = now - float(sess.get("sent_at") or now)
                if elapsed >= DRAFT_NUDGE_AFTER_S and not float(sess.get("draft_nudged_at") or 0.0):
                    if _HR.has_agy_unsubmitted_draft(vis):
                        with suppress(Exception):
                            self.hr.hc_json("keys", "--json", pane, "enter", timeout=15, **kw)
                        sess["draft_nudged_at"] = now
                        dirty = True
                        continue
                if elapsed >= NO_RESPONSE_WARN_S and sess.get("error_hash") != "no-response":
                    sess["error_hash"] = "no-response"
                    sess["updated_at"] = now
                    dirty = True
                    self._push_to_user(
                        sess,
                        f"⚠️ **直连 Agent `{sid}`（{sess['workspace']}）已等待超过 {int(elapsed)} 秒仍无动静**\n"
                        f"可发 `/agent 查看 {sid}` 看终端屏幕，或回复本条重新发送指令。",
                        f"dir-stall-{sid}-{int(sess.get('sent_at') or 0)}",
                    )
                    pushed += 1

        if dirty:
            self._prune_closed_history()
            self.bridge.persist()
        return pushed

    def format_overview_text(self) -> str:
        active = self.active_sessions()
        presets = self.list_presets()
        ws = self.list_workspaces()
        lines: list[str] = []
        if active:
            lines.append("**存活直连会话**")
            for s in active:
                st = _STATUS_ZH.get(s.get("status", "unknown"), s.get("status", "unknown"))
                wt = "（等待回复）" if s.get("awaiting_reply") else ""
                lines.append(f"- `{s['id']}` **{s['workspace']}** · `{s['preset']}`（{s['tool']}/{s['model'] or '默认'}）· {st}{wt}")
        else:
            lines.append("当前没有存活的直连 Agent 会话。")
        if presets:
            p_str = "、".join(f"`{p['name']}`({p['tool']}/{p['model'] or '默认'})" for p in presets[:8])
            lines.append(f"\n**可用预设**：{p_str}")
        if ws:
            w_str = "、".join(f"`{w['name']}`" for w in ws[:15])
            extra = f" 等共 {len(ws)} 个" if len(ws) > 15 else ""
            lines.append(f"**已识别工作区**：{w_str}{extra}")
        lines.append(
            "\n用法：`/agent <任意消息>`（默认通用目录直接开聊）、`/agent <工作区> <消息>`、`/agent @<预设> [工作区] <消息>`、"
            "`/agent <会话ID> <追问>`、`/agent 查看 <会话ID>`、`/agent 清空 <会话ID>`、`/agent 关闭 <会话ID|全部>`；"
            "也可在私聊直接用自然语言指挥，或引用直连消息回复 `/clear` 清空上下文。"
        )
        return "\n".join(lines)

    def format_launch_receipt(self, res: Mapping[str, Any]) -> str:
        sid, ws = res["session_id"], res["workspace"]
        preset, tool, model = res["preset"], res["tool"], res.get("model") or "默认"
        att_txt = f"（已附带 {res['attachments']} 个本机文件）" if res.get("attachments") else ""
        if res.get("action") == "sent" and not res.get("reused"):
            return f"📨 已发送给直连会话 `{sid}`（**{ws}** · `{preset}`）{att_txt}，完成后自动回传结果。"
        verb = "已复用" if res.get("reused") else "已拉起"
        return (
            f"🚀 {verb}直连 Agent `{sid}`（**{ws}** · `{preset}` · `{tool}/{model}`）{att_txt}，"
            f"已发出指令，完成后自动回传结果。\n"
            f"_（回复本条可随时追问；`/agent 查看 {sid}` 看终端，`/agent 关闭 {sid}` 结束会话）_"
        )

    def handle_command(self, msg: Mapping[str, Any], text: str, *, private: bool, replied_sid: str | None = None) -> bool:
        parsed = parse_direct_command(text)
        if parsed is None:
            return False
        b = self.bridge
        mid = str(msg["message_id"])
        in_th = bool(msg.get("thread_id"))
        if not private:
            b._r(mid, "直连本机 Agent 仅支持在私聊秘书窗口使用。", "direct-private", in_th)
            return True

        act = parsed["action"]
        if act == "list":
            rep = self.format_overview_text()
            b._r(mid, rep, "direct-list", in_th)
            return True
        if act == "usage":
            b._r(mid, parsed["detail"], "direct-usage", in_th)
            return True
        if act == "close":
            b.ensure_not_recalled(mid)
            tgt = _s(parsed.get("target"))
            if not tgt and replied_sid:
                tgt = replied_sid
            if tgt.lower() in _ALL_WORDS:
                res = self.close_session(session_id="all")
            elif _SESSION_ID_RE.match(tgt):
                res = self.close_session(session_id=tgt)
            else:
                res = self.close_session(workspace=tgt) if tgt else self.close_session()
            rep = res.get("detail") or "已处理。"
            b._r(mid, rep, "direct-close", in_th)
            b._log_direct_turn(msg, rep, actions=("关闭直连会话",))
            return True
        if act == "clear":
            b.ensure_not_recalled(mid)
            tgt = _s(parsed.get("target")) or (replied_sid or "")
            if tgt and _SESSION_ID_RE.match(tgt):
                res = self.clear_session(session_id=tgt)
            else:
                res = self.clear_session(workspace=tgt) if tgt else self.clear_session()
            rep = res.get("detail") or "已清空上下文。"
            rid = b._r(mid, rep, "direct-clear", in_th)
            if rid and res.get("ok") and res.get("session_id"):
                self.remember_message(rid, res["session_id"])
            if res.get("ok"):
                b._log_direct_turn(
                    msg, rep, refs=(f"direct:{res['session_id']}:{res['workspace']}",),
                    actions=(f"清空直连上下文({res['session_id']})",),
                )
            return True
        if act == "inspect":
            tgt = _s(parsed.get("target")) or (replied_sid or "")
            if tgt and _SESSION_ID_RE.match(tgt):
                res = self.inspect_session(session_id=tgt)
            else:
                res = self.inspect_session(workspace=tgt) if tgt else self.inspect_session()
            if not res.get("ok"):
                b._r(mid, res.get("detail") or "查询失败。", "direct-inspect", in_th)
                return True
            if res.get("status") == "closed":
                b._r(mid, res["detail"], "direct-inspect", in_th)
                return True
            scr = res.get("screen_excerpt") or "（屏幕暂无输出）"
            rep = (
                f"🖥️ **直连会话 `{res['session_id']}`**（{res['workspace']} · `{res['preset']}` · {res['status_zh']}）\n"
                f"```\n{scr}\n```"
            )
            rid = b._r(mid, rep, "direct-inspect", in_th)
            if rid:
                self.remember_message(rid, res["session_id"])
            return True

        b.ensure_not_recalled(mid)
        extra_atts = b.take_pending_images(msg.get("chat_id", ""))
        ch = str(msg.get("chat_id") or "")
        if act == "send":
            res = self.send_to_session(
                parsed["session_id"], parsed["instruction"], msg=msg, extra_attachments=extra_atts, chat_id=ch,
            )
        else:
            ws_list = self.list_workspaces()
            hit_ws, ws_err = resolve_workspace(parsed["workspace"], ws_list)
            has_att = bool(extra_atts) or bool(
                callable(getattr(b, "find_attachments", None)) and b.find_attachments(msg.get("content") or "")
            )
            if hit_ws is not None:
                inst = _s(parsed.get("instruction"))
                if not inst and not has_att:
                    b._r(mid, f"请补充要发给 `{hit_ws['name']}` 的内容，例如：`/agent {hit_ws['name']} 你好`。", "direct-usage", in_th)
                    return True
                res = self.start_or_send(
                    workspace=hit_ws["name"],
                    instruction=inst or "（见附件）",
                    agent_name=parsed.get("preset", ""),
                    new_session=bool(parsed.get("new_session")),
                    chat_id=ch,
                    msg=msg,
                    extra_attachments=extra_atts,
                )
            elif ws_err and ws_err.get("error") == "ambiguous_workspace" and _s(parsed.get("instruction")):
                b._r(mid, ws_err.get("detail") or "工作区名称存在歧义，请写全名称。", "direct-ambiguous", in_th)
                return True
            else:
                # 首词不是工作区名（如 `/agent 你好` 或 `/agent 帮我查下最近日志`）：整段作为发给直连 Agent 的内容
                raw_msg = _s(parsed.get("raw")) or _s(parsed.get("workspace"))
                if replied_sid and not parsed.get("new_session") and not parsed.get("preset"):
                    res = self.send_to_session(
                        replied_sid, raw_msg, msg=msg, extra_attachments=extra_atts, chat_id=ch,
                    )
                else:
                    res = self.start_or_send(
                        workspace="",
                        instruction=raw_msg,
                        agent_name=parsed.get("preset", ""),
                        new_session=bool(parsed.get("new_session")),
                        chat_id=ch,
                        msg=msg,
                        extra_attachments=extra_atts,
                    )
        if not res.get("ok"):
            b._r(mid, res.get("detail") or "启动直连 Agent 失败。", "direct-fail", in_th)
            return True
        rep = self.format_launch_receipt(res)
        rid = b._r(mid, rep, "direct-run", in_th)
        if rid:
            self.remember_message(rid, res["session_id"])
        b._log_direct_turn(
            msg, rep, refs=(f"direct:{res['session_id']}:{res['workspace']}",),
            actions=(f"直连 {res['workspace']}({res['session_id']})",),
        )
        return True

    def handle_reply_to_session(self, sid: str, msg: Mapping[str, Any], text: str) -> bool:
        """处理私聊中直接引用回复直连 Agent 消息的续聊。"""
        b = self.bridge
        mid = str(msg["message_id"])
        in_th = bool(msg.get("thread_id"))
        b.ensure_not_recalled(mid)
        extra_atts = b.take_pending_images(msg.get("chat_id", ""))
        clean = b.strip_images(text)
        if clean.strip().lower() in _REPLY_CLEAR_CMDS and not extra_atts and not (
            callable(getattr(b, "find_attachments", None)) and b.find_attachments(msg.get("content") or "")
        ):
            res = self.clear_session(session_id=sid)
            rep = res.get("detail") or "已清空上下文。"
            rid = b._r(mid, rep, "direct-clear", in_th)
            if rid and res.get("ok"):
                self.remember_message(rid, sid)
            if res.get("ok"):
                b._log_direct_turn(
                    msg, rep, refs=(f"direct:{sid}:{res['workspace']}",),
                    actions=(f"清空直连上下文({sid})",),
                )
            return True
        res = self.send_to_session(
            sid, clean or "（见附件）", msg=msg, extra_attachments=extra_atts, chat_id=str(msg.get("chat_id") or ""),
        )
        if not res.get("ok"):
            b._r(mid, res.get("detail") or "直连会话不可用。", "direct-reply-fail", in_th)
            return True
        rep = self.format_launch_receipt(res)
        rid = b._r(mid, rep, "direct-reply", in_th)
        if rid:
            self.remember_message(rid, sid)
        b._log_direct_turn(
            msg, rep, refs=(f"direct:{sid}:{res['workspace']}",),
            actions=(f"续发直连 {res['workspace']}({sid})",),
        )
        return True
