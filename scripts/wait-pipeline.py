#!/usr/bin/env python3
"""统一等待 GitLab 流水线或指定作业完成，内置内网 DNS/TLS 抖动自动短重试与连续瞬断容忍。

    python3 ~/.hwf/scripts/wait-pipeline.py --repo <主仓库> --ref develop [--sha <commit>] [--job <作业名>]
    python3 ~/.hwf/scripts/wait-pipeline.py --repo <主仓库> --pipeline <id> [--timeout 1800] [--json]

退出码：
  0  流水线或指定作业成功（或 --allow-manual 时进入 manual 终态）
  1  流水线或指定作业失败 / 取消 / 跳过
  2  进入 manual 状态且未传 --allow-manual（需人工触发）
  3  等待超时
  4  参数、配置或不可恢复的 API 错误
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote, urlencode

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import active_locks as AL
import gitlab_projects as GP
import poll_backoff as PB

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

TERMINAL_FAILED = frozenset({"failed", "canceled", "skipped"})
DEFAULT_INTERVAL_S = 15.0
PRE_RUNNING = frozenset({"created", "waiting_for_resource", "preparing", "pending", "scheduled"})
DEFAULT_TIMEOUT_S = 1800.0
DEFAULT_MAX_NET_ERRORS = 6


class WaitPipelineError(RuntimeError):
    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} [wait-pipeline] {msg}", file=sys.stderr, flush=True)


def resolve_repo_target(
    repo: Optional[str],
    host: Optional[str],
    project: Optional[str],
    *,
    run: Runner = subprocess.run,
) -> tuple[str, str]:
    if host and project:
        return host.strip(), project.strip().strip("/")
    if not repo:
        raise WaitPipelineError("请提供 --repo <主仓库> 或同时提供 --host 与 --project")
    res = run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        raise WaitPipelineError(f"无法读取 {repo} 的 origin 地址：{(res.stderr or '').strip()}")
    try:
        return GP.parse_remote(res.stdout.strip())
    except ValueError as exc:
        raise WaitPipelineError(str(exc)) from exc


def fetch_json(
    host: str,
    path: str,
    *,
    run: Runner = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
    retry_delays: Sequence[float] = GP.GITLAB_RETRY_DELAYS_S,
    log_fn: Optional[Callable[[str], None]] = _log,
) -> Any:
    try:
        res = GP.run_glab_api(
            ["glab", "api", "--hostname", host, "-X", "GET", path],
            method="GET",
            run=run,
            timeout=60,
            retry_delays=retry_delays,
            sleep_fn=sleep_fn,
            log_fn=log_fn,
        )
    except subprocess.TimeoutExpired as exc:
        raise WaitPipelineError(f"glab api GET {path} timed out", transient=True) from exc
    except OSError as exc:
        raise WaitPipelineError(f"glab api GET {path} failed to start: {exc}", transient=False) from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()[:300]
        raise WaitPipelineError(
            f"glab api GET {path} failed: {detail}",
            transient=PB.is_transient_network_error(detail),
        )
    try:
        return json.loads(res.stdout) if (res.stdout or "").strip() else None
    except ValueError as exc:
        raise WaitPipelineError(f"invalid JSON from {path}: {(res.stdout or '')[:160]}") from exc


def wait_for_pipeline(
    host: str,
    project: str,
    *,
    pipeline_id: Optional[int] = None,
    ref: Optional[str] = None,
    sha: Optional[str] = None,
    job_name: Optional[str] = None,
    interval_s: float = DEFAULT_INTERVAL_S,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_net_errors: int = DEFAULT_MAX_NET_ERRORS,
    allow_manual: bool = False,
    run: Runner = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.monotonic,
    retry_delays: Sequence[float] = GP.GITLAB_RETRY_DELAYS_S,
    log_fn: Optional[Callable[[str], None]] = _log,
) -> tuple[int, dict[str, Any]]:
    """轮询指定流水线（或按 ref/sha 定位最新流水线）直至终态，返回 (exit_code, result_dict)。"""
    pid_enc = quote(project, safe="")
    start = now_fn()
    deadline = start + max(1.0, float(timeout_s))
    consecutive_net_errors = 0
    last_status = ""
    resolved_id = pipeline_id

    def wait_next() -> None:
        now = now_fn()
        elapsed = now - start
        multiplier = 1 if elapsed < 60 else 2 if elapsed < 300 else 3
        sleep_fn(max(0.0, min(interval_s * multiplier, deadline - now)))


    while True:
        try:
            if resolved_id is None:
                params: list[tuple[str, str]] = [("per_page", "5")]
                if ref:
                    params.append(("ref", ref))
                if sha:
                    params.append(("sha", sha))
                query = urlencode(params)
                items = fetch_json(
                    host,
                    f"projects/{pid_enc}/pipelines?{query}",
                    run=run,
                    sleep_fn=sleep_fn,
                    retry_delays=retry_delays,
                    log_fn=log_fn,
                )
                if not isinstance(items, list) or not items:
                    if now_fn() >= deadline:
                        return 3, {
                            "ok": False,
                            "status": "timeout",
                            "reason": "pipeline not created before timeout",
                            "project": project,
                            "ref": ref or "",
                            "sha": sha or "",
                        }
                    if log_fn:
                        log_fn(f"waiting for pipeline creation on {project} ref={ref or '-'} sha={(sha or '-')[:12]}")
                    wait_next()
                    continue
                resolved_id = int(items[0]["id"])
                pipeline = items[0]
            else:
                pipeline = fetch_json(
                    host,
                    f"projects/{pid_enc}/pipelines/{resolved_id}",
                    run=run,
                    sleep_fn=sleep_fn,
                    retry_delays=retry_delays,
                    log_fn=log_fn,
                )

            status = str((pipeline or {}).get("status") or "").lower()
            web_url = str((pipeline or {}).get("web_url") or "")
            p_ref = str((pipeline or {}).get("ref") or ref or "")
            p_sha = str((pipeline or {}).get("sha") or sha or "")

            # 等待启动时作业通常尚未执行，运行中或终态再查目标作业。
            if job_name and status not in PRE_RUNNING:
                jobs = fetch_json(
                    host,
                    f"projects/{pid_enc}/pipelines/{resolved_id}/jobs?per_page=100",
                    run=run,
                    sleep_fn=sleep_fn,
                    retry_delays=retry_delays,
                    log_fn=log_fn,
                )
                matched = [
                    j for j in (jobs if isinstance(jobs, list) else [])
                    if str(j.get("name") or "") == job_name
                ]
                if matched:
                    job = matched[-1]
                    j_status = str(job.get("status") or "").lower()
                    payload = {
                        "ok": j_status == "success",
                        "pipeline_id": resolved_id,
                        "pipeline_status": status,
                        "job": job_name,
                        "status": j_status,
                        "ref": p_ref,
                        "sha": p_sha,
                        "web_url": str(job.get("web_url") or web_url),
                        "elapsed_s": round(now_fn() - start, 1),
                    }
                    if j_status == "success":
                        return 0, payload
                    if j_status in TERMINAL_FAILED:
                        return 1, payload
                    if j_status == "manual":
                        payload["ok"] = allow_manual
                        return (0 if allow_manual else 2), payload
                    if j_status != last_status and log_fn:
                        log_fn(f"pipeline #{resolved_id} job {job_name} status={j_status}")
                        last_status = j_status
                elif status in TERMINAL_FAILED:
                    return 1, {
                        "ok": False,
                        "pipeline_id": resolved_id,
                        "pipeline_status": status,
                        "job": job_name,
                        "status": status,
                        "ref": p_ref,
                        "sha": p_sha,
                        "web_url": web_url,
                        "reason": f"pipeline ended as {status} before job {job_name} appeared",
                        "elapsed_s": round(now_fn() - start, 1),
                    }
            elif not job_name:
                if status == "success":
                    return 0, {
                        "ok": True,
                        "pipeline_id": resolved_id,
                        "status": status,
                        "ref": p_ref,
                        "sha": p_sha,
                        "web_url": web_url,
                        "elapsed_s": round(now_fn() - start, 1),
                    }
                if status in TERMINAL_FAILED:
                    failed_jobs: list[dict[str, str]] = []
                    try:
                        jobs = fetch_json(
                            host,
                            f"projects/{pid_enc}/pipelines/{resolved_id}/jobs?scope[]=failed&per_page=20",
                            run=run,
                            sleep_fn=sleep_fn,
                            retry_delays=retry_delays,
                            log_fn=log_fn,
                        )
                        if isinstance(jobs, list):
                            failed_jobs = [
                                {"name": str(j.get("name") or ""), "web_url": str(j.get("web_url") or "")}
                                for j in jobs
                                if not j.get("allow_failure")
                            ]
                    except WaitPipelineError:
                        pass
                    return 1, {
                        "ok": False,
                        "pipeline_id": resolved_id,
                        "status": status,
                        "ref": p_ref,
                        "sha": p_sha,
                        "web_url": web_url,
                        "failed_jobs": failed_jobs,
                        "elapsed_s": round(now_fn() - start, 1),
                    }
                if status == "manual":
                    return (0 if allow_manual else 2), {
                        "ok": allow_manual,
                        "pipeline_id": resolved_id,
                        "status": status,
                        "ref": p_ref,
                        "sha": p_sha,
                        "web_url": web_url,
                        "elapsed_s": round(now_fn() - start, 1),
                    }
                if status != last_status and log_fn:
                    log_fn(f"pipeline #{resolved_id} ({p_ref}) status={status}")
                    last_status = status

            consecutive_net_errors = 0
        except WaitPipelineError as exc:
            if not exc.transient:
                return 4, {"ok": False, "status": "error", "error": str(exc), "pipeline_id": resolved_id}
            consecutive_net_errors += 1
            if log_fn:
                log_fn(
                    f"transient network error ({consecutive_net_errors}/{max_net_errors}): {exc}"
                )
            if consecutive_net_errors >= max_net_errors:
                return 4, {
                    "ok": False,
                    "status": "network_error",
                    "error": str(exc),
                    "pipeline_id": resolved_id,
                }

        if now_fn() >= deadline:
            return 3, {
                "ok": False,
                "status": "timeout",
                "pipeline_id": resolved_id,
                "last_status": last_status,
                "elapsed_s": round(now_fn() - start, 1),
            }
        wait_next()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="等待 GitLab 流水线或指定作业完成（内置瞬时网络短重试）")
    parser.add_argument("--repo", help="本机主仓库路径（自动读取 origin 解析 host 与 project）")
    parser.add_argument("--host", help="GitLab 主机名（未传 --repo 时必填）")
    parser.add_argument("--project", help="GitLab 项目路径，如 frontend/web-v1（未传 --repo 时必填）")
    parser.add_argument("--pipeline", type=int, help="指定流水线 ID")
    parser.add_argument("--ref", help="按分支/tag 过滤最新流水线")
    parser.add_argument("--sha", help="按提交 SHA 过滤流水线")
    parser.add_argument("--job", help="只等待该名称的作业到达终态")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="轮询间隔秒数（默认 15）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="最大等待秒数（默认 1800）")
    parser.add_argument("--max-net-errors", type=int, default=DEFAULT_MAX_NET_ERRORS, help="连续瞬断容忍轮数（默认 6）")
    parser.add_argument("--task", default="", help="可选任务标识，供后台活跃锁与巡检关联（未传时自动绑定 HC_TERMINAL_ID）")
    parser.add_argument("--allow-manual", action="store_true", help="将 manual 状态视为成功（退出码 0）")
    parser.add_argument("--json", action="store_true", help="以单行 JSON 输出结果")
    args = parser.parse_args(argv)

    if not args.pipeline and not args.ref and not args.sha:
        print("错误：请至少提供 --pipeline、--ref 或 --sha 之一", file=sys.stderr)
        return 4
    try:
        host, project = resolve_repo_target(args.repo, args.host, args.project)
    except WaitPipelineError as exc:
        if args.json:
            print(json.dumps({"ok": False, "status": "error", "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"wait-pipeline error: {exc}", file=sys.stderr)
        return 4

    target_desc = (
        f"pipeline:{args.pipeline}"
        if args.pipeline
        else (f"{args.ref or ''}@{args.sha[:8]}" if args.sha else str(args.ref or ""))
    )
    # 登记后台等待活跃锁并在退出后保留短暂唤醒冷却期，防止被巡检误判空转或被收件箱提前 /clear
    with AL.ActiveWorkGuard(
        kind="wait-pipeline",
        target=target_desc,
        task=args.task or "",
        install_signal_handlers=True,
    ):
        code, payload = wait_for_pipeline(
            host,
            project,
            pipeline_id=args.pipeline,
            ref=args.ref,
            sha=args.sha,
            job_name=args.job,
            interval_s=args.interval,
            timeout_s=args.timeout,
            max_net_errors=args.max_net_errors,
            allow_manual=args.allow_manual,
        )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        pid = payload.get("pipeline_id")
        st = payload.get("status")
        url = payload.get("web_url") or ""
        if code == 0:
            print(f"pipeline #{pid} {st} ({payload.get('elapsed_s', 0)}s) {url}".strip())
        else:
            extra = payload.get("error") or payload.get("reason") or ""
            failed_jobs = payload.get("failed_jobs") or []
            if failed_jobs:
                names = ", ".join(j.get("name") or "?" for j in failed_jobs)
                extra = f"failed jobs: {names}"
            print(f"pipeline #{pid} {st}: {extra} {url}".strip(), file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
