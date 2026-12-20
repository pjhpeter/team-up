"""零依赖本地 Chrome DevTools Protocol (CDP) 客户端：用于 Electron / Chromium 页面探测与无遮挡抓帧。"""

from __future__ import annotations

import base64
from contextlib import suppress
import hashlib
import json
import os
import socket
import struct
import time
from typing import Any
from urllib.parse import urlparse
import urllib.request

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CdpError(RuntimeError):
    """CDP 通信或目标查询失败。"""


def normalize_cdp_url(cdp_url: str = "", cdp_port: int | None = None) -> str:
    if cdp_url:
        return cdp_url.rstrip("/")
    if cdp_port is not None and int(cdp_port) > 0:
        return f"http://127.0.0.1:{int(cdp_port)}"
    raise CdpError("cdp_url or cdp_port is required")


def list_targets(cdp_url: str, *, timeout: float = 3.0) -> list[dict[str, Any]]:
    base = normalize_cdp_url(cdp_url)
    req = urllib.request.Request(f"{base}/json/list", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        raise CdpError(f"Failed to query {base}/json/list: {exc}") from exc
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def pick_page_target(targets: list[dict[str, Any]], *, match: str = "") -> dict[str, Any] | None:
    pages = [
        t for t in targets
        if t.get("type") == "page"
        and t.get("webSocketDebuggerUrl")
        and not str(t.get("url") or "").startswith("devtools://")
    ]
    if not pages:
        return None
    if match:
        needle = match.lower()
        for t in pages:
            hay = f"{t.get('url') or ''}\n{t.get('title') or ''}".lower()
            if needle in hay:
                return t
        return None
    # 优先选非空白页；仅有 about:blank 时返回第一个可用页面
    return next((t for t in pages if str(t.get("url") or "") not in ("", "about:blank")), pages[0])


def wait_for_cdp(
    cdp_url: str, *, match: str = "", timeout_s: float = 15.0, poll_s: float = 0.25
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    last_err = "no page target"
    while True:
        try:
            targets = list_targets(cdp_url, timeout=min(2.0, max(0.5, deadline - time.monotonic())))
            if hit := pick_page_target(targets, match=match):
                return hit
            last_err = f"no matching page target among {len(targets)} targets"
        except CdpError as exc:
            last_err = str(exc)
        if time.monotonic() >= deadline:
            raise CdpError(f"Timed out waiting for CDP target ({cdp_url}): {last_err}")
        time.sleep(poll_s)


class CdpClient:
    """最小 RFC 6455 本地 WebSocket 客户端，仅覆盖 Electron / Chromium 本地 CDP 调用。"""

    def __init__(self, ws_url: str, *, timeout: float = 10.0) -> None:
        self.ws_url = ws_url
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._seq = 0

    def __enter__(self) -> CdpClient:
        self.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def connect(self) -> None:
        parsed = urlparse(self.ws_url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise CdpError(f"Unsupported CDP WebSocket URL: {self.ws_url}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")

        sock = socket.create_connection((parsed.hostname, port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        try:
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {parsed.hostname}:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CdpError("EOF during WebSocket handshake")
                raw.extend(chunk)
                if len(raw) > 65536:
                    raise CdpError("WebSocket handshake header too large")
            head, rest = raw.split(b"\r\n\r\n", 1)
            lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines or "101" not in lines[0]:
                raise CdpError(f"WebSocket upgrade rejected: {lines[0] if lines else 'empty'}")
            headers = {
                k.strip().lower(): v.strip()
                for ln in lines[1:]
                if ":" in ln
                for k, v in (ln.split(":", 1),)
            }
            if headers.get("sec-websocket-accept") != expected:
                raise CdpError("WebSocket Sec-WebSocket-Accept mismatch")
            self._sock = sock
            self._buf = bytearray(rest)
        except Exception:
            with suppress(OSError):
                sock.close()
            raise

    def close(self) -> None:
        if self._sock is not None:
            with suppress(OSError):
                self._send_frame(0x8, b"")
            with suppress(OSError):
                self._sock.close()
            self._sock = None

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CdpError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text_message(self) -> str:
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            is_masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if is_masked else b""
            data = self._read_exact(length) if length else b""
            if is_masked and data:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x9:  # Ping
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise CdpError("WebSocket closed by peer")
            if opcode in (0x1, 0x0):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        if self._sock is None:
            raise CdpError("CDP client not connected")
        self._seq += 1
        req_id = self._seq
        prev_timeout = self._sock.gettimeout()
        if timeout is not None:
            self._sock.settimeout(float(timeout))
        try:
            msg = json.dumps({"id": req_id, "method": method, **({"params": params} if params else {})})
            self._send_frame(0x1, msg.encode("utf-8"))
            deadline = time.monotonic() + float(timeout if timeout is not None else self.timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CdpError(f"CDP {method} timed out")
                self._sock.settimeout(remaining)
                raw = self._recv_text_message()
                payload = json.loads(raw)
                if payload.get("id") != req_id:
                    continue
                if "error" in payload:
                    err = payload["error"]
                    raise CdpError(f"CDP {method} error: {err}")
                res = payload.get("result")
                return res if isinstance(res, dict) else {}
        finally:
            if self._sock is not None:
                with suppress(OSError):
                    self._sock.settimeout(prev_timeout)

    def capture_screenshot(self, *, fmt: str = "png", timeout: float = 8.0) -> bytes:
        res = self.call("Page.captureScreenshot", {"format": fmt}, timeout=timeout)
        encoded = str(res.get("data") or "")
        if not encoded:
            raise CdpError("Page.captureScreenshot returned empty data")
        return base64.b64decode(encoded)
