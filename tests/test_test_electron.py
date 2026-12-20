"""聚焦验证 Electron 测试助手：.app 解析、独立资料与 CDP 启动/清理、OAuth 链接隔离接力与脱敏。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "test_electron", Path(__file__).resolve().parents[1] / "scripts/test-electron.py"
)
assert SPEC is not None and SPEC.loader is not None
TE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TE
SPEC.loader.exec_module(TE)


class TestElectronUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def test_resolve_app_binary_reads_info_plist(self) -> None:
        app = self.tmp / "LOOK.app"
        exe = app / "Contents/MacOS/LOOKBin"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "LOOKBin"}))
        self.assertEqual(TE.resolve_app_binary(app), exe.resolve())

    def test_launch_and_stop_with_real_cdp_http_probe(self) -> None:
        # 用一个真实子进程启动本地 HTTP /json/list，端到端验证 launch 传参、状态落盘与 stop 清理进程树
        fake_electron = self.tmp / "fake_electron.py"
        args_dump = self.tmp / "received-args.json"
        fake_electron.write_text(
            "import http.server, json, os, sys, time\n"
            f"open({str(args_dump)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env_oauth': os.environ.get('LOOK_TEST_OAUTH_URL_FILE', '')}}))\n"
            "port = int([a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--remote-debugging-port=')][0])\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        body = json.dumps([{'type': 'page', 'title': 'LOOK', 'url': 'http://localhost:3160/#/', 'webSocketDebuggerUrl': f'ws://127.0.0.1:{port}/devtools/page/1'}]).encode()\n"
            "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
            "    def log_message(self, *a): pass\n"
            "http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
            encoding="utf-8",
        )
        out_dir = self.tmp / "evidence"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = TE.main(["launch", "--out", str(out_dir), "--ready-timeout", "10", "--", sys.executable, str(fake_electron)])
        self.assertEqual(rc, 0, buf.getvalue())
        res = json.loads(buf.getvalue())
        self.assertTrue(res["ok"])
        self.assertTrue(Path(res["profile_dir"]).is_dir())
        self.assertTrue(res["cdp_port"] > 0)
        received = json.loads(args_dump.read_text(encoding="utf-8"))
        self.assertTrue(any(a.startswith("--remote-debugging-port=") for a in received["argv"]))
        self.assertTrue(any(a.startswith("--user-data-dir=") for a in received["argv"]))
        self.assertTrue(any(a.startswith("--oauth-url-file=") for a in received["argv"]))
        self.assertEqual(received["env_oauth"], res["oauth_url_file"])

        stop_buf = io.StringIO()
        with contextlib.redirect_stdout(stop_buf):
            rc_stop = TE.main(["stop", "--out", str(out_dir)])
        self.assertEqual(rc_stop, 0, stop_buf.getvalue())
        self.assertFalse(Path(res["profile_dir"]).exists())
        self.assertFalse(Path(res["state_file"]).exists())

    def test_oauth_handoff_consumes_url_file_masks_account_and_blocks_prod_clear_origin(self) -> None:
        out_dir = self.tmp / "oauth-out"
        out_dir.mkdir()
        url_file = out_dir / "oauth-url.txt"
        url_file.write_text("https://app.develop.lookai.app/oauth/authorize?client_id=lookai-desktop&request_uri=urn:secret\n", encoding="utf-8")
        secrets_md = self.tmp / "accounts.md"
        secrets_md.write_text("- 国际版邮箱：intl_test@example.com\n- 国际版密码：Sup3rPwd!99\n", encoding="utf-8")

        captured = {}
        def fake_run(argv, **kw):
            captured["argv"] = argv
            captured["input"] = kw.get("input", "")
            # 模拟真实 ego-browser nodejs 把 JSON 输出写到 stderr 并附带 ready 摘要行
            return subprocess.CompletedProcess(
                argv, 0, "",
                json.dumps({"ok": True, "space_id": "9", "space_name": "i26-oauth", "page_label": "p1",
                            "callback_completed": True, "final_url": "https://app.develop.lookai.app/oauth/desktop-complete"})
                + '\n[9 "i26-oauth" ready: p1 "LOOK"]\n',
            )

        buf = io.StringIO()
        with (
            patch.dict(TE.os.environ, {"HWF_TEST_ACCOUNT": "intl_test@example.com", "HWF_TEST_ACCOUNTS_FILE": str(secrets_md)}),
            patch.object(TE.subprocess, "run", side_effect=fake_run),
            contextlib.redirect_stdout(buf),
        ):
            rc = TE.main(["oauth-handoff", "--oauth-url-file", str(url_file), "--out", str(out_dir), "--space-name", "i26-oauth", "--clear-origin"])
        self.assertEqual(rc, 0, buf.getvalue())
        res = json.loads(buf.getvalue())
        self.assertTrue(res["callback_completed"])
        self.assertEqual(res["account"], "in***@example.com")
        self.assertNotIn("Sup3rPwd!99", buf.getvalue())
        self.assertNotIn("intl_test@example.com", buf.getvalue())
        self.assertFalse(url_file.exists())

        # 生产域名禁止 --clear-origin
        url_file.write_text("https://app.lookfashion.ai/oauth/authorize?x=1\n", encoding="utf-8")
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(err_buf):
            rc_prod = TE.main(["oauth-handoff", "--oauth-url-file", str(url_file), "--out", str(out_dir), "--clear-origin"])
        self.assertEqual(rc_prod, 1)
        self.assertEqual(json.loads(err_buf.getvalue())["stage"], "clear-origin")


if __name__ == "__main__":
    unittest.main()
