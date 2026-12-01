"""验证本机 HTML 报告上传脚本：配置读取、Bearer 上传、Basic Auth 回读核验与脱敏防呆。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from typing import Any
import unittest

SPEC = importlib.util.spec_from_file_location(
    "upload_html", Path(__file__).resolve().parents[1] / "scripts/upload-html.py"
)
assert SPEC is not None and SPEC.loader is not None
UH = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = UH
SPEC.loader.exec_module(UH)


def _start_fake_host(
    *,
    upload_token: str = "up-secret",
    view_user: str = "team",
    view_pass: str = "view-pass",
    tamper_readback: bool = False,
) -> tuple[ThreadingHTTPServer, str]:
    storage: dict[str, bytes] = {}
    expected_basic = "Basic " + base64.b64encode(f"{view_user}:{view_pass}".encode("utf-8")).decode("ascii")

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/shared-reports":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("Authorization") != f"Bearer {upload_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"ok": false, "error": "Unauthorized"}')
                return
            length = int(self.headers.get("Content-Length") or "0")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            filename = str(payload["filename"])
            raw = str(payload["content"]).encode("utf-8")
            tok = secrets.token_hex(8)
            rel_path = f"/r/{tok}/{filename}"
            storage[rel_path] = raw
            body = json.dumps(
                {
                    "ok": True,
                    "token": tok,
                    "filename": filename,
                    "path": rel_path,
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            ).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("Authorization") != expected_basic:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Reports"')
                self.end_headers()
                return
            raw = storage.get(self.path)
            if raw is None:
                self.send_response(404)
                self.end_headers()
                return
            out = (raw + b"<!--tampered-->") if tamper_readback else raw
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class UploadHtmlTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.html_file = self.tmp / "report-demo.html"
        self.html_body = "<!doctype html><html><body><h1>中文报告</h1></body></html>"
        self.html_file.write_text(self.html_body, encoding="utf-8")
        self.html_sha = hashlib.sha256(self.html_body.encode("utf-8")).hexdigest()

    def _run_cli(self, *args: str) -> tuple[int, dict[str, Any], str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = UH.main(list(args))
        raw = out.getvalue()
        return code, json.loads(raw), raw

    def test_create_and_check_with_local_config_and_basic_auth(self) -> None:
        srv, base = _start_fake_host()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        cfg_file = self.tmp / "gitlab-inbox.local.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "html_reports": {
                        "base_url": base,
                        "upload_token": "up-secret",
                        "view_username": "team",
                        "view_password": "view-pass",
                    }
                }
            ),
            encoding="utf-8",
        )

        code, res, raw_out = self._run_cli("--config", str(cfg_file), "create", "--file", str(self.html_file))
        self.assertEqual(code, 0, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["readback_verified"])
        self.assertEqual(res["sha256"], self.html_sha)
        self.assertTrue(res["url"].startswith(f"{base}/r/"))
        # 绝不向 stdout 泄露上传口令或查看密码
        self.assertNotIn("up-secret", raw_out)
        self.assertNotIn("view-pass", raw_out)

        code2, res2, _ = self._run_cli(
            "--config", str(cfg_file), "check", "--url", res["url"], "--file", str(self.html_file)
        )
        self.assertEqual(code2, 0, res2)
        self.assertEqual(res2["sha256"], self.html_sha)

    def test_readback_detects_missing_basic_auth_and_tampering(self) -> None:
        srv, base = _start_fake_host()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        # 未提供 Basic Auth 查看密码时，回读应报 401
        code, res, _ = self._run_cli(
            "--base-url", base, "--upload-token", "up-secret", "create", "--file", str(self.html_file)
        )
        self.assertEqual(code, 1)
        self.assertEqual(res["stage"], "readback")
        self.assertIn("401", res["error"])

        # 远端内容被篡改时，SHA-256 核验应拦截
        srv_bad, base_bad = _start_fake_host(tamper_readback=True)
        self.addCleanup(srv_bad.shutdown)
        self.addCleanup(srv_bad.server_close)
        code_bad, res_bad, _ = self._run_cli(
            "--base-url", base_bad,
            "--upload-token", "up-secret",
            "--view-user", "team",
            "--view-pass", "view-pass",
            "create", "--file", str(self.html_file),
        )
        self.assertEqual(code_bad, 1)
        self.assertEqual(res_bad["stage"], "readback")
        self.assertIn("SHA-256 mismatch", res_bad["error"])

    def test_rejects_non_html_file(self) -> None:
        md = self.tmp / "notes.md"
        md.write_text("# hi", encoding="utf-8")
        code, res, _ = self._run_cli(
            "--base-url", "http://127.0.0.1:9", "--upload-token", "tok", "create", "--file", str(md)
        )
        self.assertEqual(code, 1)
        self.assertEqual(res["stage"], "format")


if __name__ == "__main__":
    unittest.main()
