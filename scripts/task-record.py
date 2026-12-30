#!/usr/bin/env python3
"""交付调度者记录工具：索引、状态、预检、评论、理解卡、发布核验、拆单进度与浅色简报。"""

from __future__ import annotations

import argparse, hashlib, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import quote

if (_sd := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _sd)

from hwf_core.html_page import esc as _esc, render_page, table as _tbl, tag as _tag
from hwf_core.io import (
    append_jsonl, atomic_write_json, atomic_write_text, file_lock, hwf_home,
    iso_utc, load_script, locked_json, parse_iso_ts, read_json_dict, read_jsonl, state_dir,
)
from hwf_core.proc import parse_git_remote, run_cmd
from hwf_core.state_docs import (
    BARE_ISSUE_TASK_RE, INDEX_RELATIVE, INDEX_STORE, ISSUE_URL_RE, ROLE_LEDGER_INDEX,
    TOP_CLOSE, TOP_OPEN, IndexRow, canon_issue_url, format_kind_tag, format_split_steps_wait_summary,
    is_no_user_todo, iter_manual_review_files, merge_progress_steps, normalize_step_commits, normalize_wait_for_packages,
    parse_issue_triple, read_progress_json, read_state_top, resolve_scheduler_identity,
    sanitize_cell, state_history_path, state_path, step_child_key, task_id_candidates,
    validate_step_dag,
)

_LAZY = {
    "_WR": ("wrapup.py", "hwf_wrapup"), "_FS": ("find-scheduler.py", "hwf_find_scheduler"),
    "_JC": ("jev_client.py", "hwf_jev_client"), "_JG": ("jev_gates.py", "hwf_jev_gates"),
    "_GP": ("gitlab_projects.py", "hwf_gitlab_projects"),
    "_VB": ("verify_base.py", "hwf_verify_base"),
}
EXIT_OK, EXIT_ERROR, EXIT_HELD = 0, 1, 3
TITLE_LIMIT, NOW_LIMIT, DEFAULT_MAX_SUBTASKS = 40, 80, 2
TOP_FIELDS = ("通知模式", "当前阶段", "下一动作", "待用户事项", "最近用户通知")
MODES = ("免打扰", "详尽")
KINDS = ("todo", "risk", "answer", "stage", "step-done", "delivery-done", "record")
DEV_ROLES = frozenset({"dev", "dev-fe", "dev-be", "developer"})
TEST_ROLES = frozenset({"test", "test-desktop", "test-herdr", "qa", "tester"})
AREA_OPEN, AREA_CLOSE = "<!-- hwf:start 以下由交付流程维护 -->", "<!-- hwf:end -->"
_rc, _U = (lambda p, f=0: re.compile(p, f)), r"[^\s|)\"'<>`]+"
_RX = {
    "upstd": _rc(r"(?:已|改|切|升|转)(?:级|换|走|回)?(?:为|到|成)?(?:常规|完整|标准)(?:交付|流程|模式|评审)", re.I),
    "arch": _rc(r"^>\s*早期累计\s*(\d+)\s*条历史记录已无损归档至同目录\s*`?STATE-history\.md`?\s*$"),
    "mr": _rc(r"https?://(?P<host>[^/\s]+)/(?P<project>[^\s]+?)/-/merge_requests/(?P<iid>\d+)"),
    "din": _rc(r"<details\b[^>]*>(?:(?!</?details\b).)*?</details>", re.I | re.S),
    "dun": _rc(r"<details\b[^>]*>.*\Z", re.I | re.S), "code": _rc(r"`+[^`]*`+"),
    "leg": _rc(rf"https?://[^/\s|)\"'<>`]+/(?!-/project/\d+/uploads/){_U}?/uploads/[0-9a-fA-F]{{16,}}/{_U}"),
    **{f"{p}{k}": _rc(pat.format(e=ext, u=_U), re.I)
       for p, ext in (("v", r"\.(?:mp4|webm)"), ("i", r"\.(?:png|jpe?g|webp|gif)"))
       for k, pat in (
           ("m", r"!\[[^\]]*\]\((?P<rel>/uploads/(?P<secret>[0-9a-fA-F]+)/[^)\s]+{e})(?:\s+\"[^\"]*\")?\)"),
           ("d", r"https?://[^/\s|)\"'<>`]+/-/project/\d+/uploads/(?P<secret>[0-9a-fA-F]+)/{u}{e}"),
           ("a", r"/uploads/[0-9a-fA-F]+/{u}{e}"))},
    "tr": _rc(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*(?:[-–—~～]|至|到)\s*"
              r"\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?!\d)"),
    "ac": _rc(r"^(?:第\s*)?(?P<prefix>[A-Za-z]{0,4})[-_#]?(?P<num>[1-9]\d*)(?:\s*[条项.、:：·)\]]|\s|$)"),
    "vfb": _rc(r"无法录屏|不可回放|录屏受限"), "uex": _rc(r"用户同意|用户确认|人工验收|免测|免录"),
    "nurl": _rc(r"#note_\d+|https?://\S+|会话确认"), "pipe": _rc(r"(?<!\\)\|"), "sep": _rc(r":?-{2,}:?"),
    "br": _rc(r"<br\s*/?>", re.I),
    "lead": _rc(r"^[\s*`_]+"), "top": _rc(r"^\s*-\s*([^：:]+)[：:](.*)$"),
    "fclaim": _rc(r"最终验收通过|§9\.1[^\n]{0,20}通过|整项(?:交付|需求)(?:已)?完成|全部验收通过"),
    "uapi": _rc(r"单测|单元测试|vitest|pytest|unittest|\.test\.|\.spec\.|纯接口|无页面|无界面|后端接口|命令行|构建检查|静态检查", re.I),
    "novid": _rc(r"无法录屏|不能录屏|不便录屏|不支持录屏|瞬态|极快|闪过|纯单测|纯后端|单元测试|单测|"
                 r"vitest|pytest|jest|用户同意免|免真机|免录|已获用户|无\s*ui|无界面|纯接口|纯脚本", re.I),
    "selfrev": _rc(r"(?:由\s*)?(?:dev|开发(?:者|人员)?)\s*(?:自审|自行评审|自己评审|兼任评审|代审|自测并自审)", re.I),
    "secret": _rc(r"(?:glpat-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{24,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}|"
                  r"AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"),
    "rpass": _rc(r"(?:常规评审通过|评审通过|审查通过|复核通过|code[- ]?review\s*(?:pass|approved)|"
                 r"verdict\s*[:：]\s*approved)", re.I),
    "rfail": _rc(r"(?:评审不通过|打回|退回修改|阻塞项|reject|changes\s+requested|escalate)", re.I),
    "fmode": _rc(r"^\s*[-*]?\s*流程模式[：:]\s*([^\n]+)", re.M),
    "dctx": _rc(r"切换|设置项|配置项|前端页面|页面|按钮|开关|查看日志|曾开启|历史", re.I),
    "dneg": _rc(r"(?:不走|不要|禁止|严禁|非|并非|不是|不允许|不能)[^。\n；;]{0,16}debug", re.I),
    "dflow": _rc(r"(?:^|[（(，,：:\s])(?:当前模式|流程模式|交付模式|当前阶段)?[：:\s]*debug\s*(?:模式|排查|交付|流程)", re.I),
    "tpos": _rc(r"(?:极简(?:短路径|模式|路径)|简单单免审|免代码评审|免评审)", re.I),
    "tneg": _rc(r"(?:不走|不要走|禁止走|不要|禁止|严禁|不允许|绝不|并非|不得|不能|不因|非)"
                r"[^。\n；;]{0,14}(?:极简|免审|免评审|免代码评审)", re.I),
    "thist": _rc(r"(?:历史|旧版|兼容)[^，,。\n]{0,8}极简|极简模式(?:配置项|设置项|开关)", re.I),
    "card": _rc(r"^(?:(?:#+\s*|\*\*))?(现状|历史与坑|验收条件|验收前提|关键决定|子单拆解|发布方式)(?:[：:\*]*)\s*(.*)$"),
}


class RecordError(RuntimeError):
    pass


def _req(cond, msg: str) -> None:
    if not cond:
        raise RecordError(msg)


def __getattr__(name: str):
    if name in _LAZY:
        return globals().setdefault(name, load_script(_LAZY[name][0], module_name=_LAZY[name][1]))
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _try(fn, fb=None):
    try:
        return fn()
    except Exception:
        return fb


_m, _wr, _isd = (lambda n: globals()[n] if n in globals() else __getattr__(n)), (lambda: _m("_WR")), (lambda x: isinstance(x, dict))
_q, _s = (lambda s: quote(str(s), safe="")), (lambda d, k, fb="": str(d.get(k) or fb))
_sdir = lambda: Path(os.environ.get("HWF_STATE_DIR") or (Path.home() / ".hwf/state"))
role_ledger_path = lambda: _sdir() / "role-ledger.jsonl"
progress_path, cell = (lambda r, t: state_path(r, t).with_name("progress.json")), sanitize_cell
_read = lambda p: p.read_text("utf-8", errors="replace") if p.is_file() else ""
_glab = lambda h, m, p, *f: _wr().glab_api(h, m, p, *f)
_git = lambda r, *a: res.stdout.strip() if (res := _wr().git(r, *a)).returncode == 0 else None
_rev = lambda r, *a: [ln for ln in (_git(r, *a) or "").splitlines() if ln]
_commit = lambda r, ref: _git(r, "rev-parse", "--verify", f"{ref}^{{commit}}")
_ep = lambda iss: f"projects/{_q(iss.project)}/issues/{iss.iid}"
_ac_err = lambda u, cl: f"禁止：{u} 自动关闭 {'、'.join(cl)}；请改 MR 文案"
_iid_of = lambda t, u="": (
    tr[2] if (tr := parse_issue_triple(u)) else (m[1] if (m := re.search(r"(\d+)$", t or "")) else ""))
_find_rel = lambda r, t, u: (
    next((c for c in (f"release-{i}", f"origin/release-{i}") if _git(r, "rev-parse", "--verify", c)), None)
    if (i := _iid_of(t, u)) else None)
_step_fence = lambda ln, f: (
    ("" if f == s[:3] else (s[:3] if not f else f)) if (s := ln.lstrip()).startswith(("```", "~~~")) else f)
_norm_mode = lambda raw: (
    h if (h := next((m for m in MODES if (fl := " ".join(raw.split())) == m
                     or fl.startswith((m + "（", m + "(", m + " "))), ""))
    else _req(False, f"通知模式须为免打扰/详尽：{raw!r}"))
_TAIL_PARENS_RE = _rc(r"(?:\s*(?:（[^）]*）|\([^)]*\))|[。.;；\s])+$")
_INTERNAL_WAIT_TODO_RE = _rc(
    r"^(?:当前|目前|暂|暂时)?(?:正(?:在)?)?"
    r"(?:"
    r"(?:等待?|由)(?:收件箱|自动编排|子任务编排|拆单编排|(?:首批|本批|全部|上游|下游|后续)?子单|子任务)"
    r"(?:（[^）]{1,40}）|\([^)]{1,40}\)|[A-Za-z0-9#/_、,，\s-]{0,80})?"
    r"(?:全部|均已|均|已|都)?(?:自动)?(?:拉起|编排|推进|执行|开发|测试|交卷|完成|合入|汇总|唤醒|运行|进行中)"
    r"|(?:收件箱|自动编排|拆单编排)(?:自动)?(?:拉起|编排|推进|执行|运行|进行中)"
    r"|(?:首批|本批|全部|上游|下游|后续)?(?:子单|子任务)"
    r"(?:（[^）]{1,40}）|\([^)]{1,40}\)|[A-Za-z0-9#/_、,，\s-]{0,80})?"
    r"(?:全部|均已|均|已|都)?(?:自动)?(?:推进中|进行中|执行中|开发中|测试中|排队中|编排中|待拉起)"
    r")",
)
_USER_ACTION_OR_FAULT_RE = _rc(
    r"失败|熔断|卡在|阻塞|报错|异常|超时|请确认|请拍板|请提供|请授权|请合并|请检查|请处理|请回复|请决定|请验收"
)


def _is_internal_wait_todo(text: str) -> bool:
    """识别误将「等收件箱/子单自动推进」写入待用户事项的非阻塞写法。"""
    if is_no_user_todo(text):
        return False
    core = _TAIL_PARENS_RE.sub("", " ".join(str(text or "").split())).strip()
    return bool(core and _INTERNAL_WAIT_TODO_RE.match(core) and not _USER_ACTION_OR_FAULT_RE.search(core))


def _find_url(r: str, t: str, txt: str) -> str | None:
    """按 task 身份精确解析所属 issue URL，防止子单 STATE.md 先引用父单链接时串改父单标签。"""
    cands, seen = [], set()
    def _add(u) -> None:
        if (cu := canon_issue_url(u)) and cu not in seen:
            seen.add(cu)
            cands.append(cu)
    if pu := read_progress_json(r, t).get("issue"):
        _add(pu)
    for x in reversed(read_jsonl(state_path(r, t).with_name("notes.jsonl"))):
        x.get("issue") and _add(x["issue"])
    for ln in reversed(_read(Path(r) / INDEX_RELATIVE).splitlines()):
        if f"`{t}`" in ln:
            for m in ISSUE_URL_RE.finditer(ln):
                _add(m[0])
    for m in ISSUE_URL_RE.finditer(txt or ""):
        _add(m[0])
    if not cands:
        return None
    tl = str(t or "").strip().lower()
    if hit := next((u for u in cands if any(cid.lower() == tl for cid in task_id_candidates(u))), None):
        return hit
    if tid := _iid_of(t):
        return next((u for u in cands if (tr := parse_issue_triple(u)) and tr[2] == tid), None)
    return cands[0]


def _mr_closing(h: str, p: str, i: str) -> list[str]:
    rows = _try(lambda: _glab(h, "GET", f"projects/{_q(p)}/merge_requests/{i}/closes_issues"))
    return [f"#{r.get('iid')}" for r in (rows if isinstance(rows, list) else ())
            if _isd(r) and r.get("state") == "opened"]


def normalize_task_id(repo: str, task: str) -> str:
    if not (m := BARE_ISSUE_TASK_RE.match(raw := task.strip())):
        return raw
    try:
        _, proj = parse_git_remote(_git(repo, "remote", "get-url", "origin") or "")
    except ValueError:
        raise RecordError(f"裸任务号 {raw!r} 无法推仓库前缀")
    norm = f"{proj.strip('/').replace('/', '-')}-{m[1]}"
    norm != raw and print(f"规范化：{raw} -> {norm}", file=sys.stderr)
    return norm


def scheduler_of(explicit=None) -> tuple[str, str]:
    pane = (os.environ.get("HC_TERMINAL_ID") or os.environ.get("HERDR_PANE") or "").strip()
    try:
        name, resolved_pane = resolve_scheduler_identity(
            explicit, pane_id=pane, list_agents_fn=lambda: _wr().list_agents(),
        )
    except ValueError as exc:
        raise RecordError(str(exc)) from exc
    if explicit is not None and str(explicit).strip().strip("`").strip() not in ("", name):
        print(f"规范化调度者：{str(explicit).strip()} -> {name}", file=sys.stderr)
    return name, resolved_pane


def index_add(repo: str, task: str, input_text: str, status: str, queued: bool, scheduler=None) -> str:
    task = normalize_task_id(repo, task)
    _req(IndexRow(task, "", status).open, f"禁止新建终态 {status!r}，收尾走 wrapup.py")
    sched, pane = ("", "") if queued else scheduler_of(scheduler)
    owner = "—" if queued else (f"`{sched}` / `{pane}`" if pane else f"`{sched}`")
    try:
        return INDEX_STORE.append_row(
            repo, cell(task), input_text, owner, status, owner_scheduler=sched, reject_duplicate=not queued)
    except ValueError as exc:
        raise RecordError(str(exc)) from exc


def index_set(repo: str, task: str, status: str, scheduler=None) -> None:
    task = normalize_task_id(repo, task)
    _req(IndexRow(task, "", status).open, f"不能改终态 {status!r}，收尾走 wrapup.py")
    _wr().write_index_status(repo, task, scheduler_of(scheduler)[0], status)


def read_top(text: str) -> dict[str, str]:
    if top := read_state_top(text):
        return top
    out = {}
    for ln in text.split("\n"):
        if ln.startswith("## "):
            break
        if (m := _RX["top"].match(ln.rstrip("\r"))) and (k := m[1].strip()) in TOP_FIELDS:
            out[k] = _norm_mode(m[2].strip()) if k == "通知模式" else m[2].strip()
    return out


def state_compact(repo: str, task: str, max_lines=220, keep_sections=6, keep_bullets=25) -> dict:
    task, noop = normalize_task_id(repo, task), (
        lambda b: {"compacted": False, "before_lines": b, "after_lines": b, "archived_chunks": 0})
    sp, hp = state_path(repo, task), state_history_path(repo, task)
    if not sp.is_file():
        return noop(0)
    pin = "来源 授权 基线 关键决定 需求 理解卡 接口约定 步骤 依赖 验收口径 待定清单 上线清单".split()
    logk = "成员 收取 过程 流水 记录 日志 轮次 交接".split()
    is_pin = lambda h: any(k in (t := h.lstrip("#").strip()) for k in pin) and (
        not any(k in t for k in logk) or any(k in t for k in ("来源", "授权", "关键决定")))
    with file_lock(sp.with_name("STATE.lock")):
        raw = sp.read_text(encoding="utf-8")
        before = raw.count("\n") + int(bool(raw) and not raw.endswith("\n"))
        if before <= max_lines and len(raw.encode("utf-8")) <= 28_000:
            return noop(before)
        hf, pre, secs, fn = ("```" in raw or "~~~" in raw), [], [], ""
        for ln in raw.splitlines():
            fn = _step_fence(ln, fn) if hf else ""
            secs.append((ln, [])) if (not fn and ln.startswith("## ")) else (secs[-1][1] if secs else pre).append(ln)
        up = [i for i, (h, _) in enumerate(secs) if not is_pin(h)]
        drop, arch, kept = set(up[:-keep_sections]) if len(up) > keep_sections else set(), [], []
        for idx, (hdr, body) in enumerate(secs):
            if idx in drop or is_pin(hdr):
                (arch.append("\n".join([hdr, *body]).rstrip("\n ")) if idx in drop else kept.append((hdr, body)))
                continue
            intro, blks, pa, bf, sub = [], [], 0, "", False
            for ln in body:
                bf = _step_fence(ln, bf) if hf else ""
                if not bf and ln.startswith("### "):
                    sub = True
                    break
                if not bf and ln.startswith("- "):
                    blks.append([ln])
                elif not bf and not blks and ln.startswith(">") and (m := _RX["arch"].match(ln.strip())):
                    pa += int(m[1])
                else:
                    (blks[-1] if blks else intro).append(ln)
            cut, ki = (0 if sub else max(0, len(blks) - keep_bullets)), [l for l in intro if l.strip()]
            if sub or (not cut and not pa):
                kept.append((hdr, body))
            else:
                cut and arch.append("\n".join([hdr, "", *(x for b in blks[:cut] for x in b)]).rstrip("\n "))
                h = f"> 早期累计 {pa + cut} 条历史记录已无损归档至同目录 `STATE-history.md`"
                kept.append((hdr, ["", *(ki + [""] if ki else []), h, "", *(x for b in blks[cut:] for x in b)]))
        if not arch:
            return noop(before)
        bat = f"\n<!-- archived at {time.strftime('%Y-%m-%d %H:%M:%S')} -->\n\n" + "\n\n".join(arch) + "\n"
        if not hp.is_file() or not hp.stat().st_size:
            atomic_write_text(hp, f"# {task} 调度历史归档（STATE-history.md）\n\n"
                              "> 本文件由 `task-record.py` 自动从 `STATE.md` 无损迁入，供按需检索早期轮次证据。\n" + bat)
        else:
            with hp.open("ab+") as fh:
                fh.seek(-1, os.SEEK_END)
                fh.write((b"\n" if fh.read(1) != b"\n" else b"") + bat.encode("utf-8"))
        pt = "\n".join(pre).rstrip()
        if "STATE-history.md" not in pt:
            pt = f"{pt}\n\n> 早期历史已归档至 `STATE-history.md`。"
        atomic_write_text(sp, doc := f"{pt}\n\n" + "\n\n".join("\n".join([h, *b]).rstrip() for h, b in kept) + "\n")
        return {"compacted": True, "before_lines": before, "after_lines": doc.count("\n"),
                "archived_chunks": len(arch), "history_path": str(hp)}


def _sync_labels(url: str, stage, *, req_type=False, rm_memo=False):
    def _go():
        iss = _wr().parse_issue(url)
        if _isd(d := _glab(iss.host, "GET", ep := _ep(iss))) and d.get("state") != "closed":
            a, r, _ = _m("_GP").plan_stage_label_update(
                d.get("labels") or (), stage, ensure_type=req_type, remove_memo=rm_memo)
            fs = ([f"remove_labels={','.join(r)}"] if r else []) + ([f"add_labels={','.join(a)}"] if a else [])
            fs and _glab(iss.host, "PUT", ep, *fs)
    (stage or req_type or rm_memo) and _try(_go)


def _is_shared_subtask_url(issue_url: str) -> bool:
    """判断 issue_url 是否为 split-plans.json 中登记的 shared（一起上线）子单。"""
    cu = canon_issue_url(issue_url)
    tr = parse_issue_triple(cu)
    reg_path = _sdir() / "split-plans.json"
    if not cu or not reg_path.is_file():
        return False
    for pu, ent in read_json_dict(reg_path).items():
        if not (_isd(ent) and _s(ent, "release_mode").lower() == "shared"):
            continue
        pf = Path(_s(ent, "progress_file") or _s(ent, "progress_path"))
        if not pf.is_file():
            continue
        pl = read_json_dict(pf)
        if _s(pl, "release_mode").lower() != "shared":
            continue
        ptr = parse_issue_triple(canon_issue_url(_s(pl, "issue", pu)))
        for sp in (pl.get("steps") or ()):
            if not _isd(sp):
                continue
            scu = canon_issue_url(_s(sp, "child_url"))
            if scu and scu == cu:
                return True
            if tr and ptr and tr[0] == ptr[0] and tr[1] == ptr[1] and sp.get("child") and str(sp["child"]) == str(tr[2]):
                return True
    return False


def _sync_stage_after_state_set(repo: str, task: str, state_text: str, top, *, field: str = "") -> None:
    st, w, gp = top.get("当前阶段", "").strip(), top.get("待用户事项", "").strip(), _m("_GP")
    if ("对话模式" not in st
            and (gp.is_delivery_state_text(state_text) or bool(read_progress_json(repo, task).get("approved_by")))
            and (url := _find_url(repo, task, state_text))):
        inferred = gp.infer_delivery_stage_from_text(st)
        has_todo = not is_no_user_todo(w)
        if not has_todo and inferred is None and gp._NON_STAGE_RE.search(st):
            return
        def _go():
            iss = _wr().parse_issue(url)
            if not (_isd(d := _glab(iss.host, "GET", ep := _ep(iss))) and d.get("state") != "closed"):
                return
            cur = d.get("labels") or ()
            active_stages = (gp.TODO_STAGE_LABEL, gp.PLANNING_STAGE_LABEL, gp.DEV_STAGE_LABEL, gp.TEST_STAGE_LABEL)
            if inferred == gp.READY_TO_SHIP_LABEL:
                # 已进入「待上线」交卷待合并阶段时，待用户事项写的是验收/合 MR 指引，不得反手覆盖成「等你处理」
                tgt = inferred
            elif has_todo:
                # 仅改「当前阶段」且 GitLab 已被恢复到在途阶段时，不拿尚未清空的旧「待用户事项」反手覆写回「等你处理」
                if (field == "当前阶段" and inferred != gp.WAITING_LABEL
                        and gp.WAITING_LABEL not in cur and gp.READY_TO_SHIP_LABEL not in cur
                        and any(lb in cur for lb in active_stages)):
                    tgt = inferred
                else:
                    tgt = gp.WAITING_LABEL
            elif inferred:
                tgt = inferred
            elif gp.WAITING_LABEL in cur:
                # 显式清空「待用户事项」后，即使阶段文案未命中具体关键词，也不得继续滞留「状态:等你处理」
                tgt = gp.DEV_STAGE_LABEL
            else:
                tgt = None
            if not tgt:
                return
            a, r, _ = gp.plan_stage_label_update(cur, tgt, ensure_type=False, remove_memo=False)
            fs = ([f"remove_labels={','.join(r)}"] if r else []) + ([f"add_labels={','.join(a)}"] if a else [])
            fs and _glab(iss.host, "PUT", ep, *fs)
        _try(_go)


def _write_state_top_field(repo: str, task: str, field: str, clean: str) -> tuple[Path, str, dict[str, str]]:
    (sp := state_path(repo, task)).parent.mkdir(parents=True, exist_ok=True)
    with file_lock(sp.with_name("STATE.lock")):
        txt, title = _read(sp), f"# {task} 调度记录"
        if TOP_OPEN in txt and TOP_CLOSE in txt:
            s, e = txt.index(TOP_OPEN), txt.index(TOP_CLOSE) + len(TOP_CLOSE)
            title, top, body = txt[:s].strip() or title, read_state_top(txt), txt[e:].lstrip("\n")
        else:
            hd, sep, rest = txt.partition("\n## ")
            lns = hd.split("\n")
            title = next((l for l in lns if l.startswith("# ")), title)
            top = read_top(txt)
            bl = [l for l in lns if not l.startswith("# ")
                  and not ((m := _RX["top"].match(l.rstrip("\r"))) and m[1].strip() in TOP_FIELDS)]
            body = ("\n".join(bl) + (sep + rest if sep else "")).lstrip("\n")
        top = {"通知模式": "免打扰", **top, field: clean}
        ks = (*[k for k in TOP_FIELDS if k in top], *[k for k in top if k not in TOP_FIELDS])
        blk = "\n".join([TOP_OPEN, *(f"- {k}：{top[k]}" for k in ks), TOP_CLOSE])
        doc = "\n".join([title.rstrip(), "", blk, *(["", body.rstrip()] if body.strip() else [])]) + "\n"
        atomic_write_text(sp, doc)
    return sp, doc, top


def state_set(repo: str, task: str, field: str, value: str) -> Path:
    task = normalize_task_id(repo, task)
    _req(field in TOP_FIELDS, f"STATE 顶部只支持：{', '.join(TOP_FIELDS)}")
    clean = _norm_mode(value) if field == "通知模式" else " ".join(str(value or "").split())
    lim = NOW_LIMIT if field == "当前阶段" else (120 if field == "待用户事项" else 0)
    _req(not lim or len(clean) <= lim, f"{field}最多 {lim} 字（现 {len(clean)} 字）")
    sp, doc, top = _write_state_top_field(repo, task, field, clean)
    if len(doc.splitlines()) > 220 or len(doc.encode("utf-8")) > 28_000:
        state_compact(repo, task)
        doc = sp.read_text(encoding="utf-8")
    if field in ("当前阶段", "待用户事项"):
        progress_path(repo, task).is_file() and _try(lambda: progress(repo, task))
        _sync_stage_after_state_set(repo, task, doc, top, field=field)
    return sp


def body_autoclose_problems(body: str, checked_urls: set[str]) -> list[str]:
    seen, probs = set(checked_urls), []
    for m in _RX["mr"].finditer(body or ""):
        if (u := m[0]) not in seen:
            seen.add(u)
            mr = _try(lambda m=m: _glab(m["host"], "GET", f"projects/{_q(m['project'])}/merge_requests/{m['iid']}"))
            if _isd(mr) and mr.get("state") == "opened" and (cl := _mr_closing(m["host"], m["project"], m["iid"])):
                probs.append(_ac_err(u, cl))
    return probs


def check(will: str) -> tuple[str, str]:
    act, _, tgt = will.partition("=")
    if act == "merge":
        _req(m := _RX["mr"].match(tgt), f"--will merge= 须为 MR 链接：{tgt}")
        mr = _glab(m["host"], "GET", f"projects/{_q(m['project'])}/merge_requests/{m['iid']}")
        return (("no", f"{tgt} 状态 {mr.get('state')}") if mr.get("state") != "opened"
                else ("autoclose", _ac_err(tgt, cl)) if (cl := _mr_closing(m["host"], m["project"], m["iid"]))
                else ("no", f"{tgt} 有冲突") if mr.get("has_conflicts")
                else ("ok", f"可合并 {tgt}") if (mr.get("user") or {}).get("can_merge", True)
                else ("no", f"没有把 {tgt} 合并的权限"))
    if act == "tag":
        _req(m := re.match(r"^https?://(?P<host>[^/\s]+)/(?P<project>[^\s@]+)@(?P<tag>\S+)$", tgt),
             f"--will tag= 格式错：{tgt}")
        ep, h, tg = f"projects/{_q(m['project'])}", m["host"], m["tag"]
        if (rules := _try(lambda: _glab(h, "GET", f"{ep}/protected_tags?per_page=100"))) is None:
            return "unknown", f"读不到 {m['project']} 的受保护 tag 规则"
        pm = (pj.get("permissions") or {}) if _isd(pj := _glab(h, "GET", ep)) else {}
        lvl = max(int((pm.get(k) or {}).get("access_level") or 0) for k in ("project_access", "group_access"))
        hit = next((
            r.get("name") for r in (rules if isinstance(rules, list) else ())
            if re.fullmatch(".*".join(re.escape(p) for p in _s(r, "name").split("*")), tg)
            and (rq := [int(x.get("access_level") or 0) for x in (r.get("create_access_levels") or ())])
            and all(lvl < q for q in rq)), None)
        return ("no", f"{tg} 命中受保护规则 {hit}，无权创建") if hit else ("ok", f"可创建 tag {tg}")
    _req(act == "none", f"不支持的 --will：{will}")
    return "ok", "用户自行操作"


def _strip_fences(text: str) -> str:
    if not text or ("```" not in text and "~~~" not in text):
        return text or ""
    out, fn = [], ""
    for ln in text.splitlines():
        if (nf := _step_fence(ln, fn)) != fn:
            fn = nf
        elif not fn:
            out.append(ln)
    return "\n".join(out)


def _strip_folded_and_fences(text: str) -> str:
    cl = _strip_fences(text)
    if "<details" in cl.lower():
        while _RX["din"].search(cl):
            cl = _RX["din"].sub("", cl)
        cl = _RX["dun"].sub("", cl)
    return cl


def legacy_upload_url_problems(body: str) -> list[str]:
    bad = dict.fromkeys(m[0] for m in _RX["leg"].finditer(_RX["code"].sub("", _strip_fences(body))))
    return [f"附件旧路径（404，须用 /-/project/<ID>/uploads/ 直链）：{u}" for u in bad]


def _find_table(md: str):
    trm = lambda s: s[s.startswith("|") : (-1 if s.endswith("|") and not s.endswith(r"\|") else None)]
    rf = lambda ln: (
        [c.replace(r"\|", "|").strip() for c in (_RX["pipe"].split(t) if r"\|" in t else t.split("|"))]
        if "|" in (s := ln.strip()) and (t := trm(s)) is not None else [])
    lns, i = md.splitlines(), 0
    while i + 1 < len(lns):
        if "|" in lns[i] and "|" in lns[i + 1]:
            hs, ss = rf(lns[i]), rf(lns[i + 1])
            if len(hs) >= 3 and len(ss) == len(hs) and all(_RX["sep"].fullmatch(s) for s in ss):
                rows, i = [], i + 2
                while i < len(lns) and "|" in lns[i] and lns[i].strip():
                    rows.append((r := rf(lns[i])) + [""] * max(0, len(hs) - len(r)))
                    i += 1
                ic = next((k for k, h in enumerate(hs) if "验收" in h), None)
                rc = next((k for k, h in enumerate(hs) if k != ic and any(w in h for w in ("结果", "结论", "状态"))), None)
                ec = [k for k in range(len(hs)) if k not in (ic, rc)]
                if ic is not None and rc is not None and ec and any(
                    any(w in hs[k] for w in ("录屏", "视频", "证据", "说明", "时间")) for k in ec
                ):
                    return hs, ic, rc, ec, rows
                continue
        i += 1
    return None


def _escape_table_cell(text: str) -> str:
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = [ln.strip().replace("|", r"\|") for ln in s.split("\n") if ln.strip()]
    return "<br>".join(lines)


def render_acceptance_table(data) -> str:
    """将结构化验收证据渲染为固定 3 列「验收标准对账表」（天然满足 acceptance_table_problems 校验）。"""
    items = data.get("items") if isinstance(data, dict) else data
    _req(isinstance(items, list) and len(items) > 0, "验收证据 JSON 须为非空数组或含非空 items 数组的对象")
    rows = [
        "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |",
        "| --- | --- | --- |",
    ]
    for idx, raw in enumerate(items, 1):
        _req(isinstance(raw, dict), f"第 {idx} 项验收证据必须是对象")
        num = raw.get("id", raw.get("index", idx))
        crit = str(raw.get("criterion") or raw.get("title") or raw.get("standard") or "").strip()
        _req(bool(crit), f"第 {idx} 项验收证据缺少 criterion")
        col1 = _escape_table_cell(crit if _RX["ac"].match(_RX["lead"].sub("", crit)) else f"{num}. {crit}")
        raw_res = raw.get("result") if "result" in raw else raw.get("status")
        _req(
            isinstance(raw_res, str) and bool(raw_res.strip()),
            f"第 {idx} 项验收证据缺少明确的 result/status 字符串（严禁缺省默认通过）",
        )
        col2 = _escape_table_cell(raw_res.strip())
        ev_parts: list[str] = []
        if summary := str(raw.get("summary") or raw.get("note") or raw.get("evidence") or "").strip():
            ev_parts.append(_escape_table_cell(summary))
        media_list = raw.get("media") or ()
        _req(isinstance(media_list, (list, tuple)), f"第 {idx} 项 media 必须是数组")
        for m in media_list:
            if not isinstance(m, dict):
                continue
            label = str(m.get("label") or m.get("scene") or "实测录屏").strip()
            tr = str(m.get("time_range") or m.get("time") or "").strip()
            hdr = f"{label} {tr}：" if tr else f"{label}："
            ev_parts.append(_escape_table_cell(hdr))
            md_emb = str(m.get("markdown") or "").strip()
            if not md_emb:
                mp = str(m.get("markdown_path") or m.get("rel_path") or "").strip()
                alt = str(m.get("alt") or label).strip()
                if mp:
                    md_emb = f"![{alt}]({mp})"
            if md_emb:
                ev_parts.append(md_emb.replace("|", r"\|"))
            if wurl := str(m.get("web_url") or m.get("url") or "").strip():
                ev_parts.append(f"直链： {wurl} ")
        col3 = "<br>".join(p for p in ev_parts if p) or "见说明"
        rows.append(f"| {col1} | {col2} | {col3} |")
    return "\n".join(rows) + "\n"


def _inject_evidence_table(body: str, evidence_data) -> str:
    """将结构化渲染的 3 列对账表注入正文折叠区外（支持占位符 <!-- hwf:acceptance-table -->）。"""
    tbl = render_acceptance_table(evidence_data).strip()
    marker = "<!-- hwf:acceptance-table -->"
    if marker in body:
        return body.replace(marker, tbl, 1)
    m = re.search(r"(?i)<details\b", body)
    if m:
        head, tail = body[: m.start()].rstrip(), body[m.start() :]
        return f"{head}\n\n{tbl}\n\n{tail}"
    return f"{body.rstrip()}\n\n{tbl}\n"


def acceptance_table_problems(body: str, *, kind: str, repo="", task="",
                              already_delivered=False, outer=None) -> list[str]:
    ca = _strip_folded_and_fences(body) if outer is None else outer
    if not (kind in ("step-done", "delivery-done")
            or (kind == "todo" and not already_delivered and _RX["fclaim"].search(ca))):
        return []
    if (tb := _find_table(ca)) is None:
        return ["「验收标准逐条对账表」在 <details> 内，请移出" if _find_table(_strip_fences(body)) is not None
                else "缺少「验收标准逐条对账表」"]
    hs, ic, rc, ec, rows = tb
    if not rows:
        return ["「验收标准逐条对账表」无数据行"]
    probs, seen, vn, whole = [], set(), 0, kind != "step-done"
    # 固定 3 列「验收标准 | 结果 | 过程录屏与时间段 / 验证证据」，避免拆出附件直链等列把播放器挤扁
    if len(hs) != 3 or (ic, rc, ec) != (0, 1, [2]):
        probs.append(
            f"对账表须固定 3 列「| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |」（当前 {len(hs)} 列：{' | '.join(hs)}），"
            "严禁将附件直链、序号或摘要单独拆列以免挤扁视频播放器；请全部收进第 3 列并用 <br> 分行纵排"
        )
    for rn, row in enumerate(rows, 1):
        ir, p = row[ic].strip(), f"对账表第 {rn} 行"
        if m := _RX["ac"].match(_RX["lead"].sub("", ir)):
            seen.add(int(m["num"]))
        else:
            probs.append(f"{p}缺编号：{ir[:40]}")
        res_clean = _RX["code"].sub("", row[rc]).strip(" -—")
        if not res_clean:
            probs.append(f"{p}结果为空")
        ev, cl, err = (e := " ".join(row[c] for c in ec).strip()), _RX["code"].sub("", e), ""
        is_exempt_row = bool(
            re.search(r"默认不验|不适用|\bN/?A\b", f"{res_clean} {cl}", re.I)
            or (kind == "step-done" and re.search(r"归属步骤|见步骤|后续步骤", f"{res_clean} {cl}"))
        )
        if whole and res_clean and not is_exempt_row and re.search(
            r"未通过|不通过|失败|无法判断|无法验证|证据不足|阻塞|待验证|未验证|待定|"
            r"(?<![a-z])(?:fail|failed|blocked|cannot_verify|unknown|inconclusive|pending)(?![a-z])",
            res_clean,
            re.I,
        ):
            probs.append(
                f"{p}结果为「{res_clean}」，必验项失败或无法判断时严禁宣告完成（请保留现场并用 --kind risk/todo 说明缺口与下一步）"
            )
        if any((_RX["vm"].search(s) or _RX["im"].search(s)) and not (_RX["vm"].fullmatch(s) or _RX["im"].fullmatch(s))
               for s in (x.strip() for x in _RX["br"].split(cl))):
            probs.append(
                f"{p}内嵌录屏/截图未用 <br> 独立成行，请按「实测说明<br>场景 时间段：<br>![说明](/uploads/...)<br>直链： https://...」用 <br> 纵排"
            )
        if ve := list(_RX["vm"].finditer(cl)):
            vn += 1
            ds = {m["secret"].lower() for m in _RX["vd"].finditer(cl)}
            if ms := [m["rel"] for m in ve if m["secret"].lower() not in ds]:
                probs.append(f"{p}缺 /-/project/ 直链：{', '.join(ms)}")
            not _RX["tr"].search(cl) and probs.append(f"{p}缺录屏时间段")
        elif _RX["vm"].search(ev):
            err = "播放器被反引号包裹"
        elif _RX["va"].search(ev):
            err = "未内嵌 mp4 播放器"
        elif _RX["ia"].search(ev):
            ie, ds = list(_RX["im"].finditer(cl)), {m["secret"].lower() for m in _RX["id"].finditer(cl)}
            ok = ((bool(ie) and all(m["secret"].lower() in ds for m in ie)
                   and (_RX["vfb"].search(cl) or _RX["uapi"].search(ev)))
                  or (_RX["uex"].search(cl) and _RX["nurl"].search(ev)))
            err = "" if ok else "仅贴静态截图、未附录屏"
        elif not ((_RX["uapi"].search(ev) and len(ev) >= 10) or "默认不验" in cl
                  or (_RX["uex"].search(cl) and _RX["nurl"].search(ev))
                  or (kind == "step-done" and re.search(r"归属步骤|见步骤|后续步骤", cl))):
            err = "缺录屏证据或免录说明"
        err and probs.append(f"{p}{err}")
    if whole and seen:
        mx = max(seen)
        if mn := [str(n) for n in range(1, mx + 1) if n not in seen]:
            probs.append(f"编号不连续，漏第 {'、'.join(mn)} 条")
        if repo and task:
            tr = state_path(repo, task).parent
            cs = [(md.stat().st_mtime, md.name, len(ns))
                  for sub in (tr / "planning", tr / "analysis") if sub.is_dir()
                  for md in sub.glob("*.md") if not md.name.endswith((".comment.md", ".publish.md"))
                  if (raw := _read(md)) and not card_check(raw)
                  and "待澄清" not in (sc := card_sections(raw)).get("复杂度判定", "")
                  and (ns := {int(m[1]) for m in re.finditer(r"^\s*(\d+)[.、)]\s+", sc.get("验收条件", ""), re.M)})]
            cs and mx < (exp := max(cs)[2]) and probs.append(f"确认了 {exp} 条验收条件，仅到第 {mx} 条")
    if whole and not vn and repo and task and (td := state_path(repo, task).parent / "testing").is_dir():
        any(p.is_file() and p.stat().st_size > 0 for e in ("*.mp4", "*.webm") for p in td.rglob(e)) and probs.append(
            "testing/ 目录已录制 .mp4，对账表 0 视频")
    return probs


def note_content_guard_problems(body: str, *, kind: str, jev=None,
                                hwf_home=None, state_dir=None, outer=None) -> list[str]:
    if _RX["secret"].search(body or ""):
        return ["拦截：命中高危私钥/Token"]
    if jev is None:
        return []
    jg, jc, cl = _m("_JG"), _m("_JC"), _strip_folded_and_fences(body) if outer is None else outer
    ms = [r for r in jg.active_rules("gate5_note_guard", jg.HWF_HOME if hwf_home is None else hwf_home)
          if kind in (r.get("kinds") or ("todo", "risk", "answer", "delivery-done"))
          and len(cl) >= int(r.get("min_outer_chars") or 0)]
    qs = {str(r["rule_id"]): jc.Noul(r["instructions_en"], {"true": r["true_en"], "false": r["false_en"]}) for r in ms}
    if not qs or (res := _try(lambda: jev.decide(state={"kind": kind, "body": cl[:6000]}, questions=qs, timeout_s=15.0))) is None:
        return []
    th = {str(r["rule_id"]): float(r.get("threshold") or 0.85) for r in ms}
    sc = {k: round(float(res.noul(k)), 4) for k in qs}
    tg = {k: v for k, v in sc.items() if v >= th[k]}
    nr = {k: v for k, v in sc.items() if k not in tg and v >= max(0.0, th[k] - 0.12)}
    jg.record_gate_event("gate5_note_guard", "blocked" if tg else "clean", rules_evaluated=list(qs),
                         rules_triggered=tg, near_misses=nr, meta={"kind": kind}, state_dir=state_dir)
    return [f"内容守卫拦截（{k}={tg[k]:.2f}）：{r.get('error_zh') or r.get('title_zh')}"
            for r in ms if (k := str(r["rule_id"])) in tg]


def _load_task_role_ledger(repo: str, task: str, issue_url="", *, iid_tag="", release_ref="") -> list[dict]:
    _m("_FS").sync_role_ledger(lg := role_ledger_path())
    if iid_tag:
        i = re.sub(r"\D+", "", str(iid_tag))
        return ROLE_LEDGER_INDEX.query_task(lg, repo=repo, issue_url=issue_url, iid=i) if i else []
    iid = _iid_of(task, issue_url) or (m[1] if (release_ref and (m := re.search(r"(\d+)$", release_ref))) else "")
    return ROLE_LEDGER_INDEX.query_task(lg, repo=repo, task=task, issue_url=issue_url, iid=iid)


def _is_debug_or_tiny_exempt(state_text: str, body="", *, allow_tiny=True) -> bool:
    if _RX["upstd"].search(comb := f"{state_text or ''}\n{body or ''}"):
        return False
    if m := _RX["fmode"].search(state_text or ""):
        if any(w in (mv := m[1].strip().lower()) for w in ("常规", "标准", "standard")):
            return False
        if "debug" in mv or (allow_tiny and any(w in mv for w in ("极简", "tiny"))):
            return True
    return any((_RX["dflow"].search(ln) and not _RX["dneg"].search(ln) and not _RX["dctx"].search(ln))
               or (allow_tiny and _RX["tpos"].search(ln) and not _RX["tneg"].search(ln) and not _RX["thist"].search(ln))
               for ln in comb.split("\n"))


def _overlap(a, b):
    ks = (("pane_id", "pane"), ("session", "session_id"), ("name", "member"))
    (pa, sa, na), (pb, sb, nb) = (tuple((_s(r, x) or _s(r, y)).strip() for x, y in ks) for r in (a, b))
    return (f"同窗格 {pa}" if pa and pb and pa == pb else f"同会话 {sa}" if sa and sb and sa == sb
            else f"同成员 {na}" if na and nb and na == nb and not (pa and pb and pa != pb) else None)


def _split_roles(rows):
    rl = lambda r: (_s(r, "profile") or _s(r, "role")).strip().lower()
    devs = [r for r in rows if rl(r) in DEV_ROLES]
    ld = max((float(r["_ts_epoch"]) for r in devs if r.get("_ts_epoch") is not None), default=None)
    revs = [r for r in rows if rl(r) in ("code-review", "review", "reviewer")
            or (rl(r) == "arch" and ld is not None and (ts := r.get("_ts_epoch")) is not None and float(ts) > ld)]
    return devs, revs, [r for r in rows if rl(r) in TEST_ROLES]


def _has_trusted_manual_reviewer(repo: str, task: str, issue_url="", release_ref="") -> bool:
    rows = _load_task_role_ledger(repo, task, issue_url, release_ref=release_ref)
    devs, revs, _ = _split_roles(rows)
    return bool(revs) and any(all(_overlap(d, rv) is None for d in devs) for rv in revs)


def independence_problems(body: str, *, kind: str, repo="", task="", issue_url="", outer=None) -> list[str]:
    if kind != "delivery-done":
        return []
    cl = _strip_folded_and_fences(body) if outer is None else outer
    if _RX["selfrev"].search(cl):
        return ["独立性硬门禁：禁止 dev 自审"]
    if not (repo and task):
        return []
    sp = state_path(repo, task)
    psteps = [s for s in (read_progress_json(repo, task).get("steps") or ()) if _isd(s) and s.get("child")]
    ex = _is_debug_or_tiny_exempt(_read(sp), cl, allow_tiny=not psteps)
    devs, revs, tests = _split_roles(rows := _load_task_role_ledger(repo, task, issue_url))
    probs = [f"成员独立性冲突：dev 与{lb}重合（{w}）"
             for lb, ps in (("代码评审", revs), ("独立测试", tests)) for d in devs for p in ps if (w := _overlap(d, p))]
    if psteps:
        pproj = tr[1] if (tr := parse_issue_triple(issue_url)) else ""
        cdevs = []
        for stp in psteps:
            cid = int(stp["child"])
            cu = canon_issue_url(stp.get("child_url"))
            ctr = parse_issue_triple(cu) if cu else None
            sproj = (ctr[1] if ctr else _s(stp, "project").strip("/").lower())
            xrepo = bool(sproj and pproj and sproj != pproj)
            crows = (_load_task_role_ledger("", "", issue_url=cu, iid_tag=str(cid))
                     if (xrepo and cu) else _load_task_role_ledger(repo, "", iid_tag=str(cid)))
            cd, cr, _ = _split_roles(crows)
            cdevs += [(cid, d) for d in cd]
            probs += ([] if ex or not cd or cr else [f"子单 #{cid} 缺少独立代码评审记录"]) + [
                f"子单 #{cid} 成员独立性冲突重合（{w}）" for d in cd for rv in cr if (w := _overlap(d, rv))]
        return probs + [f"真机验收者与子单 #{cid} dev 重合（{w}）" for t in tests for cid, d in cdevs if (w := _overlap(t, d))]
    if not rows:
        return []
    nv = bool(_RX["novid"].search(cl)) and not _RX["vm"].search(cl) and not (
        (sp.parent / "testing").is_dir() and any((sp.parent / "testing").rglob("*.mp4")))
    return probs + ([] if ex or revs else ["缺少独立代码评审记录"]) + ([] if nv or tests else ["缺少独立测试角色记录"])


def _release_tip_commits(repo: str, release_ref: str, base_ref="") -> list[str]:
    base = next((c for c in ([base_ref] if base_ref else []) + ["origin/main", "main", "origin/master", "master"]
                 if c and _git(repo, "rev-parse", "--verify", c)), "")
    return _rev(repo, "rev-list", "--no-merges", f"{base}..{release_ref}" if base else release_ref)


def _eval_approval(repo, tdir: Path, commits, *, task, issue_url, release_ref, prefix, req_empty):
    ap, sn, mn = set(), 0, set()
    for sf in sorted(tdir.glob("loop-*/**/summary.json")):
        if d := read_json_dict(sf):
            sn += 1
            if d.get("outcome") == "approved" and (sha := _s(d, "final_sha").strip()) and (f := _commit(repo, sha)):
                ap.add(f)
    for rf in iter_manual_review_files(tdir):
        txt = _read(rf)
        if _RX["rpass"].search(txt) and not _RX["rfail"].search(txt) and (
            cs := list(dict.fromkeys(m[0].lower() for m in re.finditer(r"\b[0-9a-f]{7,40}\b", txt, re.I)))
        ):
            r = run_cmd(["git", "-C", repo, "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                        input_text="\n".join(cs) + "\n", timeout=10)
            r.returncode == 0 and mn.update(
                p[0] for ln in r.stdout.splitlines() if len(p := ln.split()) == 2 and p[1] == "commit")
    if mn:
        if not _has_trusted_manual_reviewer(repo, task, issue_url, release_ref):
            return [f"{prefix}手工评审稿缺少独立评审角色记录（缺少独立代码评审记录）"]
        ap |= mn
    if not sn and not mn:
        return [f"{prefix}未通过独立代码评审：无过审稿"] if req_empty else []
    wr = _wr()
    bad = [c[:12] for c in commits if c not in ap
           and not any(wr.git(repo, "merge-base", "--is-ancestor", c, a).returncode == 0 for a in ap)]
    return [f"{prefix}未通过独立代码评审：{', '.join(bad)}"] if bad else []


def release_review_approval_problems(repo: str, release_ref: str, commits, *,
                                     task=None, task_dir=None, issue_url="") -> list[str]:
    tdir = Path(task_dir) if task_dir is not None else (
        state_path(repo, normalize_task_id(repo, task)).parent if task else None)
    if tdir is None and (tr := Path(repo) / ".hwf/tmp").is_dir() and (
        m := re.search(r"release-(\d+)$", release_ref or "")
    ):
        tdir = next((d for d in sorted(tr.iterdir())
                     if d.is_dir() and (d.name == m[1] or d.name.endswith(f"-{m[1]}"))), None)
    if not (tdir and tdir.is_dir()) or _is_debug_or_tiny_exempt(
        _read(sp := tdir / "STATE.md"), allow_tiny=not progress_path(repo, tdir.name).is_file()
    ) or not (res := [f for c in commits if (f := _commit(repo, c))]):
        return []
    return _eval_approval(repo, tdir, res, task=task or tdir.name, issue_url=issue_url,
                          release_ref=release_ref, prefix="", req_empty=task_dir is not None or sp.is_file())


def release_repo_gate_problems(repo: str, release_ref: str, commits, *,
                               task=None, task_dir=None, prefix: str = "",
                               base_ref: str = "", required_files=None) -> list[str]:
    """核验终版发布内容是否已过覆盖实际范围的确定性验证基座门禁（含常规/极简/debug 全路径，无豁免）。"""
    vb = _m("_VB")
    tdir = Path(task_dir) if task_dir is not None else (
        state_path(repo, normalize_task_id(repo, task)).parent if task else None)
    if tdir is None and (tr := Path(repo) / ".hwf/tmp").is_dir() and (
        m := re.search(r"release-(\d+)$", release_ref or "")
    ):
        tdir = next((d for d in sorted(tr.iterdir())
                     if d.is_dir() and (d.name == m[1] or d.name.endswith(f"-{m[1]}"))), None)
    bdir = vb.base_dir_for(repo, state_root=_sdir())
    has_base = (bdir / "manifest.yaml").is_file() or vb.load_repo_contract(Path(repo)).get("has_repo_contract")
    has_task_gate = bool(tdir and (tdir / "repo-gate-latest.json").is_file())
    if not (has_base or has_task_gate):
        return []
    resolved = [f for c in commits if (f := _commit(repo, c))]
    if not resolved:
        return []
    ok, missing = vb.has_valid_gate_receipt(
        repo,
        resolved,
        task_dir=tdir,
        state_root=_sdir(),
        base_ref=base_ref,
        required_files=required_files,
    )
    if ok:
        return []
    return [f"{prefix}未通过覆盖当前改动范围的确定性验证基座门禁 repo-gate.py（含极简/debug 全路径必过）：{', '.join(missing)}"]


def delivery_repo_gate_problems(body: str, *, repo="", task="", issue_url="") -> list[str]:
    if not (repo and task):
        return []
    if not (ref := _find_rel(repo, task, issue_url)):
        return []
    base = next((c for c in ("origin/main", "main", "origin/master", "master")
                 if _git(repo, "rev-parse", "--verify", c)), "")
    rel_sha = _commit(repo, ref)
    if rel_sha:
        chg = _rev(repo, "diff", "--name-only", f"{base}..{rel_sha}") if base else None
        targets = [rel_sha]
    else:
        targets = _release_tip_commits(repo, ref, base_ref=base)
        chg = None
    if not targets:
        return []
    return release_repo_gate_problems(
        repo, ref, targets, task=task, task_dir=state_path(repo, task).parent,
        prefix="终版 HEAD 确定性门禁拦截：", base_ref=base, required_files=chg,
    )


def delivery_semantic_lint_fallback_problems(body: str, *, repo="", task="", issue_url="", outer=None) -> list[str]:
    """免审路径（极简/debug）若 semantic-lint 因 Jev 不可用跳过，须由已有独立角色补核三条安全红线。"""
    if not (repo and task):
        return []
    tdir = state_path(repo, task).parent
    if not tdir.is_dir():
        return []
    steps = read_progress_json(repo, task).get("steps") or ()
    cl = _strip_folded_and_fences(body) if outer is None else outer
    allow_tiny = not any(_isd(s) and s.get("child") for s in steps)
    if not _is_debug_or_tiny_exempt(_read(tdir / "STATE.md"), cl, allow_tiny=allow_tiny):
        return []

    rel_sha = ""
    if ref := _find_rel(repo, task, issue_url):
        rel_sha = _commit(repo, ref)

    lint_candidates: list[tuple[float, dict]] = []
    for p in (*sorted(tdir.glob("semantic-lint*.json")), *sorted(tdir.glob("loop-*/**/semantic-lint*.json"))):
        if p.name == "semantic-lint-cache.json":
            cache = read_json_dict(p, strict=False)
            for v in (cache.values() if isinstance(cache, dict) else ()):
                if isinstance(v, dict) and v.get("status"):
                    lint_candidates.append((p.stat().st_mtime, v))
        else:
            d = read_json_dict(p, strict=False)
            if isinstance(d, dict) and d.get("status"):
                lint_candidates.append((p.stat().st_mtime, d))
    if not lint_candidates:
        return []

    matched = [
        (mt, d) for mt, d in lint_candidates
        if not rel_sha or not d.get("head") or str(d.get("head")).lower().startswith(rel_sha[:7].lower())
        or rel_sha.lower().startswith(str(d.get("head")).lower()[:7])
    ] or lint_candidates
    matched.sort(key=lambda x: x[0])
    latest = matched[-1][1]
    if str(latest.get("status") or "").lower() != "skipped":
        return []

    # 检索正文、STATE 或独立测试/评审报告中是否已记录独立安全红线补核（密钥/远控/自动合 main）
    redline_pat = re.compile(r"(?:三条红线|红线补核|安全红线|semantic[- ]?lint.*补核|密钥.*远控.*main)", re.I)
    if redline_pat.search(body or "") or redline_pat.search(_read(tdir / "STATE.md")):
        return []
    for sub in (tdir / "testing", tdir / "reviews"):
        if not sub.is_dir():
            continue
        for md in sub.rglob("*.md"):
            if redline_pat.search(_read(md)):
                return []
    sha_hint = f"（{rel_sha[:8]}）" if rel_sha else ""
    return [
        f"免审路径语义安全预检（semantic-lint）为 skipped{sha_hint}，缺少独立角色补核三条安全红线（密钥/远程执行/自动合 main）的记录"
    ]


def delivery_review_approval_problems(body: str, *, repo="", task="", issue_url="", outer=None) -> list[str]:
    if not (repo and task):
        return []
    tdir, steps = state_path(repo, task).parent, read_progress_json(repo, task).get("steps") or ()
    cl, at = _strip_folded_and_fences(body) if outer is None else outer, not any(_isd(s) and s.get("child") for s in steps)
    if _is_debug_or_tiny_exempt(_read(tdir / "STATE.md"), cl, allow_tiny=at):
        return []
    if not (ref := _find_rel(repo, task, issue_url)) or not (tips := _release_tip_commits(repo, ref)):
        return []
    return _eval_approval(repo, tdir, tips, task=task, issue_url=issue_url, release_ref=ref,
                          prefix="终版 HEAD 已过审门禁拦截：", req_empty=True)


def _latest_notes(issue_url: str):
    wr, cmds = _wr(), ("/go", "/stop", "/help", "/ping", "/pause", "/resume", "/mode")
    wm = _try(lambda: wr.latest_note_watermark(wr.parse_issue(issue_url), extra_cmds=cmds, max_pages=1))
    aid = wm["latest_user_facing_agent_id"] if wm else None
    an = {"id": aid, "created_at": wm.get("latest_user_facing_agent_at") or ""} if aid else None
    return (wm["latest_user"], an) if wm else (None, None)


def _latest_subtask_delivery_ts(repo: str, task: str, issue_url: str) -> float:
    """读取拆单父单各子单本地 notes.jsonl 中最新的 delivery-done / step-done 时间戳（同仓与跨仓均支持）。"""
    plan = read_progress_json(repo, task)
    steps = plan.get("steps") or ()
    if not steps:
        return 0.0
    p_triple = parse_issue_triple(issue_url) or parse_issue_triple(_s(plan, "issue"))
    p_host, p_proj = (p_triple[0], p_triple[1]) if p_triple else ("", "")
    inb = read_json_dict(state_dir() / "gitlab-inbox.json", strict=False)
    origs = inb.get("origins") if isinstance(inb.get("origins"), dict) else {}
    origs_by_canon = {canon_issue_url(str(k)): v for k, v in origs.items() if isinstance(v, dict)}
    loc = read_json_dict(hwf_home() / "gitlab-inbox.local.json", strict=False)
    loc_projs = loc.get("projects") if isinstance(loc.get("projects"), dict) else {}
    loc_projs_low = {str(k).strip().strip("/").lower(): str(v) for k, v in loc_projs.items() if str(v).strip()}
    latest = 0.0
    for sp in steps:
        if not isinstance(sp, dict):
            continue
        cu = canon_issue_url(_s(sp, "child_url"))
        ch = sp.get("child")
        ciid = str(int(ch)) if (isinstance(ch, int) or (isinstance(ch, str) and ch.isdigit())) else ""
        cproj = _s(sp, "project").strip().strip("/") or p_proj
        if not cu and ciid and p_host and cproj:
            cu = canon_issue_url(f"https://{p_host}/{cproj}/-/issues/{ciid}")
        if not cu and not ciid:
            continue
        o = origs_by_canon.get(cu) if cu else None
        crepo = _s(o, "repo") if isinstance(o, dict) else ""
        if not crepo:
            if cproj and p_proj and cproj.lower() != p_proj.lower():
                crepo = loc_projs_low.get(cproj.lower(), "")
            else:
                crepo = repo
        if not crepo:
            continue
        tids = list(task_id_candidates(cu)) if cu else []
        if cproj and ciid:
            legacy = f"{cproj.replace('/', '-')}-{ciid}"
            legacy not in tids and tids.append(legacy)
        for tid in tids:
            nf = Path(crepo) / ".hwf/tmp" / tid / "notes.jsonl"
            if not nf.is_file():
                continue
            for row in read_jsonl(nf):
                if row.get("kind") in ("delivery-done", "step-done"):
                    if (ts := parse_iso_ts(_s(row, "at")) or 0.0) > latest:
                        latest = ts
            break
    return latest


def _duplicate_delivery_reason(sent, issue_url: str, dk: str, dm):
    hit = next((it for it in reversed(sent) if it.get("issue") == issue_url
                and it.get("kind") == "delivery-done" and _s(it, "delivery_key") == dk), None) if dk else None
    if hit is None:
        return None
    sha = _s(dm, "release_sha") or _s(dm, "head")
    ps = ([f"HEAD {sha[:12]}"] if sha else []) + ([", ".join(dm["mr_urls"])] if dm.get("mr_urls") else [])
    return f"没发：同一交付版本（{' / '.join(ps) or dk}）已发过 {hit.get('link', '')}"


def note(repo: str, task: str, issue_url: str, kind: str, body: str, wills, *, jev=None) -> tuple[int, str]:
    task = normalize_task_id(repo, task)
    _req(kind in KINDS, f"不支持的评论类型：{kind}")
    _req(kind != "todo" or bool(wills), "--kind todo 须传 --will（如 --will none）")
    sp, st = state_path(repo, task), _read(state_path(repo, task))
    top = read_top(st)
    nf, bh = sp.with_name("notes.jsonl"), hashlib.sha256(body.strip().encode("utf-8")).hexdigest()
    sent = read_jsonl(nf)
    if top.get("通知模式", "免打扰") == "免打扰":
        if kind == "stage":
            return EXIT_HELD, "免打扰拦截 stage（用 --kind record）"
        if kind == "answer":
            un, an = _latest_notes(issue_url)
            if an and (un is None or int(un.get("id") or 0) <= int(an.get("id") or 0)):
                # 拆单父单收到子单更新的 delivery-done / step-done 后，允许在父单补发一次汇总验收答复。
                parent_ts = max(
                    0.0,
                    parse_iso_ts(_s(an, "created_at")) or 0.0,
                    *(parse_iso_ts(_s(x, "at")) or 0.0 for x in sent
                      if x.get("issue") == issue_url and x.get("kind") in ("answer", "delivery-done", "todo", "risk")),
                )
                if _latest_subtask_delivery_ts(repo, task, issue_url) <= parent_ts:
                    return EXIT_HELD, f"免打扰没发：#note_{an.get('id')} 后没有新的用户留言或提问"
    if any(x.get("issue") == issue_url and x.get("kind") == kind and x.get("sha256") == bh for x in sent):
        return EXIT_HELD, "没发：相同正文已发过"
    chk, ext = set(), []
    for w in wills:
        v, msg = check(w)
        (m := _RX["mr"].search(w)) and chk.add(m[0])
        if v in ("no", "autoclose"):
            return EXIT_HELD, msg
        v == "unknown" and ext.append(f"\n\n> 提示：{msg}")
    out = _strip_folded_and_fences(body)
    dl = any(x.get("issue") == issue_url and x.get("kind") == "delivery-done" for x in sent)
    gates = (
        body_autoclose_problems(body, chk) if kind != "record" else [],
        legacy_upload_url_problems(body),
        acceptance_table_problems(body, kind=kind, repo=repo, task=task, already_delivered=dl, outer=out),
        note_content_guard_problems(body, kind=kind, jev=jev, outer=out),
        independence_problems(body, kind=kind, repo=repo, task=task, issue_url=issue_url, outer=out),
        delivery_review_approval_problems(body, repo=repo, task=task, issue_url=issue_url, outer=out)
        if kind == "delivery-done" else [],
        delivery_repo_gate_problems(body, repo=repo, task=task, issue_url=issue_url)
        if kind == "delivery-done" else [],
        delivery_semantic_lint_fallback_problems(body, repo=repo, task=task, issue_url=issue_url, outer=out)
        if kind == "delivery-done" else [])
    if bad := next((p for p in gates if p), None):
        return EXIT_HELD, "\n".join(bad)
    dk, dm = "", {}
    if kind == "delivery-done":
        rs = _git(repo, "rev-parse", rr) if (repo and task and (rr := _find_rel(repo, task, issue_url))) else ""
        ms = sorted({m[0] for m in _RX["mr"].finditer(body or "")})
        if rs or ms:
            dm = {"release_sha": rs, "mr_urls": ms}
            dk = hashlib.sha256(json.dumps(dm, sort_keys=True).encode()).hexdigest()[:16]
        if rsn := _duplicate_delivery_reason(sent, issue_url, dk, dm):
            return EXIT_HELD, rsn
    iss, pl = _wr().parse_issue(issue_url), f"body={body.rstrip() + ''.join(ext)}\n\n{format_kind_tag(kind)}"
    resp = _glab(iss.host, "POST", f"{_ep(iss)}/notes", pl)
    nid = resp.get("id") if _isd(resp) else ""
    lnk = f"{issue_url.split('#', 1)[0]}#note_{nid}" if nid else issue_url
    append_jsonl(nf, {"at": iso_utc(), "issue": issue_url, "kind": kind, "sha256": bh, "link": lnk,
                      **({"delivery_key": dk, "delivery_meta": dm} if dk else {})})
    kind in ("todo", "risk", "answer", "delivery-done") and state_set(repo, task, "最近用户通知", f"{kind} {lnk}")
    if kind in ("todo", "delivery-done"):
        in_d = "对话模式" not in top.get("当前阶段", "") and _m("_GP").is_delivery_state_text(st)
        _sync_labels(issue_url, "状态:等你处理" if kind == "todo" else "状态:待上线",
                     req_type=in_d or kind == "delivery-done", rm_memo=kind == "delivery-done")
    elif kind == "step-done" and _is_shared_subtask_url(issue_url):
        _sync_labels(issue_url, "状态:待上线", req_type=False, rm_memo=False)
    return EXIT_OK, lnk


def card_sections(text: str) -> dict[str, str]:
    secs, cur = {}, None
    for raw in (text or "").splitlines():
        if m := _RX["card"].match(s := raw.strip()):
            cur = m[1]
            secs.setdefault(cur, []).extend([r] if (r := m[2].strip().strip("*").strip()) else [])
        elif s.startswith("#") and cur:
            cur = None
        elif cur is not None:
            secs[cur].append(raw)
    return {k: "\n".join(v).strip() for k, v in secs.items()}


def card_check(text: str) -> list[str]:
    sc = card_sections(text)
    probs = ([] if sc.get("现状") and re.search(r"[\w./-]+\.[A-Za-z0-9]{1,8}:\d+", sc["现状"])
             else ["现状缺 文件:行号"]) + ([] if sc.get("历史与坑") else ["历史与坑"])
    if not (acc := sc.get("验收条件", "")):
        probs.append("验收条件")
    else:
        its = []
        for ln in acc.splitlines():
            if m := re.match(r"^\s*(\d+)[.、)]\s*(.+)$", ln):
                its.append([int(m[1]), m[2]])
            elif its:
                its[-1][1] += "\n" + ln
        probs += ["验收条件缺编号"] if not its else [
            f"第 {n} 条缺证据" for n, c in its if not re.search(r"证据[：:]", c)]
    not sc.get("验收前提") and probs.append("验收前提")
    if sc.get("子单拆解") and not re.search(
        r"一起上线|分开上线|共用.*release|独立.*release", sc.get("发布方式", "") or text
    ):
        probs.append("子单拆解缺发布方式")
    return probs


def _file_patch_preserved_in_develop(repo: str, base: str, rel: str, dev: str, fp: str) -> bool:
    d = _wr().git(repo, "diff", "--no-renames", base, rel, "--", fp)
    if d.returncode != 0 or not d.stdout.strip() or (b := _wr().git(repo, "show", f"{dev}:{fp}")).returncode != 0:
        return False
    with tempfile.TemporaryDirectory(prefix="hwf-patch-") as td:
        (tgt := Path(td) / fp).parent.mkdir(parents=True, exist_ok=True)
        tgt.write_text(b.stdout, "utf-8")
        return run_cmd(["git", "apply", "--reverse", "--check", "--whitespace=nowarn"],
                       cwd=td, input_text=d.stdout, timeout=10).returncode == 0


def release_check(repo: str, release_ref: str, base_ref: str, approved_commits, develop=None,
                  *, fetch=True, task=None, task_dir=None) -> dict:
    wr = _wr()
    fetch and wr.git(repo, "fetch", "origin")
    rr = release_ref if _git(repo, "rev-parse", "--verify", release_ref) else f"origin/{release_ref}"
    rs, bs = _commit(repo, rr), _commit(repo, base_ref)
    _req(rs and bs, f"无法解析 {release_ref} 或 {base_ref}")
    ap = [f for c in approved_commits if (f := _commit(repo, c)) or _req(False, f"无法解析提交：{c}")]
    in_r = _rev(repo, "rev-list", f"{bs}..{rs}")
    nm = _rev(repo, "rev-list", "--no-merges", f"{bs}..{rs}")
    ok_s = set(ap) | {a for x in ap for a in _rev(repo, "rev-list", "--no-merges", f"{bs}..{x}")}
    probs = [f"含非本需求提交：{', '.join(f)}"] if (f := [c[:12] for c in nm if c not in ok_s]) else []
    ds = _commit(repo, develop) if develop else ""
    if ds:
        probs += [
            f"未批准合并提交 {mc[:12]}" for x in ap
            for mc in _rev(repo, "rev-list", "--merges", f"{bs}..{x}")
            if len(ps := (_git(repo, "rev-list", "--parents", "-n", "1", mc) or "").split()[1:]) >= 2
            and wr.git(repo, "merge-base", "--is-ancestor", ps[1], ds).returncode == 0
            and wr.git(repo, "merge-base", "--is-ancestor", ps[1], bs).returncode != 0]
    chg, dd, do = _rev(repo, "diff", "--name-only", f"{bs}..{rs}"), [], []
    if develop and ds:
        for fp in chg:
            if wr.git(repo, "diff", "--quiet", rs, ds, "--", fp).returncode != 0:
                (do if _file_patch_preserved_in_develop(repo, bs, rs, ds, fp) else dd).append(fp)
        dd and probs.append(f"与 {develop} 有差异：{', '.join(dd)}")
    probs += release_review_approval_problems(
        repo, rr, ap, task=task, task_dir=Path(task_dir) if task_dir else None)
    probs += release_repo_gate_problems(
        repo, rr, [rs], task=task, task_dir=Path(task_dir) if task_dir else None,
        base_ref=bs, required_files=chg)
    same = len(ap) == 1 and _git(repo, "rev-parse", f"{ap[0]}^{{tree}}") == _git(repo, "rev-parse", f"{rs}^{{tree}}")
    return {
        "release_ref": rr, "release_sha": rs[:12], "base_ref": base_ref, "base_sha": bs[:12],
        "approved_commits": [c[:12] for c in ap], "commits_in_release": [c[:12] for c in in_r],
        "same_tree_as_single_commit": same, "changed_files": chg,
        "develop_ref": develop or "", "develop_sha": ds[:12] if ds else "",
        "develop_diff_files": dd, "develop_patch_matched_files": do, "problems": probs,
    }


def format_release_check(r) -> str:
    pm = r.get("develop_patch_matched_files") or []
    dst = ("matched" if not r["develop_diff_files"] else "diff: " + ", ".join(r["develop_diff_files"])) + (
        f" (patch-verified: {', '.join(pm)})" if pm else "")
    return "\n".join([
        f"release: {r['release_ref']} ({r['release_sha']})\nbase: {r['base_ref']} ({r['base_sha']})",
        f"approved_commits: {', '.join(r['approved_commits'])}",
        f"commits_in_release ({len(r['commits_in_release'])}): {'; '.join(r['commits_in_release']) or 'none'}",
        f"same_tree_as_single_commit: {'yes' if r['same_tree_as_single_commit'] else 'no'}",
        f"changed_files ({len(r['changed_files'])}): {', '.join(r['changed_files']) or 'none'}",
        *([f"develop: {r['develop_ref']} ({r['develop_sha']}) | {dst}"] if r["develop_ref"] else []),
        *(["status: held", *(f"- {p}" for p in r["problems"])] if r["problems"] else ["status: ok"]),
    ])


def _as_str_list(val, field: str) -> list[str]:
    if val is None:
        return []
    _req(isinstance(val, (str, list)), f"{field} 须为字符串或数组")
    return [s for x in (val.splitlines() if isinstance(val, str) else val) if (s := str(x).strip())]


def validate_split_plan(plan, *, parent_project: str = "") -> dict:
    al = {"shared": "shared", "一起上线": "shared", "共用": "shared",
          "independent": "independent", "分开上线": "independent", "独立": "independent"}
    ul = {"merged": "merged", "合并": "merged", "合入": "merged",
          "closed": "closed", "关闭": "closed", "关单": "closed"}
    _req(isinstance(plan, dict), "拆解计划须为 JSON 对象")
    mode = al.get(rm := _s(plan, "release_mode").strip(), "")
    _req(mode in ("shared", "independent"), f"release_mode 无效：{rm!r}")
    _req(ab := _s(plan, "approved_by").strip(), "缺 approved_by")
    _req(isinstance(rs := plan.get("steps"), list) and len(rs) >= 2, "steps 至少 2 步")
    mc = int(plan.get("max_concurrency") or DEFAULT_MAX_SUBTASKS)
    _req(1 <= mc <= 4, f"max_concurrency 须在 1..4：{mc}")
    pp_norm = str(parent_project or "").strip().strip("/")
    steps, seen_projs = [], set()
    for i, s in enumerate(rs, 1):
        ti = " ".join(_s(s, "title").split()) if isinstance(s, dict) else ""
        _req(isinstance(s, dict) and ti and len(ti) <= TITLE_LIMIT, f"第 {i} 步标题不合法")
        rd = s.get("blocked_by")
        s_proj = _s(s, "project").strip().strip("/")
        raw_cu = _s(s, "child_url").strip()
        raw_ch = s.get("child")
        cu_norm, ch_val = "", None
        if raw_ch is not None and raw_ch != "":
            _req(not isinstance(raw_ch, bool) and (isinstance(raw_ch, int) or str(raw_ch).strip().isdigit())
                 and int(raw_ch) > 0, f"第 {i} 步 child 编号不合法：{raw_ch!r}")
            ch_val = int(raw_ch)
        if raw_cu:
            cu_norm = canon_issue_url(raw_cu)
            m = ISSUE_URL_RE.fullmatch(cu_norm)
            _req(m is not None, f"第 {i} 步 child_url 格式不合法：{raw_cu!r}")
            u_proj, u_iid = m.group("project").strip("/"), int(m.group("iid"))
            _req(not s_proj or s_proj.lower() == u_proj.lower(),
                 f"第 {i} 步 project（{s_proj}）与 child_url 所属项目（{u_proj}）不一致")
            _req(ch_val is None or ch_val == u_iid,
                 f"第 {i} 步 child（{ch_val}）与 child_url 编号（{u_iid}）不一致")
            s_proj, ch_val = u_proj, u_iid
        raw_ul = _s(s, "unlock_on").strip().lower()
        unlock_on = ul.get(raw_ul, "") if raw_ul else "merged"
        _req(unlock_on in ("merged", "closed"), f"第 {i} 步 unlock_on 无效：{raw_ul!r}")
        try:
            wfp = normalize_wait_for_packages(s.get("wait_for_package"))
        except ValueError as exc:
            raise RecordError(f"第 {i} 步 {exc}") from exc
        if s_proj:
            seen_projs.add(s_proj.lower())
        item = {
            **s, "id": i, "title": ti,
            "blocked_by": [int(d) for d in rd] if isinstance(rd, list) else (rd or []),
            "acceptance": _as_str_list(s.get("acceptance"), "acceptance"),
            "writable_files": _as_str_list(s.get("writable_files"), "writable_files"),
            "deploy_develop": bool(s.get("deploy_develop", mode == "independent")),
        }
        if s_proj:
            item["project"] = s_proj
        if ch_val is not None:
            item["child"] = ch_val
        if cu_norm:
            item["child_url"] = cu_norm
        if smb := _s(s, "main_branch").strip():
            item["main_branch"] = smb
        if raw_ul:
            item["unlock_on"] = unlock_on
        if wfp:
            item["wait_for_package"] = wfp
        else:
            item.pop("wait_for_package", None)
        steps.append(item)
    if mode == "shared":
        if pp_norm and any(p != pp_norm.lower() for p in seen_projs):
            raise RecordError("跨仓步骤仅支持分开上线（independent）模式，不同仓库无法共用同一 release 分支")
        if not pp_norm and len(seen_projs) > 1:
            raise RecordError("跨仓步骤仅支持分开上线（independent）模式，不同仓库无法共用同一 release 分支")
    _req(not (errs := validate_step_dag(steps)), "；".join(errs))
    return {**plan, "release_mode": mode, "approved_by": ab, "max_concurrency": mc,
            "main_branch": _s(plan, "main_branch", "main").strip() or "main", "steps": steps}


def _mutate_split_reg(issue_url: str, entry=None) -> bool:
    reg, cu = _sdir() / "split-plans.json", issue_url.split("#", 1)[0].rstrip("/")
    if entry is None and not reg.is_file():
        return False
    with locked_json(reg, lock_path=reg.with_suffix(".lock")) as d:
        return (d.pop(cu, None) is not None) if entry is None else (d.__setitem__(cu, entry) or True)


unregister_split_plan = lambda issue_url: _mutate_split_reg(issue_url, None)


def render_steps(host: str, release: str, steps, *, release_mode="shared",
                 main_branch="main", default_project="") -> list[str]:
    ok_st = ("待核实", "未开始", "进行中", "修复中", "待验证", "待汇总",
             "待上线", "等你处理", "受阻", "已完成", "已合入 release", "已合入 main")
    lns, ind = [], release_mode == "independent"
    dp_low = str(default_project or "").strip().strip("/").lower()
    in_r = lambda c, tgt: bool(_try(lambda: isinstance(mb := _glab(
        host, "GET", f"projects/{_q(c['project'])}/repository/merge_base?refs[]={c['sha']}&refs[]={_q(tgt)}"
    ), dict) and _s(mb, "id").startswith(c["sha"]), False))
    for i, sp in enumerate(steps, 1):
        ti = " ".join(_s(sp, "title").split())
        _req(ti and len(ti) <= TITLE_LIMIT, f"第 {i} 步标题不合法")
        s_proj = _s(sp, "project").strip().strip("/") or default_project
        s_mb = _s(sp, "main_branch").strip() or main_branch
        xrepo = bool(s_proj and dp_low and s_proj.lower() != dp_low)
        tgt, suf = (s_mb, f"（已合入 {s_mb}）") if (ind or xrepo) else (release, f"（已在 {release}）")
        cs = [c for c in normalize_step_commits(sp.get("commits"), default_project=s_proj)
              if c.get("project") and c.get("sha")]
        done = bool(sp.get("merged_to_main" if (ind or xrepo) else "merged_to_release")) or (
            bool(cs) and all(in_r(c, tgt) for c in cs))
        if done:
            ln = f"- [x] {i}. {ti}{suf}"
        else:
            st = _s(sp, "status") or ("已完成" if sp.get("state") == "done" else "待核实")
            rm = sp.get("remaining", "")
            _req(st in ok_st, f"第 {i} 步状态不支持：{st}")
            _req(isinstance(rm, str) and len(rm) <= 80 and len(rm.splitlines()) <= 1
                 and (st != "受阻" or rm.strip()), f"第 {i} 步剩余事项不合法")
            ln = f"- [ ] {i}. **{st}**｜{ti}" + (f"。{rm.strip()}" if rm.strip() else "")
        hints = []
        if sp.get("blocked_by") and not done:
            hints.append(f"依赖步骤 {'、'.join(str(int(n)) for n in sp['blocked_by'])}")
        if (wfp := _try(lambda p=sp.get("wait_for_package"): normalize_wait_for_packages(p), [])) and not done:
            pk = "、".join(f"{x['name']}@{x['version']}" if x.get("version") else x["name"] for x in wfp)
            hints.append(f"待发包 {pk}")
        if xrepo and not sp.get("child") and not sp.get("child_url"):
            hints.append(f"目标仓：{s_proj}")
        dp = f"（{'；'.join(hints)}）" if hints else ""
        if xrepo and (cu := canon_issue_url(sp.get("child_url"))):
            ch_ref = f" → {cu}（跨仓子 issue）"
        elif xrepo and sp.get("child"):
            ch_ref = f" → {s_proj}#{int(sp['child'])}（跨仓子 issue）"
        elif sp.get("child"):
            ch_ref = f" → #{int(sp['child'])}（子 issue）"
        else:
            ch_ref = ""
        lns.append(ln + ch_ref + dp)
    return lns


def progress(repo: str, task: str, issue_url=None, steps=None) -> str:
    task = normalize_task_id(repo, task)
    (pf := progress_path(repo, task)).parent.mkdir(parents=True, exist_ok=True)
    with file_lock(pf.with_name("progress.lock")):
        ex = read_json_dict(pf)
        rec = {**ex, **({"issue": issue_url} if issue_url else {})}
        _req(rec.get("issue"), "第一次 progress 须传 --issue")
        if steps is not None:
            _req(isinstance(rs := steps.get("steps") if _isd(steps) else None, list), "缺 steps 数组")
            rec["steps"] = [dict(s) for s in rs]
        rec.setdefault("steps", [])
    iss = _wr().parse_issue(str(rec["issue"]))
    rd = render_steps(
        iss.host, f"release-{iss.iid}", rec["steps"], release_mode=_s(rec, "release_mode", "shared"),
        main_branch=_s(rec, "main_branch", "main"), default_project=iss.project)
    top, ep = read_top(_read(state_path(repo, task))), _ep(iss)
    now_s, todo_s = top.get("当前阶段", "未登记"), top.get("待用户事项", "无")
    if (
        rec.get("approved_by")
        and _s(rec, "release_mode").lower() in ("shared", "independent")
        and len(rec["steps"]) >= 2
        and is_no_user_todo(todo_s)
        and not _m("_GP")._NON_STAGE_RE.search(now_s)
    ):
        if sw := format_split_steps_wait_summary(rec["steps"], default_project=iss.project):
            now_s = f"交付中：{sw}"
    old = _s(_glab(iss.host, "GET", ep) or {}, "description")
    ha = AREA_OPEN in old and AREA_CLOSE in old
    area = old[old.index(AREA_OPEN) : old.index(AREA_CLOSE)] if ha else ""
    chk = area[area.index("## 上线清单") :].strip().split("\n---", 1)[0].strip() if "## 上线清单" in area else ""
    blk = "\n".join([
        AREA_OPEN, "## 进度", f"- **现在**：{now_s}",
        f"- **等你处理**：{todo_s}", "", *rd, *(["", chk] if chk else []), "", "---", AREA_CLOSE])
    pre, tail = (old[: old.index(AREA_OPEN)], old[old.index(AREA_CLOSE) + len(AREA_CLOSE) :]) if ha else ("", "")
    new = ((pre.rstrip() + ("\n\n" if pre.strip() else "") + blk + tail) if ha
           else (blk + ("\n\n" + old.strip() if old.strip() else ""))).strip()
    new != old and _glab(iss.host, "PUT", ep, f"description={new}")
    if steps is not None or (issue_url and not ex.get("issue")):
        with locked_json(pf, lock_path=pf.with_name("progress.lock")) as fn:
            fn.update(issue=rec["issue"], rev=int(fn.get("rev") or 0) + 1)
            if steps is not None:
                dk = fn.get("steps") or []
                mg = merge_progress_steps(dk, rec["steps"], default_project=iss.project)
                bk = {k: s for s in dk if (k := step_child_key(s, iss.project))}
                ks = ("merged_to_release", "merged_to_main", "child_url", "step_id", "project", "main_branch", "unlock_on", "wait_for_package")
                for i, c in enumerate(mg):
                    ck = step_child_key(c, iss.project)
                    pv = (bk.get(ck) if ck
                          else (dk[i] if i < len(dk) and dk[i].get("title") == c.get("title") else None))
                    pv and c.update((f, pv[f]) for f in ks if pv.get(f) and not c.get(f))
                fn["steps"] = mg
            else:
                fn.setdefault("steps", rec["steps"])
    return str(rec["issue"])


def split_plan(repo: str, task: str, issue_url: str, plan, *, sync_issue=True, allow_reset_completed=False) -> dict:
    task, cu = normalize_task_id(repo, task), issue_url.split("#", 1)[0].rstrip("/")
    ps = _wr().parse_issue(cu)
    val = validate_split_plan(plan, parent_project=ps.project)
    (pf := progress_path(repo, task)).parent.mkdir(parents=True, exist_ok=True)
    with file_lock(pf.with_name("progress.lock")):
        old = read_json_dict(pf)
        os_ = [s for s in (old.get("steps") or ()) if _isd(s)]
        bk = {k: s for s in os_ if (k := step_child_key(s, ps.project))}
        ch_cnt: dict[int, int] = {}
        for s in os_:
            if s.get("child") and not isinstance(s.get("child"), bool):
                ci = int(s["child"])
                ch_cnt[ci] = ch_cnt.get(ci, 0) + 1
        bu = {int(s["child"]): s for s in os_ if s.get("child") and not isinstance(s.get("child"), bool) and ch_cnt.get(int(s["child"])) == 1}
        bt = {t: s for s in os_ if (t := _s(s, "title").strip())}
        od = bool(os_) and all(s.get("state") == "done" for s in os_)
        nb = bool(old.get("approved_by")) and old.get("approved_by") != val["approved_by"] and od
        mg, ia = [], bool(os_) and len(val["steps"]) == len(os_)
        mk = ("child", "child_url", "state", "status", "merged_to_release", "merged_to_main", "commits", "mr_iid")
        for st in val["steps"]:
            c = dict(st)
            ck = step_child_key(c, ps.project)
            bare_ok = bool(c.get("child") and not c.get("project") and not c.get("child_url"))
            pc = (bk.get(ck) if ck else None) or (bu.get(int(c["child"])) if bare_ok else None)
            pv = pc or bt.get(c["title"])
            if pv and not pc and nb and pv.get("state") == "done":
                ht = f"原 #{pv['child']}" if pv.get("child") else "原已完成步骤"
                _req(allow_reset_completed, f"已阻止写盘：新批次重名（{ht}），请加前缀或 --allow-reset-completed")
                c["state"], c["status"], ia = "pending", "未开始", False
            elif pv:
                c.update((k, pv[k]) for k in mk if k in pv and not (k in ("child", "child_url") and c.get(k)))
            else:
                ia = False
            sv = c.setdefault("state", "pending")
            if sv == "running" or (sv == "done" and c.get("status") in ("", None, "未开始", "进行中", "pending", "running")):
                c["status"] = "已完成" if sv == "done" else "进行中"
            c.setdefault("status", "未开始")
            mg.append(c)
        pn = old.get("parent_notified_at") if (old.get("approved_by") == val["approved_by"] and od and ia) else None
        rec = {
            "issue": cu, "release_mode": val["release_mode"], "approved_by": val["approved_by"],
            "max_concurrency": val["max_concurrency"], "main_branch": val["main_branch"], "steps": mg,
            "rev": int(old.get("rev") or 0) + 1, **({"parent_notified_at": pn} if pn else {}),
        }
        atomic_write_json(pf, rec)
    _mutate_split_reg(cu, {
        "repo": os.path.realpath(repo), "task": task, "progress_file": str(pf),
        "host": ps.host, "project": ps.project, "iid": ps.iid, "release_mode": rec["release_mode"],
        "max_concurrency": rec["max_concurrency"], "approved_by": rec["approved_by"], "updated_at": iso_utc(),
    })
    has_unfinished = any(s.get("state") != "done" for s in mg)
    is_new_approval = not old.get("approved_by") or old.get("approved_by") != val["approved_by"]
    if has_unfinished and is_new_approval and (sp := state_path(repo, task)).is_file():
        if not is_no_user_todo(read_top(_read(sp)).get("待用户事项", "")):
            _write_state_top_field(repo, task, "待用户事项", "无")
    if sync_issue:
        progress(repo, task, cu)
        if has_unfinished and is_new_approval:
            _sync_labels(cu, "状态:开发中", req_type=True, rm_memo=True)
    return rec


def _brief_html(o) -> Path:
    _req(o.state or (o.repo and o.task), "brief-html 须传 --state 或 --repo+--task")
    tn = (o.task or Path(o.state).parent.name) if o.state else normalize_task_id(o.repo, o.task)
    _req((sp := Path(o.state) if o.state else state_path(o.repo, tn)).is_file(), f"STATE.md 不存在：{sp}")
    txt = sp.read_text("utf-8")
    top = read_top(txt)
    stg, nxt, wt, ntc = (top.get(k, d) for k, d in (
        ("当前阶段", "未登记"), ("下一动作", "无"), ("待用户事项", "无"), ("最近用户通知", "无")))
    pk = lambda pat: [ln.strip().lstrip("-* ").strip() for ln in txt.splitlines() if re.search(pat, ln)][:8]
    ds, ps = pk(r"理由|刻意不做|决定|方案"), pk(r"回滚|踩坑|收获|风险|坑")
    rvs = sorted(p.name for p in (sp.parent / "reviews").glob("*.md")) if (sp.parent / "reviews").is_dir() else []
    svg = (
        '<svg viewBox="0 0 480 44"><defs><marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5"'
        ' markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1L9,5L0,9z" fill="var(--mu)"/></marker></defs>'
        + "".join(
            f'<rect x="{4+i*120}" y="6" width="96" height="32" rx="6" fill="var(--sf)" stroke="var(--pr)"/>'
            f'<text x="{52+i*120}" y="26" text-anchor="middle" font-size="12" fill="var(--tx)">{lb}</text>'
            + (f'<line x1="{102+i*120}" y1="22" x2="{122+i*120}" y2="22" stroke="var(--mu)"'
               ' marker-end="url(#arrow)"/>' if i < 3 else "")
            for i, lb in enumerate(("1.需求", "2.开发", "3.验收", "4.收尾"))) + "</svg>")
    ul = lambda xs: "<ul>" + "".join(f"<li>{_esc(x)}</li>" for x in (xs or ["暂无"])) + "</ul>"
    sec = lambda t, c: f'<section class="card"><h2>{t}</h2>{c}</section>'
    body = "".join((
        sec("1. 进度", svg), sec("2. 决定", ul(ds)),
        sec("3. 风险与评审", ul(ps) + f'<p>{" ".join(_tag(n, "info") for n in rvs) or _tag("无")}</p>'),
        sec("4. 核心四问自检", _tbl(["问题", "结论"], [
            ["现状", stg], ["下一步", nxt], ["待拍板", wt], ["不做与回滚", "；".join(ds[:2] + ps[:2]) or "见详情"]]))))
    dk = (f'<span>通知：{_esc(ntc)}</span>'
          '<button class="btn primary" onclick="hwfUI.copyText(reply.value,\'已复制\')">一键复制回复指令</button>'
          f'<textarea id="reply" style="display:none">确认（{_esc(stg)}），继续。</textarea>')
    out = Path(o.out) if o.out else sp.with_name("brief.html")
    atomic_write_text(out, render_page(f"{tn} · 30 秒恢复现场", body, subtitle=stg, dock_html=dk))
    o.open and sys.platform == "darwin" and subprocess.run(["open", str(out)], check=False)
    return out


def _cli_state_set(o) -> tuple[int, str]:
    cl = " ".join(str(o.value or "").split())
    if o.field == "待用户事项" and _is_internal_wait_todo(cl):
        return EXIT_HELD, (
            "不能将「等待收件箱/子单自动推进」写入「待用户事项」（否则会自动切为「状态:等你处理」）。"
            "当前无需用户阻塞处理请设为「无」（可写「无（可选补充说明）」），把等待子单进度写入「下一动作」；"
            "若确有阻塞项须用户介入，请直接以用户需执行的动作开头（如「请确认…」）。"
        )
    ent = (o.field == "待用户事项" and not is_no_user_todo(cl)) or (
        o.field == "当前阶段" and bool(re.search(r"等你处理|等用户|待用户|待上线|待合并|待确认|待拍板|waiting", cl, re.I)))
    if ent and (url := _find_url(o.repo, o.task, _read(state_path(o.repo, o.task)))):
        un, an = _latest_notes(url)
        if un and (an is None or int(un.get("id") or 0) > int(an.get("id") or 0)):
            return EXIT_HELD, f"不能切入等待态：#note_{un.get('id')} 尚未得到实质回复"
    state_set(o.repo, o.task, o.field, o.value)
    return EXIT_OK, f"STATE 顶部「{o.field}」已更新"


def main(argv=None) -> int:
    specs = (
        "index-add 1 --input! --status=in-progress --queued? --scheduler",
        "index-set 1 --status! --scheduler",
        "state-set 1 --field! --value!",
        "state-compact 1 --max-lines=220 --keep-sections=6 --keep-bullets=25",
        "note 1 --issue! --kind! --body-file! --evidence-json --will*",
        "render-table 0 --evidence-json! --out",
        "preflight 0 --will*!",
        "card-check 0 --file!",
        "release-check 0 --repo! --release! --base=origin/main --develop --commit*! --task --task-dir --no-fetch?",
        "progress 1 --issue --steps-file",
        "split-plan 1 --issue! --plan-file! --no-sync? --allow-reset-completed?",
        "brief-html 0 --repo --task --state --out --open?",
    )
    ch = {"--field": TOP_FIELDS, "--kind": sorted(KINDS)}
    hlp = {"--scheduler": "可选；默认从 HC_TERMINAL_ID 自动识别，显式指定须传 delivery-scheduler-* 名称（传终端号会自动反查）"}
    p, cm = argparse.ArgumentParser(description="交付调度者记录工具"), argparse.ArgumentParser(add_help=False)
    [cm.add_argument(f, required=True) for f in ("--repo", "--task")]
    sub = p.add_subparsers(dest="command", required=True)
    for line in specs:
        nm, uc, *args = line.split()
        sp = sub.add_parser(nm, parents=[cm] if uc == "1" else [])
        for it in args:
            fl, d = (it.split("=", 1)[0], it.split("=", 1)[1]) if "=" in it else (it, None)
            nm_f = fl.rstrip("!?*")
            sp.add_argument(nm_f, **{
                **({"choices": ch[nm_f]} if nm_f in ch else {}),
                **({"help": hlp[nm_f]} if nm_f in hlp else {}),
                **({"type": int, "default": int(d)} if d and d.isdigit() else ({"default": d} if d else {})),
                **({"required": True} if fl.endswith("!") else {}),
                **({"action": "store_true"} if fl.endswith("?") else {}),
                **({"action": "append", "default": []} if "*" in fl else {})})
    o, rj = p.parse_args(argv), lambda f: json.loads(Path(f).read_text("utf-8"))
    r, t = getattr(o, "repo", ""), getattr(o, "task", "")
    lb = {"ok": "能做", "no": "做不了", "autoclose": "禁止", "unknown": "无法确认"}
    dsp = {
        "index-add": lambda: (EXIT_OK, index_add(r, t, o.input, o.status, o.queued, o.scheduler)),
        "index-set": lambda: (index_set(r, t, o.status, o.scheduler) or EXIT_OK, f"INDEX 已改：{o.status}"),
        "state-set": lambda: _cli_state_set(o),
        "state-compact": lambda: (
            EXIT_OK, f"已归档：{res['before_lines']}->{res['after_lines']}（{res['history_path']}）"
            if (res := state_compact(r, t, o.max_lines, o.keep_sections, o.keep_bullets))["compacted"]
            else f"无需归档（{res['before_lines']} 行）"),
        "note": lambda: note(
            r, t, o.issue, o.kind,
            (_inject_evidence_table(Path(o.body_file).read_text("utf-8"), rj(o.evidence_json))
             if getattr(o, "evidence_json", None) else Path(o.body_file).read_text("utf-8")),
            o.will,
            jev=_try(lambda: _m("_JC").default_client()),
        ),
        "render-table": lambda: (
            (atomic_write_text(Path(o.out), tbl), (EXIT_OK, str(Path(o.out))))[1]
            if o.out else (EXIT_OK, tbl.rstrip("\n"))
        ) if (tbl := render_acceptance_table(rj(o.evidence_json))) else (EXIT_ERROR, ""),
        "progress": lambda: (EXIT_OK, f"已更新：{progress(r, t, o.issue, rj(o.steps_file) if o.steps_file else None)}"),
        "split-plan": lambda: (
            EXIT_OK, f"拆解计划已落盘（{'分开上线' if sv['release_mode'] == 'independent' else '一起上线'}）：{sv['issue']}"
        ) if (sv := split_plan(r, t, o.issue, rj(o.plan_file), sync_issue=not o.no_sync,
                               allow_reset_completed=bool(o.allow_reset_completed))) else (EXIT_ERROR, ""),
        "card-check": lambda: (
            (EXIT_HELD, "\n".join(f"缺：{pr}" for pr in prb))
            if (prb := card_check(tx := Path(o.file).read_text("utf-8")))
            else (EXIT_OK, f"理解卡齐全：\n{(sc := card_sections(tx))['验收条件']}\n验收前提：\n{sc['验收前提']}")),
        "release-check": lambda: (
            EXIT_HELD if (rp := release_check(r, o.release, o.base, o.commit, develop=o.develop,
                          fetch=not o.no_fetch, task=t, task_dir=o.task_dir))["problems"] else EXIT_OK,
            format_release_check(rp)),
        "brief-html": lambda: (EXIT_OK, str(_brief_html(o))),
        "preflight": lambda: (lambda rs: (
            EXIT_HELD if any(v != "ok" for v, _ in rs) else EXIT_OK,
            "\n".join(f"{lb[v]}：{s}" for v, s in rs)))([check(w) for w in o.will]),
    }
    try:
        if t and r:
            o.task = t = normalize_task_id(r, t)
        code, text = dsp[o.command]()
        print(text)
        return code
    except (RecordError, _wr().WrapupError, OSError, ValueError, KeyError) as exc:
        print(f"task-record failed: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
