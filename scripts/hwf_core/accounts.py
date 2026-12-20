"""统一测试账号凭据文件解析：兼容 JSON、Markdown 表格与列表/键值格式，过滤不可登录指纹。"""

from __future__ import annotations

from contextlib import suppress
import json
from pathlib import Path
import re
from typing import Any

from .state_docs import split_pipe_row

ACC_COLS = frozenset(
    {"账号", "测试账号", "邮箱", "手机号", "手机", "用户名", "account", "email", "phone", "username", "user"}
)
PWD_HINTS = ("密码", "password", "口令", "pwd", "secret", "token")
KNOWN_TAGS = frozenset({"free", "paid", "plus", "pro", "plus-trial", "trial", "cn", "intl"})
TAG_RULES = (
    (("plus试用", "plus-trial", "plus trial", "试用", "trial"), None, ("plus-trial",)),
    (("免费",), re.compile(r"\bfree\b"), ("free",)),
    (("已付费", "付费", "年费", "月费"), re.compile(r"\b(?:paid|pro|enterprise)\b"), ("paid",)),
    (("国内", "中国", "region:cn", "bootingai", "look-ai.cn"), None, ("region:cn",)),
    (("国际", "海外", "region:intl", "lookai.app", "lookfashion"), None, ("region:intl",)),
)
_STRIP_CHARS = "`'\"“”‘’"
_FINGERPRINT_RE = re.compile(r"(?:^|-)sha256:[0-9a-f]{16,}$", re.I)
_INLINE_ACC_PWD_RE = re.compile(
    r"^(?:[-*+]\s+)?(?:`([^`]+)`|([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|[A-Za-z0-9._-]{3,}))"
    r"\s*(?:密码|password|pwd|口令)\s*[：:]\s*(\S+)(.*)$",
    re.I,
)
_KV_LINE_RE = re.compile(r"^(?:[-*+]\s+)?([^：:\n]{1,32})[：:]\s*(.*)$")
_ACC_KEY_RE = re.compile(r"(?:账号|邮箱|手机|用户名|account|email|phone|username|user)", re.I)
_PWD_KEY_RE = re.compile(r"(?:密码|password|pwd|口令)", re.I)


def normalize_tag(raw: Any) -> str:
    return str(raw).strip().lower().replace("_", "-")


def normalize_tags(seq: Any) -> set[str]:
    return {t for x in (seq or ()) if (t := normalize_tag(x))}


def infer_tags(text: str) -> set[str]:
    low, tags = text.lower(), set()
    for b in re.findall(r"\[([^\[\]]+)\]", text):
        tags.update(
            n for p in re.split(r"[,，/\s]+", b) if (n := normalize_tag(p)) and re.fullmatch(r"[a-z0-9:+-]+", n)
        )
    for kws, pat, out in TAG_RULES:
        if any(k in low for k in kws) or (pat and pat.search(low)):
            tags.update(out)
    if re.search(r"\bplus\b", low) and "plus-trial" not in tags:
        tags.update({"paid", "plus"})
    return tags


def is_non_login_fingerprint(account: str, note: str = "") -> bool:
    """识别仅用于指纹登记的历史占位项，避免被 pool/claim 当作真实登录账号派发。"""
    acc = str(account or "").strip().strip(_STRIP_CHARS).strip()
    return bool(_FINGERPRINT_RE.search(acc) or "不可作登录名" in str(note or ""))


def _clean_token(raw: str) -> str:
    return raw.strip().strip(_STRIP_CHARS).strip()


def _tags_from_tokens(text: str) -> set[str]:
    out = infer_tags(text)
    for tok in re.split(r"[,，/\s]+", text):
        nt = normalize_tag(tok.strip(_STRIP_CHARS))
        if nt in KNOWN_TAGS:
            out.add({"cn": "region:cn", "intl": "region:intl"}.get(nt, nt))
    return out


def parse_account_entries(path: Path) -> list[dict[str, Any]]:
    """解析凭据文件，返回 [{account, password, tags}]（按首次出现去重保序）。"""
    if not path.is_file():
        return []
    ordered: dict[str, dict[str, Any]] = {}

    def _record(account: str, password: str = "", tags: set[str] | None = None) -> str:
        acc = _clean_token(account)
        if not acc or acc in ("-", "—", "无") or is_non_login_fingerprint(acc):
            return ""
        ent = ordered.setdefault(acc, {"account": acc, "password": "", "tags": set()})
        if password and not ent["password"]:
            ent["password"] = _clean_token(password)
        if tags:
            ent["tags"].update(tags)
        return acc

    if path.suffix.lower() == ".json":
        with suppress(OSError, ValueError):
            raw = json.loads(path.read_text(encoding="utf-8"))
            items = raw.get("accounts", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for it in items:
                if isinstance(it, dict) and it.get("account"):
                    t = normalize_tags(it.get("tags")) | ({normalize_tag(it["plan"])} if it.get("plan") else set())
                    _record(str(it["account"]), str(it.get("password") or ""), t)
        return [{"account": v["account"], "password": v["password"], "tags": sorted(v["tags"])} for v in ordered.values()]

    sec_tags: set[str] = set()
    acol: int | None = None
    pcol: int | None = None
    tcols: set[int] = set()
    pending_acc = ""

    with suppress(OSError):
        for raw_ln in path.read_text(encoding="utf-8").splitlines():
            s = raw_ln.strip()
            if not s:
                continue
            if s.startswith("#"):
                sec_tags, acol, pcol, tcols, pending_acc = infer_tags(s), None, None, set(), ""
                continue

            # 1. Markdown 表格行
            cells = [c.strip() for c in split_pipe_row(s)]
            if cells:
                pending_acc = ""
                if all(not c or set(c) <= {"-", ":", " "} for c in cells):
                    continue
                low = [c.strip("`'\"").lower() for c in cells]
                if acol is None and not any("@" in h for h in low) and any(h in ACC_COLS for h in low):
                    acol = next((i for i, h in enumerate(low) if h in ACC_COLS), 0)
                    pcol = next((i for i, h in enumerate(low) if any(k in h for k in PWD_HINTS)), None)
                    tcols = {i for i, h in enumerate(low) if i != acol and not any(k in h for k in PWD_HINTS)}
                    continue
                if acol is None:
                    f0 = _clean_token(cells[0])
                    if "@" not in f0 and not re.fullmatch(r"\+?\d{6,15}", f0):
                        continue
                    acol, pcol, tcols = 0, (1 if len(cells) >= 2 else None), set(range(2, len(cells)))
                if acol >= len(cells):
                    continue
                acc = _clean_token(cells[acol])
                pwd = _clean_token(cells[pcol]) if (pcol is not None and pcol < len(cells)) else ""
                rt = set(sec_tags)
                for idx in tcols:
                    if idx < len(cells):
                        rt.update(_tags_from_tokens(cells[idx]))
                _record(acc, pwd, rt)
                continue

            # 离开表格后重置列位置
            acol = pcol = None
            tcols = set()

            # 2. 行内「`账号` 密码：xxx [备注]」格式
            if m_inline := _INLINE_ACC_PWD_RE.match(s):
                acc_raw = m_inline.group(1) or m_inline.group(2) or ""
                pwd_raw = m_inline.group(3) or ""
                tail = m_inline.group(4) or ""
                pending_acc = ""
                _record(acc_raw, pwd_raw, set(sec_tags) | _tags_from_tokens(tail))
                continue

            # 3. 键值/列表行（含分组标题行如「- 国内版账号：」与配对的「- 国际版邮箱：x」+「- 国际版密码：y」）
            if m_kv := _KV_LINE_RE.match(s):
                key, val = m_kv.group(1).strip(), m_kv.group(2).strip()
                if _PWD_KEY_RE.search(key) and not _ACC_KEY_RE.search(key):
                    if pending_acc and val:
                        parts = val.split(None, 1)
                        pwd_tok = _clean_token(parts[0])
                        if pwd_tok and pending_acc in ordered and not ordered[pending_acc]["password"]:
                            ordered[pending_acc]["password"] = pwd_tok
                        if len(parts) > 1 and pending_acc in ordered:
                            ordered[pending_acc]["tags"].update(_tags_from_tokens(parts[1]))
                    pending_acc = ""
                    continue
                if _ACC_KEY_RE.search(key):
                    if not val:
                        # 空值引导行（如「- 国内版账号：」）切换当前分段标签
                        sec_tags = infer_tags(key)
                        pending_acc = ""
                        continue
                    # 同一行同时写了账号与密码（如「- 账号：foo 密码：bar」）
                    if m_val_pwd := re.match(
                        r"^(?:`([^`]+)`|(\S+))\s+(?:密码|password|pwd|口令)\s*[：:]\s*(\S+)(.*)$", val, re.I
                    ):
                        acc_tok = m_val_pwd.group(1) or m_val_pwd.group(2) or ""
                        pending_acc = ""
                        _record(
                            acc_tok,
                            m_val_pwd.group(3),
                            set(sec_tags) | infer_tags(key) | _tags_from_tokens(m_val_pwd.group(4) or ""),
                        )
                        continue
                    parts = val.split(None, 1)
                    acc_tok = _clean_token(parts[0])
                    tail = parts[1] if len(parts) > 1 else ""
                    pending_acc = _record(acc_tok, "", set(sec_tags) | infer_tags(key) | _tags_from_tokens(tail))
                    continue

            # 4. 普通说明行（如「- 国际版使用 Email 登录。」）：只更新区域上下文，避免污染套餐标签
            inferred_regions = {t for t in infer_tags(s) if t.startswith("region:")}
            if inferred_regions:
                sec_tags = (sec_tags - {"region:cn", "region:intl"}) | inferred_regions
                pending_acc = ""

    return [{"account": v["account"], "password": v["password"], "tags": sorted(v["tags"])} for v in ordered.values()]


def lookup_password_in_file(path: Path, account: str) -> str | None:
    target = _clean_token(account)
    if not target:
        return None
    for entry in parse_account_entries(path):
        if entry["account"] == target and entry["password"]:
            return str(entry["password"])
    return None
