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
TERMINAL_ALL = TERMINAL_FAILED | frozenset({"success", "manual"})
PRE_RUNNING = frozenset({"created", "waiting_for_resource", "preparing", "pending", "scheduled"})
DEFAULT_INTERVAL_S, DEFAULT_TIMEOUT_S, DEFAULT_CREATE_TIMEOUT_S, DEFAULT_MAX_NET_ERRORS = 15.0, 1800.0, 180.0, 6
MAX_DOWNSTREAM_PIPELINES = 20
_log = lambda msg: print(f"{fmt_local(fmt='%Y-%m-%dT%H:%M:%S')} [wait-pipeline] {msg}", file=sys.stderr, flush=True)


def _is_int_id(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _latest_named_item(items, name):
    hits = [x for x in items if isinstance(x, dict) and str(x.get("name") or "") == name]
    if not hits:
        return None
    # GitLab /jobs 与 /bridges 通常按 id 降序，重试后的新记录 id 更大；无整数 id 时沿用末项。
    if all(_is_int_id(x.get("id")) for x in hits):
        return max(hits, key=lambda x: x["id"])
    return hits[-1]


def _dedup_latest_bridges(items):
    by_name, order = {}, []
    for b in items:
        if not isinstance(b, dict):
            continue
        key = str(b.get("name") or "") or f"__bridge_{len(order)}"
        if key not in by_name:
            order.append(key)
            by_name[key] = b
            continue
        prev = by_name[key]
        if _is_int_id(b.get("id")) and _is_int_id(prev.get("id")):
            if b["id"] > prev["id"]:
                by_name[key] = b
        else:
            by_name[key] = b
    return [by_name[k] for k in order]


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

    def locate_job(root_pid, root_st):
        jobs = get(f"projects/{enc}/pipelines/{root_pid}/jobs?per_page=100")
        root_jobs = jobs if isinstance(jobs, list) else []
        seen_jobs, seen_set = [], set()

        def remember_jobs(jlist):
            for j in jlist:
                if isinstance(j, dict) and (nm := str(j.get("name") or "")) and nm not in seen_set:
                    seen_set.add(nm)
                    seen_jobs.append(nm)

        remember_jobs(root_jobs)
        if hit := _latest_named_item(root_jobs, job_name):
            return ([{"item": hit, "pipeline_id": root_pid, "bridge": "", "status": str(hit.get("status") or "").lower()}],
                    False, seen_jobs, [])

        # 根流水线未命中时，沿 /bridges 递归查下游子流水线（支持 monorepo 父子流水线与跨项目触发）。
        queue = [(enc, root_pid, root_st, "", True)]
        visited = {root_pid}
        matches, bridge_summaries, has_pending, scanned = [], [], False, 0
        while queue:
            p_enc, p_id, p_st, b_chain, is_root = queue.pop(0)
            if not is_root:
                if p_st in PRE_RUNNING:
                    has_pending = True
                    continue
                try:
                    djobs = get(f"projects/{p_enc}/pipelines/{p_id}/jobs?per_page=100")
                except WaitPipelineError as exc:
                    if exc.transient:
                        raise
                    continue
                djlist = djobs if isinstance(djobs, list) else []
                remember_jobs(djlist)
                if hit := _latest_named_item(djlist, job_name):
                    matches.append({"item": hit, "pipeline_id": p_id, "bridge": b_chain,
                                    "status": str(hit.get("status") or "").lower()})
                    continue
            try:
                bridges = get(f"projects/{p_enc}/pipelines/{p_id}/bridges?per_page=100")
            except WaitPipelineError as exc:
                if exc.transient:
                    raise
                bridges = []
            for b in _dedup_latest_bridges(bridges if isinstance(bridges, list) else []):
                b_name = str(b.get("name") or "")
                b_st = str(b.get("status") or "").lower()
                dp = b.get("downstream_pipeline") if isinstance(b.get("downstream_pipeline"), dict) else None
                dp_id = int(dp["id"]) if (dp and dp.get("id") is not None) else None
                dp_st = str(dp.get("status") or "").lower() if dp else ""
                bridge_summaries.append({"name": b_name, "status": b_st, "downstream_pipeline_id": dp_id,
                                         "downstream_status": dp_st})
                if b_name == job_name:
                    matches.append({"item": b, "pipeline_id": p_id, "bridge": b_chain, "status": b_st,
                                    "downstream_pipeline_id": dp_id})
                    continue
                if dp_id is not None:
                    dp_enc = str(dp["project_id"]) if dp.get("project_id") is not None else p_enc
                    eff_st = dp_st or b_st
                    if eff_st not in TERMINAL_ALL:
                        has_pending = True
                    if dp_id not in visited and scanned < MAX_DOWNSTREAM_PIPELINES:
                        visited.add(dp_id)
                        scanned += 1
                        next_chain = f"{b_chain}/{b_name}" if b_chain else b_name
                        queue.append((dp_enc, dp_id, dp_st, next_chain, False))
                elif b_st not in TERMINAL_ALL:
                    has_pending = True
        return matches, has_pending, seen_jobs, bridge_summaries

    def job_not_found_result(root_st, base, seen_jobs, bridge_summaries):
        avail = seen_jobs[:20]
        parts = []
        if avail:
            parts.append("available jobs: " + ", ".join(avail[:10]))
        if bridge_summaries:
            bs = ", ".join(
                f"{b['name']}(#{b['downstream_pipeline_id'] or '-'}:{b['downstream_status'] or b['status']})"
                for b in bridge_summaries[:5]
            )
            parts.append("bridges: " + bs)
        extra = {**base, "pipeline_status": root_st, "job": job_name,
                 "reason": f"job '{job_name}' not found after pipeline ended ({root_st})"}
        if avail:
            extra["available_jobs"] = avail
        if bridge_summaries:
            extra["bridges"] = bridge_summaries
        if parts:
            extra["hint"] = "; ".join(parts)
        return done(1, "job_not_found", False, **extra)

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
                    matches, has_pending, seen_jobs, bridge_summaries = locate_job(rid, st)
                    if matches:
                        chosen = (next((m for m in matches if m["status"] in TERMINAL_FAILED), None)
                                  or next((m for m in matches if m["status"] not in TERMINAL_ALL), None)
                                  or next((m for m in matches if m["status"] == "manual"), None)
                                  or matches[0])
                        item = chosen["item"]
                        cur_st = chosen["status"]
                        cur_ex = {**base, "pipeline_status": st, "job": job_name,
                                  "web_url": str(item.get("web_url") or wurl)}
                        if chosen["pipeline_id"] != rid:
                            cur_ex["downstream_pipeline_id"] = chosen["pipeline_id"]
                            if chosen.get("bridge"):
                                cur_ex["bridge"] = chosen["bridge"]
                            lbl = f"pipeline #{rid} -> #{chosen['pipeline_id']} job {job_name}"
                        else:
                            if chosen.get("downstream_pipeline_id"):
                                cur_ex["downstream_pipeline_id"] = chosen["downstream_pipeline_id"]
                            lbl = f"pipeline #{rid} job {job_name}"
                        if len(matches) > 1:
                            cur_ex["matched_jobs"] = [
                                {"pipeline_id": m["pipeline_id"], "bridge": m["bridge"], "status": m["status"],
                                 "web_url": str(m["item"].get("web_url") or "")}
                                for m in matches
                            ]
                            if cur_st not in TERMINAL_ALL:
                                done_cnt = sum(1 for m in matches if m["status"] == "success")
                                lbl = f"{lbl} ({done_cnt}/{len(matches)} done)"
                    elif st in TERMINAL_ALL and not has_pending:
                        if st in TERMINAL_FAILED:
                            return done(1, st, False, **base, pipeline_status=st, job=job_name, reason=f"ended {st}")
                        return job_not_found_result(st, base, seen_jobs, bridge_summaries)
                if not cur_st:
                    wait_key = f"waiting_job:{st}"
                    if wait_key != last_st:
                        log_fn and log_fn(f"pipeline #{rid} ({base['ref']}) status={st}, waiting for job {job_name}")
                        last_st = wait_key
            if cur_st:
                if res := finish(cur_st, cur_ex, with_failed=not job_name):
                    return res
                if cur_st != last_st:
                    log_fn and log_fn(f"{lbl} status={cur_st}")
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
