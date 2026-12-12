#!/usr/bin/env python3
"""调度者改任务记录、给用户发评论的唯一入口：格式和通知规则由脚本保证，不靠调度者记。

    task-record.py index-add --repo <主仓库> --task <任务标识> --input <输入原文> [--status in-progress] [--queued]
    task-record.py index-set --repo <主仓库> --task <任务标识> --status <状态>
    task-record.py state-set     --repo <主仓库> --task <任务标识> --field <字段> --value <内容>
    task-record.py state-compact --repo <主仓库> --task <任务标识> [--max-lines 220] [--keep-sections 6] [--keep-bullets 25]
    task-record.py note          --repo <主仓库> --task <任务标识> --issue <issue URL> --kind <类别> --body-file <文件> [--will …]
    task-record.py preflight --will <动作>...
    task-record.py card-check --file <arch 判定落盘文件>
    task-record.py release-check --repo <仓库路径> --release <release-根编号> [--base origin/main] [--develop origin/develop] --commit <步骤源SHA>... [--no-fetch]
    task-record.py progress  --repo <主仓库> --task <任务标识> [--issue <根 issue URL> --steps-file <步骤 JSON>]
    task-record.py split-plan --repo <主仓库> --task <任务标识> --issue <根 issue URL> --plan-file <拆解 JSON> [--no-sync]
    task-record.py brief-html (--repo <主仓库> --task <任务标识> | --state <STATE.md路径>) [--out <输出路径>] [--open]

为什么有它：
- 2026-11-15 #483：调度者手写 INDEX 行没加反引号，收件箱找不到负责人，用户的回复晚到约 7 分钟。
- 同一天 #483：免打扰模式下仍单独发了 4 条阶段进度评论，每条都转成一条飞书消息。
- 同一天 #483：先问用户「同意合并吗」，用户同意后才发现本账号没有 main 的合并权限，白跑一轮。
- 2026-11-21 #484：前端 main MR 标题写成 `fix: #484 …` 命中 GitLab 自动关单规则，用户点合并瞬间把仍有后续步骤的发起 issue 误关了。

INDEX：index-add 追加本调度者的一行（接手别人的任务也是追加，最后一行是现在的负责人）；--queued 追加调度者列留空的
排队行。index-set 只改本调度者自己那行的状态；收尾状态（done/delivered/closed/cancelled）只能由 wrapup.py 写。

STATE 顶部：state-set 维护 STATE.md 开头 `<!-- hwf:top -->` 标记之间的固定字段（见 TOP_FIELDS），其余内容不动。

评论：note 按 STATE 顶部的通知模式决定发不发，并在评论末尾附隐藏标记 `<!-- hwf-kind:<类别> -->` 供飞书秘书识别。
免打扰下 stage（阶段进度）不发，退出码 3，内容只写 STATE；answer（实质答复）会核对原 issue 水位，若上一条面向用户的回复之后无新用户留言同样按退出码 3 拦下（防止拿 answer 播报中间进度）；step-done（步骤汇总）与 record（登记或存档）只写 GitLab 留档备查，
不推送飞书私聊、也不覆盖 STATE「最近用户通知」；只有 todo、risk、answer、delivery-done 会推送飞书私聊并更新「最近用户通知」（详尽模式全推）。
step-done、delivery-done（及宣告最终验收通过的交卷评论）必须在 <details> 折叠区外附「验收标准逐条对账表」
（| 验收项 | 结果 | 录屏与时间段（或免录说明） |），逐条带 ![说明](/uploads/...mp4)、起止时间段与
https://<域名>/-/project/<数字ID>/uploads/... 直链（纯单测或用户同意免测项写明原因与证据），缺表、折叠藏证、跳号或仅贴截图均按退出码 3 拦下。
todo（要用户处理或授权）必须用 --will 写明用户同意后本账号要做的动作，脚本先自查做不做得了：
    --will merge=<MR URL>   --will push=<项目 URL>@<分支>   --will tag=<项目 URL>@<tag 名>   --will none（只需要用户自己做）
有一项做不了就不发，改成请用户来做；查不出来的在评论末尾注明。正文和已发过的完全一样时不发。
发出后回读，并把记录写进 <任务目录>/notes.jsonl。

退出码：0 成功；1 失败；2 参数错误；3 按规则没发（免打扰拦下、重复、自查不通过）。

card-check：按 ~/.hwf/PROTOCOL.md 门槛 1 核对需求理解卡/验收卡（现状带 file:line、历史与坑不为空、验收条件每条写了证据、验收前提不为空）。
2026-11-15 用户同意：编码前对项目了解不够、验收太粗；只写进协议的要求聊几句就忘，所以由脚本拦。缺项时退出码 3。

progress：根 issue 描述顶部的「进度」维护区只由它写。2026-11-19 #484：进度区手写了 7 小时没更新，代码还没进
release-484 就打了勾，单项里塞满分支、流水线和验收细节，用户看不出现在做到哪、在等谁。所以：
- 「现在 / 下一步 / 等你处理」三行直接取 STATE 顶部；state-set 改这三项时自动刷新 issue 描述，不用另记。
- 勾不勾由脚本核对：步骤的 commits 全部是对应项目 release-<根编号> 的祖先才打勾，调度者不能手勾。
- 步骤标题限 80 字、三行各限 150 字；细节、证据写评论。用户原文和「上线清单」原样保留，写完回读。
步骤 JSON：{"steps": [{"title": "接口接入", "blocked_by": [1], "child": 12,
            "commits": [{"project": "frontend/web-v1", "sha": "<提交>"}]}]}
第一次带 --issue 与 --steps-file，存到 <任务目录>/progress.json；步骤变了（新增、拆分、汇总了新提交）再带 --steps-file。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
from fnmatch import fnmatch
import hashlib
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parent


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_WR = _load("wrapup", "wrapup.py")
_FS = _WR._FS
_JC = _load("jev_client", "jev_client.py")
_JG = _load("jev_gates", "jev_gates.py")
_GP = _load("gitlab_projects", "gitlab_projects.py")

SECRET_TOKEN_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\bglpat-[A-Za-z0-9_-]{20,}\b"
    r"|\bsk-(?:proj-|live-)?[A-Za-z0-9_-]{20,}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{20,}\b"
)
JEV_NOTE_SECRET_PROB = 0.75
JEV_NOTE_CONCLUSION_PROB = 0.85
LONG_OUTER_NOTE_CHARS = 350

EXIT_OK, EXIT_ERROR, EXIT_HELD = 0, 1, 3
QUIET, VERBOSE = "免打扰", "详尽"
TOP_OPEN = "<!-- hwf:top 本段只由 task-record.py 改 -->"
TOP_CLOSE = "<!-- /hwf:top -->"
TOP_FIELDS = ("通知模式", "当前阶段", "下一动作", "待用户事项", "最近用户通知")
AUTO_COMPACT_LINES = 220
AUTO_COMPACT_BYTES = 28_000
DEFAULT_KEEP_SECTIONS = 6
DEFAULT_KEEP_BULLETS = 25
PINNED_SECTION_KEYWORDS = (
    "来源", "授权", "基线", "关键决定", "需求", "理解卡", "接口约定", "步骤", "依赖", "验收口径", "待定清单", "上线清单",
)
LOG_SECTION_KEYWORDS = ("成员", "收取", "过程", "流水", "记录", "日志", "轮次", "交接")
ARCHIVE_HINT_RE = re.compile(r"^>\s*早期累计\s*(\d+)\s*条历史记录已无损归档至同目录\s*`?STATE-history\.md`?\s*$")
# 这三项会原样显示在根 issue 进度区，必须短到一眼看完（2026-11-19 #484）。
PROGRESS_FIELDS = {"当前阶段": "现在", "下一动作": "下一步", "待用户事项": "等你处理"}
NOW_LIMIT, TITLE_LIMIT = 150, 80
AREA_OPEN = "<!-- hwf:start 以下由交付流程维护 -->"
AREA_CLOSE = "<!-- hwf:end -->"
AREA = re.compile(r"<!-- hwf:start[^>]*-->.*?<!-- hwf:end -->\n*", re.S)
EMPTY_RELEASE = "## 上线清单\n| 仓库 | release 分支 | 改了什么 | 有没有数据库改动 |\n| --- | --- | --- | --- |"
LEGACY_MODE = re.compile(r"通知模式[:：]\s*(免打扰|详尽)")
# 免打扰下 stage 只记 STATE 不发 GitLab；step-done 与 record 仅在 GitLab 留档备查，只有 QUIET_NOTIFY_KINDS 会推飞书私聊。
KINDS = {"todo": "用户待办", "risk": "新风险", "answer": "实质答复", "step-done": "步骤完成",
         "delivery-done": "整项交付完成", "stage": "阶段进度", "record": "登记或存档"}
QUIET_NOTIFY_KINDS = frozenset({"todo", "risk", "answer", "delivery-done"})
KIND_TAG = re.compile(r"\s*<!--\s*hwf-kind:([a-z-]+)\s*-->\s*")
DEVELOPER = 30
MR_URL = re.compile(r"https?://(?P<host>[^/]+)/(?P<project>.+?)/-/merge_requests/(?P<iid>\d+)")
PROJECT_REF = re.compile(r"https?://(?P<host>[^/]+)/(?P<project>[^@]+?)/?@(?P<ref>.+)")


class RecordError(RuntimeError):
    pass


# ---------- INDEX ----------

def scheduler_of(explicit: Optional[str]) -> tuple[str, str]:
    """本调度者的（登记名，pane）。"""
    name = _WR.current_scheduler(explicit)
    agents = _WR.list_agents()
    pane = next((str(a.get("pane_id") or "") for a in agents if a.get("name") == name), "")
    if not pane:
        raise RecordError(f"herdr 里找不到调度者 {name} 的 pane")
    return name, pane


def cell(text: str) -> str:
    return text.replace("\r", "").replace("\n", "\\n").replace("|", "\\|").strip()


def index_add(repo: str, task: str, text: str, status: str, queued: bool, scheduler: Optional[str]) -> str:
    if not _FS.TASK_ID.fullmatch(task):
        raise RecordError(f"任务标识不合规：{task}")
    if _FS.IndexRow(task, "", status).open is False:
        raise RecordError("收尾状态只能由 wrapup.py 写")
    owner = "" if queued else "`{}` / `{}`".format(*scheduler_of(scheduler))
    path = Path(repo) / _FS.INDEX_RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / "INDEX.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = [row for row in _FS.read_index(repo) if row.task == task]
        if rows and not queued and owner.split("`")[1] == rows[-1].scheduler:
            raise RecordError(f"INDEX 里 {task} 已经记在你名下，改状态用 index-set")
        body = path.read_text(encoding="utf-8") if path.exists() else \
            "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
        line = f"| `{task}` | {cell(text)} | {owner} | {cell(status)} |\n"
        path.write_text(body + ("" if body.endswith("\n") else "\n") + line, encoding="utf-8")
    return line.strip()


def index_set(repo: str, task: str, status: str, scheduler: Optional[str]) -> None:
    if not _FS.IndexRow(task, "", status).open:
        raise RecordError("收尾状态只能由 wrapup.py 写")
    name = _WR.current_scheduler(scheduler)
    with (Path(repo) / _FS.INDEX_RELATIVE.parent / "INDEX.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _WR.write_index_status(repo, task, name, status)


def normalize_task_id(repo: str, task: str) -> str:
    """把裸编号（637 / #637 / issue-637）规范成 <项目路径横线化>-<编号>，与收件箱 default_task_id 保持一致。

    2026-12-04 #579 被建成 issue-579、2026-12-11 #634/#637 被建成纯数字 634/637：
    收件箱按 frontend-web-v1-<编号> 找任务目录与负责人失配，导致误判无负责人并双开调度。
    项目前缀取 origin 远端解析，解析不出就报错让调度者自己写全，不静默放行。
    """
    iid = _FS.bare_issue_iid(task)
    if not iid:
        return task
    res = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                         capture_output=True, text=True, timeout=30, check=False)
    if res.returncode != 0:
        raise RecordError(f"任务标识 {task} 缺项目前缀，且读不到 origin 远端来推断：{res.stderr.strip()}")
    try:
        _, project = _GP.parse_remote(res.stdout)
    except ValueError as exc:
        raise RecordError(f"任务标识 {task} 缺项目前缀，origin 远端解析失败：{exc}") from exc
    normalized = f"{project.replace('/', '-')}-{iid}"
    print(f"任务标识已规范化：{task} -> {normalized}", file=sys.stderr)
    return normalized


# ---------- STATE 顶部 ----------

def state_path(repo: str, task: str) -> Path:
    return Path(repo) / ".hwf/tmp" / task / "STATE.md"


def state_history_path(repo: str, task: str) -> Path:
    return Path(repo) / ".hwf/tmp" / task / "STATE-history.md"


def read_top(text: str) -> dict[str, str]:
    start, end = text.find(TOP_OPEN), text.find(TOP_CLOSE)
    if start < 0 or end < start:
        return {}
    fields = {}
    for line in text[start + len(TOP_OPEN):end].splitlines():
        match = re.match(r"- ([^：]+)：(.*)", line)
        if match:
            fields[match.group(1)] = match.group(2)
    return fields


def notify_mode(repo: str, task: str) -> str:
    """STATE 顶部的通知模式；没写按免打扰。脚本接管前的旧 STATE 认正文里第一处「通知模式：…」。"""
    path = state_path(repo, task)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    mode = read_top(text).get("通知模式", "")
    if not mode:
        legacy = LEGACY_MODE.search(text)
        mode = legacy.group(1) if legacy else QUIET
    return VERBOSE if mode.startswith(VERBOSE) else QUIET


_WAITING_STAGE_KEYWORDS = ("待上线", "等待用户", "等你处理")
_ISSUE_URL_IN_TEXT = re.compile(r"https?://[^\s)`'\"]+/-/(?:issues|work_items)/\d+")
_ORIGIN_ISSUE_LINE_RE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:发起\s*issue|根\s*issue)(?:\*\*)?[：:].*?(https?://[^\s)`'\"]+/-/(?:issues|work_items)/\d+)"
)
_TASK_IID_SUFFIX_RE = re.compile(r"-(\d+)$")
_EMPTY_WAIT_VALUES = frozenset({"", "无", "无。"})


def _pick_issue_url_for_task(urls: Sequence[str], task: str) -> Optional[str]:
    cleaned = [u.split("#", 1)[0] for u in urls if u]
    if not cleaned:
        return None
    m = _TASK_IID_SUFFIX_RE.search(task or "")
    if m:
        tail = f"/{m.group(1)}"
        for u in cleaned:
            if u.endswith(tail):
                return u
    return cleaned[0]


def _task_origin_issue_url(repo: str, task: str) -> Optional[str]:
    prog = progress_path(repo, task)
    if prog.is_file():
        try:
            url = str(json.loads(prog.read_text(encoding="utf-8")).get("issue") or "")
            if url:
                return url.split("#", 1)[0]
        except (OSError, ValueError):
            pass
    notes_log = state_path(repo, task).with_name("notes.jsonl")
    if notes_log.is_file():
        try:
            note_urls: list[str] = []
            for line in reversed(notes_log.read_text(encoding="utf-8").splitlines()):
                if line.strip():
                    url = str(json.loads(line).get("issue") or "")
                    if url:
                        note_urls.append(url)
            picked = _pick_issue_url_for_task(note_urls, task)
            if picked:
                return picked
        except (OSError, ValueError):
            pass
    st = state_path(repo, task)
    if st.is_file():
        try:
            text = st.read_text(encoding="utf-8")
            m = _ORIGIN_ISSUE_LINE_RE.search(text)
            if m:
                return m.group(1).split("#", 1)[0]
            picked = _pick_issue_url_for_task(_ISSUE_URL_IN_TEXT.findall(text), task)
            if picked:
                return picked
        except OSError:
            pass
    idx_path = Path(repo) / _FS.INDEX_RELATIVE
    if idx_path.is_file():
        try:
            prefix = f"| `{task}` |"
            matched_line = ""
            for line in idx_path.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith(prefix):
                    matched_line = line
            if matched_line:
                picked = _pick_issue_url_for_task(_ISSUE_URL_IN_TEXT.findall(matched_line), task)
                if picked:
                    return picked
        except OSError:
            pass
    return None


def _sync_issue_stage_best_effort(
    issue_url: Optional[str],
    target_stage: Optional[str],
    *,
    ensure_type: bool = True,
    remove_memo: bool = False,
    keep_existing_stage: bool = False,
    keep_waiting_stage: bool = True,
) -> Optional[list[str]]:
    if not issue_url or not target_stage:
        return None
    try:
        issue = _WR.parse_issue(issue_url)
    except _WR.WrapupError:
        return None
    return _WR.sync_stage_label(
        issue,
        target_stage,
        ensure_type=ensure_type,
        remove_memo=remove_memo,
        keep_existing_stage=keep_existing_stage,
        keep_waiting_stage=keep_waiting_stage,
    )


def _sync_stage_after_state_set(repo: str, task: str, field: str, fields: dict[str, str]) -> None:
    if field not in ("当前阶段", "待用户事项"):
        return
    in_delivery = _GP.task_in_delivery_mode(repo, task)
    stage_text = fields.get("当前阶段", "")
    wait_text = " ".join(fields.get("待用户事项", "").split())
    inferred_stage = _GP.infer_delivery_stage_from_text(stage_text)

    target: Optional[str] = None
    ensure_type = in_delivery
    remove_memo = in_delivery
    if field == "待用户事项":
        if wait_text not in _EMPTY_WAIT_VALUES:
            # 已进入待上线或终态/对话态时，不把待上线覆写成等你处理，也不误标纯对话单。
            if inferred_stage == _GP.READY_TO_SHIP_LABEL or (
                stage_text and _GP._NON_STAGE_SYNC_RE.search(stage_text)
            ):
                return
            if in_delivery:
                target = _GP.WAITING_LABEL
        elif in_delivery and inferred_stage:
            target = inferred_stage
    elif field == "当前阶段":
        if not in_delivery or not inferred_stage:
            return
        # 仍有待用户事项时保留等你处理，除非阶段已明确进入待上线或等你处理本身。
        if wait_text not in _EMPTY_WAIT_VALUES and inferred_stage not in (
            _GP.READY_TO_SHIP_LABEL,
            _GP.WAITING_LABEL,
        ):
            return
        target = inferred_stage

    if target is None:
        return
    _sync_issue_stage_best_effort(
        _task_origin_issue_url(repo, task),
        target,
        ensure_type=ensure_type,
        remove_memo=remove_memo,
    )


def check_waiting_unanswered_note(repo: str, task: str, field: str, value: str) -> Optional[str]:
    """将任务设为等待用户或待上线前，核对原工单是否存在晚于最近实质回复的未答用户留言。"""
    clean = " ".join(value.split())
    entering_wait = (
        (field == "待用户事项" and clean not in ("", "无", "无。"))
        or (field == "当前阶段" and any(k in clean for k in _WAITING_STAGE_KEYWORDS))
    )
    if not entering_wait:
        return None
    # 若本次待用户事项已经附了刚发出的 #note_ 链接，排除该条提示本身前后的误判，仍以远端水位为准。
    origin_url = _task_origin_issue_url(repo, task)
    if not origin_url:
        return None
    try:
        issue = _WR.parse_issue(origin_url)
        unanswered = _WR.unanswered_user_note(issue)
    except _WR.WrapupError:
        return None
    if unanswered is None:
        return None
    uauthor = str((unanswered.get("author") or {}).get("username") or "user")
    return (
        f"暂缓进入等待状态：{issue.url}#note_{unanswered['id']}（@{uauthor}）尚未得到实质回复，"
        "请先用 task-record.py note --kind answer（或对应 todo/delivery-done）回复后再更新等待状态"
    )


def state_set(repo: str, task: str, name: str, value: str) -> None:
    if name not in TOP_FIELDS:
        raise RecordError(f"STATE 顶部没有「{name}」这一项，可用：{'、'.join(TOP_FIELDS)}")
    value = " ".join(value.split())
    if name in PROGRESS_FIELDS and len(value) > NOW_LIMIT:
        raise RecordError(f"「{name}」会显示在 issue 进度区，限 {NOW_LIMIT} 字（现在 {len(value)} 字）：只写一句结论，细节写评论或 STATE 正文")
    if name == "通知模式" and not value.startswith((QUIET, VERBOSE)):
        raise RecordError(f"通知模式只能以「{QUIET}」或「{VERBOSE}」开头")
    path = state_path(repo, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else f"# {task} 调度记录\n"
    fields = read_top(text)
    if not fields:
        # 调度者手写的 STATE 没有顶栏标记时（2026-12-04 #574），先从正文项目符号回收既有字段再补建区块。
        fields = _WR.migrate_top_fields(text)
        legacy_mode = fields.get("通知模式", "")
        fields["通知模式"] = (VERBOSE if legacy_mode.startswith(VERBOSE)
                              else QUIET if legacy_mode else notify_mode(repo, task))
    fields[name] = value
    block = "\n".join([TOP_OPEN, *(f"- {key}：{fields.get(key, '')}" for key in TOP_FIELDS), TOP_CLOSE])
    start, end = text.find(TOP_OPEN), text.find(TOP_CLOSE)
    if start >= 0 and end > start:
        text = text[:start] + block + text[end + len(TOP_CLOSE):]
    else:
        head, _, rest = text.partition("\n") if text.startswith("# ") else ("", "", text)
        text = (head + "\n\n" if head else "") + block + "\n\n" + rest.lstrip("\n")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    if len(text.encode("utf-8")) > AUTO_COMPACT_BYTES or text.count("\n") + 1 > AUTO_COMPACT_LINES:
        state_compact(repo, task)
    if name in PROGRESS_FIELDS and progress_path(repo, task).exists():
        progress(repo, task)
    _sync_stage_after_state_set(repo, task, name, fields)


def _is_fence_line(line: str) -> Optional[str]:
    stripped = line.lstrip()
    if stripped.startswith("```"):
        return "```"
    if stripped.startswith("~~~"):
        return "~~~"
    return None


def _split_h2_sections(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """按顶层 `## ` 标题拆分 Markdown（忽略代码围栏内的 `#`）。"""
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_heading: Optional[str] = None
    current_body: list[str] = []
    fence: Optional[str] = None

    for line in text.splitlines():
        marker = _is_fence_line(line)
        if marker is not None:
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
        if fence is None and line.startswith("## ") and not line.startswith("### "):
            if current_heading is not None:
                sections.append((current_heading, current_body))
            current_heading = line
            current_body = []
            continue
        if current_heading is None:
            preamble.append(line)
        else:
            current_body.append(line)

    if current_heading is not None:
        sections.append((current_heading, current_body))
    return preamble, sections


def _is_pinned_section(heading: str) -> bool:
    title = heading.lstrip("#").strip()
    if any(k in title for k in LOG_SECTION_KEYWORDS) and not any(k in title for k in ("来源", "授权", "关键决定")):
        return False
    return any(k in title for k in PINNED_SECTION_KEYWORDS)


def _compact_section_bullets(heading: str, body_lines: list[str], keep_bullets: int) -> tuple[list[str], list[str]]:
    """裁剪单个流水章节内超长的顶层 `- ` 列表项，返回 (保留行, 归档行)。"""
    intro: list[str] = []
    blocks: list[list[str]] = []
    prev_archived = 0
    fence: Optional[str] = None
    started_blocks = False

    for line in body_lines:
        marker = _is_fence_line(line)
        if marker is not None:
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
        if not started_blocks and fence is None:
            m = ARCHIVE_HINT_RE.match(line.strip())
            if m:
                prev_archived += int(m.group(1))
                continue
            if line.startswith("- "):
                started_blocks = True
                blocks.append([line])
                continue
            # 遇到子标题 ### 则不按纯平铺列表裁剪，交由章节级归档处理
            if line.startswith("### "):
                return body_lines, []
            intro.append(line)
            continue
        if fence is None and line.startswith("- "):
            blocks.append([line])
        elif fence is None and line.startswith("### "):
            # 后续混合了 ### 子段落时保守不拆单条 bullet，防止打乱子标题归属
            return body_lines, []
        else:
            blocks[-1].append(line)

    if len(blocks) <= keep_bullets:
        if prev_archived > 0:
            restored_hint = f"> 早期累计 {prev_archived} 条历史记录已无损归档至同目录 `STATE-history.md`"
            kept_intro = [l for l in intro if l.strip()]
            out = ([""] if not kept_intro else [""] + kept_intro) + ["", restored_hint, ""]
            for blk in blocks:
                out.extend(blk)
            return out, []
        return body_lines, []

    cut = len(blocks) - keep_bullets
    archived_blocks = blocks[:cut]
    kept_blocks = blocks[cut:]
    total_archived = prev_archived + cut
    hint_line = f"> 早期累计 {total_archived} 条历史记录已无损归档至同目录 `STATE-history.md`"

    archived_lines = [heading, ""]
    for blk in archived_blocks:
        archived_lines.extend(blk)
    while archived_lines and not archived_lines[-1].strip():
        archived_lines.pop()

    clean_intro = [l for l in intro if l.strip()]
    new_body: list[str] = [""]
    if clean_intro:
        new_body.extend(clean_intro)
        new_body.append("")
    new_body.append(hint_line)
    new_body.append("")
    for blk in kept_blocks:
        new_body.extend(blk)
    return new_body, archived_lines


def state_compact(
    repo: str,
    task: str,
    max_lines: int = AUTO_COMPACT_LINES,
    keep_sections: int = DEFAULT_KEEP_SECTIONS,
    keep_bullets: int = DEFAULT_KEEP_BULLETS,
) -> dict[str, Any]:
    """将超长 STATE.md 的早期历史章节与单章节早期流水无损归档到同目录 STATE-history.md。"""
    path = state_path(repo, task)
    if not path.is_file():
        return {"compacted": False, "before_lines": 0, "after_lines": 0, "archived_chunks": 0}
    raw = path.read_text(encoding="utf-8")
    before_lines = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
    if before_lines <= max_lines and len(raw.encode("utf-8")) <= AUTO_COMPACT_BYTES:
        return {"compacted": False, "before_lines": before_lines, "after_lines": before_lines, "archived_chunks": 0}

    preamble, sections = _split_h2_sections(raw)
    if not sections:
        return {"compacted": False, "before_lines": before_lines, "after_lines": before_lines, "archived_chunks": 0}

    unpinned_indices = [idx for idx, (hdr, _) in enumerate(sections) if not _is_pinned_section(hdr)]
    to_archive_idx: set[int] = set()
    if len(unpinned_indices) > keep_sections:
        to_archive_idx = set(unpinned_indices[:-keep_sections])

    archived_chunks: list[str] = []
    kept_sections: list[tuple[str, list[str]]] = []

    for idx, (hdr, body) in enumerate(sections):
        if idx in to_archive_idx:
            chunk_lines = [hdr, *body]
            while chunk_lines and not chunk_lines[-1].strip():
                chunk_lines.pop()
            archived_chunks.append("\n".join(chunk_lines))
            continue
        if not _is_pinned_section(hdr):
            new_body, bullet_arch = _compact_section_bullets(hdr, body, keep_bullets)
            if bullet_arch:
                archived_chunks.append("\n".join(bullet_arch))
            kept_sections.append((hdr, new_body))
        else:
            kept_sections.append((hdr, body))

    if not archived_chunks:
        return {"compacted": False, "before_lines": before_lines, "after_lines": before_lines, "archived_chunks": 0}

    hist_path = state_history_path(repo, task)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    header = f"# {task} 调度历史归档（STATE-history.md）\n\n> 本文件由 `task-record.py` 自动从 `STATE.md` 无损迁入，供按需检索早期轮次证据。\n"
    existing_hist = hist_path.read_text(encoding="utf-8") if hist_path.is_file() else header
    batch_text = f"\n<!-- archived at {stamp} -->\n\n" + "\n\n".join(archived_chunks) + "\n"
    hist_tmp = hist_path.with_suffix(".tmp")
    hist_tmp.write_text(existing_hist.rstrip("\n") + "\n" + batch_text, encoding="utf-8")
    hist_tmp.replace(hist_path)

    # 在 preamble 末尾确保有一行指向 STATE-history.md 的说明（只加一次）
    history_pointer = "> 早期已封板阶段与成员过程流水已归档至同目录 `STATE-history.md`（按需检索，常规恢复无需通读）。"
    if "STATE-history.md" not in "\n".join(preamble):
        while preamble and not preamble[-1].strip():
            preamble.pop()
        preamble.extend(["", history_pointer, ""])

    rebuilt_lines: list[str] = list(preamble)
    if rebuilt_lines and rebuilt_lines[-1].strip():
        rebuilt_lines.append("")
    for hdr, body in kept_sections:
        rebuilt_lines.append(hdr)
        rebuilt_lines.extend(body)
        if rebuilt_lines and rebuilt_lines[-1].strip():
            rebuilt_lines.append("")
    new_text = "\n".join(rebuilt_lines).rstrip("\n") + "\n"
    after_lines = new_text.count("\n")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    tmp.replace(path)
    return {
        "compacted": True,
        "before_lines": before_lines,
        "after_lines": after_lines,
        "archived_chunks": len(archived_chunks),
        "history_path": str(hist_path),
    }


# ---------- 自查：同意之后本账号做不做得了 ----------

def api_get(host: str, path: str) -> Any:
    return _WR.glab_api(host, "GET", path)


def access_level(host: str, project: str) -> int:
    perms = api_get(host, f"projects/{quote(project, safe='')}").get("permissions") or {}
    return max(int((perms.get(key) or {}).get("access_level") or 0) for key in ("project_access", "group_access"))


def allowed(level: int, rules: Sequence[dict[str, Any]]) -> bool:
    return any(0 < int(rule.get("access_level") or 0) <= level for rule in rules)


def mr_closing_issues(host: str, project: str, iid: str) -> list[str]:
    """查询该 MR 合并进默认分支后会被 GitLab 自动关闭的未关 issue 列表。"""
    items = api_get(host, f"projects/{quote(project, safe='')}/merge_requests/{iid}/closes_issues") or []
    return [f"#{item['iid']}" for item in items if item.get("iid") is not None and item.get("state", "opened") != "closed"]


def autoclose_message(target: str, closing: Sequence[str]) -> str:
    return (f"{target} 合并后会自动关闭 {', '.join(closing)}（标题、描述或提交含 fix: #N / closes #N 等自动关单关键词）；"
            "请先用 glab mr update 改掉标题/描述（如写成「fix: 说明（关联 #N）」）并确认 closes_issues 为空后再发")


def body_autoclose_problems(body: str, checked_urls: set[str]) -> list[str]:
    """扫描评论正文里贴出的打开态 MR，拦截夹带自动关单毒丸的合并链接（含 --will none 与完成汇报）。"""
    seen = set(checked_urls)
    problems: list[str] = []
    for match in MR_URL.finditer(body):
        url = match.group(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            mr = api_get(match["host"], f"projects/{quote(match['project'], safe='')}/merge_requests/{match['iid']}")
            if mr.get("state") != "opened":
                continue
            closing = mr_closing_issues(match["host"], match["project"], match["iid"])
        except _WR.WrapupError:
            continue
        if closing:
            problems.append(autoclose_message(url, closing))
    return problems


def check(will: str) -> tuple[str, str]:
    """返回（ok / no / autoclose / unknown，给人看的一句话）。"""
    action, _, target = will.partition("=")
    if action == "merge":
        match = MR_URL.match(target)
        if not match:
            raise RecordError(f"--will merge= 后面要跟 MR 链接：{target}")
        mr = api_get(match["host"], f"projects/{quote(match['project'], safe='')}/merge_requests/{match['iid']}")
        if mr.get("state") != "opened":
            return "no", f"{target} 现在是 {mr.get('state')}，不用再合并"
        closing = mr_closing_issues(match["host"], match["project"], match["iid"])
        if closing:
            return "autoclose", autoclose_message(target, closing)
        if mr.get("has_conflicts"):
            return "no", f"{target} 有冲突，合并不了"
        if not (mr.get("user") or {}).get("can_merge"):
            return "no", f"本账号没有把 {target} 合并进 {mr.get('target_branch')} 的权限"
        return "ok", f"本账号可以合并 {target}"
    if action in ("push", "tag"):
        match = PROJECT_REF.match(target)
        if not match:
            raise RecordError(f"--will {action}= 后面要跟 <项目 URL>@<名字>：{target}")
        host, project, ref = match["host"], match["project"], match["ref"]
        base = f"projects/{quote(project, safe='')}"
        level = access_level(host, project)
        if level < DEVELOPER:
            return "no", f"本账号在 {project} 的权限不到 Developer，不能{'推送' if action == 'push' else '打 tag'}"
        try:
            if action == "push":
                rules = [api_get(host, f"{base}/protected_branches/{quote(ref, safe='')}")]
                key = "push_access_levels"
            else:
                rules = [r for r in api_get(host, f"{base}/protected_tags?per_page=100") if fnmatch(ref, r["name"])]
                key = "create_access_levels"
        except _WR.WrapupError as error:
            if action == "push" and "404" in str(error):
                return "ok", f"{project} 的 {ref} 分支没有保护，本账号可以推送"
            what = "分支" if action == "push" else "tag"
            return "unknown", f"读不到 {project} 的{what}保护规则，无法确认本账号能不能{'推送' if action == 'push' else '打'} {ref}"
        if rules and not all(allowed(level, rule.get(key) or []) for rule in rules):
            return "no", f"{project} 的 {ref} 受保护，本账号没有{'推送' if action == 'push' else '创建'}权限"
        return "ok", f"本账号可以在 {project} {'推送' if action == 'push' else '创建 tag'} {ref}"
    raise RecordError(f"--will 不认识的动作：{will}（可用 merge=、push=、tag=、none）")


def preflight(wills: Sequence[str]) -> list[tuple[str, str]]:
    return [check(will) for will in wills if will != "none"]


# ---------- 需求理解卡 ----------

CARD_FIELDS = ("复杂度判定", "先出方案", "防风险", "发布方式", "子单拆解", "理由", "依据", "现状", "历史与坑",
               "验收条件", "验收前提", "关键决定", "接口约定", "待澄清问题")
FIELD_LINE = re.compile(rf"^[#>*\s]*({'|'.join(CARD_FIELDS)})\**\s*(?:[:：]\s*\**\s*(.*))?$")
FILE_LINE = re.compile(r"[\w./-]+\.\w+:\d+")
ITEM = re.compile(r"^(?:[-*]|\d+[.、)])\s+")
EVIDENCE = re.compile(r"证据\**\s*[:：]\s*\**\s*\S")
RELEASE_MODE_HINT_RE = re.compile(r"(一起上线|共用|shared|分开上线|独立上线|independent)", re.IGNORECASE)


def card_sections(text: str) -> dict[str, str]:
    """按字段名切开 arch 的判定；字段名可以是「现状：…」一行，也可以是小标题或加粗。"""
    sections: dict[str, list[str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        match = FIELD_LINE.match(line)
        if match:
            current = match.group(1)
            sections[current] = [match.group(2) or ""]
        elif line.lstrip().startswith("#"):
            current = None
        elif current:
            sections[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def _card_acceptance_items(sections: dict[str, str]) -> list[str]:
    items: list[str] = []
    for line in sections.get("验收条件", "").splitlines():
        if ITEM.match(line):
            items.append(line)
        elif items and line.strip():
            items[-1] += "\n" + line
    return items


def card_check(text: str) -> list[str]:
    """返回缺项清单；空列表表示需求理解卡写全了。"""
    sections = card_sections(text)
    problems = []
    if not FILE_LINE.search(sections.get("现状", "")):
        problems.append("「现状」缺失或没有 file:line 依据")
    if not sections.get("历史与坑"):
        problems.append("「历史与坑」缺失或是空的（没有相关记录也要写明查了什么）")
    items = _card_acceptance_items(sections)
    if not items:
        problems.append("「验收条件」缺失或不是编号列表")
    for number, item in enumerate(items, 1):
        if not EVIDENCE.search(item):
            problems.append(f"验收条件第 {number} 条没写「证据：<怎么证明>」：{item.splitlines()[0][:60]}")
    if not sections.get("验收前提"):
        problems.append("「验收前提」缺失或是空的（都不需要也要写「无特殊前提」）")
    # 拆单验收卡若填了「发布方式」或「子单拆解」，必须明确写清一起上线还是分开上线（小单不写则不拦）
    if "发布方式" in sections or sections.get("子单拆解"):
        mode_text = sections.get("发布方式") or sections.get("子单拆解") or ""
        if not RELEASE_MODE_HINT_RE.search(mode_text):
            problems.append("拆单验收卡缺少明确的「发布方式」判定（须写明一起上线/shared 或分开上线/independent）")
    return problems


# ---------- 汇总分支完整性核对 ----------

def _rev_parse(repo: str, ref: str, kind: str = "commit") -> str:
    res = _WR.git(repo, "rev-parse", "--verify", f"{ref}^{{{kind}}}")
    if res.returncode != 0:
        raise RecordError(f"找不到 Git 引用 {ref}：{res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip()


def _resolve_release_ref(repo: str, release: str) -> str:
    if release.startswith(("origin/", "refs/")):
        return release
    if _WR.git(repo, "rev-parse", "--verify", f"origin/{release}^{{commit}}").returncode == 0:
        return f"origin/{release}"
    return release


def _all_release_commits_in_develop(repo: str, base_sha: str, release_sha: str, develop_sha: str) -> bool:
    """确认 base..release 的全部非合并提交均已通过 merge 或等价 patch-id cherry-pick 进入 develop。"""
    rel_list = _WR.git(repo, "rev-list", "--no-merges", f"{base_sha}..{release_sha}")
    if rel_list.returncode != 0 or not rel_list.stdout.strip():
        return False
    cherry = _WR.git(repo, "cherry", develop_sha, release_sha, base_sha)
    if cherry.returncode != 0:
        return False
    return not any(line.startswith("+ ") for line in cherry.stdout.splitlines())


def _file_patch_preserved_in_develop(
    repo: str, base_sha: str, release_sha: str, develop_sha: str, path: str
) -> bool:
    """核对 base..release 对单个文本文件的补丁在 develop 中无篡改保留（严格 3 行上下文反向应用通过）。"""
    numstat = _WR.git(repo, "diff", "--no-renames", "--numstat", base_sha, release_sha, "--", path)
    if numstat.returncode != 0:
        return False
    stat_lines = [line for line in numstat.stdout.splitlines() if line.strip()]
    if not stat_lines or stat_lines[0].startswith("-\t-\t"):
        return False
    ls_rel = _WR.git(repo, "ls-tree", release_sha, "--", path)
    ls_dev = _WR.git(repo, "ls-tree", develop_sha, "--", path)
    if ls_rel.returncode != 0 or ls_dev.returncode != 0:
        return False
    if not ls_rel.stdout.strip() or not ls_dev.stdout.strip():
        return False
    rel_mode = ls_rel.stdout.split()[0]
    dev_mode = ls_dev.stdout.split()[0]
    if rel_mode != dev_mode:
        return False
    patch_proc = subprocess.run(
        ["git", "-C", repo, "diff", "--no-renames", base_sha, release_sha, "--", path],
        capture_output=True,
    )
    if patch_proc.returncode != 0 or not patch_proc.stdout:
        return False
    blob_proc = subprocess.run(
        ["git", "-C", repo, "show", f"{develop_sha}:{path}"],
        capture_output=True,
    )
    if blob_proc.returncode != 0:
        return False
    with tempfile.TemporaryDirectory(prefix="hwf-relcheck-") as td:
        target = Path(td) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob_proc.stdout)
        if dev_mode == "100755":
            target.chmod(0o755)
        init_res = subprocess.run(["git", "-C", td, "init", "-q"], capture_output=True)
        if init_res.returncode != 0:
            return False
        apply_res = subprocess.run(
            ["git", "-C", td, "apply", "--reverse", "--check", "--whitespace=nowarn"],
            input=patch_proc.stdout,
            capture_output=True,
        )
        return apply_res.returncode == 0


RELEASE_IID_RE = re.compile(r"(?:^|/)release-(\d+)$")
REVIEW_PASS_LINE_RE = re.compile(r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*(?:常规评审通过|评审通过|通过)\s*(?:\*\*|`)*\s*[。！!]?\s*$")
REVIEW_FAIL_LINE_RE = re.compile(r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*(?:常规评审需修改|评审需修改|需修改)\s*(?:\*\*|`)*\s*[。！!]?\s*$")
_HEX_SHA_TOKEN_RE = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)
_TINY_MODE_RE = re.compile(r"(?:极简(?:模式|路径|短路径)|简单单免审|免(?:独立)?(?:代码)?评审)", re.IGNORECASE)
_EXEMPT_NEG_PREFIX_RE = re.compile(
    r"(?:不|禁|严禁|绝不|非|无需|未|不可|不得|取消|拒绝|并非|不是|切回|升级为?常规|改走常规|补(?:做|齐)?独立)[^，,。；;：\n]{0,8}$"
)
_EXEMPT_NEG_SUFFIX_RE = re.compile(r"^\s*[」』\"'`）)]?\s*(?:不适用|无效|禁|被拒|改走常规|改为常规)")
_UPGRADED_TO_STANDARD_RE = re.compile(r"(?:已?升级为?常规(?:交付|路径|流程)|已?改走常规(?:交付|路径)|已?切换?为?常规(?:交付|路径))")


# 剥离「无需/不用确认验收条件」类免确认子句，避免误把前面的「无需/不用」当成对后文「极简模式」的否定
_NO_CONFIRM_CLAUSE_RE = re.compile(
    r"(?:不|无需|不用|免|未)(?:再)?(?:需要?|用|必|要)?(?:等(?:待)?(?:用户)?|发)?(?:用户)?(?:再)?(?:确认|审批|验收卡|验收条件|验收清单)(?:验收(?:卡|条件|清单))?"
)


def _line_has_positive_match(line: str, pattern: re.Pattern[str]) -> bool:
    for m in pattern.finditer(line):
        clean_before = _NO_CONFIRM_CLAUSE_RE.sub(" ", line[:m.start()])
        prefix = clean_before[-20:]
        suffix = line[m.end():m.end() + 12]
        if _EXEMPT_NEG_PREFIX_RE.search(prefix):
            continue
        if _EXEMPT_NEG_SUFFIX_RE.search(suffix):
            continue
        return True
    return False


def _is_debug_or_tiny_exempt(
    state_text: str,
    outer_text: str = "",
    *,
    allow_tiny: bool = True,
) -> bool:
    """精准判定任务是否合法处于 debug 或极简免评审模式，防止否定句（如「不允许免评审」）误放行。"""
    combined = "\n".join(part for part in (state_text or "", outer_text or "") if part)
    if not combined.strip():
        return False
    for raw in combined.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _line_has_positive_match(line, DEBUG_ONLY_MODE_RE):
            return True
    if not allow_tiny:
        return False
    # 若 STATE 中明确记录已从极简升级回常规交付，则不再允许免评审豁免
    if _UPGRADED_TO_STANDARD_RE.search(state_text or ""):
        return False
    for raw in combined.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _line_has_positive_match(line, _TINY_MODE_RE):
            return True
    return False


def _scan_loop_summaries(task_dir: Path) -> list[dict[str, Any]]:
    """扫描任务目录下全部 dev-review-loop.py 产出的 summary.json，按完成时间升序返回。"""
    if not task_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for p in sorted(task_dir.glob("loop-*/run-*/summary.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        raw_ts = data.get("finished_at")
        ts = float(raw_ts) if isinstance(raw_ts, (int, float)) and raw_ts > 0 else mtime
        loop_dir_name = p.parent.parent.name
        inferred_tag = loop_dir_name[len("loop-"):] if loop_dir_name.startswith("loop-") else loop_dir_name
        records.append({
            "path": str(p),
            "outcome": str(data.get("outcome") or ""),
            "reason": str(data.get("reason") or ""),
            "final_sha": str(data.get("final_sha") or "").strip(),
            "review_rounds": int(data.get("review_rounds") or 0),
            "worktree": str(data.get("worktree") or "").strip(),
            "stage_tag": str(data.get("stage_tag") or inferred_tag),
            "base": str(data.get("base") or "").strip(),
            "ts": ts,
        })
    records.sort(key=lambda r: (r["ts"], r["path"]))
    return records


def _loop_group_key(rec: Mapping[str, Any]) -> str:
    wt = str(rec.get("worktree") or "").strip()
    if wt:
        return f"wt:{os.path.realpath(wt)}"
    tag = str(rec.get("stage_tag") or "").strip()
    # 兼容历史未记录 worktree 的 summary.json：按去掉 -rN / -yearly60-rN 尾缀的前缀归组
    base_tag = re.sub(r"(?:-[a-z0-9]+)?-r\d+$", "", tag, flags=re.IGNORECASE)
    return f"tag:{base_tag or tag or 'default'}"


def _sha_matches_any(sha: str, candidates: Sequence[str]) -> bool:
    if not sha:
        return False
    low = sha.lower()
    for c in candidates:
        clow = (c or "").lower()
        if not clow:
            continue
        if low == clow or low.startswith(clow) or clow.startswith(low):
            return True
    return False


def _git_try_rev_parse(repo: str, ref: str, kind: str = "commit") -> Optional[str]:
    res = _WR.git(repo, "rev-parse", "--verify", f"{ref}^{{{kind}}}")
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def _git_is_ancestor_any(repo: str, sha: str, targets: Sequence[str], extra_repos: Sequence[str] = ()) -> bool:
    repos = [r for r in (repo, *extra_repos) if r and Path(r).exists()]
    for r in repos:
        for t in targets:
            if not t:
                continue
            res = _WR.git(r, "merge-base", "--is-ancestor", sha, t)
            if res.returncode == 0:
                return True
    return False


def _extract_verified_commit_shas(repo: str, text: str) -> list[str]:
    """从评审稿正文中提取真实存在于当前仓库的 commit 完整 SHA（去重保序）。"""
    if not repo or not Path(repo).exists() or not text:
        return []
    seen_tokens: set[str] = set()
    resolved: list[str] = []
    seen_full: set[str] = set()
    for m in _HEX_SHA_TOKEN_RE.finditer(text):
        tok = m.group(1).lower()
        if tok in seen_tokens:
            continue
        seen_tokens.add(tok)
        # 避免把纯数字日期/长编号当成 commit，要求同时含数字与字母或长度 >= 8 且被 git rev-parse 证实
        if tok.isdigit() and len(tok) < 12:
            continue
        full = _git_try_rev_parse(repo, tok, "commit")
        if full and full not in seen_full:
            seen_full.add(full)
            resolved.append(full)
    return resolved


def _has_trusted_manual_reviewer(
    repo: Optional[str],
    task: Optional[str],
    issue_url: str = "",
    release: str = "",
) -> bool:
    """核验手工评审稿是否有独立评审流水兜底（防止调度者自写假评审稿过关）。

    - 若 role-ledger.jsonl 不存在或无本单任何记录（如纯单测或本地无流水环境），返回 True；
    - 若已有本单流水，必须存在至少一条独立 code-review/arch 记录（不与本单 dev 重合窗格/会话）。
    """
    inferred_url = issue_url
    if not inferred_url and release:
        m = RELEASE_IID_RE.search((release or "").strip())
        if m:
            inferred_url = f"https://local/issues/{m.group(1)}"
    ledger = _load_task_role_ledger(repo, task, inferred_url)
    if not ledger:
        return True
    dev_rows = [r for r in ledger if str(r.get("profile") or "") in DEV_ROLES]
    rev_rows = [r for r in ledger if str(r.get("profile") or "") in REVIEW_ROLES]
    if not rev_rows:
        return False
    if dev_rows and _overlap_desc(_identity_tokens(dev_rows), _identity_tokens(rev_rows)):
        return False
    return True


def _scan_manual_review_records(
    repo: Optional[str],
    task: Optional[str],
    task_dir: Path,
    *,
    issue_url: str = "",
    release: str = "",
) -> list[dict[str, Any]]:
    """扫描任务目录下独立手工代码评审稿（reviews/*.md 与根目录 code-review*/review-*.md），按 mtime 升序返回。"""
    if not task_dir.is_dir():
        return []
    candidates: list[Path] = []
    rev_dir = task_dir / "reviews"
    if rev_dir.is_dir():
        for p in sorted(rev_dir.iterdir()):
            if not p.is_file() or not p.name.endswith(".md") or p.name.endswith(".comment.md"):
                continue
            low = p.name.lower()
            if any(k in low for k in ("review", "cr-", "code-review")):
                candidates.append(p)
    for p in sorted(task_dir.iterdir()):
        if not p.is_file() or not p.name.endswith(".md") or p.name.endswith(".comment.md"):
            continue
        low = p.name.lower()
        if any(bad in low for bad in ("dispatch", "prompt", "ruling", "state", "acceptance", "test")):
            continue
        if low.startswith(("code-review", "review-", "cr-")):
            candidates.append(p)
    if not candidates:
        return []

    trusted = _has_trusted_manual_reviewer(repo, task, issue_url=issue_url, release=release)
    records: list[dict[str, Any]] = []
    for p in candidates:
        try:
            text = p.read_text(encoding="utf-8")
            mtime = p.stat().st_mtime
        except OSError:
            continue
        verdict: Optional[str] = None
        for raw in text.splitlines():
            line = raw.strip()
            if REVIEW_PASS_LINE_RE.match(line):
                verdict = "pass"
            elif REVIEW_FAIL_LINE_RE.match(line):
                verdict = "needs_fix"
        if verdict is None:
            continue
        shas = _extract_verified_commit_shas(repo or "", text) if repo else []
        records.append({
            "path": str(p),
            "verdict": verdict,
            "shas": shas,
            "ts": mtime,
            "trusted": trusted,
        })
    records.sort(key=lambda r: (r["ts"], r["path"]))
    return records


def _infer_task_dir_for_release(repo: str, release: str, task: Optional[str] = None, task_dir: Optional[str] = None) -> Optional[Path]:
    if task_dir:
        p = Path(task_dir).expanduser().resolve()
        return p if p.is_dir() else None
    if task:
        p = Path(repo) / ".hwf/tmp" / task
        return p if p.is_dir() else None
    m = RELEASE_IID_RE.search((release or "").strip())
    if not m:
        return None
    iid = m.group(1)
    tmp_root = Path(repo) / ".hwf/tmp"
    if not tmp_root.is_dir():
        return None
    matches = [
        d for d in sorted(tmp_root.iterdir())
        if d.is_dir() and d.name.endswith(f"-{iid}") and (
            any(d.glob("loop-*/run-*/summary.json"))
            or (d / "reviews").is_dir()
            or any(d.glob("code-review*.md"))
            or any(d.glob("review-*.md"))
        )
    ]
    return matches[0] if len(matches) == 1 else None


def release_review_approval_problems(
    repo: str,
    release: str,
    commits: Sequence[str],
    *,
    task: Optional[str] = None,
    task_dir: Optional[str] = None,
) -> list[str]:
    """核验待上线提交在闭环或可信独立手工评审记录中确实获得通过，防止未过审提交被合入 release / main。"""
    tdir = _infer_task_dir_for_release(repo, release, task=task, task_dir=task_dir)
    if tdir is None:
        return []
    resolved_task = task or tdir.name
    state_file = tdir / "STATE.md"
    if state_file.is_file():
        st = state_file.read_text(encoding="utf-8")
        child_tags = _load_related_child_issue_tags(repo, resolved_task)
        if _is_debug_or_tiny_exempt(st, allow_tiny=not child_tags):
            return []
    summaries = _scan_loop_summaries(tdir)
    manual_records = _scan_manual_review_records(repo, resolved_task, tdir, release=release)
    if not summaries and not manual_records:
        return []

    approved_records = [r for r in summaries if r["outcome"] == "approved" and r["review_rounds"] >= 1 and r["final_sha"]]
    approved_shas: list[str] = [r["final_sha"] for r in approved_records]
    for mr in manual_records:
        if mr["verdict"] == "pass" and mr["trusted"]:
            approved_shas.extend(mr["shas"])
    approved_trees = {t for sha in approved_shas if (t := _git_try_rev_parse(repo, sha, "tree"))}

    # 若仅有无 SHA 的旧手工评审稿且无闭环记录：通过时不阻断，最新判 needs_fix 时拦截
    if not summaries and not approved_shas:
        latest_m = manual_records[-1]
        if latest_m["verdict"] == "needs_fix":
            return [f"最新代码评审稿（{latest_m['path']}）结论为「需修改」，禁止合入 release 或提 main MR"]
        if latest_m["verdict"] == "pass" and not latest_m["trusted"]:
            return [f"手工代码评审稿（{latest_m['path']}）缺少独立评审角色流水记录，禁止绕过独立评审合入 release"]
        if latest_m["verdict"] == "pass" and not latest_m["shas"]:
            return []

    problems: list[str] = []
    for sha in commits:
        if _sha_matches_any(sha, approved_shas):
            continue
        commit_tree = _git_try_rev_parse(repo, sha, "tree")
        if commit_tree and commit_tree in approved_trees:
            continue
        # 找出针对该 SHA 的最近一次未过审记录，给出精确诊断
        matching = [r for r in summaries if _sha_matches_any(sha, [r["final_sha"]])]
        untrusted_manual = [
            mr for mr in manual_records
            if mr["verdict"] == "pass" and not mr["trusted"] and _sha_matches_any(sha, mr["shas"])
        ]
        if untrusted_manual:
            problems.append(
                f"待上线提交 {sha[:12]} 虽有手工评审稿（{untrusted_manual[-1]['path']}），但 role-ledger.jsonl 缺少独立评审角色记录，禁止合入 release"
            )
        elif matching:
            last = matching[-1]
            problems.append(
                f"待上线提交 {sha[:12]} 未通过独立代码评审（最近闭环结果：{last['outcome']}/{last['reason']}，"
                f"见 {last['path']}），禁止合入 release 或提 main MR"
            )
        else:
            ap_hint = ", ".join(s[:12] for s in dict.fromkeys(approved_shas)) if approved_shas else "无"
            problems.append(
                f"待上线提交 {sha[:12]} 没有任何通过独立代码评审（approved）的闭环或手工评审记录"
                f"（当前已过审 SHA：{ap_hint}），禁止跳过评审直接合入 release"
            )
    return problems


def release_check(repo: str, release: str, base: str, commits: Sequence[str],
                  develop: Optional[str] = None, fetch: bool = True,
                  task: Optional[str] = None, task_dir: Optional[str] = None) -> dict[str, Any]:
    """对照基准分支（origin/main）、已批准步骤提交与测试分支，核对汇总分支完整性与闭环评审通过状态。"""
    if not commits:
        raise RecordError("release-check 至少要给一个 --commit")
    if fetch:
        fetched = _WR.git(repo, "fetch", "--quiet", "origin")
        if fetched.returncode != 0:
            raise RecordError(f"git fetch origin 失败：{fetched.stderr.strip() or fetched.stdout.strip()}")
    release_ref = _resolve_release_ref(repo, release)
    base_sha = _rev_parse(repo, base)
    release_sha = _rev_parse(repo, release_ref)
    approved = [_rev_parse(repo, item) for item in commits]
    approved_set = set(approved)

    missing = [
        raw for raw, sha in zip(commits, approved)
        if _WR.git(repo, "merge-base", "--is-ancestor", sha, release_sha).returncode != 0
    ]
    rev_res = _WR.git(repo, "rev-list", "--no-merges", f"{base_sha}..{release_sha}", *(f"^{sha}" for sha in approved))
    if rev_res.returncode != 0:
        raise RecordError(f"git rev-list 失败：{rev_res.stderr.strip()}")
    foreign_commits = [line.strip() for line in rev_res.stdout.splitlines() if line.strip()]

    log_res = _WR.git(repo, "log", "--format=%H\t%P\t%s", f"{base_sha}..{release_sha}")
    if log_res.returncode != 0:
        raise RecordError(f"git log 失败：{log_res.stderr.strip()}")
    commits_in_release: list[str] = []
    foreign_merges: list[str] = []
    for raw_line in log_res.stdout.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t", 2)
        sha = parts[0]
        parents = parts[1].split() if len(parts) > 1 and parts[1] else []
        subject = parts[2] if len(parts) > 2 else ""
        commits_in_release.append(f"{sha[:12]} {subject}".strip())
        # 拦截将 develop 或其他未批准分支合入开发分支/汇总分支的合并提交。
        for extra_parent in parents[1:]:
            if extra_parent not in approved_set and \
                    _WR.git(repo, "merge-base", "--is-ancestor", extra_parent, base_sha).returncode != 0:
                foreign_merges.append(f"{sha[:12]}<-{extra_parent[:12]} ({subject})")

    unique_approved = list(dict.fromkeys(approved))
    release_tree = _rev_parse(repo, release_sha, "tree")
    same_tree = len(unique_approved) == 1 and _rev_parse(repo, unique_approved[0], "tree") == release_tree

    diff_base = _WR.git(repo, "diff", "--name-only", f"{base_sha}..{release_sha}")
    if diff_base.returncode != 0:
        raise RecordError(f"git diff 失败：{diff_base.stderr.strip()}")
    changed_files = [line.strip() for line in diff_base.stdout.splitlines() if line.strip()]

    develop_sha: Optional[str] = None
    develop_diff_files: list[str] = []
    develop_patch_matched_files: list[str] = []
    if develop:
        develop_sha = _rev_parse(repo, develop)
        if changed_files:
            diff_dev = _WR.git(repo, "diff", "--name-only", release_sha, develop_sha, "--", *changed_files)
            if diff_dev.returncode != 0:
                raise RecordError(f"git diff {develop} 失败：{diff_dev.stderr.strip()}")
            raw_diff_files = [line.strip() for line in diff_dev.stdout.splitlines() if line.strip()]
            if raw_diff_files and _all_release_commits_in_develop(repo, base_sha, release_sha, develop_sha):
                for path in raw_diff_files:
                    if _file_patch_preserved_in_develop(repo, base_sha, release_sha, develop_sha, path):
                        develop_patch_matched_files.append(path)
                    else:
                        develop_diff_files.append(path)
            else:
                develop_diff_files = raw_diff_files

    problems: list[str] = []
    if missing:
        problems.append("未进入汇总分支的步骤提交：" + ", ".join(missing))
    if foreign_commits:
        problems.append("汇总分支含非本需求提交：" + ", ".join(s[:12] for s in foreign_commits))
    if foreign_merges:
        problems.append("汇总分支含未批准合并提交：" + "; ".join(foreign_merges))
    if not changed_files:
        problems.append(f"{release_ref} 相对 {base} 没有任何文件改动")
    if develop_diff_files:
        problems.append(f"改动文件与 {develop} 内容不同（需 code-review 逐个核对）：" + ", ".join(develop_diff_files))
    problems.extend(release_review_approval_problems(repo, release, unique_approved, task=task, task_dir=task_dir))

    return {
        "release_ref": release_ref,
        "release_sha": release_sha,
        "base_ref": base,
        "base_sha": base_sha,
        "approved_commits": unique_approved,
        "commits_in_release": commits_in_release,
        "same_tree_as_single_commit": same_tree,
        "changed_files": changed_files,
        "develop_ref": develop,
        "develop_sha": develop_sha,
        "develop_diff_files": develop_diff_files,
        "develop_patch_matched_files": develop_patch_matched_files,
        "problems": problems,
    }


def format_release_check(report: dict[str, Any]) -> str:
    lines = [
        f"release: {report['release_ref']} ({report['release_sha']})",
        f"base: {report['base_ref']} ({report['base_sha']})",
        f"approved_commits: {', '.join(report['approved_commits'])}",
        f"commits_in_release ({len(report['commits_in_release'])}): "
        + ("; ".join(report["commits_in_release"]) if report["commits_in_release"] else "none"),
        f"same_tree_as_single_commit: {'yes' if report['same_tree_as_single_commit'] else 'no'}",
        f"changed_files ({len(report['changed_files'])}): "
        + (", ".join(report["changed_files"]) if report["changed_files"] else "none"),
    ]
    if report["develop_ref"]:
        patch_matched = report.get("develop_patch_matched_files") or []
        if not report["develop_diff_files"]:
            dev_status = (
                "matched"
                if not patch_matched
                else f"matched (patch-verified: {', '.join(patch_matched)})"
            )
        else:
            dev_status = "diff: " + ", ".join(report["develop_diff_files"])
            if patch_matched:
                dev_status += f" (patch-verified: {', '.join(patch_matched)})"
        lines.append(f"develop: {report['develop_ref']} ({report['develop_sha']}) | {dev_status}")
    if report["problems"]:
        lines.append("status: held")
        lines.extend(f"- {item}" for item in report["problems"])
    else:
        lines.append("status: ok")
    return "\n".join(lines)


# ---------- 根 issue 进度区与大任务拆解计划 ----------

SPLIT_MODES = ("shared", "independent")
DEFAULT_MAX_SUBTASKS = 2
MAX_SUBTASKS_CAP = 4


def progress_path(repo: str, task: str) -> Path:
    return state_path(repo, task).with_name("progress.json")


@contextmanager
def _progress_file_lock(path: Path) -> Iterator[None]:
    """与 gitlab-inbox.py 共用 <任务目录>/progress.lock 互斥锁，避免并发读写 progress.json 互相覆盖。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def split_plans_registry_path() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state") / "split-plans.json"


def _normalize_release_mode(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("shared", "together", "一起上线", "共用"):
        return "shared"
    if val in ("independent", "separate", "分开上线", "独立上线"):
        return "independent"
    raise RecordError(f"release_mode 只能是 shared（一起上线）或 independent（分开上线），当前为：{raw!r}")


def _validate_dag(steps: Sequence[dict[str, Any]]) -> None:
    """用 Kahn 拓扑排序校验 blocked_by 无自依赖、无越界、无循环依赖。"""
    n = len(steps)
    adj: dict[int, list[int]] = {i: [] for i in range(1, n + 1)}
    indeg: dict[int, int] = {i: 0 for i in range(1, n + 1)}
    for idx, step in enumerate(steps, 1):
        seen_deps: set[int] = set()
        for raw_dep in step.get("blocked_by") or []:
            try:
                dep = int(raw_dep)
            except (TypeError, ValueError) as exc:
                raise RecordError(f"第 {idx} 步的 blocked_by 包含非法编号：{raw_dep!r}") from exc
            if dep < 1 or dep > n:
                raise RecordError(f"第 {idx} 步的 blocked_by 编号 {dep} 超出范围（1..{n}）")
            if dep == idx:
                raise RecordError(f"第 {idx} 步不能依赖自身")
            if dep not in seen_deps:
                seen_deps.add(dep)
                adj[dep].append(idx)
                indeg[idx] += 1
    queue = [i for i in range(1, n + 1) if indeg[i] == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != n:
        raise RecordError("子单拆解存在循环依赖（blocked_by 成环），请拆开依赖后再落盘")


def _normalize_step_str_list(raw: Any, field_name: str, step_idx: int) -> list[str]:
    """将步骤中的字符串或列表统一规范为非空字符串列表，避免纯字符串被后续逐字符遍历拆碎。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [line.strip() for line in raw.splitlines() if line.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    raise RecordError(f"第 {step_idx} 步 {field_name} 必须是字符串列表或字符串（当前 {type(raw).__name__}）")


def validate_split_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """校验并规范化大任务拆解计划（双发布模式、用户批准凭据、并发上限与无环依赖）。"""
    release_mode = _normalize_release_mode(plan.get("release_mode"))
    approved_by = str(plan.get("approved_by") or "").strip()
    if not approved_by:
        raise RecordError("拆解计划缺少 approved_by（必须填白名单用户确认拆解的 issue 评论链接或依据）")
    raw_steps = plan.get("steps")
    if not isinstance(raw_steps, list) or len(raw_steps) < 2:
        raise RecordError("拆解计划 steps 至少包含 2 个子单（单步任务直接按单单交付，无需拆单）")
    raw_conc = plan.get("max_concurrency", DEFAULT_MAX_SUBTASKS)
    try:
        max_concurrency = int(raw_conc)
    except (TypeError, ValueError) as exc:
        raise RecordError(f"max_concurrency 必须是整数：{raw_conc!r}") from exc
    if not (1 <= max_concurrency <= MAX_SUBTASKS_CAP):
        raise RecordError(f"max_concurrency 须在 1..{MAX_SUBTASKS_CAP} 之间（当前 {max_concurrency}）")

    normalized_steps: list[dict[str, Any]] = []
    for idx, raw_step in enumerate(raw_steps, 1):
        if not isinstance(raw_step, Mapping):
            raise RecordError(f"第 {idx} 步格式错误，须为对象")
        title = " ".join(str(raw_step.get("title") or "").split())
        if not title or len(title) > TITLE_LIMIT:
            raise RecordError(f"第 {idx} 步标题要有、且不超过 {TITLE_LIMIT} 字（现在 {len(title)} 字）")
        step: dict[str, Any] = dict(raw_step)
        step["id"] = idx
        step["title"] = title
        step["blocked_by"] = [int(d) for d in (raw_step.get("blocked_by") or [])]
        if "acceptance" in raw_step:
            step["acceptance"] = _normalize_step_str_list(raw_step.get("acceptance"), "acceptance", idx)
        if "writable_files" in raw_step:
            step["writable_files"] = _normalize_step_str_list(raw_step.get("writable_files"), "writable_files", idx)
        step.setdefault("status", "未开始")
        step.setdefault("state", "pending")
        if "deploy_develop" not in step:
            # D2 拍板：一起上线模式下子单默认只过单测与独立评审进根 release，由父单统一合 develop 真机录屏
            step["deploy_develop"] = release_mode == "independent"
        normalized_steps.append(step)

    _validate_dag(normalized_steps)
    out = dict(plan)
    out["release_mode"] = release_mode
    out["approved_by"] = approved_by
    out["max_concurrency"] = max_concurrency
    out["main_branch"] = str(plan.get("main_branch") or "main").strip() or "main"
    out["steps"] = normalized_steps
    return out


def register_split_plan(repo: str, task: str, issue_url: str, record: Mapping[str, Any]) -> Path:
    """将已批准的大任务拆解索引原子登记到 $HWF_STATE_DIR/split-plans.json，供收件箱自动编排解锁。"""
    reg_path = split_plans_registry_path()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    clean_url = issue_url.split("#", 1)[0].rstrip("/")
    parsed = _WR.parse_issue(clean_url)
    with reg_path.with_suffix(".lock").open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except ValueError:
            data = {}
        data[clean_url] = {
            "repo": os.path.realpath(repo),
            "task": task,
            "progress_file": str(progress_path(repo, task)),
            "host": parsed.host,
            "project": parsed.project,
            "iid": parsed.iid,
            "release_mode": record.get("release_mode", "shared"),
            "max_concurrency": int(record.get("max_concurrency", DEFAULT_MAX_SUBTASKS)),
            "approved_by": str(record.get("approved_by") or ""),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        tmp = reg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(reg_path)
    return reg_path


def unregister_split_plan(issue_url: str) -> bool:
    """从 $HWF_STATE_DIR/split-plans.json 原子移除已完结或已关闭父单的拆解索引。"""
    reg_path = split_plans_registry_path()
    if not reg_path.is_file():
        return False
    clean_url = issue_url.split("#", 1)[0].rstrip("/")
    removed = False
    with reg_path.with_suffix(".lock").open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except ValueError:
            data = {}
        for k in [key for key in data if str(key).split("#", 1)[0].rstrip("/") == clean_url]:
            del data[k]
            removed = True
        if removed:
            tmp = reg_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(reg_path)
    return removed


def _step_child_iid(step: Mapping[str, Any]) -> Optional[int]:
    """从步骤的 child 或 child_url 解析正整数子 issue 编号。"""
    raw_child = step.get("child")
    if raw_child is not None and not isinstance(raw_child, bool):
        try:
            cid = int(raw_child)
            if cid > 0:
                return cid
        except (TypeError, ValueError):
            pass
    raw_url = str(step.get("child_url") or "").strip()
    if raw_url:
        m = ISSUE_IID_RE.search(raw_url)
        if m:
            return int(m.group(1))
    return None


def _step_title_key(step: Mapping[str, Any]) -> str:
    return " ".join(str(step.get("title") or "").split())


def split_plan(
    repo: str,
    task: str,
    issue_url: str,
    plan: Mapping[str, Any],
    *,
    sync_issue: bool = True,
    allow_reset_completed: bool = False,
) -> dict[str, Any]:
    """落盘已批准的大任务拆解计划至 progress.json、登记收件箱编排索引，并按需刷新根 issue 进度区。"""
    normalized = validate_split_plan(plan)
    clean_issue = issue_url.split("#", 1)[0]
    saved = progress_path(repo, task)
    with _progress_file_lock(saved):
        existing: dict[str, Any] = {}
        if saved.is_file():
            try:
                existing = json.loads(saved.read_text(encoding="utf-8"))
            except ValueError:
                existing = {}

        raw_old_steps = existing.get("steps") if isinstance(existing.get("steps"), list) else []
        old_steps = [s for s in raw_old_steps if isinstance(s, Mapping)]
        existing_approved_by = str(existing.get("approved_by") or "").strip()
        new_approved_by = str(normalized.get("approved_by") or "").strip()
        existing_completed = bool(old_steps) and all(str(s.get("state") or "") == "done" for s in old_steps)
        # 上一批已全部完结且换了新的批准凭据时视为开启新一轮批次，不按标题隐式继承上一批进度
        is_new_batch = existing_completed and bool(existing_approved_by) and new_approved_by != existing_approved_by

        # 按子单号或规范化标题精准匹配旧步骤（不再按数组下标盲目继承），避免新批次或重排步骤错带已完成态
        matched_old: dict[int, int] = {}
        used_old: set[int] = set()
        for new_idx, step in enumerate(normalized["steps"]):
            cid = _step_child_iid(step)
            if cid is None:
                continue
            for old_idx, prev in enumerate(old_steps):
                if old_idx in used_old:
                    continue
                if _step_child_iid(prev) == cid:
                    matched_old[new_idx] = old_idx
                    used_old.add(old_idx)
                    break

        if not is_new_batch:
            for new_idx, step in enumerate(normalized["steps"]):
                if new_idx in matched_old:
                    continue
                title_key = _step_title_key(step)
                if not title_key:
                    continue
                for old_idx, prev in enumerate(old_steps):
                    if old_idx in used_old:
                        continue
                    if _step_title_key(prev) == title_key:
                        matched_old[new_idx] = old_idx
                        used_old.add(old_idx)
                        break
        elif not allow_reset_completed:
            # 防止新批次误把历史已完成步骤重新塞入计划却漏带 child，导致静默重置为 pending 并被收件箱抢跑重复派单
            completed_old_by_title = {
                _step_title_key(prev): prev
                for prev in old_steps
                if str(prev.get("state") or "") in ("done", "running") and _step_title_key(prev)
            }
            conflicts: list[str] = []
            for new_idx, step in enumerate(normalized["steps"]):
                if new_idx in matched_old:
                    continue
                tkey = _step_title_key(step)
                if tkey and tkey in completed_old_by_title:
                    prev = completed_old_by_title[tkey]
                    prev_cid = _step_child_iid(prev)
                    ref = f"原 #{prev_cid}" if prev_cid is not None else "原已完成步骤"
                    conflicts.append(f"第 {new_idx + 1} 步「{step['title']}」（与{ref}同名且缺少 child）")
            if conflicts:
                sample = "；".join(conflicts[:5])
                more = f" 等共 {len(conflicts)} 项" if len(conflicts) > 5 else ""
                raise RecordError(
                    f"检测到新批次计划包含与上一批已完成步骤同名且未带 child 的条目，已阻止写盘以防重复派单：{sample}{more}。"
                    "如仅执行新批次，请移除历史已完成步骤并给新步骤加上批次前缀；"
                    "如要在 progress.json 中保留历史步骤并追加新批次，请为历史步骤保留原 child/child_url 字段；"
                    "如确需复用原步骤标题重新派单，请显式追加 --allow-reset-completed。"
                )

        preserved_keys = ("child", "child_url", "commits", "merged_to_release", "merged_to_main", "mr_iid")
        for new_idx, old_idx in matched_old.items():
            step = normalized["steps"][new_idx]
            prev = old_steps[old_idx]
            for key in preserved_keys:
                if key not in step and key in prev:
                    step[key] = prev[key]
            if prev.get("state") in ("running", "done") and step.get("state") == "pending":
                step["state"] = prev["state"]
            if step.get("state") in ("running", "done") and step.get("status") == "未开始":
                prev_status = str(prev.get("status") or "").strip()
                if prev_status and prev_status != "未开始":
                    step["status"] = prev_status
                elif step["state"] == "done":
                    step["status"] = "已完成"
                elif step["state"] == "running":
                    step["status"] = "进行中"

        record: dict[str, Any] = {
            **existing,
            **normalized,
            "issue": clean_issue,
            "steps": normalized["steps"],
        }
        all_done = bool(record["steps"]) and all(str(s.get("state") or "") == "done" for s in record["steps"])
        if is_new_batch or not all_done:
            record.pop("parent_notified_at", None)
        saved.parent.mkdir(parents=True, exist_ok=True)
        tmp = saved.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(saved)
    register_split_plan(repo, task, clean_issue, record)
    if sync_issue:
        progress(repo, task)
    return record


def in_release(host: str, project: str, sha: str, release: str) -> bool:
    """sha 是 release 的祖先（两者的共同祖先就是 sha 本身）才算已汇总；release 分支还没建也算没汇总。"""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RecordError(f"commits 里的 sha 要写完整 40 位：{sha}")
    path = f"projects/{quote(project, safe='')}/repository/merge_base?refs[]={sha}&refs[]={quote(release)}"
    try:
        base = _WR.glab_api(host, "GET", path)
    except _WR.WrapupError as error:
        if f"Could not find ref: {release}" in str(error):
            return False
        raise
    return str(base.get("id") or "") == sha


def render_steps(
    host: str,
    release: str,
    steps: Sequence[dict[str, Any]],
    *,
    release_mode: str = "shared",
    main_branch: str = "main",
) -> list[str]:
    lines = []
    independent = release_mode == "independent"
    target_ref = main_branch if independent else release
    done_suffix = f"（已合入 {main_branch}）" if independent else f"（已在 {release}）"
    for number, step in enumerate(steps, 1):
        title = " ".join(str(step.get("title") or "").split())
        if not title or len(title) > TITLE_LIMIT:
            raise RecordError(f"第 {number} 步标题要有、且不超过 {TITLE_LIMIT} 字（现在 {len(title)} 字）：分支、流水线、验收细节写评论")
        commits = step.get("commits") or []
        if independent:
            done = bool(step.get("merged_to_main")) or (
                bool(commits) and all(in_release(host, c["project"], c["sha"], target_ref) for c in commits)
            )
        else:
            done = bool(step.get("merged_to_release")) or (
                bool(commits) and all(in_release(host, c["project"], c["sha"], target_ref) for c in commits)
            )
        line = f"- [{'x' if done else ' '}] {number}. {title}"
        if done:
            line += done_suffix
        else:
            status = step.get("status", "待核实")
            if status not in ("待核实", "未开始", "进行中", "修复中", "待验证", "待汇总", "受阻"):
                raise RecordError(f"第 {number} 步的状态不支持：{status}")
            remaining = step.get("remaining", "")
            if not isinstance(remaining, str) or len(remaining) > 80 or len(remaining.splitlines()) > 1:
                raise RecordError(f"第 {number} 步的剩余事项限一行、80 字")
            if status == "受阻" and not remaining.strip():
                raise RecordError(f"第 {number} 步受阻，请说明在等什么")
            line = f"- [ ] {number}. **{status}**｜{title}"
            if remaining.strip():
                line += f"。{remaining.strip()}"
        if step.get("child"):
            line += f" → #{int(step['child'])}（子 issue）"
        if step.get("blocked_by") and not done:
            line += "（依赖步骤 " + "、".join(str(int(n)) for n in step["blocked_by"]) + "）"
        lines.append(line)
    return lines


def progress(repo: str, task: str, issue_url: Optional[str] = None, steps: Optional[dict[str, Any]] = None) -> str:
    """按 STATE 顶部和步骤重写根 issue 描述顶部的维护区，回读确认；返回 issue 链接。"""
    saved = progress_path(repo, task)
    with _progress_file_lock(saved):
        existed = saved.exists()
        record = json.loads(saved.read_text(encoding="utf-8")) if existed else {}
    existing_issue = str(record.get("issue") or "")
    clean_issue = issue_url.split("#", 1)[0] if issue_url else ""
    if clean_issue:
        record["issue"] = clean_issue
    if steps is not None:
        record["steps"] = steps.get("steps") or []
        for meta_key in ("release_mode", "approved_by", "max_concurrency", "main_branch"):
            if meta_key in steps:
                record[meta_key] = steps[meta_key]
    if not record.get("issue") or not record.get("steps"):
        raise RecordError("第一次要带 --issue 和 --steps-file（steps 不能为空）")
    issue = _WR.parse_issue(record["issue"])
    release = f"release-{issue.iid}"
    release_mode = str(record.get("release_mode") or "shared")
    main_branch = str(record.get("main_branch") or "main")
    top = read_top(state_path(repo, task).read_text(encoding="utf-8")) if state_path(repo, task).exists() else {}
    head = [f"**{label}**：{top.get(field) or '无'}" for field, label in PROGRESS_FIELDS.items()]
    body = render_steps(issue.host, release, record["steps"], release_mode=release_mode, main_branch=main_branch)
    api = f"projects/{quote(issue.project, safe='')}/issues/{issue.iid}"
    old = str(_WR.glab_api(issue.host, "GET", api).get("description") or "")
    found = AREA.search(old)
    release_table = EMPTY_RELEASE
    if found:
        table = re.search(r"## 上线清单\n.*?(?=\n+---\n|\n*<!-- hwf:end)", found.group(0), re.S)
        release_table = table.group(0).strip() if table else EMPTY_RELEASE
    original = AREA.sub("", old, count=1).strip("\n")
    stamp = time.strftime("%Y-%m-%d %H:%M")
    if record.get("approved_by"):
        conc = int(record.get("max_concurrency", DEFAULT_MAX_SUBTASKS))
        if release_mode == "independent":
            meta_line = f"_更新于 {stamp}；发布方式：分开上线（各子单独立 release，并发上限 {conc}）；勾选表示已合入 `{main_branch}`，细节见评论_"
        else:
            meta_line = f"_更新于 {stamp}；发布方式：一起上线（共用 `{release}`，并发上限 {conc}）；勾选表示代码已进 `{release}`，细节见评论_"
    else:
        meta_line = f"_更新于 {stamp}；勾选表示代码已进 `{release}`，细节见评论_"
    area = "\n".join([AREA_OPEN, "## 进度", "", "  \n".join(head), "",
                      meta_line, "",
                      *body, "", release_table, "", "---", AREA_CLOSE])
    new = area + ("\n\n" + original if original else "") + "\n"
    if new.strip() != old.strip():
        _WR.glab_api(issue.host, "PUT", api, f"description={new}")
        back = str(_WR.glab_api(issue.host, "GET", api).get("description") or "")
        if back.strip() != new.strip():
            raise RecordError(f"进度区回读不一致：{issue.url}")
    need_write = (not existed) or (steps is not None) or (bool(clean_issue) and clean_issue != existing_issue)
    if need_write:
        with _progress_file_lock(saved):
            to_save = record
            if steps is None and saved.is_file():
                try:
                    latest = json.loads(saved.read_text(encoding="utf-8"))
                    if isinstance(latest, dict):
                        latest["issue"] = record["issue"]
                        to_save = latest
                except ValueError:
                    pass
            saved.parent.mkdir(parents=True, exist_ok=True)
            tmp = saved.with_suffix(".tmp")
            tmp.write_text(json.dumps(to_save, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(saved)
    return issue.url


# ---------- 交卷评论逐条验收对账表校验 ----------

INNER_DETAILS_RE = re.compile(r"<details\b[^>]*>(?:(?!</?details\b).)*?</details>", re.I | re.S)
UNCLOSED_DETAILS_RE = re.compile(r"<details\b[^>]*>.*\Z", re.I | re.S)
INLINE_CODE_RE = re.compile(r"`+[^`]*`+")
LEGACY_UPLOAD_URL_RE = re.compile(
    r"https?://[^/\s|)\"'<>`]+/(?!-/project/\d+/uploads/)[^\s|)\"'<>`]*?/uploads/[0-9a-fA-F]{16,}/[^\s|)\"'<>`]+"
)
VIDEO_EMBED_RE = re.compile(
    r"!\[[^\]]*\]\((?P<rel>/uploads/(?P<secret>[0-9a-fA-F]+)/[^)\s]+\.(?:mp4|webm))(?:\s+\"[^\"]*\")?\)", re.I
)
DIRECT_VIDEO_URL_RE = re.compile(
    r"https?://[^/\s|)\"'<>`]+/-/project/\d+/uploads/(?P<secret>[0-9a-fA-F]+)/[^\s|)\"'<>`]+\.(?:mp4|webm)", re.I
)
ANY_VIDEO_REF_RE = re.compile(r"/uploads/[0-9a-fA-F]+/[^\s|)\"'<>`]+\.(?:mp4|webm)", re.I)
IMAGE_EMBED_RE = re.compile(
    r"!\[[^\]]*\]\((?P<rel>/uploads/(?P<secret>[0-9a-fA-F]+)/[^)\s]+\.(?:png|jpe?g|webp|gif))(?:\s+\"[^\"]*\")?\)", re.I
)
DIRECT_IMAGE_URL_RE = re.compile(
    r"https?://[^/\s|)\"'<>`]+/-/project/\d+/uploads/(?P<secret>[0-9a-fA-F]+)/[^\s|)\"'<>`]+\.(?:png|jpe?g|webp|gif)", re.I
)
ANY_IMAGE_REF_RE = re.compile(r"/uploads/[0-9a-fA-F]+/[^\s|)\"'<>`]+\.(?:png|jpe?g|webp|gif)", re.I)
_TIMESTAMP_TOKEN = r"\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?"
TIME_RANGE_RE = re.compile(rf"(?<!\d){_TIMESTAMP_TOKEN}\s*(?:[-–—~～]|至|到)\s*{_TIMESTAMP_TOKEN}(?!\d)")
AC_ID_RE = re.compile(r"^(?:第\s*)?(?P<prefix>[A-Za-z]{0,4})[-_#]?(?P<num>[1-9]\d*)(?:\s*[条项.、:：·)\]]|\s|$)")
VIDEO_FALLBACK_RE = re.compile(r"无法录屏|不可回放|录屏受限")
USER_EXEMPT_RE = re.compile(r"用户同意|用户确认|人工验收|免测|免录")
NOTE_OR_URL_RE = re.compile(r"#note_\d+|https?://\S+|会话确认")
UNIT_OR_API_RE = re.compile(
    r"单测|单元测试|vitest|pytest|unittest|\.test\.|\.spec\.|纯接口|无页面|无界面|后端接口|命令行|构建检查|静态检查",
    re.I,
)
STEP_DEFER_RE = re.compile(r"归属步骤|见步骤|后续步骤")
FINAL_ACCEPTANCE_CLAIM_RE = re.compile(r"最终验收通过|§9\.1[^\n]{0,20}通过|整项(?:交付|需求)(?:已)?完成|全部验收通过")


def _strip_fences(text: str) -> str:
    out: list[str] = []
    fence: Optional[str] = None
    for line in text.splitlines():
        marker = _is_fence_line(line)
        if marker is not None:
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is None:
            out.append(line)
    return "\n".join(out)


def _strip_folded_and_fences(text: str) -> str:
    # 飞书转达会直接剥离 <details>，对账表必须留在折叠区与代码块之外。
    cleaned = _strip_fences(text)
    while INNER_DETAILS_RE.search(cleaned):
        cleaned = INNER_DETAILS_RE.sub("", cleaned)
    return UNCLOSED_DETAILS_RE.sub("", cleaned)


def _strip_inline_code(text: str) -> str:
    return INLINE_CODE_RE.sub("", text)


def legacy_upload_url_problems(body: str) -> list[str]:
    """拦截手拼 `/<组>/<项目>/uploads/...` 旧式链接（新版 GitLab 直接 404）。"""
    cleaned = _strip_inline_code(_strip_fences(body))
    bad = list(dict.fromkeys(m.group(0) for m in LEGACY_UPLOAD_URL_RE.finditer(cleaned)))
    if not bad:
        return []
    return [
        f"附件链接使用了旧路径（新版 GitLab 打开会 404）：{url}；请改用 upload-media.py 输出的 https://<域名>/-/project/<数字ID>/uploads/... 直链"
        for url in bad
    ]


def _split_pipe_row(line: str) -> list[str]:
    raw = line.strip()
    if "|" not in raw:
        return []
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|") and not raw.endswith(r"\|"):
        raw = raw[:-1]
    return [cell_text.replace(r"\|", "|").strip() for cell_text in re.split(r"(?<!\\)\|", raw)]


def _find_acceptance_table(markdown: str) -> Optional[tuple[int, int, list[int], list[list[str]]]]:
    """查找包含「验收*」「结果/结论/状态」「录屏/证据/说明」列的 Markdown 表格。"""
    lines = markdown.splitlines()
    idx = 0
    while idx + 1 < len(lines):
        headers = _split_pipe_row(lines[idx])
        seps = _split_pipe_row(lines[idx + 1])
        if (
            len(headers) >= 3
            and len(seps) == len(headers)
            and all(re.fullmatch(r":?-{2,}:?", s) for s in seps)
        ):
            rows: list[list[str]] = []
            idx += 2
            while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                parsed = _split_pipe_row(lines[idx])
                if len(parsed) < len(headers):
                    parsed.extend([""] * (len(headers) - len(parsed)))
                rows.append(parsed)
                idx += 1
            item_col = next((i for i, h in enumerate(headers) if "验收" in h), None)
            res_col = next(
                (i for i, h in enumerate(headers) if i != item_col and any(k in h for k in ("结果", "结论", "状态"))),
                None,
            )
            ev_cols = [i for i in range(len(headers)) if i not in (item_col, res_col)]
            if (
                item_col is not None
                and res_col is not None
                and ev_cols
                and any(any(k in headers[i] for k in ("录屏", "视频", "证据", "说明", "时间")) for i in ev_cols)
            ):
                return item_col, res_col, ev_cols, rows
            continue
        idx += 1
    return None


def _expected_acceptance_count(repo: Optional[str], task: Optional[str]) -> Optional[int]:
    """从任务目录下最新通过 card-check 的非待澄清理解卡提取确认验收条数；debug 或无卡任务返回 None。"""
    if not repo or not task:
        return None
    task_dir = state_path(repo, task).parent
    candidates: list[tuple[float, str, int]] = []
    for folder in ("planning", "analysis"):
        sub = task_dir / folder
        if not sub.is_dir():
            continue
        for md in sub.glob("*.md"):
            if md.name.endswith((".comment.md", ".publish.md")):
                continue
            try:
                raw = md.read_text(encoding="utf-8")
            except OSError:
                continue
            if card_check(raw):
                continue
            sections = card_sections(raw)
            if "待澄清" in sections.get("复杂度判定", ""):
                continue
            count = len(_card_acceptance_items(sections))
            if count > 0:
                candidates.append((md.stat().st_mtime, md.name, count))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def _task_has_recorded_videos(repo: Optional[str], task: Optional[str]) -> bool:
    if not repo or not task:
        return False
    testing_dir = state_path(repo, task).parent / "testing"
    if not testing_dir.is_dir():
        return False
    return any(
        p.is_file() and p.stat().st_size > 0
        for ext in ("*.mp4", "*.webm")
        for p in testing_dir.rglob(ext)
    )


def acceptance_table_problems(
    body: str,
    *,
    kind: str,
    repo: Optional[str] = None,
    task: Optional[str] = None,
) -> list[str]:
    """核验交卷评论是否在折叠区外附了完整的「验收标准逐条对账表」。"""
    outer = _strip_folded_and_fences(body)
    found = _find_acceptance_table(outer)
    if found is None:
        if _find_acceptance_table(_strip_fences(body)) is not None:
            return [
                "「验收标准逐条对账表」被放进了 <details> 折叠区（飞书转达会直接剥离、GitLab 默认折叠不可见）；"
                "请移到简短文字摘要正下方、<details> 折叠区之外"
            ]
        return [
            "缺少「验收标准逐条对账表」：必须在 <details> 折叠区之外附上 `| 验收项 | 结果 | 录屏与时间段（或免录说明） |` 表格，"
            "按已确认验收标准逐行贴齐播放器 Markdown、起止时间段与 /-/project/<数字ID>/uploads/... 直链（纯单测或免测项写明原因）"
        ]

    item_col, res_col, ev_cols, rows = found
    if not rows:
        return ["「验收标准逐条对账表」没有任何数据行"]

    problems: list[str] = []
    seen_nums: set[int] = set()
    video_rows = 0
    whole_delivery = kind != "step-done"

    for row_no, row in enumerate(rows, 1):
        item_raw = row[item_col].strip()
        item_head = re.sub(r"^[\s*`_]+", "", item_raw)
        id_match = AC_ID_RE.match(item_head)
        if not id_match:
            problems.append(f"对账表第 {row_no} 行「验收项」缺少明确编号（如 `1. ...`、`AC1 ...` 或 `E1 ...`）：{item_raw[:40]}")
        else:
            seen_nums.add(int(id_match["num"]))

        res_clean = _strip_inline_code(row[res_col]).strip(" -—")
        if not res_clean:
            problems.append(f"对账表第 {row_no} 行「结果」为空")

        ev_raw = " ".join(row[col] for col in ev_cols).strip()
        ev_clean = _strip_inline_code(ev_raw)
        video_embeds = list(VIDEO_EMBED_RE.finditer(ev_clean))

        if video_embeds:
            video_rows += 1
            direct_secrets = {m["secret"].lower() for m in DIRECT_VIDEO_URL_RE.finditer(ev_clean)}
            missing_direct = [m["rel"] for m in video_embeds if m["secret"].lower() not in direct_secrets]
            if missing_direct:
                problems.append(
                    f"对账表第 {row_no} 行内嵌了视频播放器，但缺少 upload-media.py 返回的 "
                    f"https://<域名>/-/project/<数字ID>/uploads/... 裸直链（飞书端无法点开）：{', '.join(missing_direct)}"
                )
            if not TIME_RANGE_RE.search(ev_clean):
                problems.append(f"对账表第 {row_no} 行缺少该验收点在录屏中的起止时间段（如 `00:04–00:18`）")
            continue

        if VIDEO_EMBED_RE.search(ev_raw):
            problems.append(
                f"对账表第 {row_no} 行的 `![说明](/uploads/...mp4)` 被包进了反引号，GitLab 不会渲染播放器，请去掉反引号直接原样内嵌"
            )
            continue

        if ANY_VIDEO_REF_RE.search(ev_raw):
            problems.append(f"对账表第 {row_no} 行只贴了视频链接、未原样内嵌 `![说明](/uploads/...mp4)` 播放器")
            continue

        if ANY_IMAGE_REF_RE.search(ev_raw):
            img_embeds = list(IMAGE_EMBED_RE.finditer(ev_clean))
            direct_img_secrets = {m["secret"].lower() for m in DIRECT_IMAGE_URL_RE.finditer(ev_clean)}
            imgs_ok = bool(img_embeds) and all(m["secret"].lower() in direct_img_secrets for m in img_embeds)
            if VIDEO_FALLBACK_RE.search(ev_clean) and imgs_ok:
                continue
            if USER_EXEMPT_RE.search(ev_clean) and NOTE_OR_URL_RE.search(ev_raw):
                continue
            if UNIT_OR_API_RE.search(ev_raw) and imgs_ok:
                continue
            problems.append(
                f"对账表第 {row_no} 行仅贴静态截图、未附过程录屏（.mp4）：真机界面/交互验收必须交付录屏；"
                "确属无法录屏或不可回放须写明具体原因并同时附截图播放器与 /-/project/<ID>/uploads/... 直链，用户同意免录须附 #note_ 链接"
            )
            continue

        if UNIT_OR_API_RE.search(ev_raw) and len(ev_raw) >= 10:
            continue
        if "默认不验" in ev_clean:
            continue
        if USER_EXEMPT_RE.search(ev_clean) and NOTE_OR_URL_RE.search(ev_raw):
            continue
        if kind == "step-done" and STEP_DEFER_RE.search(ev_clean):
            continue
        problems.append(
            f"对账表第 {row_no} 行缺少录屏证据（`![说明](/uploads/...mp4)` + 起止时间段 + `/-/project/<ID>/uploads/...` 直链）；"
            "若属纯单测、纯后端无页面或用户同意免测，须写明具体原因与单测通过证据或 #note_ 评论链接"
        )

    if whole_delivery and seen_nums:
        max_num = max(seen_nums)
        missing_nums = [n for n in range(1, max_num + 1) if n not in seen_nums]
        if missing_nums:
            problems.append(
                f"验收对账表编号不连续，漏掉了第 {'、'.join(map(str, missing_nums))} 条（须从第 1 条起逐条对齐，不得跳号挑录）"
            )
        expected_n = _expected_acceptance_count(repo, task)
        if expected_n is not None and max_num < expected_n:
            problems.append(
                f"需求理解卡确认了 {expected_n} 条验收条件，但对账表只列到第 {max_num} 条"
                "（纯单测或用户同意简化/免测的条目也必须保留对应行并写明原因，不得漏行）"
            )

    if whole_delivery and video_rows == 0 and _task_has_recorded_videos(repo, task):
        problems.append(
            "本任务 testing/ 目录已录制 .mp4 视频，但对账表中 0 条附视频：已录制有效录屏的验收项必须上传并内嵌交付，禁止弃用视频"
        )

    return problems


DEV_ROLES = frozenset({"dev", "dev-fe", "dev-be"})
REVIEW_ROLES = frozenset({"code-review", "arch"})
TEST_ROLES = frozenset({"test", "test-desktop", "test-herdr"})
SELF_VERIFY_CLAIM_RE = re.compile(
    r"(?:dev|dev-fe|dev-be|开发(?:者|成员|本人)?)\s*(?:自审|自行(?:代码)?评审|自测通过|自行(?:真机|浏览器|端到端)验收)"
)
DEBUG_ONLY_MODE_RE = re.compile(r"(?:debug\s*模式|/go\s+debug)", re.IGNORECASE)
DEBUG_OR_TINY_MODE_RE = re.compile(r"(?:debug\s*模式|极简(?:模式|路径|短路径)|/go\s+debug)", re.IGNORECASE)
ISSUE_IID_RE = re.compile(r"/(?:issues|work_items)/(\d+)\b")


def role_ledger_path() -> Path:
    return Path(os.environ.get("HWF_STATE_DIR") or Path.home() / ".hwf/state") / "role-ledger.jsonl"


def _load_task_role_ledger(repo: Optional[str], task: Optional[str], issue_url: str) -> list[dict[str, Any]]:
    path = role_ledger_path()
    if not path.is_file():
        return []
    m = ISSUE_IID_RE.search(issue_url or "")
    issue_tag = f"#{m.group(1)}" if m else ""
    if not issue_tag and task:
        tm = re.search(r"#(\d+)\b", task)
        if tm:
            issue_tag = f"#{tm.group(1)}"
    repo_real = os.path.realpath(repo) if repo else ""
    entries: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        entry_issue = str(item.get("issue") or "").strip()
        if issue_tag and entry_issue:
            if entry_issue == issue_tag:
                entries.append(item)
            continue
        # 无 issue 标签的本地任务回退按 repo + task 匹配
        if task and task in str(item.get("task") or ""):
            entry_cwd = str(item.get("cwd") or "")
            if not repo_real or not entry_cwd or os.path.realpath(entry_cwd).startswith(repo_real):
                entries.append(item)
    return entries


def _identity_tokens(rows: Sequence[dict[str, Any]]) -> dict[str, set[str]]:
    panes: set[str] = set()
    sessions: set[str] = set()
    names: set[str] = set()
    for r in rows:
        pid = str(r.get("pane_id") or "").strip()
        sid = str(r.get("session") or "").strip()
        name = str(r.get("name") or "").strip()
        if pid:
            panes.add(pid)
        if sid:
            sessions.add(sid)
        if name:
            names.add(name)
    return {"pane": panes, "session": sessions, "name": names}


def _overlap_desc(left: dict[str, set[str]], right: dict[str, set[str]]) -> list[str]:
    hits: list[str] = []
    for label, key in (("同窗格", "pane"), ("同会话", "session"), ("同成员", "name")):
        common = sorted(left[key] & right[key])
        if common:
            hits.append(f"{label} {', '.join(common)}")
    return hits


def _body_requires_real_browser_test(body: str, repo: Optional[str], task: Optional[str]) -> bool:
    if _task_has_recorded_videos(repo, task):
        return True
    outer = _strip_folded_and_fences(body)
    found = _find_acceptance_table(outer)
    if found is None:
        return False
    _, _, ev_cols, rows = found
    for row in rows:
        ev = " ".join(row[col] for col in ev_cols)
        if VIDEO_EMBED_RE.search(ev) or ANY_VIDEO_REF_RE.search(ev) or IMAGE_EMBED_RE.search(ev):
            return True
    return False


def _load_related_child_issue_tags(repo: Optional[str], task: Optional[str]) -> list[str]:
    """读取本任务 progress.json 中登记的关联子单号（#iid），供父单交卷跨子单联查角色独立性。"""
    if not repo or not task:
        return []
    pf = progress_path(repo, task)
    if not pf.is_file():
        return []
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for step in data.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        cid = _step_child_iid(step)
        tag = f"#{cid}" if cid is not None else ""
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def _load_role_ledger_by_tag(issue_tag: str) -> list[dict[str, Any]]:
    path = role_ledger_path()
    if not path.is_file() or not issue_tag:
        return []
    entries: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict) and str(item.get("issue") or "").strip() == issue_tag:
            entries.append(item)
    return entries


def independence_problems(
    body: str,
    *,
    kind: str,
    repo: Optional[str],
    task: Optional[str],
    issue_url: str,
) -> list[str]:
    """整项交卷独立性硬校验：核验「代码作者 ≠ 代码评审者 ≠ 真机验收者」，支持父单跨关联子单联查。"""
    problems: list[str] = []
    outer = _strip_folded_and_fences(body)
    claim = SELF_VERIFY_CLAIM_RE.search(outer)
    if claim:
        problems.append(
            f"交卷正文出现违规自审/自测表述「{claim.group(0)}」："
            "严格执行「代码作者 ≠ 代码评审者 ≠ 真机验收者」，禁止由 dev 自行评审或真机验收"
        )

    parent_ledger = _load_task_role_ledger(repo, task, issue_url)
    child_tags = _load_related_child_issue_tags(repo, task)
    child_ledgers = {tag: _load_role_ledger_by_tag(tag) for tag in child_tags}
    combined_ledger = list(parent_ledger)
    for rows in child_ledgers.values():
        combined_ledger.extend(rows)

    if not combined_ledger:
        return problems

    state_text = ""
    if repo and task:
        sp = state_path(repo, task)
        if sp.is_file():
            state_text = sp.read_text(encoding="utf-8")
    is_debug_only = _is_debug_or_tiny_exempt(state_text, outer, allow_tiny=False)
    is_debug_or_tiny = _is_debug_or_tiny_exempt(state_text, outer, allow_tiny=True)

    # 若父单关联了多个子单，逐个子单核验“每张子单代码作者 ≠ 审者且常规单不缺独立评审”
    # 跨模块父子拆单的大任务不适用局部极简免评审（仅显式 debug 模式才豁免子单评审）
    if child_tags:
        for tag in child_tags:
            c_rows = child_ledgers.get(tag) or []
            c_dev = [r for r in c_rows if str(r.get("profile") or "") in DEV_ROLES]
            c_rev = [r for r in c_rows if str(r.get("profile") or "") in REVIEW_ROLES]
            if not c_dev:
                continue
            overlap = _overlap_desc(_identity_tokens(c_dev), _identity_tokens(c_rev))
            if overlap:
                problems.append(
                    f"子单 {tag} 成员独立性冲突：代码作者（dev）与代码评审者（code-review/arch）重合（{'；'.join(overlap)}），"
                    "须使用不同成员与独立会话分别完成开发与评审"
                )
            if not is_debug_only and not c_rev:
                dev_names = sorted({str(r.get("name") or r.get("profile")) for r in c_dev})
                problems.append(
                    f"子单 {tag} 缺少独立代码评审记录（仅有开发角色 {', '.join(dev_names)}）："
                    "合入根 release 前必须先经独立 code-review（或 arch）审过冻结 diff"
                )

    dev_rows = [r for r in combined_ledger if str(r.get("profile") or "") in DEV_ROLES]
    review_rows = [r for r in combined_ledger if str(r.get("profile") or "") in REVIEW_ROLES]
    test_rows = [r for r in combined_ledger if str(r.get("profile") or "") in TEST_ROLES]

    dev_ids = _identity_tokens(dev_rows)
    review_ids = _identity_tokens(review_rows)
    test_ids = _identity_tokens(test_rows)

    checks = [
        ("代码作者（dev）与真机验收者（test）", dev_ids, test_ids),
        ("代码评审者（code-review/arch）与真机验收者（test）", review_ids, test_ids),
    ]
    # 无子单或父单自身直接有 dev 记录时，检查本单 dev 与 review 重合
    parent_dev = [r for r in parent_ledger if str(r.get("profile") or "") in DEV_ROLES]
    parent_rev = [r for r in parent_ledger if str(r.get("profile") or "") in REVIEW_ROLES]
    if not child_tags or parent_dev:
        checks.insert(
            0,
            (
                "代码作者（dev）与代码评审者（code-review/arch）",
                _identity_tokens(parent_dev if child_tags else dev_rows),
                _identity_tokens(parent_rev if child_tags else review_rows),
            ),
        )

    for label, left, right in checks:
        overlap = _overlap_desc(left, right)
        if overlap:
            problems.append(
                f"成员独立性冲突：{label} 重合（{'；'.join(overlap)}），"
                "须使用不同成员与独立会话分别完成开发、评审和真机验收"
            )

    if not dev_rows:
        return problems

    skip_review = is_debug_only if child_tags else is_debug_or_tiny
    if not skip_review and not review_rows:
        dev_names = sorted({str(r.get("name") or r.get("profile")) for r in dev_rows})
        problems.append(
            f"常规交付缺少独立代码评审记录（本单仅有开发角色 {', '.join(dev_names)}）："
            "请先通过 member-start.py 派独立 code-review（或 arch）审过冻结 diff 再交卷"
        )

    if _body_requires_real_browser_test(body, repo, task) and not test_rows:
        dev_names = sorted({str(r.get("name") or r.get("profile")) for r in dev_rows})
        problems.append(
            f"本单包含真机/界面验收证据，但缺少独立测试角色记录（本单仅有开发角色 {', '.join(dev_names)}）："
            "请通过 member-start.py 派独立 test（或 test-desktop / test-herdr）完成真机录屏验收，不得由 dev 自测代替"
        )

    return problems


def _latest_manual_review_verdict(task_dir: Path) -> tuple[Optional[str], Optional[Path]]:
    """无 dev-review-loop 产物时，兜底检查 reviews/ 目录最新手工代码评审稿的结论行。"""
    rev_dir = task_dir / "reviews"
    if not rev_dir.is_dir():
        return None, None
    candidates: list[Path] = []
    for p in rev_dir.iterdir():
        if not p.is_file() or not p.name.endswith(".md"):
            continue
        if p.name.endswith(".comment.md"):
            continue
        low = p.name.lower()
        if any(k in low for k in ("review", "cr-", "code-review")):
            candidates.append(p)
    if not candidates:
        return None, None
    latest = max(candidates, key=lambda x: x.stat().st_mtime)
    verdict: Optional[str] = None
    try:
        for raw in latest.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if REVIEW_PASS_LINE_RE.match(line):
                verdict = "pass"
            elif REVIEW_FAIL_LINE_RE.match(line):
                verdict = "needs_fix"
    except OSError:
        return None, None
    return verdict, latest


def _resolve_issue_release_head(repo: Optional[str], task: Optional[str], issue_url: str) -> tuple[str, str]:
    """若当前仓库存在本单对应的 release-<iid>（或 origin/release-<iid>）分支，返回 (ref, head_sha)。"""
    if not repo or not Path(repo).exists():
        return "", ""
    m = ISSUE_IID_RE.search(issue_url or "")
    iid = m.group(1) if m else ""
    if not iid and task:
        tm = re.search(r"-(\d+)$", task)
        if tm:
            iid = tm.group(1)
    if not iid:
        return "", ""
    for ref in (f"release-{iid}", f"origin/release-{iid}"):
        sha = _git_try_rev_parse(repo, ref, "commit")
        if sha:
            return ref, sha
    return "", ""


def _release_tip_commits(repo: str, release_sha: str) -> list[str]:
    """取 release 分支最新 HEAD 或 merge 提交各父分支上相对 main/origin/main 的最新非 merge 提交。"""
    base_sha = _git_try_rev_parse(repo, "origin/main", "commit") or _git_try_rev_parse(repo, "main", "commit")
    if not base_sha:
        return [release_sha]
    res = _WR.git(repo, "rev-list", "--no-merges", "-n", "1", f"{base_sha}..{release_sha}")
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def delivery_review_approval_problems(
    body: str,
    *,
    repo: Optional[str],
    task: Optional[str],
    issue_url: str,
) -> list[str]:
    """交卷硬校验：核对终版 HEAD 在闭环评审摘要（或手工评审稿）中确实已通过，拦截未过审提交合入主线。"""
    if not repo or not task:
        return []
    task_dir = Path(repo) / ".hwf/tmp" / task
    if not task_dir.is_dir():
        return []

    outer = _strip_folded_and_fences(body)
    sp = state_path(repo, task)
    state_text = sp.read_text(encoding="utf-8") if sp.is_file() else ""
    child_tags = _load_related_child_issue_tags(repo, task)
    if _is_debug_or_tiny_exempt(state_text, outer, allow_tiny=not child_tags):
        return []

    summaries = _scan_loop_summaries(task_dir)
    manual_records = _scan_manual_review_records(repo, task, task_dir, issue_url=issue_url)
    problems: list[str] = []
    if not summaries:
        if manual_records:
            latest_m = manual_records[-1]
            if latest_m["verdict"] == "needs_fix":
                problems.append(
                    f"最新代码评审稿（{latest_m['path']}）结论为「需修改」，尚无通过评审记录，禁止直接交卷"
                )
            elif latest_m["verdict"] == "pass" and not latest_m["trusted"]:
                problems.append(
                    f"手工代码评审稿（{latest_m['path']}）缺少独立评审角色流水记录，禁止直接交卷"
                )
        return problems

    approved_records = [r for r in summaries if r["outcome"] == "approved" and r["review_rounds"] >= 1 and r["final_sha"]]
    approved_shas: list[str] = [r["final_sha"] for r in approved_records]
    trusted_manual_passes = [mr for mr in manual_records if mr["verdict"] == "pass" and mr["trusted"]]
    for mr in trusted_manual_passes:
        approved_shas.extend(mr["shas"])

    if not approved_shas:
        last = summaries[-1]
        if any(mr["verdict"] == "pass" and not mr["trusted"] for mr in manual_records):
            problems.append(
                f"手工评审稿缺少 role-ledger.jsonl 独立评审记录，且闭环记录中没有任何 approved 提交（最近一次：{last['outcome']}/{last['reason']}），禁止交卷"
            )
            return problems
        problems.append(
            f"本任务闭环与手工评审记录中均没有任何通过独立代码评审（approved）的提交（最近一次：{last['outcome']}/{last['reason']}，"
            f"见 {last['path']}），禁止交卷"
        )
        return problems

    # 1) 检查每个分组（worktree / 仓库前缀）的最近一趟闭环：不得停留在未过审的悬空提交上
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in summaries:
        grouped.setdefault(_loop_group_key(rec), []).append(rec)

    rel_ref, rel_sha = _resolve_issue_release_head(repo, task, issue_url)
    rel_tip_shas = _release_tip_commits(repo, rel_sha) if rel_sha else []
    approved_trees = {t for sha in approved_shas if (t := _git_try_rev_parse(repo, sha, "tree"))}
    rel_tree = _git_try_rev_parse(repo, rel_sha, "tree") if rel_sha else None
    rel_head_approved = bool(
        rel_sha and (
            _sha_matches_any(rel_sha, approved_shas)
            or (rel_tree and rel_tree in approved_trees)
            or (rel_tip_shas and all(_sha_matches_any(t, approved_shas) for t in rel_tip_shas))
        )
    )

    for _gkey, recs in grouped.items():
        latest = recs[-1]
        if latest["outcome"] == "approved":
            continue
        rej_sha = latest["final_sha"]
        if not rej_sha:
            continue
        if _sha_matches_any(rej_sha, approved_shas):
            continue
        extra_repos = [latest["worktree"]] if latest.get("worktree") else []
        if _git_is_ancestor_any(repo, rej_sha, approved_shas, extra_repos=extra_repos):
            continue
        # 若该组更晚没有 approved，检查是否存在其他同仓分组或可信手工评审更晚过审且未带入悬空提交
        sha_in_repo = _git_try_rev_parse(repo, rej_sha, "commit") is not None
        if sha_in_repo and rel_sha and rel_head_approved and not _git_is_ancestor_any(repo, rej_sha, [rel_sha]):
            continue
        problems.append(
            f"最新一轮代码评审未通过（{latest['stage_tag']} 提交 {rej_sha[:12]}，结果={latest['outcome']}/{latest['reason']}，"
            f"见 {latest['path']}），且该提交未被后续过审版本覆盖，禁止交卷"
        )

    # 1.5) 若最新一份手工评审稿晚于全部闭环通过记录且结论为「需修改」，同样拦截
    if manual_records:
        latest_m = manual_records[-1]
        latest_loop_pass_ts = max((r["ts"] for r in approved_records), default=0.0)
        if latest_m["verdict"] == "needs_fix" and latest_m["ts"] >= latest_loop_pass_ts:
            covered = any(
                _sha_matches_any(s, approved_shas) or _git_is_ancestor_any(repo, s, approved_shas)
                for s in latest_m["shas"]
            )
            if not covered:
                problems.append(
                    f"最新手工代码评审稿（{latest_m['path']}）结论为「需修改」且未被后续过审版本覆盖，禁止交卷"
                )

    # 2) 若当前仓库存在 release-<iid> 分支且相对 main 有改动，核对终版 HEAD 已过审
    if rel_sha and rel_tip_shas and not rel_head_approved:
        tip = rel_tip_shas[0]
        ap_hint = ", ".join(s[:12] for s in dict.fromkeys(approved_shas))
        problems.append(
            f"待上线分支 {rel_ref} 的终版提交 {tip[:12]} 未在代码评审闭环或独立手工评审稿中获得通过"
            f"（已过审 SHA：{ap_hint}），禁止跳过评审直接交卷"
        )

    return problems


def _delivery_fingerprint(repo: Optional[str], task: Optional[str], issue_url: str, body: str) -> tuple[str, dict[str, Any]]:
    """提取本次 delivery-done 的版本指纹（release HEAD / 过审 SHA / MR 链接），用于防同版本重复交卷。"""
    outer = _strip_folded_and_fences(body)
    mr_urls = sorted({m.group(0) for m in MR_URL.finditer(outer)})
    rel_ref, rel_sha = _resolve_issue_release_head(repo, task, issue_url)
    approved_shas: list[str] = []
    if repo and task:
        summaries = _scan_loop_summaries(Path(repo) / ".hwf/tmp" / task)
        latest_by_group: dict[str, str] = {}
        for r in summaries:
            if r["outcome"] == "approved" and r["final_sha"]:
                latest_by_group[_loop_group_key(r)] = r["final_sha"]
        approved_shas = sorted(set(latest_by_group.values()))
    meta = {
        "release_ref": rel_ref,
        "release_sha": rel_sha,
        "approved_shas": approved_shas,
        "mr_urls": mr_urls,
    }
    if not (rel_sha or approved_shas or mr_urls):
        return "", meta
    raw = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16], meta


def _duplicate_delivery_reason(
    sent: Sequence[Mapping[str, Any]],
    issue_url: str,
    delivery_key: str,
    delivery_meta: Mapping[str, Any],
) -> Optional[str]:
    if not delivery_key:
        return None
    for item in reversed(sent):
        if item.get("issue") != issue_url or item.get("kind") != "delivery-done":
            continue
        prev_key = str(item.get("delivery_key") or "")
        if prev_key and prev_key == delivery_key:
            parts: list[str] = []
            if delivery_meta.get("release_sha"):
                parts.append(f"HEAD {str(delivery_meta['release_sha'])[:12]}")
            elif delivery_meta.get("approved_shas"):
                parts.append("SHA " + ",".join(s[:12] for s in delivery_meta["approved_shas"]))
            if delivery_meta.get("mr_urls"):
                parts.append(", ".join(delivery_meta["mr_urls"]))
            desc = " / ".join(parts) or delivery_key
            return (
                f"没发：同一交付版本（{desc}）已发过整项交卷 {item.get('link', '')}，"
                "禁止重复发送 delivery-done；如需补充说明请改用 --kind answer 或 --kind risk，"
                "或在有新过审提交后重发"
            )
    return None


# ---------- 评论 ----------

def format_kind_tag(kind: str) -> str:
    """在 GitLab 评论末尾附隐藏类别标记，供秘书按免打扰/详尽模式精确分流；飞书渲染前会剥离该标记。"""
    return f"<!-- hwf-kind:{kind} -->"


def note_content_guard_problems(
    body: str,
    *,
    kind: str,
    jev: Optional[Any] = None,
    hwf_home: Path = _JG.HWF_HOME,
    state_dir: Optional[Path] = None,
) -> list[str]:
    """出门前按确定性正则 + jev-gates.json 的 gate5_note_guard 规则库拦截明文凭据外泄与结论沉底。"""
    if SECRET_TOKEN_RE.search(body):
        _JG.record_gate_event(
            "gate5_note_guard", "regex_blocked", meta={"kind": kind}, state_dir=state_dir,
        )
        return ["评论正文命中高危私钥/Token 格式（如 glpat-/sk-/PRIVATE KEY），已拦截发送；请脱敏后再发"]

    outer = _strip_folded_and_fences(body).strip()
    rules = [
        r
        for r in _JG.active_rules("gate5_note_guard", hwf_home)
        if kind in (r.get("kinds") or list(QUIET_NOTIFY_KINDS))
        and len(outer) >= int(r.get("min_outer_chars") or 0)
    ]
    if not rules:
        return []

    client = jev if jev is not None else _JC.default_client()
    questions = {
        str(r["rule_id"]): _JC.Noul(
            instructions=str(r["instructions_en"]),
            criteria={"true": str(r["true_en"]), "false": str(r["false_en"])},
        )
        for r in rules
    }
    try:
        res = client.decide(
            state={"comment_kind": kind, "visible_summary": outer[:4000], "full_body": body[:6000]},
            questions=questions,
        )
    except _JC.JevUnavailableError:
        return []

    eval_ids = [str(r["rule_id"]) for r in rules]
    triggered: dict[str, float] = {}
    near: dict[str, float] = {}
    problems: list[str] = []
    for r in rules:
        rid = str(r["rule_id"])
        prob = res.noul(rid)
        cutoff = float(r.get("threshold", JEV_NOTE_CONCLUSION_PROB))
        if prob >= cutoff:
            triggered[rid] = prob
            problems.append(str(r["error_zh"]).format(prob=prob))
        elif prob >= cutoff - 0.15:
            near[rid] = prob

    _JG.record_gate_event(
        "gate5_note_guard",
        "blocked" if problems else "clean",
        rules_evaluated=eval_ids,
        rules_triggered=triggered or None,
        near_misses=near or None,
        meta={"kind": kind},
        state_dir=state_dir,
    )
    return problems


def check_quiet_answer_allowed(issue_url: str) -> Optional[str]:
    """免打扰下发 --kind answer 前核对原 issue 水位：已回复过且无更新的用户留言时拦截，防伪装 stage 播报中间进度。"""
    try:
        issue = _WR.parse_issue(issue_url)
        wm = _WR.latest_note_watermark(issue)
    except _WR.WrapupError:
        return None
    if wm is None:
        return None
    latest_uf_id = int(wm["latest_user_facing_agent_id"] or 0)
    if latest_uf_id <= 0:
        return None
    latest_user = wm["latest_user"]
    if latest_user is not None and int(latest_user["id"]) > latest_uf_id:
        return None
    return (
        f"没发：现在是免打扰模式，最近一条面向用户的回复（{issue.url}#note_{latest_uf_id}）之后"
        "没有新的用户留言或提问，禁止用 --kind answer 播报中间进度。"
        "请只更新 STATE.md 并继续推进下一步；确实需要用户拍板/操作请用 --kind todo，"
        "发现新风险或流程违规请用 --kind risk，整步留档请用 --kind step-done（不推飞书），整项完成请用 --kind delivery-done。"
    )


def note(repo: str, task: str, issue_url: str, kind: str, body: str, wills: Sequence[str],
         *, jev: Optional[Any] = None) -> tuple[int, str]:
    body = KIND_TAG.sub("", body).strip()
    if not body:
        raise RecordError("评论正文是空的")
    mode = notify_mode(repo, task)
    if kind == "stage" and mode == QUIET:
        return EXIT_HELD, "没发：现在是免打扰模式，阶段进度只写 STATE，等步骤完成时一起发。"
    if kind == "answer" and mode == QUIET:
        answer_hold = check_quiet_answer_allowed(issue_url)
        if answer_hold:
            return EXIT_HELD, answer_hold
    if kind == "todo" and not wills:
        raise RecordError("todo 必须带 --will：写明用户同意后你要做的动作，只需要用户自己做就写 --will none")
    results = preflight(wills)
    checked_mrs = {w.partition("=")[2] for w in wills if w.startswith("merge=")}
    body_problems = [] if kind == "record" else body_autoclose_problems(body, checked_mrs)
    autoclose = [text for verdict, text in results if verdict == "autoclose"] + body_problems
    if autoclose:
        return EXIT_HELD, "没发：发现 MR 夹带自动关单关键词，点合并会擅自关掉 issue：\n- " + "\n- ".join(autoclose)
    blocked = [text for verdict, text in results if verdict == "no"]
    if blocked:
        return EXIT_HELD, "没发：下面的动作本账号做不了，不要请用户同意，改成请用户来做（--will none）：\n- " + "\n- ".join(blocked)
    if kind != "record":
        legacy_urls = legacy_upload_url_problems(body)
        if legacy_urls:
            return EXIT_HELD, "没发：发现手拼的旧版附件路径，会导致浏览器/飞书点开 404：\n- " + "\n- ".join(legacy_urls)
    log = state_path(repo, task).with_name("notes.jsonl")
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    has_delivery_done = any(item.get("issue") == issue_url and item.get("kind") == "delivery-done" for item in sent)
    needs_table = kind in ("step-done", "delivery-done") or (
        kind == "todo"
        and not has_delivery_done
        and bool(FINAL_ACCEPTANCE_CLAIM_RE.search(_strip_folded_and_fences(body)))
    )
    if needs_table:
        ac_problems = acceptance_table_problems(body, kind=kind, repo=repo, task=task)
        if ac_problems:
            return EXIT_HELD, "没发：交卷评论未满足「验收标准逐条对账表」硬门禁：\n- " + "\n- ".join(ac_problems)
    needs_independence = kind == "delivery-done" or (
        kind == "todo"
        and not has_delivery_done
        and bool(FINAL_ACCEPTANCE_CLAIM_RE.search(_strip_folded_and_fences(body)))
    )
    if needs_independence:
        ind_problems = independence_problems(body, kind=kind, repo=repo, task=task, issue_url=issue_url)
        if ind_problems:
            return EXIT_HELD, "没发：交卷未通过「作者 ≠ 审者 ≠ 真机验者」独立性硬门禁：\n- " + "\n- ".join(ind_problems)
        rev_problems = delivery_review_approval_problems(body, repo=repo, task=task, issue_url=issue_url)
        if rev_problems:
            return EXIT_HELD, "没发：交卷未通过「终版 HEAD 已过审」硬门禁：\n- " + "\n- ".join(rev_problems)
    delivery_key = ""
    delivery_meta: dict[str, Any] = {}
    if kind == "delivery-done":
        delivery_key, delivery_meta = _delivery_fingerprint(repo, task, issue_url, body)
        dup_delivery = _duplicate_delivery_reason(sent, issue_url, delivery_key, delivery_meta)
        if dup_delivery:
            return EXIT_HELD, dup_delivery
    guard_problems = note_content_guard_problems(body, kind=kind, jev=jev)
    if guard_problems:
        return EXIT_HELD, "没发：评论内容未通过出门安全与可读性把关：\n- " + "\n- ".join(guard_problems)
    unknown = [text for verdict, text in results if verdict == "unknown"]
    if unknown:
        body += "\n\n自查没查出来的：\n" + "\n".join(f"- {text}" for text in unknown)
    # 摘要仍对不含隐藏标签的正文计算，兼容历史 notes.jsonl 去重记录。
    digest = hashlib.sha256(body.encode()).hexdigest()
    same = next((item for item in sent if item["sha256"] == digest and item["issue"] == issue_url), None)
    if same:
        return EXIT_HELD, f"没发：同样的内容已经发过 {same['link']}"
    link = _WR.post_note(_WR.parse_issue(issue_url), f"{body}\n\n{format_kind_tag(kind)}")
    log.parent.mkdir(parents=True, exist_ok=True)
    note_record: dict[str, Any] = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "issue": issue_url,
        "kind": kind,
        "link": link,
        "sha256": digest,
    }
    if delivery_key:
        note_record["delivery_key"] = delivery_key
        note_record["delivery_meta"] = delivery_meta
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(note_record, ensure_ascii=False) + "\n")
    # 免打扰下 step-done 与 record 仅留 GitLab 存档，不更新「最近用户通知」，以免冲掉上一条真正发给用户的待办或答复记录。
    if kind != "record" and (mode == VERBOSE or kind in QUIET_NOTIFY_KINDS):
        state_set(repo, task, "最近用户通知", f"{link} 类别={KINDS[kind]}")
    if kind == "todo":
        _sync_issue_stage_best_effort(
            issue_url,
            _GP.WAITING_LABEL,
            ensure_type=_GP.task_in_delivery_mode(repo, task),
            remove_memo=False,
        )
    elif kind == "delivery-done":
        _sync_issue_stage_best_effort(
            issue_url,
            _GP.READY_TO_SHIP_LABEL,
            ensure_type=True,
            remove_memo=True,
        )
    return EXIT_OK, link


# ---------- 30 秒恢复现场 HTML ----------

BRIEF_STAGES = (
    ("understand", "1. 理解卡与判定", ("理解", "判定", "对话", "澄清", "方案中", "待开始")),
    ("plan", "2. 方案与用例", ("方案", "用例", "spec", "§1", "§2", "§3", "§4", "§5")),
    ("dev", "3. 开发红绿", ("开发", "修复", "实现", "红证", "§6", "debug")),
    ("verify", "4. 评审与验收", ("评审", "测试", "验收", "冒烟", "§7", "§8")),
    ("ship", "5. 汇总与上线", ("汇总", "待上线", "上线", "交付", "完成", "收尾", "§9")),
)


def _infer_stage_index(stage_text: str) -> int:
    low = (stage_text or "").lower()
    # 从后往前匹配，避免「方案路径开发中」误落在前段
    for idx in range(len(BRIEF_STAGES) - 1, -1, -1):
        if any(k in low for k in BRIEF_STAGES[idx][2]):
            return idx
    return 0


def _clean_bullets(lines: Sequence[str], *, limit: int = 12) -> list[str]:
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("<!--") or s.startswith("```"):
            continue
        if s.startswith(("- ", "* ")):
            s = s[2:].strip()
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _extract_field_value(text: str, labels: Sequence[str]) -> str:
    for label in labels:
        m = re.search(rf"(?m)^\s*(?:[-*]\s*)?(?:\*\*)?{re.escape(label)}(?:\*\*)?\s*[：:]\s*(.+)$", text)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def _pick_sections(sections: Sequence[tuple[str, list[str]]], keywords: Sequence[str]) -> list[tuple[str, list[str]]]:
    matched: list[tuple[str, list[str]]] = []
    for heading, body in sections:
        title = heading.lstrip("#").strip()
        if any(k in title for k in keywords):
            cleaned = _clean_bullets(body, limit=10)
            if cleaned:
                matched.append((title, cleaned))
    return matched


def render_brief_html(state_file: Path, *, repo: str = "", task: str = "") -> str:
    """将 STATE.md 及同目录交付证据渲染为单文件「30 秒恢复现场」交互 HTML。"""
    if not state_file.is_file():
        raise RecordError(f"找不到 STATE 文件：{state_file}")
    raw = state_file.read_text(encoding="utf-8")
    top = read_top(raw)
    preamble, sections = _split_h2_sections(raw)
    title_line = next((ln[2:].strip() for ln in preamble if ln.startswith("# ")), "")
    task_name = task or state_file.parent.name
    display_title = title_line or f"{task_name} 恢复现场"

    stage = top.get("当前阶段") or "未写明"
    next_action = top.get("下一动作") or "未写明"
    waiting_user = top.get("待用户事项") or "无"
    notify = top.get("通知模式") or QUIET
    last_notice = top.get("最近用户通知") or "无"
    has_waiting = waiting_user.strip() not in ("", "无", "无。")

    # 收集同目录只读补充材料（notes.jsonl / progress.json / reviews/）
    tdir = state_file.parent
    recent_notes: list[dict[str, Any]] = []
    notes_file = tdir / "notes.jsonl"
    if notes_file.is_file():
        for line in notes_file.read_text(encoding="utf-8").splitlines()[-8:]:
            if line.strip():
                try:
                    recent_notes.append(json.loads(line))
                except ValueError:
                    continue
    progress_steps: list[dict[str, Any]] = []
    issue_url = _ISSUE_URL_IN_TEXT.search(raw).group(0) if _ISSUE_URL_IN_TEXT.search(raw) else ""
    prog_file = tdir / "progress.json"
    if prog_file.is_file():
        try:
            pdata = json.loads(prog_file.read_text(encoding="utf-8"))
            issue_url = str(pdata.get("issue") or issue_url)
            progress_steps = list(pdata.get("steps") or [])
        except (OSError, ValueError):
            pass
    reviews_dir = tdir / "reviews"
    review_files = sorted(p.name for p in reviews_dir.glob("*") if p.is_file())[-8:] if reviews_dir.is_dir() else []

    decisions = _pick_sections(sections, ("关键决定", "范围", "非目标", "授权", "理解卡", "接口约定"))
    pitfalls = _pick_sections(sections, ("历史与坑", "坑", "风险", "待定", "阻塞", "回滚"))
    deliverables = _pick_sections(sections, ("来源", "基线", "分支", "汇总", "验收", "上线", "MR"))

    # 透明底结构 SVG（仅用 currentColor 与 CSS 主题变量，不画背景色块）
    active_idx = _infer_stage_index(stage)
    svg_nodes: list[str] = []
    for idx, (_key, label, _kws) in enumerate(BRIEF_STAGES):
        x = 12 + idx * 184
        is_cur = idx == active_idx
        is_done = idx < active_idx
        stroke = "var(--accent)" if is_cur else ("currentColor" if is_done else "var(--line)")
        sw = "2.2" if is_cur else "1.4"
        sub = "当前在这里" if is_cur else ("已走过" if is_done else "待进入")
        sub_color = "var(--accent)" if is_cur else "var(--muted)"
        svg_nodes.append(
            f"<rect x='{x}' y='18' width='152' height='66' rx='10' fill='none' stroke='{stroke}' stroke-width='{sw}'/>"
            f"<text x='{x + 76}' y='45' text-anchor='middle' fill='currentColor' font-size='13' font-weight='600'>{html.escape(label)}</text>"
            f"<text x='{x + 76}' y='67' text-anchor='middle' fill='{sub_color}' font-size='11.5'>{html.escape(sub)}</text>"
        )
        if idx < len(BRIEF_STAGES) - 1:
            svg_nodes.append(
                f"<line x1='{x + 156}' y1='51' x2='{x + 180}' y2='51' stroke='var(--muted)' stroke-width='1.5' marker-end='url(#arrow)'/>"
            )

    e = html.escape

    def render_section_cards(items: Sequence[tuple[str, list[str]]], empty_hint: str) -> str:
        if not items:
            return f"<div class='box muted'>{e(empty_hint)}</div>"
        parts = []
        for title, bullets in items:
            lis = "".join(f"<li>{e(b)}</li>" for b in bullets)
            parts.append(f"<div class='box'><b>{e(title)}</b><ul>{lis}</ul></div>")
        return "".join(parts)

    steps_rows = "".join(
        f"<tr><td>{idx}</td><td>{e(str(st.get('title') or ''))}</td>"
        f"<td><span class='tag'>{e(str(st.get('status') or '未标'))}</span></td>"
        f"<td>{e(str(st.get('remaining') or '—'))}</td></tr>"
        for idx, st in enumerate(progress_steps, 1)
    ) or "<tr><td colspan='4' class='empty'>单步骤或尚未写入 progress.json</td></tr>"

    notes_rows = "".join(
        f"<tr><td>{e(str(n.get('at') or ''))}</td>"
        f"<td><span class='tag'>{e(KINDS.get(str(n.get('kind') or ''), str(n.get('kind') or '')))}</span></td>"
        f"<td><a href='{e(str(n.get('link') or ''))}' target='_blank' rel='noreferrer'>{e(str(n.get('link') or ''))}</a></td></tr>"
        for n in reversed(recent_notes)
    ) or "<tr><td colspan='3' class='empty'>尚无 notes.jsonl 评论记录</td></tr>"

    # 核心四问自动提炼（缺项明标待补，避免黑盒）
    fq_what = _extract_field_value(raw, ("做了什么", "目标", "需求原文")) or f"当前处于「{stage}」，下一步：{next_action}"
    fq_why = (
        _extract_field_value(raw, ("为什么选这个做法", "理由", "关键决定"))
        or (decisions[0][1][0] if decisions else "待补：建议在 STATE.md 的「关键决定」中写清取舍与刻意不做的范围。")
    )
    fq_break = (
        _extract_field_value(raw, ("什么情况下会坏掉", "回滚方案", "高危边界", "历史与坑"))
        or (pitfalls[0][1][0] if pitfalls else "待补：建议在 STATE.md 的「历史与坑 / 风险」中写明失效条件与回滚点。")
    )
    fq_learn = (
        _extract_field_value(raw, ("这次踩坑与收获", "踩坑与收获", "收获"))
        or (f"已有 {len(review_files)} 份评审记录（{', '.join(review_files[-3:])}），收官前可补一句最值得复用的经验。"
            if review_files else "待收官前补充一句本次最值得复用的经验或避坑点。")
    )

    reply_payload = {
        "task": task_name,
        "issue_url": issue_url,
        "waiting_user": waiting_user,
    }
    reply_json = json.dumps(reply_payload, ensure_ascii=False).replace("</", "<\\/")

    return BRIEF_HTML_TEMPLATE.format(
        title=e(display_title),
        task=e(task_name),
        generated_at=e(time.strftime("%Y-%m-%d %H:%M")),
        state_path=e(str(state_file)),
        issue_link=(f"<a href='{e(issue_url)}' target='_blank' rel='noreferrer'>{e(issue_url)}</a>" if issue_url else "未登记"),
        notify=e(notify),
        stage=e(stage),
        next_action=e(next_action),
        waiting_user=e(waiting_user),
        waiting_cls=" warn-box" if has_waiting else "",
        last_notice=e(last_notice),
        svg_nodes="".join(svg_nodes),
        decisions_html=render_section_cards(decisions, "STATE.md 暂未记录「关键决定 / 刻意不做」，切回前建议先核对理解卡或 spec。"),
        pitfalls_html=render_section_cards(pitfalls, "STATE.md 暂未记录专门的「历史与坑 / 风险 / 待定清单」章节。"),
        deliverables_html=render_section_cards(deliverables, "暂无单独登记的分支 / MR / 交付物摘要。"),
        steps_rows=steps_rows,
        notes_rows=notes_rows,
        reviews_line=e("、".join(review_files) if review_files else "暂无 reviews/ 文件"),
        fq_what=e(fq_what),
        fq_why=e(fq_why),
        fq_break=e(fq_break),
        fq_learn=e(fq_learn),
        script=BRIEF_REPLY_SCRIPT.replace("__BRIEF_DATA__", reply_json),
    )


def brief_html(
    *,
    repo: Optional[str] = None,
    task: Optional[str] = None,
    state_file: Optional[str] = None,
    out_file: Optional[str] = None,
    open_browser: bool = False,
) -> Path:
    if state_file:
        st_path = Path(state_file).expanduser()
    elif repo and task:
        st_path = state_path(repo, task)
    else:
        raise RecordError("brief-html 需要传入 --state，或同时传入 --repo 和 --task")
    target = Path(out_file).expanduser() if out_file else st_path.with_name("brief.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_brief_html(st_path, repo=repo or "", task=task or ""), encoding="utf-8")
    if open_browser:
        subprocess.run(["open", str(target)], check=False)
    return target


BRIEF_REPLY_SCRIPT = """<script>
const BRIEF = __BRIEF_DATA__;
let pickedMode = "同意，按当前方案与下一步推进";

function buildReply() {
  const note = (document.getElementById("replyNote").value || "").trim();
  const prefix = BRIEF.issue_url ? `针对 ${BRIEF.task}（${BRIEF.issue_url}）：` : `针对 ${BRIEF.task}：`;
  return note ? `${prefix}${pickedMode}。补充：${note}` : `${prefix}${pickedMode}。`;
}

function syncReply() {
  document.querySelectorAll(".r-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.msg === pickedMode);
  });
  document.getElementById("previewArea").value = buildReply();
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { el.textContent = ""; }, 3000);
}

async function copyReply() {
  const text = buildReply();
  const area = document.getElementById("previewArea");
  area.value = text;
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); showToast("已复制回复指令，粘回飞书秘书或 GitLab 即可"); return; } catch (_e) {}
  }
  document.getElementById("previewWrap").classList.add("open");
  area.focus();
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_e) {}
  showToast(ok ? "已复制回复指令" : "已展开文本框，请按 Cmd+C 复制");
}

document.addEventListener("click", (ev) => {
  const btn = ev.target.closest(".r-btn");
  if (btn) { pickedMode = btn.dataset.msg; syncReply(); return; }
  if (ev.target.id === "btnCopy") { copyReply(); return; }
  if (ev.target.id === "btnPreview") { document.getElementById("previewWrap").classList.toggle("open"); }
});

document.getElementById("replyNote").addEventListener("input", syncReply);
syncReply();
</script>"""


BRIEF_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · 30 秒恢复现场</title>
<style>
:root {{
  --bg: #f7f8fa; --card: #ffffff; --ink: #1f2328; --muted: #59636e; --line: #d0d7de;
  --accent: #0969da; --warn: #9a6700; --tag-bg: #eef1f4;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0d1117; --card: #161b22; --ink: #e6edf3; --muted: #8b949e; --line: #30363d;
    --accent: #58a6ff; --warn: #d29922; --tag-bg: #21262d;
  }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--ink); font: 14px/1.6 -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; }}
main {{ max-width: 1040px; margin: 0 auto; padding: 24px 16px 136px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
h2 {{ font-size: 16.5px; margin: 22px 0 10px; }}
.sub {{ color: var(--muted); font-size: 13px; margin: 0 0 14px; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }}
.box {{ background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; }}
.box b {{ display: block; margin-bottom: 4px; }}
.warn-box {{ border-left: 4px solid var(--warn); }}
.flow-wrap {{ overflow-x: auto; }}
svg.flow {{ width: 100%; max-width: 930px; height: auto; display: block; margin: 2px auto; color: var(--ink); }}
ul {{ margin: 6px 0 0; padding-left: 18px; }}
li {{ margin: 4px 0; }}
table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }}
th, td {{ text-align: left; vertical-align: top; padding: 8px 10px; border-bottom: 1px solid var(--line); font-size: 13px; }}
th {{ color: var(--muted); background: var(--tag-bg); }}
tr:last-child td {{ border-bottom: none; }}
.tag {{ display: inline-block; padding: 1px 8px; border-radius: 99px; font-size: 12px; background: var(--tag-bg); }}
.muted, .empty {{ color: var(--muted); }}
.empty {{ text-align: center; padding: 14px; }}
a {{ color: var(--accent); word-break: break-all; }}
code {{ font: 12px ui-monospace, Menlo, monospace; background: var(--tag-bg); padding: 1px 5px; border-radius: 4px; }}
.dock {{ position: fixed; left: 0; right: 0; bottom: 0; background: var(--card); border-top: 1px solid var(--line); box-shadow: 0 -4px 18px rgba(0,0,0,.08); padding: 10px 16px; z-index: 50; }}
.dock-in {{ max-width: 1040px; margin: 0 auto; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; }}
.r-btns {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.r-btn, .dock-btn {{ cursor: pointer; border: 1px solid var(--line); background: var(--card); color: var(--ink); border-radius: 7px; padding: 4px 10px; font-size: 12.5px; }}
.r-btn.active, .dock-btn.primary {{ background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }}
.r-note {{ flex: 1; min-width: 220px; border: 1px solid var(--line); background: var(--bg); color: var(--ink); border-radius: 7px; padding: 5px 9px; font-size: 12.5px; }}
.toast {{ font-size: 12px; color: var(--accent); font-weight: 600; }}
.preview-wrap {{ max-width: 1040px; margin: 8px auto 0; display: none; }}.preview-wrap.open {{ display: block; }}
.preview-area {{ width: 100%; min-height: 70px; border: 1px solid var(--line); border-radius: 8px; padding: 8px; background: var(--bg); color: var(--ink); font: 12px/1.5 ui-monospace, Menlo, monospace; }}
</style>
</head>
<body>
<main>
  <h1>{title} · 30 秒恢复现场</h1>
  <p class="sub">任务：<code>{task}</code> · 生成于 {generated_at} · 通知模式：{notify} · 工单：{issue_link}<br>源文件：<code>{state_path}</code></p>

  <h2>1. 现在在哪（一眼看清进度与卡点）</h2>
  <div class="box flow-wrap" style="margin-bottom:12px">
    <svg class="flow" viewBox="0 0 924 102" role="img" aria-label="任务所处交付阶段流程图">
      <defs>
        <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="currentColor"/>
        </marker>
      </defs>
      {svg_nodes}
    </svg>
  </div>
  <div class="grid">
    <div class="box"><b>当前阶段</b>{stage}</div>
    <div class="box"><b>下一步动作</b>{next_action}</div>
    <div class="box{waiting_cls}"><b>等你处理</b>{waiting_user}</div>
    <div class="box"><b>最近用户通知</b>{last_notice}</div>
  </div>

  <h2>2. 关键决定与刻意没做什么</h2>
  <div class="grid">{decisions_html}</div>

  <h2>3. 踩坑、风险与证据速查</h2>
  <div class="grid" style="margin-bottom:12px">{pitfalls_html}{deliverables_html}</div>
  <div class="box" style="margin-bottom:12px"><b>评审记录文件</b>{reviews_line}</div>
  <table style="margin-bottom:12px">
    <thead><tr><th style="width:52px">#</th><th>步骤</th><th style="width:96px">状态</th><th>剩余事项</th></tr></thead>
    <tbody>{steps_rows}</tbody>
  </table>
  <table>
    <thead><tr><th style="width:150px">时间</th><th style="width:110px">类别</th><th>最近已发 GitLab 评论</th></tr></thead>
    <tbody>{notes_rows}</tbody>
  </table>

  <h2>4. 核心四问自检</h2>
  <div class="grid">
    <div class="box"><b>做了什么</b>{fq_what}</div>
    <div class="box"><b>为什么选这个做法</b>{fq_why}</div>
    <div class="box"><b>什么情况下会坏掉</b>{fq_break}</div>
    <div class="box"><b>这次踩坑与收获</b>{fq_learn}</div>
  </div>
</main>

<div class="dock">
  <div class="dock-in">
    <div class="r-btns">
      <button type="button" class="r-btn" data-msg="同意，按当前方案与下一步推进">同意推进</button>
      <button type="button" class="r-btn" data-msg="按你的建议处理">按建议执行</button>
      <button type="button" class="r-btn" data-msg="先暂停，按以下补充调整">先暂停调整</button>
    </div>
    <input type="text" class="r-note" id="replyNote" placeholder="可选补充一句给调度者或飞书秘书的话…">
    <span class="toast" id="toast" role="status" aria-live="polite"></span>
    <button type="button" class="dock-btn" id="btnPreview">查看文本</button>
    <button type="button" class="dock-btn primary" id="btnCopy">一键复制回复指令</button>
  </div>
  <div class="preview-wrap" id="previewWrap"><textarea class="preview-area" id="previewArea" readonly></textarea></div>
</div>
{script}
</body>
</html>
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", required=True, help="主仓库路径（INDEX 与 STATE 所在）")
    common.add_argument("--task", required=True, help="任务标识，如 frontend-web-v1-478")
    add = sub.add_parser("index-add", parents=[common])
    add.add_argument("--input", required=True, help="输入原文")
    add.add_argument("--status", default="in-progress")
    add.add_argument("--queued", action="store_true", help="排队行：调度者列留空，等下一个入口领取")
    add.add_argument("--scheduler", help="调度者登记名；默认取当前 pane 上的调度者")
    change = sub.add_parser("index-set", parents=[common])
    change.add_argument("--status", required=True)
    change.add_argument("--scheduler")
    top = sub.add_parser("state-set", parents=[common])
    top.add_argument("--field", required=True, choices=TOP_FIELDS)
    top.add_argument("--value", required=True)
    compact = sub.add_parser("state-compact", parents=[common])
    compact.add_argument("--max-lines", type=int, default=AUTO_COMPACT_LINES)
    compact.add_argument("--keep-sections", type=int, default=DEFAULT_KEEP_SECTIONS)
    compact.add_argument("--keep-bullets", type=int, default=DEFAULT_KEEP_BULLETS)
    post = sub.add_parser("note", parents=[common])
    post.add_argument("--issue", required=True)
    post.add_argument("--kind", required=True, choices=sorted(KINDS))
    post.add_argument("--body-file", required=True)
    post.add_argument("--will", action="append", default=[])
    pre = sub.add_parser("preflight")
    pre.add_argument("--will", action="append", required=True)
    card = sub.add_parser("card-check")
    card.add_argument("--file", required=True, help="arch 验收卡/需求理解卡的落盘文件")
    rel = sub.add_parser("release-check")
    rel.add_argument("--repo", required=True, help="仓库或工作树路径")
    rel.add_argument("--release", required=True, help="汇总分支名或引用，如 release-47")
    rel.add_argument("--base", default="origin/main", help="上线基准引用，默认 origin/main")
    rel.add_argument("--develop", help="测试分支引用，如 origin/develop")
    rel.add_argument("--commit", action="append", required=True, help="已批准的步骤源 SHA（可多次传入）")
    rel.add_argument("--task", help="可选任务标识（缺省按 release-<编号> 自动匹配 .hwf/tmp/ 下任务目录核验过审状态）")
    rel.add_argument("--task-dir", help="可选任务临时目录绝对路径（跨仓任务指向主仓 .hwf/tmp/<任务> 以核验闭环过审记录）")
    rel.add_argument("--no-fetch", action="store_true", help="跳过 git fetch origin")
    prog = sub.add_parser("progress", parents=[common])
    prog.add_argument("--issue", help="根 issue URL；第一次必填")
    prog.add_argument("--steps-file", help="步骤 JSON；第一次或步骤变化时给")
    splan = sub.add_parser("split-plan", parents=[common], help="登记已获用户批准的大任务拆解计划并同步进度区")
    splan.add_argument("--issue", required=True, help="父单（根 issue）URL")
    splan.add_argument("--plan-file", required=True, help="拆解计划 JSON（含 release_mode、approved_by、steps）")
    splan.add_argument("--no-sync", action="store_true", help="只落盘 progress.json 与拆解索引，不立刻回写 GitLab 描述")
    splan.add_argument(
        "--allow-reset-completed",
        action="store_true",
        help="显式允许新批次复用与上一批已完成步骤完全相同的标题并重置为 pending（默认阻止以防重复派单）",
    )
    brief = sub.add_parser("brief-html", help="从 STATE.md 生成单文件「30 秒恢复现场」交互 HTML")
    brief.add_argument("--repo", help="主仓库路径（与 --task 同传）")
    brief.add_argument("--task", help="任务标识（与 --repo 同传）")
    brief.add_argument("--state", help="直接指定 STATE.md 路径（替代 --repo/--task）")
    brief.add_argument("--out", help="输出 HTML 路径，默认写到 STATE.md 同目录的 brief.html")
    brief.add_argument("--open", action="store_true", help="生成后用系统默认浏览器打开")
    opts = parser.parse_args(argv)
    try:
        if getattr(opts, "task", None) and getattr(opts, "repo", None):
            opts.task = normalize_task_id(opts.repo, opts.task)
        if opts.command == "index-add":
            print(index_add(opts.repo, opts.task, opts.input, opts.status, opts.queued, opts.scheduler))
        elif opts.command == "index-set":
            index_set(opts.repo, opts.task, opts.status, opts.scheduler)
            print(f"INDEX 已改为：{opts.status}")
        elif opts.command == "state-set":
            hold = check_waiting_unanswered_note(opts.repo, opts.task, opts.field, opts.value)
            if hold:
                print(hold)
                return EXIT_HELD
            state_set(opts.repo, opts.task, opts.field, opts.value)
            print(f"STATE 顶部「{opts.field}」已更新")
        elif opts.command == "state-compact":
            res = state_compact(opts.repo, opts.task, max_lines=opts.max_lines,
                                keep_sections=opts.keep_sections, keep_bullets=opts.keep_bullets)
            if res["compacted"]:
                print(f"STATE.md 已归档瘦身：{res['before_lines']} -> {res['after_lines']} 行（{res['history_path']}）")
            else:
                print(f"STATE.md 无需归档（{res['before_lines']} 行）")
        elif opts.command == "note":
            code, text = note(opts.repo, opts.task, opts.issue, opts.kind,
                              Path(opts.body_file).read_text(encoding="utf-8"), opts.will)
            print(text)
            return code
        elif opts.command == "progress":
            steps = json.loads(Path(opts.steps_file).read_text(encoding="utf-8")) if opts.steps_file else None
            print(f"进度区已更新并回读：{progress(opts.repo, opts.task, opts.issue, steps)}")
        elif opts.command == "split-plan":
            plan_data = json.loads(Path(opts.plan_file).read_text(encoding="utf-8"))
            saved_plan = split_plan(
                opts.repo,
                opts.task,
                opts.issue,
                plan_data,
                sync_issue=not opts.no_sync,
                allow_reset_completed=bool(opts.allow_reset_completed),
            )
            mode_label = "分开上线（独立 release）" if saved_plan["release_mode"] == "independent" else "一起上线（共用根 release）"
            print(
                f"拆解计划已落盘（{mode_label}，共 {len(saved_plan['steps'])} 个子单，"
                f"并发上限 {saved_plan['max_concurrency']}）：{saved_plan['issue']}"
            )
        elif opts.command == "card-check":
            problems = card_check(Path(opts.file).read_text(encoding="utf-8"))
            for problem in problems:
                print(f"缺：{problem}")
            if problems:
                return EXIT_HELD
            print("需求理解卡齐全，验收条件：")
            sections = card_sections(Path(opts.file).read_text(encoding="utf-8"))
            print(sections["验收条件"])
            print("验收前提：")
            print(sections["验收前提"])
        elif opts.command == "release-check":
            report = release_check(opts.repo, opts.release, opts.base, opts.commit,
                                   develop=opts.develop, fetch=not opts.no_fetch,
                                   task=opts.task, task_dir=opts.task_dir)
            print(format_release_check(report))
            return EXIT_HELD if report["problems"] else EXIT_OK
        elif opts.command == "brief-html":
            out = brief_html(
                repo=opts.repo,
                task=opts.task,
                state_file=opts.state,
                out_file=opts.out,
                open_browser=opts.open,
            )
            print(str(out))
            return EXIT_OK
        else:
            results = preflight(opts.will)
            labels = {"ok": "能做", "no": "做不了", "autoclose": "禁止（会自动关单）", "unknown": "无法确认"}
            for verdict, text in results:
                print(f"{labels[verdict]}：{text}")
            return EXIT_HELD if any(verdict != "ok" for verdict, _ in results) else EXIT_OK
    except (RecordError, _WR.WrapupError, OSError, ValueError, KeyError) as error:
        print(f"task-record failed: {error}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
