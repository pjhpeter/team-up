#!/usr/bin/env python3
"""team-up 一键打 tag 发版工具：本地全套校验、CHANGELOG 维护、CI 核验、双远端 tag 与 Release 发布。"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gitlab_projects as GP
from hwf_core.io import hwf_home
from hwf_core.proc import git, run_cmd
from hwf_core.version import parse_semver, pick_latest_semver_tag

STRICT_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_SECRET_RE = re.compile(
    r"(?:glpat-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_CHANGELOG_HEADER = (
    "# 更新日志\n\n"
    "本文档按版本记录 `team-up` 的正式发版说明（采用无 `v` 前缀语义化版本号 `X.Y.Z`）。"
    "全员 `~/.hwf` 默认追踪已通过 GitLab CI 的最新正式 tag。\n"
)
_LOCAL_GATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("role_config", (sys.executable, "scripts/role_config.py", "check")),
    ("unittest", (sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ("verification", (sys.executable, "verification/run_all.py")),
    ("eval_harness", (sys.executable, "scripts/eval-harness.py", "run", "--compare", "evals/baseline.json")),
)


class ReleaseError(RuntimeError):
    """发版前置检查、验证或远端发布失败。"""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _must_git(repo: Path, *args: str, timeout: int = 60, runner: Callable[..., Any] = subprocess.run) -> str:
    res = git(repo, *args, timeout=timeout, runner=runner)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise ReleaseError(f"git {' '.join(args)} 失败：{detail}")
    return (res.stdout or "").strip()


def assert_dev_repo(repo: Path, *, live_home: Optional[Path] = None) -> Path:
    resolved = repo.expanduser().resolve()
    if not (resolved / ".git").exists():
        raise ReleaseError(f"{resolved} 不是有效的 Git 仓库", exit_code=2)
    live_candidates = {
        (Path.home() / ".hwf").resolve(),
        (live_home or hwf_home()).expanduser().resolve(),
    }
    if resolved in live_candidates:
        raise ReleaseError(
            f"严禁在只读线上运行目录（{resolved}）发版，请前往独立开发仓（如 ~/code/team-up）执行",
            exit_code=2,
        )
    return resolved


def validate_version(version: str) -> str:
    clean = (version or "").strip()
    if not STRICT_SEMVER_RE.match(clean):
        raise ReleaseError(
            f"版本号必须采用无 v 前缀的语义化格式 X.Y.Z（例如 2.1.0），当前输入：{version!r}",
            exit_code=2,
        )
    return clean


def validate_release_notes(notes: str) -> str:
    text = (notes or "").strip()
    if not text:
        raise ReleaseError("更新说明为空，请先编写中文更新说明再发版", exit_code=2)
    if m := _SECRET_RE.search(text):
        raise ReleaseError(f"更新说明命中疑似敏感凭据片段（{m.group(0)[:10]}...），已拦截发版", exit_code=2)
    return text


def _normalize_notes_for_changelog(notes: str) -> str:
    """去掉 tag 说明顶部的一级标题，并将内部二级标题降级为三级标题，适配 CHANGELOG 层级。"""
    lines = (notes or "").strip().splitlines()
    if lines and lines[0].lstrip().startswith("# "):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    out: list[str] = []
    for ln in lines:
        if ln.startswith("## "):
            out.append("### " + ln[3:])
        elif ln.startswith("### "):
            out.append("#### " + ln[4:])
        else:
            out.append(ln)
    return "\n".join(out).strip()


def upsert_changelog(existing_text: str, version: str, release_date: str, notes: str) -> str:
    """在 CHANGELOG.md 顶部幂等插入或更新指定版本的发布说明。"""
    ver = validate_version(version)
    body = _normalize_notes_for_changelog(validate_release_notes(notes))
    section = f"## [{ver}] - {release_date}\n\n{body}\n"

    src = (existing_text or "").strip()
    if not src:
        return f"{_CHANGELOG_HEADER}\n{section}"

    lines = src.splitlines()
    sec_re = re.compile(r"^##\s+\[?v?(\d+\.\d+\.\d+)\]?(?:\s|$|-)")
    first_idx: Optional[int] = None
    match_start: Optional[int] = None
    match_end: Optional[int] = None

    for idx, line in enumerate(lines):
        if m := sec_re.match(line.strip()):
            if first_idx is None:
                first_idx = idx
            if match_start is not None and match_end is None:
                match_end = idx
            if m.group(1) == ver and match_start is None:
                match_start = idx

    if match_start is not None:
        end_idx = match_end if match_end is not None else len(lines)
        prefix = "\n".join(lines[:match_start]).rstrip()
        suffix = "\n".join(lines[end_idx:]).lstrip()
        parts = [p for p in (prefix, section.rstrip(), suffix) if p]
        return "\n\n".join(parts) + "\n"

    if first_idx is not None:
        prefix = "\n".join(lines[:first_idx]).rstrip()
        suffix = "\n".join(lines[first_idx:]).lstrip()
        return f"{prefix}\n\n{section.rstrip()}\n\n{suffix}\n"

    return f"{src}\n\n{section}"


def _classify_commit_subject(subject: str) -> str:
    s = (subject or "").strip().lower()
    if s.startswith("feat"):
        return "新增"
    if s.startswith("fix"):
        return "修复"
    if s.startswith(("refactor", "perf")):
        return "优化"
    if s.startswith(("docs", "chore", "test", "ci", "build")):
        return "工程与文档"
    return "其他变更"


def generate_notes_draft(
    repo: Path,
    version: str,
    *,
    base_tag: Optional[str] = None,
    target_ref: str = "HEAD",
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """基于基线 tag 到目标提交的实际 git 差异生成中文更新说明草稿。"""
    ver = validate_version(version)
    target_sha = _must_git(repo, "rev-parse", f"{target_ref}^{{commit}}", runner=runner)
    base = (base_tag or pick_latest_semver_tag(repo, merged_into=target_sha, runner=runner) or "").strip()
    if base:
        base_sha = _must_git(repo, "rev-parse", f"{base}^{{commit}}", runner=runner)
        anc = git(repo, "merge-base", "--is-ancestor", base_sha, target_sha, runner=runner)
        if anc.returncode != 0:
            raise ReleaseError(f"基线 {base} ({base_sha[:12]}) 不是目标 {target_sha[:12]} 的祖先，请显式指定正确 --base", exit_code=2)
        rev_range = f"{base_sha}..{target_sha}"
    else:
        base_sha = ""
        rev_range = target_sha

    raw_log = _must_git(repo, "log", "--reverse", "--format=%h\t%s", rev_range, runner=runner)
    commits = [tuple(ln.split("\t", 1)) for ln in raw_log.splitlines() if "\t" in ln]
    groups: dict[str, list[tuple[str, str]]] = {"新增": [], "优化": [], "修复": [], "工程与文档": [], "其他变更": []}
    for sha, subj in commits:
        groups[_classify_commit_subject(subj)].append((sha, subj))

    origin_url = ""
    or_res = git(repo, "remote", "get-url", "origin", runner=runner)
    if or_res.returncode == 0:
        origin_url = (or_res.stdout or "").strip()
    project_label = origin_url
    try:
        if origin_url:
            _, project_label = GP.parse_remote(origin_url)
    except ValueError:
        pass

    range_desc = (
        f"{base}（{base_sha[:12]}）-> {ver}（{target_sha[:12]}，共 {len(commits)} 个提交）"
        if base
        else f"仓库初始提交 -> {ver}（{target_sha[:12]}，共 {len(commits)} 个提交）"
    )
    lines = [
        f"# {ver} 更新说明",
        "",
        "## 发布范围",
        f"- 项目：{project_label or repo.name}（同步推送至 GitHub 镜像）",
        f"- 比较范围：{range_desc}",
        "- 适用端与环境：本机 Herdr Desktop / `herdr-core (hc)` 调度底座、GitLab 收件箱与飞书桥服务",
        "",
    ]
    for sec in ("新增", "优化", "修复", "工程与文档", "其他变更"):
        items = groups[sec]
        if not items:
            continue
        lines.append(f"## {sec}")
        for sha, subj in items:
            lines.append(f"- {subj}（{sha}）")
        lines.append("")
    lines.extend([
        "## 验证与注意事项",
        "- 验证：待发布前由 release.py 跑通全套本地校验与 GitLab CI 绿灯。",
        "- 发布前置条件 / 风险：全员 `~/.hwf` 默认追踪已通过 CI 的最新正式 tag，发布后 15 分钟内自动升级并推送飞书简报；异常可用 `python3 ~/.hwf/scripts/update-runtime.py --rollback` 一键回滚。",
    ])
    return "\n".join(lines).strip() + "\n"


def collect_release_status(
    repo: Path,
    *,
    origin_remote: str = "origin",
    github_remote: str = "github",
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    repo = assert_dev_repo(repo)
    head_sha = _must_git(repo, "rev-parse", "HEAD", runner=runner)
    branch_res = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", runner=runner)
    branch = (branch_res.stdout or "").strip() if branch_res.returncode == 0 else "detached"
    dirty_out = _must_git(repo, "status", "--porcelain", "--untracked-files=no", runner=runner)
    dirty = [ln.strip() for ln in dirty_out.splitlines() if ln.strip()]

    latest_tag = pick_latest_semver_tag(repo, merged_into="HEAD", runner=runner) or ""
    commits: list[dict[str, str]] = []
    if latest_tag:
        raw = _must_git(repo, "log", "--reverse", "--format=%h\t%cs\t%s", f"{latest_tag}..HEAD", runner=runner)
        for ln in raw.splitlines():
            parts = ln.split("\t", 2)
            if len(parts) == 3:
                commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2], "category": _classify_commit_subject(parts[2])})
    by_cat: dict[str, int] = {}
    for c in commits:
        by_cat[c["category"]] = by_cat.get(c["category"], 0) + 1

    remotes: dict[str, dict[str, Any]] = {}
    for rname in (origin_remote, github_remote):
        url_res = git(repo, "remote", "get-url", rname, runner=runner)
        if url_res.returncode != 0:
            continue
        rm_res = git(repo, "rev-parse", f"{rname}/main", runner=runner)
        rm_sha = (rm_res.stdout or "").strip() if rm_res.returncode == 0 else ""
        remotes[rname] = {"url": (url_res.stdout or "").strip(), "main_sha": rm_sha, "synced": rm_sha == head_sha}

    return {
        "repo": str(repo),
        "branch": branch,
        "head_sha": head_sha,
        "dirty_tracked": dirty,
        "latest_tag": latest_tag,
        "unreleased_commits_count": len(commits),
        "unreleased_by_category": by_cat,
        "remotes": remotes,
    }


def _parse_remote_info(repo: Path, remote: str, runner: Callable[..., Any] = subprocess.run) -> tuple[str, str, str]:
    url = _must_git(repo, "remote", "get-url", remote, runner=runner)
    try:
        host, project = GP.parse_remote(url)
    except ValueError as exc:
        raise ReleaseError(f"无法解析远端 {remote} 地址（{url}）：{exc}", exit_code=2) from exc
    return url, host, project


def _glab_api_json(
    repo: Path,
    host: str,
    endpoint: str,
    *,
    method: str = "GET",
    raw_fields: Optional[dict[str, str]] = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout: int = 30,
) -> tuple[int, Any, str]:
    cmd = ["glab", "api", "--hostname", host]
    if method != "GET":
        cmd.extend(["--method", method])
    cmd.append(endpoint)
    for k, v in (raw_fields or {}).items():
        cmd.extend(["--raw-field", f"{k}={v}"])
    res = run_cmd(cmd, cwd=repo, timeout=timeout, runner=runner)
    raw_out = (res.stdout or "").strip()
    parsed: Any = None
    if raw_out:
        try:
            parsed = json.loads(raw_out)
        except ValueError:
            parsed = raw_out
    err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    return res.returncode, parsed, err


def _check_remote_tag_conflicts(
    repo: Path,
    version: str,
    *,
    origin_host: str,
    origin_project: str,
    github_remote: Optional[str],
    expected_sha: Optional[str] = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    pid = quote(origin_project, safe="")
    enc_tag = quote(version, safe="")
    rc, data, err = _glab_api_json(repo, origin_host, f"projects/{pid}/repository/tags/{enc_tag}", runner=runner)
    gl_exists = False
    gl_sha = ""
    if rc == 0 and isinstance(data, dict) and data.get("name") == version:
        gl_exists = True
        gl_sha = str(((data.get("commit") or {}).get("id")) or "").strip()
        if expected_sha and gl_sha and gl_sha != expected_sha:
            raise ReleaseError(
                f"GitLab 远端已存在同名 tag {version}（指向 {gl_sha[:12]}，与目标 {expected_sha[:12]} 不一致），严禁覆盖已有 tag",
                exit_code=2,
            )
    elif rc != 0 and "404" not in err and "Not Found" not in err:
        raise ReleaseError(f"查询 GitLab 远端 tag {version} 失败：{err[:240]}", exit_code=2)

    gh_exists = False
    gh_sha = ""
    if github_remote:
        ls_res = git(repo, "ls-remote", "--tags", github_remote, f"refs/tags/{version}", f"refs/tags/{version}^{{}}", runner=runner)
        if ls_res.returncode != 0:
            raise ReleaseError(f"查询 GitHub 远端 tag {version} 失败：{(ls_res.stderr or ls_res.stdout).strip()[:240]}", exit_code=2)
        peeled = ""
        direct = ""
        for ln in (ls_res.stdout or "").splitlines():
            parts = ln.split()
            if len(parts) < 2:
                continue
            if parts[1].endswith("^{}"):
                peeled = parts[0]
            elif parts[1] == f"refs/tags/{version}":
                direct = parts[0]
        gh_sha = peeled or direct
        gh_exists = bool(gh_sha)
        if expected_sha and gh_sha and gh_sha != expected_sha:
            raise ReleaseError(
                f"GitHub 远端已存在同名 tag {version}（指向 {gh_sha[:12]}，与目标 {expected_sha[:12]} 不一致），严禁覆盖已有 tag",
                exit_code=2,
            )
    return {"gitlab_exists": gl_exists, "gitlab_sha": gl_sha, "github_exists": gh_exists, "github_sha": gh_sha}


def run_local_gates(repo: Path, *, runner: Callable[..., Any] = subprocess.run) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for name, cmd in _LOCAL_GATES:
        t0 = time.monotonic()
        res = run_cmd(cmd, cwd=repo, timeout=600, runner=runner)
        dur = round(time.monotonic() - t0, 2)
        if res.returncode != 0:
            tail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-600:]
            raise ReleaseError(f"本地门禁 {name} 未通过（exit {res.returncode}）：\n{tail}", exit_code=3)
        results.append({"gate": name, "ok": True, "seconds": dur})
    return results


def wait_gitlab_ci_success(
    repo: Path,
    host: str,
    project: str,
    sha: str,
    *,
    wait: bool = True,
    timeout_seconds: int = 600,
    poll_seconds: int = 10,
    runner: Callable[..., Any] = subprocess.run,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> dict[str, Any]:
    pid = quote(project, safe="")
    deadline = time.monotonic() + max(0, timeout_seconds)
    while True:
        rc, data, err = _glab_api_json(repo, host, f"projects/{pid}/pipelines?sha={sha}&per_page=10", runner=runner)
        if rc != 0:
            raise ReleaseError(f"查询 GitLab CI 失败：{err[:240]}", exit_code=2)
        pipes = data if isinstance(data, list) else []
        ok_pipe = next((p for p in pipes if isinstance(p, dict) and p.get("status") == "success"), None)
        if ok_pipe is not None:
            return {"status": "success", "pipeline_id": ok_pipe.get("id"), "web_url": ok_pipe.get("web_url") or ""}
        latest = pipes[0] if pipes and isinstance(pipes[0], dict) else {}
        st = str(latest.get("status") or "missing")
        purl = str(latest.get("web_url") or "")
        if st in ("failed", "canceled", "skipped"):
            raise ReleaseError(f"目标提交 {sha[:12]} 的 GitLab CI 未通过（状态：{st}{'，' + purl if purl else ''}），已中止发版", exit_code=3)
        if not wait or time.monotonic() >= deadline:
            raise ReleaseError(
                f"目标提交 {sha[:12]} 的 GitLab CI 尚未绿灯（当前状态：{st}{'，' + purl if purl else ''}），已中止发版",
                exit_code=3,
            )
        sleep_fn(poll_seconds)


def publish_release(
    repo: Path,
    version: str,
    notes: str,
    *,
    origin_remote: str = "origin",
    github_remote: Optional[str] = "github",
    update_changelog: bool = True,
    create_releases: bool = True,
    run_tests: bool = True,
    wait_ci: bool = True,
    ci_timeout: int = 600,
    allow_non_main: bool = False,
    dry_run: bool = False,
    release_date: Optional[str] = None,
    runner: Callable[..., Any] = subprocess.run,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> dict[str, Any]:
    repo = assert_dev_repo(repo)
    ver = validate_version(version)
    clean_notes = validate_release_notes(notes)
    date_str = release_date or datetime.now().strftime("%Y-%m-%d")

    branch_res = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", runner=runner)
    branch = (branch_res.stdout or "").strip() if branch_res.returncode == 0 else ""
    if not allow_non_main and branch != "main":
        raise ReleaseError(f"发版必须在 main 分支执行（当前：{branch or 'detached'}）；确需例外请传 --allow-non-main", exit_code=2)

    dirty_out = _must_git(repo, "status", "--porcelain", "--untracked-files=no", runner=runner)
    if dirty := [ln.strip() for ln in dirty_out.splitlines() if ln.strip()]:
        raise ReleaseError("工作区存在未提交改动，请先提交或清理后再发版：\n" + "\n".join(f"  - {d}" for d in dirty[:20]), exit_code=2)

    latest_existing = pick_latest_semver_tag(repo, runner=runner)
    if latest_existing and parse_semver(ver) is not None and parse_semver(latest_existing) is not None:
        if parse_semver(ver) == parse_semver(latest_existing):
            raise ReleaseError(f"本地已存在版本 tag {ver}，请升版本号后再发版", exit_code=2)

    _, origin_host, origin_project = _parse_remote_info(repo, origin_remote, runner=runner)
    gh_project = ""
    use_github = False
    if github_remote:
        gh_url_res = git(repo, "remote", "get-url", github_remote, runner=runner)
        if gh_url_res.returncode == 0 and (gh_url_res.stdout or "").strip():
            _, _, gh_project = _parse_remote_info(repo, github_remote, runner=runner)
            use_github = True

    pre_conflict = _check_remote_tag_conflicts(
        repo,
        ver,
        origin_host=origin_host,
        origin_project=origin_project,
        github_remote=github_remote if use_github else None,
        runner=runner,
    )
    if pre_conflict["gitlab_exists"] or pre_conflict["github_exists"]:
        raise ReleaseError(
            f"远端已存在同名 tag {ver}（gitlab={pre_conflict['gitlab_sha'][:12] or '-'}, "
            f"github={pre_conflict['github_sha'][:12] or '-'}），严禁重复发布或覆盖已有 tag",
            exit_code=2,
        )

    changelog_path = repo / "CHANGELOG.md"
    existing_cl = changelog_path.read_text(encoding="utf-8", errors="replace") if changelog_path.is_file() else ""
    new_cl = upsert_changelog(existing_cl, ver, date_str, clean_notes) if update_changelog else existing_cl
    changelog_will_change = update_changelog and (new_cl != existing_cl)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "version": ver,
            "branch": branch,
            "head_sha": _must_git(repo, "rev-parse", "HEAD", runner=runner),
            "origin": f"https://{origin_host}/{origin_project}",
            "github": f"https://github.com/{gh_project}" if use_github else "",
            "changelog_will_change": changelog_will_change,
            "create_releases": create_releases,
            "run_tests": run_tests,
        }

    # 1. 先更新 CHANGELOG.md（如有变更），确保本地硬裁判验证的是最终发版快照
    changelog_committed = False
    if changelog_will_change:
        changelog_path.write_text(new_cl, encoding="utf-8")

    # 2. 跑本地全套硬裁判
    gates_res = run_local_gates(repo, runner=runner) if run_tests else []

    if changelog_will_change:
        _must_git(repo, "add", "CHANGELOG.md", runner=runner)
        _must_git(repo, "commit", "-m", f"chore(release): {ver}", runner=runner)
        changelog_committed = True

    target_sha = _must_git(repo, "rev-parse", "HEAD", runner=runner)

    # 3. 推送 main 至双远端并回读 SHA 一致
    _must_git(repo, "push", origin_remote, branch, timeout=120, runner=runner)
    if use_github and github_remote:
        _must_git(repo, "push", github_remote, branch, timeout=120, runner=runner)
        gh_head = _must_git(repo, "ls-remote", github_remote, f"refs/heads/{branch}", runner=runner)
        if not gh_head.startswith(target_sha):
            raise ReleaseError(f"推送 GitHub {branch} 后 SHA 校验不一致：{gh_head[:40]} != {target_sha}", exit_code=3)
    or_head = _must_git(repo, "ls-remote", origin_remote, f"refs/heads/{branch}", runner=runner)
    if not or_head.startswith(target_sha):
        raise ReleaseError(f"推送 GitLab {branch} 后 SHA 校验不一致：{or_head[:40]} != {target_sha}", exit_code=3)

    # 4. 等待并核验目标提交的 GitLab CI 绿灯
    ci_info = wait_gitlab_ci_success(
        repo, origin_host, origin_project, target_sha,
        wait=wait_ci, timeout_seconds=ci_timeout, runner=runner, sleep_fn=sleep_fn,
    )

    # 5. 在 GitLab 创建 annotated tag 并回读核验
    pid = quote(origin_project, safe="")
    enc_tag = quote(ver, safe="")
    rc, tag_data, err = _glab_api_json(
        repo,
        origin_host,
        f"projects/{pid}/repository/tags",
        method="POST",
        raw_fields={"tag_name": ver, "ref": target_sha, "message": clean_notes},
        runner=runner,
        timeout=60,
    )
    if rc != 0:
        # 请求超时或不确定时先 GET 回查，避免盲目重试 POST
        chk_rc, chk_data, _ = _glab_api_json(repo, origin_host, f"projects/{pid}/repository/tags/{enc_tag}", runner=runner)
        if not (chk_rc == 0 and isinstance(chk_data, dict) and ((chk_data.get("commit") or {}).get("id") == target_sha)):
            raise ReleaseError(f"GitLab 创建 tag {ver} 失败：{err[:300]}", exit_code=3)
        tag_data = chk_data

    # 回读 GitLab tag 确认 SHA 与 message
    rb_rc, rb_data, rb_err = _glab_api_json(repo, origin_host, f"projects/{pid}/repository/tags/{enc_tag}", runner=runner)
    if rb_rc != 0 or not isinstance(rb_data, dict) or (rb_data.get("commit") or {}).get("id") != target_sha:
        raise ReleaseError(f"GitLab 回读核验 tag {ver} 失败：{rb_err[:240]}", exit_code=3)
    gitlab_tag_url = f"https://{origin_host}/{origin_project}/-/tags/{enc_tag}"

    # 6. 创建 GitLab Release
    gitlab_release_url = ""
    if create_releases:
        rel_rc, rel_data, rel_err = _glab_api_json(
            repo,
            origin_host,
            f"projects/{pid}/releases",
            method="POST",
            raw_fields={"name": ver, "tag_name": ver, "description": clean_notes},
            runner=runner,
            timeout=60,
        )
        if rel_rc != 0:
            # 若已存在则回读
            gr_rc, gr_data, _ = _glab_api_json(repo, origin_host, f"projects/{pid}/releases/{enc_tag}", runner=runner)
            if gr_rc != 0:
                raise ReleaseError(f"GitLab 创建 Release {ver} 失败：{rel_err[:300]}", exit_code=3)
            rel_data = gr_data
        gitlab_release_url = (
            str(((rel_data.get("_links") or {}).get("self")) or "")
            if isinstance(rel_data, dict)
            else ""
        ) or f"https://{origin_host}/{origin_project}/-/releases/{enc_tag}"

    # 7. 同步单个 tag 到本地与 GitHub，并创建 GitHub Release
    _must_git(repo, "fetch", origin_remote, f"refs/tags/{ver}:refs/tags/{ver}", timeout=60, runner=runner)
    github_tag_url = ""
    github_release_url = ""
    if use_github and github_remote and gh_project:
        _must_git(repo, "push", github_remote, f"refs/tags/{ver}", timeout=120, runner=runner)
        gh_ls = _must_git(repo, "ls-remote", "--tags", github_remote, f"refs/tags/{ver}", f"refs/tags/{ver}^{{}}", runner=runner)
        if target_sha not in gh_ls:
            raise ReleaseError(f"GitHub tag {ver} 回读 SHA 不匹配：{gh_ls}", exit_code=3)
        github_tag_url = f"https://github.com/{gh_project}/releases/tag/{ver}"

        if create_releases:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tf:
                tf.write(clean_notes + "\n")
                notes_tmp = Path(tf.name)
            try:
                view_res = run_cmd(["gh", "release", "view", ver, "--repo", gh_project], cwd=repo, timeout=30, runner=runner)
                if view_res.returncode != 0:
                    cr_res = run_cmd(
                        ["gh", "release", "create", ver, "--repo", gh_project, "--title", ver, "--notes-file", str(notes_tmp)],
                        cwd=repo,
                        timeout=60,
                        runner=runner,
                    )
                    if cr_res.returncode != 0:
                        raise ReleaseError(
                            f"GitHub 创建 Release {ver} 失败：{(cr_res.stderr or cr_res.stdout).strip()[:300]}",
                            exit_code=3,
                        )
                    github_release_url = (cr_res.stdout or "").strip().splitlines()[-1] if (cr_res.stdout or "").strip() else github_tag_url
                else:
                    github_release_url = github_tag_url
            finally:
                notes_tmp.unlink(missing_ok=True)

    return {
        "ok": True,
        "dry_run": False,
        "version": ver,
        "target_sha": target_sha,
        "branch": branch,
        "changelog_committed": changelog_committed,
        "gates": gates_res,
        "ci": ci_info,
        "gitlab_tag_url": gitlab_tag_url,
        "gitlab_release_url": gitlab_release_url,
        "github_tag_url": github_tag_url,
        "github_release_url": github_release_url,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status", help="查看当前未发版提交数、最新 tag 与双远端同步状态")
    ps.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]), help="开发仓路径（禁止传入 ~/.hwf）")
    ps.add_argument("--json", action="store_true")

    pn = sub.add_parser("notes", help="根据基线 tag 到 HEAD 的实际提交生成中文更新说明草稿")
    pn.add_argument("version", help="目标版本号（X.Y.Z，无 v 前缀，如 2.1.0）")
    pn.add_argument("--base", default=None, help="基线 tag（默认自动取最近正式 tag）")
    pn.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]), help="开发仓路径")
    pn.add_argument("--output", default=None, help="可选：写入到指定 Markdown 文件")

    pp = sub.add_parser("publish", help="执行完整发版：校验、写 CHANGELOG、推双远端、等 CI、打 tag 并建 Release")
    pp.add_argument("version", help="目标版本号（X.Y.Z，无 v 前缀，如 2.1.0）")
    pp.add_argument("--notes-file", required=True, help="中文更新说明 Markdown 文件路径")
    pp.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]), help="开发仓路径（禁止传入 ~/.hwf）")
    pp.add_argument("--origin-remote", default="origin", help="GitLab 远端名（默认 origin）")
    pp.add_argument("--github-remote", default="github", help="GitHub 远端名（默认 github）")
    pp.add_argument("--no-github", action="store_true", help="不同步 GitHub tag 与 Release")
    pp.add_argument("--no-release", action="store_true", help="仅打 tag，不创建 GitLab/GitHub Release 页面")
    pp.add_argument("--no-changelog", action="store_true", help="跳过自动更新并提交 CHANGELOG.md")
    pp.add_argument("--skip-tests", action="store_true", help="跳过本地 4 项硬裁判（仅限刚已验证通过时使用）")
    pp.add_argument("--skip-ci-wait", action="store_true", help="不轮询等待 CI，仅立即校验是否已绿灯")
    pp.add_argument("--ci-timeout", type=int, default=600, help="等待 GitLab CI 绿灯超时秒数（默认 600）")
    pp.add_argument("--allow-non-main", action="store_true", help="允许从非 main 分支发版（例如 hotfix 维护线）")
    pp.add_argument("--dry-run", action="store_true", help="仅做前置与冲突校验，不提交、不推送、不打 tag")
    pp.add_argument("--json", action="store_true")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "status":
            data = collect_release_status(Path(args.repo))
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print(f"开发仓：{data['repo']} [{data['branch']} @ {data['head_sha'][:12]}]")
                print(f"最新正式 tag：{data['latest_tag'] or '无'} | 未发版提交：{data['unreleased_commits_count']} 个")
                if data["unreleased_by_category"]:
                    cats = "、".join(f"{k} {v}" for k, v in data["unreleased_by_category"].items())
                    print(f"提交分布：{cats}")
                for rn, ri in data["remotes"].items():
                    st = "已对齐" if ri["synced"] else f"未对齐（远端 {(ri['main_sha'] or '-')[:12]}）"
                    print(f"远端 {rn}：{st}")
                if data["dirty_tracked"]:
                    print(f"警告：工作区有 {len(data['dirty_tracked'])} 个未提交已跟踪文件")
            return 0

        if args.cmd == "notes":
            draft = generate_notes_draft(Path(args.repo), args.version, base_tag=args.base)
            if args.output:
                Path(args.output).write_text(draft, encoding="utf-8")
                print(f"已生成更新说明草稿：{args.output}")
            else:
                print(draft, end="")
            return 0

        notes_path = Path(args.notes_file).expanduser()
        if not notes_path.is_file():
            raise ReleaseError(f"更新说明文件不存在：{notes_path}", exit_code=2)
        notes = notes_path.read_text(encoding="utf-8")
        res = publish_release(
            Path(args.repo),
            args.version,
            notes,
            origin_remote=args.origin_remote,
            github_remote=None if args.no_github else args.github_remote,
            update_changelog=not args.no_changelog,
            create_releases=not args.no_release,
            run_tests=not args.skip_tests,
            wait_ci=not args.skip_ci_wait,
            ci_timeout=args.ci_timeout,
            allow_non_main=args.allow_non_main,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("dry_run"):
            print(f"[dry-run 通过] 准备发布 {res['version']}（当前 HEAD={res['head_sha'][:12]}）")
            print(f"  GitLab：{res['origin']} | GitHub：{res['github'] or '跳过'}")
            print(f"  更新 CHANGELOG.md：{'是' if res['changelog_will_change'] else '无变化'} | 建 Release：{'是' if res['create_releases'] else '否'}")
        else:
            print(f"发版成功：team-up {res['version']}（SHA: {res['target_sha']}）")
            print(f"  GitLab Tag：{res['gitlab_tag_url']}")
            if res.get("gitlab_release_url"):
                print(f"  GitLab Release：{res['gitlab_release_url']}")
            if res.get("github_release_url"):
                print(f"  GitHub Release：{res['github_release_url']}")
            elif res.get("github_tag_url"):
                print(f"  GitHub Tag：{res['github_tag_url']}")
            if res.get("ci", {}).get("web_url"):
                print(f"  GitLab CI：{res['ci']['web_url']}")
        return 0
    except ReleaseError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"发版失败：{exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
