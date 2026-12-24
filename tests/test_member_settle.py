"""聚焦验证成员结果收取：优先取会话记录里的原始 Markdown，取不到或对不上才退回屏幕文字。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "member_settle", Path(__file__).resolve().parents[1] / "scripts/member-settle.py"
)
assert SPEC is not None and SPEC.loader is not None
SETTLE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SETTLE
SPEC.loader.exec_module(SETTLE)


def claude(text: str, message_id: str = "m1", **extra: object) -> dict:
    return {"type": "assistant", "message": {"id": message_id, "role": "assistant",
                                             "content": [{"type": "text", "text": text}]}, **extra}


def omp(text: str, record_id: str = "r1") -> dict:
    return {"type": "message", "id": record_id, "message": {"role": "assistant",
                                                            "content": [{"type": "text", "text": text}]}}


def codex(text: str, message_id: str = "c1") -> dict:
    return {"type": "response_item", "payload": {"type": "message", "id": message_id, "role": "assistant",
                                                 "content": [{"type": "output_text", "text": text}]}}


class SessionCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, {"HWF_STATE_DIR": str(self.dir / "hwf-state")})
        env.start()
        self.addCleanup(env.stop)

    def write(self, name: str, *records: object) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


class LastReplyTest(SessionCase):
    def test_each_agent_format(self) -> None:
        for record in (claude("## 结论"), omp("## 结论"), codex("## 结论")):
            self.assertEqual(SETTLE.last_reply(str(self.write("s.jsonl", record))), "## 结论")

    def test_takes_last_reply_not_earlier_ones(self) -> None:
        path = self.write("s.jsonl", claude("先看代码", "m1"), {"type": "user", "message": {"role": "user"}},
                          claude("最终结论", "m2"))
        self.assertEqual(SETTLE.last_reply(str(path)), "最终结论")

    def test_joins_records_of_same_message(self) -> None:
        path = self.write("s.jsonl", claude("上半", "m1"), claude("下半", "m1"))
        self.assertEqual(SETTLE.last_reply(str(path)), "上半下半")

    def test_skips_subagent_and_bad_lines(self) -> None:
        path = self.write("s.jsonl", claude("成员回复", "m1"), claude("子代理", "m2", isSidechain=True), '{"半行', "[1]")
        self.assertEqual(SETTLE.last_reply(str(path)), "成员回复")

    def test_tool_only_record_does_not_replace_reply(self) -> None:
        tool = {"type": "assistant", "message": {"id": "m2", "role": "assistant",
                                                 "content": [{"type": "tool_use", "name": "Bash"}]}}
        self.assertEqual(SETTLE.last_reply(str(self.write("s.jsonl", claude("回复"), tool))), "回复")

    def test_skips_trailing_memory_check_hook_reply_across_agents(self) -> None:
        # Codex #518 真实事故：成员交完主汇报后被 Stop Hook [记忆检查] 顶成 1 行「无需记忆」
        codex_user = lambda text: {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        }
        codex_path = self.write(
            "codex-mem.jsonl",
            codex_user("请先完整阅读任务书并执行开发"),
            codex("## 开发完成\n\n已提交 834034e1，单测 21/21 通过。\n\n完成", "c1"),
            codex_user('<hook_prompt hook="Stop">[记忆检查] 先判断是否需要写入共用记忆库...</hook_prompt>'),
            codex("无需记忆。本轮为单次功能需求实现。", "c2"),
        )
        self.assertEqual(
            SETTLE.last_reply(str(codex_path)),
            "## 开发完成\n\n已提交 834034e1，单测 21/21 通过。\n\n完成",
        )

        # Claude：即便是成员被 [记忆检查] 拦下并真的写了一条记忆，也仍返回被拦截前的交付主汇报
        claude_user = lambda text: {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
        claude_path = self.write(
            "claude-mem.jsonl",
            claude_user("请按任务书评审"),
            claude("## 评审结论\n\n通过", "m1"),
            claude_user("[记忆检查] 核对是否有值得沉淀的教训"),
            claude("已写入记忆并推送。", "m2"),
        )
        self.assertEqual(SETTLE.last_reply(str(claude_path)), "## 评审结论\n\n通过")

        # 正常二轮派活（中间为普通用户指令而非 [记忆检查]），必须返回二轮新回复、绝不误回溯
        normal_path = self.write(
            "normal-r2.jsonl",
            codex_user("第一轮开发"),
            codex("第一轮长报告", "c1"),
            codex_user("请补两条边界测试"),
            codex("已补完，提交 0f6a49a3。\n\n完成", "c2"),
        )
        self.assertEqual(SETTLE.last_reply(str(normal_path)), "已补完，提交 0f6a49a3。\n\n完成")

        # 全场仅有一条助手回复时原样保留
        only_skip = self.write("only-skip.jsonl", codex("无需记忆。", "c1"))
        self.assertEqual(SETTLE.last_reply(str(only_skip)), "无需记忆。")


class SessionFileTest(SessionCase):
    def test_path_kind(self) -> None:
        path = self.write("omp.jsonl", omp("x"))
        self.assertEqual(SETTLE.session_file({"agent": "omp", "kind": "path", "value": str(path)}), str(path))
        self.assertIsNone(SETTLE.session_file({"agent": "omp", "kind": "path", "value": str(self.dir / "无")}))

    def test_claude_and_codex_ids(self) -> None:
        cl = self.write("claude/projects/-x/abc.jsonl", claude("x"))
        co = self.write("codex/sessions/2026/11/05/rollout-2026-abc.jsonl", codex("x"))
        env = {"CLAUDE_CONFIG_DIR": str(self.dir / "claude"), "CODEX_HOME": str(self.dir / "codex")}
        with patch.dict(os.environ, env):
            self.assertEqual(SETTLE.session_file({"agent": "claude", "kind": "id", "value": "abc"}), str(cl))
            self.assertEqual(SETTLE.session_file({"agent": "codex", "kind": "id", "value": "abc"}), str(co))
            self.assertIsNone(SETTLE.session_file({"agent": "other", "kind": "id", "value": "abc"}))


    def test_droid_id_and_record_format(self) -> None:
        reply = {"type": "message", "id": "d2", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "想"}, {"type": "text", "text": "## 结论"}]}}
        tool = {"type": "message", "id": "d3", "message": {"role": "assistant", "content": [{"type": "tool_use"}]}}
        path = self.write("home/.factory/sessions/-Users-x-repo/abc.jsonl", reply, tool,
                          {"type": "agent_turn_outcome", "reason": "completed"})
        with patch.dict(os.environ, {"HOME": str(self.dir / "home")}):
            found = SETTLE.session_file({"agent": "droid", "kind": "id", "value": "abc"})
        self.assertEqual(found, str(path))
        self.assertEqual(SETTLE.last_reply(found), "## 结论")

    def test_pi_session_lookup_custom_message_memory_skip_and_ledger_backfill(self) -> None:
        sid = "01a2a703-4d41-72a1-a796-0bcbfc4b148c"
        repo_dir = self.dir / "repo-pi"
        repo_dir.mkdir()
        real_repo = os.path.realpath(repo_dir)
        pi_root = self.dir / "pi-agent"
        enc = SETTLE.HR.encode_pi_project_dir(real_repo)
        review_md = "## 给用户的摘要\n\n核对通过。\n\n## 完整内容\n\n常规评审通过\n是否需要升级架构师：否"
        path = self.write(
            f"pi-agent/sessions/{enc}/2026-12-24T08-00-00-000Z_{sid}.jsonl",
            {"type": "session", "version": 3, "id": sid, "cwd": real_repo},
            {"type": "message", "id": "u1", "timestamp": "2026-12-24T08:00:01.000Z",
             "message": {"role": "user", "content": [{"type": "text", "text": "执行第 1 轮代码评审"}]}},
            {"type": "message", "id": "a1", "timestamp": "2026-12-24T08:00:05.000Z",
             "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "分析 diff"},
                                                          {"type": "text", "text": review_md}]}},
            {"type": "custom_message", "id": "m1", "customType": "shared-memory-write-check",
             "content": "[记忆检查] 核对是否漏记长期经验", "display": True},
            {"type": "message", "id": "a2", "timestamp": "2026-12-24T08:00:08.000Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "已写入记忆并提交推送。"}]}},
        )
        with patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(pi_root)}, clear=False):
            os.environ.pop("PI_CODING_AGENT_SESSION_DIR", None)
            self.assertEqual(SETTLE.session_file({"agent": "pi", "kind": "id", "value": sid}), str(path))
            self.assertEqual(SETTLE.last_reply(str(path)), review_md)
            reply, source = SETTLE.read_reply(
                {"agent": "pi", "cwd": str(repo_dir), "agent_status": "done", "labels": {}},
                "核对通过。\n常规评审通过\n是否需要升级架构师：否\n",
            )
            self.assertEqual(reply, review_md)
            self.assertEqual(source, str(path))
            resolved_sid = SETTLE.resolve_session_id({"agent": "pi", "pane_id": "t9"}, reply, source)
            self.assertEqual(resolved_sid, str(path))

        # PI_CODING_AGENT_SESSION_DIR 平铺目录按 id 查找
        flat_path = self.write(f"pi-flat/2026-12-24T08-00-00-000Z_{sid}.jsonl", omp("## 平铺结论"))
        with patch.dict(os.environ, {"PI_CODING_AGENT_SESSION_DIR": str(self.dir / "pi-flat")}):
            self.assertEqual(SETTLE.session_file({"agent": "pi", "kind": "id", "value": sid}), str(flat_path))


class OnScreenTest(unittest.TestCase):
    def test_matches_hard_wrapped_screen_without_markup(self) -> None:
        reply = "## 结论\n\n**不一定要改**，取决于 `html` 入口指什么，以及 Agent 怎么转换。\n\n完成"
        screen = "⏺ 结论\n\n  不一定要改，取决于 html 入口\n  指什么，以及 Agent 怎么转换。\n\n  完成\n"
        self.assertTrue(SETTLE.on_screen(reply, screen))

    def test_rejects_older_reply(self) -> None:
        self.assertFalse(SETTLE.on_screen("上一轮的结论写在这里", "这一轮还没写完\n"))

    def test_table_only_reply_is_not_rejected(self) -> None:
        self.assertTrue(SETTLE.on_screen("| a | b |\n|---|---|\n| 1 | 2 |", "┌──┐\n"))


class CommentBodyTest(unittest.TestCase):
    def test_summary_first_and_full_folded(self) -> None:
        body, _ = SETTLE.comment_body("## 给用户的摘要\n\n能做，选 A。\n\n## 完整内容\n\n| a |\n|---|\n\n完成\n")
        self.assertEqual(body, "能做，选 A。\n\n<details><summary>完整内容</summary>\n\n| a |\n|---|\n\n完成\n\n</details>\n")

    def test_short_reply_used_as_is(self) -> None:
        self.assertEqual(SETTLE.comment_body("一句话结论\n\n完成")[0], "一句话结论\n\n完成\n")

    def test_long_reply_without_summary_is_refused(self) -> None:
        body, why = SETTLE.comment_body("\n".join(f"第 {i} 行" for i in range(16)))
        self.assertIsNone(body)
        self.assertIn("给用户的摘要", why)

    def test_too_long_summary_is_refused(self) -> None:
        summary = "\n".join(f"第 {i} 行" for i in range(16))
        self.assertIsNone(SETTLE.comment_body(f"## 给用户的摘要\n{summary}\n## 完整内容\n全文")[0])

    def test_heading_level_and_bold_variants_are_accepted(self) -> None:
        full_lines = "\n".join(f"详情 {i}" for i in range(20))
        for summary_head, full_head in (
            ("### 给用户的摘要：", "### 完整内容"),
            ("**用户摘要**：", "**完整内容：**"),
            ("#### 给用户摘要", "## 完整内容："),
        ):
            body, why = SETTLE.comment_body(f"{summary_head}\n\n简短结论。\n\n{full_head}\n\n{full_lines}\n")
            self.assertIsNotNone(body, msg=f"failed on {summary_head} / {full_head}: {why}")
            self.assertTrue(body.startswith("简短结论。\n\n<details><summary>完整内容</summary>"))


class MainTest(SessionCase):
    def settle(self, session: object, screen: str) -> tuple[str, Path]:
        info = {"agent_status": "idle"}
        if session is not None:
            info["agent_session"] = session

        out = self.dir / "reviews" / "r1.md"
        with patch.object(SETTLE.HR, "get_terminal", return_value=info), \
                patch.object(SETTLE.HR, "read_screen", return_value=screen), \
                patch.object(SETTLE.time, "sleep"), \
                patch.object(sys, "argv", ["member-settle", "arch", str(out)]), \
                patch("builtins.print") as printed:
            self.assertEqual(SETTLE.main(), 0)
        return "\n".join(str(c.args[0]) for c in printed.call_args_list), out

    def test_writes_raw_markdown_and_keeps_screen(self) -> None:
        path = self.write("s.jsonl", claude("| a |\n|---|\n\n## 结论写在这一行\n\n通过"))
        printed, out = self.settle({"agent": "omp", "kind": "path", "value": str(path)}, "⏺ 结论写在这一行\n通过\n")
        self.assertEqual(out.read_text(encoding="utf-8"), "| a |\n|---|\n\n## 结论写在这一行\n\n通过\n")
        self.assertEqual(Path(f"{out}.screen").read_text(encoding="utf-8"), "⏺ 结论写在这一行\n通过\n")
        self.assertIn("format: markdown", printed)
        self.assertIn("verdict line: 通过", printed)
        self.assertEqual(Path(f"{out}.comment.md").read_text(encoding="utf-8"), out.read_text(encoding="utf-8"))

    def test_falls_back_to_screen_and_says_why(self) -> None:
        for session in (None, {"agent": "omp", "kind": "path", "value": str(self.dir / "无")}):
            printed, out = self.settle(session, "屏幕文字\n")
            self.assertEqual(out.read_text(encoding="utf-8"), "屏幕文字\n")
            self.assertIn("format: screen", printed)

    def test_stale_reply_falls_back_to_screen(self) -> None:
        path = self.write("s.jsonl", claude("上一轮的旧结论"))
        printed, out = self.settle({"agent": "omp", "kind": "path", "value": str(path)}, "新一轮的屏幕\n")
        self.assertEqual(out.read_text(encoding="utf-8"), "新一轮的屏幕\n")
        self.assertIn("format: screen", printed)

    def test_codex_scroll_back_preserves_markdown_via_session_and_timestamp(self) -> None:
        now = SETTLE.time.time()
        ts_old = "2026-12-01T13:30:00.000Z"
        ts_new = SETTLE.datetime.fromtimestamp(now, tz=SETTLE.datetime.now().astimezone().tzinfo).isoformat()
        codex_user = lambda text, ts: {
            "type": "response_item",
            "timestamp": ts,
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        }
        codex_asst = lambda text, mid, ts: {
            "type": "response_item",
            "timestamp": ts,
            "payload": {"type": "message", "id": mid, "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        }
        r2_md = "## 给用户的摘要\n\n第 2 轮已确认四项问题全部关闭。\n\n## 完整内容\n\n常规评审通过\n是否需要升级架构师：否"
        path = self.write(
            "codex-scroll.jsonl",
            codex_user("请对 release-549...11111111 执行第 1 轮独立代码评审", ts_old),
            codex_asst("第 1 轮阻断项说明\n常规评审需修改", "c1", ts_old),
            codex_user("请对 release-549...20efdb18 执行第 2 轮独立代码评审，严格按输出契约写明结论行。", ts_new),
            codex_asst(r2_md, "c2", ts_new),
        )
        # 复现 #549 web-v1-r2 真实屏幕：停在上一轮末尾 + 新一轮 prompt + ↓ Back to bottom
        scrolled_screen = (
            "  常规评审需修改\n"
            "  Worked for 4m 25s\n\n"
            "› 请对 release-549...20efdb18 执行第 2 轮独立代码评审，严格按输出契约写明结论行。\n"
            "• 我会按 scoped-code-review 逐项检查。\n"
            "  New activity · ↓ Back to bottom · esc\n"
        )
        session = {"agent": "omp", "kind": "path", "value": str(path)}
        # 1) 不传 min_reply_ts，仅靠滚屏标记 + 会话 ID/时间戳/本轮 prompt 即可保留第 2 轮完整 Markdown
        reply, source = SETTLE.read_reply({"agent_status": "idle", "agent_session": session}, scrolled_screen)
        self.assertEqual(reply, r2_md)
        self.assertIn("滚屏未到底", source)

        # 2) 传入派活时间戳 min_reply_ts（略早于回复写入时刻），哪怕屏幕没有任何滚屏提示也能安全保留原文
        reply2, source2 = SETTLE.read_reply(
            {"agent_status": "idle", "agent_session": session},
            "只截到残缺的旧表格边界\n",
            min_reply_ts=now - 5.0,
        )
        self.assertEqual(reply2, r2_md)
        self.assertIn("派活时间戳核验", source2)

        # 3) 若回复时间戳明显早于本轮派活时间（真正旧回复），即使有滚屏标记也绝不放行
        reply3, reason3 = SETTLE.read_reply(
            {"agent_status": "idle", "agent_session": session},
            scrolled_screen,
            min_reply_ts=now + 60.0,
        )
        self.assertIsNone(reply3)
        self.assertIn("早于本轮派活时间", reason3)

        # 4) 若最后一条用户指令之后尚无助手新回复（after_last_user=False），绝不把上一轮旧回复当本轮
        pending_path = self.write(
            "codex-pending.jsonl",
            codex_user("第一轮评审", ts_old),
            codex_asst("第一轮结论\n常规评审需修改", "c1", ts_old),
            codex_user("请对 release-549...33333333 执行第 2 轮独立代码评审，严格按输出契约写明结论行。", ts_new),
        )
        pending_session = {"agent": "omp", "kind": "path", "value": str(pending_path)}
        reply4, _ = SETTLE.read_reply({"agent_status": "idle", "agent_session": pending_session}, scrolled_screen)
        self.assertIsNone(reply4)

    def test_long_reply_scrolled_to_middle_still_matches_on_screen(self) -> None:
        lines = [f"第 {i} 条核对项：国际 PC 公共报价入口已排除月付试用券（校验 {i}）" for i in range(1, 25)]
        reply = "\n".join(lines) + "\n\n常规评审通过"
        middle_screen = "\n".join(lines[5:12]) + "\n"
        self.assertTrue(SETTLE.on_screen(reply, middle_screen))

    def test_working_to_idle_transition_rechecks_once_and_finishes(self) -> None:
        path = self.write("s.jsonl", claude("最终结论\n\n通过"))
        session = {"agent": "omp", "kind": "path", "value": str(path)}
        statuses = iter(["working", "idle", "idle"])
        current_status = "working"
        sleeps: list[int] = []

        def fake_get(_target: str, **_kw: object) -> dict:
            nonlocal current_status
            current_status = next(statuses)
            return {"agent_status": current_status, "agent_session": session}

        def fake_read(_target: str, **_kw: object) -> str:
            if current_status == "working":
                return "正在输出...\n\n\n\n状态栏\n"
            return "⏺ 最终结论\n通过\n\n\n\n状态栏\n"

        out = self.dir / "reviews" / "transition.md"
        with patch.object(SETTLE.HR, "get_terminal", side_effect=fake_get), \
                patch.object(SETTLE.HR, "read_screen", side_effect=fake_read), \
                patch.object(SETTLE.time, "sleep", sleeps.append), \
                patch.object(sys, "argv", ["member-settle", "arch", str(out)]), \
                patch("builtins.print") as printed:
            self.assertEqual(SETTLE.main(), 0)
        output = "\n".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertEqual(sleeps, [15, 15])
        self.assertIn("status: idle -> idle | screen stable: yes | finished: yes", output)
        self.assertIn("verdict line: 通过", output)


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _agy_reply_step(text: str | None = None, thinking: str = "") -> bytes:
    inner = bytearray()
    if text is not None:
        inner.extend(_pb_bytes(1, text.encode("utf-8")))
    if thinking:
        inner.extend(_pb_bytes(3, thinking.encode("utf-8")))
    return _pb_bytes(20, bytes(inner))


class AgySessionTest(SessionCase):
    def _create_agy_db(self, root: Path, cid: str, steps: list[tuple[int, int, bytes]]) -> Path:
        db_path = root / "conversations" / f"{cid}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, step_payload blob)")
        conn.executemany("INSERT INTO steps (idx, step_type, step_payload) VALUES (?, ?, ?)", steps)
        conn.commit()
        conn.close()
        return db_path

    def test_extracts_agy_markdown_via_cwd_cache_and_summaries_fallback(self) -> None:
        root = self.dir / "agy"
        work_dir = self.dir / "repo"
        work_dir.mkdir()
        real_work = os.path.realpath(work_dir)
        # 最新会话只有一轮旧回复，次新会话才是当前屏幕上的回复（验证 on_screen 校验与候选回退）
        cid_new = "conv-newer"
        cid_match = "conv-match"
        self._create_agy_db(root, cid_new, [(1, 15, _agy_reply_step("别的窗格的回复内容"))])
        reply_md = "## 给用户的摘要\n\n**方案可行**，已核对 `config.yaml`。\n\n## 完整内容\n\n| 项 | 值 |\n|---|---|\n| 模型 | Neon |\n\n通过"
        match_db = self._create_agy_db(root, cid_match, [
            (0, 14, b""),
            (1, 15, _agy_reply_step("上一轮草稿")),
            (2, 15, _agy_reply_step(reply_md, thinking="thought")),
            (3, 15, _agy_reply_step(None, thinking="tool call only")),
        ])

        cache = root / "cache" / "last_conversations.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({real_work: cid_new}), encoding="utf-8")

        summary_db = root / "conversation_summaries.db"
        sconn = sqlite3.connect(summary_db)
        sconn.execute("CREATE TABLE conversation_summaries (conversation_id text, workspace_uris text, last_modified_time text)")
        sconn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            (cid_new, json.dumps([f"file://{real_work}"]), "2026-11-26 10:00:00+00:00"),
        )
        sconn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            (cid_match, json.dumps([f"file://{real_work}"]), "2026-11-26 09:59:00+00:00"),
        )
        sconn.commit()
        sconn.close()

        screen = "  给用户的摘要\n\n  方案可行，已核对 config.yaml。\n\n  完整内容\n\n  通过\n"
        with patch.dict(os.environ, {"AGY_CONFIG_DIR": str(root)}):
            reply, source = SETTLE.read_reply({"agent": "agy", "cwd": str(work_dir)}, screen)
            self.assertEqual(reply, reply_md)
            self.assertEqual(source, str(match_db))

            # 未来 Herdr 直接返回 agent_session 时也能定位
            found = SETTLE.session_file({"agent": "agy", "kind": "id", "value": cid_match})
            self.assertEqual(found, str(match_db))
            self.assertEqual(SETTLE.last_reply(found), reply_md)

            # 屏幕与所有候选会话都对不上时安全退回屏幕文字
            miss, reason = SETTLE.read_reply({"agent": "agy", "cwd": str(work_dir)}, "完全不相关的屏幕文字\n")
            self.assertIsNone(miss)
            self.assertIn("与屏幕对不上", reason)

    def test_reads_active_wal_and_falls_back_to_snapshot_copy_on_lock_error(self) -> None:
        root = self.dir / "agy-wal"
        db_path = self._create_agy_db(root, "conv-wal", [(1, 15, _agy_reply_step("旧回复（已落主库）"))])
        # 开启 WAL 并在不 checkpoint 的情况下提交新回复，模拟 agy 进程正持有活跃 WAL
        writer = sqlite3.connect(db_path)
        try:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            wal_reply = "## 给用户的摘要\n\nWAL 最新分析原文，含 `CanvasV2View.vue:120`。\n\n## 完整内容\n\n通过"
            writer.execute(
                "INSERT INTO steps (idx, step_type, step_payload) VALUES (?, ?, ?)",
                (2, 15, _agy_reply_step(wal_reply)),
            )
            writer.commit()
            self.assertTrue(Path(f"{db_path}-wal").is_file())

            # 1) 常规路径直接读到 WAL 最新回复
            self.assertEqual(SETTLE.last_agy_reply(str(db_path)), wal_reply)

            # 2) 模拟第 1 层直连查询抛 unable to open database file（#517 真实故障）：
            #    自动回退到临时快照拷贝（.db + .db-wal）仍能完整读出最新 WAL 原文
            real_connect = SETTLE._connect_sqlite_ro
            calls = {"n": 0}

            def flaky_connect(p: str) -> sqlite3.Connection:
                calls["n"] += 1
                if p == str(db_path):
                    raise sqlite3.OperationalError("unable to open database file")
                return real_connect(p)

            with patch.object(SETTLE, "_connect_sqlite_ro", side_effect=flaky_connect):
                self.assertEqual(SETTLE.last_agy_reply(str(db_path)), wal_reply)
            self.assertGreaterEqual(calls["n"], 2)

            # 3) 模拟前两层均失败时，仍可通过第 3 层 immutable=1 兜底读出主库已落盘内容
            with patch.object(SETTLE, "_connect_sqlite_ro", side_effect=sqlite3.OperationalError("database is locked")):
                self.assertEqual(SETTLE.last_agy_reply(str(db_path)), "旧回复（已落主库）")

            # 4) 已安装 herdr antigravity-cli 集成且上报 agent_session 时，主 .db mtime 滞后但 -wal 更新，
            #    read_reply(..., min_reply_ts=...) 必须按 -wal 的 mtime 放行最新回复
            wal_path = Path(f"{db_path}-wal")
            now = time.time()
            os.utime(db_path, (now - 300.0, now - 300.0))
            os.utime(wal_path, (now, now))
            with patch.dict(os.environ, {"AGY_CONFIG_DIR": str(root)}):
                reply_wal, src_wal = SETTLE.read_reply(
                    {
                        "agent": "agy",
                        "agent_status": "done",
                        "agent_session": {
                            "agent": "agy",
                            "kind": "id",
                            "source": "herdr:antigravity_cli",
                            "value": "conv-wal",
                        },
                    },
                    "只截到残缺的旧表格边界\n",
                    min_reply_ts=now - 5.0,
                )
            self.assertEqual(reply_wal, wal_reply)
            self.assertIn("派活时间戳核验", src_wal)
        finally:
            writer.close()

    def test_agy_skips_trailing_memory_check_reply(self) -> None:
        root = self.dir / "agy-mem"
        main_md = "## 给用户的摘要\n\n方案 A 清晰可行。\n\n## 完整内容\n\n通过"
        db_path = self._create_agy_db(root, "conv-mem", [
            (0, 14, _pb_bytes(1, "请分析 issue #518".encode("utf-8"))),
            (1, 15, _agy_reply_step(main_md)),
            (2, 14, _pb_bytes(1, "[记忆检查] 先判断是否需要写入共用记忆库".encode("utf-8"))),
            (3, 15, _agy_reply_step("无需记忆。本轮为单次分析。")),
        ])
        self.assertEqual(SETTLE.last_agy_reply(str(db_path)), main_md)

    def test_backfills_empty_role_ledger_session_for_codex_and_agy_without_overwriting_existing(self) -> None:
        ledger = Path(os.environ["HWF_STATE_DIR"]) / "role-ledger.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"issue": "#519", "profile": "dev", "name": "i519-dev", "pane_id": "w18:pD", "session": "old-sess"},
            {"issue": "#520", "profile": "dev", "name": "i520-dev", "pane_id": "w18:pD", "session": ""},
            {"issue": "#520", "profile": "arch", "name": "i520-arch", "pane_id": "w18:pA", "session": ""},
        ]
        ledger.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

        # 1. codex 从 agent_session.value 提取并只回填最新一条空记录
        codex_sid = SETTLE.resolve_session_id(
            {"pane_id": "w18:pD", "agent_session": {"agent": "codex", "value": "019e-codex-sess"}},
            "ok",
            "/tmp/rollout.jsonl",
        )
        self.assertEqual(codex_sid, "019e-codex-sess")
        self.assertTrue(SETTLE.backfill_role_ledger_session("w18:pD", codex_sid))
        # 2. agy 从 .db 路径提取会话 UUID
        agy_sid = SETTLE.resolve_session_id(
            {"pane_id": "w18:pA", "agent": "agy", "agent_session": None},
            "ok",
            "/tmp/conversations/7be3496a-uuid.db",
        )
        self.assertEqual(agy_sid, "7be3496a-uuid")
        self.assertTrue(SETTLE.backfill_role_ledger_session("w18:pA", agy_sid))
        # 3. 已有 session 的窗格不再覆盖
        self.assertFalse(SETTLE.backfill_role_ledger_session("w18:pD", "another-sess"))

        loaded = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(loaded[0]["session"], "old-sess")
        self.assertEqual(loaded[1]["session"], "019e-codex-sess")
        self.assertEqual(loaded[2]["session"], "7be3496a-uuid")


if __name__ == "__main__":
    unittest.main()
