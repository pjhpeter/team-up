"""跨项目 GitLab 链接解析、钥匙串读密、活跃项目判别与本机仓库自动定位/按需克隆。"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote, urlsplit

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import poll_backoff as PB

Runner = Callable[..., "subprocess.CompletedProcess[Any]"]

ISSUE_PATH_RE = re.compile(r"^/(.+)/-/(?:issues|work_items)/([1-9]\d*)/?$")
# 只取到编号为止：用户常贴「…/issues/485#note_1」或 Markdown「[485](…/issues/485)、」，尾巴不能算进链接。
ISSUE_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\[\]\"'，。；！？、]+?/-/(?:issues|work_items)/[1-9]\d*(?![0-9])")
PROJECT_CACHE_TTL_S = 3600.0
GITLAB_RETRY_DELAYS_S: tuple[float, ...] = (3.0, 8.0, 15.0)
POLLING_GET_RETRY_DELAYS_S: tuple[float, ...] = (2.0,)
_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE"})
_POLLING_RETRYABLE_ERROR_KINDS = frozenset({"conn-reset", "eof"})
_GITLAB_NOT_FOUND_RE = re.compile(
    r"\bHTTP\s*404\b|\b404\s+(?:issue\s+|project\s+|merge request\s+)?not\s+found\b",
    re.I,
)


def is_gitlab_not_found_error(error: BaseException | str) -> bool:
    """判断 GitLab API 报错是否属于目标资源已删除/不存在（HTTP 404）。"""
    return bool(_GITLAB_NOT_FOUND_RE.search(str(error or "")))


def is_retryable_gitlab_error(method: str, error: BaseException | str) -> bool:
    """幂等方法重试全部瞬时网络/超时错；POST/PATCH 仅重试连接前故障（DNS/TLS/建连），避免重复写入。"""
    if PB.is_pre_connect_network_error(error):
        return True
    if method.upper() in _IDEMPOTENT_HTTP_METHODS:
        return isinstance(error, subprocess.TimeoutExpired) or PB.is_transient_network_error(error)
    return False


def is_polling_retryable_gitlab_error(method: str, error: BaseException | str) -> bool:
    """常驻轮询 GET 只短重试连接层抖动（DNS/TLS/建连、对端断连、EOF），429/5xx 与进程超时交给外层退避。"""
    if method.upper() != "GET" or isinstance(error, subprocess.TimeoutExpired):
        return False
    if PB.is_server_overload_error(error):
        return False
    if PB.is_pre_connect_network_error(error):
        return True
    return PB.transient_error_kind(error) in _POLLING_RETRYABLE_ERROR_KINDS


def _decode_proc_error(result: subprocess.CompletedProcess[Any]) -> str:
    raw = result.stderr if result.stderr else result.stdout
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return str(raw or "").strip()


def run_glab_api(
    argv: Sequence[str],
    *,
    method: str = "GET",
    run: Runner = subprocess.run,
    timeout: int = 60,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str | Path] = None,
    text: bool = True,
    retry_delays: Sequence[float] = GITLAB_RETRY_DELAYS_S,
    polling_retry_delays: Sequence[float] = POLLING_GET_RETRY_DELAYS_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    polling: bool = False,
    log_fn: Optional[Callable[[str], None]] = None,
) -> subprocess.CompletedProcess[Any]:
    """统一执行 glab api，并在内网 DNS/TLS/网关瞬断时自动按退避阶梯短重试（默认 3s -> 8s -> 15s）。"""
    cmd = list(argv)
    kw: dict[str, Any] = {"capture_output": True, "timeout": timeout, "check": False}
    if text:
        kw["text"] = True
    if env is not None:
        kw["env"] = dict(env)
    if cwd is not None:
        kw["cwd"] = str(cwd)
    polling_get = polling and method.upper() == "GET"
    # 常驻轮询 GET 允许 1 次短重试吸收偶发连接抖动（DNS/TLS/EOF），429/5xx 与进程超时仍交给外层退避。
    delays = (tuple(polling_retry_delays) if retry_delays else ()) if polling_get else tuple(retry_delays)
    can_retry = is_polling_retryable_gitlab_error if polling_get else is_retryable_gitlab_error
    max_attempts = len(delays) + 1
    for attempt in range(1, max_attempts + 1):
        try:
            result = run(cmd, **kw)
        except subprocess.TimeoutExpired as exc:
            if attempt >= max_attempts or not can_retry(method, exc):
                raise
            delay = delays[attempt - 1]
            if log_fn:
                log_fn(
                    f"transient GitLab {method} timeout, retrying in {delay:g}s ({attempt}/{len(delays)})"
                )
            sleep_fn(delay)
            continue
        if result.returncode == 0:
            return result
        detail = _decode_proc_error(result)
        if attempt >= max_attempts or not can_retry(method, detail):
            return result
        delay = delays[attempt - 1]
        kind = PB.transient_error_kind(detail) or "network"
        if log_fn:
            log_fn(
                f"transient GitLab {method} error ({kind}), retrying in {delay:g}s ({attempt}/{len(delays)})"
            )
        sleep_fn(delay)
    raise AssertionError("unreachable")


IssueRef = tuple[str, int]
ISSUE_BATCH_SIZE = 40
NOTE_PAGE_SIZE = 20


def batch_issues(
    api: Callable[[str], Any], refs: Iterable[IssueRef], *,
    project_errors: dict[str, Exception] | None = None,
    batch_size: int = ISSUE_BATCH_SIZE,
) -> dict[IssueRef, dict[str, Any]]:
    """按项目分批读工单，省去每单一次查询并限制 URL 长度。"""
    by_project: dict[str, set[int]] = {}
    for project, iid in refs:
        by_project.setdefault(project, set()).add(iid)
    found = {}
    for project, requested in by_project.items():
        iids = sorted(requested)
        base = f"projects/{quote(project, safe='')}/issues?state=all&per_page=100"
        for start in range(0, len(iids), batch_size):
            chunk = iids[start:start + batch_size]
            query = "".join(f"&iids[]={iid}" for iid in chunk)
            try:
                rows = api(base + query) or []
                if not isinstance(rows, list):
                    raise ValueError(f"invalid issue list for GitLab project {project}")
                found.update({(project, issue["iid"]): issue for issue in rows if issue["iid"] in chunk})
            except Exception as exc:
                if is_gitlab_not_found_error(exc):
                    continue
                # 命令启动失败影响所有项目，由轮询主循环统一处理。
                if (project_errors is None or is_retryable_gitlab_error("GET", exc)
                        or isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)):
                    raise
                project_errors[project] = exc
                break
    return found


def issue_stamp(issue: Mapping[str, Any], *, with_state: bool = True) -> list[Any]:
    fields = ("updated_at", "user_notes_count", "state") if with_state else ("updated_at", "user_notes_count")
    return [issue.get(field) for field in fields]


def gitlab_timestamp(value: Any) -> float:
    """把 GitLab 的 ISO 时间转成秒；缺失或无效时返回 0。"""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def notes_since(
    api: Callable[[str], Any], base: str, last_note: int | None, *, created_since: float | None = None,
) -> list[dict[str, Any]]:
    """有水位时逐页追到已读评论，新关注只取首屏作为起点。"""
    notes = []
    page = 1
    reached_id = last_note is None
    reached_time = created_since is None
    while True:
        batch = api(f"{base}/notes?sort=desc&order_by=created_at&per_page={NOTE_PAGE_SIZE}&page={page}") or []
        notes.extend(batch)
        if len(batch) < NOTE_PAGE_SIZE:
            return notes
        # 两个出口可能各有水位，读到两边都覆盖为止。同一秒的评论也要补读。
        if not reached_id and last_note is not None:
            reached_id = any(n["id"] <= last_note for n in batch)
        if not reached_time and created_since is not None:
            reached_time = any(0 < gitlab_timestamp(n.get("created_at")) < created_since for n in batch)
        if reached_id and reached_time:
            return notes
        page += 1


class IssuePoll:
    """本轮的工单元数据与评论，给多个转发出口共用。"""

    def __init__(
        self, api: Callable[[str], Any], targets: Iterable[tuple[IssueRef, int | None]], *,
        time_floors: Mapping[IssueRef, float],
    ) -> None:
        self.api = api
        self.floors: dict[IssueRef, int | None] = {}
        for ref, floor in targets:
            old = self.floors.get(ref)
            if ref not in self.floors or (floor is not None and (old is None or floor < old)):
                self.floors[ref] = floor
        self.time_floors = time_floors
        self.project_errors: dict[str, Exception] = {}
        self.issues = batch_issues(api, self.floors, project_errors=self.project_errors)
        self.notes: dict[IssueRef, list[dict[str, Any]]] = {}
        self.note_errors: dict[IssueRef, Exception] = {}

    def notes_for(self, ref: IssueRef) -> list[dict[str, Any]]:
        if ref in self.note_errors:
            raise self.note_errors[ref]
        if ref not in self.notes:
            project, iid = ref
            base = f"projects/{quote(project, safe='')}/issues/{iid}"
            try:
                self.notes[ref] = notes_since(
                    self.api, base, self.floors[ref], created_since=self.time_floors.get(ref),
                )
            except Exception as exc:
                self.note_errors[ref] = exc
                raise
        return self.notes[ref]


def parse_remote(url: str) -> tuple[str, str]:
    """解析 git remote 地址（SSH 或 HTTPS），返回 (host, group/repo)。"""
    text = url.strip()
    m = re.match(r"^(?:ssh://)?[^@/]+@([^:/]+)(?::\d+)?[:/](.+?)(?:\.git)?/?$", text) or re.match(
        r"^https?://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)(?:\.git)?/?$", text
    )
    if not m:
        raise ValueError(f"unrecognized git remote url: {url}")
    return m.group(1), m.group(2)


def canon_issue_url(url: str) -> str:
    """统一 GitLab 的 work_items 与 issues 链接形态，去掉查询参数、锚点与末尾斜杠，防止同一单算两份。"""
    cleaned = url.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return cleaned.replace("/-/work_items/", "/-/issues/")


def find_issue_urls(text: str) -> list[str]:
    """从聊天原话里摘出 issue 链接并规范化：评论锚点、查询参数、Markdown 括号和紧跟的标点都不属于链接。"""
    return list(dict.fromkeys(canon_issue_url(m.group(0)) for m in ISSUE_URL_IN_TEXT_RE.finditer(text or "")))


def parse_issue_url(host: str, url: str) -> tuple[str, int]:
    """解析指定 GitLab host 下任意项目的完整 issue URL（不含查询参数或锚点），返回 (project, iid)。"""
    parsed = urlsplit(url.strip())
    match = ISSUE_PATH_RE.fullmatch(parsed.path)
    if (
        parsed.scheme not in ("https", "http")
        or parsed.netloc != host
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not match
    ):
        raise ValueError(f"invalid GitLab issue URL for host {host}: {url}")
    return match.group(1), int(match.group(2))


def extract_project_from_web_url(url: str) -> str:
    """从 GitLab 返回的 issue/MR/pipeline web_url 提取 path_with_namespace；失败返回空字符串。"""
    parsed = urlsplit((url or "").strip())
    if "/-/" not in parsed.path:
        return ""
    return parsed.path.split("/-/", 1)[0].strip("/")


def format_issue_ref(project: str, iid: int, default_project: str = "") -> str:
    """默认项目简写 #iid，跨项目写清 group/repo#iid，避免同号工单混淆。"""
    if not project or (default_project and project == default_project):
        return f"#{iid}"
    return f"{project}#{iid}"


def read_keychain_token(spec: Optional[Mapping[str, str]]) -> str:
    """优先读环境变量 HWF_GITLAB_USER_TOKEN，否则从 macOS 钥匙串读取用户个人令牌。"""
    if os.environ.get("HWF_GITLAB_USER_TOKEN"):
        return os.environ["HWF_GITLAB_USER_TOKEN"].strip()
    if not spec or not spec.get("service") or not spec.get("account"):
        return ""
    r = subprocess.run(
        ["security", "find-generic-password", "-s", str(spec["service"]), "-a", str(spec["account"]), "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() if r.returncode == 0 else ""


def default_user_token_spec(hwf_home: Path) -> Optional[dict[str, str]]:
    """读取本机用户 GitLab 令牌钥匙串配置：优先收件箱本机配置，其次复用飞书桥本机配置。"""
    for filename, key in (
        ("gitlab-inbox.local.json", "user_token_keychain"),
        ("gitlab-inbox.local.json", "gitlab_token_keychain"),
        ("feishu-bridge.local.json", "gitlab_token_keychain"),
    ):
        path = hwf_home / filename
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        spec = data.get(key) if isinstance(data, dict) else None
        if isinstance(spec, dict) and spec.get("service") and spec.get("account"):
            return {"service": str(spec["service"]), "account": str(spec["account"])}
    return None


class ProjectActivityCache:
    """缓存 GitLab 项目是否可访问且未归档，避免每轮重复请求同一项目元数据。"""

    def __init__(self, ttl_s: float = PROJECT_CACHE_TTL_S, now: Callable[[], float] = time.time) -> None:
        self.ttl_s = ttl_s
        self.now = now
        self._cache: dict[str, tuple[bool, float]] = {}

    def seed(self, project: str, active: bool) -> None:
        self._cache[project] = (active, self.now())

    def mark(self, project: str, active: bool) -> None:
        if project:
            self._cache[project] = (bool(active), self.now())

    def is_active(self, project: str, fetch_project: Callable[[str], Any]) -> bool:
        if not project:
            return False
        now = self.now()
        cached = self._cache.get(project)
        if cached is not None and now - cached[1] < self.ttl_s:
            return cached[0]
        try:
            info = fetch_project(f"projects/{quote(project, safe='')}")
            active = isinstance(info, Mapping) and not bool(info.get("archived"))
        except Exception as exc:
            # 过载或超时无法判断项目状态，不能写入一小时的负缓存。
            if isinstance(exc, subprocess.TimeoutExpired) or PB.is_transient_network_error(exc):
                return False
            active = False
        self._cache[project] = (active, now)
        return active


class RepoResolver:
    """维护 GitLab 项目到本机主仓库目录的映射：显式配置优先，其次扫描 ~/code，启动调度或读代码时按需自动 clone。"""

    def __init__(
        self,
        host: str,
        explicit_paths: Optional[Mapping[str, str]] = None,
        *,
        code_root: Optional[Path] = None,
        hwf_home: Optional[Path] = None,
        local_config_path: Optional[Path] = None,
        run: Runner = subprocess.run,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.host = host
        self.paths: dict[str, str] = {str(k): str(v) for k, v in (explicit_paths or {}).items() if k and v}
        self.code_root = code_root
        self.hwf_home = hwf_home
        self.local_config_path = local_config_path
        self.run = run
        self.log_fn = log_fn or (lambda _: None)
        self._scanned = False

    def known_repos(self) -> dict[str, str]:
        return dict(self.paths)

    def find_existing(self, project: str) -> str:
        """只查找已存在的本机仓库路径，不执行 git clone（供仅登记不启动调度者时调用）。"""
        existing = self.paths.get(project, "")
        if existing:
            return existing
        if not self._scanned:
            self._scan_local_clones()
        return self.paths.get(project, "")

    def ensure(self, project: str, *, clone_timeout_s: int = 180) -> str:
        """返回本机仓库路径；若本机尚未克隆则自动 git clone 到 ~/code/<仓库名> 并写回本机配置。"""
        found = self.find_existing(project)
        if found:
            return found
        if self.code_root is None:
            raise RuntimeError(f"no local repo configured for {project} and auto-clone root is disabled")
        self.code_root.mkdir(parents=True, exist_ok=True)
        slug = project.rsplit("/", 1)[-1]
        dest = self.code_root / slug
        if dest.exists():
            # 若同名目录已被其他仓库或文件占用，改用带命名空间前缀的目录名，绝不覆盖用户现有目录。
            matched = self._remote_project_of(dest)
            if matched == project:
                self._record(project, str(dest))
                return str(dest)
            safe_ns = project.replace("/", "-")
            dest = self.code_root / safe_ns
            if dest.exists():
                if self._remote_project_of(dest) == project:
                    self._record(project, str(dest))
                    return str(dest)
                raise RuntimeError(f"target clone directory already exists for {project}: {dest}")
        remote_url = f"git@{self.host}:{project}.git"
        res = self.run(
            ["git", "clone", remote_url, str(dest)],
            capture_output=True,
            text=True,
            timeout=clone_timeout_s,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()[:300]
            raise RuntimeError(f"git clone {remote_url} failed: {err}")
        self.log_fn(f"cloned {project} to {dest}")
        self._record(project, str(dest))
        return str(dest)

    def _scan_local_clones(self) -> None:
        self._scanned = True
        candidates_by_project: dict[str, list[tuple[tuple[int, int, int, str], str]]] = {}
        roots: list[Path] = []
        if self.hwf_home and self.hwf_home.is_dir():
            roots.append(self.hwf_home)
        if self.code_root and self.code_root.is_dir():
            try:
                roots.extend(sorted(p for p in self.code_root.iterdir() if p.is_dir() and not p.name.startswith(".")))
            except OSError:
                pass
        for candidate in roots:
            git_marker = candidate / ".git"
            if not git_marker.exists():
                continue
            project = self._remote_project_of(candidate)
            if not project or project in self.paths:
                continue
            slug = project.rsplit("/", 1)[-1]
            # 优先真正的主克隆（.git 是目录而非 worktree 文件）与仓库原名目录，避免误选临时 worktree 目录。
            rank = (
                0 if git_marker.is_dir() else 1,
                0 if candidate.name == slug else 1,
                len(candidate.name),
                str(candidate),
            )
            candidates_by_project.setdefault(project, []).append((rank, str(candidate)))
        for project, items in candidates_by_project.items():
            items.sort(key=lambda pair: pair[0])
            self.paths[project] = items[0][1]

    def _remote_project_of(self, repo_dir: Path) -> str:
        try:
            res = self.run(
                ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if res.returncode != 0 or not (res.stdout or "").strip():
            return ""
        try:
            host, project = parse_remote(res.stdout.strip())
        except ValueError:
            return ""
        return project if host == self.host else ""

    def _record(self, project: str, local_path: str) -> None:
        self.paths[project] = local_path
        if self.local_config_path is None:
            return
        try:
            data = (
                json.loads(self.local_config_path.read_text(encoding="utf-8"))
                if self.local_config_path.exists()
                else {}
            )
            if not isinstance(data, dict):
                data = {}
            projects = dict(data.get("projects") or {})
            projects[project] = local_path
            data["projects"] = projects
            self.local_config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.local_config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.local_config_path)
        except OSError as exc:
            self.log_fn(f"persist local repo mapping for {project} failed: {exc}")


# ---------- 标准 10 标签体系与交付阶段映射（单一出处） ----------

STAGE_PREFIX = "状态:"
WAITING_LABEL = "状态:等你处理"
TODO_STAGE_LABEL = "状态:待开始"
PLANNING_STAGE_LABEL = "状态:方案中"
DEV_STAGE_LABEL = "状态:开发中"
TEST_STAGE_LABEL = "状态:测试中"
READY_TO_SHIP_LABEL = "状态:待上线"
STAGE_LABELS: tuple[str, ...] = (
    WAITING_LABEL,
    TODO_STAGE_LABEL,
    PLANNING_STAGE_LABEL,
    DEV_STAGE_LABEL,
    TEST_STAGE_LABEL,
    READY_TO_SHIP_LABEL,
)
DEMAND_LABEL = "需求"
SUBTASK_LABEL = "子任务"
MEMO_LABEL = "备忘"
TYPE_LABELS: frozenset[str] = frozenset({DEMAND_LABEL, SUBTASK_LABEL, MEMO_LABEL})

_STATE_TOP_RE = re.compile(r"<!--\s*hwf:top[^>]*-->(.*?)<!--\s*/hwf:top\s*-->", re.S)
_STATE_STAGE_LINE_RE = re.compile(r"^-\s*当前阶段：(.*)$", re.M)
_DELIVERY_STAGE_KEYWORDS = ("开发", "评审", "测试", "冒烟", "待上线", "汇总", "上线", "交付", "已合", "已收尾")
_CHAT_ONLY_STAGE_KEYWORDS = ("只读", "对话", "未开工", "待开始")
_DELIVERY_STATE_MARKER_RE = re.compile(
    r"(?m)^##\s*交付模式"
    r"|^\s*-\s*(?:\*\*)?(?:授权进入交付|开工授权|开工授权来源|开工指令|确认开工授权)(?:\*\*)?[：:]"
    r"|^\s*-\s*(?:\*\*)?(?:模式|交付路径|路径口径)(?:\*\*)?[：:]\s*(?:交付模式|常规|极简|debug)"
)
_NON_STAGE_SYNC_RE = re.compile(r"已收尾|已关闭|已取消|\bcancelled\b|\bclosed\b|对话模式|只读|未开工", re.I)
_FUTURE_PLAN_CUT_RE = re.compile(r"(?:准备|即将|随后|之后再|以便|完成后再|解完[^，。,；;]*后)")
_EXPLICIT_STAGE_RE = re.compile("|".join(re.escape(label) for label in STAGE_LABELS))
_ACTIVE_DEV_RE = re.compile(r"正在[^，。,；;]{0,40}(?:开发|修复|实现|解[^，。,；;]{0,12}冲突|cherry-pick|评审|回改)", re.I)
_SHIP_STAGE_RE = re.compile(r"待上线|等待上线|待合\s*main|等合\s*main|等待合并\s*main|已交卷|delivery-done", re.I)
_WAIT_STAGE_RE = re.compile(r"等你处理|等待用户|待用户|等待确认|待确认|待拍板|阻塞")
_TEST_STAGE_RE = re.compile(
    r"测试中|冒烟中|验收中|真机|录屏|自动化验收|浏览器验收|部署中|等待部署|等部署|部署流水线|deploy_web|\bdeploy\b|已部署",
    re.I,
)
_DEV_STAGE_RE = re.compile(
    r"开发中|开发|代码评审|评审中|dev-review|code-review|解[^，。,；;]{0,12}冲突|cherry-pick|回改|修复中|实现中|单测|semantic-lint|集成分支",
    re.I,
)
_PLAN_STAGE_RE = re.compile(r"方案中|方案|验收卡|拆单|拆解|用例评审|摸底")
_TODO_STAGE_RE = re.compile(r"待开始|已排好|排队")


def plan_stage_label_update(
    current_labels: Sequence[str] | None,
    target_stage: str | None,
    *,
    ensure_type: bool = True,
    remove_memo: bool = False,
    keep_existing_stage: bool = False,
    keep_waiting_stage: bool = True,
) -> tuple[list[str], list[str], list[str]]:
    """计算标准 10 标签体系的最小增量（add_labels, remove_labels, next_labels），保证单状态且清理非标状态。"""
    if target_stage is not None and target_stage not in STAGE_LABELS:
        raise ValueError(f"非标准进度标签：{target_stage}")
    current: list[str] = []
    for raw in current_labels or ():
        item = str(raw).strip()
        if item and item not in current:
            current.append(item)

    valid_existing = [label for label in current if label in STAGE_LABELS]
    if keep_existing_stage:
        keepable = valid_existing if keep_waiting_stage else [l for l in valid_existing if l != WAITING_LABEL]
        desired_stage = keepable[-1] if keepable else target_stage
    else:
        desired_stage = target_stage

    remove: list[str] = []
    add: list[str] = []
    if remove_memo and MEMO_LABEL in current:
        remove.append(MEMO_LABEL)
    if desired_stage is not None:
        for label in current:
            if label.startswith(STAGE_PREFIX) and label != desired_stage and label not in remove:
                remove.append(label)

    remaining_types = {label for label in current if label not in remove and label in TYPE_LABELS}
    if ensure_type and not remaining_types:
        add.append(DEMAND_LABEL)
    if desired_stage is not None and desired_stage not in current:
        add.append(desired_stage)

    next_labels = [label for label in current if label not in remove]
    for label in add:
        if label not in next_labels:
            next_labels.append(label)
    return add, remove, next_labels


def read_state_top_stage(text: str) -> str:
    """读取 STATE.md 顶栏的「当前阶段」文本；无顶栏时返回空串。"""
    top_match = _STATE_TOP_RE.search(text or "")
    if not top_match:
        return ""
    stage_match = _STATE_STAGE_LINE_RE.search(top_match.group(1))
    return stage_match.group(1).strip() if stage_match else ""


def is_delivery_state_text(text: str) -> bool:
    """根据 STATE.md 全文判断是否已切入交付模式（排除只读/对话阶段）。"""
    if not text:
        return False
    if _DELIVERY_STATE_MARKER_RE.search(text):
        return True
    stage = read_state_top_stage(text)
    if stage and any(k in stage for k in _DELIVERY_STAGE_KEYWORDS) and not any(
        k in stage for k in _CHAT_ONLY_STAGE_KEYWORDS
    ):
        return True
    return False


def task_in_delivery_mode(repo: str, task: str | None) -> bool:
    """根据本仓库任务记录（notes.jsonl / STATE.md）判断任务是否已切入交付流程。"""
    if not repo or not task:
        return False
    task_dir = Path(repo) / ".hwf/tmp" / task
    if not task_dir.is_dir():
        return False
    notes_file = task_dir / "notes.jsonl"
    if notes_file.is_file():
        try:
            for line in notes_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if isinstance(item, dict) and item.get("kind") in ("step-done", "delivery-done"):
                    return True
        except (OSError, ValueError):
            pass
    state_file = task_dir / "STATE.md"
    if state_file.is_file():
        try:
            return is_delivery_state_text(state_file.read_text(encoding="utf-8"))
        except OSError:
            return False
    return False


def infer_delivery_stage_from_text(stage_text: str) -> Optional[str]:
    """从交付中的「当前阶段」描述推断 6 个标准进度标签之一；终态、对话态或无明确信号返回 None。"""
    clean = " ".join((stage_text or "").split())
    if not clean or _NON_STAGE_SYNC_RE.search(clean):
        return None
    explicit = _EXPLICIT_STAGE_RE.findall(clean)
    if explicit:
        return explicit[-1]

    # 截掉「准备部署」「随后验收」等未来计划尾巴，避免未进入下阶段前提前跳标。
    cut = _FUTURE_PLAN_CUT_RE.search(clean)
    active = clean[:cut.start()].strip(" ，,。；;（(") if cut and cut.start() >= 4 else clean
    if not active:
        active = clean

    if _SHIP_STAGE_RE.search(active):
        return READY_TO_SHIP_LABEL
    if _WAIT_STAGE_RE.search(active):
        return WAITING_LABEL
    if _ACTIVE_DEV_RE.search(active):
        return DEV_STAGE_LABEL
    if _TEST_STAGE_RE.search(active):
        return TEST_STAGE_LABEL
    if _DEV_STAGE_RE.search(active):
        return DEV_STAGE_LABEL
    if _PLAN_STAGE_RE.search(active):
        return PLANNING_STAGE_LABEL
    if _TODO_STAGE_RE.search(active):
        return TODO_STAGE_LABEL
    return None


def infer_delivery_stage_from_task(repo: str, task: str | None) -> Optional[str]:
    """结合本任务 STATE.md 当前阶段推断标准进度标签，用于交付单漏标时的兜底补齐。"""
    if not repo or not task:
        return None
    state_file = Path(repo) / ".hwf/tmp" / task / "STATE.md"
    if not state_file.is_file():
        return None
    try:
        text = state_file.read_text(encoding="utf-8")
    except OSError:
        return None
    return infer_delivery_stage_from_text(read_state_top_stage(text))

