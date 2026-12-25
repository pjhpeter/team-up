#!/usr/bin/env python3
"""统一等待 GitLab 流水线或指定作业完成，内置瞬时网络自动重试与后台活跃锁保护。"""

import argparse, json, re, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import active_locks as AL, gitlab_projects as GP, poll_backoff as PB
from hwf_core.io import fmt_local
from hwf_core.proc import read_git_origin_url

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
TERMINAL_FAILED = frozenset({"failed", "canceled", "skipped"})
PRE_RUNNING = frozenset({"created", "waiting_for_resource", "preparing", "pending", "scheduled"})
DEFAULT_INTERVAL_S, DEFAULT_TIMEOUT_S, DEFAULT_CREATE_TIMEOUT_S, DEFAULT_MAX_NET_ERRORS = 15.0, 1800.0, 180.0, 6
_log = lambda msg: print(f"{fmt_local(fmt='%Y-%m-%dT%H:%M:%S')} [wait-pipeline] {msg}", file=sys.stderr, flush=True)


def _is_full_sha(sha):
    return bool(_FULL_SHA_RE.match(sha or ""))


def _resolve_local_sha(repo, sha, *, run=subprocess.run):
    raw = (sha or "").strip()
    if not raw:
        return ""
    norm = raw.lower() if _HEX_RE.match(raw) else raw
    if _is_full_sha(norm) or not repo:
        return norm
    try:
        r = run(["git", "-C", str(repo), "rev-parse", "--verify", f"{raw}^{{commit}}"],
                capture_output=True, text=True, timeout=10)
    except (subprocess.SubprocessError, OSError):
        return norm
    cand = (r.stdout or "").strip().lower() if r.returncode == 0 else ""
    return cand if _is_full_sha(cand) else norm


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
    timeout_s=DEFAULT_TIMEOUT_S, create_timeout_s=DEFAULT_CREATE_TIMEOUT_S, max_net_errors=DEFAULT_MAX_NET_ERRORS,
    allow_manual=False, repo=None, run=subprocess.run, sleep_fn=time.sleep, now_fn=time.monotonic,
    retry_delays=GP.GITLAB_RETRY_DELAYS_S, log_fn=_log,
):
    enc, start = quote(project, safe=""), now_fn()
    dl = start + max(1.0, float(timeout_s))
    create_dl = dl if (create_timeout_s is None or float(create_timeout_s) <= 0) else min(dl, start + max(1.0, float(create_timeout_s)))
    net_errs, last_st, rid = 0, "", pipeline_id
    sha_raw = (sha or "").strip()
    sha_q = _resolve_local_sha(repo, sha_raw, run=run)
    if sha_raw and sha_q and sha_q != sha_raw.lower() and log_fn:
        log_fn(f"resolved sha {sha_raw} -> {sha_q}")
    sha_expand_tried = False
    done = lambda c, st, ok, **kw: (c, {"ok": ok, "pipeline_id": rid, "status": st,
                                        "elapsed_s": round(now_fn() - start, 1), **kw})

    def slp(limit_dl):
        dt = (now := now_fn()) - start
        sleep_fn(max(0.0, min(interval_s * (1 if dt < 60 else (2 if dt < 300 else 3)), limit_dl - now)))

    def get(path, *, retries=retry_delays):
        try:
            r = GP.run_glab_api(["glab", "api", "--hostname", host, "-X", "GET", path], method="GET", run=run,
                                timeout=60, retry_delays=retries, sleep_fn=sleep_fn, log_fn=log_fn)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise WaitPipelineError(f"GET {path}: {exc}", transient=isinstance(exc, subprocess.TimeoutExpired)) from exc
        if r.returncode != 0:
            det = (r.stderr or r.stdout or "").strip()[:300]
            raise WaitPipelineError(f"GET {path}: {det}", transient=PB.is_transient_network_error(det))
        try:
            return json.loads(r.stdout) if (r.stdout or "").strip() else None
        except ValueError as exc:
            raise WaitPipelineError(f"bad JSON: {path}") from exc

    def find_pipelines(target_ref, target_sha, *, retries=retry_delays):
        # GitLab /pipelines?sha= 只认 40 位完整小写 SHA；短 SHA 改为客户端前缀匹配，避免接口固定返空。
        full = _is_full_sha(target_sha)
        params = [("per_page", "5" if (full or not target_sha) else "20")]
        if target_ref:
            params.append(("ref", target_ref))
        if target_sha and full:
            params.append(("sha", target_sha))
        items = get(f"projects/{enc}/pipelines?{urlencode(params)}", retries=retries)
        if not isinstance(items, list):
            return []
        if target_sha and not full:
            pref = target_sha.lower()
            items = [x for x in items if str(x.get("sha") or "").lower().startswith(pref)]
        return items

    def not_created_timeout():
        extra = {}
        if ref and sha_q:
            # 仅作超时诊断提示，绝不跨 ref 冒认流水线，避免把旧 MR 流水线误当成 develop 部署成功。
            try:
                hits = find_pipelines(None, sha_q, retries=())
                other = [{"id": int(x["id"]), "ref": str(x.get("ref") or ""),
                          "status": str(x.get("status") or ""), "web_url": str(x.get("web_url") or "")}
                         for x in hits[:3] if x.get("id") is not None]
                if other:
                    summary = ", ".join(f"#{x['id']} (ref={x['ref']}, status={x['status']})" for x in other)
                    extra["other_ref_pipelines"] = other
                    extra["hint"] = f"同 SHA 在其他 ref 下已有流水线：{summary}"
            except WaitPipelineError:
                pass
        return 3, {"ok": False, "status": "timeout", "reason": "pipeline not created",
                   "elapsed_s": round(now_fn() - start, 1),
                   "project": project, "ref": ref or "", "sha": sha_q or sha_raw, **extra}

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
                items = find_pipelines(ref, sha_q)
                if not items and sha_q and not _is_full_sha(sha_q) and not sha_expand_tried:
                    # 短 SHA 未命中最近 20 条时，向 GitLab 提交接口展开为 40 位完整 SHA 再直查一次。
                    try:
                        cm = get(f"projects/{enc}/repository/commits/{quote(sha_q, safe='')}")
                        sha_expand_tried = True
                        if isinstance(cm, dict) and _is_full_sha(cid := str(cm.get("id") or "").lower()):
                            log_fn and log_fn(f"expanded short sha {sha_q} -> {cid}")
                            sha_q = cid
                            items = find_pipelines(ref, sha_q)
                    except WaitPipelineError as exc:
                        if exc.transient:
                            raise
                        sha_expand_tried = True
                if not items:
                    if now_fn() >= create_dl:
                        return not_created_timeout()
                    log_fn and log_fn(f"waiting pipeline on {project} ref={ref or '-'} sha={sha_q[:12] or '-'}")
                    slp(create_dl)
                    continue
                rid, p = int(items[0]["id"]), items[0]
            else:
                p = get(f"projects/{enc}/pipelines/{rid}") or {}
            st, wurl = str(p.get("status") or "").lower(), str(p.get("web_url") or "")
            base = {"ref": str(p.get("ref") or ref or ""), "sha": str(p.get("sha") or sha_q or sha_raw), "web_url": wurl}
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
        cur_dl = create_dl if rid is None else dl
        if now_fn() >= cur_dl:
            return not_created_timeout() if rid is None else done(3, "timeout", False, last_status=last_st)
        slp(cur_dl)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for fl in ("--repo", "--host", "--project", "--ref", "--sha", "--job"):
        p.add_argument(fl)
    for fl, kw in (("--allow-manual", {"action": "store_true"}), ("--json", {"action": "store_true"}),
                   ("--pipeline", {"type": int}), ("--interval", {"type": float, "default": DEFAULT_INTERVAL_S}),
                   ("--timeout", {"type": float, "default": DEFAULT_TIMEOUT_S}),
                   ("--create-timeout", {"type": float, "default": DEFAULT_CREATE_TIMEOUT_S}),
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
            interval_s=a.interval, timeout_s=a.timeout, create_timeout_s=a.create_timeout,
            max_net_errors=a.max_net_errors, allow_manual=a.allow_manual, repo=a.repo,
        )
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        fj = res.get("failed_jobs") or []
        ext = (f"failed jobs: {', '.join(j.get('name') or '?' for j in fj)}" if fj
               else (res.get("error") or res.get("reason") or f"({res.get('elapsed_s', 0)}s)"))
        if res.get("hint"):
            ext = f"{ext} ({res['hint']})"
        print(f"pipeline #{res.get('pipeline_id')} {res.get('status')} {ext} {res.get('web_url') or ''}".strip(),
              file=(sys.stdout if code == 0 else sys.stderr))
    return code


if __name__ == "__main__":
    sys.exit(main())
