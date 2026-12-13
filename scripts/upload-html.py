#!/usr/bin/env python3
"""将单文件 HTML 报告上传至独立托管服务并回读核验 SHA-256，返回浏览器直开链接。"""

import argparse, base64, json, os, sys, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hwf_core.cli import run_stage_cli
from hwf_core.io import read_json_dict, read_keychain, sha256_bytes
from hwf_core.proc import StageError

DEFAULT_CONFIG_PATH = Path.home() / ".hwf" / "gitlab-inbox.local.json"
ALLOWED_EXTENSIONS, DEFAULT_MAX_MB, DEFAULT_TIMEOUT_S = frozenset({".html", ".htm"}), 10.0, 30.0


_s = lambda v: str(v or "").strip()


class HtmlUploadError(StageError):
    pass


def _req(cond, stage, msg):
    if not cond:
        raise HtmlUploadError(stage, msg)


def _http(url, *, method="GET", headers=(), data=None, timeout=DEFAULT_TIMEOUT_S):
    req = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def load_html_report_settings(*, config_path=None, env=None, base_url="", upload_token="",
                              view_username="", view_password=""):
    em, raw = (os.environ if env is None else env), read_json_dict(config_path or DEFAULT_CONFIG_PATH)
    sec = raw.get("html_reports") if isinstance(raw.get("html_reports"), dict) else {}

    def pick(exp, ek, ck, kck=""):
        v = exp.strip() or _s(em.get(f"HWF_HTML_REPORT_{ek}")) or _s(sec.get(ck))
        if not v and kck and isinstance(kc := sec.get(kck), dict):
            v = read_keychain(_s(kc.get("service")), account=_s(kc.get("account"))) or ""
        return v

    return {
        "base_url": pick(base_url, "BASE_URL", "base_url").rstrip("/"),
        "upload_token": pick(upload_token, "UPLOAD_TOKEN", "upload_token", "upload_token_keychain"),
        "view_username": pick(view_username, "VIEW_USER", "view_username"),
        "view_password": pick(view_password, "VIEW_PASS", "view_password", "view_password_keychain"),
    }


def validate_local_html(file, max_mb):
    _req(file.is_file(), "file", f"Missing: {file}")
    _req((ext := file.suffix.lower()) in ALLOWED_EXTENSIONS, "format", f"Bad ext {ext!r}")
    data = file.read_bytes()
    _req(data.strip(), "file", f"Empty: {file}")
    _req(len(data) <= int(max_mb * 1024 * 1024), "size", f">{max_mb:g} MB")
    try:
        return data, data.decode()
    except UnicodeDecodeError as exc:
        raise HtmlUploadError("encoding", f"Bad UTF-8: {file}") from exc


def verify_remote_html(url, *, expected_sha256=None, view_username="", view_password="", timeout_s=DEFAULT_TIMEOUT_S):
    hdrs = {"Accept": "text/html,*/*"}
    if view_username or view_password:
        hdrs["Authorization"] = "Basic " + base64.b64encode(f"{view_username}:{view_password}".encode()).decode()
    try:
        st, body = _http(url, headers=hdrs, timeout=timeout_s)
    except urllib.error.URLError as exc:
        raise HtmlUploadError("readback", f"Net: {exc.reason}") from exc
    _req(st == 200 and body, "readback", f"HTTP {st} {url}")
    dig = sha256_bytes(body)
    _req(expected_sha256 is None or dig == expected_sha256, "readback", f"SHA-256 mismatch: {dig}")
    return {"ok": True, "url": url, "bytes": len(body), "sha256": dig, "readback_verified": True}


def upload_html_file(file, *, settings, display_name=None, max_mb=DEFAULT_MAX_MB,
                     skip_readback=False, timeout_s=DEFAULT_TIMEOUT_S):
    base, tok = _s(settings.get("base_url")).rstrip("/"), _s(settings.get("upload_token"))
    _req(base and tok, "config", f"Missing {'base_url' if not base else 'upload_token'}")
    raw, html = validate_local_html(file, max_mb=max_mb)
    sha, name = sha256_bytes(raw), (display_name or file.name).strip() or file.name
    pay = json.dumps({"filename": name, "content": html}, ensure_ascii=False).encode()
    hdrs = {"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {tok}"}
    try:
        st, body = _http(f"{base}/api/shared-reports", method="POST", data=pay, timeout=timeout_s, headers=hdrs)
    except urllib.error.URLError as exc:
        raise HtmlUploadError("upload", f"Net: {exc.reason}") from exc
    _req(st < 400, "upload", f"HTTP {st}: {body.decode(errors='replace').strip()[:200]}")
    try:
        obj = json.loads(body.decode())
    except ValueError as exc:
        raise HtmlUploadError("upload", "Bad JSON") from exc
    _req(isinstance(obj, dict) and obj.get("ok"), "upload", f"Rejected: {obj}")
    rel, ssha = _s(obj.get("path")), _s(obj.get("sha256"))
    url = _s(obj.get("url")) or (f"{base}{rel}" if rel else "")
    _req(url and (not ssha or ssha == sha), "upload", f"SHA-256 mismatch: {ssha}" if url else "No url")
    if not skip_readback:
        verify_remote_html(url, expected_sha256=sha, view_username=_s(settings.get("view_username")),
                           view_password=_s(settings.get("view_password")), timeout_s=timeout_s)
    return {"ok": True, "url": url, "path": rel, "filename": _s(obj.get("filename")) or name,
            "bytes": len(raw), "sha256": sha, "readback_verified": not skip_readback}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path)
    for flag in ("--base-url", "--upload-token", "--view-user", "--view-pass"):
        p.add_argument(flag, default="")
    sub = p.add_subparsers(dest="command", required=True)
    c, k = sub.add_parser("create"), sub.add_parser("check")
    for sp, fl, kw in ((c, "--file", {"required": True, "type": Path}), (c, "--name", {}),
                       (c, "--max-mb", {"type": float, "default": DEFAULT_MAX_MB}),
                       (c, "--skip-readback", {"action": "store_true"}),
                       (k, "--url", {"required": True}), (k, "--file", {"type": Path})):
        sp.add_argument(fl, **kw)
    a = p.parse_args(argv)
    cfg = load_html_report_settings(config_path=a.config, base_url=a.base_url, upload_token=a.upload_token,
                                    view_username=a.view_user, view_password=a.view_pass)

    def _run():
        if a.command == "create":
            return upload_html_file(a.file, settings=cfg, display_name=a.name,
                                    max_mb=a.max_mb, skip_readback=bool(a.skip_readback))
        _req(a.file is None or a.file.is_file(), "file", f"Missing: {a.file}")
        exp = sha256_bytes(a.file.read_bytes()) if a.file else None
        return verify_remote_html(a.url, expected_sha256=exp, view_username=cfg["view_username"],
                                  view_password=cfg["view_password"])

    return run_stage_cli(_run, stage_error_cls=HtmlUploadError)


if __name__ == "__main__":
    sys.exit(main())
