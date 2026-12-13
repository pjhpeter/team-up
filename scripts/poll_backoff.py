#!/usr/bin/env python3
"""常驻轮询进程的瞬时网络错误识别、阶梯/指数退避与重复报错抑制器。"""

from __future__ import annotations

import re
from typing import Sequence

MAX_POLL_BACKOFF_S = 300
FAILURE_HEARTBEAT_EVERY = 10
_OVERLOAD_KINDS = frozenset({"rate-limit", "server-500", "gateway-5xx"})
_PRE_CONNECT_KINDS = frozenset({"dns-timeout", "tls-timeout", "conn-refused", "unreachable"})
_DIAL_TCP_RE = re.compile(r"\bdial\s+tcp\b", re.I)
_TRANSIENT_PATTERNS = tuple(
    (name, re.compile(pat, re.I))
    for name, pat in (
        ("dns-timeout",
         r"lookup\s+\S+.*?(?:i/o timeout|no such host|server misbehaving)"
         r"|temporary failure in name resolution|nodename nor servname|no such host"),
        ("tls-timeout", r"tls handshake timeout"),
        ("rate-limit", r"\b(?:http\s+429|too many requests)\b"),
        ("server-500", r"\b(?:http\s+500|500 internal server error)\b"),
        ("gateway-5xx", r"\b(?:502 bad gateway|503 service unavailable|504 gateway timeout)\b|http\s+50[234]\b"),
        ("conn-refused", r"connection refused"),
        ("conn-reset", r"connection reset by peer|broken pipe"),
        ("unreachable", r"network is unreachable|no route to host"),
        ("eof", r"unexpected eof|\beof\b"),
        ("timeout", r'i/o timeout|context deadline exceeded|timed out|超时|\d+\s*秒没返回|"subtype"\s*:\s*"timeout"'),
        ("network", r'"type"\s*:\s*"network"|dial tcp|net/http:\s*request canceled'),
    )
)


def _flat(error: BaseException | str) -> str:
    return " ".join(str(error).split())


def transient_error_kind(error: BaseException | str) -> str | None:
    text = _flat(error)
    return next((kind for kind, pat in _TRANSIENT_PATTERNS if pat.search(text)), None)


def is_transient_network_error(error: BaseException | str) -> bool:
    return transient_error_kind(error) is not None


def is_server_overload_error(error: BaseException | str) -> bool:
    return transient_error_kind(error) in _OVERLOAD_KINDS


def is_pre_connect_network_error(error: BaseException | str) -> bool:
    return transient_error_kind(error) in _PRE_CONNECT_KINDS or bool(_DIAL_TCP_RE.search(_flat(error)))


def normalize_error_signature(error: BaseException | str) -> str:
    kind = transient_error_kind(error)
    return f"transient-network:{kind}" if kind is not None else _flat(error)


def compute_poll_backoff(base_interval: int, consecutive_failures: int, max_backoff: int = MAX_POLL_BACKOFF_S) -> int:
    floor = max(int(base_interval), 1)
    if consecutive_failures <= 0:
        return floor
    return min(floor * (2 ** min(consecutive_failures - 1, 3)), max(floor, int(max_backoff)))


def compute_step_backoff(base_interval: int, consecutive_failures: int, steps: Sequence[int] = (30, 60, 180)) -> int:
    floor = max(int(base_interval), 1)
    if consecutive_failures <= 0 or not steps:
        return floor
    return max(floor, int(steps[min(consecutive_failures - 1, len(steps) - 1)]))


class PollFailureTracker:
    def __init__(self, heartbeat_every: int = FAILURE_HEARTBEAT_EVERY, *, label: str = "poll") -> None:
        self.heartbeat_every, self.label = max(int(heartbeat_every), 0), label
        self.consecutive_failures, self.last_signature, self.last_summary = 0, "", ""

    def record_failure(self, error: BaseException) -> str | None:
        summary, sig = _flat(error), normalize_error_signature(error)
        self.consecutive_failures += 1
        if self.consecutive_failures == 1 or sig != self.last_signature:
            self.last_signature, self.last_summary = sig, summary
            return f"{self.label} failed: {error}"
        if self.heartbeat_every > 0 and self.consecutive_failures % self.heartbeat_every == 0:
            return f"{self.label} still failing ({self.consecutive_failures} consecutive rounds): {summary[:240]}"
        return None

    def record_success(self) -> str | None:
        if self.consecutive_failures <= 0:
            return None
        count = self.consecutive_failures
        self.consecutive_failures, self.last_signature, self.last_summary = 0, "", ""
        return f"{self.label} recovered after {count} consecutive failure(s)"
