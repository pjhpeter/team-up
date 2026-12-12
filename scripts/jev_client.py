#!/usr/bin/env python3
"""TypeSafe Jev (/v1/systemone) 公共客户端：统一管理密钥、图片尺寸归一化、长上下文头与有界重试。"""

from __future__ import annotations

import base64, io, json, os
from pathlib import Path
import shutil, struct, subprocess, sys
import tempfile, time, urllib.error, urllib.request, uuid
from typing import Any, Callable, Mapping, NamedTuple, Sequence, Union

if (p := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, p)

from hwf_core.io import read_json_dict, read_keychain, register_cache_clearer
import role_config as RC

HWF_HOME = Path(os.environ.get("HWF_HOME", Path.home() / ".hwf"))
DEFAULT_BASE_URL, DEFAULT_MODEL = "https://api.typesafe.ai/v1/systemone", "jev-1.14.0"
DEFAULT_TIMEOUT_S, DEFAULT_RETRIES, RETRY_BACKOFF_S = 5.0, 1, 0.4
LONG_CONTEXT_CHAR_THRESHOLD = 72_000
RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
MIN_IMAGE_SIDE, MAX_IMAGE_SIDE, MAX_IMAGE_BYTES = 280, 1568, 16 * 1024 * 1024
PNG_MAGIC, JPEG_MAGIC = b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"
_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})
_KEYCHAIN_DEF = {"service": "typesafe-jev-api", "account": "default"}
Transport = Callable[[str, bytes, Mapping[str, str], float], Mapping[str, Any]]
KeyLoader = Callable[[Mapping[str, str]], str]
_KEY_CACHE: dict[tuple[str, str], str] = {}
register_cache_clearer(_KEY_CACHE.clear)


class JevError(RuntimeError):
    """Jev 客户端基础异常。"""

class JevUnavailableError(JevError):
    """密钥缺失、网络超时、上游 5xx 或响应结构不合法时抛出。"""

class JevImageError(JevUnavailableError):
    """图片不存在、损坏或无法归一化到官方尺寸范围时抛出。"""

class Choice(NamedTuple):
    instructions: Any
    criteria: Mapping[str, Any]
    def to_dict(self) -> dict[str, Any]:
        if not self.criteria:
            raise ValueError("Choice criteria must not be empty")
        return {"type": "choice", "instructions": self.instructions, "criteria": dict(self.criteria)}

class Score(NamedTuple):
    instructions: Any
    criteria: Sequence[Any]
    def to_dict(self) -> dict[str, Any]:
        if not 2 <= len(self.criteria) <= 10:
            raise ValueError("Score criteria must have 2..10 levels")
        return {"type": "score", "instructions": self.instructions, "criteria": list(self.criteria)}

class Noul(NamedTuple):
    instructions: Any
    criteria: Mapping[str, Any] | None = None
    def to_dict(self) -> dict[str, Any]:
        extra = {"criteria": dict(self.criteria)} if self.criteria is not None else {}
        return {"type": "noul", "instructions": self.instructions, **extra}

class Box(NamedTuple):
    instructions: Any
    def to_dict(self) -> dict[str, Any]:
        return {"type": "box", "instructions": self.instructions}


QuestionSpec = Union[Choice, Score, Noul, Box, Mapping[str, Any]]


class JevResult(NamedTuple):
    model: str
    answers: dict[str, dict[str, Any]]
    input_tokens: int = 0
    output_tokens: int = 0

    @classmethod
    def from_payload(cls, data: Mapping[str, Any]) -> "JevResult":
        if not isinstance(data, Mapping) or not isinstance(ra := data.get("answers"), Mapping):
            raise JevUnavailableError("Jev response missing 'answers'")
        if any(not isinstance(v, Mapping) for v in ra.values()):
            raise JevUnavailableError("Jev answer entry is not an object")
        u = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
        ans = {str(k): dict(v) for k, v in ra.items()}
        return cls(str(data.get("model") or ""), ans, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0))

    def _get(self, key: str, kind: str, vtype: Any = None) -> tuple[dict[str, Any], Any]:
        if (ans := self.answers.get(key)) is None:
            raise JevUnavailableError(f"Jev missing question {key!r}")
        if (act := ans.get("type")) and act != kind:
            raise JevUnavailableError(f"Jev {key!r} type={act!r}, expected {kind!r}")
        val = ans.get(kind)
        if vtype is not None and (not isinstance(val, vtype) or (vtype is str and not val)):
            raise JevUnavailableError(f"Jev {kind} answer {key!r} invalid value")
        return ans, val

    def noul(self, key: str) -> float:
        return float(self._get(key, "noul", (int, float))[1])

    def choice(self, key: str) -> tuple[str, float, dict[str, float]]:
        ans, sel = self._get(key, "choice", str)
        pr = ans.get("probabilities")
        probs = {str(k): float(v) for k, v in pr.items()} if isinstance(pr, Mapping) else {}
        return sel, float(ans.get("confidence") or 0.0), probs

    def score(self, key: str) -> tuple[float, float, list[float]]:
        ans, val = self._get(key, "score", (int, float))
        pr = ans.get("probabilities")
        probs = [float(x) for x in pr] if isinstance(pr, Sequence) and not isinstance(pr, (str, bytes)) else []
        return float(val), float(ans.get("confidence") or 0.0), probs

    def box(self, key: str) -> tuple[dict[str, float] | None, float | None]:
        ans, rb = self._get(key, "box")
        rc = ans.get("confidence")
        b = {str(k): float(v) for k, v in rb.items()} if isinstance(rb, Mapping) else None
        return b, (float(rc) if isinstance(rc, (int, float)) else None)


def load_keychain_secret(spec: Mapping[str, str]) -> str:
    svc, acc = str(spec.get("service") or "").strip(), str(spec.get("account") or "").strip()
    if svc and (ckey := (svc, acc)) not in _KEY_CACHE and (secret := read_keychain(svc, acc or None)):
        _KEY_CACHE[ckey] = secret
    return _KEY_CACHE.get((svc, acc), "") if svc else ""


def _inspect_png(raw: bytes) -> tuple[int, int, bool] | None:
    if len(raw) < 24 or not raw.startswith(PNG_MAGIC) or raw[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    pos = 8 if (w > 0 and h > 0) else len(raw)
    while pos + 8 <= len(raw):
        ct = raw[pos + 4 : pos + 8]
        if ct in (b"acTL", b"IDAT", b"IEND"):
            return w, h, ct == b"acTL"
        pos += 12 + struct.unpack(">I", raw[pos : pos + 4])[0]
    return (w, h, False) if (w > 0 and h > 0) else None


def _inspect_jpeg(raw: bytes) -> tuple[int, int] | None:
    if len(raw) < 4 or not raw.startswith(JPEG_MAGIC):
        return None
    pos, n = 2, len(raw)
    while (pos := raw.find(b"\xff", pos)) != -1 and pos + 4 <= n:
        while pos < n and raw[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker, pos = raw[pos], pos + 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > n or (seg := struct.unpack(">H", raw[pos : pos + 2])[0]) < 2 or pos + seg > n:
            break
        if marker in _SOF_MARKERS and pos + 7 <= n:
            h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
            return (w, h) if (w > 0 and h > 0) else None
        pos += seg
    return None


def _normalize_image_with_pillow(path: Path) -> tuple[str, bytes]:
    from PIL import Image, ImageOps
    try:
        with Image.open(path) as opened:
            opened.load()
            img = ImageOps.exif_transpose(opened)
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    except Exception as exc:  # noqa: BLE001
        raise JevImageError(f"Invalid image {path.name}: {exc}") from exc
    w, h = img.size
    if w <= 0 or h <= 0:
        raise JevImageError(f"Image {path.name} bad dims ({w}x{h})")
    if max(w, h) > MAX_IMAGE_SIDE:
        sc = MAX_IMAGE_SIDE / float(max(w, h))
        w, h = max(1, round(w * sc)), max(1, round(h * sc))
        img = img.resize((w, h), getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1))
    if w < MIN_IMAGE_SIDE or h < MIN_IMAGE_SIDE:
        pw, ph = max(w, MIN_IMAGE_SIDE), max(h, MIN_IMAGE_SIDE)
        canvas = Image.new("RGB", (pw, ph), (255, 255, 255))
        canvas.paste(img, ((pw - w) // 2, (ph - h) // 2), mask=img.getchannel("A") if img.mode == "RGBA" else None)
        img = canvas
    for fmt, opts in (("PNG", {}), ("JPEG", {"quality": 85})):
        buf = io.BytesIO()
        (img.convert("RGB") if fmt == "JPEG" and img.mode != "RGB" else img).save(buf, format=fmt, **opts)
        if len(out := buf.getvalue()) <= MAX_IMAGE_BYTES:
            return fmt.lower(), out
    raise JevImageError(f"Normalized image {path.name} exceeds 16 MiB")


def detect_or_convert_image(path: Path) -> tuple[str, bytes]:
    if not path.is_file() or not (raw := path.read_bytes()):
        raise JevImageError(f"Image missing or empty: {path}")
    ok = lambda w, h: MIN_IMAGE_SIDE <= w <= MAX_IMAGE_SIDE and MIN_IMAGE_SIDE <= h <= MAX_IMAGE_SIDE
    if len(raw) <= MAX_IMAGE_BYTES:
        if (png := _inspect_png(raw)) is not None and not png[2] and ok(png[0], png[1]):
            return "png", raw
        if (jpg := _inspect_jpeg(raw)) is not None and ok(jpg[0], jpg[1]):
            return "jpeg", raw
    try:
        return _normalize_image_with_pillow(path)
    except ImportError:
        if shutil.which("sips") is None:
            raise JevImageError("Neither Pillow nor sips available") from None
    with tempfile.TemporaryDirectory(prefix="hwf-jev-img-") as tmp:
        st = Path(tmp) / "stage.png"
        def sips(*a: str) -> bytes:
            if subprocess.run(["sips", *a, "--out", str(st)], capture_output=True, timeout=10).returncode != 0:
                raise JevImageError(f"sips failed for {path.name}")
            return st.read_bytes()
        out = sips("-s", "format", "png", str(path))
        if (info := _inspect_png(out)) is None:
            raise JevImageError(f"Invalid image {path.name}")
        if max(info[0], info[1]) > MAX_IMAGE_SIDE:
            info = _inspect_png(out := sips("-Z", str(MAX_IMAGE_SIDE), str(st))) or info
        if info[0] < MIN_IMAGE_SIDE or info[1] < MIN_IMAGE_SIDE:
            pw, ph = str(max(info[0], MIN_IMAGE_SIDE)), str(max(info[1], MIN_IMAGE_SIDE))
            out = sips("-p", ph, pw, "--padColor", "FFFFFF", str(st))
        if len(out) <= MAX_IMAGE_BYTES:
            return "png", out
        raise JevImageError(f"Normalized image {path.name} exceeds 16 MiB")


def default_http_transport(url: str, body: bytes, headers: Mapping[str, str], timeout_s: float) -> Mapping[str, Any]:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            parsed = json.loads(r.read().decode("utf-8"))
    except ValueError as exc:
        raise JevUnavailableError("Jev returned non-JSON payload") from exc
    if not isinstance(parsed, Mapping):
        raise JevUnavailableError("Jev top-level JSON is not an object")
    return parsed


def load_local_typesafe_config(home: Path = HWF_HOME) -> dict[str, Any]:
    rc = RC.resolve_service_role("typesafe", defaults={"model": DEFAULT_MODEL}, hwf_home=home)
    merged = {
        "base_url": DEFAULT_BASE_URL, "model": str(rc.get("model") or DEFAULT_MODEL).strip(),
        "timeout_s": DEFAULT_TIMEOUT_S, "retries": DEFAULT_RETRIES, "api_key_keychain": dict(_KEYCHAIN_DEF),
    }
    for name in ("gitlab-inbox.local.json", "feishu-bridge.local.json"):
        if isinstance(ts := read_json_dict(home / name).get("typesafe"), Mapping):
            return {**merged, **ts}
    return merged


class JevClient:
    def __init__(
        self, config: Any = None, *, transport: Any = None, key_loader: Any = None,
        sleep_fn: Any = time.sleep, hwf_home: Any = None,
    ) -> None:
        iso = config is None and transport is None and key_loader is None and ("unittest" in sys.modules)
        self._hwf_home, self._isolated_unittest = (Path(hwf_home) if hwf_home is not None else HWF_HOME), iso
        self._explicit_model = str(config.get("model") or "").strip() if isinstance(config, Mapping) else ""
        cfg = {} if iso else dict(load_local_typesafe_config(self._hwf_home) if config is None else config)
        self.base_url = str(cfg.get("base_url") or DEFAULT_BASE_URL).strip()
        self.model = DEFAULT_MODEL
        self.model = str(cfg.get("model") or "").strip() or self._effective_model()
        self.timeout_s = float(cfg.get("timeout_s") or DEFAULT_TIMEOUT_S)
        self.retries = max(int(cfg.get("retries", DEFAULT_RETRIES)), 0)
        self._explicit_key = str(cfg.get("api_key") or "").strip()
        def_kc = None if (iso or "api_key" in cfg) else dict(_KEYCHAIN_DEF)
        self._keychain_spec = cfg.get("api_key_keychain") or def_kc
        self._transport = transport or default_http_transport
        self._key_loader, self._sleep = key_loader or load_keychain_secret, sleep_fn

    def _effective_model(self, override: str | None = None) -> str:
        if override or self._explicit_model or self._isolated_unittest:
            return override or self.model
        rc = RC.resolve_service_role("typesafe", defaults={"model": self.model}, hwf_home=self._hwf_home)
        return str(rc.get("model") or self.model).strip()

    def _resolve_api_key(self) -> str:
        if self._isolated_unittest:
            return ""
        if k := (self._explicit_key or os.environ.get("TYPESAFE_API_KEY", "").strip()):
            return k
        return self._key_loader(self._keychain_spec) if isinstance(self._keychain_spec, Mapping) else ""

    def decide(
        self, state: Any, questions: Mapping[str, QuestionSpec], *, images: Sequence[Union[str, Path]] = (),
        skip_invalid_images: bool = False, model: str | None = None, timeout_s: float | None = None,
    ) -> JevResult:
        if not questions:
            raise ValueError("questions must not be empty")
        if not (api_key := self._resolve_api_key()):
            raise JevUnavailableError("TypeSafe API key is not configured")
        qs = {str(k): (s.to_dict() if hasattr(s, "to_dict") else dict(s)) for k, s in questions.items()}
        assets = {}
        for raw_img in images:
            try:
                fmt, ib = detect_or_convert_image(Path(raw_img))
                assets[f"<<jev-asset-{uuid.uuid4().hex}>>"] = {
                    "type": "image", "format": fmt, "data_base64": base64.b64encode(ib).decode("ascii"),
                }
            except JevImageError:
                if not skip_invalid_images:
                    raise
        phs = list(assets)
        st = (
            state if not phs else f"{state}\n\nAttached images: {' '.join(phs)}" if isinstance(state, str)
            else {**state, "_attached_images": phs} if isinstance(state, Mapping)
            else [*state, {"_attached_images": phs}] if isinstance(state, list)
            else {"value": state, "_attached_images": phs}
        )
        body = json.dumps({
            "model": self._effective_model(model), "state": st, "questions": qs,
            **({"assets": assets} if assets else {}),
        }, ensure_ascii=False).encode("utf-8")
        st_len = len(json.dumps(st, ensure_ascii=False))
        q_max = max(len(json.dumps(v, ensure_ascii=False)) for v in qs.values())
        has_img = bool(assets) or any(d.get("type") == "box" for d in qs.values())
        hdrs = {
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
            "User-Agent": "hwf-jev-client/1.0",
            **({"TypeSafe-Danger-Zone-Images": "true"} if has_img else {}),
            **({"TypeSafe-Danger-Zone-Long-Context": "true"} if st_len + q_max >= LONG_CONTEXT_CHAR_THRESHOLD else {}),
        }
        eff_to = float(self.timeout_s if timeout_s is None else timeout_s)
        for i in range(self.retries + 1):
            try:
                return JevResult.from_payload(self._transport(self.base_url, body, hdrs, eff_to))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:240] if exc.fp is not None else ""
                if exc.code not in RETRYABLE_HTTP_CODES or i >= self.retries:
                    raise JevUnavailableError(f"Jev HTTP {exc.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError, OSError, JevUnavailableError) as exc:
                if i >= self.retries:
                    err = exc if isinstance(exc, JevUnavailableError) else JevUnavailableError(f"Jev error: {exc}")
                    raise err from None
            self._sleep(RETRY_BACKOFF_S * (i + 1))
        raise AssertionError("unreachable")


_DEFAULT_CLIENT: JevClient | None = None


def default_client() -> JevClient:
    global _DEFAULT_CLIENT
    _DEFAULT_CLIENT = _DEFAULT_CLIENT or JevClient()
    return _DEFAULT_CLIENT


def decide(state: Any, questions: Mapping[str, QuestionSpec], **kw: Any) -> JevResult:
    return default_client().decide(state, questions, **kw)
