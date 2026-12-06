#!/usr/bin/env python3
"""调度者的「成员完成核对」一条命令版（2026-10-28 用户同意，用于降低调度者词元消耗）。

    python3 ~/.hwf/scripts/member-settle.py <成员> <落盘文件> [--lines 400] [--tail 40] [--interval 15]

等价于 PROTOCOL「派活、等待与结果收取」里的完成核对：agent get → 读屏 → 间隔 ≥15 秒 → agent get → 再读屏，
比较两次状态与屏幕内容是否都已稳定。

<落盘文件>（如 reviews/plan-r1.md）优先写成员最后一条回复的原始 Markdown（从成员的会话记录取）。
屏幕上的文字已被终端折行、去掉加粗和标题、表格变字符画，转贴到 GitLab 会很难看，所以只作退路；
完整读屏另存到 <落盘文件>.screen。取不到原文时 <落盘文件> 退回读屏，并打印 format: screen 与原因。
回复里有「## 给用户的摘要」时，另外生成 <落盘文件>.comment.md：摘要在前、完整内容折叠，直接当 issue 评论正文。
终端只打印状态、结论行与末尾几行，调度者不必把成员输出抄进自己的上下文。
状态为 blocked 时额外打印 detection 读屏，供调度者通知用户；本脚本不按任何键、不发 prompt。
它只在后台 agent wait 返回后调用一次，不是轮询工具。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import glob
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import active_locks as AL
import herdr_runtime as HR


def _hc_bin() -> str:
    return os.environ.get("HC_BIN") or os.environ.get("HERDR_BIN") or "hc"
VERDICT = re.compile(r"^\s*(通过|需修改|常规评审通过|预审完成|待澄清)\s*$")
SUMMARY_HEAD = "## 给用户的摘要"
FULL_HEAD = "## 完整内容"
# 兼容成员使用三四级标题、加粗标题、末尾冒号或省略「给/的」，避免仅因标题样式微差漏生成评论稿。
SUMMARY_LINE = re.compile(r"^\s*(?:#{1,4}\s+|\*\*\s*)给?用户的?摘要\s*(?:[:：]\s*)?\**\s*(?:[:：]\s*)?$")
FULL_LINE = re.compile(r"^\s*(?:#{1,4}\s+|\*\*\s*)完整内容\s*(?:[:：]\s*)?\**\s*(?:[:：]\s*)?$")
SUMMARY_MAX_LINES = 15
MEMORY_CHECK_MARK = "[记忆检查]"
MEMORY_SKIP_RE = re.compile(r"^\s*无需记忆(?:\b|[。！!，,：:.\s]|$)")
SCROLL_BACK_RE = re.compile(
    r"(?:↓\s*Back to bottom|Back to bottom\s*·\s*esc|New activity\s*·\s*enter/esc latest)",
    re.IGNORECASE,
)
SCROLL_FRESH_MAX_AGE_SECONDS = 1800


def agent_info(target: str) -> dict:
    return HR.get_terminal(target, binary=_hc_bin(), timeout=30)


def status(info: dict) -> str:
    return str(info.get("agent_status", "unknown"))


def read_screen(target: str, lines: int) -> str:
    """读取终端输出历史（hc read --json --lines N）。"""
    return HR.read_screen(target, lines=lines, visible_only=False, binary=_hc_bin(), timeout=30)


def body(screen: str) -> str:
    # 去掉末尾状态栏（会随费用/时间刷新），只比较正文是否还在变化。
    return "\n".join(screen.rstrip("\n").split("\n")[:-4])


def agy_root() -> str:
    return os.environ.get("AGY_CONFIG_DIR") or os.path.expanduser("~/.gemini/antigravity-cli")


def session_file(session: dict) -> str | None:
    """按 herdr 报告的 agent_session 找成员的会话记录文件；找不到返回 None。"""
    value = str(session.get("value") or "")
    if not value:
        return None
    if session.get("kind") == "path":
        return value if os.path.isfile(value) else None
    agent = session.get("agent")
    if agent == "claude":
        root = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        pattern = os.path.join(root, "projects", "*", f"{glob.escape(value)}.jsonl")
    elif agent == "codex":
        root = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        pattern = os.path.join(root, "sessions", "**", f"rollout-*-{glob.escape(value)}.jsonl")
    elif agent == "droid":
        pattern = os.path.join(os.path.expanduser("~/.factory"), "sessions", "*", f"{glob.escape(value)}.jsonl")
    elif agent == "agy":
        path = os.path.join(agy_root(), "conversations", f"{value}.db")
        return path if os.path.isfile(path) else None
    else:
        return None
    matches = glob.glob(pattern, recursive=True)
    return max(matches, key=os.path.getmtime) if matches else None


def _connect_sqlite_ro(path: str) -> sqlite3.Connection:
    """打开只读查询连接：用普通模式配合 PRAGMA query_only=ON 兼容 WAL 的 -shm 初始化，避免 ?mode=ro 报 unable to open database file。"""
    conn = sqlite3.connect(path, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _run_sqlite_query(conn: sqlite3.Connection, sql: str) -> list[tuple]:
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _query_sqlite_rows(path: str, sql: str) -> list[tuple]:
    """三层只读查询 SQLite（兼容 agy 活跃 WAL 写锁）：
    1. 普通打开 + PRAGMA query_only=ON（允许挂载 -shm 读取最新 -wal 提交）；
    2. 失败时拷贝 .db 与 .db-wal 到临时目录重建干净索引后查询，彻底避开活跃进程锁；
    3. 仍失败时以 URI mode=ro&immutable=1 读取主库文件兜底。
    """
    first_error: Exception | None = None
    try:
        return _run_sqlite_query(_connect_sqlite_ro(path), sql)
    except sqlite3.Error as error:
        first_error = error

    try:
        with tempfile.TemporaryDirectory(prefix="hwf-settle-sqlite-") as tmpdir:
            snap_db = os.path.join(tmpdir, "session.db")
            shutil.copy2(path, snap_db)
            wal = f"{path}-wal"
            if os.path.isfile(wal):
                shutil.copy2(wal, f"{snap_db}-wal")
            return _run_sqlite_query(_connect_sqlite_ro(snap_db), sql)
    except (OSError, sqlite3.Error):
        pass

    try:
        uri = "file:" + urllib.parse.quote(os.path.abspath(path), safe="/:") + "?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        return _run_sqlite_query(conn, sql)
    except sqlite3.Error:
        raise first_error


def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val, shift = 0, 0
    while idx < len(buf):
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    raise ValueError("truncated protobuf varint")


def _parse_pb(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    idx, out = 0, []
    while idx < len(buf):
        tag, idx = _read_varint(buf, idx)
        fnum, wtype = tag >> 3, tag & 7
        if wtype == 0:
            val, idx = _read_varint(buf, idx)
            out.append((fnum, wtype, val))
        elif wtype == 1:
            if idx + 8 > len(buf):
                break
            out.append((fnum, wtype, buf[idx:idx + 8]))
            idx += 8
        elif wtype == 2:
            ln, idx = _read_varint(buf, idx)
            if idx + ln > len(buf):
                break
            out.append((fnum, wtype, buf[idx:idx + ln]))
            idx += ln
        elif wtype == 5:
            if idx + 4 > len(buf):
                break
            out.append((fnum, wtype, buf[idx:idx + 4]))
            idx += 4
        else:
            break
    return out


def _is_memory_check_prompt(text: str) -> bool:
    return MEMORY_CHECK_MARK in text


def _is_memory_skip_reply(text: str) -> bool:
    return bool(MEMORY_SKIP_RE.match(text)) and text_lines(text) <= 5


def _pick_main_assistant_index(messages: list[tuple[str, str]]) -> int | None:
    """返回最后一条真正成员主汇报在 messages 中的索引（自动跳过 Stop Hook 的「[记忆检查]」追加回复）。"""
    asst_indices = [i for i, (role, text) in enumerate(messages) if role == "assistant" and text.strip()]
    if not asst_indices:
        return None
    pos = len(asst_indices) - 1
    while pos > 0:
        curr_idx = asst_indices[pos]
        prev_idx = asst_indices[pos - 1]
        between_users = [text for role, text in messages[prev_idx + 1 : curr_idx] if role == "user" and text.strip()]
        if between_users and all(_is_memory_check_prompt(u) for u in between_users):
            pos -= 1
            continue
        if not between_users and _is_memory_skip_reply(messages[curr_idx][1]):
            pos -= 1
            continue
        break
    return asst_indices[pos]


def _pick_main_assistant_reply(messages: list[tuple[str, str]]) -> str | None:
    """从按时间正序排列的 (role, text) 序列中取最后一条真正的成员主汇报；
    若末尾回复由 Stop Hook 的「[记忆检查]」追加触发，则自动回溯到被拦截前的主汇报，避免正文被顶成 1 行「无需记忆」。
    """
    idx = _pick_main_assistant_index(messages)
    return messages[idx][1] if idx is not None else None


def _extract_pb_utf8_strings(buf: bytes, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    out: list[str] = []
    try:
        fields = _parse_pb(buf)
    except ValueError:
        return out
    for _, wtype, val in fields:
        if wtype != 2 or not isinstance(val, (bytes, bytearray)) or not val:
            continue
        raw = bytes(val)
        try:
            text = raw.decode("utf-8")
            if all(ord(c) >= 32 or c in "\n\r\t" for c in text):
                out.append(text)
                continue
        except UnicodeDecodeError:
            pass
        out.extend(_extract_pb_utf8_strings(raw, depth + 1))
    return out


def _decode_agy_reply_step(payload: bytes) -> str | None:
    try:
        fields = _parse_pb(payload)
    except ValueError:
        return None
    for fnum, wtype, val in fields:
        if fnum != 20 or wtype != 2 or not isinstance(val, (bytes, bytearray)):
            continue
        try:
            subfields = _parse_pb(bytes(val))
        except ValueError:
            continue
        primary = "".join(
            sv.decode("utf-8", errors="replace")
            for sf, sw, sv in subfields if sf == 1 and sw == 2 and isinstance(sv, (bytes, bytearray))
        )
        if primary.strip():
            return primary
        fallback = "".join(
            sv.decode("utf-8", errors="replace")
            for sf, sw, sv in subfields if sf == 8 and sw == 2 and isinstance(sv, (bytes, bytearray))
        )
        if fallback.strip():
            return fallback
    return None


def last_agy_reply(path: str) -> str | None:
    """从 agy 会话 SQLite（steps.step_type=14/15 的 protobuf 载荷）提取最后一条助手主回复 Markdown。"""
    rows = _query_sqlite_rows(path, "SELECT step_type, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx ASC")
    messages: list[tuple[str, str]] = []
    for step_type, payload in rows:
        if not payload:
            continue
        buf = bytes(payload)
        if step_type == 14:
            joined = "\n".join(_extract_pb_utf8_strings(buf))
            if joined.strip():
                messages.append(("user", joined))
        elif step_type == 15:
            text = _decode_agy_reply_step(buf)
            if text:
                messages.append(("assistant", text))
    return _pick_main_assistant_reply(messages)


def agy_candidate_dbs(info: dict) -> list[str]:
    """Herdr 未报告 agy 的 agent_session 时，按成员工作目录从 last_conversations.json 与 summaries 库定位候选会话。"""
    root = agy_root()
    conv_dir = os.path.join(root, "conversations")
    if not os.path.isdir(conv_dir):
        return []
    raw_cwd = str(info.get("foreground_cwd") or info.get("cwd") or "").strip()
    if not raw_cwd:
        return []
    cwds: list[str] = []
    for p in (raw_cwd, os.path.realpath(raw_cwd)):
        if p and p not in cwds:
            cwds.append(p)

    cids: list[str] = []
    cache_file = os.path.join(root, "cache", "last_conversations.json")
    try:
        with open(cache_file, encoding="utf-8") as handle:
            last_map = json.load(handle)
        if isinstance(last_map, dict):
            for p in cwds:
                cid = last_map.get(p)
                if isinstance(cid, str) and cid and cid not in cids:
                    cids.append(cid)
    except (OSError, ValueError):
        pass

    summary_db = os.path.join(root, "conversation_summaries.db")
    if os.path.isfile(summary_db):
        try:
            uri_set = {f"file://{p}" for p in cwds}
            rows = _query_sqlite_rows(
                summary_db,
                "SELECT conversation_id, workspace_uris FROM conversation_summaries "
                "ORDER BY last_modified_time DESC LIMIT 50",
            )
            for cid, raw_uris in rows:
                if not isinstance(cid, str) or not cid or cid in cids:
                    continue
                try:
                    uris = json.loads(raw_uris) if isinstance(raw_uris, str) else []
                except ValueError:
                    uris = []
                if isinstance(uris, list) and any(str(u) in uri_set for u in uris):
                    cids.append(cid)
                    if len(cids) >= 5:
                        break
        except sqlite3.Error:
            pass

    paths: list[str] = []
    for cid in cids:
        db_path = os.path.join(conv_dir, f"{cid}.db")
        if os.path.isfile(db_path) and db_path not in paths:
            paths.append(db_path)
    return paths


def record_entry(record: dict) -> tuple[str, str, str] | None:
    """一行会话记录若是用户或成员的正文消息，返回 (角色, 消息标识, 文字)；否则返回 None。兼容 claude/omp/codex/droid。"""
    if record.get("isSidechain"):  # Claude 子代理的回复，不是成员自己的
        return None
    if record.get("type") == "response_item":  # codex
        message = record.get("payload") or {}
        kinds = {"output_text", "input_text", "text"}
    else:  # claude: type=assistant/user；omp、droid: type=message
        message = record.get("message") or {}
        kinds = {"text"}
    if not isinstance(message, dict):
        return None
    role = message.get("role")
    if role not in ("assistant", "user"):
        return None
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") in kinds)
    else:
        return None
    if not text.strip():
        return None
    message_id = str(message.get("id") or record.get("uuid") or record.get("id") or "")
    return (role, message_id, text)


def record_text(record: dict) -> tuple[str, str] | None:
    """一行会话记录若是成员的正文回复，返回 (消息标识, 文字)；否则返回 None。兼容 claude/omp/codex/droid。"""
    entry = record_entry(record)
    if not entry or entry[0] != "assistant":
        return None
    return entry[1], entry[2]


def _parse_record_timestamp(record: dict) -> float | None:
    """从会话记录中解析 Unix 时间戳（秒），兼容 ISO-8601 字符串与数字时间戳。"""
    raw = record.get("timestamp")
    if raw is None:
        msg = record.get("message")
        if isinstance(msg, dict):
            raw = msg.get("timestamp") or msg.get("created_at")
    if raw is None:
        raw = record.get("created_at")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def last_reply_with_meta(path: str) -> tuple[str | None, dict[str, object]]:
    """提取最后一条成员主回复及元信息（时间戳、是否位于最新非记忆检查用户指令之后等）。"""
    file_mtime: float | None = None
    try:
        file_mtime = os.path.getmtime(path)
    except OSError:
        file_mtime = None
    if path.endswith(".db"):
        # SQLite WAL 模式下新回复先写入 -wal，主 .db 的 mtime 可能滞后，取两者较大值避免误判旧回复
        try:
            wal_mtime = os.path.getmtime(f"{path}-wal")
            file_mtime = wal_mtime if file_mtime is None else max(file_mtime, wal_mtime)
        except OSError:
            pass

    if path.endswith(".db"):
        rows = _query_sqlite_rows(path, "SELECT step_type, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx ASC")
        messages: list[tuple[str, str]] = []
        for step_type, payload in rows:
            if not payload:
                continue
            buf = bytes(payload)
            if step_type == 14:
                joined = "\n".join(_extract_pb_utf8_strings(buf))
                if joined.strip():
                    messages.append(("user", joined))
            elif step_type == 15:
                txt = _decode_agy_reply_step(buf)
                if txt:
                    messages.append(("assistant", txt))
        picked_idx = _pick_main_assistant_index(messages)
        real_users = [i for i, (role, txt) in enumerate(messages) if role == "user" and txt.strip() and not _is_memory_check_prompt(txt)]
        after_last_user = picked_idx is not None and (not real_users or picked_idx > real_users[-1])
        return (
            messages[picked_idx][1] if picked_idx is not None else None,
            {
                "reply_ts": None,
                "file_mtime": file_mtime,
                "after_last_user": after_last_user,
                "last_user_text": messages[real_users[-1]][1] if real_users else "",
            },
        )

    grouped: list[list[object]] = []  # [role, message_id, [parts], last_ts]
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                rec = json.loads(line)
                found = record_entry(rec)
            except (ValueError, AttributeError):
                continue  # 成员还在写的半行，或不是对象的记录
            if not found:
                continue
            role, message_id, text = found
            rec_ts = _parse_record_timestamp(rec) if isinstance(rec, dict) else None
            if grouped and grouped[-1][0] == role and message_id and message_id == grouped[-1][1]:
                grouped[-1][2].append(text)  # type: ignore[union-attr]
                if rec_ts is not None:
                    grouped[-1][3] = rec_ts
            else:
                grouped.append([role, message_id, [text], rec_ts])
    messages = [(str(role), "".join(parts)) for role, _, parts, _ in grouped]  # type: ignore[arg-type]
    picked_idx = _pick_main_assistant_index(messages)
    real_users = [i for i, (role, txt) in enumerate(messages) if role == "user" and txt.strip() and not _is_memory_check_prompt(txt)]
    after_last_user = picked_idx is not None and (not real_users or picked_idx > real_users[-1])
    reply_ts = grouped[picked_idx][3] if picked_idx is not None else None
    return (
        messages[picked_idx][1] if picked_idx is not None else None,
        {
            "reply_ts": reply_ts,
            "file_mtime": file_mtime,
            "after_last_user": after_last_user,
            "last_user_text": messages[real_users[-1]][1] if real_users else "",
        },
    )


def last_reply(path: str) -> str | None:
    """取最后一条成员主回复（跳过 Stop Hook 的「[记忆检查]」追加回复）。agy 读 SQLite steps；其余读 JSONL。"""
    if path.endswith(".db"):
        return last_agy_reply(path)
    reply, _ = last_reply_with_meta(path)
    return reply


def squeeze(text: str) -> str:
    """去掉空白和 Markdown 标记。屏幕上这些都会被改掉，比对只看文字本身。"""
    return re.sub(r"[\s*_`#>|~\\-]", "", text)


def screen_is_scrolled_back(screen: str) -> bool:
    """检测 TUI 终端是否停在半屏未滚到底（如 Codex 的 ↓ Back to bottom · esc）。"""
    return bool(SCROLL_BACK_RE.search(screen or ""))


def _prompt_visible_on_screen(user_text: str, screen: str) -> bool:
    """核对本轮用户派活指令的特征行是否已出现在屏幕上（排除系统/模板空行）。"""
    if not user_text or not screen:
        return False
    sq_screen = squeeze(screen)
    candidates = [
        line.strip() for line in user_text.splitlines()
        if len(squeeze(line)) >= 12 and not line.strip().startswith("```")
    ]
    for cand in candidates[:6]:
        sq = squeeze(cand)
        if sq[:24] in sq_screen:
            return True
    return False


def on_screen(reply: str, screen: str) -> bool:
    """确认会话记录里的回复就是屏幕上这一轮的，防止取到上一轮的旧回复（如新任务还没开始写）。"""
    all_lines = [
        line for line in reply.split("\n")
        if line.strip() and not line.lstrip().startswith("|") and "](" not in line and "<" not in line
        and not line.strip().startswith("```")
    ]
    if not all_lines:
        return True  # 整条都是表格等无法比对的内容，不据此拒绝
    sq_screen = squeeze(screen)
    tail_lines = all_lines[-10:]  # 优先看结尾附近：常规场景最新内容在屏幕底部
    if squeeze(max(tail_lines, key=len)) in sq_screen:
        return True
    # 长回复滚在半屏/中段时，检查前中段高信息量特征行（squeeze 后 ≥16 字符防短句误撞）
    distinctive = [line for line in all_lines[:-10] if len(squeeze(line)) >= 16]
    if distinctive:
        step = max(1, len(distinctive) // 6)
        sampled = distinctive[::step][:6]
        if any(squeeze(line) in sq_screen for line in sampled):
            return True
    return False


def _check_session_path(
    path: str,
    info: dict,
    screen: str,
    *,
    min_reply_ts: float | None = None,
) -> tuple[str | None, str]:
    try:
        reply, meta = last_reply_with_meta(path)
    except (OSError, sqlite3.Error) as error:
        return None, f"读会话记录失败：{error}"
    if not reply:
        return None, f"会话记录里没有回复：{path}"

    raw_reply_ts = meta.get("reply_ts")
    raw_mtime = meta.get("file_mtime")
    effective_ts = float(raw_reply_ts) if isinstance(raw_reply_ts, (int, float)) else (
        float(raw_mtime) if isinstance(raw_mtime, (int, float)) else None
    )
    after_last_user = bool(meta.get("after_last_user", True))

    if not after_last_user:
        return None, f"会话记录中最新用户指令后尚无新回复（旧回复）：{path}"

    if min_reply_ts is not None and effective_ts is not None and effective_ts < min_reply_ts - 2.0:
        return None, f"会话记录最后一条回复早于本轮派活时间（旧回复）：{path}"

    if on_screen(reply, screen):
        return reply, path

    if after_last_user:
        if min_reply_ts is not None and effective_ts is not None and effective_ts >= min_reply_ts - 2.0:
            return reply, f"{path}（已按会话 ID 与派活时间戳核验）"
        if screen_is_scrolled_back(screen):
            last_user = str(meta.get("last_user_text") or "")
            prompt_hit = _prompt_visible_on_screen(last_user, screen)
            fresh_idle = (
                status(info) in {"idle", "done"}
                and effective_ts is not None
                and (time.time() - effective_ts) <= SCROLL_FRESH_MAX_AGE_SECONDS
            )
            if prompt_hit or fresh_idle:
                return reply, f"{path}（屏幕滚屏未到底，已按会话 ID 与时间戳核验）"

    return None, f"会话记录最后一条回复与屏幕对不上（可能是旧回复）：{path}"


def read_reply(info: dict, screen: str, *, min_reply_ts: float | None = None) -> tuple[str | None, str]:
    """返回 (原始 Markdown, 说明)。取不到时原始 Markdown 为 None，说明写原因。不因此让核对失败。"""
    session = info.get("agent_session")
    if isinstance(session, dict):
        path = session_file(session)
        if not path:
            return None, f"找不到 {session.get('agent')} 的会话记录文件"
        return _check_session_path(path, info, screen, min_reply_ts=min_reply_ts)

    # hc 原生反查：按 hwf.session / lsof / cwd + created_ms 定位各执行体会话文件
    discovered = HR.candidate_session_files(info)
    last_reason = ""
    for _sid, path in discovered:
        reply, reason = _check_session_path(path, info, screen, min_reply_ts=min_reply_ts)
        if reply is not None:
            return reply, reason
        last_reason = reason

    if info.get("agent") == "agy":
        candidates = agy_candidate_dbs(info)
        if not candidates and not discovered:
            return None, "找不到 agy 的会话记录文件"
        seen = {p for _s, p in discovered}
        for db_path in candidates:
            if db_path in seen:
                continue
            try:
                reply = last_agy_reply(db_path)
            except (OSError, sqlite3.Error) as error:
                last_reason = f"读会话记录失败：{error}"
                continue
            if not reply:
                last_reason = f"会话记录里没有回复：{db_path}"
                continue
            if on_screen(reply, screen):
                return reply, db_path
            last_reason = f"会话记录最后一条回复与屏幕对不上（可能是旧回复）：{db_path}"
        return None, last_reason or "找不到 agy 的会话记录文件"

    return None, last_reason or "未找到这个成员的会话记录文件"


def text_lines(text: str) -> int:
    return sum(1 for line in text.split("\n") if line.strip())


def comment_body(reply: str) -> tuple[str | None, str]:
    """把成员回复变成给用户的评论：摘要在前，完整内容折叠。返回 (评论正文, 说明)，不合要求时正文为 None。"""
    lines = reply.strip().split("\n")
    heads = [i for i, line in enumerate(lines) if SUMMARY_LINE.match(line)]
    fulls = [i for i, line in enumerate(lines) if FULL_LINE.match(line)]
    if heads and fulls and heads[0] < fulls[0]:
        summary = "\n".join(lines[heads[0] + 1:fulls[0]]).strip()
        full = "\n".join(lines[fulls[0] + 1:]).strip()
        if not summary:
            return None, "摘要是空的"
        if text_lines(summary) > SUMMARY_MAX_LINES:
            return None, f"摘要超过 {SUMMARY_MAX_LINES} 行"
        return f"{summary}\n\n<details><summary>完整内容</summary>\n\n{full}\n\n</details>\n", "摘要 + 折叠全文"
    if text_lines(reply) <= SUMMARY_MAX_LINES:
        return reply.strip() + "\n", "回复够短，不用折叠"
    return None, f"回复超过 {SUMMARY_MAX_LINES} 行，却没有「{SUMMARY_HEAD}」和「{FULL_HEAD}」两段"


def resolve_session_id(info: dict, reply: str | None, source: str) -> str:
    """提取成员当前有效会话标识：优先 agent_session.value，否则从已核对的会话文件路径提取。"""
    session = info.get("agent_session")
    if isinstance(session, dict):
        val = str(session.get("value") or "").strip()
        if val:
            return val
    raw_source = source.split("（", 1)[0].strip()
    if reply is not None and raw_source:
        if raw_source.endswith(".db"):
            return Path(raw_source).stem
        if raw_source.endswith(".jsonl"):
            base = os.path.basename(raw_source)
            m = re.search(r"rollout-[0-9T-]+-([0-9a-f-]{36})\.jsonl$", base)
            if m:
                return m.group(1)
            if str(info.get("agent") or "").lower() == "omp":
                return raw_source
            return Path(raw_source).stem
    return ""


def backfill_role_ledger_session(pane_id: str, session_id: str) -> bool:
    """成员首轮完成后回填 role-ledger.jsonl 中该窗格最新一条空的 session，补齐会话级独立性追踪。"""
    if not pane_id or not session_id:
        return False
    env_dir = os.environ.get("HWF_STATE_DIR")
    path = (Path(env_dir) if env_dir else Path.home() / ".hwf/state") / "role-ledger.jsonl"
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    updated = False
    for idx in range(len(lines) - 1, -1, -1):
        raw = lines[idx].strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict) or str(item.get("pane_id") or "") != pane_id:
            continue
        existing = str(item.get("session") or "").strip()
        if existing:
            break  # 仅补齐最新一条未写 session 的领取记录，不改写更早任务的历史条目
        item["session"] = session_id
        lines[idx] = json.dumps(item, ensure_ascii=False)
        updated = True
        break
    if not updated:
        return False
    try:
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("target")
    parser.add_argument("outfile")
    parser.add_argument("--lines", type=int, default=400)
    parser.add_argument("--tail", type=int, default=40)
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--min-reply-ts", type=float, default=None, help="本轮派活时间戳（Unix 秒），滚屏对不上时按会话 ID 与时间戳核验")
    opts = parser.parse_args()

    sleep_s = max(opts.interval, 15)
    settled = {"idle", "done"}
    with AL.ActiveWorkGuard(kind="member-settle", target=opts.target, install_signal_handlers=True):
        first_status = status(agent_info(opts.target))
        first_screen = read_screen(opts.target, opts.lines)
        time.sleep(sleep_s)
        info = agent_info(opts.target)
        second_status = status(info)
        screen = read_screen(opts.target, opts.lines)
        # 第一次读还在收尾或刚滚屏、第二次已进入 idle/done 时，补等一轮确认连续两次稳定，省掉调度者额外空转一轮。
        if second_status in settled and not (first_status in settled and body(first_screen) == body(screen)):
            time.sleep(sleep_s)
            third_info = agent_info(opts.target)
            first_status, first_screen = second_status, screen
            info = third_info
            second_status = status(info)
            screen = read_screen(opts.target, opts.lines)

        reply, source = read_reply(info, screen, min_reply_ts=opts.min_reply_ts)
        session_id = resolve_session_id(info, reply, source)
        if session_id:
            tid = str(info.get("pane_id") or "")
            backfill_role_ledger_session(tid, session_id)
            if tid and not (info.get("labels") or {}).get("hwf.session"):
                HR.persist_session_label(tid, session_id, binary=_hc_bin())
        result = reply if reply is not None else screen
        if not result.endswith("\n"):
            result += "\n"
        os.makedirs(os.path.dirname(os.path.abspath(opts.outfile)), exist_ok=True)
        with open(opts.outfile, "w", encoding="utf-8") as handle:
            handle.write(result)
        with open(f"{opts.outfile}.screen", "w", encoding="utf-8") as handle:
            handle.write(screen)

        stable = body(first_screen) == body(screen)
        verdicts = [line.strip() for line in result.split("\n") if VERDICT.match(line)]
        finished = first_status in settled and second_status in settled and stable

        print(f"status: {first_status} -> {second_status} | screen stable: {'yes' if stable else 'no'} | "
              f"finished: {'yes' if finished else 'no'}")
        print(f"saved: {opts.outfile} ({result.count(chr(10))} lines)")
        if reply is not None:
            print(f"format: markdown（成员原文，来自 {source}）")
            comment, why = comment_body(reply)
            if comment is None:
                print(f"comment: none（{why}）")
            else:
                with open(f"{opts.outfile}.comment.md", "w", encoding="utf-8") as handle:
                    handle.write(comment)
                print(f"comment: {opts.outfile}.comment.md（{why}）")
        else:
            print(f"format: screen（屏幕文字，排版已损坏，转贴时要注明）| 原因：{source}")
        print(f"verdict line: {verdicts[-1] if verdicts else 'none'}")
        if second_status == "blocked":
            print("--- blocked: visible ---")
            print(HR.read_screen(opts.target, lines=0, visible_only=True, binary=_hc_bin(), timeout=30).rstrip())
        print(f"--- last {opts.tail} lines ---")
        print("\n".join(result.rstrip("\n").split("\n")[-opts.tail:]))
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - 入口脚本统一报错退出
        print(f"member-settle failed: {error}", file=sys.stderr)
        sys.exit(1)
