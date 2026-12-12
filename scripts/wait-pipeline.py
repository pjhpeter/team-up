#!/usr/bin/env python3
"""统一等待 GitLab 流水线或指定作业完成，内置瞬时网络自动重试与后台活跃锁保护。"""

import argparse, json, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import active_locks as AL, gitlab_projects as GP, poll_backoff as PB
from hwf_core.io import fmt_local
from hwf_core.proc import read_git_origin_url

TERMINAL_FAILED = frozenset({"failed", "canceled", "skipped"})
PRE_RUNNING = frozenset({"created", "waiting_for_resource", "preparing", "pending", "scheduled"})
DEFAULT_INTERVAL_S, DEFAULT_TIMEOUT_S, DEFAULT_MAX_NET_ERRORS = 15.0, 1800.0, 6
_log = lambda msg: print(f"{fmt_local(fmt='%Y-%m-%dT%H:%M:%S')} [wait-pipeline] {msg}", file=sys.stderr, flush=True)


class WaitPipelineError(RuntimeError):
    def __init__(self, message, *, transient=False):
        super().__init__(message)
        self.transient = transient


def _resolve_target(repo, host, project):
    if host and project:
        return host.strip(), project.strip().strip("/")
    if not repo:
        raise WaitPipelineError("需 --repo 或 --host + --project")
    if not (remote := read_git_origin_url(repo)):
        cmd = ["git", "-C", str(repo), "remote", "get-url", "origin"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode != 0 or not (remote := (r.stdout or "").strip()):
            raise WaitPipelineError(f"origin 失败：{(r.stderr or '').strip()}")
    try:
        return GP.parse_remote(remote)
    except ValueError as exc:
        raise WaitPipelineError(str(exc)) from exc


def wait_for_pipeline(
    host, project, *, pipeline_id=None, ref=None, sha=None, job_name=None, interval_s=DEFAULT_INTERVAL_S,
    timeout_s=DEFAULT_TIMEOUT_S, max_net_errors=DEFAULT_MAX_NET_ERRORS, allow_manual=False, run=subprocess.run,
    sleep_fn=time.sleep, now_fn=time.monotonic, retry_delays=GP.GITLAB_RETRY_DELAYS_S, log_fn=_log,
):
    enc, start = quote(project, safe=""), now_fn()
    dl, net_errs, last_st, rid = start + max(1.0, float(timeout_s)), 0, "", pipeline_id
    done = lambda c, st, ok, **kw: (c, {"ok": ok, "pipeline_id": rid, "status": st,
                                        "elapsed_s": round(now_fn() - start, 1), **kw})

    def slp():
        dt = (now := now_fn()) - start
        sleep_fn(max(0.0, min(interval_s * (1 if dt < 60 else (2 if dt < 300 else 3)), dl - now)))

    def get(path):
        try:
            r = GP.run_glab_api(["glab", "api", "--hostname", host, "-X", "GET", path], method="GET", run=run,
                                timeout=60, retry_delays=retry_delays, sleep_fn=sleep_fn, log_fn=log_fn)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise WaitPipelineError(f"GET {path}: {exc}", transient=isinstance(exc, subprocess.TimeoutExpired)) from exc
        if r.returncode != 0:
            det = (r.stderr or r.stdout or "").strip()[:300]
            raise WaitPipelineError(f"GET {path}: {det}", transient=PB.is_transient_network_error(det))
        try:
            return json.loads(r.stdout) if (r.stdout or "").strip() else None
        except ValueError as exc:
            raise WaitPipelineError(f"bad JSON: {path}") from exc

    def finish(st, ex, with_failed=False):
        if st in ("success", "manual"):
            ok = st == "success" or allow_manual
            return done(0 if ok else 2, st, ok, **ex)
        if st not in TERMINAL_FAILED:
            return None
        fj = None
        if with_failed:
            fj = []
            try:
                rj = get(f"projects/{enc}/pipelines/{rid}/jobs?scope[]=failed&per_page=20") or []
                fj = [{"name": str(j.get("name") or ""), "web_url": str(j.get("web_url") or "")}
                      for j in (rj if isinstance(rj, list) else []) if not j.get("allow_failure")]
            except WaitPipelineError:
                pass
        return done(1, st, False, **ex, **({"failed_jobs": fj} if fj is not None else {}))

    while True:
        try:
            if rid is None:
                qs = urlencode([("per_page", "5")] + ([("ref", ref)] if ref else []) + ([("sha", sha)] if sha else []))
                items = get(f"projects/{enc}/pipelines?{qs}")
                if not isinstance(items, list) or not items:
                    if now_fn() >= dl:
                        return 3, {"ok": False, "status": "timeout", "reason": "pipeline not created",
                                   "project": project, "ref": ref or "", "sha": sha or ""}
                    log_fn and log_fn(f"waiting pipeline on {project} ref={ref or '-'}")
                    slp()
                    continue
                rid, p = int(items[0]["id"]), items[0]
            else:
                p = get(f"projects/{enc}/pipelines/{rid}") or {}
            st, wurl = str(p.get("status") or "").lower(), str(p.get("web_url") or "")
            base = {"ref": str(p.get("ref") or ref or ""), "sha": str(p.get("sha") or sha or ""), "web_url": wurl}
            cur_st, cur_ex, lbl = st, base, f"pipeline #{rid} ({base['ref']})"
            if job_name:
                cur_st = ""
                if st not in PRE_RUNNING:
                    jobs = get(f"projects/{enc}/pipelines/{rid}/jobs?per_page=100")
                    jlist = jobs if isinstance(jobs, list) else []
                    if hit := [j for j in jlist if str(j.get("name") or "") == job_name]:
                        last = hit[-1]
                        cur_st, lbl = str(last.get("status") or "").lower(), f"pipeline #{rid} job {job_name}"
                        cur_ex = {**base, "pipeline_status": st, "job": job_name, "web_url": str(last.get("web_url") or wurl)}
                    elif st in TERMINAL_FAILED:
                        return done(1, st, False, **base, pipeline_status=st, job=job_name, reason=f"ended {st}")
            if cur_st:
                if res := finish(cur_st, cur_ex, with_failed=not job_name):
                    return res
                if cur_st != last_st and log_fn:
                    log_fn(f"{lbl} status={cur_st}")
                    last_st = cur_st
            net_errs = 0
        except WaitPipelineError as exc:
            net_errs = max_net_errors if not exc.transient else net_errs + 1
            if exc.transient and log_fn:
                log_fn(f"transient error ({net_errs}/{max_net_errors}): {exc}")
            if not exc.transient or net_errs >= max_net_errors:
                return 4, {"ok": False, "status": "network_error" if exc.transient else "error",
                           "error": str(exc), "pipeline_id": rid}
        if now_fn() >= dl:
            return done(3, "timeout", False, last_status=last_st)
        slp()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl in ("--repo", "--host", "--project", "--ref", "--sha", "--job"):
        p.add_argument(fl)
    for fl, kw in (("--allow-manual", {"action": "store_true"}), ("--json", {"action": "store_true"}),
                   ("--pipeline", {"type": int}), ("--interval", {"type": float, "default": DEFAULT_INTERVAL_S}),
                   ("--timeout", {"type": float, "default": DEFAULT_TIMEOUT_S}),
                   ("--max-net-errors", {"type": int, "default": DEFAULT_MAX_NET_ERRORS}),
                   ("--task", {"default": ""})):
        p.add_argument(fl, **kw)
    a = p.parse_args(argv)
    if not (a.pipeline or a.ref or a.sha):
        print("错误：需 --pipeline、--ref 或 --sha", file=sys.stderr)
        return 4
    try:
        host, project = _resolve_target(a.repo, a.host, a.project)
    except WaitPipelineError as exc:
        out = json.dumps({"ok": False, "status": "error", "error": str(exc)}, ensure_ascii=False)
        print(out if a.json else f"wait-pipeline error: {exc}", file=(sys.stdout if a.json else sys.stderr))
        return 4
    desc = f"pipeline:{a.pipeline}" if a.pipeline else (f"{a.ref or ''}@{a.sha[:8]}" if a.sha else str(a.ref or ""))
    with AL.ActiveWorkGuard(kind="wait-pipeline", target=desc, task=a.task or "", install_signal_handlers=True):
        code, res = wait_for_pipeline(
            host, project, pipeline_id=a.pipeline, ref=a.ref, sha=a.sha, job_name=a.job,
            interval_s=a.interval, timeout_s=a.timeout, max_net_errors=a.max_net_errors, allow_manual=a.allow_manual,
        )
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        fj = res.get("failed_jobs") or []
        ext = (f"failed jobs: {', '.join(j.get('name') or '?' for j in fj)}" if fj
               else (res.get("error") or res.get("reason") or f"({res.get('elapsed_s', 0)}s)"))
        print(f"pipeline #{res.get('pipeline_id')} {res.get('status')} {ext} {res.get('web_url') or ''}".strip(),
              file=(sys.stdout if code == 0 else sys.stderr))
    return code


if __name__ == "__main__":
    sys.exit(main())
