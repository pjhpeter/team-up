"""聚焦验证统一录屏工具：仓库根目录护栏、子进程树展开、ego 采样脚本安全暂停逻辑与原生帧合成校验。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import unittest

SPEC = importlib.util.spec_from_file_location(
    "test_record", Path(__file__).resolve().parents[1] / "scripts/test-record.py"
)
assert SPEC is not None and SPEC.loader is not None
TR = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TR
SPEC.loader.exec_module(TR)


class TestRecordUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_validate_out_path_rejects_non_mp4_and_unignored_repo_paths(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / ".gitignore").write_text(".hwf/tmp/\n.tmp/\n", encoding="utf-8")

        with self.assertRaises(TR.RecordError) as e_ext:
            TR.validate_out_path(repo / ".hwf/tmp/t1/testing/r1/a.mov")
        self.assertEqual(e_ext.exception.stage, "out-path")

        # 严禁在仓库根或未忽略的 testing/ 顶层目录写录屏产物
        with self.assertRaises(TR.RecordError) as e_root:
            TR.validate_out_path(repo / "a.mp4")
        self.assertEqual(e_root.exception.stage, "out-path")

        with self.assertRaises(TR.RecordError) as e_unignored:
            TR.validate_out_path(repo / "testing/r1/a.mp4")
        self.assertEqual(e_unignored.exception.stage, "out-path")

        allowed = TR.validate_out_path(repo / ".hwf/tmp/t1/testing/r1/a.mp4")
        self.assertTrue(str(allowed).endswith(".hwf/tmp/t1/testing/r1/a.mp4"))

    def test_process_tree_pids_expands_children(self) -> None:
        def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            assert argv[:2] == ["ps", "-axo"]
            table = "  100   1\n  200 100\n  205 100\n  310 200\n  999   1\n"
            return subprocess.CompletedProcess(argv, 0, table, "")

        self.assertEqual(TR.process_tree_pids(100, run=fake_run), [100, 200, 205, 310])

    def test_windows_requires_pid_or_app_filter(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = TR.main(["windows"])
        res = json.loads(out.getvalue())
        self.assertEqual((code, res["ok"], res["stage"]), (1, False, "args"))

    def test_ego_sampler_js_uses_page_screenshot_and_skips_non_agent_ownership(self) -> None:
        js = TR.build_ego_sampler_js(
            space_id=12,
            page_label="",
            frames_dir=self.tmp / "frames",
            manifest_path=self.tmp / "manifest.jsonl",
            ready_path=self.tmp / "ready.json",
            stop_path=self.tmp / "stop",
            interval_ms=250,
            max_duration_ms=30_000,
        )
        # 必须走官方 page.screenshot 而非 page.cdp，且切人工接管时暂停抓帧
        self.assertIn("page.screenshot(", js)
        self.assertNotIn("page.cdp(", js)
        self.assertIn('spaceEntry.ownership !== "agent"', js)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc") is not None, "macOS AVFoundation encoder test")
    def test_encode_frames_and_verify_real_mp4(self) -> None:
        helper = TR.ensure_helper_binary()
        # 构造两张真实 320x200 PNG 帧，核验 encode-frames 合成与 AVFoundation 解码校验完整闭环
        frame_a = self.tmp / "f0.png"
        frame_b = self.tmp / "f1.png"
        import struct
        import zlib

        def make_png(rgb: tuple[int, int, int]) -> bytes:
            w, h = 320, 200
            raw_rows = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

            def chunk(tag: bytes, body: bytes) -> bytes:
                return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw_rows)) + chunk(b"IEND", b"")

        frame_a.write_bytes(make_png((30, 120, 220)))
        frame_b.write_bytes(make_png((40, 180, 90)))
        manifest = self.tmp / "manifest.jsonl"
        manifest.write_text(
            json.dumps({"path": str(frame_a), "ms": 0}) + "\n" + json.dumps({"path": str(frame_b), "ms": 600}) + "\n",
            encoding="utf-8",
        )
        out_mp4 = self.tmp / "encoded.mp4"
        enc = subprocess.run(
            [str(helper), "encode-frames", "--manifest", str(manifest), "--out", str(out_mp4)],
            capture_output=True,
            text=True,
            check=True,
        )
        enc_json = json.loads(enc.stdout.strip())
        self.assertTrue(enc_json["ok"])
        self.assertEqual((enc_json["width"], enc_json["height"]), (320, 200))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = TR.main(["verify", "--file", str(out_mp4)])
        ver = json.loads(out.getvalue())
        self.assertEqual(code, 0, ver)
        self.assertGreaterEqual(ver["duration_s"], 1.0)
        self.assertEqual((ver["width"], ver["height"]), (320, 200))

    def test_cdp_mode_requires_cdp_port_or_url_and_captures_frames_over_websocket(self) -> None:
        import base64
        import hashlib
        import socket
        import struct
        import threading
        import zlib

        # 缺少 --cdp-port/--cdp-url 时参数报错
        repo = self.tmp / "repo-cdp"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / ".gitignore").write_text(".hwf/\n", encoding="utf-8")
        out_missing = io.StringIO()
        with contextlib.redirect_stdout(out_missing):
            rc = TR.main(["start", "--mode", "cdp", "--out", str(repo / ".hwf/a.mp4")])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out_missing.getvalue())["stage"], "args")

        # 启动真实本地回环 HTTP + RFC6455 WebSocket 模拟 CDP 服务验证无依赖抓帧
        raw_rows = b"".join(b"\x00" + bytes((10, 80, 160)) * 32 for _ in range(24))
        def chunk(tag: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
        png_b64 = base64.b64encode(
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 24, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw_rows))
            + chunk(b"IEND", b"")
        ).decode("ascii")

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(5)
        stop_srv = threading.Event()

        def handle_conn(conn: socket.socket) -> None:
            with conn:
                conn.settimeout(3.0)
                data = b""
                while b"\r\n\r\n" not in data:
                    more = conn.recv(4096)
                    if not more:
                        return
                    data += more
                head = data.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
                first = head.split("\r\n", 1)[0]
                if first.startswith("GET /json/list "):
                    body = json.dumps([{
                        "type": "page", "title": "LOOK", "url": "http://localhost:3160/#/",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/1",
                    }]).encode("utf-8")
                    conn.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                    return
                headers = {k.strip().lower(): v.strip() for ln in head.split("\r\n")[1:] if ":" in ln for k, v in (ln.split(":", 1),)}
                acc = base64.b64encode(
                    hashlib.sha1((headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode("ascii")
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode()
                )
                buf = bytearray(data.split(b"\r\n\r\n", 1)[1])
                def read_exact(n: int) -> bytes:
                    while len(buf) < n:
                        more = conn.recv(4096)
                        if not more:
                            raise EOFError()
                        buf.extend(more)
                    res = bytes(buf[:n])
                    del buf[:n]
                    return res
                while not stop_srv.is_set():
                    try:
                        b0, b1 = read_exact(2)
                    except (EOFError, OSError):
                        break
                    op = b0 & 0x0F
                    ln = b1 & 0x7F
                    if ln == 126:
                        ln = struct.unpack("!H", read_exact(2))[0]
                    elif ln == 127:
                        ln = struct.unpack("!Q", read_exact(8))[0]
                    mask = read_exact(4) if (b1 & 0x80) else b""
                    payload = read_exact(ln)
                    if mask:
                        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
                    if op == 0x8:
                        break
                    req = json.loads(payload.decode("utf-8"))
                    reply = json.dumps({"id": req["id"], "result": {"data": png_b64}}).encode("utf-8")
                    hdr = bytearray([0x81])
                    if len(reply) < 126:
                        hdr.append(len(reply))
                    elif len(reply) < 65536:
                        hdr.append(126)
                        hdr.extend(struct.pack("!H", len(reply)))
                    else:
                        hdr.append(127)
                        hdr.extend(struct.pack("!Q", len(reply)))
                    conn.sendall(bytes(hdr) + reply)

        def serve() -> None:
            srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    continue
                threading.Thread(target=handle_conn, args=(c,), daemon=True).start()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            from hwf_core.cdp import CdpClient, wait_for_cdp
            target = wait_for_cdp(f"http://127.0.0.1:{port}", match="localhost:3160", timeout_s=3.0)
            with CdpClient(target["webSocketDebuggerUrl"], timeout=3.0) as client:
                png = client.capture_screenshot()
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        finally:
            stop_srv.set()
            srv.close()


if __name__ == "__main__":
    unittest.main()
