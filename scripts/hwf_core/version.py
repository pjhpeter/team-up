"""team-up 版本号解析、更新说明摘要提炼与飞书私聊通知公共模块。"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Optional, Sequence

from .io import file_stat_key, read_json_dict, register_cache_clearer
from .proc import find_executable, git, run_cmd

SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_CHANGELOG_HEADING_RE = re.compile(r"^##\s+\[?v?(\d+\.\d+\.\d+)\]?(?:\s|$|-)")
_META_SECTIONS = frozenset({"发布范围", "验证与注意事项", "验证", "注意事项", "发布前置条件"})
_VERSION_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
register_cache_clearer(_VERSION_CACHE.clear)


def parse_semver(tag: str) -> Optional[tuple[int, int, int]]:
    """解析正式 semver 标签（X.Y.Z 或 vX.Y.Z），预发布后缀返回 None。"""
    m = SEMVER_TAG_RE.match((tag or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def normalize_semver(tag: str) -> Optional[str]:
    ver = parse_semver(tag)
    return f"{ver[0]}.{ver[1]}.{ver[2]}" if ver is not None else None


def pick_latest_semver_tag(
    repo: str | Path,
    *,
    merged_into: Optional[str] = None,
    runner: Callable[..., Any] = subprocess.run,
) -> Optional[str]:
    """返回仓库中版本号最高的正式 semver tag（忽略预发布标签）。"""
    args = ("tag", "--merged", merged_into) if merged_into else ("tag", "-l")
    res = git(repo, *args, timeout=15, runner=runner)
    if res.returncode != 0:
        return None
    best: Optional[tuple[tuple[int, int, int], str]] = None
    for raw in (res.stdout or "").splitlines():
        name = raw.strip()
        if (ver := parse_semver(name)) is not None and (best is None or ver > best[0]):
            best = (ver, name)
    return best[1] if best is not None else None


def read_changelog_latest_version(root: Path) -> Optional[str]:
    cl = root / "CHANGELOG.md"
    if not cl.is_file():
        return None
    try:
        for line in cl.read_text(encoding="utf-8", errors="replace").splitlines():
            if m := _CHANGELOG_HEADING_RE.match(line.strip()):
                return m.group(1)
    except OSError:
        return None
    return None


def read_changelog_section(root: Path, version: str) -> str:
    """从 CHANGELOG.md 读取指定版本的更新说明正文。"""
    norm = normalize_semver(version)
    cl = root / "CHANGELOG.md"
    if not norm or not cl.is_file():
        return ""
    try:
        lines = cl.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    capturing = False
    buf: list[str] = []
    for line in lines:
        if m := _CHANGELOG_HEADING_RE.match(line.strip()):
            if capturing:
                break
            if m.group(1) == norm:
                capturing = True
                continue
        elif capturing:
            buf.append(line)
    return "\n".join(buf).strip()


def _version_cache_key(root: Path) -> tuple[Any, ...]:
    gdir = root / ".git"
    head_file = gdir / "HEAD"
    branch_ref_stat = None
    if head_file.is_file():
        try:
            head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head_txt.startswith("ref:"):
                ref_path = gdir / head_txt.split(":", 1)[1].strip()
                branch_ref_stat = file_stat_key(ref_path)
        except OSError:
            pass
    return (
        file_stat_key(head_file),
        branch_ref_stat,
        file_stat_key(gdir / "packed-refs"),
        file_stat_key(gdir / "refs" / "tags"),
        file_stat_key(root / "CHANGELOG.md"),
    )


def detect_runtime_version(
    root: Optional[str | Path] = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
    use_cache: bool = True,
) -> dict[str, Any]:
    """解析运行目录或开发仓的当前版本号，优先以 git tag 为单一真相源。"""
    base = (Path(root) if root is not None else Path(__file__).resolve().parents[2]).expanduser().resolve()
    can_cache = use_cache and runner is subprocess.run
    cache_id = str(base)
    stat_key: Optional[tuple[Any, ...]] = None
    if can_cache:
        stat_key = _version_cache_key(base)
        cached = _VERSION_CACHE.get(cache_id)
        if cached is not None and cached[0] == stat_key:
            return dict(cached[1])

    info: dict[str, Any] = {
        "version": "unknown",
        "display": "unknown",
        "tag": "",
        "base_tag": "",
        "sha": "",
        "short_sha": "",
        "branch": "",
        "ahead": 0,
        "exact_tag": False,
        "source": "unknown",
    }

    head_res = git(base, "rev-parse", "HEAD", timeout=10, runner=runner) if (base / ".git").exists() else None
    if head_res is not None and head_res.returncode == 0 and (sha := (head_res.stdout or "").strip()):
        short_sha = sha[:7]
        info["sha"] = sha
        info["short_sha"] = short_sha
        br_res = git(base, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=10, runner=runner)
        branch = (br_res.stdout or "").strip() if br_res.returncode == 0 else ""
        info["branch"] = branch

        # 精确命中正式 semver tag 时直接展示版本号（多 tag 同指向时取最高版本）
        pt_res = git(base, "tag", "--points-at", sha, timeout=10, runner=runner)
        exact: Optional[tuple[tuple[int, int, int], str]] = None
        if pt_res.returncode == 0:
            for raw in (pt_res.stdout or "").splitlines():
                name = raw.strip()
                if (ver := parse_semver(name)) is not None and (exact is None or ver > exact[0]):
                    exact = (ver, name)
        if exact is not None:
            tag = exact[1]
            info.update({
                "version": tag,
                "display": tag,
                "tag": tag,
                "base_tag": tag,
                "exact_tag": True,
                "source": "git_tag",
            })
        else:
            base_tag = pick_latest_semver_tag(base, merged_into="HEAD", runner=runner) or ""
            info["base_tag"] = base_tag
            ref_label = f"{branch or 'detached'}@{short_sha}"
            if base_tag:
                cnt_res = git(base, "rev-list", "--count", f"{base_tag}..HEAD", timeout=10, runner=runner)
                ahead = int(cnt_res.stdout.strip()) if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit() else 0
                info["ahead"] = ahead
                ver_core = f"{base_tag}+{ahead}" if ahead > 0 else base_tag
                info.update({
                    "version": ver_core,
                    "display": f"{ver_core} ({ref_label})",
                    "source": "git_describe",
                })
            else:
                info.update({
                    "version": short_sha,
                    "display": ref_label,
                    "source": "git_sha",
                })
    elif cl_ver := read_changelog_latest_version(base):
        info.update({
            "version": cl_ver,
            "display": f"{cl_ver} (changelog)",
            "source": "changelog",
        })

    if can_cache and stat_key is not None:
        if len(_VERSION_CACHE) > 32:
            _VERSION_CACHE.clear()
        _VERSION_CACHE[cache_id] = (stat_key, dict(info))
    return info


def runtime_version_display(
    root: Optional[str | Path] = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
    use_cache: bool = True,
) -> str:
    return str(detect_runtime_version(root, runner=runner, use_cache=use_cache).get("display") or "unknown")


def read_tag_notes(
    repo: str | Path,
    tag: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """读取 tag 的 annotated message；若为轻量 tag 则回退读取 CHANGELOG.md。"""
    base = Path(repo).expanduser().resolve()
    res = git(base, "tag", "-l", "--format=%(contents)", tag, timeout=10, runner=runner)
    txt = (res.stdout or "").strip() if res.returncode == 0 else ""
    return txt or read_changelog_section(base, tag)


def extract_release_summary(notes: str, *, max_lines: int = 8, max_chars: int = 560) -> str:
    """从发版说明提炼适合飞书升级通知的简短更新要点，跳过元信息章节。"""
    if not (raw := (notes or "").strip()):
        return ""
    section = ""
    skip_section = False
    bullets: list[str] = []
    fallback: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("# "):
            continue
        if s.startswith("## ") or s.startswith("### "):
            heading = s.lstrip("#").strip()
            section = heading
            skip_section = heading in _META_SECTIONS
            continue
        if skip_section:
            continue
        if s.startswith(("- ", "* ")):
            item = s[2:].strip()
            if not item:
                continue
            prefix = f"[{section}] " if section and section not in ("更新说明", "变更") else ""
            entry = f"- {prefix}{item}"
            bullets.append(entry)
        elif not s.startswith("```"):
            fallback.append(s)

    chosen = bullets or fallback
    if not chosen:
        return ""
    out: list[str] = []
    total = 0
    for idx, line in enumerate(chosen):
        if len(out) >= max_lines:
            remaining = len(chosen) - idx
            if remaining > 0:
                out.append(f"- ……（另有 {remaining} 项，详见 CHANGELOG.md）")
            break
        trimmed = line if len(line) <= 140 else (line[:137].rstrip() + "...")
        if out and total + len(trimmed) + 1 > max_chars:
            remaining = len(chosen) - idx
            if remaining > 0:
                out.append(f"- ……（另有 {remaining} 项，详见 CHANGELOG.md）")
            break
        out.append(trimmed)
        total += len(trimmed) + 1
    return "\n".join(out)


def _lark_cli_candidates() -> tuple[str, ...]:
    nvm = sorted((Path.home() / ".nvm/versions/node").glob("*/bin/lark-cli"), reverse=True)
    return tuple(str(p) for p in nvm)


def send_feishu_private_markdown(
    runtime: str | Path,
    markdown: str,
    idempotency_key: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
    timeout: int = 30,
) -> dict[str, Any]:
    """通过飞书桥已记录的私聊 chat_id 向用户发送 Markdown 通知；未接入飞书时静默跳过。"""
    rt = Path(runtime).expanduser().resolve()
    feishu_state = rt / "state" / "feishu-bridge.json"
    sec = read_json_dict(feishu_state, strict=False).get("secretary")
    cid = str(sec.get("chat_id") or "").strip() if isinstance(sec, dict) else ""
    if not cid:
        return {"sent": False, "skipped": True, "reason": "no_feishu_chat"}
    lark_bin = find_executable("lark-cli", extra_paths=_lark_cli_candidates())
    if not lark_bin:
        return {"sent": False, "skipped": True, "reason": "lark_cli_missing"}
    cmd = [
        lark_bin, "im", "+messages-send",
        "--chat-id", cid,
        "--markdown", "-",
        "--idempotency-key", (idempotency_key or "hwf-notify")[:50],
        "--as", "bot",
    ]
    try:
        res = run_cmd(cmd, timeout=timeout, input_text=markdown, runner=runner)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"sent": False, "skipped": False, "chat_id": cid, "error": str(exc)[:200]}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:200]
        return {"sent": False, "skipped": False, "chat_id": cid, "error": err}
    raw_out = (res.stdout or "").strip()
    if raw_out:
        try:
            payload = json.loads(raw_out)
            if isinstance(payload, dict) and payload.get("ok") is False:
                return {"sent": False, "skipped": False, "chat_id": cid, "error": str(payload.get("error") or "ok=false")[:200]}
        except ValueError:
            pass
    return {"sent": True, "skipped": False, "chat_id": cid}


__all__ = [
    "SEMVER_TAG_RE",
    "detect_runtime_version",
    "extract_release_summary",
    "normalize_semver",
    "parse_semver",
    "pick_latest_semver_tag",
    "read_changelog_latest_version",
    "read_changelog_section",
    "read_tag_notes",
    "runtime_version_display",
    "send_feishu_private_markdown",
]
