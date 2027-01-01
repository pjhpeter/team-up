#!/usr/bin/env python3
"""dev ↔ code-review 受控自动闭环：自动开发、semantic-lint 预检与独立评审，异常升级调度者。"""

import argparse, inspect, json, os, re, signal, subprocess, sys, time
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass, field, make_dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import active_locks as AL, herdr_runtime as HR
from hwf_core.evidence import has_valid_red_green_for_head
from hwf_core.io import (
    atomic_write_json, atomic_write_text, locked_json, read_json_dict, read_jsonl, sha256_bytes, state_dir,
)
from hwf_core.state_docs import ROLE_LEDGER_INDEX, resolve_task_id, strip_fences

HC = os.environ.get("HC_BIN") or os.environ.get("HERDR_BIN") or os.environ.get("HERDR_DISCOVERY_BIN") or "hc"
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_ESCALATE, EXIT_NEED_USER = 0, 1, 2, 3, 5
DEV_ROLES, DEFAULT_REVIEW_ROLE = ("dev", "dev-fe", "dev-be"), "code-review"
HARD_BASE_REVIEW_BUDGET, ARCH_RULING_MAX_ROUNDS, DEFAULT_MAX_WAIT_CHUNKS = 4, 2, 6
UNCLEAR_VERDICT_NUDGE = "请单行输出 `常规评审通过` 或 `常规评审需修改`，附「是否需要升级架构师：是/否 + 理由」。"
_USER_URL_RE = re.compile(r"^https?://[^/\s]+/\S+/(?:issues|work_items|merge_requests)/\d+/?#note_\d+$", re.I)
_BOGUS_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})
_TASK_IID_RE = re.compile(r"-(\d+)$")
_SETTLE_RE = re.compile(
    r"^status:\s*(\S+)\s*->\s*(\S+)\s*\|\s*screen stable:\s*(yes|no)\s*\|\s*finished:\s*(yes|no)\s*$"
)
_P = r"^\s*(?:[#>*`\-]\s*|\*\*\s*)*"
_VERDICT_RE = re.compile(
    _P + r"(常规评审通过|评审通过|通过|常规评审需修改|评审需修改|需修改|待澄清)\s*(?:\*\*|`)*\s*[。！!]?\s*$"
)
_FIELD_ESC_RE = re.compile(
    r"(?:是否需要升级架构师|是否碰到关键决定)[^：:\n]{0,40}[：:]\s*(?:\*\*\s*)?是(?:\s*\*\*)?(?:[\s，,。；;（(+—\-]|$)"
)
_STAND_ARCH_RE = re.compile(_P + r"需要?升级架构师(?:\s*\*\*)?(?:\s*[：:—\-].*)?$")
_DEV_ESC_RE = re.compile(_P + r"需要?升级(?:调度者|架构师)(?:\s*\*\*)?(?:\s*[：:—\-](.*))?$")
_NEG_ESC_RE = re.compile(r"(?:无需|不需要|不用|不需|未触发|不需要再)升级(?:调度者|架构师)")
_DOTSLASH_RE, _NON_TAG_RE = re.compile(r"^(?:\./)+"), re.compile(r"[^A-Za-z0-9_.-]+")

_rt = lambda p: p.read_text(encoding="utf-8")
active_loops_dir = lambda: state_dir() / "active-loops"
_strip_f = lambda t: strip_fences(t) if t and ("```" in t or "~~~" in t) else (t or "")
_tag = lambda raw: _NON_TAG_RE.sub("_", (raw or "").strip()).strip("_.-") or "dev"
_real = lambda w: os.path.realpath(os.path.expanduser(w))
_bpath = lambda repo, task: Path(repo) / ".hwf/tmp" / task / "review-budget.json"
_wp = lambda p, s: (atomic_write_text(p, s.rstrip() + "\n"), p)[1]
_out_of = lambda c: "need_user" if c == EXIT_NEED_USER else ("error" if c == EXIT_ERROR else "escalate")
_dc = lambda nm, req, opt, ns=None: make_dataclass(
    nm, [(k, object) for k in req.split()]
    + [(k, object, field(default_factory=v) if callable(v) else v) for k, v in opt.items()], namespace=ns,
)

LoopConfig = _dc("LoopConfig", "repo task worktree base", {
    "dev_role": "dev", "review_role": DEFAULT_REVIEW_ROLE, "dispatch_file": None, "acceptance_file": None,
    "dev_member": None, "skip_initial_dev": False, "max_lint_retries": 2, "max_review_rounds": HARD_BASE_REVIEW_BUDGET,
    "max_wait_chunks": DEFAULT_MAX_WAIT_CHUNKS, "stage_tag": None, "require_test_evidence": False,
    "release_mode": "auto", "arch_ruling_file": None, "user_ruling_url": None,
})
LoopResult = _dc("LoopResult", "exit_code outcome reason next_action run_dir base", {
    "final_sha": "", "dev_member": "", "review_member": "", "changed_files": list, "lint_attempts": 0,
    "lint_status": "", "review_rounds": 0, "artifacts": dict, "peer_chat_count": 0, "peer_chat_escalated": 0,
    "peer_chat_file": None, "worktree": "", "stage_tag": "", "arch_ruling_file": None, "user_ruling_url": None,
    "cumulative_review_rounds": 0, "consecutive_rejects": 0, "finished_at": 0.0,
    "gate_attempts": 0, "gate_status": "",
}, {"to_dict": asdict})


def parse_review_result(text):
    verdict, vline, reasons = "unclear", "", []
    for raw in _strip_f(text).splitlines():
        if not (ln := raw.strip()):
            continue
        if ("通过" in ln or "需修改" in ln or "待澄清" in ln) and (m := _VERDICT_RE.match(ln)):
            tok, vline = m.group(1), ln
            verdict = "pass" if "通过" in tok else ("needs_fix" if "需修改" in tok else "clarify")
            if verdict == "clarify":
                reasons.append("评审结论为「待澄清」")
        if ((("升级架构师" in ln or "关键决定" in ln) and _FIELD_ESC_RE.search(ln))
                or ("升级架构师" in ln and not _NEG_ESC_RE.search(ln) and _STAND_ARCH_RE.match(ln))):
            reasons.append(ln)
    dedup = list(dict.fromkeys(reasons))
    return {"verdict": verdict, "verdict_line": vline,
            "escalate": bool(dedup) or verdict == "clarify", "escalation_reasons": dedup}


def parse_dev_escalation(text):
    for raw in _strip_f(text).splitlines():
        if (ln := raw.strip()) and "升级" in ln and not _NEG_ESC_RE.search(ln) and (m := _DEV_ESC_RE.match(ln)):
            return True, (m.group(1) or "").strip() or ln
    return False, ""


def parse_settle_stdout(stdout):
    res = {"first_status": "unknown", "second_status": "unknown",
           "stable": False, "finished": False, "format": "unknown", "saved": ""}
    for ln in (stdout or "").splitlines():
        if m := _SETTLE_RE.match(ln.strip()):
            res.update(first_status=m.group(1), second_status=m.group(2),
                       stable=m.group(3) == "yes", finished=m.group(4) == "yes")
        elif ln.startswith(("saved: ", "format: ")):
            k, sep = ("saved", " (") if ln.startswith("saved: ") else ("format", "（")
            res[k] = ln.split(": ", 1)[1].split(sep, 1)[0].strip()
    return res


def filter_dirty_status_lines(porcelain):
    out = []
    for raw in (porcelain or "").splitlines():
        if raw.strip():
            pp = (raw[3:].strip() if len(raw) > 3 else raw.strip()).split(" -> ", 1)[-1].strip()
            if (nm := _DOTSLASH_RE.sub("", pp.strip('"'))) != ".hwf" and not nm.startswith(".hwf/"):
                out.append(raw)
    return out


def derive_stage_tag(worktree, dev_role="dev", task=""):
    role, wt = _tag(dev_role or "dev"), (Path(worktree).expanduser().resolve() if worktree else Path("."))
    par = wt.parent.name if wt.parent != wt else ""
    if (wt.parent.parent.name if wt.parent.parent != wt.parent else "") == "worktrees" and par:
        cand = wt.name[len(task) + 1 :].strip("-_") if (task and wt.name.startswith(f"{task}-")) else ""
        return _tag(f"{_tag(par)}-{_tag(cand) if cand and cand not in ('dev', role) else role}")
    slug = _tag(wt.name)
    return slug if (slug == role or slug.endswith((f"-{role}", f"_{role}"))) else _tag(f"{slug}-{role}")


def _budget_entry(data, wt_key):
    wts = data["worktrees"] = data["worktrees"] if isinstance(data.get("worktrees"), dict) else {}
    raw = wts.get(wt_key) if isinstance(wts.get(wt_key), dict) else {}
    e = wts[wt_key] = {
        "base_budget": HARD_BASE_REVIEW_BUDGET, "used_rounds": 0, "pending_arch_escalation": False,
        "pending_arch_reason": "", "pending_arch_report": "", "arch_ruling_unlocks": [], "history": [], **raw,
    }
    if not isinstance(e.get("consecutive_rejects"), int):
        cnt = 0
        for it in reversed(e["history"]):
            if isinstance(it, dict) and it.get("verdict") != "unclear":
                if it.get("verdict") != "needs_fix":
                    break
                cnt += 1
                if it.get("arch_ruling_file") or it.get("user_ruling_url"):
                    break
        e["consecutive_rejects"] = cnt
    return e


def _role_ledger_has_arch_for_task(task, repo=""):
    if not (lp := state_dir() / "role-ledger.jsonl").is_file():
        return None
    iid = m.group(1) if (m := _TASK_IID_RE.search((task or "").strip())) else ""
    rows = ROLE_LEDGER_INDEX.query_task(lp, repo=repo, task=task, iid=iid)
    if not rows and iid and not repo:
        rows = [r for r in ROLE_LEDGER_INDEX.query_task(lp, iid=iid)
                if str(r.get("issue") or "").strip() == f"#{iid}" or (task and task in str(r.get("task") or ""))]
    return any(str(r.get("profile") or "").strip() in ("arch", "arch-lite") for r in rows) if rows else None


def evaluate_review_budget(repo, task, worktree, requested_max_rounds, arch_ruling_file=None, user_ruling_url=None):
    e = _budget_entry(read_json_dict(_bpath(repo, task), default={"task": task, "worktrees": {}}), _real(worktree))
    used, cons = int(e.get("used_rounds") or 0), max(0, int(e.get("consecutive_rejects") or 0))
    base_b = int(e.get("base_budget") or HARD_BASE_REVIEW_BUDGET)
    consumed = [u for u in (e.get("arch_ruling_unlocks") or []) if isinstance(u, dict) and u.get("consumed")]
    deny = lambda c, o, r, a: {"allowed": False, "exit_code": c, "outcome": o, "reason": r,
                               "next_action": a, "used_rounds": used, "consecutive_rejects": cons}
    allow = lambda eff, k, ap=None, sha="", uurl="": {
        "allowed": True, "effective_max_rounds": eff, "used_rounds": used, "consecutive_rejects": k,
        "base_budget": base_b, "is_arch_ruling_run": ap is not None,
        "arch_ruling_path": ap, "arch_ruling_sha256": sha, "user_ruling_url": uurl,
    }
    if arch_ruling_file and user_ruling_url:
        return deny(EXIT_USAGE, "error", "conflicting_ruling_options", "--arch-ruling 与 --user-ruling 互斥")
    if arch_ruling_file:
        rp, body, err = Path(arch_ruling_file).expanduser().resolve(), "", ""
        try:
            body = _rt(rp)
        except OSError as exc:
            err = f"无法读：{exc}"
        if not err and len(re.sub(r"\s+", "", body)) < 20:
            err = f"内容过短：{rp}"
        elif not err and task and _role_ledger_has_arch_for_task(task, repo=repo) is False:
            err = "role-ledger.jsonl 无 arch"
        if err:
            return deny(EXIT_ERROR, "error", "invalid_arch_ruling_file", err)
        sha = sha256_bytes(body.encode())
        if any(str(u.get("sha256") or "") == sha for u in consumed):
            return deny(EXIT_ESCALATE, "escalate", "arch_ruling_already_consumed", f"已消费：{rp}")
        return allow(max(1, min(int(requested_max_rounds), ARCH_RULING_MAX_ROUNDS)), 0, rp, sha)
    if user_ruling_url:
        raw_u = user_ruling_url.strip()
        ps = urlsplit(raw_u)
        h = (ps.hostname or "").lower()
        if not _USER_URL_RE.match(raw_u) or not h or h in _BOGUS_HOSTS or h.endswith(".invalid") or "." not in h:
            return deny(EXIT_ERROR, "error", "invalid_user_ruling_url", "须为有效 #note_<id> 链接")
        cu = urlunsplit((ps.scheme.lower(), ps.netloc.lower(), ps.path.rstrip("/"), ps.query, ps.fragment))
        if any(str(u.get("url") or "").rstrip("/") == cu for u in consumed):
            return deny(EXIT_ESCALATE, "escalate", "user_ruling_already_consumed", f"已消费：{cu}")
        return allow(max(1, min(int(requested_max_rounds), base_b)), 0, uurl=cu)
    if e.get("pending_arch_escalation") or (rem := base_b - cons) <= 0:
        rsn = "arch_escalation_ruling_required" if e.get("pending_arch_escalation") else "review_budget_exhausted"
        msg = f"待裁定：{e['pending_arch_reason']}" if e.get("pending_arch_escalation") else f"连续打回 {cons}/{base_b}"
        return deny(EXIT_ESCALATE, "escalate", rsn, msg)
    return allow(max(1, min(int(requested_max_rounds), rem)), cons)


def record_review_budget_round(
    repo, task, worktree, *, stage_tag, run_dir, head_sha, verdict, escalate, escalation_reason,
    review_report, arch_ruling_path=None, arch_ruling_sha256="", user_ruling_url="",
):
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    with locked_json(_bpath(repo, task)) as data:
        data.setdefault("task", task)
        e = _budget_entry(data, _real(worktree))
        if not (verdict == "unclear" and not escalate):
            e["used_rounds"] = int(e.get("used_rounds") or 0) + 1
            if arch_ruling_path is not None or user_ruling_url or (verdict == "pass" and not escalate):
                e.update(consecutive_rejects=0, pending_arch_escalation=False,
                         pending_arch_reason="", pending_arch_report="")
            if verdict == "needs_fix":
                e["consecutive_rejects"] = int(e.get("consecutive_rejects") or 0) + 1
            if escalate:
                e.update(pending_arch_escalation=True, pending_arch_reason=escalation_reason,
                         pending_arch_report=str(review_report))
            bu = {"consumed": True, "consumed_at": now_s, "run_dir": str(run_dir),
                  "head_sha": head_sha, "verdict": verdict}
            if arch_ruling_path is not None or user_ruling_url:
                ex = ({"kind": "arch_ruling", "file": str(arch_ruling_path), "sha256": arch_ruling_sha256}
                      if arch_ruling_path is not None else {"kind": "user_ruling", "url": user_ruling_url})
                e["arch_ruling_unlocks"].append({**ex, **bu})
        e["history"].append({
            "at": now_s, "stage_tag": stage_tag, "run_dir": str(run_dir), "head_sha": head_sha, "verdict": verdict,
            "escalate": escalate, "arch_ruling_file": str(arch_ruling_path or ""), "user_ruling_url": user_ruling_url,
        })
        return int(e["used_rounds"]), int(e.get("consecutive_rejects") or 0)


@dataclass
class LoopRunner:
    herdr_bin: str = HC
    python_bin: str = sys.executable
    agent_prompt = lambda self, target, text: HR.send_text(target, text, binary=self.herdr_bin, timeout=60)
    git = lambda self, wt, *a: subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True, timeout=30)

    def _script(self, name, *args, timeout=180):
        return subprocess.run([self.python_bin, str(SCRIPTS_DIR / name), *args],
                              capture_output=True, text=True, timeout=timeout, check=False)

    def current_scheduler_name(self):
        with suppress(HR.HerdrRuntimeError, ValueError):
            tid = HR.current_terminal_id()
            nm = str(HR.get_terminal(tid, binary=self.herdr_bin, timeout=15).get("name") or "") if tid else ""
            return nm if nm.startswith("delivery-scheduler-") else ""
        return ""

    def member_start(self, profile, *, task_label, cwd, exclude=(), keep_session=False):
        ex = [a for x in exclude if x for a in ("--exclude", x)] + (["--keep-session"] if keep_session else [])
        r = self._script("member-start.py", profile, "--task", task_label, "--cwd", cwd, *ex)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip() or f"member-start {profile} 失败")
        data = json.loads(r.stdout.strip().splitlines()[-1])
        if not isinstance(data, dict) or not data.get("name"):
            raise RuntimeError(f"member-start 异常：{r.stdout.strip()}")
        return data

    def pane_close(self, pane_id):
        with suppress(HR.HerdrRuntimeError):
            HR.close_terminal(pane_id, binary=self.herdr_bin, timeout=20)

    def member_wait(self, target, *, repo, task):
        r = self._script("member-wait.py", target, "--repo", repo, "--task", task, timeout=720)
        return r.returncode, (r.stdout.strip() or r.stderr.strip())

    def member_settle(self, target, outfile, *, min_reply_ts=None):
        r = self._script("member-settle.py", target, str(outfile),
                         *(["--min-reply-ts", f"{min_reply_ts:.3f}"] if min_reply_ts is not None else ()))
        return r.returncode, (r.stdout if r.returncode == 0 else (r.stderr.strip() or r.stdout.strip()))

    def repo_gate(self, worktree, base, *, task=""):
        args = ["repo-gate.py", "--repo", worktree, "--base", base, "--json"]
        if task:
            args += ["--task", task]
        r = self._script(*args, timeout=300)
        with suppress(ValueError):
            return r.returncode, (json.loads(r.stdout.strip()) if r.stdout.strip() else {}), r.stderr.strip()
        return r.returncode, {}, r.stderr.strip()

    def semantic_lint(self, worktree, base, *, cache_file=None):
        r = self._script("semantic-lint.py", "--repo", worktree, "--base", base, "--json",
                         *(["--cache-file", str(cache_file)] if cache_file else ()))
        with suppress(ValueError):
            return r.returncode, (json.loads(r.stdout.strip()) if r.stdout.strip() else {}), r.stderr.strip()
        return r.returncode, {}, r.stderr.strip()

    def state_set(self, repo, task, field_name, value):
        (Path(repo) / ".hwf/tmp" / task / "STATE.md").is_file() and self._script(
            "task-record.py", "state-set", "--repo", repo, "--task", task,
            "--field", field_name, "--value", value[:150], timeout=30,
        )


def _resolve_release_context(cfg):
    if (exp := str(cfg.release_mode or "auto").strip().lower()) in ("shared", "standard", "independent"):
        return ("shared", cfg.base) if exp == "shared" else ("standard", "")
    repo_r = Path(cfg.repo).resolve()
    iid = m.group(1) if (m := _TASK_IID_RE.search(str(cfg.task or "").strip())) else ""

    def sdev(pl, cid):
        for s in pl.get("steps") or ():
            if isinstance(s, dict) and str(s.get("child") or "") == cid:
                return bool(s.get("deploy_develop"))
        return None

    def same(d):
        return (isinstance(d, dict) and str(d.get("release_mode") or "").lower() == "shared"
                and d.get("repo") and Path(str(d["repo"])).resolve() == repo_r)

    for o in (read_json_dict(state_dir() / "gitlab-inbox.json").get("origins") or {}).values():
        if same(o) and o.get("is_subtask"):
            proj, oiid = str(o.get("project") or ""), str(o.get("iid") or "")
            if (proj and oiid and f"{proj.replace('/', '-')}-{oiid}" == cfg.task) or (iid and oiid == iid):
                pt = str(o.get("parent_task") or "")
                if pt and sdev(read_json_dict(repo_r / ".hwf/tmp" / pt / "progress.json"), oiid):
                    return "standard", ""
                return "shared", (f"release-{o['parent_iid']}" if o.get("parent_iid") else cfg.base)
    for it in (read_json_dict(state_dir() / "split-plans.json").values() if iid else ()):
        if same(it) and (pf := str(it.get("progress_file") or it.get("progress_path") or "").strip()):
            if (dep := sdev(read_json_dict(Path(pf)), iid)) is not None:
                return ("standard", "") if dep else ("shared", f"release-{it['iid']}" if it.get("iid") else cfg.base)
    return "standard", ""


def _call_opt(fn, kw, val, *args):
    ps = inspect.signature(fn).parameters
    ok = kw in ps or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())
    return fn(*args, **{kw: val}) if ok else fn(*args)


def _settle_md(runner, target, out, cfg, ts=None):
    for _ in range(max(cfg.max_wait_chunks, 1)):
        if (code := runner.member_wait(target, repo=cfg.repo, task=cfg.task)[0]) == 3:
            continue
        if code != 0:
            return None
        rc, ro = _call_opt(runner.member_settle, "min_reply_ts", ts, target, out)
        ok = rc == 0 and (rp := parse_settle_stdout(ro))["finished"] and rp["format"] != "screen"
        return (_rt(out) if out.is_file() else "") if ok else None
    return None


def _exec_turn(runner, role, info, pf, d, out, cfg, excl, lbl, req_md=False):
    cur, stuck, ptext = dict(info), 0, f"{d}\n指令见：{pf}"
    while True:
        target, sent_ts, chunks, retries = str(cur["name"]), time.time(), 0, 0
        runner.agent_prompt(target, ptext)
        while True:
            wc, wm = runner.member_wait(target, repo=cfg.repo, task=cfg.task)
            if wc == 0:
                sc, sout = _call_opt(runner.member_settle, "min_reply_ts", sent_ts, target, out)
                if sc != 0:
                    return EXIT_ERROR, f"settle {target} 失败：{sout}", cur, ""
                p, txt = parse_settle_stdout(sout), (_rt(out) if out.is_file() else "")
                if p["second_status"] == "blocked":
                    return EXIT_NEED_USER, f"{target} blocked({out})", cur, txt or sout
                is_scr = p["format"] == "screen"
                if (p["finished"] and not (req_md and is_scr)) or retries >= 2:
                    if not p["finished"]:
                        return EXIT_ESCALATE, f"{target} 未稳定", cur, txt or sout
                    if req_md and is_scr:
                        return EXIT_ESCALATE, f"screen_fallback:{target} 截屏：{out}.screen", cur, ""
                    return EXIT_OK, "", cur, txt
                retries += 1
            elif wc == 3:
                chunks += 1
                if chunks >= cfg.max_wait_chunks:
                    return EXIT_ESCALATE, f"{target} 超时", cur, ""
            elif wc == 4:
                if stuck >= 1:
                    return EXIT_ESCALATE, f"{target} 再卡：{wm}", cur, ""
                stuck += 1
                if pid := str(cur.get("pane_id") or ""):
                    runner.pane_close(pid)
                cur = runner.member_start(role, task_label=lbl, cwd=cfg.worktree, exclude=excl, keep_session=False)
                break
            else:
                return (EXIT_NEED_USER if wc == 5 else EXIT_ERROR), (wm or f"等待异常({wc})"), cur, ""


def _build_review_prompt_file(
    path, *, round_no, acceptance_file, worktree, base, head_sha, changed_files, dev_report_path=None,
    lint_json_path=None, lint_report=None, gate_json_path=None, gate_report=None, prev_sha=None, prev_review=None,
    require_test_evidence=False, arch_ruling_path=None, user_ruling_url="",
):
    hr = (gate_report or {}).get("high_risk_touched") or ()
    lstatus = str((lint_report or {}).get("status") or "")
    lreason = str((lint_report or {}).get("reason") or "").strip()
    ladv = (lint_report or {}).get("advisory") or ()
    ex = [ln for c, ln in (
        (True, "- **盲评优先**：先对照验收清单与冻结 diff（`git diff base...head`）独立审查行为、单测真实性与边界风险，形成判断后再按需对照作者开发报告，避免先入为主。"),
        (round_no > 1 and prev_sha and prev_review, f"- 增量：`{prev_sha}..{head_sha}`；上次：`{prev_review}`（先看本轮真实增量 diff 与单测，再核上次问题是否关闭）"),
        (bool(dev_report_path and Path(dev_report_path).is_file()), f"- 开发报告（先独立看 diff 后按需查阅）：`{dev_report_path}`"),
        (bool(gate_json_path), f"- 确定性验证基座（repo-gate）已通过：`{gate_json_path}`（聚焦业务逻辑、单测真实性与边界风险，遇可自动化防护的真缺口附 1 行 `验证沉淀：`）"),
        (lstatus == "skipped", f"- **语义安全预检未执行（skipped）**：原因 `{lreason or 'Jev unavailable'}`；请独立核查凭据泄露、远程执行、自动合 `main` 与未授权功能开关。"),
        (bool(ladv and lint_json_path), f"- 语义预检提示（advisory，{len(ladv)} 项）：`{lint_json_path}`（请回读源码独立判断，不盲从拦截）"),
        (bool(hr), f"- **高危核心域提醒**：本次改动命中 `{'、'.join(hr)}`，重点核对核心不变量与回归测试覆盖。"),
        (require_test_evidence, "- 核对 `test-evidence.py` 留证。"),
        (round_no >= 2 and not arch_ruling_path, "- **收敛检查**：若回改正在明显收敛且无方向分歧/越界/不可逆风险，勿单纯因轮次要求升级架构师；仅在方向冲突、越界、不可逆风险或连续无进展时标明升级 `arch`。"),
        (bool(arch_ruling_path), f"- 裁定：`{arch_ruling_path}`（封闭核验硬约束：仅核对裁定项）"),
        (not arch_ruling_path and bool(user_ruling_url), f"- 拍板：{user_ruling_url}"),
    ) if c]
    fmd = "\n".join(f"- `{f}`" for f in changed_files[:80])
    if len(changed_files) > 80:
        fmd += f"\n- … 仅列前 80 / 共 {len(changed_files)} 项，完整文件清单请跑 `git diff --stat {base}...{head_sha}`"
    return _wp(
        path,
        f"# 评审 r{round_no}\n- 验收：`{acceptance_file}`\n- `{worktree}` | `{base}...{head_sha}`\n"
        + ("\n".join(ex) + "\n" if ex else "") + f"\n## 变更\n{fmd}\n\n"
        "单行结论：`常规评审通过` 或 `常规评审需修改`\n附：`是否需要升级架构师：是/否 + 理由`"
        + ("\n附：`是否碰到关键决定：是/否 + 依据`" if (round_no > 1 or arch_ruling_path) else ""),
    )


def _has_green_evidence(repo, task, worktree, sha):
    roots = list(dict.fromkeys((Path(repo).resolve() / ".hwf/tmp" / task, Path(worktree).resolve() / ".hwf/tmp" / task)))
    ok, _reason = has_valid_red_green_for_head(roots, sha, require_paired_red=True)
    return ok


def _run_body(cfg, act, stag):
    wt_r, tmp = (_real(cfg.worktree) if cfg.worktree else ""), Path(cfg.repo) / ".hwf/tmp" / cfg.task
    lroot = tmp / f"loop-{stag}"
    lroot.mkdir(parents=True, exist_ok=True)
    ns = [int(m.group(1)) for c in lroot.iterdir() if c.is_dir() and (m := re.fullmatch(r"run-(\d+)", c.name))]
    rd, lc_p = lroot / f"run-{max(ns, default=0) + 1:03d}", tmp / "semantic-lint-cache.json"
    rd.mkdir(parents=True, exist_ok=False)
    arts = {"dev_reports": [], "gate_reports": [], "lint_reports": [], "review_reports": []}
    st = {"d": {"name": cfg.dev_member, "pane_id": ""} if cfg.dev_member else None, "r": None, "ld": None,
          "h": "", "gs": "", "ls": "", "ch": [], "gn": 0, "ln": 0, "rr": 0, "cm": 0, "rj": 0, "ap": None, "as": "", "uu": ""}
    set_st = lambda v: act.state_set(cfg.repo, cfg.task, "当前阶段", v)

    def fin(code, reason, nxt, outcome=None):
        outcome = outcome or ("approved" if code == EXIT_OK else _out_of(code))
        jp, mp = tmp / "peer-chat.jsonl", tmp / "peer-chat.md"
        rows = read_jsonl(jp) if jp.is_file() else []
        pf = str(mp if mp.is_file() else (jp if jp.is_file() else "")) or None
        res = LoopResult(
            code, outcome, reason, nxt, str(rd), cfg.base, st["h"], str((st["d"] or {}).get("name") or ""),
            str((st["r"] or {}).get("name") or ""), st["ch"], st["ln"], st["ls"], st["rr"], arts,
            len(rows), sum(1 for r in rows if r.get("escalate")), pf, wt_r, stag,
            str(st["ap"]) if st["ap"] else None, st["uu"] or None, st["cm"], st["rj"], time.time(),
            st["gn"], st["gs"],
        )
        pay = res.to_dict()
        for out_p in (rd / "summary.json", lroot / "latest.json"):
            atomic_write_json(out_p, pay)
        _wp(rd / "summary.md", format_stdout_summary(res))
        if outcome in ("approved", "escalate"):
            set_st(f"dev-review 通过({st['h'][:8]})" if outcome == "approved" else f"dev-review 升级({reason})")
        return res

    def dev_turn(pf, d, out, keep, fail_r, stage="", last=False):
        excl, lbl = ([str(st["r"]["name"])] if st["r"] and st["r"].get("name") else []), f"{cfg.task}-{stag}开发"
        if not (st["d"] and st["d"].get("name") and keep and st["d"].get("pane_id")):
            st["d"] = act.member_start(cfg.dev_role, task_label=lbl, cwd=cfg.worktree, exclude=excl, keep_session=keep)
        if stage:
            set_st(stage.format(name=st["d"]["name"]))
        code, rsn, st["d"], reply = _exec_turn(act, cfg.dev_role, st["d"], pf, d, out, cfg, excl, lbl)
        if last:
            st["ld"] = out
        arts["dev_reports"].append(str(out))
        if code != EXIT_OK:
            return fin(code, fail_r, rsn)
        esc, det = parse_dev_escalation(reply)
        return fin(EXIT_ESCALATE, "dev_escalated", f"dev 升级：{det}({out})") if esc else None

    def clean_and_lint(rno):
        nudged, retries = False, 0
        while True:
            if (sr := act.git(cfg.worktree, "status", "--porcelain")).returncode != 0:
                raise RuntimeError(f"git status 失败：{sr.stderr.strip()}")
            if dirty := filter_dirty_status_lines(sr.stdout):
                if nudged:
                    return fin(EXIT_ESCALATE, "dirty_worktree", f"未提交({len(dirty)})")
                nudged = True
                pf = _wp(rd / f"prompt-dev-clean-r{rno}.md", "# 提交\n```\n" + "\n".join(dirty[:30]) + "\n```")
                if stp := dev_turn(pf, "提交 commit。", rd / f"dev-clean-r{rno}.md",
                                   st["d"] is not None, "dev_clean_failed"):
                    return stp
                continue
            hr = act.git(cfg.worktree, "rev-parse", "HEAD")
            dr = act.git(cfg.worktree, "diff", "--name-only", f"{cfg.base}...HEAD")
            if hr.returncode != 0 or dr.returncode != 0:
                raise RuntimeError(f"git 失败：{(hr.stderr or dr.stderr).strip()}")
            st["h"], st["ch"] = hr.stdout.strip(), [ln.strip() for ln in dr.stdout.splitlines() if ln.strip()]
            if not st["ch"]:
                return fin(EXIT_ESCALATE, "empty_diff", f"{cfg.base}...HEAD 无改动")
            if cfg.require_test_evidence:
                ev_roots = list(dict.fromkeys((Path(cfg.repo).resolve() / ".hwf/tmp" / cfg.task, Path(cfg.worktree).resolve() / ".hwf/tmp" / cfg.task)))
                ev_ok, ev_reason = has_valid_red_green_for_head(ev_roots, st["h"], require_paired_red=True)
                if not ev_ok:
                    return fin(EXIT_ESCALATE, "missing_test_evidence", ev_reason)
            if hasattr(act, "repo_gate"):
                st["gn"] += 1
                set_st(f"repo-gate #{st['gn']}")
                gc, grep, gerr = _call_opt(act.repo_gate, "task", cfg.task, cfg.worktree, cfg.base)
                gp = rd / f"repo-gate-r{rno}-a{retries + 1}.json"
                atomic_write_json(gp, grep or {"stderr": gerr, "exit_code": gc})
                arts["gate_reports"].append(str(gp))
                st["gs"] = str(grep.get("status") or ("passed" if gc == 0 else ("violation" if gc == 2 else "env_error")))
                if gc == 0:
                    arts["latest_gate_json"], arts["latest_gate_report"] = str(gp), grep
                elif gc != 2 or retries >= cfg.max_lint_retries:
                    et = gc != 2
                    return fin(EXIT_ERROR if et else EXIT_ESCALATE,
                               "repo_gate_error" if et else "repo_gate_failed", f"repo-gate({gc})：{gerr or gp}")
                else:
                    retries += 1
                    gitems = []
                    for c in (grep.get("commands") or ()):
                        if not c.get("passed"):
                            detail = "; ".join((c.get("new_issues") or ())[:3]) or c.get("fix_hint", "")
                            gitems.append(f"- [CMD {c.get('id')}] {c.get('cmd')}：{detail}")
                    for v in ((grep.get("declarative") or {}).get("violations") or ())[:15]:
                        gitems.append(
                            f"- [RULE {v.get('rule_id')}] {v.get('file')}:{v.get('line')} "
                            f"{v.get('message')}（{v.get('fix_hint', '')}）"
                        )
                    pf = _wp(rd / f"prompt-dev-gate-r{rno}-a{retries}.md", f"# 确定性门禁返修\n报告：`{gp}`\n" + "\n".join(gitems))
                    if stp := dev_turn(pf, "确定性门禁 repo-gate 未过，修齐提交。", rd / f"dev-gate-fix-r{rno}-a{retries}.md",
                                       st["d"] is not None, "dev_gate_fix_failed", f"门禁返修#{retries}({{name}})"):
                        return stp
                    continue
            st["ln"] += 1
            set_st(f"lint #{st['ln']}")
            lc, lrep, lerr = _call_opt(act.semantic_lint, "cache_file", lc_p, cfg.worktree, cfg.base)
            lp = rd / f"semantic-lint-r{rno}-a{retries + 1}.json"
            atomic_write_json(lp, lrep or {"stderr": lerr, "exit_code": lc})
            arts["lint_reports"].append(str(lp))
            st["ls"] = str(lrep.get("status") or ("critical_failed" if lc == 2 else "unknown"))
            if lc == 0:
                arts["latest_lint_json"], arts["latest_lint_report"] = str(lp), lrep
                return None
            if lc != 2 or retries >= cfg.max_lint_retries:
                et = lc != 2
                return fin(EXIT_ERROR if et else EXIT_ESCALATE,
                           "semantic_lint_error" if et else "semantic_lint_failed", f"lint({lc})：{lerr or lp}")
            retries += 1
            items = "\n".join(f"{i}. [{x.get('rule_id')}] {x.get('title', '')}：{x.get('fix_hint', '')}"
                              for i, x in enumerate(lrep.get("critical") or [], 1))
            pf = _wp(rd / f"prompt-dev-lint-r{rno}-a{retries}.md", f"# lint 返修\n`{lp}`\n{items}")
            if stp := dev_turn(pf, "lint 返修。", rd / f"dev-lint-fix-r{rno}-a{retries}.md",
                               st["d"] is not None, "dev_lint_fix_failed", f"lint 返修#{retries}({{name}})"):
                return stp

    try:
        dp = Path(cfg.dispatch_file).resolve() if cfg.dispatch_file else None
        ap = Path(cfg.acceptance_file).resolve() if cfg.acceptance_file else dp
        checks = (
            (not Path(cfg.worktree).is_dir(), "worktree_missing", f"无 {cfg.worktree}"),
            (act.git(cfg.worktree, "rev-parse", "--verify", cfg.base).returncode != 0, "invalid_base_ref", f"无效 {cfg.base}"),
            (not cfg.skip_initial_dev and not (dp and dp.is_file()), "dispatch_file_missing", "缺 --dispatch-file"),
            (not (ap and ap.is_file()), "acceptance_file_missing", "缺 --acceptance-file"),
        )
        if hit := next(((r, m) for b, r, m in checks if b), None):
            return fin(EXIT_ERROR, *hit)
        bc = evaluate_review_budget(cfg.repo, cfg.task, cfg.worktree, cfg.max_review_rounds,
                                    cfg.arch_ruling_file, cfg.user_ruling_url)
        st["cm"], st["rj"] = int(bc.get("used_rounds") or 0), int(bc.get("consecutive_rejects") or 0)
        if not bc["allowed"]:
            return fin(int(bc["exit_code"]), str(bc["reason"]), str(bc["next_action"]), str(bc["outcome"]))
        eff_max = int(bc["effective_max_rounds"])
        arch_p, user_url = bc.get("arch_ruling_path"), str(bc.get("user_ruling_url") or "")
        st.update(ap=arch_p, **{"as": str(bc.get("arch_ruling_sha256") or "")}, uu=user_url)
        if not cfg.skip_initial_dev:
            rl = f"- 裁定：`{arch_p}`\n" if arch_p else (f"- 拍板：{user_url}\n" if user_url else "")
            pf = _wp(rd / "prompt-dev-r1.md", f"# 开发\n- 派活：`{dp}`\n{rl}- `{cfg.worktree}`(`{cfg.base}`)")
            if stp := dev_turn(pf, "开发、单测并提交。", rd / "dev-r1.md", False, "dev_initial_failed", "开发中({name})", True):
                return stp
        prev_sha = prev_rev = None
        for rno in range(1, eff_max + 1):
            if stp := clean_and_lint(rno):
                return stp
            st["rr"] = rno
            ex_d = [str(st["d"]["name"])] if st["d"] and st["d"].get("name") else []
            rlbl = f"{cfg.task}-{stag}评审"
            rm = act.member_start(cfg.review_role, task_label=rlbl, cwd=cfg.worktree,
                                  exclude=ex_d, keep_session=rno > 1 and st["r"] is not None)
            if st["d"]:
                did, rid = str(st["d"].get("pane_id") or ""), str(rm.get("pane_id") or "")
                if (did and rid and did == rid) or rm.get("name") == st["d"].get("name"):
                    raise RuntimeError(f"独立性硬校验失败：{rm.get('name')} 与 {st['d'].get('name')} 重合")
            st["r"], sha = rm, st["h"]
            set_st(f"评审({rno}/{eff_max}, {rm['name']})")
            rpf = _build_review_prompt_file(
                rd / f"prompt-review-r{rno}.md", round_no=rno, acceptance_file=ap, worktree=cfg.worktree,
                base=cfg.base, head_sha=sha, changed_files=st["ch"], dev_report_path=st["ld"],
                lint_json_path=arts.get("latest_lint_json"), lint_report=arts.get("latest_lint_report"),
                gate_json_path=arts.get("latest_gate_json"), gate_report=arts.get("latest_gate_report"),
                prev_sha=prev_sha, prev_review=prev_rev, require_test_evidence=cfg.require_test_evidence,
                arch_ruling_path=arch_p, user_ruling_url=user_url,
            )
            rout = rd / f"review-r{rno}.md"
            rdir = (f"按裁定({arch_p})封闭核验 {cfg.base}...{sha[:8]}。" if arch_p
                    else f"第 {rno} 轮独立代码评审 {cfg.base}...{sha[:8]}。")
            code, rsn, st["r"], rtxt = _exec_turn(act, cfg.review_role, rm, rpf, rdir, rout, cfg, ex_d, rlbl, True)
            arts["review_reports"].append(str(rout))
            if code != EXIT_OK:
                sf = rsn.startswith("screen_fallback:")
                return fin(code, "review_settle_screen_fallback" if sf else "review_turn_failed",
                           rsn[16:] if sf else rsn)
            pr = parse_review_result(rtxt)
            if pr["verdict"] == "unclear" and not pr["escalate"]:
                rn = str(st["r"]["name"])
                if (nt := _settle_md(act, rn, rout, cfg)) and nt != rtxt:
                    rtxt, pr = nt, parse_review_result(nt)
                if pr["verdict"] == "unclear" and not pr["escalate"]:
                    no, nts = rd / f"review-r{rno}-verdict.md", time.time()
                    with suppress(RuntimeError):
                        act.agent_prompt(rn, UNCLEAR_VERDICT_NUDGE)
                        if (nt := _settle_md(act, rn, no, cfg, nts)) is not None:
                            mr = parse_review_result(f"{rtxt}\n{nt}")
                            if mr["verdict"] != "unclear" or mr["escalate"]:
                                arts["review_reports"].append(str(no))
                                rtxt, pr = f"{rtxt}\n{nt}", mr
            esct = "；".join(pr["escalation_reasons"]) or "评审要求升级/澄清"
            st["cm"], st["rj"] = record_review_budget_round(
                cfg.repo, cfg.task, cfg.worktree, stage_tag=stag, run_dir=rd, head_sha=sha,
                verdict=str(pr["verdict"]), escalate=bool(pr["escalate"]),
                escalation_reason=esct if pr["escalate"] else "", review_report=rout,
                arch_ruling_path=arch_p if rno == 1 else None, arch_ruling_sha256=st["as"] if rno == 1 else "",
                user_ruling_url=user_url if rno == 1 else "",
            )
            if pr["escalate"]:
                return fin(EXIT_ESCALATE, "review_requested_arch_escalation", f"r{rno} 升级：{esct}")
            if pr["verdict"] == "pass":
                rmode, trel = _resolve_release_context(cfg)
                tail = (f"合入 {trel or cfg.base} 并 step-done（免单独合 develop）"
                        if rmode == "shared" else "可合并 develop 部署并派独立 test 真机验收")
                return fin(EXIT_OK, "review_approved", f"r{rno} 通过({sha[:8]})，{tail}")
            if pr["verdict"] != "needs_fix":
                return fin(EXIT_ESCALATE, "review_verdict_unclear", f"无结论行：{rout}")
            if rno >= eff_max:
                return fin(EXIT_ESCALATE, "max_review_rounds_reached", f"连续打回 {st['rj']} 轮：{rout}")
            prev_sha, prev_rev = sha, rout
            fx = _wp(rd / f"prompt-dev-fix-r{rno}.md", f"# 返修 r{rno}\n`{rout}`\n修齐提交（含单测与前置工程/设计门禁）。")
            if stp := dev_turn(fx, f"r{rno} 需修改，修齐提交。", rd / f"dev-fix-r{rno}.md",
                               st["d"] is not None, "dev_fix_failed", f"返修 r{rno}({{name}})", True):
                return stp
        return fin(EXIT_ESCALATE, "max_review_rounds_reached", "达最大评审轮次")
    except Exception as exc:  # noqa: BLE001
        return fin(EXIT_ERROR, "runtime_error", f"闭环异常：{exc}")


def run_loop(cfg, runner=None):
    """执行 dev ↔ semantic-lint ↔ code-review 受控自动闭环。"""
    act = runner or LoopRunner()
    norm_task = resolve_task_id(cfg.repo, cfg.task)
    if norm_task != cfg.task:
        cfg = LoopConfig(**{**asdict(cfg), "task": norm_task})
    stag = _tag(cfg.stage_tag) if cfg.stage_tag else derive_stage_tag(cfg.worktree, cfg.dev_role, cfg.task)
    sched = act.current_scheduler_name()
    ctx = AL.ActiveWorkGuard(kind="dev-review-loop", scheduler=sched, task=cfg.task,
                             stage_tag=stag, write_cooldown=True) if sched else nullcontext()
    with ctx:
        return _run_body(cfg, act, stag)


def format_stdout_summary(res):
    lint_disp = f"{res.lint_status}（未检查）" if res.lint_status == "skipped" else (res.lint_status or "-")
    return "\n".join([
        f"dev-review-loop: {res.outcome} (exit={res.exit_code}, reason={res.reason})", f"next: {res.next_action}",
        f"members: dev={res.dev_member or '-'} | review={res.review_member or '-'}",
        f"version: {res.base}..{res.final_sha[:12] if res.final_sha else '-'} ({len(res.changed_files)} files)",
        f"checks: gate={res.gate_status or '-'} ({res.gate_attempts} runs) | lint={lint_disp} ({res.lint_attempts} runs) | review_rounds={res.review_rounds}",
        f"summary: {res.run_dir}/summary.md",
        *([f"last_review: {res.artifacts['review_reports'][-1]}"] if res.artifacts.get("review_reports") else ()),
        *([f"peer_chat: {res.peer_chat_count} ({res.peer_chat_escalated} escalated) -> {res.peer_chat_file}"]
          if res.peer_chat_count > 0 else ()),
    ])


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (
        *(("--" + k, {"required": True}) for k in ("repo", "task", "worktree", "base")),
        *(("--" + k, {}) for k in ("dispatch-file", "acceptance-file", "dev-member", "stage-tag", "arch-ruling", "user-ruling")),
        *(("--" + k, {"action": "store_true"}) for k in ("skip-initial-dev", "require-test-evidence", "json")),
        ("--max-lint-retries", {"type": int, "default": 2}), ("--max-review-rounds", {"type": int, "default": HARD_BASE_REVIEW_BUDGET}),
        ("--max-wait-chunks", {"type": int, "default": DEFAULT_MAX_WAIT_CHUNKS}),
        ("--dev-role", {"default": "dev", "choices": DEV_ROLES}), ("--review-role", {"default": DEFAULT_REVIEW_ROLE}),
        ("--release-mode", {"default": "auto", "choices": ("auto", "standard", "shared", "independent")}),
    ):
        p.add_argument(fl, **kw)
    return p


def main(argv=None):
    p = build_parser()
    o = p.parse_args(argv)
    if o.max_lint_retries < 0 or o.max_review_rounds < 1 or o.max_wait_chunks < 1:
        p.error("--max-lint-retries >=0, --max-review-rounds/--max-wait-chunks >=1")
    if not (o.dispatch_file or (o.skip_initial_dev and o.acceptance_file)):
        p.error("需提供 --dispatch-file 或 --acceptance-file")
    signal.signal(signal.SIGTERM, lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)))
    rp = lambda v: str(Path(v).expanduser().resolve()) if v else None
    d = {k: (rp(v) if k in ("repo", "worktree", "dispatch_file", "acceptance_file", "arch_ruling") else v)
         for k, v in vars(o).items() if k != "json"}
    d["arch_ruling_file"], d["user_ruling_url"] = d.pop("arch_ruling"), (d.pop("user_ruling") or "").strip() or None
    try:
        d["task"] = resolve_task_id(d["repo"], d["task"])
    except ValueError as exc:
        p.error(str(exc))
    res = run_loop(LoopConfig(**d))
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2) if o.json else format_stdout_summary(res))
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
