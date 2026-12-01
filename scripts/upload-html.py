#!/usr/bin/env python3
"""将单文件 HTML 报告上传至独立托管服务并回读核验 SHA-256，返回浏览器可直开链接。

    python3 ~/.hwf/scripts/upload-html.py create --file <报告.html> [--name <显示名.html>] [--skip-readback]
    python3 ~/.hwf/scripts/upload-html.py check --url <直开URL> [--file <本地原文件.html>]

配置读取优先级：命令行参数 > 环境变量 > ~/.hwf/gitlab-inbox.local.json 中的 html_reports 段：
  - base_url / HWF_HTML_REPORT_BASE_URL（如 http://101.47.129.106）
  - upload_token / HWF_HTML_REPORT_UPLOAD_TOKEN（独立上传口令，支持 keychain 兜底）
  - view_username / HWF_HTML_REPORT_VIEW_USER（可选：Caddy Basic Auth 查看账号，供回读校验）
  - view_password / HWF_HTML_REPORT_VIEW_PASS（可选：Caddy Basic Auth 查看密码，供回读校验）

成功时 stdout 输出一行 JSON（ok、url、path、filename、bytes、sha256、readback_verified）；
失败时 stdout 输出一行 JSON（ok=false、stage、error），退出码 1；参数错误退出码 2。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping, Optional, Sequence
import urllib.error
import urllib.request

DEFAULT_CONFIG_PATH = Path.home() / ".hwf" / "gitlab-inbox.local.json"
ALLOWED_EXTENSIONS = frozenset({".html", ".htm"})
DEFAULT_MAX_MB = 10.0
DEFAULT_TIMEOUT_S = 30.0


class HtmlUploadError(RuntimeError):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_keychain_password(service: str, account: str) -> str:
    """按需从 macOS 钥匙串读取上传口令或查看密码，未命中时返回空串。"""
    if not service or not account:
        return ""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


def load_html_report_settings(
    *,
    config_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    base_url: str = "",
    upload_token: str = "",
    view_username: str = "",
    view_password: str = "",
) -> dict[str, str]:
    """合并本地配置、环境变量与命令行显式参数，返回脱敏前的连接设置。"""
    env_map = os.environ if env is None else env
    cfg_file = config_path if config_path is not None else DEFAULT_CONFIG_PATH
    section: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("html_reports"), dict):
                section = dict(raw["html_reports"])
        except (OSError, ValueError):
            section = {}

    def _pick(explicit: str, env_key: str, cfg_key: str, kc_key: str = "") -> str:
        if explicit.strip():
            return explicit.strip()
        if str(env_map.get(env_key) or "").strip():
            return str(env_map.get(env_key) or "").strip()
        val = str(section.get(cfg_key) or "").strip()
        if val:
            return val
        if kc_key and isinstance(section.get(kc_key), dict):
            kc = section[kc_key]
            return _read_keychain_password(str(kc.get("service") or ""), str(kc.get("account") or ""))
        return ""

    return {
        "base_url": _pick(base_url, "HWF_HTML_REPORT_BASE_URL", "base_url").rstrip("/"),
        "upload_token": _pick(upload_token, "HWF_HTML_REPORT_UPLOAD_TOKEN", "upload_token", "upload_token_keychain"),
        "view_username": _pick(view_username, "HWF_HTML_REPORT_VIEW_USER", "view_username"),
        "view_password": _pick(view_password, "HWF_HTML_REPORT_VIEW_PASS", "view_password", "view_password_keychain"),
    }


def validate_local_html(file: Path, max_mb: float) -> tuple[bytes, str]:
    if not file.is_file():
        raise HtmlUploadError("file", f"HTML file does not exist: {file}")
    ext = file.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HtmlUploadError("format", f"Unsupported extension {ext!r} ({file.name}); expected .html or .htm")
    data = file.read_bytes()
    if not data.strip():
        raise HtmlUploadError("file", f"HTML file is empty: {file}")
    max_bytes = int(max_mb * 1024 * 1024)
    if len(data) > max_bytes:
        actual_mb = round(len(data) / (1024 * 1024), 2)
        raise HtmlUploadError("size", f"HTML file is {actual_mb} MB, exceeding limit {max_mb:g} MB: {file.name}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HtmlUploadError("encoding", f"HTML file is not valid UTF-8: {file}") from exc
    return data, text


def _build_basic_auth_header(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def verify_remote_html(
    url: str,
    *,
    expected_sha256: Optional[str] = None,
    view_username: str = "",
    view_password: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """HTTP GET 回读线上 HTML 链接并校验字节流 SHA-256；绝不在报错中输出密码。"""
    headers: dict[str, str] = {"Accept": "text/html,*/*"}
    if view_username or view_password:
        headers["Authorization"] = _build_basic_auth_header(view_username, view_password)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise HtmlUploadError(
                "readback",
                f"HTTP 401 reading {url}; configure html_reports.view_username/view_password or pass --view-user/--view-pass",
            ) from exc
        raise HtmlUploadError("readback", f"HTTP {exc.code} reading {url}") from exc
    except urllib.error.URLError as exc:
        raise HtmlUploadError("readback", f"Network error reading {url}: {exc.reason}") from exc

    if status != 200 or not body:
        raise HtmlUploadError("readback", f"Unexpected HTTP {status} or empty body from {url}")

    online_digest = sha256_bytes(body)
    if expected_sha256 is not None and online_digest != expected_sha256:
        raise HtmlUploadError(
            "readback",
            f"SHA-256 mismatch for {url}: online {online_digest} != local {expected_sha256}",
        )
    return {
        "ok": True,
        "url": url,
        "bytes": len(body),
        "sha256": online_digest,
        "readback_verified": True,
    }


def upload_html_file(
    file: Path,
    *,
    settings: Mapping[str, str],
    display_name: Optional[str] = None,
    max_mb: float = DEFAULT_MAX_MB,
    skip_readback: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """上传单文件 HTML 并默认执行 HTTP 回读核验。"""
    base_url = str(settings.get("base_url") or "").strip().rstrip("/")
    upload_token = str(settings.get("upload_token") or "").strip()
    if not base_url:
        raise HtmlUploadError(
            "config",
            "Missing html_reports.base_url (configure ~/.hwf/gitlab-inbox.local.json or HWF_HTML_REPORT_BASE_URL)",
        )
    if not upload_token:
        raise HtmlUploadError(
            "config",
            "Missing html_reports.upload_token (configure ~/.hwf/gitlab-inbox.local.json or HWF_HTML_REPORT_UPLOAD_TOKEN)",
        )

    raw_bytes, html_text = validate_local_html(file, max_mb=max_mb)
    local_sha = sha256_bytes(raw_bytes)
    target_name = (display_name or file.name).strip() or file.name

    endpoint = f"{base_url}/api/shared-reports"
    payload = json.dumps({"filename": target_name, "content": html_text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {upload_token}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:200]
        except OSError:
            detail = ""
        raise HtmlUploadError("upload", f"HTTP {exc.code} uploading to {endpoint}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise HtmlUploadError("upload", f"Network error uploading to {endpoint}: {exc.reason}") from exc

    try:
        resp_obj = json.loads(resp_raw)
    except ValueError as exc:
        raise HtmlUploadError("upload", f"Invalid JSON response from {endpoint}") from exc
    if not isinstance(resp_obj, dict) or not resp_obj.get("ok"):
        raise HtmlUploadError("upload", f"Upload rejected by server: {resp_obj}")

    rel_path = str(resp_obj.get("path") or "").strip()
    full_url = str(resp_obj.get("url") or "").strip() or (f"{base_url}{rel_path}" if rel_path else "")
    server_sha = str(resp_obj.get("sha256") or "").strip()
    if not full_url:
        raise HtmlUploadError("upload", "Server response missing report url/path")
    if server_sha and server_sha != local_sha:
        raise HtmlUploadError("upload", f"Server SHA-256 {server_sha} != local {local_sha}")

    readback_verified = False
    if not skip_readback:
        verify_remote_html(
            full_url,
            expected_sha256=local_sha,
            view_username=str(settings.get("view_username") or ""),
            view_password=str(settings.get("view_password") or ""),
            timeout_s=timeout_s,
        )
        readback_verified = True

    return {
        "ok": True,
        "url": full_url,
        "path": rel_path,
        "filename": str(resp_obj.get("filename") or target_name),
        "bytes": len(raw_bytes),
        "sha256": local_sha,
        "readback_verified": readback_verified,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="上传单文件 HTML 报告至托管服务并回读核验 SHA-256")
    parser.add_argument("--config", type=Path, default=None, help="本地配置文件路径（默认 ~/.hwf/gitlab-inbox.local.json）")
    parser.add_argument("--base-url", default="", help="托管服务基地址（如 http://101.47.129.106）")
    parser.add_argument("--upload-token", default="", help="独立上传口令")
    parser.add_argument("--view-user", default="", help="Caddy Basic Auth 查看账号（供回读校验）")
    parser.add_argument("--view-pass", default="", help="Caddy Basic Auth 查看密码（供回读校验）")

    sub = parser.add_subparsers(dest="command", required=True)
    p_create = sub.add_parser("create", help="上传本地 HTML 报告并回读校验 SHA-256")
    p_create.add_argument("--file", required=True, type=Path, help="本地 .html / .htm 文件路径")
    p_create.add_argument("--name", default=None, help="可选：线上显示文件名（须以 .html/.htm 结尾）")
    p_create.add_argument("--max-mb", type=float, default=DEFAULT_MAX_MB, help=f"单文件体积上限 MB（默认 {DEFAULT_MAX_MB:g}）")
    p_create.add_argument("--skip-readback", action="store_true", help="跳过上传后的 HTTP GET 回读校验")

    p_check = sub.add_parser("check", help="回读校验已有 HTML 报告链接可访问，可选与本地文件核对 SHA-256")
    p_check.add_argument("--url", required=True, help="已上传的完整直开 URL")
    p_check.add_argument("--file", type=Path, default=None, help="可选：本地原文件，核对线上与本地 SHA-256 一致")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_html_report_settings(
        config_path=args.config,
        base_url=args.base_url,
        upload_token=args.upload_token,
        view_username=args.view_user,
        view_password=args.view_pass,
    )
    try:
        if args.command == "create":
            result = upload_html_file(
                args.file,
                settings=settings,
                display_name=args.name,
                max_mb=args.max_mb,
                skip_readback=bool(args.skip_readback),
            )
        else:
            expected: Optional[str] = None
            if args.file is not None:
                if not args.file.is_file():
                    raise HtmlUploadError("file", f"Local file does not exist: {args.file}")
                expected = sha256_bytes(args.file.read_bytes())
            result = verify_remote_html(
                args.url,
                expected_sha256=expected,
                view_username=settings["view_username"],
                view_password=settings["view_password"],
            )
    except HtmlUploadError as exc:
        print(json.dumps({"ok": False, "stage": exc.stage, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
