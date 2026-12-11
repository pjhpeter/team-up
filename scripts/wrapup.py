#!/usr/bin/env python3
"""交付收尾一条命令版：按 ~/.hwf/PROTOCOL.md 门槛 4 的顺序做完收尾，全部通过才把 INDEX 改成收尾状态。

    python3 ~/.hwf/scripts/wrapup.py --repo <主仓库> --task <任务标识> --issue <发起 issue URL（没有则根 issue）> \\
        --release <release-<根编号>> --status "done（…）" [--port N]... [--dry-run]

为什么有它：2026-11-13 #478 调度者把 INDEX 写成 done，却没关成员、没删 worktree、没发收尾回执，10 个成员一直挂着。
它把「成员还在用 worktree」当成保留成员的理由，顺序弄反了。收尾几步全凭调度者读协议记着做，漏一步没人拦。
所以 INDEX 的收尾状态只能由本脚本写，调度者不再手改。

步骤（某一步失败也继续做完能做的，最后如实写回执、不改 INDEX、退出码 1）：
1. stop-test-services.py 关闭本任务 worktree 里的测试服务，回读端口空闲。
2. 关闭本调度者名下的子代理成员终端：登记簿 members.json 记在本调度者名下的，加上挂在本调度者下的 i<编号>-* 子代理。
   调度者名下还有别的未收尾任务（同批兄弟任务）时，只关 i<编号>-*。只认还在运行、登记名符合成员格式的终端，不碰调度者、用户终端与当前终端。
   关完回读 hc ls，再跑一次 stop-test-services，防止成员退出后服务成了孤儿进程。
3. 本任务 worktree（<worktree 根>/*/<任务标识>-*/，含后端等其他仓库，以及嵌在它们里面的）同时满足 没有未保存内容
   （工作区与 HEAD 一致、无未跟踪文件、暂存内容在历史里）、HEAD 已在任一远端分支（或按内容进了 release/main）、
   没有 pane 在用 时 git worktree remove --force，回读 git worktree list；不满足的保留并写明原因（保留不算失败）。
   只进了 develop 的集成目录也删：#488 收尾时它们因不在 release/main 被一直留着，磁盘越积越多。
4. test-account.py release --task 释放本任务的测试账号。
5. 在 issue 发「收尾回执」评论并回读，同时追加到 STATE.md。
6. 给了 --close-request（用户明确要求关闭的那条评论）且以上全部通过，才关闭 --issue 并回读；没给就不关。
   调度者不得用 glab/API 自己关闭发起 issue：#481 调度者上下文压缩后忘了规则，没人要求就关了，收尾也是手写的。
7. 以上全部通过，才把 INDEX 本任务行的状态改成 --status。

退出码：0 收尾完成、INDEX 已改；1 有残留或失败（INDEX 未改，调度者按 ~/.hwf/protocol/communication.md「需要用户确认」通知用户）；2 参数错误。
--dry-run 只打印将做什么：不关服务、不关 pane、不删 worktree、不释放账号、不发评论、不改 INDEX。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Optional, Sequence
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parent


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # find-scheduler 的 dataclass 需要能从 sys.modules 找到所属模块
    spec.loader.exec_module(module)
    return module


if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import herdr_runtime as HR

_FS = _load("find_scheduler", "find-scheduler.py")
_MS = _load("member_start", "member-start.py")
_GP = _load("gitlab_projects", "gitlab_projects.py")

CLOSE_WAIT_S = 15
MEMBER_NAME = re.compile(r"(i\d+|new)-[a-z0-9_-]+|delivery-(?!scheduler-)[a-z0-9_-]+")


class WrapupError(RuntimeError):
    pass


def worktree_root() -> Path:
    return Path(os.environ.get("HWF_WORKTREE_ROOT") or Path.home() / ".herdr/worktrees").resolve()


def _hc_bin() -> str:
    return os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"


def get_terminal(target: str) -> dict[str, Any]:
    return HR.get_terminal(target, binary=_hc_bin(), timeout=30)


def list_agents() -> list[dict[str, Any]]:
    return HR.list_agents(binary=_hc_bin(), detailed=True, timeout=30)


def list_terminals(*, all_states: bool = False) -> list[dict[str, Any]]:
    return HR.list_terminals(all_states=all_states, detailed=True, binary=_hc_bin(), timeout=30)


def app_tab_labels() -> dict[str, str]:
    return HR.app_tab_labels()


def close_terminal(target: str) -> None:
    HR.close_terminal(target, remove=True, binary=_hc_bin(), timeout=30)


def run(argv: Sequence[str], cwd: Optional[str] = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def git(path: str, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", path, *args])


def run_script(filename: str, *args: str) -> subprocess.CompletedProcess[str]:
    return run([sys.executable, str(SCRIPTS / filename), *args], timeout=300)


def glab_api(host: str, method: str, path: str, *fields: str) -> Any:
    argv = ["glab", "api", "--hostname", host, "-X", method, path]
    for item in fields:
        argv += ["--raw-field", item]
    result = _GP.run_glab_api(
        argv,
        method=method,
        run=lambda cmd, **kw: run(cmd, timeout=int(kw.get("timeout", 60))),
        timeout=60,
    )
    if result.returncode != 0:
        raise WrapupError(f"glab api {method} {path} 失败：{result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


# ---------- 前置核对：不通过就什么都不做 ----------

@dataclass
class Issue:
    url: str
    host: str
    project: str
    iid: str


def parse_issue(url: str) -> Issue:
    match = re.match(r"https?://(?P<host>[^/]+)/(?P<project>.+?)/-/(?:issues|work_items)/(?P<iid>\d+)", url)
    if not match:
        raise WrapupError(f"--issue 不是 GitLab issue 链接：{url}")
    return Issue(url.split("#", 1)[0], match["host"], match["project"], match["iid"])


def current_scheduler(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    tid = HR.current_terminal_id()
    me = next((a for a in list_agents() if a.get("pane_id") == tid), None)
    name = str((me or {}).get("name") or "")
    if not name.startswith(_FS.NAME_PREFIX):
        raise WrapupError(f"当前终端 {tid} 上不是已登记的调度者；从调度者终端运行，或用 --scheduler 指定登记名")
    return name


def resolve_task_id(repo: str, task: str, issue_url: str) -> str:
    """优先保留 INDEX 已有行（兼容历史裸编号）；未命中且为裸编号时按 issue URL 映射到规范标识。"""
    rows = _FS.read_index(repo)
    if any(row.task == task for row in rows):
        return task
    iid = _FS.bare_issue_iid(task)
    expected = _FS.task_id_for(issue_url) if iid else None
    if iid and expected and expected.endswith(f"-{iid}") and any(row.task == expected for row in rows):
        print(f"任务标识已规范化：{task} -> {expected}", file=sys.stderr)
        return expected
    return task


def owner_row(repo: str, task: str) -> Any:
    rows = [row for row in _FS.read_index(repo) if row.task == task]
    if not rows:
        raise WrapupError(f"{repo}/{_FS.INDEX_RELATIVE} 里没有任务 {task}")
    return rows[-1]  # 同一任务被接手时会追加新行，最后一行是现在的负责人


_SUBSTANTIVE_AGENT_KIND_RE = re.compile(r"<!--\s*hwf-kind:(answer|todo|risk|delivery-done|step-done)\s*-->")
_USER_FACING_AGENT_KIND_RE = re.compile(r"<!--\s*hwf-kind:(answer|todo|risk|delivery-done)\s*-->")
_ANY_KIND_TAG_RE = re.compile(r"<!--\s*hwf-kind:([a-z-]+)\s*-->")
_PURE_INBOX_COMMANDS = frozenset({
    "/status", "/new", "/clear", "/免打扰", "/quiet", "/详尽", "/verbose",
})
_INBOX_AUTO_RECEIPT_PREFIXES = (
    "已收到，已转交目标 issue",
    "已收到目标 issue",
    "开始跑交付流程",
    "**收尾回执**",
)
_INBOX_AUTO_RECEIPT_SNIPPETS = (
    "已切到免打扰模式",
    "已切到详尽模式",
    "已清空调度者上下文",
    "这个 issue 已经在交付流程中了",
    "现在没有对应的交付",
)
_LEADING_MENTION_RE = re.compile(r"^@\S+\s+")


def _is_pure_inbox_command(body: str, me: str) -> bool:
    lines = body.rstrip().rsplit("\n", 1)
    if len(lines) == 2 and lines[-1].strip() in ("_（来自飞书）_", "_（来自飞书秘书）_"):
        body = lines[0]
    words = [w for w in body.split() if w.lower() != f"@{me}".lower()]
    return len(words) == 1 and words[0].lower() in _PURE_INBOX_COMMANDS


def _is_inbox_status_reply(stripped: str) -> bool:
    """识别收件箱对 /status 的自动状态回复，避免遮盖未答复的用户留言。"""
    plain = _LEADING_MENTION_RE.sub("", stripped)
    return plain.startswith("目标 issue ") and (
        "会话状态：" in plain or "的状态查询失败，无法确认当前进度" in plain
    )


def _is_substantive_agent_note(body: str, *, include_step_done: bool = True) -> bool:
    kind_re = _SUBSTANTIVE_AGENT_KIND_RE if include_step_done else _USER_FACING_AGENT_KIND_RE
    if kind_re.search(body):
        return True
    if _ANY_KIND_TAG_RE.search(body):
        # record / stage（以及未包含时的 step-done）不充当面向用户的实质答复。
        return False
    stripped = body.strip()
    if not stripped:
        return False
    plain = _LEADING_MENTION_RE.sub("", stripped)
    if any(plain.startswith(p) for p in _INBOX_AUTO_RECEIPT_PREFIXES):
        return False
    if any(s in stripped for s in _INBOX_AUTO_RECEIPT_SNIPPETS):
        return False
    if _is_inbox_status_reply(stripped):
        return False
    return True


def latest_note_watermark(issue: Issue, *, exclude_note_ids: Sequence[int] = ()) -> Optional[dict[str, Any]]:
    """返回本单最新用户非系统留言与 Agent 实质回复水位；无法识别本账号时返回 None。"""
    user_info = glab_api(issue.host, "GET", "user")
    me = str((user_info or {}).get("username") or "") if isinstance(user_info, dict) else ""
    if not me:
        return None
    excluded = {int(nid) for nid in exclude_note_ids}
    pid = quote(issue.project, safe="")
    # 倒序按每页 100 条拉取，避免超百条系统动态把最新用户留言或实质回复挤出窗口；
    # 仅在整页全为系统动态/收件回执/纯存档时继续向旧翻页（最多 5 页）。
    seen_ids: set[int] = set()
    latest_user: Optional[dict[str, Any]] = None
    latest_agent_id = 0
    latest_user_facing_agent_id = 0
    for page in range(1, 6):
        query = f"projects/{pid}/issues/{issue.iid}/notes?sort=desc&per_page=100"
        if page > 1:
            query += f"&page={page}"
        notes = glab_api(issue.host, "GET", query)
        if not isinstance(notes, list) or not notes:
            break
        added = 0
        for item in sorted(notes, key=lambda n: int(n.get("id") or 0), reverse=True):
            nid = int(item.get("id") or 0)
            if nid <= 0 or nid in seen_ids:
                continue
            seen_ids.add(nid)
            added += 1
            if item.get("system"):
                continue
            author = str((item.get("author") or {}).get("username") or "")
            body = str(item.get("body") or "")
            if not author:
                continue
            if author == me:
                if nid > latest_agent_id and _is_substantive_agent_note(body, include_step_done=True):
                    latest_agent_id = nid
                if nid > latest_user_facing_agent_id and _is_substantive_agent_note(body, include_step_done=False):
                    latest_user_facing_agent_id = nid
                continue
            if nid in excluded or _is_pure_inbox_command(body, me):
                continue
            if latest_user is None or nid > int(latest_user.get("id") or 0):
                latest_user = item
        if latest_user is not None or latest_user_facing_agent_id > 0:
            break
        if len(notes) < 100 or added == 0:
            break
    return {
        "latest_user": latest_user,
        "latest_agent_id": latest_agent_id,
        "latest_user_facing_agent_id": latest_user_facing_agent_id,
    }


def unanswered_user_note(issue: Issue, *, exclude_note_ids: Sequence[int] = ()) -> Optional[dict[str, Any]]:
    """对比本单最新一条用户非系统留言与最近一条 Agent 实质回复（answer/todo/risk/delivery-done 等），返回漏回留言。"""
    wm = latest_note_watermark(issue, exclude_note_ids=exclude_note_ids)
    if wm is None:
        return None
    latest_user = wm["latest_user"]
    if latest_user is not None and int(latest_user["id"]) > int(wm["latest_agent_id"]):
        return latest_user
    return None


def check_close_request(issue: Issue, link: str) -> str:
    """--close-request 必须是本 issue 下由真人（不是本 Agent 账号）发的评论；返回发评论的人。"""
    match = re.fullmatch(r"(?P<issue>.+)#note_(?P<note>\d+)", link.strip())
    if not match:
        raise WrapupError(f"--close-request 要写用户要求关闭的那条评论链接（…#note_<编号>）：{link}")
    target = parse_issue(match["issue"])
    if (target.host, target.project, target.iid) != (issue.host, issue.project, issue.iid):
        raise WrapupError(f"--close-request 的评论不在 {issue.url} 下：{link}")
    me = str(glab_api(issue.host, "GET", "user").get("username") or "")
    note = glab_api(issue.host, "GET", f"projects/{quote(issue.project, safe='')}/issues/{issue.iid}/notes/{match['note']}")
    author = str((note.get("author") or {}).get("username") or "")
    if note.get("system") or not author or author == me:
        raise WrapupError(f"--close-request 必须是用户本人发的评论，这条是 {author or '系统'} 发的：{link}")
    return author


def close_issue(issue: Issue) -> None:
    path = f"projects/{quote(issue.project, safe='')}/issues/{issue.iid}"
    glab_api(issue.host, "PUT", path, "state_event=close")
    detail = glab_api(issue.host, "GET", path)
    state = detail.get("state")
    if state != "closed":
        raise WrapupError(f"关闭 {issue.url} 后回读状态是 {state}")
    stale = [str(lb) for lb in (detail.get("labels") or []) if str(lb).startswith(_GP.STAGE_PREFIX)]
    if stale:
        glab_api(issue.host, "PUT", path, f"remove_labels={','.join(stale)}")


def sync_stage_label(
    issue: Issue,
    target_stage: Optional[str],
    *,
    ensure_type: bool = True,
    remove_memo: bool = False,
    keep_existing_stage: bool = False,
    keep_waiting_stage: bool = True,
) -> Optional[list[str]]:
    """按标准 10 标签体系同步 GitLab issue 进度与类型标签；已关闭或网络失败时安全跳过，不阻塞主流程。"""
    path = f"projects/{quote(issue.project, safe='')}/issues/{issue.iid}"
    try:
        detail = glab_api(issue.host, "GET", path)
    except WrapupError as exc:
        print(f"[标签同步警告] 读取 {issue.url} 失败：{exc}", file=sys.stderr)
        return None
    if not isinstance(detail, dict) or not isinstance(detail.get("labels"), list):
        return None
    if detail.get("state") == "closed":
        return None
    add, remove, next_labels = _GP.plan_stage_label_update(
        detail.get("labels"),
        target_stage,
        ensure_type=ensure_type,
        remove_memo=remove_memo,
        keep_existing_stage=keep_existing_stage,
        keep_waiting_stage=keep_waiting_stage,
    )
    if not add and not remove:
        return next_labels
    fields: list[str] = []
    if remove:
        fields.append(f"remove_labels={','.join(remove)}")
    if add:
        fields.append(f"add_labels={','.join(add)}")
    try:
        glab_api(issue.host, "PUT", path, *fields)
    except WrapupError as exc:
        print(f"[标签同步警告] 更新 {issue.url} 标签失败：{exc}", file=sys.stderr)
        return None
    return next_labels


# ---------- 第 1 步：测试服务 ----------

@dataclass
class Services:
    ok: bool
    summary: str
    output: str


def stop_services(worktrees: Sequence[str], ports: Sequence[int], dry_run: bool) -> Services:
    if not worktrees and not ports:
        return Services(True, "本任务没有 worktree，无需关闭", "")
    args = [*worktrees, *(f"--port={p}" for p in ports)] + (["--dry-run"] if dry_run else [])
    result = run_script("stop-test-services.py", *args)
    out = result.stdout + result.stderr
    stopped = re.findall(r"^stop: pid=(\d+) ports=\[([^\]]*)\]", out, re.M)
    free = re.findall(r"^port (\d+) free", out, re.M)
    residue = re.findall(r"^RESIDUE: (.+)$", out, re.M)
    if dry_run:
        return Services(True, f"将执行 stop-test-services.py（预演输出见上）", out)
    if result.returncode != 0:
        return Services(False, f"仍有残留：{'；'.join(residue) or out.strip()[-300:]}（stop-test-services.py 退出码 "
                               f"{result.returncode}）", out)
    closed = "、".join(f"pid {pid}（端口 {ports_text or '无'}）" for pid, ports_text in stopped) or "无在跑的服务"
    checked = f"端口回读 {'、'.join(free)} 全部空闲" if free else "worktree 内无监听进程"
    return Services(True, f"已关闭 {closed}；{checked}（stop-test-services.py 退出码 0）", out)


# ---------- 第 2 步：成员 pane ----------

@dataclass
class Members:
    closed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def team_tabs(scheduler: str, agents: Sequence[dict[str, Any]], registry: dict[str, Any]) -> set[str]:
    tabs = {a.get("tab_id") for a in agents if a.get("name") == scheduler}
    tabs |= {entry.get("tab_id") for entry in registry.values() if entry.get("scheduler") == scheduler}
    return {t for t in tabs if t}


ISSUE_NUM_RE = re.compile(r"#(\d+)(?!\d)")
# 匹配 member-start.py 设置的成员持久标题前缀（角色-模型-任务），用于回收未进登记簿的空壳窗格
ORPHAN_MEMBER_LABEL_RE = re.compile(
    r"^(?:arch(?:-lite)?|precheck|code-review|test(?:-writer|-herdr)?|dev(?:-[a-z0-9]+)?)-.+?#(\d+)(?!\d)"
)


def _extract_issue_num(text: object) -> Optional[str]:
    match = ISSUE_NUM_RE.search(str(text or ""))
    return match.group(1) if match else None


def _load_tab_labels() -> dict[str, str]:
    try:
        return app_tab_labels()
    except (RuntimeError, KeyError, TypeError, AssertionError, OSError):
        return {}


def _is_orphan_member_shell(
    member: Any,
    iid: str,
    scheduler_workspaces: set[str],
    tabs: set[str],
    tab_labels: dict[str, str],
) -> bool:
    """识别启动失败未进 members.json、已退回命令行或只留标题的本单孤儿终端。"""
    if member.get("name") or member.get("agent"):
        return False
    ws = str(member.get("workspace_id") or "")
    if scheduler_workspaces and ws and ws not in scheduler_workspaces:
        return False
    label = str(member.get("label") or "")
    match = ORPHAN_MEMBER_LABEL_RE.match(label)
    if not match or match.group(1) != iid:
        return False
    tab_id = str(member.get("tab_id") or "")
    return (not tab_id) or (tab_id in tabs) or tab_labels.get(tab_id, "").strip() == f"#{iid} 成员"


def pick_members(scheduler: str, iid: str, only_issue: bool, agents: Sequence[dict[str, Any]],
                 registry: dict[str, Any], skip_panes: set[str],
                 panes: Optional[Sequence[dict[str, Any]]] = None,
                 problems: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """同时检查登记终端、运行中子 Agent 与本单孤儿终端；身份不明的登记项必须阻止完成。"""
    tabs = team_tabs(scheduler, agents, registry)
    scheduler_panes = {str(a.get("pane_id") or "") for a in agents if a.get("name") == scheduler and a.get("pane_id")}
    scheduler_workspaces = {
        str(a.get("workspace_id") or "") for a in agents if a.get("name") == scheduler and a.get("workspace_id")
    }
    tab_labels: Optional[dict[str, str]] = None

    def get_tab_labels() -> dict[str, str]:
        nonlocal tab_labels
        if tab_labels is None:
            tab_labels = _load_tab_labels()
        return tab_labels

    live = {str(p["pane_id"]): dict(p) for p in (panes if panes is not None else agents)}
    for agent in agents:
        pane = str(agent.get("pane_id") or "")
        live[pane] = live.get(pane, {}) | agent
    picked = []
    for pane, member in live.items():
        name = str(member.get("name") or "")
        if not pane or pane in skip_panes or name.startswith(_FS.NAME_PREFIX):
            continue
        entry = registry.get(pane) or {}
        labels = member.get("labels") if isinstance(member.get("labels"), dict) else {}
        owner = entry.get("scheduler") or labels.get("hwf.scheduler")
        if owner is None and member.get("parent") and member.get("parent") in scheduler_panes:
            owner = scheduler
        named = bool(MEMBER_NAME.fullmatch(name))
        label = str(member.get("label") or labels.get("hwf.title") or "")
        pane_iid = (
            _extract_issue_num(entry.get("issue"))
            or (str(labels.get("hwf.issue")) if str(labels.get("hwf.issue") or "").isdigit() else None)
            or _extract_issue_num(label)
        )
        if not named and pane_iid is None and (owner == scheduler or (owner is None and label)):
            pane_iid = _extract_issue_num(get_tab_labels().get(str(member.get("tab_id") or "")))
        this_issue = name.startswith(f"i{iid}-") if named else (pane_iid == iid)
        if owner != scheduler:
            if owner is None and named and this_issue and member.get("tab_id") in tabs:
                pass
            elif owner is None and _is_orphan_member_shell(
                member, iid, scheduler_workspaces, tabs, get_tab_labels()
            ):
                picked.append(member | {"name": label})
                continue
            else:
                continue
        if only_issue and not this_issue and (named or pane_iid is not None):
            continue
        reason = ""
        if not named:
            profile = str(entry.get("profile") or labels.get("hwf.role") or "")
            if (
                name
                or not profile
                or not label.startswith(f"{profile}-")
                or pane_iid is None
            ):
                reason = "登记终端的当前身份无法确认"
            elif member.get("agent") and member.get("agent_status") not in ("idle", "done", "finished"):
                reason = "无名 Agent 尚未结束或状态不明"
            elif only_issue and not this_issue:
                reason = "无法确定登记终端属于本次 issue"
        if reason:
            if problems is None:
                raise WrapupError(f"{pane}：{reason}")
            problems.append(f"{pane}：{reason}，保留并核实后重跑")
            continue
        picked.append(member | {"name": name or label})
    return picked


def close_members(members: Sequence[dict[str, Any]], dry_run: bool) -> Members:
    result = Members()
    self_tid = HR.current_terminal_id()
    to_close = []
    for member in members:
        pid = str(member.get("pane_id") or "")
        name = str(member.get("name") or "")
        label = f"{name} / {pid}"
        if not pid or pid == self_tid or name.startswith(_FS.NAME_PREFIX):
            result.kept.append(f"{label}（调度者自身，保留）")
            continue
        to_close.append(member)
    if dry_run:
        result.closed = [f"{m.get('name')} / {m['pane_id']}" for m in to_close]
        return result
    for member in to_close:
        try:
            close_terminal(str(member["pane_id"]))
        except RuntimeError as error:
            result.problems.append(f"{member.get('name')} / {member['pane_id']} 关闭失败：{error}")
    targets = {str(m["pane_id"]) for m in to_close}
    deadline = time.time() + CLOSE_WAIT_S
    still: set[str] = set()
    while targets:
        alive_terms = {str(t.get("pane_id") or "") for t in list_terminals(all_states=False)}
        still = targets & alive_terms
        if not still or time.time() >= deadline:
            break
        time.sleep(0.5)
    for member in to_close:
        pid = str(member["pane_id"])
        label = f"{member.get('name')} / {pid}"
        if pid in still:
            if not any(label in p for p in result.problems):
                result.problems.append(f"{label} 关闭后回读仍在")
        else:
            result.closed.append(label)
    forget(str(m["pane_id"]) for m in to_close if str(m["pane_id"]) not in still)
    return result


def forget(panes: Any) -> None:
    gone = set(panes)
    if not gone:
        return
    data = _MS.read_registry()
    kept = {pane: entry for pane, entry in data.items() if pane not in gone}
    if len(kept) == len(data):
        return
    path = _MS.registry_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


# ---------- 第 3 步：worktree ----------

@dataclass
class Worktree:
    repo: str
    path: str
    branch: Optional[str]
    head: str
    keep: Optional[str] = None  # 保留原因；None 表示可以删除
    branch_note: str = ""
    bare: bool = False


def list_worktrees(repo: str) -> list[tuple[str, str, Optional[str], bool]]:
    result = git(repo, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        raise WrapupError(f"git worktree list 失败（{repo}）：{result.stderr.strip()}")
    found, path, head, branch, bare = [], "", "", None, False
    for line in result.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            path, head, branch, bare = line[len("worktree "):], "", None, False
        elif line == "bare":
            bare = True
        elif line.startswith("HEAD "):
            head = line[5:]
        elif line.startswith("branch "):
            branch = line[len("branch "):].removeprefix("refs/heads/")
        elif not line and path:
            found.append((os.path.realpath(path), head, branch, bare))
            path = ""
    return found


def _belongs_to_repo_tree(wt_repo: str, main_repo: Optional[str]) -> bool:
    if not main_repo:
        return False
    real_wt = os.path.realpath(wt_repo)
    real_main = os.path.realpath(main_repo)
    return real_wt == real_main or real_wt.startswith(real_main + os.sep)


def _load_task_state_text(main_repo: Optional[str], task: str) -> str:
    if not main_repo:
        return ""
    task_dir = Path(main_repo) / ".hwf/tmp" / task
    chunks: list[str] = []
    for fname in ("STATE.md", "STATE-history.md"):
        fpath = task_dir / fname
        if fpath.is_file():
            try:
                chunks.append(fpath.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return "\n".join(chunks)


def _recorded_in_state(
    wt_path: str,
    state_text: str,
    wt_repo: str = "",
    branches: Sequence[str] = (),
) -> bool:
    """跨仓库兄弟目录（如 drawing-board/issue-484-sync）在 STATE 登记了路径，或同时登记了仓库名与目录名/分支名时认领。"""
    if not state_text:
        return False
    real_wt = os.path.realpath(wt_path)
    p = Path(real_wt)
    tail = f"{p.parent.name}/{p.name}"
    if real_wt in state_text or wt_path in state_text or tail in state_text:
        return True
    repo_names = {n for n in (Path(wt_repo).name if wt_repo else "", p.parent.name) if n}
    if any(rn in state_text for rn in repo_names):
        if p.name in state_text or any(b and b in state_text for b in branches):
            return True
    return False


def _explicitly_listed_in_state(sub: Path, real_sub: str, state_text: str) -> bool:
    """检查 STATE.md / STATE-history.md 是否直接写出了该 worktree 路径或 `<仓库>/<目录>`。"""
    if not state_text:
        return False
    tail = f"{sub.parent.name}/{sub.name}"
    return real_sub in state_text or str(sub) in state_text or tail in state_text


def task_worktrees(task: str, main_repo: Optional[str] = None, iid: Optional[str] = None) -> list[Worktree]:
    """查找本任务的工作树：
    1. `<worktree 根>/<仓库>/<任务标识>` 及 `<任务标识>-<用途>`（精确边界，不误匹配 proj-470）；
    2. 在本任务 STATE.md / STATE-history.md 显式登记过路径的 worktree 目录；
    3. 归属主仓库树或已在 STATE.md 登记、目录名含精确单号边界（`issue-<编号>` / `*-<编号>-*` / `i<编号>-*`）的工作树；
    4. 嵌套在上述目录内的子 worktree（如基线存证目录）。
    """
    root = worktree_root()
    state_text = _load_task_state_text(main_repo, task)
    iid_token_re = re.compile(rf"(?:^|[-_])(?:issue-|i)?{re.escape(iid)}(?:$|[-_])", re.I) if iid else None
    task_candidates: list[tuple[str, bool]] = []
    seen_candidates: set[str] = set()
    if root.is_dir():
        for repo_dir in sorted(root.iterdir()):
            if not repo_dir.is_dir():
                continue
            for sub in sorted(repo_dir.iterdir()):
                if not sub.is_dir():
                    continue
                name = sub.name
                real_sub = os.path.realpath(sub)
                if real_sub in seen_candidates:
                    continue
                if name == task or name.startswith(f"{task}-"):
                    seen_candidates.add(real_sub)
                    task_candidates.append((real_sub, False))
                elif _explicitly_listed_in_state(sub, real_sub, state_text):
                    seen_candidates.add(real_sub)
                    task_candidates.append((real_sub, False))
                elif iid_token_re and iid_token_re.search(name):
                    seen_candidates.add(real_sub)
                    task_candidates.append((real_sub, True))

    accepted_tops: list[str] = []
    entries_by_top: list[tuple[str, str, list[tuple[str, str, Optional[str], bool]]]] = []
    for top, require_repo_match in task_candidates:
        try:
            entries = list_worktrees(top)
        except WrapupError as error:
            print(f"跳过不是 git worktree 的目录 {top}：{error}")
            continue
        wt_repo = entries[0][0]  # git worktree list 第一项总是主工作树
        top_branches = [b for p_entry, _h, b, _bare in entries if b and (p_entry == top or p_entry.startswith(top + os.sep))]
        if require_repo_match and not (
            _belongs_to_repo_tree(wt_repo, main_repo)
            or _recorded_in_state(top, state_text, wt_repo, top_branches)
        ):
            continue
        accepted_tops.append(top)
        entries_by_top.append((top, wt_repo, entries))

    found: dict[str, Worktree] = {}
    for _, wt_repo, entries in entries_by_top:
        for path, head, branch, bare in entries:
            if path not in found and any(path == t or path.startswith(t + os.sep) for t in accepted_tops):
                found[path] = Worktree(wt_repo, path, branch, head, bare=bare)
    picked = list(found.values())
    # 先删里层：外层 worktree remove 会连带删掉目录，里层的 git 登记就成了悬空记录
    picked.sort(key=lambda w: w.path.count(os.sep), reverse=True)
    return picked


def describe_branch(wt: Worktree) -> None:
    if wt.bare:
        return
    if not wt.branch:
        wt.branch_note = f"{wt.path}：游离 HEAD {wt.head[:10]}，无分支"
        return
    upstream = git(wt.path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode != 0:
        # 没设上游不等于没推送：推送时没加 -u 也常见，看远端分支里有没有当前 HEAD
        remote = git(wt.path, "branch", "-r", "--contains", "HEAD", "--format=%(refname:short)").stdout.split()
        wt.branch_note = (f"{wt.branch}：未设上游，HEAD 已在 {'、'.join(remote[:3])}" if remote
                          else f"{wt.branch}：未推送（远端分支里都没有当前 HEAD）")
        return
    ahead = git(wt.path, "rev-list", "--count", "@{u}..HEAD").stdout.strip() or "?"
    wt.branch_note = (f"{wt.branch}：已推送 {upstream.stdout.strip()}" if ahead == "0"
                      else f"{wt.branch}：有 {ahead} 个提交未推送到 {upstream.stdout.strip()}")


def shipped(path: str, ref: str) -> bool:
    """HEAD 是 ref 的祖先，或 HEAD 独有的提交都能在 ref 里按内容（patch-id）找到——cherry-pick 进去的也算。"""
    if git(path, "merge-base", "--is-ancestor", "HEAD", ref).returncode == 0:
        return True
    cherry = git(path, "cherry", ref, "HEAD")
    return cherry.returncode == 0 and not any(line.startswith("+") for line in cherry.stdout.splitlines())


def saved_ref(path: str, release: str) -> Optional[str]:
    """返回保存了 HEAD 的远端分支：先认 release/main/develop/master（含按内容 cherry-pick 进去的），再认任意远端分支。"""
    refs = ([release] if release else []) + ["main", "develop", "master"]
    seen: set[str] = set()
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        if shipped(path, f"origin/{ref}"):
            return f"origin/{ref}"
    remote = git(path, "branch", "-r", "--contains", "HEAD", "--format=%(refname:short)").stdout.split()
    # origin/HEAD 的 short 名是 "origin"，它只是指向别的分支，不单独算
    remote = [r for r in remote if r.startswith("origin/") and not r.endswith("/HEAD")]
    return remote[0] if remote else None


def unsaved_reason(path: str) -> Optional[str]:
    """工作区内容和 HEAD 一致、没有未跟踪文件、暂存区里的内容也都在历史里，才算没有未保存的东西。"""
    tracked = git(path, "diff", "--quiet", "HEAD")
    if tracked.returncode == 1:
        return "有未提交改动"
    if tracked.returncode != 0:
        return f"git diff 失败：{tracked.stderr.strip()}"
    if git(path, "ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory").stdout.strip():
        return "有未跟踪文件"
    # 只有暂存区和 HEAD 不同（例如把旧版本 checkout 进暂存区后工作区又改回）时，暂存的版本若在该文件历史里就不是独有内容
    for line in git(path, "diff", "--cached", "--raw", "--no-abbrev").stdout.splitlines():
        meta, _, name = line.partition("\t")
        fields = meta.split()
        blob = fields[3] if len(fields) > 3 else ""
        if not blob or set(blob) == {"0"}:
            continue
        if blob not in git(path, "log", "--raw", "--no-abbrev", "--format=", "--", name).stdout:
            return "暂存区有未提交的内容"
    return None

def judge_worktrees(worktrees: Sequence[Worktree], release: str, panes: Sequence[dict[str, Any]],
                    services_ok: bool) -> list[str]:
    problems = []
    fetched: dict[str, bool] = {}
    for wt in worktrees:
        if wt.repo not in fetched:
            fetched[wt.repo] = git(wt.repo, "fetch", "--quiet", "origin").returncode == 0
            if not fetched[wt.repo]:
                problems.append(f"git fetch origin 失败（{wt.repo}），无法判断 worktree 能否删除")
        describe_branch(wt)
        if wt.bare:
            wt.keep = "是裸仓库，不是 worktree，脚本不处理"
            continue
        users = [p.get("pane_id") for p in panes
                 if any(str(p.get(k) or "") and (os.path.realpath(str(p[k])) == wt.path
                                                 or os.path.realpath(str(p[k])).startswith(wt.path + os.sep))
                        for k in ("cwd", "foreground_cwd"))]
        if not services_ok:
            wt.keep = "测试服务没关干净，先不删"
        elif not fetched[wt.repo]:
            wt.keep = "取不到远端分支，无法核对代码是否已保存到远端"
        elif reason := unsaved_reason(wt.path):
            wt.keep = reason
        elif not saved_ref(wt.path, release):
            checked_refs = f"origin/{release}、origin/main" if release else "origin/main"
            wt.keep = f"HEAD {wt.head[:10]} 不在任何远端分支里（按内容比对 {checked_refs} 也没有）"
        elif users:
            wt.keep = f"还有 pane 在用：{', '.join(map(str, users))}"
    return problems


def remove_worktrees(worktrees: Sequence[Worktree]) -> tuple[list[str], list[str]]:
    removed, problems = [], []
    for wt in worktrees:
        if wt.keep:
            continue
        result = git(wt.repo, "worktree", "remove", "--force", wt.path)
        if result.returncode != 0:
            problems.append(f"{wt.path} 删除失败：{result.stderr.strip()}")
            wt.keep = "删除失败"
    for repo in {wt.repo for wt in worktrees}:
        git(repo, "worktree", "prune")
        listed = {entry[0] for entry in list_worktrees(repo)}
        for wt in worktrees:
            if wt.repo != repo or wt.keep:
                continue
            if wt.path in listed or Path(wt.path).exists():
                problems.append(f"{wt.path} 删除后回读仍在")
                wt.keep = "删除后回读仍在"
            else:
                removed.append(wt.path)
    return removed, problems


# ---------- 第 5、6 步：回执、STATE、INDEX ----------

def receipt_text(services: Services, members: Members, removed: Sequence[str], worktrees: Sequence[Worktree],
                 accounts: str, dry_run: bool = False) -> str:
    closed = "将关闭 {}" if dry_run else "已关闭 {}；agent list 回读已无这些成员"
    member_line = closed.format("、".join(members.closed)) if members.closed else "本交付没有在运行的成员"
    if members.kept:
        member_line += f"；保留 {'、'.join(members.kept)}"
    if members.problems:
        member_line += f"；**残留**：{'；'.join(members.problems)}"
    kept = [f"{wt.path}（{wt.keep}）" for wt in worktrees if wt.keep]
    branches = [wt.branch_note for wt in worktrees if wt.branch_note]
    return "\n".join([
        "**收尾回执**（wrapup.py 生成）",
        f"- 测试服务：{services.summary}",
        f"- 成员：{member_line}",
        f"- worktree：{'将删除' if dry_run else '已删除'} {'、'.join(removed) or '无'}；保留 {'、'.join(kept) or '无'}",
        f"- 分支：{'；'.join(branches) or '本任务没有 worktree 分支'}",
        f"- 测试账号：{accounts}",
    ])


def post_note(issue: Issue, body: str) -> str:
    """发一条评论并回读，返回评论链接。"""
    base = f"projects/{quote(issue.project, safe='')}/issues/{issue.iid}/notes"
    note = glab_api(issue.host, "POST", base, f"body={body}")
    note_id = note.get("id")
    if not note_id:
        raise WrapupError(f"发评论后没拿到评论编号：{note}")
    back = glab_api(issue.host, "GET", f"{base}/{note_id}")
    if str(back.get("body") or "").strip() != body.strip():
        raise WrapupError(f"评论回读内容不一致：{issue.url}#note_{note_id}")
    return f"{issue.url}#note_{note_id}"


_TOP_BLOCK_RE = re.compile(r"(<!--\s*hwf:top[^>]*-->)\n?(.*?)\n?(<!--\s*/hwf:top\s*-->)", re.S)
_TOP_OPEN = "<!-- hwf:top 本段只由 task-record.py 改 -->"
_TOP_CLOSE = "<!-- /hwf:top -->"
_TOP_FIELDS = ("通知模式", "当前阶段", "下一动作", "待用户事项", "最近用户通知")
_BODY_TOP_LINE_RE = re.compile(r"^-\s*(通知模式|当前阶段|下一动作|待用户事项|最近用户通知)[：:](.*)$")


def migrate_top_fields(text: str) -> dict[str, str]:
    """从没有 hwf:top 标记的 STATE 正文开头项目符号里回收顶栏字段（调度者手写 STATE 时常见，2026-12-04 #574）。"""
    fields: dict[str, str] = {}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("## ") or "hwf:top" in stripped:
            break
        match = _BODY_TOP_LINE_RE.match(stripped)
        if match and match.group(1) not in fields:
            fields[match.group(1)] = match.group(2).strip()
    return fields


def append_state(repo: str, task: str, body: str, link: str) -> None:
    path = Path(repo) / ".hwf/tmp" / task / "STATE.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## 收尾回执（{stamp}）\n\n{body}\n\n- 回执评论：{link}\n")


def update_state_top_closed(repo: str, task: str, status: str) -> bool:
    """收尾通过后同步改写 STATE.md 顶部 hwf:top 区块，清掉残留的待上线阶段与待用户事项。"""
    path = Path(repo) / ".hwf/tmp" / task / "STATE.md"
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    flat_status = " ".join(status.split())
    stage_val = f"已收尾：{flat_status}"
    if len(stage_val) > 80:
        stage_val = stage_val[:79] + "…"
    match = _TOP_BLOCK_RE.search(text)
    if not match:
        # 调度者手写的 STATE 没有顶栏标记（2026-12-04 #574）：从正文回收字段补建区块，不再静默跳过。
        fields = migrate_top_fields(text)
        fields.setdefault("通知模式", "免打扰（默认）")
        fields["当前阶段"] = stage_val
        fields["下一动作"] = "无"
        fields["待用户事项"] = "无"
        block = "\n".join([_TOP_OPEN, *(f"- {k}：{fields.get(k, '')}" for k in _TOP_FIELDS), _TOP_CLOSE])
        lines = text.splitlines(keepends=True)
        at = 1 if lines and lines[0].startswith("# ") else 0
        lines[at:at] = ["\n", block + "\n", "\n"]
        updated = "".join(lines)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(path)
        return True
    open_tag, inner, close_tag = match.group(1), match.group(2), match.group(3)
    fields = {}
    extra_keys: list[str] = []
    for line in inner.splitlines():
        m = re.match(r"-\s*([^：]+)：(.*)", line)
        if not m:
            continue
        key = m.group(1).strip()
        fields[key] = m.group(2).strip()
        if key not in _TOP_FIELDS:
            extra_keys.append(key)
    fields["当前阶段"] = stage_val
    fields["下一动作"] = "无"
    fields["待用户事项"] = "无"
    ordered_keys = [*_TOP_FIELDS, *extra_keys]
    block = "\n".join([open_tag, *(f"- {k}：{fields.get(k, '')}" for k in ordered_keys), close_tag])
    updated = text[:match.start()] + block + text[match.end():]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(updated, encoding="utf-8")
    tmp.replace(path)
    return True


def write_index_status(repo: str, task: str, scheduler: str, status: str) -> None:
    path = Path(repo) / _FS.INDEX_RELATIVE
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cell = " " + status.replace("\n", " ").replace("|", "\\|") + " "
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        parts = _FS.index_cells(line)
        # 读的一侧（read_index）认 5 段，这里也得认：2026-11-15 #483 手写的行末尾少了「 |」，
        # 能找到负责人却改不了状态，收尾停在最后一步。
        if parts is None or len(parts) < 5 or _FS.task_of(parts) != task:
            continue
        if len(parts) == 5:
            parts.append("\n" if line.endswith("\n") else "")
        if scheduler not in _FS.scheduler_names(parts[3]):
            raise WrapupError(f"INDEX 里 {task} 的调度者不是 {scheduler}，不改")
        parts[4] = cell
        lines[i] = "|".join(parts)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(lines), encoding="utf-8")
        tmp.replace(path)
        return
    raise WrapupError(f"INDEX 里找不到 {task} 的行")


# ---------- 主流程 ----------

def wrapup(opts: argparse.Namespace) -> int:
    started_at = time.time()
    repo = os.path.realpath(opts.repo)
    issue = parse_issue(opts.issue)
    if not opts.status.strip().lower().startswith(_FS.TERMINAL_STATUS):
        raise WrapupError(f"--status 必须以 {'/'.join(_FS.TERMINAL_STATUS)} 开头：{opts.status}")
    scheduler = current_scheduler(opts.scheduler)
    opts.task = resolve_task_id(repo, opts.task, opts.issue)
    row = owner_row(repo, opts.task)
    if row.scheduler != scheduler:
        raise WrapupError(f"INDEX 里 {opts.task} 的调度者是 {row.scheduler or '（空）'}，不是 {scheduler}；只能收尾自己的任务")
    tag = "【预演】" if opts.dry_run else ""
    problems: list[str] = []
    requester = check_close_request(issue, opts.close_request) if opts.close_request else ""
    is_silent_cancel = bool(getattr(opts, "no_issue_note", False) and opts.status.strip().lower().startswith("cancelled"))
    if not is_silent_cancel:
        close_note_ids: list[int] = []
        if opts.close_request and (m_close := re.search(r"#note_(\d+)$", opts.close_request.strip())):
            close_note_ids.append(int(m_close.group(1)))
        unanswered = unanswered_user_note(issue, exclude_note_ids=close_note_ids)
        if unanswered is not None:
            uauthor = str((unanswered.get("author") or {}).get("username") or "user")
            raise WrapupError(
                f"未回复用户留言：{issue.url}#note_{unanswered['id']}（@{uauthor}）晚于最近一条实质回复，"
                "请先用 task-record.py note --kind answer 简短回复后再执行收尾"
            )

    worktrees = task_worktrees(opts.task, repo, issue.iid)
    paths = [wt.path for wt in worktrees if not wt.bare]
    print(f"{tag}本任务 worktree：{', '.join(paths) or '无'}")

    services = stop_services(paths, opts.port, opts.dry_run)
    print(services.output.rstrip())
    print(f"{tag}1. 测试服务：{services.summary}")
    if not services.ok:
        problems.append(f"测试服务：{services.summary}")

    agents = list_agents()
    siblings = [r for r in _FS.latest_rows(repo) if r.scheduler == scheduler and r.task != opts.task and r.open]
    skip = {p for p in (HR.current_terminal_id(),) if p}
    skip |= {str(a.get("pane_id")) for a in agents if a.get("name") == scheduler}
    registry = _MS.read_registry()
    selection_problems: list[str] = []
    initial_panes = list_terminals(all_states=True)
    picked = pick_members(scheduler, issue.iid, bool(siblings), agents, registry, skip,
                          initial_panes, selection_problems)
    members = close_members(picked, opts.dry_run)
    members.problems.extend(selection_problems)
    if not opts.dry_run:
        post_agents = list_agents()
        post_panes = list_terminals(all_states=False)
        alive_ids = {str(p.get("pane_id")) for p in post_panes} | {str(a.get("pane_id")) for a in post_agents}
        dead_registered = [pid for pid in _MS.read_registry() if pid not in alive_ids]
        forget(dead_registered)
        remaining = pick_members(scheduler, issue.iid, bool(siblings),
                                 post_agents, _MS.read_registry(), skip,
                                 post_panes, members.problems)
        for member in remaining:
            if not any(member["pane_id"] in kept for kept in members.kept):
                members.problems.append(f"{member['pane_id']}：团队登记复核发现残留成员")
    print(f"{tag}2. 成员：{'将关闭' if opts.dry_run else '已关闭'} {'、'.join(members.closed) or '无'}"
          + (f"；保留 {'、'.join(members.kept)}" if members.kept else "")
          + (f"（调度者还有未收尾任务 {', '.join(r.task for r in siblings)}，只关 i{issue.iid}-*）" if siblings else ""))
    problems += [f"成员：{p}" for p in members.problems]
    if members.closed and not opts.dry_run and (paths or opts.port):
        again = stop_services(paths, opts.port, False)
        print(again.output.rstrip())
        if not again.ok:
            services = again
            problems.append(f"成员退出后测试服务：{again.summary}")

    panes = list_terminals(all_states=False)
    if opts.dry_run:
        panes = [p for p in panes if p.get("pane_id") not in {m["pane_id"] for m in picked}]
    problems += judge_worktrees(worktrees, opts.release, panes, services.ok)
    if opts.dry_run:
        removed = [wt.path for wt in worktrees if not wt.keep]
    else:
        removed, failed = remove_worktrees(worktrees)
        problems += failed
    kept = [f"{wt.path}（{wt.keep}）" for wt in worktrees if wt.keep]
    print(f"{tag}3. worktree：{'将删除' if opts.dry_run else '已删除'} {'、'.join(removed) or '无'}；"
          f"保留 {'、'.join(kept) or '无'}")

    if opts.dry_run:
        accounts = "将执行 test-account.py release"
    else:
        released = run_script("test-account.py", "release", "--task", opts.task)
        try:
            count = len(json.loads(released.stdout).get("released") or [])
        except (ValueError, AttributeError):
            count = None
        # 回执发在 issue 里，只写个数，不写账号（手机号/邮箱）
        accounts = (f"已释放 {count} 个" if released.returncode == 0 and count is not None
                    else f"释放失败（test-account.py 退出码 {released.returncode}）")
        if released.returncode != 0 or count is None:
            problems.append(f"测试账号：{accounts}")
    print(f"{tag}4. 测试账号：{accounts}")

    body = receipt_text(services, members, removed, worktrees, accounts, opts.dry_run)
    if requester:
        body += (f"\n- issue：{'收尾未完成，先不关闭' if problems else '按 @' + requester + ' 的要求关闭'}"
                 f"（{opts.close_request.strip()}）")
    if problems:
        body += "\n- **收尾未完成**：" + "；".join(problems)
    print(f"{tag}5. 收尾回执：\n{body}")
    if opts.dry_run:
        if requester:
            print(f"{tag}6. 将按 @{requester} 的要求关闭 {issue.url}")
        print(f"{tag}7. 将把 INDEX 中 {opts.task} 的状态改为：{opts.status}")
        return 0
    silent_cancel = (
        getattr(opts, "no_issue_note", False)
        and opts.status.strip().lower().startswith("cancelled")
        and not requester
        and not problems
    )
    if silent_cancel:
        append_state(repo, opts.task, body, "（对话模式未开工取消，免发评论）")
        print("回执评论：已跳过（对话模式未开工取消，仅写入本地 STATE.md）")
    else:
        try:
            link = post_note(issue, body)
            print(f"回执评论：{link}")
            append_state(repo, opts.task, body, link)
        except (WrapupError, ValueError) as error:
            problems.append(f"回执：{error}")
            print(f"回执未发出：{error}", file=sys.stderr)
    if requester and not problems:
        try:
            close_issue(issue)
            print(f"6. 已按 @{requester} 的要求关闭 {issue.url}，回读 state=closed")
        except (WrapupError, ValueError) as error:
            problems.append(f"关闭 issue：{error}")
    if problems:
        print("收尾未完成，INDEX 未改。按 ~/.hwf/protocol/communication.md「需要用户确认」把残留告诉用户：\n- " + "\n- ".join(problems))
        return 1
    write_index_status(repo, opts.task, scheduler, opts.status)
    state_synced = update_state_top_closed(repo, opts.task, opts.status)
    if not siblings:
        # 仅释放本次收尾开始前的旧占座，让短任务收尾关单后无需苦等 10 分钟占座 TTL 即可被自动关闭 tab。
        scheduler_panes = {p for p in (HR.current_terminal_id(),) if p}
        scheduler_panes |= {str(a.get("pane_id")) for a in agents if a.get("name") == scheduler and a.get("pane_id")}
        for spane in scheduler_panes:
            try:
                _FS.release_claim(spane, only_before=started_at)
            except OSError:
                pass
    suffix = "（已同步更新 STATE.md 顶部状态）" if state_synced else ""
    print(f"7. INDEX 已改为：{opts.status}{suffix}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="主仓库路径（INDEX 与 STATE 所在）")
    parser.add_argument("--task", required=True, help="INDEX 里的任务标识，如 frontend-web-v1-478")
    parser.add_argument("--issue", required=True, help="发回执的 issue：发起 issue，没有则根 issue")
    parser.add_argument("--release", default="", help="根 issue 的汇总分支，如 release-470（未开工对话取消可省略）")
    parser.add_argument("--status", required=True, help="收尾后写进 INDEX 的状态，以 done/delivered/closed/cancelled 开头")
    parser.add_argument("--port", type=int, action="append", default=[], help="本交付用过、需要回读的端口，可重复")
    parser.add_argument("--scheduler", help="调度者登记名；默认取当前 pane 上的调度者")
    parser.add_argument("--close-request", help="用户明确要求关闭 issue 的那条评论链接；给了才在收尾全部通过后关闭 --issue，"
                                                "不给就不关")
    parser.add_argument("--no-issue-note", action="store_true",
                        help="对话模式未开工且用户已主动关单取消（无残留）时跳过发 issue 收尾评论，只写本地 STATE 与 INDEX")
    parser.add_argument("--dry-run", action="store_true", help="只打印将做什么，不做任何改动")
    opts = parser.parse_args(argv)
    try:
        return wrapup(opts)
    except (WrapupError, RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f"wrapup failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
