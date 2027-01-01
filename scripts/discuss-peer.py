#!/usr/bin/env python3
"""临时只读讨论对手（ephemeral peer）编排脚本：拉起、多轮追问收稿与安全清理，不写交付台账。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Mapping, Sequence

if (_SD := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _SD)

import active_locks as AL
import herdr_runtime as HR
import role_config as RC
from hwf_core.io import atomic_write_json, atomic_write_text, load_script, read_json_dict, state_dir
from hwf_core.proc import git_main_repo

START_TIMEOUT_S = 90.0
INLINE_PROMPT_LIMIT = 2200
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_MODS = {
    "_WAIT": ("member-wait.py", "hwf_member_wait_for_discuss"),
    "_SETTLE": ("member-settle.py", "hwf_member_settle_for_discuss"),
}
READONLY_GUARD_HEADER = (
    "【临时只读讨论角色】你正在参与一次只读建议/方案讨论，请严格遵守：\n"
    "1. 全程只读：严禁修改任何本地代码、配置、Git 分支、记忆库或执行 GitLab 写操作；\n"
    "2. 独立先判与反迎合核验：先基于原始材料与源码（精确到 file:line，按需联网核查最新一手资料）独立给出判断，不要顺着附和，直接指出盲区、反例、隐含假设与权衡取舍，并说明最低成本反证检查与什么新事实会推翻你的结论。"
)


class DiscussPeerError(RuntimeError):
    """临时讨论角色配置、启动或清理失败。"""


def _mod(name: str):
    if name not in globals():
        filename, mod_name = _MODS[name]
        globals()[name] = load_script(filename, module_name=mod_name)
    return globals()[name]


def _s(val: Any) -> str:
    return "" if val is None else str(val).strip()


def _main_repo(cwd: str) -> Path | None:
    with suppress(OSError, RuntimeError):
        return git_main_repo(cwd)
    return None


def _discuss_dir(peer_name: str, *, hwf_home: Path | None = None) -> Path:
    base = (hwf_home / "state") if hwf_home is not None else state_dir()
    return base / "discuss" / peer_name


def _meta_path(peer_name: str, *, hwf_home: Path | None = None) -> Path:
    return _discuss_dir(peer_name, hwf_home=hwf_home) / "meta.json"


def _save_peer_meta(peer_name: str, updates: Mapping[str, Any], *, hwf_home: Path | None = None) -> dict[str, Any]:
    path = _meta_path(peer_name, hwf_home=hwf_home)
    cur = read_json_dict(path, strict=False)
    cur.update({k: v for k, v in updates.items() if v is not None})
    atomic_write_json(path, cur, compact=False)
    return cur


def _load_peer_meta(peer_name: str, *, hwf_home: Path | None = None) -> dict[str, Any]:
    return read_json_dict(_meta_path(peer_name, hwf_home=hwf_home), strict=False)


def _resolve_max_rounds(
    role: str = "discuss",
    *,
    override: int | None = None,
    meta: Mapping[str, Any] | None = None,
    hwf_home: Path | None = None,
) -> int:
    """解析临时对手生效的阶段汇报轮次上限（优先 CLI 覆写，其次会话已存值，否则热读 roles 配置默认 5）。"""
    if override is not None:
        if isinstance(override, bool) or not isinstance(override, int) or override < 1:
            raise DiscussPeerError("max_rounds 必须是 >= 1 的整数")
        return int(override)
    if isinstance(meta, Mapping) and meta.get("max_rounds") is not None:
        raw = meta.get("max_rounds")
        if not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1:
            return int(raw)
    try:
        return RC.resolve_discuss_max_rounds(role=role, hwf_home=hwf_home)
    except RC.RoleConfigError as exc:
        raise DiscussPeerError(str(exc)) from exc


def _next_round_index(peer_dir: Path) -> int:
    highest = 0
    if peer_dir.is_dir():
        for entry in peer_dir.iterdir():
            if m := re.match(r"^r(\d+)-(?:brief|prompt|reply)\.md$", entry.name):
                highest = max(highest, int(m.group(1)))
    return highest + 1


def _slugify(raw: str, fallback: str = "peer") -> str:
    cleaned = _SLUG_RE.sub("-", _s(raw).lower()).strip("-")
    return cleaned[:14] or fallback


def generate_peer_name(role: str = "discuss", topic: str = "") -> str:
    """生成符合 Herdr 登记名规范且不会与交付/直连角色冲突的唯一临时窗格名。"""
    role_slug = _slugify(role, "discuss")[:10]
    topic_slug = _slugify(topic, "")[:8]
    mid = f"{role_slug}-{topic_slug}" if topic_slug else role_slug
    suffix = secrets.token_hex(2)
    name = f"peer-{mid}-{suffix}"[:32].rstrip("-_")
    if not NAME_RE.fullmatch(name):
        name = f"peer-{suffix}"
    return name


def resolve_peer_profile(
    role: str = "discuss",
    *,
    cwd: str,
    hwf_home: Path | None = None,
    tool_override: str = "",
    model_override: str = "",
    thinking_override: str = "",
) -> dict[str, Any]:
    """从 roles.yaml + roles.local.yaml 热读角色配置，并叠加可选命令行覆写。"""
    home = hwf_home if hwf_home is not None else RC.HWF_HOME
    base_spec = RC.resolve_team_role(role, hwf_home=home)
    if base_spec is None and not (_s(tool_override) and _s(model_override)):
        raise DiscussPeerError(
            f"未在 roles.yaml / roles.local.yaml 的 team 段找到角色 {role!r}（可传 --role 指定已有角色，或同时传 --tool 与 --model）"
        )
    spec: dict[str, Any] = dict(base_spec or {})
    old_tool = _s(spec.get("tool")).lower()
    new_tool = _s(tool_override).lower()
    if new_tool and new_tool != old_tool:
        # 切换工具时丢弃旧工具专属参数，避免串入不兼容字段
        spec = {
            "tool": new_tool,
            "model": _s(model_override) or _s(spec.get("model")),
            **({"thinking": _s(thinking_override)} if _s(thinking_override) else {}),
            "yolo": True,
        }
    else:
        if new_tool:
            spec["tool"] = new_tool
        if _s(model_override):
            spec["model"] = _s(model_override)
        if _s(thinking_override):
            spec["thinking"] = _s(thinking_override)
            spec.pop("reasoning_effort", None)

    if not _s(spec.get("tool")):
        raise DiscussPeerError(f"角色 {role!r} 缺少 tool 配置")
    if not _s(spec.get("model")) and not _s(spec.get("settings_file")):
        raise DiscussPeerError(f"角色 {role!r} 缺少 model 配置")

    try:
        comp = RC.compile_team_profile(
            f"discuss-{role}", spec, hwf_home=home, write_settings=True, settings_subdir="state",
        )
    except RC.RoleConfigError as exc:
        raise DiscussPeerError(str(exc)) from exc

    repo = _main_repo(cwd)
    args = RC.prepare_agy_trusted_args(str(comp["kind"]), list(comp["args"]), cwd, repo or Path(cwd))
    return {
        "role": role,
        "kind": str(comp["kind"]),
        "model": _s(spec.get("model")),
        "thinking": _s(spec.get("thinking") or spec.get("reasoning_effort")),
        "args": args,
        "repo": str(repo) if repo else "",
    }


def is_ephemeral_peer(term: Mapping[str, Any]) -> bool:
    labels = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
    return str(labels.get("hwf.ephemeral") or "") == "1"


def owned_by_parent(term: Mapping[str, Any], parent_tid: str) -> bool:
    if not parent_tid:
        return False
    labels = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
    return _s(term.get("parent")) == parent_tid or _s(labels.get("hwf.parent")) == parent_tid


def _prepare_dispatch_text(
    *,
    peer_name: str,
    round_idx: int,
    first_round: bool,
    prompt_text: str = "",
    file_path: str = "",
    perspective: str = "",
    hwf_home: Path | None = None,
) -> tuple[str, str]:
    """生成投递给临时对手的短消息（超长内容自动落盘传路径，防止粘贴截断）。"""
    resolved_file = ""
    if _s(file_path):
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise DiscussPeerError(f"找不到任务书/追问文件：{p}")
        resolved_file = str(p)
        body = (
            f"请阅读以下绝对路径文件中的完整议题与核查要求，并直接输出你的结构化中文回复：\n"
            f"- 文件路径：{resolved_file}"
        )
    else:
        raw = (prompt_text or "").strip()
        if not raw:
            raise DiscussPeerError("请提供 --brief / --brief-file（或 --prompt / --file）")
        if len(raw) > INLINE_PROMPT_LIMIT:
            tag = "brief" if first_round else "prompt"
            saved = _discuss_dir(peer_name, hwf_home=hwf_home) / f"r{round_idx}-{tag}.md"
            atomic_write_text(saved, raw + "\n")
            resolved_file = str(saved)
            body = (
                f"内容较长已落盘，请阅读以下绝对路径文件并直接输出你的结构化中文回复：\n"
                f"- 文件路径：{resolved_file}"
            )
        else:
            body = raw

    if first_round:
        role_note = f"\n3. 本次专属视角：{_s(perspective)}" if _s(perspective) else ""
        return f"{READONLY_GUARD_HEADER}{role_note}\n\n{body}", resolved_file
    return body, resolved_file


def _parent_context(hr_mod=HR) -> tuple[str, dict[str, Any]]:
    parent_tid = _s(hr_mod.current_terminal_id())
    if not parent_tid:
        return "", {}
    with suppress(Exception):
        info = hr_mod.get_terminal(parent_tid, timeout=15)
        if isinstance(info, Mapping):
            return parent_tid, dict(info)
    return parent_tid, {}


def _wait_and_collect(
    target: str,
    *,
    sent_at: float,
    out_path: Path,
    hr_mod=HR,
    wait_mod=None,
    settle_mod=None,
) -> dict[str, Any]:
    wm = wait_mod or _mod("_WAIT")
    sm = settle_mod or _mod("_SETTLE")
    is_main = threading.current_thread() is threading.main_thread()
    with AL.ActiveWorkGuard(kind="discuss-wait", target=target, task=target, install_signal_handlers=is_main):
        wait_code, wait_msg = wm.wait(target, {"idle", "done", "blocked"}, None, None)

    result: dict[str, Any] = {
        "wait_exit_code": int(wait_code),
        "wait_message": str(wait_msg),
        "reply_path": "",
        "reply_source": "",
        "reply_chars": 0,
    }
    if wait_code != 0:
        return result

    info = hr_mod.get_terminal(target, timeout=15)
    screen = ""
    with suppress(Exception):
        screen = hr_mod.read_screen(target, lines=200, visible_only=False, timeout=30)
    reply, source = sm.read_reply(info, screen, min_reply_ts=sent_at)
    if reply is None:
        # 兜底尝试放宽时间戳（某些 CLI 首轮时间戳晚于/早于发送时钟几百毫秒）
        reply, source = sm.read_reply(info, screen, min_reply_ts=max(0.0, sent_at - 5.0))
    if reply is None:
        reply = screen.strip()
        source = "screen"
    text = (reply or "").strip()
    atomic_write_text(out_path, (text + "\n") if text else "")
    result.update(
        reply_path=str(out_path),
        reply_source=str(source or ""),
        reply_chars=len(text),
    )
    return result


def start_peer(
    *,
    cwd: str,
    role: str = "discuss",
    topic: str = "",
    perspective: str = "",
    name: str = "",
    tool_override: str = "",
    model_override: str = "",
    thinking_override: str = "",
    max_rounds: int | None = None,
    brief: str = "",
    brief_file: str = "",
    wait: bool = False,
    out_path: str = "",
    hwf_home: Path | None = None,
    hr_mod=HR,
    wait_mod=None,
    settle_mod=None,
) -> dict[str, Any]:
    """拉起一个临时只读讨论对手，可选指定专属视角、阶段汇报轮次上限、投递首轮 Brief 并同步等待收稿。"""
    work_dir = str(Path(cwd or os.getcwd()).expanduser().resolve())
    if not Path(work_dir).is_dir():
        raise DiscussPeerError(f"工作目录不存在：{work_dir}")
    eff_max_rounds = _resolve_max_rounds(role, override=max_rounds, hwf_home=hwf_home)

    prof = resolve_peer_profile(
        role,
        cwd=work_dir,
        hwf_home=hwf_home,
        tool_override=tool_override,
        model_override=model_override,
        thinking_override=thinking_override,
    )
    peer_name = _s(name) or generate_peer_name(role, topic)
    if not NAME_RE.fullmatch(peer_name):
        raise DiscussPeerError(f"临时对手名不合法（须为小写字母开头、≤32位字母数字横线）：{peer_name}")

    parent_tid, parent_info = _parent_context(hr_mod)
    parent_name = _s(parent_info.get("name"))
    parent_labels = parent_info.get("labels") if isinstance(parent_info.get("labels"), Mapping) else {}
    tag_desc = " / ".join(x for x in (_s(topic), _s(perspective)) if x)
    title = f"{peer_name} · {tag_desc}" if tag_desc else f"{peer_name} ({prof['kind']}/{prof['model'] or 'default'})"
    labels = {
        "hwf.ephemeral": "1",
        "hwf.purpose": "discuss",
        "hwf.role": role,
        "hwf.kind": prof["kind"],
        "hwf.title": title[:80],
        **({"hwf.perspective": _s(perspective)[:60]} if _s(perspective) else {}),
        **({"hwf.parent": parent_tid} if parent_tid else {}),
        **({"hwf.parent_name": parent_name} if parent_name else {}),
        **({"hwf.repo": prof["repo"]} if prof["repo"] else {}),
    }

    created = hr_mod.start_terminal(
        argv=[prof["kind"], *prof["args"]],
        cwd=work_dir,
        name=peer_name,
        parent=parent_tid or None,
        no_parent=not bool(parent_tid),
        keep=False,
        no_notify=True,
        outlive_parent=True,
        labels=labels,
        terminal_env=hr_mod.team_terminal_env(),
    )
    tid = _s(created.get("address") or created.get("pane_id"))
    if not tid:
        raise DiscussPeerError(f"启动临时对手 {peer_name} 失败：未返回终端 ID")

    if parent_tid:
        with suppress(Exception):
            hr_mod.sync_pane_title(
                tid,
                peer_name,
                parent_terminal_id=parent_tid,
                tab_id=_s(parent_info.get("tab_id") or parent_labels.get("herdr.tab")),
                space_id=_s(parent_info.get("space_id") or parent_labels.get("herdr.space")),
                tab_label=_s(parent_labels.get("hwf.tab_label")),
            )

    try:
        hr_mod.wait_until_ready(
            tid,
            timeout_s=START_TIMEOUT_S,
            kind=prof["kind"],
            ready_settle_s=6.0 if prof["kind"] == "agy" else 0.0,
        )
    except Exception:
        with suppress(Exception):
            hr_mod.close_terminal(tid, remove=True)
        raise

    out: dict[str, Any] = {
        "ok": True,
        "name": peer_name,
        "pane_id": tid,
        "parent_id": parent_tid,
        "cwd": work_dir,
        "role": role,
        "perspective": _s(perspective),
        "tool": prof["kind"],
        "model": prof["model"],
        "thinking": prof["thinking"],
        "round": 0,
        "max_rounds": eff_max_rounds,
        "checkpoint_reached": False,
        "brief_file": "",
        "sent": False,
    }
    _save_peer_meta(
        peer_name,
        {
            "name": peer_name,
            "pane_id": tid,
            "role": role,
            "perspective": _s(perspective),
            "tool": prof["kind"],
            "model": prof["model"],
            "round": 0,
            "max_rounds": eff_max_rounds,
            "sent_at": 0.0,
        },
        hwf_home=hwf_home,
    )

    if _s(brief) or _s(brief_file):
        peer_dir = _discuss_dir(peer_name, hwf_home=hwf_home)
        dispatch_text, saved_brief = _prepare_dispatch_text(
            peer_name=peer_name,
            round_idx=1,
            first_round=True,
            prompt_text=brief,
            file_path=brief_file,
            perspective=perspective,
            hwf_home=hwf_home,
        )
        sent_at = time.time()
        hr_mod.send_text(tid, dispatch_text, timeout=60)
        _save_peer_meta(
            peer_name,
            {"round": 1, "max_rounds": eff_max_rounds, "sent_at": sent_at, "last_out": _s(out_path)},
            hwf_home=hwf_home,
        )
        out["sent"] = True
        out["round"] = 1
        out["checkpoint_reached"] = 1 >= eff_max_rounds
        out["brief_file"] = saved_brief
        if wait:
            reply_dest = Path(out_path).expanduser().resolve() if _s(out_path) else (peer_dir / "r1-reply.md")
            collected = _wait_and_collect(
                peer_name,
                sent_at=sent_at,
                out_path=reply_dest,
                hr_mod=hr_mod,
                wait_mod=wait_mod,
                settle_mod=settle_mod,
            )
            out.update(collected)
            if collected["wait_exit_code"] != 0:
                out["ok"] = False

    return out


def ask_peer(
    target: str,
    *,
    prompt: str = "",
    file_path: str = "",
    out_path: str = "",
    max_rounds: int | None = None,
    wait: bool = True,
    hwf_home: Path | None = None,
    hr_mod=HR,
    wait_mod=None,
    settle_mod=None,
) -> dict[str, Any]:
    """向已拉起的临时讨论对手发追问，默认等待回复并落盘。"""
    info = hr_mod.get_terminal(target, timeout=15)
    if not is_ephemeral_peer(info):
        raise DiscussPeerError(f"目标终端 {target!r} 不是临时讨论对手（缺少 hwf.ephemeral=1），拒绝操作")
    peer_name = _s(info.get("name")) or target
    pane_id = _s(info.get("pane_id") or info.get("address")) or target
    peer_dir = _discuss_dir(peer_name, hwf_home=hwf_home)
    meta = _load_peer_meta(peer_name, hwf_home=hwf_home)
    labels = info.get("labels") if isinstance(info.get("labels"), Mapping) else {}
    peer_role = _s(meta.get("role") or labels.get("hwf.role")) or "discuss"
    eff_max_rounds = _resolve_max_rounds(peer_role, override=max_rounds, meta=meta, hwf_home=hwf_home)
    round_idx = max(_next_round_index(peer_dir), int(meta.get("round") or 0) + 1)

    dispatch_text, saved_prompt = _prepare_dispatch_text(
        peer_name=peer_name,
        round_idx=round_idx,
        first_round=False,
        prompt_text=prompt,
        file_path=file_path,
        hwf_home=hwf_home,
    )
    sent_at = time.time()
    hr_mod.send_text(pane_id, dispatch_text, timeout=60)
    _save_peer_meta(
        peer_name,
        {"round": round_idx, "max_rounds": eff_max_rounds, "sent_at": sent_at, "last_out": _s(out_path)},
        hwf_home=hwf_home,
    )

    out: dict[str, Any] = {
        "ok": True,
        "name": peer_name,
        "pane_id": pane_id,
        "round": round_idx,
        "max_rounds": eff_max_rounds,
        "checkpoint_reached": round_idx >= eff_max_rounds,
        "prompt_file": saved_prompt,
        "sent": True,
    }
    if wait:
        reply_dest = (
            Path(out_path).expanduser().resolve()
            if _s(out_path)
            else (peer_dir / f"r{round_idx}-reply.md")
        )
        collected = _wait_and_collect(
            peer_name,
            sent_at=sent_at,
            out_path=reply_dest,
            hr_mod=hr_mod,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        out.update(collected)
        if collected["wait_exit_code"] != 0:
            out["ok"] = False
    return out


def collect_peers(
    targets: Sequence[str] = (),
    *,
    all_mine: bool = False,
    out_dir: str = "",
    hwf_home: Path | None = None,
    hr_mod=HR,
    wait_mod=None,
    settle_mod=None,
) -> dict[str, Any]:
    """并行等待 1 个或多个已投递任务的临时讨论对手完成，并将各自回复落盘返回。"""
    resolved: list[tuple[str, str, dict[str, Any]]] = []
    if all_mine:
        parent_tid = _s(hr_mod.current_terminal_id())
        if not parent_tid:
            raise DiscussPeerError("当前不在 Herdr 终端内（缺少 HC_TERMINAL_ID），请显式传入临时对手名称")
        for item in list_peers(include_all=False, hr_mod=hr_mod):
            resolved.append((item["name"] or item["pane_id"], item["pane_id"], item))
    else:
        if not targets:
            raise DiscussPeerError("请指定要收稿的临时对手名称/ID，或使用 --all-mine")
        for tgt in dict.fromkeys(_s(t) for t in targets if _s(t)):
            info = hr_mod.get_terminal(tgt, timeout=15)
            if not is_ephemeral_peer(info):
                raise DiscussPeerError(f"目标终端 {tgt!r} 不是临时讨论对手（缺少 hwf.ephemeral=1），拒绝操作")
            lbls = info.get("labels") if isinstance(info.get("labels"), Mapping) else {}
            nm = _s(info.get("name")) or tgt
            pid = _s(info.get("pane_id") or info.get("address")) or tgt
            resolved.append((nm, pid, {"role": _s(lbls.get("hwf.role")), "perspective": _s(lbls.get("hwf.perspective"))}))

    if not resolved:
        return {"ok": True, "checkpoint_reached": False, "results": []}

    custom_dir = Path(out_dir).expanduser().resolve() if _s(out_dir) else None

    def _collect_one(entry: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
        peer_name, pane_id, extra = entry
        meta = _load_peer_meta(peer_name, hwf_home=hwf_home)
        peer_dir = _discuss_dir(peer_name, hwf_home=hwf_home)
        peer_role = _s(meta.get("role") or extra.get("role")) or "discuss"
        round_idx = max(int(meta.get("round") or 0), 1)
        eff_max_rounds = _resolve_max_rounds(peer_role, meta=meta, hwf_home=hwf_home)
        sent_at = float(meta.get("sent_at") or 0.0)
        if custom_dir is not None:
            reply_dest = custom_dir / f"{peer_name}-r{round_idx}-reply.md"
        elif _s(meta.get("last_out")):
            reply_dest = Path(_s(meta.get("last_out"))).expanduser().resolve()
        else:
            reply_dest = peer_dir / f"r{round_idx}-reply.md"
        collected = _wait_and_collect(
            peer_name,
            sent_at=sent_at,
            out_path=reply_dest,
            hr_mod=hr_mod,
            wait_mod=wait_mod,
            settle_mod=settle_mod,
        )
        return {
            "ok": collected["wait_exit_code"] == 0,
            "name": peer_name,
            "pane_id": pane_id,
            "round": round_idx,
            "max_rounds": eff_max_rounds,
            "checkpoint_reached": round_idx >= eff_max_rounds,
            "role": _s(meta.get("role") or extra.get("role")),
            "perspective": _s(meta.get("perspective") or extra.get("perspective")),
            **collected,
        }

    if len(resolved) == 1:
        results = [_collect_one(resolved[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(len(resolved), 6)) as pool:
            results = list(pool.map(_collect_one, resolved))

    return {
        "ok": all(r["ok"] for r in results),
        "checkpoint_reached": any(r.get("checkpoint_reached") for r in results),
        "results": results,
    }


def list_peers(*, include_all: bool = False, hwf_home: Path | None = None, hr_mod=HR) -> list[dict[str, Any]]:
    """列出存活的 hwf.ephemeral=1 临时讨论对手（默认仅列当前父终端名下）。"""
    parent_tid = _s(hr_mod.current_terminal_id())
    terms = hr_mod.list_terminals(all_states=True)
    items: list[dict[str, Any]] = []
    for term in terms or ():
        if not isinstance(term, Mapping) or not is_ephemeral_peer(term):
            continue
        if not include_all and parent_tid and not owned_by_parent(term, parent_tid):
            continue
        labels = term.get("labels") if isinstance(term.get("labels"), Mapping) else {}
        peer_name = _s(term.get("name"))
        meta = _load_peer_meta(peer_name, hwf_home=hwf_home) if peer_name else {}
        items.append({
            "name": peer_name,
            "pane_id": _s(term.get("pane_id") or term.get("address")),
            "role": _s(labels.get("hwf.role")),
            "perspective": _s(labels.get("hwf.perspective")),
            "tool": _s(labels.get("hwf.kind") or term.get("agent")),
            "status": _s(term.get("agent_status") or term.get("state") or "unknown"),
            "round": int(meta.get("round") or 0),
            **({"max_rounds": int(meta["max_rounds"])} if isinstance(meta.get("max_rounds"), int) and not isinstance(meta.get("max_rounds"), bool) else {}),
            "parent": _s(term.get("parent") or labels.get("hwf.parent")),
            "title": _s(labels.get("hwf.title")),
            "cwd": _s(term.get("foreground_cwd") or term.get("cwd")),
        })
    return items


def close_peers(
    targets: Sequence[str] = (),
    *,
    all_mine: bool = False,
    all_peers: bool = False,
    hwf_home: Path | None = None,
    hr_mod=HR,
) -> dict[str, Any]:
    """安全关闭临时讨论对手（仅允许关闭 hwf.ephemeral=1 窗格，绝不误关正常终端）。"""
    wait_state_dir = ((hwf_home / "state") if hwf_home is not None else state_dir()) / "member-wait"
    to_close: list[tuple[str, str]] = []
    errors: list[str] = []

    if all_mine or all_peers:
        parent_tid = _s(hr_mod.current_terminal_id())
        if all_mine and not parent_tid:
            raise DiscussPeerError("当前不在 Herdr 终端内（缺少 HC_TERMINAL_ID），请显式传目标名或改用 --all")
        for item in list_peers(include_all=all_peers, hr_mod=hr_mod):
            if all_mine and parent_tid and item["parent"] != parent_tid:
                continue
            to_close.append((item["name"] or item["pane_id"], item["pane_id"]))
    else:
        if not targets:
            raise DiscussPeerError("请指定要关闭的临时对手名称/ID，或使用 --all-mine / --all")
        for tgt in dict.fromkeys(_s(t) for t in targets if _s(t)):
            try:
                info = hr_mod.get_terminal(tgt, timeout=15)
            except HR.HerdrRuntimeError as exc:
                if HR.is_not_found_error(exc):
                    continue
                errors.append(f"{tgt}: {exc}")
                continue
            if not is_ephemeral_peer(info):
                errors.append(f"{tgt}: 不是临时讨论对手（缺少 hwf.ephemeral=1），已保留")
                continue
            to_close.append((_s(info.get("name")) or tgt, _s(info.get("pane_id") or info.get("address")) or tgt))

    closed: list[str] = []
    for label, pane_id in to_close:
        try:
            hr_mod.close_terminal(pane_id, remove=True)
            closed.append(label)
            safe_pane = re.sub(r"[^A-Za-z0-9_-]", "_", pane_id)
            (wait_state_dir / f"{safe_pane}.json").unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")

    return {"ok": not errors, "closed": closed, "errors": errors}


def _emit(payload: Any, *, as_json: bool, lines: Sequence[str] = ()) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for ln in lines:
            print(ln)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="拉起临时只读讨论对手（可选同步投递 Brief 并等待收稿）")
    p_start.add_argument("--cwd", default=os.getcwd(), help="工作目录（默认当前目录）")
    p_start.add_argument("--role", default="discuss", help="角色名（热读 roles.yaml/roles.local.yaml 的 team.<role>，默认 discuss）")
    p_start.add_argument("--topic", default="", help="议题短标题（用于窗格标题与自动命名）")
    p_start.add_argument("--perspective", default="", help="该对手在多人讨论中的专属视角（如「产品与安全边界」）")
    p_start.add_argument("--name", default="", help="自定义临时窗格名（可选）")
    p_start.add_argument("--tool", default="", help="临时覆盖工具（codex/agy/pi/claude/omp）")
    p_start.add_argument("--model", default="", help="临时覆盖模型")
    p_start.add_argument("--thinking", default="", help="临时覆盖思考强度")
    p_start.add_argument("--max-rounds", type=int, default=None, help="阶段汇报轮次上限（默认热读 roles.yaml/roles.local.yaml，未配置时为 5）")
    p_start.add_argument("--brief", default="", help="首轮任务书文本（超长自动落盘）")
    p_start.add_argument("--brief-file", default="", help="首轮任务书文件路径")
    p_start.add_argument("--wait", action="store_true", help="投递首轮任务书后同步等待完成并落盘回复")
    p_start.add_argument("--out", default="", help="首轮回复落盘路径（可选）")
    p_start.add_argument("--json", action="store_true", help="输出 JSON")

    p_ask = sub.add_parser("ask", help="向临时讨论对手发送追问并收稿")
    p_ask.add_argument("target", help="临时对手窗格名或终端 ID")
    p_ask.add_argument("--prompt", default="", help="追问文本（超长自动落盘）")
    p_ask.add_argument("--file", default="", help="追问文件路径")
    p_ask.add_argument("--out", default="", help="回复落盘路径（可选）")
    p_ask.add_argument("--max-rounds", type=int, default=None, help="临时覆盖本对手阶段汇报轮次上限（>=1）")
    p_ask.add_argument("--no-wait", action="store_true", help="仅发送不等待（便于并行向多个对手发问）")
    p_ask.add_argument("--json", action="store_true", help="输出 JSON")

    p_collect = sub.add_parser("collect", help="并行等待 1 个或多个已投递任务的临时对手完成并统一收稿落盘")
    p_collect.add_argument("targets", nargs="*", help="要收稿的临时对手名称或 ID")
    p_collect.add_argument("--all-mine", action="store_true", help="收稿当前终端拉起的全部临时对手")
    p_collect.add_argument("--out-dir", default="", help="可选统一回复输出目录")
    p_collect.add_argument("--json", action="store_true", help="输出 JSON")

    p_list = sub.add_parser("list", help="列出存活的临时讨论对手")
    p_list.add_argument("--all", action="store_true", dest="include_all", help="列出全机全部临时讨论对手（默认仅当前父终端名下）")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")

    p_close = sub.add_parser("close", help="安全关闭临时讨论对手（仅限 hwf.ephemeral=1）")
    p_close.add_argument("targets", nargs="*", help="要关闭的临时对手名称或 ID")
    p_close.add_argument("--all-mine", action="store_true", help="关闭当前终端拉起的全部临时讨论对手")
    p_close.add_argument("--all", action="store_true", dest="all_peers", help="关闭全机全部临时讨论对手")
    p_close.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "start":
            if args.brief and args.brief_file:
                raise DiscussPeerError("--brief 与 --brief-file 不能同时指定")
            if args.wait and not (args.brief or args.brief_file):
                raise DiscussPeerError("--wait 需要与 --brief 或 --brief-file 一起使用")
            res = start_peer(
                cwd=args.cwd,
                role=args.role,
                topic=args.topic,
                perspective=args.perspective,
                name=args.name,
                tool_override=args.tool,
                model_override=args.model,
                thinking_override=args.thinking,
                max_rounds=args.max_rounds,
                brief=args.brief,
                brief_file=args.brief_file,
                wait=args.wait,
                out_path=args.out,
            )
            lines = [
                f"已启动临时对手：{res['name']}（pane={res['pane_id']}, role={res['role']}, {res['tool']}/{res['model'] or '默认'}, max_rounds={res['max_rounds']}）",
                *(
                    [f"回复已落盘：{res['reply_path']}（source={res.get('reply_source')}, {res.get('reply_chars', 0)} chars）"]
                    if res.get("reply_path") else
                    ([f"等待未完成（exit={res.get('wait_exit_code')}）：{res.get('wait_message')}"]
                     if "wait_exit_code" in res else [])
                ),
                *(
                    [f"提示：已达当前阶段汇报轮次上限（{res['round']}/{res['max_rounds']}），若仍未收敛请先清理窗格并向用户汇报阶段性共识与剩余分歧，由用户决定拍板或继续深挖。"]
                    if res.get("checkpoint_reached") else []
                ),
            ]
            _emit(res, as_json=args.json, lines=lines)
            return int(res.get("wait_exit_code", 0)) if not res["ok"] else 0

        if args.cmd == "ask":
            if args.prompt and args.file:
                raise DiscussPeerError("--prompt 与 --file 不能同时指定")
            res = ask_peer(
                args.target,
                prompt=args.prompt,
                file_path=args.file,
                out_path=args.out,
                max_rounds=args.max_rounds,
                wait=not args.no_wait,
            )
            lines = [
                f"已向 {res['name']} 发送第 {res['round']}/{res['max_rounds']} 轮追问",
                *(
                    [f"回复已落盘：{res['reply_path']}（source={res.get('reply_source')}, {res.get('reply_chars', 0)} chars）"]
                    if res.get("reply_path") else
                    ([f"等待未完成（exit={res.get('wait_exit_code')}）：{res.get('wait_message')}"]
                     if "wait_exit_code" in res else ["已投递（--no-wait）"])
                ),
                *(
                    [f"提示：已达当前阶段汇报轮次上限（{res['round']}/{res['max_rounds']}），若仍未收敛请先清理窗格并向用户汇报阶段性共识与剩余分歧，由用户决定拍板或继续深挖。"]
                    if res.get("checkpoint_reached") else []
                ),
            ]
            _emit(res, as_json=args.json, lines=lines)
            return int(res.get("wait_exit_code", 0)) if not res["ok"] else 0

        if args.cmd == "collect":
            res = collect_peers(args.targets, all_mine=args.all_mine, out_dir=args.out_dir)
            lines = [
                (
                    f"- {r['name']}（r{r['round']}/{r['max_rounds']}{' · ' + r['perspective'] if r.get('perspective') else ''}）："
                    + (f"已落盘 {r['reply_path']}（{r.get('reply_chars', 0)} chars）" if r.get("reply_path")
                       else f"未完成 exit={r.get('wait_exit_code')}：{r.get('wait_message')}")
                )
                for r in res["results"]
            ] or ["CLEAN: no ephemeral discuss peers to collect"]
            if res.get("checkpoint_reached"):
                lines.append("提示：已有对手达到阶段汇报轮次上限，若仍未收敛请先清理窗格并向用户汇报阶段性共识与剩余分歧，由用户决定拍板或继续深挖。")
            _emit(res, as_json=args.json, lines=lines)
            return 0 if res["ok"] else 1

        if args.cmd == "list":
            items = list_peers(include_all=args.include_all)
            lines = (
                [
                    f"- {it['name']} ({it['pane_id']}) role={it['role']} tool={it['tool']} status={it['status']}"
                    + (
                        f" round={it['round']}/{it['max_rounds']}"
                        if it.get("max_rounds")
                        else (f" round={it['round']}" if it.get("round") else "")
                    )
                    + f" parent={it['parent'] or '-'}"
                    for it in items
                ]
                if items else ["CLEAN: no ephemeral discuss peers"]
            )
            _emit({"ok": True, "peers": items}, as_json=args.json, lines=lines)
            return 0

        if args.cmd == "close":
            res = close_peers(args.targets, all_mine=args.all_mine, all_peers=args.all_peers)
            lines = [
                *(f"CLOSED {c}" for c in res["closed"]),
                *(["CLEAN: no ephemeral discuss peers to close"] if not res["closed"] and not res["errors"] else []),
                *(f"ERR {e}" for e in res["errors"]),
            ]
            _emit(res, as_json=args.json, lines=lines)
            return 0 if res["ok"] else 1
    except (DiscussPeerError, HR.HerdrRuntimeError, OSError, ValueError) as exc:
        print(f"discuss-peer failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
