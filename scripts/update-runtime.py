#!/usr/bin/env python3
"""受控更新与回滚线上运行目录（默认 ~/.hwf）：CI 核验、更新锁防半成品热重载、自动刷新链接与一键回滚。"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gitlab_projects as GP
from hwf_core.io import (
    UPDATING_LOCK_FILENAME,
    append_jsonl,
    atomic_write_json,
    file_lock,
    hwf_home,
    iso_local,
    read_json_dict,
    read_jsonl,
    verify_reload_targets,
)

DEPLOY_HISTORY_FILENAME = "deploy-history.jsonl"
AUTO_UPDATE_STATE_FILENAME = "auto-update.json"
AUTO_UPDATE_LOCK_FILENAME = "auto-update.lock"
AUTO_UPDATE_DEFAULTS = {
    "enabled": True,
    "interval_seconds": 900,
    "channel": "main",
    "remote": "origin",
}
_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
HOOK_MARKER = "# HWF_RUNTIME_READONLY_GUARD"
REINSTALL_TRIGGERS = (
    "install.sh",
    "roles.yaml",
    "skills/",
    "omp-extensions/",
    "scripts/agy-scheduler-guard.py",
)

PRE_COMMIT_HOOK_BODY = f"""#!/bin/sh
{HOOK_MARKER}
# 阻止在线上只读运行目录（~/.hwf）直接提交代码改动。
if [ "${{HWF_ALLOW_RUNTIME_COMMIT:-0}}" = "1" ]; then
  exit 0
fi
cat >&2 <<'EOF'
[team-up 只读保护] 已拦截：当前目录是线上运行副本（~/.hwf），禁止直接在此开发提交。
请前往独立开发仓（例如 ~/code/team-up）修改、跑通测试并推送，等 CI 通过后执行：
  python3 ~/.hwf/scripts/update-runtime.py
如确需应急绕过，请显式设置环境变量：HWF_ALLOW_RUNTIME_COMMIT=1
EOF
exit 1
"""


class UpdateError(RuntimeError):
    """受控更新或回滚前置校验/执行失败。"""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _run(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
    timeout: int = 60,
    runner: Callable[..., Any] = subprocess.run,
) -> Any:
    return runner(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git(runtime: Path, *args: str, timeout: int = 30, runner: Callable[..., Any] = subprocess.run) -> Any:
    return _run(["git", "-C", str(runtime), *args], timeout=timeout, runner=runner)


def _must_git(runtime: Path, *args: str, timeout: int = 30, runner: Callable[..., Any] = subprocess.run) -> str:
    res = _git(runtime, *args, timeout=timeout, runner=runner)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise UpdateError(f"git {' '.join(args)} 失败：{detail}")
    return (res.stdout or "").strip()


def _dirty_tracked_files(runtime: Path, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    out = _must_git(runtime, "status", "--porcelain", "--untracked-files=no", runner=runner)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def _current_branch(runtime: Path, runner: Callable[..., Any] = subprocess.run) -> str:
    res = _git(runtime, "symbolic-ref", "--quiet", "--short", "HEAD", runner=runner)
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def _tags_at(runtime: Path, sha: str, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    res = _git(runtime, "tag", "--points-at", sha, runner=runner)
    if res.returncode != 0:
        return []
    return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]


def needs_reinstall(changed_files: Sequence[str]) -> bool:
    for raw in changed_files:
        norm = raw.replace("\\", "/").lstrip("./")
        if any((norm == t or norm.startswith(t)) if t.endswith("/") else (norm == t) for t in REINSTALL_TRIGGERS):
            return True
    return False


def pick_latest_semver_tag(runtime: Path, runner: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """返回仓库中版本号最高的正式 semver tag（v?X.Y.Z），忽略预发布标签。"""
    res = _git(runtime, "tag", "-l", runner=runner)
    if res.returncode != 0:
        return None
    best: Optional[tuple[tuple[int, int, int], str]] = None
    for raw in (res.stdout or "").splitlines():
        name = raw.strip()
        if m := _SEMVER_TAG_RE.match(name):
            ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if best is None or ver > best[0]:
                best = (ver, name)
    return best[1] if best is not None else None


def pick_rollback_target(history_path: Path, current_sha: str) -> str:
    rows = read_jsonl(history_path)
    bad_shas = {
        str(row.get("to_sha") or "").strip()
        for row in rows
        if isinstance(row, dict) and row.get("health_ok") is False and row.get("to_sha")
    }
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        for key in ("to_sha", "from_sha"):
            sha = str(row.get(key) or "").strip()
            if sha and sha != current_sha and sha not in bad_shas:
                return sha
    raise UpdateError("deploy-history.jsonl 中没有可回滚的健康历史版本，请用 --ref <tag|sha> 指定目标版本", exit_code=2)


def check_gitlab_ci_success(
    runtime: Path,
    target_sha: str,
    *,
    remote: str = "origin",
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    url = _must_git(runtime, "remote", "get-url", remote, runner=runner)
    try:
        host, project = GP.parse_remote(url)
    except ValueError as exc:
        raise UpdateError(f"无法解析远端 {remote} 的 GitLab 项目路径（{url}）：{exc}", exit_code=2) from exc
    pid = quote(project, safe="")
    cmd = ["glab", "api", "--hostname", host, f"projects/{pid}/pipelines?sha={target_sha}&per_page=10"]
    res = _run(cmd, cwd=runtime, timeout=30, runner=runner)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:300]
        raise UpdateError(f"查询 GitLab CI 状态失败（可用 --skip-ci-check 应急跳过）：{detail}", exit_code=2)
    try:
        pipelines = json.loads(res.stdout or "[]")
    except ValueError as exc:
        raise UpdateError(f"解析 GitLab CI 响应失败：{exc}", exit_code=2) from exc
    if not isinstance(pipelines, list) or not pipelines:
        raise UpdateError(
            f"目标提交 {target_sha[:12]} 在 GitLab 上尚无 CI 流水线记录，请等流水线通过后再更新（或用 --skip-ci-check 应急跳过）",
            exit_code=2,
        )
    ok_pipe = next((p for p in pipelines if isinstance(p, dict) and p.get("status") == "success"), None)
    if ok_pipe is None:
        latest = pipelines[0] if isinstance(pipelines[0], dict) else {}
        st = latest.get("status") or "unknown"
        purl = latest.get("web_url") or ""
        raise UpdateError(
            f"目标提交 {target_sha[:12]} 的 GitLab CI 尚未通过（最新状态：{st}{'，' + purl if purl else ''}），已拒绝更新线上",
            exit_code=2,
        )
    return {
        "checked": True,
        "status": "success",
        "pipeline_id": ok_pipe.get("id"),
        "web_url": ok_pipe.get("web_url") or "",
    }


def _health_probe_targets(runtime: Path) -> tuple[tuple[Path, tuple[str, ...]], ...]:
    sdir = runtime / "scripts"
    candidates = (
        ("gitlab-inbox.py", ("Inbox.poll", "main")),
        ("feishu-bridge.py", ("Bridge.handle", "main")),
        ("secretary.py", ("Secretary.poll",)),
        ("secretary_agent.py", ("SecretaryAgent.run",)),
        ("task-record.py", ("main",)),
    )
    return tuple((sdir / fn, attrs) for fn, attrs in candidates if (sdir / fn).is_file())


def verify_runtime_health(
    runtime: Path,
    *,
    python: str = sys.executable,
    runner: Callable[..., Any] = subprocess.run,
) -> list[str]:
    errors: list[str] = []
    if targets := _health_probe_targets(runtime):
        if err := verify_reload_targets(targets, python=python, timeout=20.0):
            errors.append(f"core import probe failed: {err}")
    env = {**os.environ, "HWF_HOME": str(runtime)}
    for script_name, args in (("role_config.py", ("check",)), ("jev_gates.py", ("validate",))):
        sp = runtime / "scripts" / script_name
        if not sp.is_file():
            continue
        res = _run([python, str(sp), *args], cwd=runtime, env=env, timeout=20, runner=runner)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:240]
            errors.append(f"{script_name} {' '.join(args)} failed: {detail}")
    return errors


def install_readonly_hook(runtime: Path) -> dict[str, Any]:
    git_dir_res = _git(runtime, "rev-parse", "--git-dir")
    if git_dir_res.returncode != 0:
        raise UpdateError(f"{runtime} 不是有效的 Git 仓库")
    raw_gdir = Path((git_dir_res.stdout or "").strip())
    gdir = raw_gdir if raw_gdir.is_absolute() else (runtime / raw_gdir)
    hooks_dir = gdir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER not in existing:
            return {
                "installed": False,
                "path": str(hook_path),
                "reason": "existing custom pre-commit hook preserved",
            }
    hook_path.write_text(PRE_COMMIT_HOOK_BODY, encoding="utf-8")
    hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return {"installed": True, "path": str(hook_path), "reason": "installed"}


@contextmanager
def runtime_update_lock(runtime: Path, *, from_sha: str, target_sha: str) -> Iterator[Path]:
    state_dir = runtime / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / UPDATING_LOCK_FILENAME
    atomic_write_json(
        lock_path,
        {"pid": os.getpid(), "started_at": iso_local(), "from_sha": from_sha, "target_sha": target_sha},
        compact=False,
    )
    try:
        yield lock_path
    finally:
        lock_path.unlink(missing_ok=True)


def inspect_status(
    runtime: Path,
    *,
    remote: str = "origin",
    fetch: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    if not (runtime / ".git").exists():
        raise UpdateError(f"{runtime} 不是有效的 Git 仓库")
    if fetch:
        _must_git(runtime, "fetch", remote, "--tags", timeout=60, runner=runner)
    head_sha = _must_git(runtime, "rev-parse", "HEAD", runner=runner)
    branch = _current_branch(runtime, runner=runner)
    dirty = _dirty_tracked_files(runtime, runner=runner)
    tags = _tags_at(runtime, head_sha, runner=runner)
    remote_main_res = _git(runtime, "rev-parse", f"{remote}/main", runner=runner)
    remote_main = (remote_main_res.stdout or "").strip() if remote_main_res.returncode == 0 else ""
    behind = 0
    if remote_main:
        cnt_res = _git(runtime, "rev-list", "--count", f"HEAD..{remote_main}", runner=runner)
        if cnt_res.returncode == 0 and (cnt_res.stdout or "").strip().isdigit():
            behind = int(cnt_res.stdout.strip())
    history = read_jsonl(runtime / "state" / DEPLOY_HISTORY_FILENAME)[-5:]
    hook_path = runtime / ".git" / "hooks" / "pre-commit"
    hook_active = hook_path.is_file() and HOOK_MARKER in hook_path.read_text(encoding="utf-8", errors="replace")
    return {
        "runtime": str(runtime),
        "head_sha": head_sha,
        "branch": branch or "detached",
        "tags": tags,
        "dirty_tracked": dirty,
        "remote_main_sha": remote_main,
        "behind_remote_main": behind,
        "readonly_hook_installed": hook_active,
        "recent_deploys": history,
    }


def _switch_worktree(
    runtime: Path,
    target_sha: str,
    *,
    track_main: bool,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    cur_branch = _current_branch(runtime, runner=runner)
    if track_main:
        if cur_branch == "main":
            _must_git(runtime, "merge", "--ff-only", target_sha, runner=runner)
            return "main"
        # 从 detached HEAD（如 tag 回滚态）恢复跟踪 main 时，先确认原 main 分支不会丢失未合提交。
        main_res = _git(runtime, "rev-parse", "--verify", "refs/heads/main", runner=runner)
        if main_res.returncode == 0:
            old_main = (main_res.stdout or "").strip()
            anc = _git(runtime, "merge-base", "--is-ancestor", old_main, target_sha, runner=runner)
            if anc.returncode != 0:
                raise UpdateError(
                    f"本地 main ({old_main[:12]}) 不是目标 {target_sha[:12]} 的祖先，拒绝覆盖；请先人工核对",
                    exit_code=2,
                )
        _must_git(runtime, "checkout", "-B", "main", target_sha, runner=runner)
        return "main"
    _must_git(runtime, "checkout", "--detach", target_sha, runner=runner)
    return "detached"


def update_runtime(
    runtime: Path,
    *,
    ref: Optional[str] = None,
    rollback: bool = False,
    remote: str = "origin",
    fetch: bool = True,
    skip_ci_check: bool = False,
    force_reinstall: bool = False,
    auto_rollback_on_health_fail: bool = False,
    runner: Callable[..., Any] = subprocess.run,
    health_fn: Optional[Callable[[Path], list[str]]] = None,
    ci_check_fn: Optional[Callable[[Path, str], dict[str, Any]]] = None,
) -> dict[str, Any]:
    runtime = runtime.expanduser().resolve()
    if not (runtime / ".git").exists():
        raise UpdateError(f"{runtime} 不是有效的 Git 仓库")
    if ref and rollback:
        raise UpdateError("--ref 与 --rollback 不能同时指定", exit_code=2)
    if dirty := _dirty_tracked_files(runtime, runner=runner):
        raise UpdateError(
            "线上运行目录存在未提交的已跟踪文件改动，已拒绝更新（请先排查或移回开发仓）：\n"
            + "\n".join(f"  - {ln}" for ln in dirty[:20]),
            exit_code=2,
        )
    if fetch and not rollback:
        _must_git(runtime, "fetch", remote, "--tags", timeout=60, runner=runner)
    from_sha = _must_git(runtime, "rev-parse", "HEAD", runner=runner)
    from_branch = _current_branch(runtime, runner=runner)
    history_path = runtime / "state" / DEPLOY_HISTORY_FILENAME
    action = "rollback" if rollback else "update"
    if rollback:
        wanted_ref = pick_rollback_target(history_path, from_sha)
        track_main = False
    else:
        wanted_ref = (ref or f"{remote}/main").strip()
        track_main = wanted_ref in (f"{remote}/main", "main")
    target_sha = _must_git(runtime, "rev-parse", f"{wanted_ref}^{{commit}}", runner=runner)
    if target_sha == from_sha and not force_reinstall:
        return {
            "ok": True,
            "action": action,
            "changed": False,
            "runtime": str(runtime),
            "from_sha": from_sha,
            "to_sha": target_sha,
            "ref": wanted_ref,
            "branch": from_branch or "detached",
            "ci": {"checked": False, "status": "already_at_target"},
            "reinstalled": False,
            "health_errors": [],
        }

    ci_info: dict[str, Any]
    if skip_ci_check or rollback:
        ci_info = {"checked": False, "status": "rollback_skip_ci" if rollback else "skipped"}
    else:
        ci_info = (ci_check_fn or (lambda r, s: check_gitlab_ci_success(r, s, remote=remote, runner=runner)))(
            runtime, target_sha
        )

    diff_out = _must_git(runtime, "diff", "--name-only", from_sha, target_sha, runner=runner) if target_sha != from_sha else ""
    changed_files = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]
    do_reinstall = force_reinstall or needs_reinstall(changed_files)
    reinstalled = False
    live_hwf = (Path.home() / ".hwf").resolve()

    def _maybe_reinstall() -> bool:
        if do_reinstall and runtime == live_hwf and (runtime / "install.sh").is_file():
            ir = _run(["sh", str(runtime / "install.sh")], cwd=runtime, timeout=60, runner=runner)
            if ir.returncode != 0:
                detail = (ir.stderr or ir.stdout or f"exit {ir.returncode}").strip()[:300]
                raise UpdateError(f"刷新 install.sh 失败：{detail}")
            return True
        return False

    with runtime_update_lock(runtime, from_sha=from_sha, target_sha=target_sha):
        branch_after = _switch_worktree(runtime, target_sha, track_main=track_main, runner=runner)
        reinstalled = _maybe_reinstall()

    health_errors = (health_fn or (lambda r: verify_runtime_health(r, runner=runner)))(runtime)
    record = {
        "at": iso_local(),
        "action": action,
        "ref": wanted_ref,
        "from_sha": from_sha,
        "to_sha": target_sha,
        "branch": branch_after,
        "changed_files_count": len(changed_files),
        "reinstalled": reinstalled,
        "ci": ci_info,
        "health_ok": not health_errors,
    }
    append_jsonl(history_path, record)
    result = {
        "ok": not health_errors,
        "changed": True,
        "runtime": str(runtime),
        "changed_files": changed_files,
        "health_errors": health_errors,
        **record,
    }
    if health_errors:
        if auto_rollback_on_health_fail and target_sha != from_sha:
            with runtime_update_lock(runtime, from_sha=target_sha, target_sha=from_sha):
                if from_branch == "main":
                    _must_git(runtime, "checkout", "-B", "main", from_sha, runner=runner)
                    rb_branch = "main"
                else:
                    _must_git(runtime, "checkout", "--detach", from_sha, runner=runner)
                    rb_branch = "detached"
                _maybe_reinstall()
            append_jsonl(
                history_path,
                {
                    "at": iso_local(),
                    "action": "auto_rollback",
                    "ref": from_sha,
                    "from_sha": target_sha,
                    "to_sha": from_sha,
                    "branch": rb_branch,
                    "changed_files_count": len(changed_files),
                    "reinstalled": reinstalled,
                    "ci": {"checked": False, "status": "auto_rollback"},
                    "health_ok": True,
                },
            )
            raise UpdateError(
                f"新版本 {target_sha[:12]} 上线后自检失败，已自动回滚至 {from_sha[:12]}：\n"
                + "\n".join(f"  - {e}" for e in health_errors),
                exit_code=3,
            )
        raise UpdateError(
            "更新已完成但上线后自检失败，请立即执行回滚（python3 ~/.hwf/scripts/update-runtime.py --rollback）：\n"
            + "\n".join(f"  - {e}" for e in health_errors),
            exit_code=3,
        )
    return result


def resolve_auto_update_config(raw_config: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = dict(AUTO_UPDATE_DEFAULTS)
    sub = raw_config.get("auto_update") if isinstance(raw_config, Mapping) else None
    if isinstance(sub, Mapping):
        if "enabled" in sub:
            cfg["enabled"] = bool(sub["enabled"])
        if isinstance(sub.get("interval_seconds"), (int, float)) and not isinstance(sub.get("interval_seconds"), bool):
            cfg["interval_seconds"] = max(60, int(sub["interval_seconds"]))
        if str(sub.get("channel") or "").strip().lower() in ("main", "tag"):
            cfg["channel"] = str(sub["channel"]).strip().lower()
        if str(sub.get("remote") or "").strip():
            cfg["remote"] = str(sub["remote"]).strip()
    return cfg


def auto_update_tick(
    runtime: Path,
    *,
    config: Optional[Mapping[str, Any]] = None,
    now_ts: Optional[float] = None,
    force: bool = False,
    runner: Callable[..., Any] = subprocess.run,
    health_fn: Optional[Callable[[Path], list[str]]] = None,
    ci_check_fn: Optional[Callable[[Path, str], dict[str, Any]]] = None,
    logger: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """定时受控自动更新单步：检查冷却 -> 查脏 -> fetch -> 校验 CI 绿灯 -> 原子更新，失败自动回滚并熔断该 SHA。"""
    runtime = runtime.expanduser().resolve()
    cfg = resolve_auto_update_config(config)
    if not cfg["enabled"] and not force:
        return {"status": "disabled"}
    cur_ts = time.time() if now_ts is None else float(now_ts)
    state_dir = runtime / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / AUTO_UPDATE_STATE_FILENAME
    lock_path = state_dir / AUTO_UPDATE_LOCK_FILENAME
    try:
        with file_lock(lock_path, nonblocking=True):
            st = read_json_dict(state_path)
            last_chk = float(st.get("last_check_ts") or 0.0)
            if not force and (cur_ts - last_chk) < float(cfg["interval_seconds"]):
                return {"status": "cooldown"}
            st["last_check_ts"] = cur_ts
            st["last_check_at"] = iso_local(cur_ts)

            def _save() -> None:
                atomic_write_json(state_path, st, compact=False)

            if not (runtime / ".git").exists():
                _save()
                return {"status": "not_git_repo"}
            if dirty := _dirty_tracked_files(runtime, runner=runner):
                st["last_status"] = "dirty_skip"
                _save()
                logger and logger(f"auto-update skipped: runtime has {len(dirty)} dirty tracked file(s)")
                return {"status": "dirty_skip", "dirty_count": len(dirty)}

            remote = str(cfg["remote"])
            fr = _git(runtime, "fetch", remote, "--tags", timeout=60, runner=runner)
            if fr.returncode != 0:
                err = (fr.stderr or fr.stdout or f"exit {fr.returncode}").strip()[:200]
                st["last_status"] = "fetch_failed"
                st["last_error"] = err
                _save()
                logger and logger(f"auto-update fetch failed (will retry): {err}")
                return {"status": "fetch_failed", "error": err}

            channel = str(cfg["channel"])
            if channel == "tag":
                target_ref = pick_latest_semver_tag(runtime, runner=runner)
                if not target_ref:
                    st["last_status"] = "no_tag"
                    _save()
                    return {"status": "no_tag"}
            else:
                target_ref = f"{remote}/main"

            from_sha = _must_git(runtime, "rev-parse", "HEAD", runner=runner)
            tr = _git(runtime, "rev-parse", f"{target_ref}^{{commit}}", runner=runner)
            if tr.returncode != 0:
                st["last_status"] = "ref_missing"
                _save()
                return {"status": "ref_missing", "ref": target_ref}
            target_sha = (tr.stdout or "").strip()
            if target_sha == from_sha:
                st["last_status"] = "up_to_date"
                _save()
                return {"status": "up_to_date", "sha": from_sha, "ref": target_ref}

            failed_shas = st.get("failed_shas") if isinstance(st.get("failed_shas"), dict) else {}
            if target_sha in failed_shas:
                st["last_status"] = "skipped_failed_sha"
                _save()
                return {"status": "skipped_failed_sha", "target_sha": target_sha, "ref": target_ref}

            try:
                ci_info = (ci_check_fn or (lambda r, s: check_gitlab_ci_success(r, s, remote=remote, runner=runner)))(
                    runtime, target_sha
                )
            except UpdateError as exc:
                # CI 尚未就绪、失败或查询抖动均不拉黑 SHA，下一周期自动复查。
                st["last_status"] = "ci_not_ready"
                st["last_error"] = str(exc)[:240]
                _save()
                logger and logger(f"auto-update deferred ({target_sha[:12]}): {str(exc)[:160]}")
                return {"status": "ci_not_ready", "target_sha": target_sha, "error": str(exc)}

            try:
                res = update_runtime(
                    runtime,
                    ref=target_ref,
                    remote=remote,
                    fetch=False,
                    skip_ci_check=True,
                    auto_rollback_on_health_fail=True,
                    runner=runner,
                    health_fn=health_fn,
                )
            except UpdateError as exc:
                failed_shas[target_sha] = {"at": iso_local(cur_ts), "error": str(exc)[:240]}
                # 仅保留最近 20 条熔断记录，防止状态文件无限增长。
                if len(failed_shas) > 20:
                    for old_k in list(failed_shas)[:-20]:
                        failed_shas.pop(old_k, None)
                st["failed_shas"] = failed_shas
                st["last_status"] = "failed_rolled_back"
                st["last_error"] = str(exc)[:240]
                _save()
                logger and logger(f"auto-update failed for {target_sha[:12]} (blacklisted): {str(exc)[:180]}")
                return {"status": "failed_rolled_back", "target_sha": target_sha, "error": str(exc)}

            st["failed_shas"] = {}
            st["last_status"] = "updated"
            st["last_error"] = ""
            st["last_updated_at"] = iso_local(cur_ts)
            st["last_updated_sha"] = target_sha
            st["last_updated_ref"] = target_ref
            _save()
            logger and logger(f"auto-update applied {from_sha[:12]} -> {target_sha[:12]} ({target_ref})")
            return {"status": "updated", "ci": ci_info, **res}
    except BlockingIOError:
        return {"status": "busy"}


class AutoUpdater:
    """供常驻 gitlab-inbox.py 调度的后台自动更新插件，接口与 Scout / Retrospect 对齐。"""

    def __init__(
        self,
        raw_config: Optional[Mapping[str, Any]] = None,
        *,
        runtime: Optional[Path] = None,
        logger: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.raw_config = dict(raw_config or {})
        self.cfg = resolve_auto_update_config(self.raw_config)
        self.runtime = (runtime or hwf_home()).expanduser().resolve()
        self.logger = logger
        self._thread: Optional[threading.Thread] = None
        self._next_ts = 0.0

    def tick_in_background(self) -> bool:
        if not self.cfg["enabled"]:
            return False
        if self._thread is not None and self._thread.is_alive():
            return False
        now = time.time()
        if now < self._next_ts:
            return False
        self._next_ts = now + float(self.cfg["interval_seconds"])

        def _worker() -> None:
            try:
                auto_update_tick(self.runtime, config=self.raw_config, logger=self.logger)
            except Exception as exc:  # noqa: BLE001
                self.logger and self.logger(f"auto-update worker error: {exc!r}")

        self._thread = threading.Thread(target=_worker, name="hwf-auto-update", daemon=True)
        self._thread.start()
        return True


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runtime", default=str(hwf_home()), help="线上运行目录（默认 HWF_HOME 或 ~/.hwf）")
    p.add_argument("--remote", default="origin", help="远端名称（默认 origin）")
    p.add_argument("--ref", default=None, help="更新或切换到指定 tag / commit SHA / 分支（默认 origin/main）")
    p.add_argument("--rollback", action="store_true", help="回滚到 deploy-history.jsonl 记录的上一版本")
    p.add_argument("--status", action="store_true", help="只读查看当前线上版本、落后提交数与部署历史")
    p.add_argument("--install-guard", action="store_true", help="安装运行目录只读 pre-commit 保护钩子")
    p.add_argument("--auto-tick", action="store_true", help="执行一次受控自动更新检查（CI 绿灯才更新，失败自动回滚）")
    p.add_argument("--channel", choices=("main", "tag"), default=None, help="自动更新追踪通道（main 或正式 semver tag）")
    p.add_argument("--skip-ci-check", action="store_true", help="跳过 GitLab CI 绿灯校验（仅限应急使用）")
    p.add_argument("--no-fetch", action="store_true", help="跳过 git fetch（用于离线或本地预拉取场景）")
    p.add_argument("--reinstall", action="store_true", help="强制执行 install.sh 刷新软链接与 Hooks")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    return p


def _print_result(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if "behind_remote_main" in data:
        tags_s = f" ({', '.join(data['tags'])})" if data.get("tags") else ""
        print(f"运行目录：{data['runtime']}")
        print(f"当前版本：{data['head_sha'][:12]} [{data['branch']}]{tags_s}")
        print(f"远端 main：{(data.get('remote_main_sha') or '-')[:12]}（落后 {data['behind_remote_main']} 个提交）")
        print(f"只读钩子：{'已安装' if data.get('readonly_hook_installed') else '未安装'} | 已跟踪脏文件：{len(data.get('dirty_tracked') or ())}")
        return
    if "installed" in data:
        print(f"只读保护钩子：{data['path']}（{data['reason']}）")
        return
    if "status" in data and "changed" not in data:
        print(f"自动更新状态：{data['status']}" + (f"（{data['error']}）" if data.get("error") else ""))
        return
    if not data.get("changed"):
        print(f"线上已是最新版本：{data['to_sha'][:12]} [{data['branch']}]，无需更新。")
        return
    verb = "已回滚" if data.get("action") == "rollback" else "已更新"
    print(f"{verb}线上运行目录：{data['from_sha'][:12]} -> {data['to_sha'][:12]} [{data['branch']}]（ref={data['ref']}）")
    print(f"变更文件：{data.get('changed_files_count', 0)} 个 | 刷新安装：{'是' if data.get('reinstalled') else '否'} | CI：{data.get('ci', {}).get('status', '-')}")
    print("常驻收件箱与飞书桥将在下一空闲轮次自动整包热重载。")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = Path(args.runtime).expanduser().resolve()
    try:
        if args.install_guard:
            res = install_readonly_hook(runtime)
        elif args.status:
            res = inspect_status(runtime, remote=args.remote, fetch=not args.no_fetch)
        elif args.auto_tick:
            au_cfg = {"auto_update": {"remote": args.remote, **({"channel": args.channel} if args.channel else {})}}
            res = auto_update_tick(runtime, config=au_cfg, force=True)
        else:
            res = update_runtime(
                runtime,
                ref=args.ref,
                rollback=args.rollback,
                remote=args.remote,
                fetch=not args.no_fetch,
                skip_ci_check=args.skip_ci_check,
                force_reinstall=args.reinstall,
            )
    except UpdateError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"失败：{exc}", file=sys.stderr)
        return exc.exit_code
    _print_result(res, args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
