#!/usr/bin/env python3
"""按角色领取 Herdr Desktop 成员：本调度者有同角色空闲成员就复用，没有才新建；启动参数一律取角色配置。

    python3 ~/.hwf/scripts/member-start.py <profile> --task <任务> [--cwd DIR] [--exclude NAME ...] [--keep-session]
        [--model-override MODEL --authorized-by <用户授权的 issue 评论链接>]

成员运行形态：作为当前调度者的侧边栏子 Agent 启动（经 hc 的 terminal.run 接口，等价于 hc run --bg --parent <scheduler_id> --no-notify --outlive-parent），
不切分当前终端也不污染顶栏 Tab；桌面端折叠在调度者侧边栏下（blocked 时自动红点提醒，点开即看），关窗后后台照常运行。

步骤：
1. 读角色配置：全局 roles.yaml（含 roles.local.yaml）→ <仓库>/.hwf/config.yaml → <仓库>/.hwf/config.local.yaml，
   后者按整条 profile 覆盖。成员配置必须带模型，否则拒绝启动。
2. 认调度者：当前终端（HC_TERMINAL_ID）上的登记名必须是 delivery-scheduler-*，且已用 name-tab.py
   命名为 `#<编号> 调度 …`（或 `待建issue 调度 …`），否则拒绝。
3. 找本团队同角色成员：登记名为 `i<编号>-<profile>[-n]`（无 issue 时 `new-<profile>[-n]`），
   归属本调度者（parent / hwf.scheduler 标签 / members.json 登记）。
4. 有空闲成员：同目录、同登记名、--keep-session 且启动参数与配置一致 → 原样交回（仅更新标题标签）；
   否则销毁旧子 Agent，按目标目录与配置启动新子 Agent。
5. 登记簿记下归属与 role-ledger.jsonl 流水，stdout 输出一行 JSON，调度者照抄进 STATE。

退出码：0 成功；1 失败（原因写 stderr）。失败时调用方报告阻塞，不得手写命令兜底。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Optional, Sequence

import yaml

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import herdr_runtime as HR

_SPEC = importlib.util.spec_from_file_location("hwf_start_scheduler", _SCRIPTS_DIR / "start-scheduler.py")
assert _SPEC is not None and _SPEC.loader is not None
_START = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_START)
handle = _START.handle  # 登记名规则只在一处实现

_TAB_SPEC = importlib.util.spec_from_file_location("hwf_name_tab", _SCRIPTS_DIR / "name-tab.py")
assert _TAB_SPEC is not None and _TAB_SPEC.loader is not None
_TAB = importlib.util.module_from_spec(_TAB_SPEC)
_TAB_SPEC.loader.exec_module(_TAB)

_RC_SPEC = importlib.util.spec_from_file_location("hwf_role_config", _SCRIPTS_DIR / "role_config.py")
assert _RC_SPEC is not None and _RC_SPEC.loader is not None
_RC = importlib.util.module_from_spec(_RC_SPEC)
sys.modules.setdefault("hwf_role_config", _RC)
_RC_SPEC.loader.exec_module(_RC)

START_TIMEOUT_S = 90.0
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class ClaimError(RuntimeError):
    pass


def hc_binary() -> str:
    return os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"


# ---------- 角色配置 ----------


def global_config_path() -> Path:
    if os.environ.get("HWF_GLOBAL_CONFIG"):
        return Path(os.environ["HWF_GLOBAL_CONFIG"])
    roles = _RC.roles_path()
    if roles.is_file():
        return roles
    return Path.home() / ".hwf/herdr/config.yaml"


def main_repo(cwd: str) -> Optional[Path]:
    """worktree 里也要读主仓库的 .hwf/config.local.yaml（不入库），所以取 git common dir 的上一级。"""
    result = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return Path(result.stdout.strip()).parent if result.returncode == 0 and result.stdout.strip() else None


def _profiles_from_layer(path: Path) -> dict[str, Any]:
    """同时兼容统一格式 roles.yaml（自动合并同目录 roles.local.yaml）与传统 profiles 段。"""
    if path.name == _RC.ROLES_FILENAME:
        try:
            data = _RC.load_roles(hwf_home=path.parent, include_local=True)
        except _RC.RoleConfigError as exc:
            raise ClaimError(str(exc)) from exc
        out: dict[str, Any] = {}
        for role_name, spec in data.get("team", {}).items():
            try:
                out[str(role_name)] = _RC.compile_team_profile(
                    str(role_name), spec, hwf_home=path.parent, write_settings=True, settings_subdir="state"
                )
            except _RC.RoleConfigError as exc:
                raise ClaimError(str(exc)) from exc
        return out

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {}
    out = {}
    raw_team = data.get("team")
    if isinstance(raw_team, dict):
        for role_name, spec in raw_team.items():
            if not isinstance(spec, dict) or not spec.get("tool"):
                continue
            try:
                out[str(role_name)] = _RC.compile_team_profile(
                    str(role_name), spec, hwf_home=path.parent, write_settings=True, settings_subdir="state"
                )
            except _RC.RoleConfigError as exc:
                raise ClaimError(str(exc)) from exc
    raw_profiles = data.get("profiles")
    if isinstance(raw_profiles, dict):
        out.update(raw_profiles)
    return out


def load_profile(name: str, layers: Sequence[Path]) -> dict[str, Any]:
    profiles: dict[str, Any] = {}
    for path in layers:
        if path.is_file():
            profiles.update(_profiles_from_layer(path))
    profile = profiles.get(name)
    if not isinstance(profile, dict) or not profile.get("kind"):
        raise ClaimError(f"配置里没有角色 {name}（查过：{', '.join(str(p) for p in layers)}）")
    if name == "scheduler":
        raise ClaimError("调度者由 team-up 入口启动，不用本脚本领取")
    args = [str(a) for a in profile.get("args") or []]
    if not model_of(args):
        raise ClaimError(f"角色 {name} 的配置没写模型（--model / -m 或 --settings 文件），成员不得用执行体默认模型")
    return {"kind": str(profile["kind"]), "args": args}


def model_of(args: Sequence[str]) -> Optional[str]:
    for i, arg in enumerate(args):
        if arg in ("--model", "-m") and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1]
    path = settings_path(args)
    return settings_model(path) if path else None


def settings_path(args: Sequence[str]) -> Optional[Path]:
    """交互式 droid 没有 --model 参数，模型与思考档只能写在 `--settings` 运行时设置文件里。"""
    for i, arg in enumerate(args):
        if arg == "--settings" and i + 1 < len(args):
            return Path(args[i + 1]).expanduser()
        if arg.startswith("--settings="):
            return Path(arg.split("=", 1)[1]).expanduser()
    return None


def settings_model(path: Path) -> Optional[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    session = data.get("sessionDefaultSettings") if isinstance(data, dict) else None
    model = session.get("model") if isinstance(session, dict) else None
    return str(model) if model else None


def override_model(args: Sequence[str], model: str) -> list[str]:
    """用户授权换模型时只替换模型值，其余参数仍按配置。"""
    out = list(args)
    for i, arg in enumerate(out):
        if arg in ("--model", "-m") and i + 1 < len(out):
            out[i + 1] = model
            return out
        if arg.startswith("--model="):
            out[i] = f"--model={model}"
            return out
    if settings_path(out):
        raise ClaimError("这个角色的模型写在 --settings 文件里，不能临时替换；按用户授权改领其他角色")
    raise ClaimError("配置里找不到模型参数，无法替换")


def prepare_launch_args(kind: str, args: Sequence[str], cwd: str, repo: Optional[Path] = None) -> list[str]:
    """按执行体补齐运行时启动参数（codex 补 --no-daemon，agy 注入 trustedWorkspaces 与 queuedMessages=send-immediately）。"""
    out = list(args)
    if kind == "codex" and "--no-daemon" not in out:
        out.insert(0, "--no-daemon")
    return _RC.prepare_agy_trusted_args(kind, out, cwd, repo)


def pane_label(profile: str, args: Sequence[str], task: str, issue: str = "") -> str:
    model = (model_of(args) or "").rsplit("/", 1)[-1]
    if issue and issue.startswith("#") and not re.search(rf"{re.escape(issue)}(?!\d)", task):
        task = f"{issue} {task}"
    return f"{profile}-{model}-{task}"


# ---------- 团队与空闲成员 ----------


def registry_path() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state") / "members.json"


def role_ledger_path() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state") / "role-ledger.jsonl"


def append_role_ledger(
    *,
    issue: str,
    profile: str,
    name: str,
    pane_id: str,
    session: Optional[str],
    scheduler: str,
    cwd: str,
    task: str,
) -> None:
    """记录每次成员领取流水，供 task-record.py delivery-done 做「作者 ≠ 审者 ≠ 真机验者」独立性硬校验。"""
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "issue": issue or "",
        "profile": profile,
        "name": name,
        "pane_id": pane_id,
        "session": session or "",
        "scheduler": scheduler,
        "cwd": cwd,
        "task": task,
    }
    try:
        path = role_ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_registry() -> dict[str, Any]:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record(
    pane: dict[str, str],
    scheduler: str,
    profile: str,
    drop_panes: Sequence[str] = (),
    live_panes: Optional[set[str]] = None,
    issue: str = "",
    name: str = "",
) -> None:
    data = read_registry()
    gone = set(drop_panes)
    if live_panes is not None:
        keep_alive = live_panes | {pane["pane_id"]}
        data = {pid: entry for pid, entry in data.items() if pid in keep_alive and pid not in gone}
    else:
        for pid in gone:
            data.pop(pid, None)
    entry: dict[str, Any] = {
        "scheduler": scheduler,
        "profile": profile,
        "tab_id": pane.get("tab_id") or "",
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if issue:
        entry["issue"] = issue
    if name:
        entry["name"] = name
    data[pane["pane_id"]] = entry
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def agents() -> list[dict[str, Any]]:
    return HR.list_agents(binary=hc_binary(), detailed=True)


def current_scheduler(all_agents: Sequence[dict[str, Any]]) -> dict[str, Any]:
    tid = HR.current_terminal_id()
    if not tid:
        raise ClaimError("不在 Herdr 终端里（没有 HC_TERMINAL_ID）")
    me = next((a for a in all_agents if a.get("pane_id") == tid), None)
    if not me or not str(me.get("name") or "").startswith("delivery-scheduler-"):
        raise ClaimError(f"当前终端 {tid} 上没有已登记的调度者（delivery-scheduler-*），先完成登记")
    return me


def member_tag(scheduler: dict[str, Any]) -> tuple[str, str]:
    """从调度者标签取 issue：返回 (登记名前缀 i453/new, 编号文字 #453/待建issue)。"""
    label = str(scheduler.get("tab_label") or (scheduler.get("labels") or {}).get("hwf.tab_label") or "")
    if not label and scheduler.get("tab_id"):
        label = HR.app_tab_labels().get(str(scheduler["tab_id"]), "")
    issue = _TAB.issue_of(label)
    if not issue:
        raise ClaimError(
            f"调度者标签名「{label}」不含 issue 编号；先运行 "
            "python3 ~/.hwf/scripts/name-tab.py <issue 编号|-> <短标题>"
        )
    return ("new" if issue == _TAB.NO_ISSUE else f"i{issue.lstrip('#')}"), issue


def is_role(agent: dict[str, Any], profile: str) -> bool:
    name = str(agent.get("name") or "")
    if re.fullmatch(rf"(i\d+|new)-{re.escape(profile)}(-\d+)?", name):
        return True
    return name == f"delivery-{profile}-{handle(str(agent.get('pane_id') or ''))}"


def free_name(base: str, all_agents: Sequence[dict[str, Any]], pane: Optional[str]) -> str:
    taken = {a.get("name") for a in all_agents if a.get("pane_id") != pane}
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}-{n}"
    return name


def team_tabs(scheduler: dict[str, Any], registry: dict[str, Any]) -> list[str]:
    tabs = [str(scheduler["tab_id"])] if scheduler.get("tab_id") else []
    for entry in registry.values():
        tid = str(entry.get("tab_id") or "")
        if entry.get("scheduler") == scheduler["name"] and tid and tid not in tabs:
            tabs.append(tid)
    return tabs


def _owned_by_scheduler(agent: dict[str, Any], scheduler: dict[str, Any], registry: dict[str, Any], tabs: Sequence[str]) -> bool:
    pid = str(agent.get("pane_id") or "")
    reg_owner = (registry.get(pid) or {}).get("scheduler")
    if reg_owner == scheduler["name"]:
        return True
    labels = agent.get("labels") if isinstance(agent.get("labels"), dict) else {}
    if labels.get("hwf.scheduler") == scheduler["name"]:
        return True
    if agent.get("parent") and agent.get("parent") == scheduler.get("pane_id"):
        return True
    if reg_owner is None and agent.get("tab_id") and agent.get("tab_id") in tabs:
        return True
    return False


def same_role(
    all_agents: Sequence[dict[str, Any]],
    profile: str,
    scheduler: dict[str, Any],
    registry: dict[str, Any],
) -> list[dict[str, Any]]:
    """本调度者名下、登记名属于该角色的成员。"""
    tabs = team_tabs(scheduler, registry)
    return [
        agent for agent in all_agents
        if is_role(agent, profile) and _owned_by_scheduler(agent, scheduler, registry, tabs)
    ]


def same_dir(a: object, b: str) -> bool:
    return bool(a) and os.path.realpath(str(a)) == os.path.realpath(b)


def belongs_to_issue(member: dict[str, Any], tag: str) -> bool:
    """只复用本 issue（或建 issue 前 new-*）的成员，绝不跨 issue 抢别的未释放成员。"""
    return bool(re.fullmatch(rf"({re.escape(tag)}|new)-.+", str(member.get("name") or "")))


def member_cwd(member: dict[str, Any]) -> str:
    cwd = str(member.get("foreground_cwd") or member.get("cwd") or "")
    if cwd:
        return cwd
    pid = str(member.get("pane_id") or "")
    if not pid:
        return ""
    try:
        info = HR.get_terminal(pid, binary=hc_binary())
        return str(info.get("foreground_cwd") or info.get("cwd") or "")
    except HR.HerdrRuntimeError:
        return ""


def _idle_sort_key(member: dict[str, Any], tag: str, same_cwd: bool) -> tuple[bool, bool, int, str]:
    name = str(member.get("name") or "")
    suffix = re.search(r"-(\d+)$", name)
    return (not same_cwd, not name.startswith(f"{tag}-"), int(suffix.group(1)) if suffix else 1, name)


def eligible_idle(
    members: Sequence[dict[str, Any]],
    exclude: Sequence[str],
    tag: str,
    cwd: str,
) -> list[dict[str, Any]]:
    idle: list[dict[str, Any]] = []
    for m in members:
        if m.get("agent_status") not in ("idle", "done") or m.get("name") in exclude:
            continue
        if not belongs_to_issue(m, tag):
            continue
        current_cwd = member_cwd(m)
        idle.append(dict(m, _same_cwd=same_dir(current_cwd, cwd)))
    idle.sort(key=lambda m: _idle_sort_key(m, tag, bool(m.get("_same_cwd"))))
    return idle


def pick_idle(members: Sequence[dict[str, Any]], exclude: Sequence[str], tag: str, cwd: str) -> Optional[dict[str, Any]]:
    idle = eligible_idle(members, exclude, tag, cwd)
    return idle[0] if idle else None


def _sibling_role_duplicate_groups(
    all_agents: Sequence[dict[str, Any]],
    active_profile: str,
    scheduler: dict[str, Any],
    registry: dict[str, Any],
    exclude: Sequence[str],
    tag: str,
    cwd: str,
) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """扫描同一调度者、同一 issue 名下其他角色的空闲成员：若某角色攒了 >=2 个纯空闲终端，保留最优 1 个并回收其余副本。"""
    tabs = team_tabs(scheduler, registry)
    by_role: dict[str, list[dict[str, Any]]] = {}
    prefix = f"{tag}-"
    for ag in all_agents:
        name = str(ag.get("name") or "")
        pid = str(ag.get("pane_id") or "")
        if not pid or not name.startswith(prefix):
            continue
        if ag.get("agent_status") not in ("idle", "done") or name in exclude:
            continue
        if not _owned_by_scheduler(ag, scheduler, registry, tabs):
            continue
        reg_entry = registry.get(pid) or {}
        role = str(reg_entry.get("profile") or "") or re.sub(r"-\d+$", "", name[len(prefix):])
        if not role or role == active_profile or not is_role(ag, role):
            continue
        by_role.setdefault(role, []).append(ag)

    groups: list[tuple[str, str, list[dict[str, Any]]]] = []
    for role, role_members in sorted(by_role.items()):
        if len(role_members) < 2:
            continue
        enriched: list[dict[str, Any]] = []
        for m in role_members:
            current_cwd = member_cwd(m)
            enriched.append(dict(m, _same_cwd=same_dir(current_cwd, cwd)))
        enriched.sort(key=lambda m: _idle_sort_key(m, tag, bool(m.get("_same_cwd"))))
        groups.append((f"{tag}-{role}", str(enriched[0]["pane_id"]), enriched[1:]))
    return groups


def prune_duplicate_idle(
    extras: Sequence[dict[str, Any]],
    base: str,
    kept_pane: str,
    scheduler_pane: str,
) -> tuple[list[str], list[str]]:
    """回收同 issue、同角色且未被 exclude 的多余空闲子 Agent。"""
    binary = hc_binary()
    closed_panes: list[str] = []
    closed_names: list[str] = []
    for extra in extras:
        name = str(extra.get("name") or "")
        pid = str(extra.get("pane_id") or "")
        if not pid or pid in (kept_pane, scheduler_pane):
            continue
        if not re.fullmatch(rf"{re.escape(base)}(?:-\d+)?", name):
            continue
        try:
            HR.close_terminal(pid, binary=binary)
            closed_panes.append(pid)
            closed_names.append(name)
        except HR.HerdrRuntimeError:
            continue
    return closed_panes, closed_names


# ---------- 启动与重启 ----------


def running_args_match(member: dict[str, Any], args: Sequence[str]) -> bool:
    want = [str(a) for a in args]
    if not want:
        return True
    candidates: list[list[str]] = []
    if isinstance(member.get("argv"), list):
        candidates.append([str(a) for a in member["argv"]])
    fg = member.get("foreground")
    if isinstance(fg, dict) and isinstance(fg.get("argv"), list):
        candidates.append([str(a) for a in fg["argv"]])
    for argv in candidates:
        if any(argv[i:i + len(want)] == want for i in range(len(argv) - len(want) + 1)):
            return True
    return False


def start_member_terminal(
    *,
    name: str,
    scheduler: dict[str, Any],
    profile_name: str,
    profile: dict[str, Any],
    cwd: str,
    label: str,
    issue: str,
    repo: Optional[Path],
) -> dict[str, Any]:
    if not NAME_RE.fullmatch(name):
        raise ClaimError(f"登记名过长或不合法：{name}（协议规定不截断，报阻塞）")
    binary = hc_binary()
    labels: dict[str, str] = {
        "hwf.role": profile_name,
        "hwf.issue": issue.lstrip("#") if issue.startswith("#") else "new",
        "hwf.scheduler": str(scheduler["name"]),
        "hwf.kind": str(profile["kind"]),
        "hwf.title": label,
    }
    if repo:
        labels["hwf.repo"] = str(repo)
    created = HR.start_terminal(
        argv=[profile["kind"], *profile["args"]],
        cwd=cwd,
        name=name,
        parent=str(scheduler["pane_id"]),
        keep=False,
        no_notify=True,
        outlive_parent=True,
        labels=labels,
        terminal_env=HR.TEAM_TERMINAL_ENV,
        binary=binary,
    )
    tid = str(created.get("address") or "")
    if not tid:
        raise ClaimError(f"启动成员 {name} 失败：hc run 未返回终端地址")
    try:
        return HR.wait_until_ready(tid, timeout_s=START_TIMEOUT_S, kind=str(profile["kind"]), binary=binary)
    except HR.HerdrRuntimeError:
        try:
            HR.close_terminal(tid, binary=binary)
        except HR.HerdrRuntimeError:
            pass
        raise


def claim(
    profile_name: str,
    task: str,
    cwd: str,
    exclude: Sequence[str],
    keep_session: bool,
    model_override: Optional[str] = None,
    authorized_by: Optional[str] = None,
) -> dict[str, Any]:
    repo = main_repo(cwd)
    layers = [global_config_path()]
    if repo:
        layers += [repo / ".hwf/config.yaml", repo / ".hwf/config.local.yaml"]
    profile = load_profile(profile_name, layers)
    if model_override:
        if not authorized_by:
            raise ClaimError("换模型必须附 --authorized-by（用户授权的 issue 评论链接），协议不允许擅自替换")
        profile["args"] = override_model(profile["args"], model_override)
    profile["args"] = prepare_launch_args(profile["kind"], profile["args"], cwd, repo)

    all_agents = agents()
    scheduler = current_scheduler(all_agents)
    registry = read_registry()
    tag, issue = member_tag(scheduler)
    members = same_role(all_agents, profile_name, scheduler, registry)
    idle_candidates = eligible_idle(members, exclude, tag, cwd)
    member = idle_candidates[0] if idle_candidates else None
    base = f"{tag}-{profile_name}"
    label = pane_label(profile_name, profile["args"], task, issue)
    binary = hc_binary()

    pruned_panes: list[str] = []
    pruned_names: list[str] = []
    old_member_pane: Optional[str] = None

    if member:
        old_member_pane = str(member["pane_id"])
        old = str(member["name"])
        same_cwd = bool(member.get("_same_cwd"))
        same_issue = bool(re.fullmatch(rf"{re.escape(base)}(-\d+)?", old))
        name = old if same_issue else free_name(base, all_agents, old_member_pane)
        if not NAME_RE.fullmatch(name):
            raise ClaimError(f"登记名过长或不合法：{name}（协议规定不截断，报阻塞）")
        if (
            same_cwd
            and keep_session
            and name == old
            and member.get("agent") == profile["kind"]
            and running_args_match(member, profile["args"])
        ):
            HR.set_labels(
                old_member_pane,
                {
                    "hwf.title": label,
                    "hwf.issue": issue.lstrip("#") if issue.startswith("#") else "new",
                },
                binary=binary,
            )
            action, agent = "kept", member
        else:
            HR.close_terminal(old_member_pane, binary=binary)
            pruned_panes.append(old_member_pane)
            agent = start_member_terminal(
                name=name,
                scheduler=scheduler,
                profile_name=profile_name,
                profile=profile,
                cwd=cwd,
                label=label,
                issue=issue,
                repo=repo,
            )
            action = "restarted"
    else:
        name = free_name(base, all_agents, None)
        agent = start_member_terminal(
            name=name,
            scheduler=scheduler,
            profile_name=profile_name,
            profile=profile,
            cwd=cwd,
            label=label,
            issue=issue,
            repo=repo,
        )
        action = "created"

    pane = {
        "pane_id": str(agent["pane_id"]),
        "tab_id": str(agent.get("tab_id") or scheduler.get("tab_id") or ""),
    }

    sibling_dups = _sibling_role_duplicate_groups(all_agents, profile_name, scheduler, registry, exclude, tag, cwd)
    if len(idle_candidates) > 1 and member is not None:
        p_ids, p_names = prune_duplicate_idle(idle_candidates[1:], base, pane["pane_id"], str(scheduler["pane_id"]))
        pruned_panes.extend(p_ids)
        pruned_names.extend(p_names)
    for other_base, kept_other_pane, extras in sibling_dups:
        p_ids, p_names = prune_duplicate_idle(extras, other_base, kept_other_pane, str(scheduler["pane_id"]))
        pruned_panes.extend(p_ids)
        pruned_names.extend(p_names)

    live_panes: Optional[set[str]] = None
    if pruned_panes or registry:
        try:
            live_terms = HR.list_terminals(all_states=False, detailed=False, binary=binary)
            live_panes = {str(t.get("pane_id")) for t in live_terms if t.get("pane_id")} - set(pruned_panes)
        except HR.HerdrRuntimeError:
            live_panes = None

    record(
        pane,
        str(scheduler["name"]),
        profile_name,
        drop_panes=pruned_panes,
        live_panes=live_panes,
        issue=issue,
        name=name,
    )
    session_val = (agent.get("agent_session") or {}).get("value")
    append_role_ledger(
        issue=issue,
        profile=profile_name,
        name=name,
        pane_id=pane["pane_id"],
        session=session_val,
        scheduler=str(scheduler["name"]),
        cwd=cwd,
        task=task,
    )
    pruned_set = set(pruned_panes)
    picked_old = old_member_pane if member is not None else None
    busy = [
        m["name"]
        for m in members
        if m.get("pane_id") not in (picked_old, pane["pane_id"]) and m.get("pane_id") not in pruned_set
    ]
    return {
        "action": action,
        "name": name,
        "pane_id": pane["pane_id"],
        "tab_id": pane["tab_id"],
        "session": session_val,
        "kind": profile["kind"],
        "args": profile["args"],
        "label": label,
        "created_by": scheduler["name"],
        "other_same_role": busy,
        "pruned_idle": pruned_names,
        "model_override": {"model": model_override, "authorized_by": authorized_by} if model_override else None,
    }


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="按角色领取 Herdr Desktop 成员（复用优先，参数取角色配置）")
    parser.add_argument("profile")
    parser.add_argument("--task", required=True, help="成员标题里的任务字段，如 #453评论缺口核查")
    parser.add_argument("--cwd", default=os.getcwd(), help="新建成员的工作目录（worktree），默认当前目录")
    parser.add_argument("--exclude", action="append", default=[], help="还有在途任务、不能复用的成员登记名")
    parser.add_argument(
        "--keep-session",
        action="store_true",
        help="同一 issue 回改时沿用旧会话（目录/参数/名称不一致时仍会重启）",
    )
    parser.add_argument("--model-override", help="用户授权临时换模型（如额度耗尽），只替换模型值")
    parser.add_argument("--authorized-by", help="换模型的用户授权出处（issue 评论链接），--model-override 必填")
    opts = parser.parse_args(argv)
    try:
        print(
            json.dumps(
                claim(
                    opts.profile,
                    opts.task,
                    opts.cwd,
                    opts.exclude,
                    opts.keep_session,
                    opts.model_override,
                    opts.authorized_by,
                ),
                ensure_ascii=False,
            )
        )
        return 0
    except (
        ClaimError,
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        yaml.YAMLError,
    ) as error:
        print(f"member-start failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
