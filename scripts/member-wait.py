#!/usr/bin/env python3
"""调度者等成员的唯一入口：边等状态边看屏幕，卡住即回报并按需写 STATE。"""

import argparse, re, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import active_locks as AL, herdr_runtime as HR, jev_client as JC, jev_gates as JG
from hwf_core.io import (
    append_jsonl, atomic_write_json, load_script, read_json_dict, read_jsonl, sha256_bytes, state_dir,
)

STATE_DIR = state_dir() / "member-wait"
MAX_WAIT_S, POLL_S, ERROR_GRACE_S, JEV_QUIET_S, QUIET_S, REPEAT_S = 600, 30, 300, 180, 900, 3600
AUTO_RESUME_PROMPT, AUTO_RESUME_MAX, AUTO_RESUME_WINDOW_S = "继续", 2, 900
EXIT_OK, EXIT_ERROR, EXIT_TIMEOUT, EXIT_STUCK, EXIT_USER = 0, 1, 3, 4, 5
STATUSES = ("idle", "working", "blocked", "done", "error", "unknown")
NEED_USER = re.compile(
    r"503 Service Unavailable|local proxy failed|\b401\b|Unauthorized|token (?:has )?expired|"
    r"not logged in|please (?:re-?)?log ?in|/login|usage limit|quota|rate limit exceeded", re.I,
)
NETWORK = re.compile(
    r"Reconnecting|waiting for network|Connection failed|error sending request|"
    r"stream disconnected|connection (?:reset|refused|closed)", re.I,
)
_VERIFY_RE = re.compile(r"Verification Required|VALIDATION_REQUIRED", re.I)
_VERIFY_TAIL_OK_RE = re.compile(
    r"^(?:Error ID:|Verify your account|https?://|[─━\s-]+$|[>❯]\s*$|⚠?\s*Verification Required\b)", re.I,
)
_SPINNER_RE = re.compile(r"\(\d+[hms][\d hms]*•[^)]*\)|\d+h \d+m \d+s|\d+m \d+s|\d+s\b|[\u2800-\u28ff]")
_JEV_OUT = {
    "interactive_prompt": ("user_immediate", "停在交互确认或输入提示（Jev {p:.0%}）"),
    "auth_or_quota": ("user", "鉴权/代理/额度异常（Jev {p:.0%}）"),
    "network_drop": ("network", "断网或连接挂死（Jev {p:.0%}）"),
}
_JEV_CHOICES = {
    "normal_running": "Normal running command, test, build, or thinking.",
    "interactive_prompt": "Blocked on interactive confirmation (y/N), password/login/editor prompt.",
    "auth_or_quota": "Auth/session/proxy failure, 401/402/403/503, or quota exhaustion.",
    "network_drop": "Network disconnect, socket/TLS hang, or stuck retry loop.",
}
state_file = lambda pane: STATE_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", pane) + ".json")
load_record = lambda: load_script("task-record.py", module_name="task_record")


class WaitError(RuntimeError):
    pass


def _screen_tail(vis):
    raw = vis.rstrip("\n").split("\n")
    kept = raw[:-4] if len(raw) > 4 else raw
    return "\n".join(c for ln in kept if (c := _SPINNER_RE.sub("", ln)).strip())


def is_verification_required(tail):
    # 仅匹配屏尾有效块，防止发完「继续」后留在滚屏上方的旧 Verification Required 反复误触发。
    lines = [ln.strip() for ln in tail.split("\n") if ln.strip()][-6:]
    for idx in range(len(lines) - 1, -1, -1):
        if _VERIFY_RE.search(lines[idx]):
            return all(_VERIFY_TAIL_OK_RE.match(after) for after in lines[idx + 1 :])
    return False


def _valid_resumes(raw, now):
    if not isinstance(raw, list):
        return []
    return [float(t) for t in raw
            if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 <= now - float(t) < AUTO_RESUME_WINDOW_S]


def diagnose(tail):
    last = "\n".join(tail.split("\n")[-15:])
    for pat, kind, desc in ((NEED_USER, "user", "登录/代理/额度"), (NETWORK, "network", "断网/连接中断")):
        if m := pat.search(last):
            return kind, f"屏幕报「{m.group(0)}」（{desc}）"
    return "", ""


def remember(pane, digest, now):
    path, saved = state_file(pane), read_json_dict(state_file(pane), strict=False)
    try:
        since = float(saved.get("since", now)) if saved.get("digest") == digest else now
    except (TypeError, ValueError):
        since = now
    resumes = _valid_resumes(saved.get("auto_resumes"), now)
    rec = dict(saved, since=since) if saved.get("digest") == digest else {"digest": digest, "since": now}
    if resumes:
        rec["auto_resumes"] = resumes
    else:
        rec.pop("auto_resumes", None)
    atomic_write_json(path, rec, compact=True)
    return since, rec


def try_auto_resume(pane, name, tag, digest, rec, now):
    recent = _valid_resumes(rec.get("auto_resumes"), now)
    if rec.get("last_resume_digest") == digest:
        return "ineffective", f"已自动发「{AUTO_RESUME_PROMPT}」但终端仍停在原处"
    if len(recent) >= AUTO_RESUME_MAX:
        mins = max(int(AUTO_RESUME_WINDOW_S // 60), 1)
        return "exhausted", f"{mins} 分钟内已自动续跑 {AUTO_RESUME_MAX} 次仍反复中断"
    try:
        HR.send_text(pane, AUTO_RESUME_PROMPT, timeout=30)
    except HR.HerdrRuntimeError as err:
        if HR.is_not_found_error(err):
            raise
        return "failed", f"自动发「{AUTO_RESUME_PROMPT}」失败：{err}"
    rec.update(auto_resumes=[*recent, now], last_resume_digest=digest, last_resume_at=now)
    atomic_write_json(state_file(pane), rec, compact=True)
    print(
        f"[member-wait] auto-resumed {name} attempt {len(recent) + 1}/{AUTO_RESUME_MAX} reason={tag}",
        file=sys.stderr, flush=True,
    )
    return "resumed", ""


def diagnose_quiet_with_jev(tail, client=None):
    if not (snip := "\n".join(tail.split("\n")[-30:])[-4000:]).strip():
        return "", ""
    try:
        q = JC.Choice("Pane reports working while screen unchanged 3m. Classify.", _JEV_CHOICES)
        sel, _, probs = (client or JC.default_client()).decide(
            state={"terminal_screen_tail": snip}, questions={"stall_kind": q},
        ).choice("stall_kind")
    except JC.JevUnavailableError:
        return "", ""
    prob, smin = probs.get(sel, 0.0), JG.threshold_of("member_wait_stall_min", 0.80)
    if prob < smin or sel == "normal_running":
        near = {sel: prob} if sel != "normal_running" and (smin - 0.15) <= prob < smin else None
        JG.record_gate_event("gate3_member_wait", "normal", rules_evaluated=["stall_kind"], near_misses=near)
        return "normal", ""
    JG.record_gate_event("gate3_member_wait", sel, rules_evaluated=["stall_kind"], rules_triggered={sel: prob})
    return (_JEV_OUT[sel][0], _JEV_OUT[sel][1].format(p=prob)) if sel in _JEV_OUT else ("normal", "")


def record_stall(repo, task, name, reason, minutes, needs_user, now):
    append_jsonl(Path(repo) / ".hwf/tmp" / task / "stalls.jsonl",
                 {"at": now, "member": name, "reason": reason, "user": needs_user})
    tr = load_record()
    p = tr.state_path(repo, task)
    old = re.sub(r"^⚠[^；]*；", "", tr.read_top(p.read_text(encoding="utf-8")).get("当前阶段", "") if p.exists() else "")
    if needs_user:
        tr.state_set(repo, task, "待用户事项", f"{name} {reason}；请处理后回复「好了」。")
    tail = "停下等你处理；" if needs_user else "正在换新会话重做；"
    tr.state_set(repo, task, "当前阶段", (f"⚠ {name} 卡住 {minutes} 分钟（{reason}），{tail}" + old)[: tr.NOW_LIMIT])


def wait(target, until, repo, task, clock=time.time, sleep=time.sleep, *, jev=None):
    start, last_pane = clock(), target
    read_vis = lambda: HR.read_screen(target, lines=60, visible_only=True, timeout=30)
    while True:
        try:
            info = HR.get_terminal(target, timeout=30)
            st, name = str(info.get("agent_status") or "unknown"), str(info.get("name") or target)
            last_pane = pane = str(info.get("pane_id") or target)
            if info.get("state") == "finished" or st == "finished":
                state_file(pane).unlink(missing_ok=True)
                return EXIT_ERROR, f"{name} 已退出（state=finished）"
            bg, tail, vis_pre = None, None, None
            if st == "blocked" and HR.is_agy_approve_plan_status(info):
                vis_pre = read_vis()
                if HR.is_agy_artifact_review_idle(info, vis_pre):
                    st = "idle"
            if st in until:
                if st in ("idle", "done"):
                    vis = vis_pre if vis_pre is not None else read_vis()
                    bg, tail = AL.detect_agy_background_task(vis), _screen_tail(vis)
                    if not bg and not is_verification_required(tail):
                        state_file(pane).unlink(missing_ok=True)
                        return EXIT_OK, f"{name} 已到 {st}"
                else:
                    state_file(pane).unlink(missing_ok=True)
                    return EXIT_OK, f"{name} 已到 {st}"
            now = clock()
            if bg:
                if now - start >= MAX_WAIT_S:
                    return EXIT_TIMEOUT, f"{name} 已到 {st}，但后台命令仍在运行（{bg}），续挂"
                sleep(POLL_S)
                continue
            if tail is None:
                tail = _screen_tail(vis_pre if vis_pre is not None else read_vis())
        except HR.HerdrRuntimeError as err:
            if HR.is_not_found_error(err):
                state_file(last_pane).unlink(missing_ok=True)
                return EXIT_ERROR, f"{target} 已不存在，请核对产物"
            raise WaitError(str(err)) from err
        digest = sha256_bytes(tail.encode())
        since, rec = remember(pane, digest, now)
        quiet = now - since
        kind, reason = "", ""
        verify_hit = is_verification_required(tail)
        # 明确停机错误（Verification Required 或 Herdr error）：跳过 5-15 分钟干等，可续跑先自动发「继续」，超次或硬故障即报。
        if verify_hit or st == "error":
            diag_kind, diag_reason = ("", "") if verify_hit else diagnose(tail)
            if diag_kind == "user":
                kind, reason = "user", diag_reason
            else:
                r_kind = "user" if verify_hit else ("network" if diag_kind == "network" else "error")
                r_reason = (
                    "屏幕报「Verification Required」（账号风控验证中断）"
                    if verify_hit else (diag_reason or "成员进入 error 状态停住")
                )
                r_tag = "verification_required" if verify_hit else ("network_error" if diag_kind == "network" else "member_error")
                try:
                    act, detail = try_auto_resume(pane, name, r_tag, digest, rec, now)
                except HR.HerdrRuntimeError as err:
                    if HR.is_not_found_error(err):
                        state_file(last_pane).unlink(missing_ok=True)
                        return EXIT_ERROR, f"{target} 已不存在，请核对产物"
                    raise WaitError(str(err)) from err
                if act == "resumed":
                    if now - start >= MAX_WAIT_S:
                        return EXIT_TIMEOUT, f"{name} 已自动续跑，等满 10 分钟仍是 {st}；问 checkpoint 后续挂"
                    sleep(POLL_S)
                    continue
                kind = "user" if r_kind == "user" else "network"
                reason = f"{r_reason}；{detail}"
        else:
            kind, reason = diagnose(tail)
            kind = "" if kind and quiet < ERROR_GRACE_S else kind
            if not kind and st in ("working", "unknown") and quiet >= JEV_QUIET_S:
                if "jev_kind" not in rec and (jk := diagnose_quiet_with_jev(tail, jev))[0]:
                    rec.update(jev_kind=jk[0], jev_reason=jk[1])
                    atomic_write_json(state_file(pane), rec, compact=True)
                ck, cr = rec.get("jev_kind", ""), rec.get("jev_reason", "")
                if ck == "user_immediate" or (ck in ("user", "network") and quiet >= ERROR_GRACE_S):
                    kind, reason = ("user" if ck == "user_immediate" else ck), cr
            if not kind and st in ("working", "unknown") and quiet >= QUIET_S:
                kind, reason = "network", f"{st} 但屏幕 {int(quiet // 60)} 分钟没有任何变化"
        if kind:
            stalls = read_jsonl(Path(repo) / ".hwf/tmp" / task / "stalls.jsonl") if (repo and task) else []
            needs_user = kind == "user" or any(now - float(e.get("at", 0)) < REPEAT_S for e in stalls)
            if repo and task:
                try:
                    record_stall(repo, task, name, reason, max(int(quiet // 60), 1), needs_user, now)
                except Exception as err:  # noqa: BLE001
                    reason += f"（更新正文失败：{err}）"
            if needs_user:
                return EXIT_USER, f"{name} 卡住需处理：{reason}"
            return EXIT_STUCK, f"{name} 卡住：{reason}。请关闭 {pane} 后用 member-start.py 开新会话。"
        if now - start >= MAX_WAIT_S:
            return EXIT_TIMEOUT, f"{name} 等满 10 分钟仍是 {st}；问 checkpoint 后续挂"
        sleep(POLL_S)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl, kw in (("target", {}), ("--repo", {}), ("--task", {}), ("--until", {"action": "append", "choices": STATUSES})):
        p.add_argument(fl, **kw)
    o = p.parse_args(argv)
    if bool(o.repo) != bool(o.task):
        p.error("--repo 和 --task 要一起给")
    try:
        with AL.ActiveWorkGuard(kind="member-wait", target=o.target, task=o.task or "", install_signal_handlers=True):
            code, text = wait(o.target, set(o.until or ("idle", "done", "blocked")), o.repo, o.task)
    except (WaitError, OSError, ValueError, subprocess.SubprocessError) as err:
        print(f"member-wait failed: {err}", file=sys.stderr)
        return EXIT_ERROR
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
