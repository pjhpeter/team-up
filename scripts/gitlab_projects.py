"""跨项目 GitLab 链接解析、钥匙串读密、活跃项目判别与本机仓库自动定位/按需克隆。"""

from __future__ import annotations

import json, os, re
from pathlib import Path
import subprocess, sys, time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, urlsplit

if (p := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, p)

from hwf_core.io import atomic_write_json, parse_iso_ts, read_json_dict, read_jsonl, read_keychain
from hwf_core.proc import git as run_git, parse_git_remote, read_git_origin_url, run_cmd
from hwf_core.state_docs import read_progress_json, read_state_top
import poll_backoff as PB

Runner = Callable[..., "subprocess.CompletedProcess[Any]"]
IssueRef = tuple[str, int]
ISSUE_BATCH_SIZE, NOTE_PAGE_SIZE, PROJECT_CACHE_TTL_S = 40, 20, 3600.0
GITLAB_RETRY_DELAYS_S = (3.0, 8.0, 15.0)
POLLING_GET_RETRY_DELAYS_S = (2.0, 6.0)
_IDEMPOTENT = frozenset({"GET", "HEAD", "PUT", "DELETE"})
_POLL_RETRY_KINDS = frozenset({"conn-reset", "eof"})

ISSUE_PATH_RE = re.compile(r"^/(.+)/-/(?:issues|work_items)/([1-9]\d*)/?$")
ISSUE_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\[\]\"'，。；！？、]+?/-/(?:issues|work_items)/[1-9]\d*(?![0-9])")
_PREREQ_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*)?(?:(?:关联|上游|依赖)?父单|前置(?:依赖|单|任务|条件|issue)|上游(?:依赖|单|任务)|依赖(?:单|任务|issue)|阻塞于)(?:\*\*)?\s*[：:]\s*(.+)$",
    re.M | re.I,
)
_PROJ_REF_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#([1-9]\d*)(?!\d)")
_LOCAL_IID_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])#([1-9]\d*)(?!\d)")
_TITLE_PARENT_RE = re.compile(r"[（(]\s*关联\s+([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#([1-9]\d*)\s*[）)]")
_NOT_FOUND_RE = re.compile(r"\bHTTP\s*404\b|\b404\s+(?:issue\s+|project\s+|merge request\s+)?not\s+found\b", re.I)
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(?:(?!\1|\n\s*\n).)*?\1", re.S)
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((?:[^()\s]+|\([^()\s]*\))+(?:\s+\"[^\"]*\")?\)")
_URL_RE = re.compile(r"https?://[^\s<>()]+", re.I)
# ASCII 边界避免 Python \w 吞掉紧邻中文字符（如「请@alice看下」），同时排除邮箱、SSH、路径及 @scope/pkg。
_NOTE_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_./:\\-])@([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])"
)
_VERSION_OR_SCALE_RE = re.compile(r"^(?:\d+(?:\.\d+)+|\d+x)$", re.I)
_NON_USER_MENTIONS = frozenset({
    "media", "import", "keyframes", "supports", "layer", "apply", "tailwind", "font-face",
    "charset", "page", "property", "container", "scope", "namespace", "starting-style",
    "custom-variant", "theme", "utility", "plugin", "reference",
    "click", "dblclick", "change", "input", "submit", "keyup", "keydown", "keypress",
    "mousedown", "mouseup", "mousemove", "mouseenter", "mouseleave", "mouseover", "mouseout",
    "focus", "blur", "scroll", "wheel", "drag", "dragstart", "dragover", "dragenter",
    "dragleave", "dragend", "drop", "paste", "copy", "cut", "load", "error", "resize",
    "touchstart", "touchmove", "touchend", "contextmenu", "pointerdown", "pointermove", "pointerup",
    "ts-ignore", "ts-expect-error", "ts-nocheck", "ts-check", "param", "params", "return",
    "returns", "typedef", "deprecated", "override", "staticmethod", "classmethod", "dataclass",
    "abstractmethod", "injectable", "autowired", "nullable", "nonnull", "throws", "inheritdoc",
})


def _strip_non_body_markdown(body: str) -> str:
    kept: list[str] = []
    fence: tuple[str, int] | None = None
    for line in str(body or "").splitlines():
        if fence is not None:
            ch, width = fence
            s = line.lstrip()
            if s.startswith(ch * width) and not s.strip(ch).strip():
                fence = None
            continue
        if line.lstrip().startswith(">"):
            continue
        if m := _FENCE_OPEN_RE.match(line):
            tok = m.group(1)
            fence = (tok[0], len(tok))
            continue
        kept.append(line)
    text = _HTML_COMMENT_RE.sub(" ", "\n".join(kept))
    text = _INLINE_CODE_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    return _URL_RE.sub(" ", text)


def extract_note_mentions(body: str) -> list[str]:
    """提取评论正文中的有效 GitLab @提及（忽略引用块、代码块、URL 与常见技术指令词）。"""
    clean = _strip_non_body_markdown(body)
    found: list[str] = []
    for m in _NOTE_MENTION_RE.finditer(clean):
        user = m.group(1).lower()
        if user in _NON_USER_MENTIONS or _VERSION_OR_SCALE_RE.match(user):
            continue
        if user not in found:
            found.append(user)
    return found


def is_addressed_to_others(body: str, agent_username: str) -> bool:
    """正文明确 @他人 且未 @本机 Agent 时返回 True（未知 Agent 名时保守放行）。"""
    me = str(agent_username or "").strip().lower()
    if not me:
        return False
    mentions = extract_note_mentions(body)
    return bool(mentions) and me not in mentions


def is_gitlab_not_found_error(error: Any) -> bool:
    return bool(_NOT_FOUND_RE.search(str(error or "")))


def is_retryable_gitlab_error(method: str, error: Any) -> bool:
    return PB.is_pre_connect_network_error(error) or (
        method.upper() in _IDEMPOTENT
        and (isinstance(error, subprocess.TimeoutExpired) or PB.is_transient_network_error(error))
    )


def is_polling_retryable_gitlab_error(method: str, error: Any) -> bool:
    return (
        method.upper() == "GET"
        and not PB.is_server_overload_error(error)
        and (
            isinstance(error, subprocess.TimeoutExpired)
            or PB.is_pre_connect_network_error(error)
            or PB.transient_error_kind(error) in _POLL_RETRY_KINDS
        )
    )


def _decode_err(res: Any) -> str:
    raw = res.stderr if res.stderr else res.stdout
    return raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else str(raw or "").strip()


def run_glab_api(
    argv: Sequence[str], *, method: str = "GET", run: Runner = subprocess.run, timeout: int = 60,
    env: Any = None, cwd: Any = None, text: bool = True, retry_delays: Sequence[float] = GITLAB_RETRY_DELAYS_S,
    polling_retry_delays: Sequence[float] = POLLING_GET_RETRY_DELAYS_S,
    sleep_fn: Any = time.sleep, polling: bool = False, log_fn: Any = None,
) -> subprocess.CompletedProcess[Any]:
    kw: dict[str, Any] = {
        "capture_output": True, "timeout": timeout, "check": False,
        **({"text": True} if text else {}), **({"env": dict(env)} if env is not None else {}),
        **({"cwd": str(cwd)} if cwd is not None else {}),
    }
    if polling:
        is_get = method.upper() == "GET"
        delays = tuple(polling_retry_delays) if (is_get and retry_delays) else ()
        can_retry = is_polling_retryable_gitlab_error
    else:
        delays = tuple(retry_delays)
        can_retry = is_retryable_gitlab_error
    for i in range(len(delays) + 1):
        try:
            res = run(list(argv), **kw)
            err = _decode_err(res)
            if res.returncode == 0 or i >= len(delays) or not can_retry(method, err):
                return res
            reason = f"error ({PB.transient_error_kind(err) or 'network'})"
        except subprocess.TimeoutExpired as exc:
            if i >= len(delays) or not can_retry(method, exc):
                raise
            reason = "timeout"
        if log_fn:
            log_fn(f"transient GitLab {method} {reason}, retrying in {delays[i]:g}s ({i + 1}/{len(delays)})")
        sleep_fn(delays[i])
    raise AssertionError("unreachable")


def glab_json(
    host: str, path: str, *, method: str = "GET", fields: Any = None, raw_fields: Any = None,
    extra_args: Sequence[str] = (), **kw: Any,
) -> Any:
    argv = [
        "glab", "api", "--hostname", host, *(["-X", method.upper()] if method.upper() != "GET" else []),
        *(x for k, v in (fields or {}).items() for x in ("-f", f"{k}={v}")),
        *(x for k, v in (raw_fields or {}).items() for x in ("-F", f"{k}={v}")), *extra_args, path,
    ]
    res = run_glab_api(argv, method=method, **kw)
    if res.returncode != 0:
        raise RuntimeError(f"glab api {method} {path} failed: {_decode_err(res)}")
    return json.loads(out) if (out := (res.stdout or "").strip()) else None


def batch_issues(
    api: Callable[[str], Any], refs: Iterable[IssueRef], *,
    project_errors: dict[str, Exception] | None = None, batch_size: int = ISSUE_BATCH_SIZE,
) -> dict[IssueRef, dict[str, Any]]:
    by_proj: dict[str, set[int]] = {}
    for proj, iid in refs:
        by_proj.setdefault(proj, set()).add(iid)
    found = {}
    for proj, req in by_proj.items():
        enc = proj if "%" in proj else quote(proj, safe="")
        iids, base = sorted(req), f"projects/{enc}/issues?state=all&per_page=100"
        for i in range(0, len(iids), batch_size):
            chunk = iids[i:i + batch_size]
            try:
                rows = api(base + "".join(f"&iids[]={x}" for x in chunk)) or []
                if not isinstance(rows, list):
                    raise ValueError(f"invalid issue list for GitLab project {proj}")
                found.update({(proj, x["iid"]): x for x in rows if x["iid"] in chunk})
            except Exception as exc:
                if is_gitlab_not_found_error(exc):
                    continue
                if (
                    project_errors is None or is_retryable_gitlab_error("GET", exc)
                    or isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)
                ):
                    raise
                project_errors[proj] = exc
                break
    return found


def issue_stamp(issue: Mapping[str, Any], *, with_state: bool = True) -> list[Any]:
    cols = ("updated_at", "user_notes_count", "state") if with_state else ("updated_at", "user_notes_count")
    return [issue.get(f) for f in cols]


def gitlab_timestamp(value: Any) -> float:
    return 0.0 if (ts := parse_iso_ts(value)) is None else ts


def notes_since(
    api: Callable[[str], Any], base: str, last_note: int | None, *, created_since: float | None = None,
) -> list[dict[str, Any]]:
    notes, page, hit_id, hit_ts = [], 1, last_note is None, created_since is None
    while True:
        batch = api(f"{base}/notes?sort=desc&order_by=created_at&per_page={NOTE_PAGE_SIZE}&page={page}") or []
        notes.extend(batch)
        hit_id = hit_id or any(n["id"] <= last_note for n in batch)  # type: ignore[operator]
        hit_ts = hit_ts or any(
            0 < gitlab_timestamp(n.get("created_at")) < created_since for n in batch  # type: ignore[operator]
        )
        if len(batch) < NOTE_PAGE_SIZE or (hit_id and hit_ts):
            return notes
        page += 1


class IssuePoll:
    def __init__(self, api: Any, targets: Iterable[tuple[IssueRef, int | None]], *, time_floors: Any) -> None:
        self.api, self.time_floors, self.floors = api, time_floors, {}
        for ref, fl in targets:
            old = self.floors.get(ref)
            if ref not in self.floors or (fl is not None and (old is None or fl < old)):
                self.floors[ref] = fl
        self.project_errors, self.notes, self.note_errors = {}, {}, {}
        self.issues = batch_issues(api, self.floors, project_errors=self.project_errors)

    def notes_for(self, ref: IssueRef) -> list[dict[str, Any]]:
        if ref in self.note_errors:
            raise self.note_errors[ref]
        if ref not in self.notes:
            try:
                base = f"projects/{quote(ref[0], safe='')}/issues/{ref[1]}"
                self.notes[ref] = notes_since(self.api, base, self.floors[ref], created_since=self.time_floors.get(ref))
            except Exception as exc:
                self.note_errors[ref] = exc
                raise
        return self.notes[ref]


def parse_remote(url: str) -> tuple[str, str]:
    s = (url or "").strip()
    if not s or ("@" not in s and not s.startswith(("http://", "https://"))):
        raise ValueError(f"unrecognized git remote url: {url}")
    host, proj = parse_git_remote(s)
    return host.split(":", 1)[0], proj

def canon_issue_url(url: str) -> str:
    return url.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/").replace("/-/work_items/", "/-/issues/")

def find_issue_urls(text: str) -> list[str]:
    return list(dict.fromkeys(canon_issue_url(m.group(0)) for m in ISSUE_URL_IN_TEXT_RE.finditer(text or "")))

def parse_issue_url(host: str, url: str) -> tuple[str, int]:
    p = urlsplit(url.strip())
    bad = p.scheme not in ("https", "http") or p.netloc != host or p.username or p.password or p.query or p.fragment
    if bad or not (m := ISSUE_PATH_RE.fullmatch(p.path)):
        raise ValueError(f"invalid GitLab issue URL for host {host}: {url}")
    return m.group(1), int(m.group(2))

def extract_project_from_web_url(url: str) -> str:
    path = urlsplit((url or "").strip()).path
    return path.split("/-/", 1)[0].strip("/") if "/-/" in path else ""

def format_issue_ref(project: str, iid: int, default_project: str = "") -> str:
    """统一输出带项目路径的 issue 编号（所有仓库一律带项目名，仅缺少项目路径时兜底 #iid）。"""
    proj = str(project or "").strip().strip("/")
    return f"{proj}#{iid}" if proj else f"#{iid}"

def read_keychain_token(spec: Any) -> str:
    if tok := os.environ.get("HWF_GITLAB_USER_TOKEN"):
        return tok.strip()
    if spec and spec.get("service") and spec.get("account"):
        return read_keychain(str(spec["service"]), str(spec["account"]))
    return ""


def default_user_token_spec(hwf_home: Path) -> dict[str, str] | None:
    for fn, k in (
        ("gitlab-inbox.local.json", "user_token_keychain"),
        ("gitlab-inbox.local.json", "gitlab_token_keychain"),
        ("feishu-bridge.local.json", "gitlab_token_keychain"),
    ):
        if isinstance(s := read_json_dict(hwf_home / fn).get(k), dict) and s.get("service") and s.get("account"):
            return {"service": str(s["service"]), "account": str(s["account"])}
    return None


class ProjectActivityCache:
    def __init__(self, ttl_s: float = PROJECT_CACHE_TTL_S, now: Any = time.time) -> None:
        self.ttl_s, self.now, self._cache = ttl_s, now, {}

    def mark(self, project: str, active: bool) -> None:
        if project:
            self._cache[project] = (bool(active), self.now())

    seed = mark

    def is_active(self, project: str, fetch_project: Callable[[str], Any], *, raise_transient: bool = False) -> bool:
        if not project:
            return False
        now = self.now()
        if (hit := self._cache.get(project)) is not None and now - hit[1] < self.ttl_s:
            return hit[0]
        try:
            info = fetch_project(f"projects/{quote(project, safe='')}")
            active = isinstance(info, Mapping) and not bool(info.get("archived"))
        except Exception as exc:
            if isinstance(exc, subprocess.TimeoutExpired) or PB.is_transient_network_error(exc):
                if raise_transient:
                    raise
                return False
            active = False
        self._cache[project] = (active, now)
        return active


class RepoResolver:
    def __init__(
        self, host: str, explicit_paths: Any = None, *, code_root: Any = None, hwf_home: Any = None,
        local_config_path: Any = None, run: Runner = subprocess.run, log_fn: Any = None,
    ) -> None:
        self.host, self.code_root, self.hwf_home = host, code_root, hwf_home
        self.paths = {str(k): str(v) for k, v in (explicit_paths or {}).items() if k and v}
        self.local_config_path, self.run = local_config_path, run
        self.log_fn, self._scanned = log_fn or (lambda _: None), False

    def find_existing(self, project: str) -> str:
        if not self.paths.get(project) and not self._scanned:
            self._scan_local_clones()
        return self.paths.get(project, "")

    def ensure(self, project: str, *, clone_timeout_s: int = 180) -> str:
        if found := self.find_existing(project):
            return found
        if self.code_root is None:
            raise RuntimeError(f"no local repo configured for {project} and auto-clone root is disabled")
        self.code_root.mkdir(parents=True, exist_ok=True)
        dest = None
        for cand in (self.code_root / project.rsplit("/", 1)[-1], self.code_root / project.replace("/", "-")):
            if not cand.exists():
                dest = dest or cand
            elif self._remote_project_of(cand) == project:
                return self._record(project, str(cand))
        if dest is None:
            raise RuntimeError(f"target clone directory already exists for {project}")
        remote = f"git@{self.host}:{project}.git"
        res = run_cmd(
            ["git", "clone", remote, str(dest)], timeout=clone_timeout_s,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, runner=self.run,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git clone {remote} failed: {(res.stderr or res.stdout or '').strip()[:300]}")
        self.log_fn(f"cloned {project} to {dest}")
        return self._record(project, str(dest))

    def _scan_local_clones(self) -> None:
        self._scanned, best = True, {}
        roots = [self.hwf_home] if (self.hwf_home and self.hwf_home.is_dir()) else []
        if self.code_root and self.code_root.is_dir():
            try:
                roots.extend(sorted(p for p in self.code_root.iterdir() if p.is_dir() and not p.name.startswith(".")))
            except OSError:
                pass
        for cand in roots:
            if (m := cand / ".git").exists() and (proj := self._remote_project_of(cand)) and proj not in self.paths:
                rank = (0 if m.is_dir() else 1, cand.name != proj.rsplit("/", 1)[-1], len(cand.name), str(cand))
                if proj not in best or rank < best[proj][0]:
                    best[proj] = (rank, str(cand))
        self.paths.update({p: path for p, (_, path) in best.items()})

    def _remote_project_of(self, repo_dir: Path) -> str:
        try:
            raw = read_git_origin_url(repo_dir) if self.run is subprocess.run else None
            if raw is None:
                res = run_git(repo_dir, "remote", "get-url", "origin", timeout=5, runner=self.run)
                raw = (res.stdout or "").strip() if res.returncode == 0 else ""
            host, proj = parse_remote(raw) if raw else ("", "")
        except (OSError, subprocess.SubprocessError, ValueError):
            return ""
        return proj if host == self.host else ""

    def _record(self, project: str, local_path: str) -> str:
        self.paths[project] = local_path
        if self.local_config_path is not None:
            try:
                data = read_json_dict(self.local_config_path)
                data["projects"] = {**(data.get("projects") or {}), project: local_path}
                atomic_write_json(self.local_config_path, data, compact=False, indent=2)
            except OSError as exc:
                self.log_fn(f"persist local repo mapping for {project} failed: {exc}")
        return local_path


STAGE_PREFIX = "状态:"
WAITING_LABEL, TODO_STAGE_LABEL, PLANNING_STAGE_LABEL = "状态:等你处理", "状态:待开始", "状态:方案中"
DEV_STAGE_LABEL, TEST_STAGE_LABEL, READY_TO_SHIP_LABEL = "状态:开发中", "状态:测试中", "状态:待上线"
STAGE_LABELS = (
    WAITING_LABEL, TODO_STAGE_LABEL, PLANNING_STAGE_LABEL, DEV_STAGE_LABEL, TEST_STAGE_LABEL, READY_TO_SHIP_LABEL,
)
DEMAND_LABEL, SUBTASK_LABEL, MEMO_LABEL = "需求", "子任务", "备忘"
TYPE_LABELS = frozenset({DEMAND_LABEL, SUBTASK_LABEL, MEMO_LABEL})

_DELIVERY_KWS = ("开发", "评审", "测试", "冒烟", "待上线", "汇总", "上线", "交付", "已合", "已收尾", "拆单编排")
_CHAT_ONLY_KWS = ("只读", "对话", "未开工", "待开始")
_DELIVERY_MARKER_RE = re.compile(
    r"(?m)^##\s*交付模式|^\s*-\s*(?:\*\*)?(?:授权进入交付|开工授权|开工授权来源|开工指令|确认开工授权)(?:\*\*)?[：:]"
    r"|^\s*-\s*(?:\*\*)?(?:模式|交付路径|路径口径)(?:\*\*)?[：:]\s*(?:交付模式|常规|极简|debug)"
    r"|^\s*-\s*(?:\*\*)?发布模式(?:\*\*)?[：:]\s*(?:`?(?:shared|independent)`?|一起上线|分开上线)"
)
_NON_STAGE_RE = re.compile(r"已收尾|已关闭|已取消|\bcancelled\b|\bclosed\b|对话模式|只读|未开工", re.I)
_WAIT_SUBTASK_STAGE_RE = re.compile(r"^(?:交付中[：:]\s*)?等待子单（")
_FUTURE_CUT_RE = re.compile(r"(?:准备|即将|随后|之后再|以便|完成后再|解完[^，。,；;]*后)")
_EXPLICIT_STAGE_RE = re.compile("|".join(re.escape(l) for l in STAGE_LABELS))
_STAGE_RULES = tuple((re.compile(p, re.I), lbl) for p, lbl in (
    (r"待上线|等待上线|待合\s*main|等合\s*main|等待合并\s*main|已交卷|delivery-done", READY_TO_SHIP_LABEL),
    (r"等你处理|等待用户|待用户|等待确认|待确认|待拍板|阻塞", WAITING_LABEL),
    (r"正在[^，。,；;]{0,40}(?:开发|修复|实现|修改|重构|改造|调整|解[^，。,；;]{0,12}冲突|cherry-pick|评审|回改)", DEV_STAGE_LABEL),
    (r"测试中|冒烟中|验收中|真机|录屏|自动化验收|浏览器验收|部署中|等待部署|等部署|部署流水线|deploy_web|\bdeploy\b|已部署",
     TEST_STAGE_LABEL),
    (r"开发中|开发|代码评审|评审中|dev-review|code-review|\bdev(?:-fe|-be)?\b|解[^，。,；;]{0,12}冲突|cherry-pick|回改|修复中|实现中|修改中|单测|semantic-lint|集成分支"
     r"|拆单编排|子单编排|等待?子(?:单|\s*\d+)|子单[^，。,；;]{0,16}(?:进行中|推进中|执行中|拉起)|第\s*\d+\s*批[^，。,；;]{0,12}(?:进行中|推进中|执行中)",
     DEV_STAGE_LABEL),
    (r"方案中|方案|验收卡|拆单|拆解|用例评审|摸底", PLANNING_STAGE_LABEL),
    (r"待开始|已排好|排队", TODO_STAGE_LABEL),
    (r"交付中", DEV_STAGE_LABEL),
))


def plan_stage_label_update(
    current_labels: Any, target_stage: str | None, *, ensure_type: bool = True,
    remove_memo: bool = False, keep_existing_stage: bool = False, keep_waiting_stage: bool = True,
) -> tuple[list[str], list[str], list[str]]:
    if target_stage is not None and target_stage not in STAGE_LABELS:
        raise ValueError(f"非标准进度标签：{target_stage}")
    cur = list(dict.fromkeys(s for raw in (current_labels or ()) if (s := str(raw).strip())))
    valid = [l for l in cur if l in STAGE_LABELS and (keep_waiting_stage or l != WAITING_LABEL)]
    desired = (valid[-1] if valid else target_stage) if keep_existing_stage else target_stage
    remove = [MEMO_LABEL] if (remove_memo and MEMO_LABEL in cur) else []
    if desired is not None:
        remove.extend(l for l in cur if l.startswith(STAGE_PREFIX) and l != desired and l not in remove)
    add = [DEMAND_LABEL] if (ensure_type and not any(l in TYPE_LABELS for l in cur if l not in remove)) else []
    if desired is not None and desired not in cur:
        add.append(desired)
    return add, remove, [l for l in cur if l not in remove] + [l for l in add if l not in cur or l in remove]


def read_state_top_stage(text: str) -> str:
    return read_state_top(text or "").get("当前阶段", "")

def is_delivery_state_text(text: str) -> bool:
    if not text:
        return False
    if _DELIVERY_MARKER_RE.search(text):
        return True
    st = read_state_top_stage(text)
    return bool(st and any(k in st for k in _DELIVERY_KWS) and not any(k in st for k in _CHAT_ONLY_KWS))


def is_chat_waiting_state(index_status: Any, state_text: str) -> bool:
    """判断任务是否处于只读对话/待开工阶段（非交付期），避免对话调度者退出或空闲时误报交付异常。"""
    if is_delivery_state_text(state_text):
        return False
    low = str(index_status or "").strip().lstrip("*`_~").strip().lower()
    if low.startswith(("chat", "对话")):
        return True
    st = read_state_top_stage(state_text)
    return bool(st and any(k in st for k in _CHAT_ONLY_KWS))


def extract_prerequisite_urls(
    issue: Mapping[str, Any], *, host: str = "", project: str = "", include_title: bool = False,
) -> list[str]:
    """提取 issue 正文显式声明的前置依赖/上游父单规范 URL（支持完整链接、跨仓 group/proj#N 与同仓 #N）。"""
    if not isinstance(issue, Mapping):
        return []
    self_cu = canon_issue_url(issue.get("web_url") or "")
    proj = str(project or issue.get("project") or extract_project_from_web_url(self_cu) or "").strip().strip("/")
    eff_host = str(host or "").strip()
    if not eff_host and self_cu:
        eff_host = urlsplit(self_cu).netloc
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cu = canon_issue_url(raw)
        if cu and cu != self_cu and cu not in seen:
            seen.add(cu)
            out.append(cu)

    for m in _PREREQ_LINE_RE.finditer(str(issue.get("description") or "")):
        rhs = m.group(1)
        for um in ISSUE_URL_IN_TEXT_RE.finditer(rhs):
            _add(um.group(0))
        stripped = ISSUE_URL_IN_TEXT_RE.sub(" ", rhs)
        if eff_host:
            for pm in _PROJ_REF_RE.finditer(stripped):
                _add(f"https://{eff_host}/{pm.group(1)}/-/issues/{pm.group(2)}")
            stripped = _PROJ_REF_RE.sub(" ", stripped)
            if proj:
                for lm in _LOCAL_IID_REF_RE.finditer(stripped):
                    _add(f"https://{eff_host}/{proj}/-/issues/{lm.group(1)}")
    if include_title and eff_host:
        for tm in _TITLE_PARENT_RE.finditer(str(issue.get("title") or "")):
            _add(f"https://{eff_host}/{tm.group(1)}/-/issues/{tm.group(2)}")
    return out

def _read_task_state(repo: str, task: str | None) -> str:
    try:
        return (Path(repo) / ".hwf/tmp" / task / "STATE.md").read_text(encoding="utf-8") if (repo and task) else ""
    except OSError:
        return ""

def task_in_delivery_mode(repo: str, task: str | None) -> bool:
    if not repo or not task or not (tdir := Path(repo) / ".hwf/tmp" / task).is_dir():
        return False
    return (
        any(r.get("kind") in ("step-done", "delivery-done") for r in read_jsonl(tdir / "notes.jsonl"))
        or bool(read_progress_json(repo, task).get("approved_by"))
        or is_delivery_state_text(_read_task_state(repo, task))
    )

def infer_delivery_stage_from_text(stage_text: str) -> str | None:
    clean = " ".join((stage_text or "").split())
    if not clean or _NON_STAGE_RE.search(clean):
        return None
    if explicit := _EXPLICIT_STAGE_RE.findall(clean):
        return explicit[-1]
    cut = _FUTURE_CUT_RE.search(clean)
    active = (clean[:cut.start()].strip(" ，,。；;（(") if cut and cut.start() >= 4 else clean) or clean
    if _WAIT_SUBTASK_STAGE_RE.match(active):
        return DEV_STAGE_LABEL
    return next((lbl for pat, lbl in _STAGE_RULES if pat.search(active)), None)

def infer_delivery_stage_from_task(repo: str, task: str | None) -> str | None:
    text = _read_task_state(repo, task)
    return infer_delivery_stage_from_text(read_state_top_stage(text)) if text else None


def format_delay_zh(seconds: int) -> str:
    """将等待秒数格式化为简短中文时长（供收件箱与秘书共用）。"""
    if seconds <= 0:
        return "0 秒"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds // 60} 分 {seconds % 60} 秒" if seconds > 60 else f"{seconds} 秒"
