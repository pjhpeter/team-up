"""核心状态文档（INDEX.md / STATE.md / progress.json / role-ledger.jsonl）唯一真相源。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping, NamedTuple, Optional, Sequence

from .io import JSON_CACHE, IncrementalJsonlIndex, StatCache, atomic_write_text, file_lock, parse_iso_ts
from .io import read_json_dict, register_cache_clearer

NAME_PREFIX = "delivery-scheduler-"
TERMINAL_STATUS = ("done", "delivered", "closed", "cancelled")
ACTIVE_DELIVERY_STATUS = (
    "in-progress", "active", "running", "delivering", "developing",
    "testing", "reviewing", "fixing", "debugging",
    "进行中", "开发中", "测试中", "方案中", "评审中", "验收中",
    "修复中", "排障中", "排查中", "调试中", "交付中", "推进中",
    "实现中", "联调中", "收尾中", "合入中", "拆单中", "处理中",
    "执行中", "等待子单", "等子单", "子单推进中", "交付模式",
)
INDEX_RELATIVE = Path(".hwf/tmp/INDEX.md")
INDEX_HEADER = "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
TOP_OPEN, TOP_CLOSE = "<!-- hwf:top 本段只由 task-record.py 改 -->", "<!-- /hwf:top -->"
LEGACY_AGY_TOP_OPEN, LEGACY_AGY_TOP_CLOSE = "<!-- hwf-state-top -->", "<!-- /hwf-state-top -->"

CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BARE_ISSUE_TASK_RE = re.compile(r"^(?:issue-|#)?(\d+)$", re.I)
SCHEDULER_NAME_RE = re.compile(rf"{re.escape(NAME_PREFIX)}[A-Za-z0-9_-]+")
ISSUE_URL_RE = re.compile(r"https?://(?P<host>[^/\s]+)/(?P<project>[^\s]+?)/-/(?:issues|work_items)/(?P<iid>\d+)")
DATE_CELL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNICODE_LINE_SEPS_RE = re.compile(r"[\x0b\x0c\x1c-\x1f\x85\u2028\u2029]+")
_FENCE_BLOCK_RE = re.compile(r"(^|\n)([ \t]*(`{3,}|~{3,})[^\n]*\n.*?\n[ \t]*\3[ \t]*(?=\n|$))", re.S)
_TOP_OPEN_ANY_RE = re.compile(r"<!--\s*hwf:top\b[^>]*-->")
KIND_TAG_RE = re.compile(r"<!--\s*hwf-kind:([a-z0-9_-]+)\s*-->", re.I)
NO_USER_TODO_RE = re.compile(
    r"^(?:"
    r"(?:当前|目前|暂|暂时)?(?:无|暂无|没有)(?:待用户(?:事项|处理))?"
    r"|(?:当前|目前|暂|暂时)?(?:无需|暂无需|不需要|不用)(?:用户|你|人工)?(?:处理|操作|介入|确认|拍板|动作)"
    r"|none|n/?a|[-—–]+"
    r")(?:[。.;；\s]|（[^）]*）|\([^)]*\))*$",
    re.I,
)
_TOP_FIELD_RE = re.compile(r"^\s*-\s*([^：:]+)[：:](.*)$")
_LEDGER_IID_RE = re.compile(r"#(\d+)")

STEP_STATUS_TO_STATE: dict[str, str] = {
    "pending": "pending", "未开始": "pending", "待开始": "pending", "排队中": "pending", "running": "running",
    "进行中": "running", "blocked": "blocked", "阻塞": "blocked", "待处理": "blocked", "done": "done",
    "已完成": "done", "已交付": "done", "已合并": "done", "failed": "failed", "失败": "failed",
    "cancelled": "cancelled", "已取消": "cancelled",
}
STEP_STATE_TO_LABEL: dict[str, str] = {
    "pending": "未开始", "running": "进行中", "blocked": "阻塞", "done": "已完成", "failed": "失败", "cancelled": "已取消",
}


def clean_index_status(status: Any) -> str:
    return str(status or "").strip().lstrip("*`_~").strip().lower()


def is_terminal_status(status: Any) -> bool:
    return clean_index_status(status).startswith(TERMINAL_STATUS)


def is_cancelled_status(status: Any) -> bool:
    return clean_index_status(status).startswith("cancelled")


def is_active_delivery_status(status: Any) -> bool:
    return clean_index_status(status).startswith(ACTIVE_DELIVERY_STATUS)


def canon_issue_url(url: Any) -> str:
    return str(url or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/").replace("/-/work_items/", "/-/issues/")


class IndexRow(NamedTuple):
    task: str
    scheduler: str
    status: str

    @property
    def open(self) -> bool:
        return not is_terminal_status(self.status)


def sanitize_cell(text: str) -> str:
    flat = str(text or "").replace("\r", "").replace("\n", "\\n")
    return _UNICODE_LINE_SEPS_RE.sub(" ", flat).replace("|", "\\|").strip()


def split_pipe_row(line: str) -> list[str]:
    if not line.startswith("|"):
        return []
    cols = CELL_SPLIT_RE.split(line)[1:]
    return cols[:-1] if cols and cols[-1].strip() == "" else cols


def extract_scheduler_names(cell: str) -> list[str]:
    return SCHEDULER_NAME_RE.findall(cell or "")


def resolve_scheduler_identity(
    explicit: Any = None,
    *,
    pane_id: str = "",
    list_agents_fn: Optional[Callable[[], Sequence[Mapping[str, Any]]]] = None,
) -> tuple[str, str]:
    """解析并校验调度者名称：合法 delivery-scheduler-* 直通，传终端号时反查其调度者名，否则报错。"""
    def _lookup(pid: str) -> tuple[Optional[Mapping[str, Any]], str]:
        if not pid or list_agents_fn is None:
            return None, ""
        try:
            agents = list_agents_fn() or ()
        except Exception as exc:
            return None, str(exc)
        for ag in agents:
            if not isinstance(ag, Mapping):
                continue
            if pid in (str(ag.get("pane_id") or "").strip(), str(ag.get("address") or "").strip()):
                return ag, ""
        return None, ""

    if explicit is not None and explicit != "":
        raw = str(explicit).strip().strip("`").strip()
        if not raw:
            raise ValueError(f"无效的 --scheduler={explicit!r}：不能为空白，须为 {NAME_PREFIX}* 名称或省略")
        if SCHEDULER_NAME_RE.fullmatch(raw):
            return raw, ""
        hit, err = _lookup(raw)
        if hit is not None:
            name = str(hit.get("name") or "").strip()
            if SCHEDULER_NAME_RE.fullmatch(name):
                return name, raw
            raise ValueError(
                f"终端 {raw} 对应「{name or '未命名终端'}」，不是 {NAME_PREFIX}* 调度者；"
                f"请传 {NAME_PREFIX}* 名称或省略由 HC_TERMINAL_ID 自动识别"
            )
        detail = f"（反查终端失败：{err}）" if err else ""
        raise ValueError(
            f"无效的 --scheduler={raw!r}{detail}：须为 {NAME_PREFIX}* 名称（或在线调度者终端 ID），"
            "也可省略由 HC_TERMINAL_ID 自动识别"
        )

    pane = str(pane_id or "").strip()
    if not pane:
        raise ValueError(f"无法识别调度者（未设置 HC_TERMINAL_ID），请传 --scheduler {NAME_PREFIX}*")
    hit, err = _lookup(pane)
    if err:
        raise ValueError(f"查询当前终端 {pane} 失败（{err}）；请传 --scheduler {NAME_PREFIX}*")
    name = str(hit.get("name") or "").strip() if hit is not None else ""
    if not SCHEDULER_NAME_RE.fullmatch(name):
        who = f"（{name or '未命名终端'}）" if hit is not None else ""
        raise ValueError(f"当前终端 {pane}{who}非调度者；请传 --scheduler {NAME_PREFIX}*")
    return name, pane


def parse_index_row(line: str, *, allow_legacy_5col: bool = False) -> Optional[IndexRow]:
    if len(cols := split_pipe_row(line)) < 4:
        return None
    c0 = cols[0].strip().strip("`")
    is_legacy = allow_legacy_5col and len(cols) >= 5 and bool(DATE_CELL_RE.match(c0))
    task, sched_col, status = (
        (cols[1].strip().strip("`"), cols[3], cols[4].strip().strip("`"))
        if is_legacy else (c0, cols[2], cols[3].strip().strip("`"))
    )
    if not TASK_ID_RE.fullmatch(task):
        return None
    names = extract_scheduler_names(sched_col)
    head = sched_col.split("/", 1)[0].strip().strip("`")
    return IndexRow(task, names[0] if names else (head if head and not head.startswith("-") else ""), status)


class IndexStore(StatCache):
    """INDEX.md 带指纹缓存的唯一读写存储。"""

    def invalidate(self, repo: str | Path) -> None:  # type: ignore[override]
        super().invalidate(Path(repo) / INDEX_RELATIVE, False, True)

    def _load(
        self, repo: str | Path, *, allow_legacy_5col: bool = False
    ) -> tuple[tuple[IndexRow, ...], dict[str, IndexRow]]:
        def _parse(p: Path) -> tuple[tuple[IndexRow, ...], dict[str, IndexRow]]:
            rows = tuple(
                r for ln in p.read_text(encoding="utf-8").split("\n")
                if (r := parse_index_row(ln.rstrip("\r"), allow_legacy_5col=allow_legacy_5col)) is not None
            )
            return rows, {r.task: r for r in rows}
        return self.get(Path(repo) / INDEX_RELATIVE, _parse, tag=allow_legacy_5col, default=((), {}))

    def read_index(self, repo: str | Path, *, allow_legacy_5col: bool = False) -> list[IndexRow]:
        return list(self._load(repo, allow_legacy_5col=allow_legacy_5col)[0])

    def latest_rows(self, repo: str | Path, *, allow_legacy_5col: bool = False) -> dict[str, IndexRow]:
        return dict(self._load(repo, allow_legacy_5col=allow_legacy_5col)[1])

    def active_rows(self, repo: str | Path, *, allow_legacy_5col: bool = False) -> list[IndexRow]:
        return [r for r in self._load(repo, allow_legacy_5col=allow_legacy_5col)[1].values() if r.open]

    def append_row(
        self, repo: str | Path, task: str, text: str, owner_cell: str, status: str,
        *, owner_scheduler: str = "", reject_duplicate: bool = True,
    ) -> str:
        if owner_scheduler and not SCHEDULER_NAME_RE.fullmatch(owner_scheduler):
            raise ValueError(f"无效的调度者名称：{owner_scheduler!r}（须符合 {NAME_PREFIX}*）")
        path = Path(repo) / INDEX_RELATIVE
        path.parent.mkdir(parents=True, exist_ok=True)
        line = f"| `{task}` | {sanitize_cell(text)} | {owner_cell} | {sanitize_cell(status)} |\n"
        with file_lock(path.parent / "INDEX.lock"):
            if (
                reject_duplicate and owner_scheduler
                and (prev := self._load(repo)[1].get(task)) and prev.scheduler == owner_scheduler
            ):
                raise ValueError(f"INDEX 里 {task} 已经记在你名下，改状态用 index-set")
            if not path.exists() or path.stat().st_size == 0:
                atomic_write_text(path, INDEX_HEADER + line)
            else:
                with path.open("ab+") as fh:
                    fh.seek(-1, os.SEEK_END)
                    fh.write((b"\n" if fh.read(1) != b"\n" else b"") + line.encode("utf-8"))
            self.invalidate(repo)
        return line.strip()

    def update_status(
        self, repo: str | Path, task: str, scheduler: str, status: str, *, require_owner_match: bool = True
    ) -> None:
        path = Path(repo) / INDEX_RELATIVE
        with file_lock(path.parent / "INDEX.lock"):
            if not path.exists():
                raise LookupError(f"INDEX 不存在：{path}")
            lines = path.read_text(encoding="utf-8").rstrip("\n").split("\n")
            for idx in range(len(lines) - 1, -1, -1):
                if (row := parse_index_row(lines[idx].rstrip("\r"))) and row.task == task:
                    if require_owner_match and scheduler and row.scheduler and row.scheduler != scheduler:
                        raise PermissionError(f"{task} 在 INDEX 中归属 {row.scheduler}，不是 {scheduler}")
                    cols = split_pipe_row(lines[idx].rstrip("\r"))
                    cols[3] = f" {sanitize_cell(status)} "
                    lines[idx] = "|" + "|".join(cols) + "|"
                    atomic_write_text(path, "\n".join(lines) + "\n")
                    self.invalidate(repo)
                    return
            raise LookupError(f"INDEX 里找不到 {task} 的行")


INDEX_STORE = IndexStore()
register_cache_clearer(INDEX_STORE.clear)


def state_path(repo: str | Path, task: str) -> Path:
    return Path(repo) / ".hwf/tmp" / task / "STATE.md"

def state_history_path(repo: str | Path, task: str) -> Path:
    return Path(repo) / ".hwf/tmp" / task / "STATE-history.md"

def _find_top_span(text: str, *, allow_legacy_agy_marker: bool = False) -> Optional[tuple[int, int, str, str]]:
    if (m := _TOP_OPEN_ANY_RE.search(text)) and (end := text.find(TOP_CLOSE, m.end())) >= 0:
        return m.start(), end, m.group(0), TOP_CLOSE
    if allow_legacy_agy_marker and (s := text.find(LEGACY_AGY_TOP_OPEN)) >= 0:
        if (e := text.find(LEGACY_AGY_TOP_CLOSE, s + len(LEGACY_AGY_TOP_OPEN))) >= 0:
            return s, e, LEGACY_AGY_TOP_OPEN, LEGACY_AGY_TOP_CLOSE
    return None

def read_state_top(text: str, *, allow_legacy_agy_marker: bool = False) -> dict[str, str]:
    if (span := _find_top_span(text, allow_legacy_agy_marker=allow_legacy_agy_marker)) is None:
        return {}
    return {
        m.group(1).strip(): m.group(2).strip()
        for line in text[span[0] + len(span[2]) : span[1]].split("\n")
        if (m := _TOP_FIELD_RE.match(line.rstrip("\r")))
    }


def write_state_top(path: Path, updates: dict[str, str], *, title: str = "") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_name("STATE.lock")):
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        fields = read_state_top(old)
        fields.update((str(k).strip(), sanitize_cell(str(v)).replace("\\|", "|")) for k, v in updates.items())
        block = "\n".join([TOP_OPEN, *(f"- {k}：{v}" for k, v in fields.items()), TOP_CLOSE])
        if (span := _find_top_span(old)) is not None:
            new_text = old[: span[0]] + block + old[span[1] + len(span[3]) :]
        else:
            new_text = f"{block}\n\n{old}" if old else (f"# {title}\n\n{block}\n" if title else f"{block}\n")
        atomic_write_text(path, new_text)
        return new_text


class StateSourceCache(StatCache):
    def get(self, path: Path) -> tuple[str, frozenset[str]]:  # type: ignore[override]
        def _load(p: Path) -> tuple[str, frozenset[str]]:
            text = p.read_text(encoding="utf-8", errors="replace")
            return text, frozenset(m.group(0) for m in ISSUE_URL_RE.finditer(text))
        return super().get(path, _load, default=("", frozenset()))


STATE_SOURCE_CACHE = StateSourceCache()
register_cache_clearer(STATE_SOURCE_CACHE.clear)


def legacy_task_id_for(url: str) -> Optional[str]:
    m = ISSUE_URL_RE.search(url or "")
    return f"{m.group('project').strip('/').replace('/', '-')}-{m.group('iid')}" if m else None

def task_id_for(url: str) -> Optional[str]:
    if not (m := ISSUE_URL_RE.search(url or "")):
        return None
    proj, iid = m.group("project").strip("/"), m.group("iid")
    enc = proj.replace("/", "--")
    return f"{enc}-{hashlib.sha256(proj.encode()).hexdigest()[:6]}-{iid}" if "--" in proj else f"{enc}-{iid}"

def task_id_candidates(url: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x for x in (task_id_for(url), legacy_task_id_for(url)) if x))


_SHORT_NUMERIC_TASK_RE = re.compile(r"^\d+$")


def resolve_task_id(repo: str | Path, task: str) -> str:
    """规范化任务标识：纯数字短号仅在唯一匹配含 STATE.md 的 *-<num> 目录时展开，否则拒绝防建脏目录。"""
    raw = str(task or "").strip()
    if not raw or not _SHORT_NUMERIC_TASK_RE.fullmatch(raw):
        return raw
    tmp_root = Path(repo).expanduser().resolve() / ".hwf/tmp"
    if not tmp_root.is_dir():
        raise ValueError(
            f"禁止使用纯数字短号 --task {raw!r}（请传完整 task_id，例如 <project>-{raw}，避免误建 .hwf/tmp/{raw} 脏目录）"
        )
    matches = sorted(
        d.name
        for d in tmp_root.iterdir()
        if d.is_dir() and d.name != raw and d.name.endswith(f"-{raw}") and (d / "STATE.md").is_file()
    )
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"短号 --task {raw!r} 匹配到多个任务目录（{', '.join(matches)}），请传入完整 task_id")
    raise ValueError(
        f"禁止使用纯数字短号 --task {raw!r}（未在 {tmp_root} 找到唯一含 STATE.md 的 *-{raw} 目录，请传完整 task_id）"
    )

def normalize_step_status(raw: Any) -> str:
    key = str(raw or "pending").strip()
    if (state := STEP_STATUS_TO_STATE.get(key) or STEP_STATUS_TO_STATE.get(key.lower())) is None:
        raise ValueError(f"步骤状态不支持：{raw}")
    return state


def normalize_step_commits(commits: Any, default_project: str = "") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in commits if isinstance(commits, list) else ():
        if isinstance(item, dict) and (sha := str(item.get("sha") or "").strip()):
            out.append({"project": str(item.get("project") or default_project).strip(), "sha": sha})
        elif isinstance(item, str) and (sha := item.strip()):
            out.append({"project": default_project, "sha": sha})
    return out


def validate_step_dag(steps: Sequence[dict[str, Any]]) -> list[str]:
    n, adj, errors = len(steps), {i: [] for i in range(1, len(steps) + 1)}, []
    for idx, step in enumerate(steps, 1):
        if not isinstance(deps := step.get("blocked_by") or [], list):
            errors.append(f"第 {idx} 步 blocked_by 不是列表")
            continue
        for dep in deps:
            if isinstance(dep, bool) or not isinstance(dep, int) or not (1 <= dep <= n) or dep == idx:
                errors.append(f"第 {idx} 步依赖编号非法或越界：{dep!r}")
            else:
                adj[idx].append(dep)
    if errors:
        return errors
    color: dict[int, int] = {}

    def _cyc(u: int) -> bool:
        color[u] = 1
        hit = any(color.get(v, 0) == 1 or (color.get(v, 0) == 0 and _cyc(v)) for v in adj[u])
        color[u] = 2
        return hit

    return ["拆单步骤依赖存在循环"] if any(color.get(u, 0) == 0 and _cyc(u) for u in adj) else []

def normalize_wait_for_packages(val: Any) -> list[dict[str, str]]:
    """规范化步骤前置发包条件 wait_for_package，返回 [{"name", "version"?, "project"?}, ...]。"""
    if val is None or val == "" or val == []:
        return []
    raw_items = [val] if isinstance(val, (str, dict)) else list(val) if isinstance(val, (list, tuple)) else None
    if raw_items is None:
        raise ValueError("wait_for_package 须为字符串、对象或数组")
    out: list[dict[str, str]] = []
    for item in raw_items:
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            proj = ""
            if ":" in text:
                left, right = text.split(":", 1)
                if "/" in left and right.strip():
                    proj, text = left.strip().strip("/"), right.strip()
            ver = ""
            at = text.rfind("@")
            if at > 0:
                name, ver = text[:at].strip(), text[at + 1 :].strip()
                if not ver:
                    raise ValueError(f"wait_for_package 版本不能为空：{item!r}")
            else:
                name = text
            if not name:
                raise ValueError(f"wait_for_package 包名不能为空：{item!r}")
            entry = {"name": name}
            if ver:
                entry["version"] = ver
            if proj:
                entry["project"] = proj
            out.append(entry)
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            if not name:
                raise ValueError(f"wait_for_package 缺 name：{item!r}")
            ver = str(item.get("version") or "").strip()
            proj = str(item.get("project") or "").strip().strip("/")
            entry = {"name": name}
            if ver:
                entry["version"] = ver
            if proj:
                entry["project"] = proj
            out.append(entry)
        else:
            raise ValueError(f"wait_for_package 条目格式非法：{item!r}")
    return out


def step_child_key(step: Mapping[str, Any], default_project: str = "") -> str:
    """生成跨仓无碰撞的步骤子单键（优先规范 child_url，其次 project#child）。"""
    if not isinstance(step, Mapping):
        return ""
    if cu := canon_issue_url(step.get("child_url")):
        if tr := parse_issue_triple(cu):
            return f"{tr[1]}#{tr[2]}"
    raw_child = step.get("child")
    if isinstance(raw_child, bool):
        return ""
    if isinstance(raw_child, int) and raw_child > 0:
        cid = raw_child
    elif isinstance(raw_child, str) and raw_child.strip().isdigit() and int(raw_child.strip()) > 0:
        cid = int(raw_child.strip())
    else:
        return ""
    proj = str(step.get("project") or default_project or "").strip().strip("/").lower()
    return f"{proj}#{cid}" if proj else f"#{cid}"


def merge_progress_steps(
    disk_steps: Sequence[dict[str, Any]], incoming_steps: Sequence[dict[str, Any]], *, default_project: str = ""
) -> list[dict[str, Any]]:
    by_id = {str(s["step_id"]): s for s in disk_steps if s.get("step_id")}
    by_key = {k: s for s in disk_steps if (k := step_child_key(s, default_project))}
    ch_counts: dict[int, int] = {}
    for s in disk_steps:
        if type(s.get("child")) is int:
            ch_counts[int(s["child"])] = ch_counts.get(int(s["child"]), 0) + 1
    by_unique_ch = {int(s["child"]): s for s in disk_steps if type(s.get("child")) is int and ch_counts.get(int(s["child"])) == 1}
    merged: list[dict[str, Any]] = []
    for idx, inc in enumerate(incoming_steps):
        cur = dict(inc)
        ck = step_child_key(cur, default_project)
        same = disk_steps[idx] if idx < len(disk_steps) and disk_steps[idx].get("title") == cur.get("title") else None
        bare_hit = (
            by_unique_ch.get(cur.get("child"))
            if (not cur.get("project") and not cur.get("child_url") and type(cur.get("child")) is int)
            else None
        )
        if prev := (by_id.get(str(cur.get("step_id") or "")) or (by_key.get(ck) if ck else None) or bare_hit or same):
            for f in ("child", "child_url", "project", "main_branch", "unlock_on", "wait_for_package", "commits", "mr_iid"):
                if prev.get(f) and not cur.get(f):
                    cur[f] = prev[f]
            if prev.get("state") == "done" and cur.get("state") != "done":
                cur["state"], cur["status"] = "done", STEP_STATE_TO_LABEL["done"]
        merged.append(cur)
    return merged

def parse_issue_triple(issue_url: str) -> Optional[tuple[str, str, str]]:
    m = ISSUE_URL_RE.search(issue_url or "")
    return (m.group("host").lower(), m.group("project").strip("/").lower(), m.group("iid")) if m else None


class RoleLedgerIndex:
    """role-ledger.jsonl 字节偏移增量索引（零重复扫描 + 跨仓库严格隔离）。"""

    def __init__(self) -> None:
        self._scanner = IncrementalJsonlIndex()
        self._buckets: dict[str, tuple[dict[str, list[dict[str, Any]]], ...]] = {}

    def clear(self) -> None:
        self._scanner.clear()
        self._buckets.clear()

    def _sync(self, ledger_path: Path) -> tuple[dict[str, list[dict[str, Any]]], ...]:
        key = os.path.abspath(str(ledger_path))
        self._buckets.setdefault(key, ({}, {}, {}))

        def _on_rec(obj: dict[str, Any], _raw: str) -> None:
            obj.setdefault("_ts_epoch", parse_iso_ts(obj.get("ts") or obj.get("at") or obj.get("time")))
            raw = str(obj.get("issue") or obj.get("issue_url") or "")
            m = ISSUE_URL_RE.search(raw) or _LEDGER_IID_RE.search(raw)
            keys = (
                str(obj.get("task") or "").strip(), m.group(m.lastindex) if m and m.lastindex else "",
                str(obj.get("scheduler") or "").strip(),
            )
            for bucket, k in zip(self._buckets[key], keys):
                if k:
                    bucket.setdefault(k, []).append(obj)

        self._scanner.sync(ledger_path, _on_rec, on_reset=lambda: self._buckets.__setitem__(key, ({}, {}, {})))
        return self._buckets[key]

    def by_scheduler(self, ledger_path: Path, scheduler: str) -> list[dict[str, Any]]:
        return list(self._sync(ledger_path)[2].get(scheduler, ()))

    def query_task(
        self, ledger_path: Path, *, repo: str = "", task: str = "", issue_url: str = "", iid: str = ""
    ) -> list[dict[str, Any]]:
        by_task, by_iid, _ = self._sync(ledger_path)
        triple = parse_issue_triple(issue_url)
        t_iid, t_repo = iid or (triple[2] if triple else ""), (os.path.realpath(repo) if repo else "")
        # 无 issue 编号的任务也要带上 dev-review-loop 生成的阶段子标签（<task>-<stage>开发/评审）
        sub_cands = (
            [r for k, rs in by_task.items() if k.startswith(f"{task}-") and k.endswith(("开发", "评审")) for r in rs]
            if task and not t_iid else ()
        )
        cands = (*(by_task.get(task, ()) if task else ()), *sub_cands, *(by_iid.get(t_iid, ()) if t_iid else ()))
        return list({
            id(r): r for r in cands
            if _ledger_record_matches_scope(r, repo_real=t_repo, task=task, triple=triple, iid=t_iid)
        }.values())


def _ledger_rec_iid(rec: dict[str, Any], rt: Optional[tuple[str, str, str]] = None) -> str:
    if rt:
        return rt[2]
    m = _LEDGER_IID_RE.search(str(rec.get("issue") or ""))
    return m.group(1) if m else ""


def _ledger_record_matches_scope(
    rec: dict[str, Any], *, repo_real: str, task: str, triple: Optional[tuple[str, str, str]], iid: str = ""
) -> bool:
    rt = parse_issue_triple(str(rec.get("issue_url") or ""))
    rec_proj = str(rec.get("project") or "").strip("/").lower()
    rec_repo, rec_task = str(rec.get("repo") or "").strip(), str(rec.get("task") or "").strip()
    rec_iid, t_iid = _ledger_rec_iid(rec, rt), iid or (triple[2] if triple else "")
    if (rt and triple and rt != triple) or (rec_proj and triple and rec_proj != triple[1]):
        return False
    if rec_iid and t_iid and rec_iid != t_iid:
        return False
    rec_repo_real = os.path.realpath(rec_repo) if rec_repo else ""
    if rec_repo_real and repo_real and rec_repo_real != repo_real:
        return False
    if not (rec_task and task and rec_task != task):
        return True
    # 跨仓隔离前提下，允许同一仓+同一 issue 的自定义 --task 标签及 dev-review-loop 子标签命中
    same_issue = bool(rt and triple and rt == triple)
    same_repo_iid = bool(
        rec_repo_real and repo_real and rec_repo_real == repo_real and rec_iid and t_iid and rec_iid == t_iid
    )
    loop_subtask = rec_task.startswith(f"{task}-") and rec_task.endswith(("开发", "评审"))
    return same_issue or same_repo_iid or loop_subtask


def iter_manual_review_files(tdir: Path) -> list[Path]:
    """收集任务目录下的手工评审稿：优先 `reviews/*.md`，兼容顶层 `review*.md` / `code-review*.md`。"""
    seen: dict[Path, None] = {}
    if (rdir := tdir / "reviews").is_dir():
        for rf in sorted(rdir.glob("*.md")):
            seen[rf] = None
    for pat in ("review*.md", "code-review*.md"):
        for rf in sorted(tdir.glob(pat)):
            if not rf.name.endswith(".comment.md"):
                seen[rf] = None
    return list(seen)


ROLE_LEDGER_INDEX = RoleLedgerIndex()
register_cache_clearer(ROLE_LEDGER_INDEX.clear)


def strip_fences(text: str) -> str:
    return _FENCE_BLOCK_RE.sub(r"\1", text or "")

def strip_kind_tag(text: str) -> str:
    return KIND_TAG_RE.sub("", text or "").strip()

def format_kind_tag(kind: str) -> str:
    return f"<!-- hwf-kind:{kind} -->"

def is_no_user_todo(text: object) -> bool:
    clean = " ".join(str(text or "").split())
    return not clean or bool(NO_USER_TODO_RE.match(clean))

def read_progress_json(repo: str | Path, task: str) -> dict[str, Any]:
    return read_json_dict(Path(repo) / ".hwf/tmp" / task / "progress.json", strict=False)


def _split_escalated_at(inbox: Mapping[str, Any], parent_cu: str) -> float:
    if not parent_cu:
        return 0.0
    ea = 0.0
    for rk, fl in (inbox.get("split_step_failures") or {}).items():
        if not isinstance(fl, Mapping):
            continue
        fpu = canon_issue_url(fl.get("parent_url") or str(rk).split("#", 1)[0])
        if fpu != parent_cu:
            continue
        try:
            esc = float(fl.get("escalated_at") or 0)
        except (TypeError, ValueError):
            esc = 0.0
        if esc > ea:
            ea = esc
    return ea


def format_split_steps_wait_summary(steps: Sequence[Any], *, default_project: str = "") -> str:
    """将拆单步骤列表格式化为「等待子单（done/total 已完成，...）」摘要；全部完成时返回空串。"""
    if not steps:
        return ""
    svs = [str(s.get("state") or "pending").strip().lower() if isinstance(s, Mapping) else "pending" for s in steps]
    dn, rn = svs.count("done"), svs.count("running")
    if dn >= len(steps):
        return ""
    dp_low = str(default_project or "").strip().strip("/").lower()
    ship_refs: list[str] = []
    wait_refs: list[str] = []
    run_refs: list[str] = []
    seen_refs: set[str] = set()
    for s, sv in zip(steps, svs):
        if sv != "running" or not isinstance(s, Mapping):
            continue
        c = s.get("child")
        cid = c if type(c) is int and c > 0 else (int(c.strip()) if isinstance(c, str) and c.strip().isdigit() else None)
        if cid is None:
            continue
        sp = str(s.get("project") or "").strip().strip("/")
        ref = f"{sp}#{cid}" if (sp and dp_low and sp.lower() != dp_low) else f"#{cid}"
        if ref in seen_refs:
            continue
        seen_refs.add(ref)
        st_lbl = str(s.get("status") or "").strip()
        if st_lbl == "待上线":
            ship_refs.append(ref)
        elif st_lbl == "等你处理":
            wait_refs.append(ref)
        else:
            run_refs.append(ref)
    parts: list[str] = []
    if ship_refs:
        parts.append(f"待上线：{'、'.join(ship_refs)}")
    if wait_refs:
        parts.append(f"等你处理：{'、'.join(wait_refs)}")
    if run_refs:
        parts.append(f"进行中：{'、'.join(run_refs)}")
    tl = (
        "；".join(parts) if parts
        else (f"进行中 {rn} 个" if rn else f"待拉起 {len(steps) - dn - rn} 个")
    )
    return f"等待子单（{dn}/{len(steps)} 已完成，{tl}）"


def parent_subtask_wait(
    url: str = "",
    *,
    repo: str = "",
    task: str = "",
    project: str = "",
    iid: Optional[int] = None,
    host: str = "",
    inbox: Optional[Mapping[str, Any]] = None,
    state_dir: Optional[Path] = None,
    read_file: Optional[Callable[[Path], str]] = None,
) -> dict[str, Any]:
    """判断父单是否处于等待子单编排/执行阶段（progress.json 优先，回退 gitlab-inbox.json subtasks）。"""
    cu = canon_issue_url(url)
    inb: Mapping[str, Any] = inbox if isinstance(inbox, Mapping) else {}
    if not inb and state_dir is not None:
        raw_inb = JSON_CACHE.get(Path(state_dir) / "gitlab-inbox.json", default={}, copy=False)
        inb = raw_inb if isinstance(raw_inb, Mapping) else {}
    ea = _split_escalated_at(inb, cu)

    cands: list[Path] = [Path(repo) / ".hwf/tmp" / task / "progress.json"] if repo and task else []
    if cu and state_dir is not None:
        reg = JSON_CACHE.get(Path(state_dir) / "split-plans.json", default={}, copy=False)
        if isinstance(reg, Mapping):
            for ru, it in reg.items():
                if isinstance(it, Mapping) and canon_issue_url(ru) == cu:
                    if rpf := str(it.get("progress_file") or it.get("progress_path") or "").strip():
                        if (pf := Path(rpf)) not in cands:
                            cands.append(pf)

    for pf in cands:
        try:
            raw_txt = read_file(pf) if read_file is not None else pf.read_text(encoding="utf-8")
            ld = json.loads(raw_txt) if raw_txt else None
        except (OSError, ValueError, TypeError):
            ld = None
        if not (
            isinstance(ld, dict)
            and str(ld.get("release_mode") or "").strip().lower() in ("shared", "independent")
            and str(ld.get("approved_by") or "").strip()
            and isinstance(stps := ld.get("steps"), list)
            and len(stps) >= 2
        ):
            continue
        ld_cu = canon_issue_url(ld.get("issue"))
        if ld_cu and cu and ld_cu != cu:
            continue
        if not cu and ld_cu:
            cu = ld_cu
            ea = _split_escalated_at(inb, cu)
        pna = parse_iso_ts(ld.get("parent_notified_at"))
        anc = max(0.0 if pna is None else pna, ea)
        dp = str(project or "").strip() or (tr[1] if (tr := parse_issue_triple(cu)) else "")
        summary = format_split_steps_wait_summary(stps, default_project=dp)
        if not summary or ea != 0.0:
            return {"waiting": False, "summary": "", "anchor_at": anc}
        return {"waiting": True, "summary": summary, "anchor_at": anc}

    an, aids, p_low, h_low = 0, [], str(project or "").strip("/").lower(), str(host or "").strip().lower()
    for rcu, m in (inb.get("subtasks") or {}).items():
        if not isinstance(m, Mapping) or str(m.get("status") or "").strip().lower() == "done":
            continue
        mp = canon_issue_url(m.get("parent_url"))
        matched = bool(cu and mp and mp == cu)
        if not matched and p_low and type(iid) is int and m.get("parent_iid") == iid:
            tr = parse_issue_triple(canon_issue_url(rcu))
            matched = tr is not None and (not h_low or tr[0] == h_low) and tr[1] == p_low
        if matched:
            an += 1
            cid = m.get("child_iid")
            if type(cid) is int and cid > 0 and cid not in aids:
                aids.append(cid)
    if an and ea == 0.0:
        ds = f"进行中：{'、'.join(f'#{c}' for c in sorted(aids))}" if aids else f"进行中 {an} 个"
        return {"waiting": True, "summary": f"等待子单（{ds}）", "anchor_at": 0.0}
    return {"waiting": False, "summary": "", "anchor_at": ea}
