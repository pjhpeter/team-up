import importlib.util
import json
from datetime import datetime
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


def load_module(name: str, filename: str):
    path = Path(__file__).resolve().parents[1] / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retro_mod = load_module("retrospect", "retrospect.py")
inbox_mod = load_module("gitlab_inbox_for_retro", "gitlab-inbox.py")


def ts_of(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, 0).timestamp()


SAMPLE_MODEL_JSON = json.dumps(
    {
        "headline": "本周期整体交付顺畅，主要摩擦在飞书桥失效群重复补读与个别任务评审多轮往返。",
        "problem_plain": "机器人已被移出某个旧群，但每次重连还在尝试补读该群历史，白白刷报错日志。",
        "solution_plain": "遇到飞书 230002 不在群内错误时自动清理该群历史游标，不再每轮空转。",
        "why_plain": "减少无效接口请求和报错噪音，避免掩盖真正需要人工处理的桥接故障。",
        "items": [
            {
                "priority": "P1",
                "area": "飞书桥",
                "title": "清理已退群的补读游标",
                "symptom_and_evidence": "本周期 oc_dead 群触发 2 次 230002 Bot/User can NOT be out of the chat",
                "root_cause": "feishu-bridge.py poll_history 未在 230002 时移除失效群游标",
                "action": "在 feishu-bridge.py 捕获 230002 时清理对应 history_cursors 键",
                "effort": "小",
            },
            {
                "priority": "P2",
                "area": "收件箱",
                "title": "拉取长评论列表偶发超时",
                "symptom_and_evidence": "收件箱轮询 issues/496/notes 出现 1 次 30s 超时",
                "root_cause": "单页拉取 100 条大体积评论偶发网络抖动",
                "action": "保持增量容错并观察是否集中在特定大工单",
                "effort": "小",
            },
        ],
    },
    ensure_ascii=False,
)


class RetrospectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True)
        self.repo_dir = self.root / "web-v1"
        (self.repo_dir / ".hwf" / "tmp").mkdir(parents=True)
        self.files = retro_mod.Files(self.state_dir)
        self.cfg = {
            "host": "git.example",
            "allowed_users": ["pengjh"],
            "projects": {"frontend/web-v1": str(self.repo_dir)},
            "retrospect": {
                "enabled": True,
                "weekdays": [1, 4],  # Tue=1, Fri=4
                "hour": 12,
                "minute": 0,
                "tool": "agy",
                "model": "gemini-4-neon-high",
                "reasoning_effort": "high",
                "fallbacks": [],
                "max_attempts_per_slot": 3,
                "retry_backoff_s": 600,
            },
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_due_slots_tuesday_and_friday_noon(self) -> None:
        # 2026-11-23 is Monday -> latest due slot is Fri 2026-11-20 12:00, prev is Tue 2026-11-17 12:00
        mon_ts = ts_of(2026, 11, 23, 13, 0)
        (cur_id, _), (prev_id, _) = retro_mod.due_slots(mon_ts, [1, 4], 12, 0)
        self.assertEqual(cur_id, "2026-11-20-12:00")
        self.assertEqual(prev_id, "2026-11-17-12:00")

        # Tue 2026-11-24 11:59 -> still Fri 2026-11-20 12:00
        before_noon = ts_of(2026, 11, 24, 11, 59)
        (cur_id2, _), _ = retro_mod.due_slots(before_noon, [1, 4], 12, 0)
        self.assertEqual(cur_id2, "2026-11-20-12:00")

        # Tue 2026-11-24 12:00 -> flips to Tue 2026-11-24 12:00
        at_noon = ts_of(2026, 11, 24, 12, 0)
        (cur_id3, _), (prev_id3, _) = retro_mod.due_slots(at_noon, [1, 4], 12, 0)
        self.assertEqual(cur_id3, "2026-11-24-12:00")
        self.assertEqual(prev_id3, "2026-11-20-12:00")

    def test_first_boot_sets_watermark_then_runs_on_tuesday_and_catches_up_after_sleep(self) -> None:
        calls: list[list[str]] = []
        feishu_sent: list[str] = []
        self.files.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_1"}}))

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            exe = Path(cmd[0]).name
            if exe == "agy":
                self.assertIn("--model", cmd)
                self.assertIn("gemini-4-neon-high", cmd)
                self.assertIn("high", cmd)
                self.assertEqual(cmd[-2], "-p")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"```json\n{SAMPLE_MODEL_JSON}\n```", stderr="")
            if exe == "lark-cli":
                feishu_sent.append(kwargs.get("input", ""))
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "data": {"message_id": "om_1"}}', stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not mocked")

        now_box = [ts_of(2026, 11, 23, 14, 0)]  # Monday afternoon
        retro = retro_mod.Retrospect(
            self.cfg,
            files=self.files,
            run=fake_run,
            now=lambda: now_box[0],
            hwf_home=self.root,
        )

        # 1. Monday first tick only initializes watermark, does NOT invoke agy
        self.assertIsNone(retro.tick())
        self.assertEqual(retro.state["last_slot"], "2026-11-20-12:00")
        self.assertEqual(len([c for c in calls if Path(c[0]).name == "agy"]), 0)

        # 2. Laptop slept over Tue 12:00, woke up Tue 15:30 -> catches up once!
        now_box[0] = ts_of(2026, 11, 24, 15, 30)
        res = retro.tick()
        self.assertIsNotNone(res)
        self.assertEqual(retro.state["last_slot"], "2026-11-24-12:00")
        self.assertEqual(len(feishu_sent), 1)
        self.assertIn("清理已退群的补读游标", feishu_sent[0])
        self.assertTrue(self.files.latest_report.exists())

        # HTML checks: plain language sections present, SVG has no hardcoded hex colors
        html_doc = self.files.latest_report.read_text()
        self.assertIn("遇到了什么问题", html_doc)
        self.assertIn("打算怎么解决", html_doc)
        self.assertIn("为什么这样做", html_doc)
        svg_part = html_doc.split("<svg", 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("#", svg_part.replace("url(#arrow)", ""))

        # 3. Subsequent tick on same Tuesday does not re-run
        now_box[0] = ts_of(2026, 11, 24, 16, 0)
        self.assertIsNone(retro.tick())
        self.assertEqual(len(feishu_sent), 1)

    def test_feishu_failure_retries_notify_without_rerunning_model(self) -> None:
        model_runs = 0
        lark_ok = [False]
        self.files.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_1"}}))
        self.files.save_state({"last_slot": "2026-11-20-12:00", "last_run_at": ts_of(2026, 11, 20, 12, 1)})

        def fake_run(cmd, **kwargs):
            nonlocal model_runs
            exe = Path(cmd[0]).name
            if exe == "agy":
                model_runs += 1
                return subprocess.CompletedProcess(cmd, 0, stdout=SAMPLE_MODEL_JSON, stderr="")
            if exe == "lark-cli":
                if not lark_ok[0]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="network error")
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        retro = retro_mod.Retrospect(
            self.cfg,
            files=self.files,
            run=fake_run,
            now=lambda: ts_of(2026, 11, 24, 12, 2),
            hwf_home=self.root,
        )
        retro.tick()
        self.assertEqual(model_runs, 1)
        self.assertIsNotNone(retro.state["pending_notify"])
        self.assertFalse(retro.state["pending_notify"]["feishu_done"])

        # Next tick retries Feishu only, without invoking model a second time
        lark_ok[0] = True
        retro.tick()
        self.assertEqual(model_runs, 1)
        self.assertIsNone(retro.state["pending_notify"])

    def test_retrospect_fallback_and_exhausted_failure_alerts_feishu(self) -> None:
        """主工具失败自动降级到备用工具；全部耗尽达到重试上限时强制发飞书告警（防静默停摆）。"""
        self.files.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_1"}}))
        self.files.save_state({"last_slot": "2026-11-20-12:00", "last_run_at": ts_of(2026, 11, 20, 12, 1)})
        cfg_fb = {
            **self.cfg,
            "retrospect": {
                **self.cfg["retrospect"],
                "tool": "agy",
                "model": "gemini-4-neon-high",
                "fallbacks": [{"tool": "pi", "model": "jc-gpt/gpt-6.3-astra", "thinking": "high"}],
                "max_attempts_per_slot": 2,
                "retry_backoff_s": 0,
            },
        }
        feishu_msgs: list[str] = []
        pi_ok = [True]

        def fake_run(cmd, **kwargs):
            exe = Path(cmd[0]).name
            if exe == "agy":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="auth failed")
            if exe == "pi":
                if pi_ok[0]:
                    out = json.dumps({
                        "type": "turn_end",
                        "message": {"stopReason": "stop", "content": [{"type": "text", "text": SAMPLE_MODEL_JSON}]},
                    })
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pi quota exceeded")
            if exe == "lark-cli":
                feishu_msgs.append(kwargs.get("input", ""))
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        # 1) agy 失败自动降级到 pi 成功
        retro = retro_mod.Retrospect(
            cfg_fb, files=self.files, run=fake_run, now=lambda: ts_of(2026, 11, 24, 12, 5), hwf_home=self.root,
        )
        res = retro.tick()
        self.assertIsNotNone(res)
        self.assertIn("[已自动降级]", retro._model_label())
        self.assertIn("pi (jc-gpt/gpt-6.3-astra, high)", retro._model_label())

        # 2) 下一槽位全部模型都失败，满 max_attempts_per_slot 后强制发飞书告警（且同槽位去重）
        pi_ok[0] = False
        feishu_msgs.clear()
        retro2 = retro_mod.Retrospect(
            cfg_fb, files=self.files, run=fake_run, now=lambda: ts_of(2026, 11, 27, 12, 5), hwf_home=self.root,
        )
        self.assertIsNone(retro2.tick())  # attempt 1 -> no alert yet
        self.assertEqual(len(feishu_msgs), 0)
        self.assertIsNone(retro2.tick())  # attempt 2 (exhausted) -> alert!
        self.assertEqual(len(feishu_msgs), 1)
        self.assertIn("周期复盘执行失败告警", feishu_msgs[0])
        self.assertIn("agy/gemini-4-neon-high", feishu_msgs[0])
        self.assertIn("pi/jc-gpt/gpt-6.3-astra", feishu_msgs[0])
        # 第 3 次 tick 不重复刷告警
        self.assertIsNone(retro2.tick())
        self.assertEqual(len(feishu_msgs), 1)

    def test_collect_digest_extracts_task_inbox_and_feishu_metrics(self) -> None:
        now = ts_of(2026, 11, 24, 12, 0)
        since = ts_of(2026, 11, 20, 12, 0)

        tdir = self.repo_dir / ".hwf" / "tmp" / "frontend-web-v1-499"
        (tdir / "reviews").mkdir(parents=True)
        (tdir / "testing" / "r1").mkdir(parents=True)
        (tdir / "STATE.md").write_text(
            "# #499\n<!-- hwf:top -->\n- 通知模式：免打扰\n- 当前阶段：测试中\n- 待用户事项：无\n<!-- /hwf:top -->\n"
        )
        (tdir / "reviews" / "rev1.md").write_text("ok")
        (tdir / "testing" / "r1" / "rec.mp4").write_text("vid")
        (tdir / "notes.jsonl").write_text(
            json.dumps({"at": "2026-11-23 10:00:00", "kind": "answer"}) + "\n"
            + json.dumps({"at": "2026-11-23 11:00:00", "kind": "todo"}) + "\n"
        )
        fixture_ts = ts_of(2026, 11, 23, 15, 0)
        for fp in (tdir / "STATE.md", tdir / "reviews" / "rev1.md", tdir / "testing" / "r1" / "rec.mp4", tdir / "notes.jsonl"):
            os.utime(fp, (fixture_ts, fixture_ts))

        self.files.feishu_events_log.write_text(
            "2026-11-23T11:00:00 created frontend/web-v1#501 from om_1 by pengjh\n"
            "2026-11-23T11:05:00 intent failed mid=om_2 reason=timeout\n"
            "2026-11-23T11:10:00 catch-up skip chat oc_dead: code 230002\n"
        )
        self.files.inbox_events_log.write_text(
            "2026-11-23T11:20:00 poll failed: Command timed out after 30 seconds\n"
            "2026-11-23T11:25:00 prompt to w1:p1 rejected: busy\n"
        )

        digest = retro_mod.collect_digest(
            self.cfg,
            self.files,
            since,
            now,
            run=lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=""),
            hwf_home=self.root,
            omp_root=self.root / "no-omp",
            worktrees_root=self.root / "no-wt",
        )
        self.assertEqual(digest["delivery"]["active_tasks_count"], 1)
        task = digest["delivery"]["active_tasks"][0]
        self.assertEqual(task["notes_by_kind"], {"answer": 1, "todo": 1})
        self.assertEqual(task["reviews_touched"], 1)
        self.assertEqual(task["testing_rounds_touched"], 1)
        self.assertEqual(digest["feishu_bridge"]["log_summary"]["created_issues"], 1)
        self.assertEqual(digest["feishu_bridge"]["log_summary"]["intent_failed"], 1)
        self.assertEqual(digest["feishu_bridge"]["log_summary"]["unreachable_chats_repeated"], {"oc_dead": 1})
        self.assertEqual(digest["gitlab_inbox"]["log_summary"]["poll_timeouts"], 1)
        self.assertEqual(digest["gitlab_inbox"]["log_summary"]["prompt_rejected"], 1)

    def test_inbox_watched_scripts_includes_retrospect_and_jev_gates(self) -> None:
        names = [p.name for p in inbox_mod.watched_scripts()]
        self.assertIn("retrospect.py", names)
        self.assertIn("jev_gates.py", names)

    def test_execute_review_auto_evolves_jev_gates_locks_redlines_and_renders_report(self) -> None:
        import shutil
        shutil.copy2(Path(__file__).resolve().parents[1] / "jev-gates.json", self.root / "jev-gates.json")
        self.files.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_1"}}))

        now = ts_of(2026, 11, 24, 12, 5)
        since = ts_of(2026, 11, 20, 12, 0)
        tdir = self.repo_dir / ".hwf" / "tmp" / "frontend-web-v1-520"
        (tdir / "reviews").mkdir(parents=True)
        rev_md = tdir / "reviews" / "r1.md"
        rev_md.write_text("结论：需修改 — 新增硬编码 localhost:3000 调试地址未清理\n", encoding="utf-8")
        fixture_ts = ts_of(2026, 11, 23, 16, 0)
        os.utime(rev_md, (fixture_ts, fixture_ts))

        model_payload = json.dumps(
            {
                "headline": "本周期关卡拦截稳定，已将重复出现的调试地址硬编码沉淀为关卡 4 自动检查项。",
                "problem_plain": "开发提交代码时两次把本地 localhost 调试地址写死在前端生产配置里，到人工评审才打回。",
                "solution_plain": "在审前铁律预检清单自动增加本地调试地址检查项，提审前直接提醒改掉。",
                "why_plain": "省掉来回派评审员抓同类低级疏漏的时间。",
                "items": [
                    {
                        "priority": "P2",
                        "area": "Jev关卡",
                        "title": "审前预检补齐调试地址硬编码检查",
                        "symptom_and_evidence": "本周期任务 520 等 2 次评审均因硬编码 localhost 退回",
                        "root_cause": "jev-gates.json 尚未收录硬编码 localhost 生产配置检查",
                        "action": "已通过本轮 gate_updates 自动加入 gate4_semantic_lint 清单",
                        "effort": "小",
                    }
                ],
                "gate_updates": [
                    {
                        "op": "add_rule",
                        "target": "gate4_semantic_lint",
                        "rule_id": "hardcoded_localhost_prod",
                        "threshold": 0.82,
                        "evidence_count": 2,
                        "title_zh": "生产代码硬编码 localhost 调试地址",
                        "fix_hint_zh": "改读环境变量或运行时配置，不要在生产代码中写死 localhost/127.0.0.1。",
                        "instructions_en": "Inspect added lines in production code (ignore tests/dev configs). Does it hardcode localhost or 127.0.0.1 as a production endpoint?",
                        "true_en": "Hardcodes localhost/127.0.0.1 in production endpoint logic.",
                        "false_en": "Uses config/env fallback or appears only in tests/local dev config.",
                        "reason": "本周期 2 次代码评审因硬编码 localhost 调试地址打回",
                    },
                    {
                        "op": "tune_threshold",
                        "target": "thresholds",
                        "rule_id": "proactive_same_as_min",
                        "new_threshold": 0.78,
                        "reason": "收紧飞书同话题归并阈值，减少相邻不同话题误并",
                    },
                    {
                        "op": "retire_rule",
                        "target": "gate4_semantic_lint",
                        "rule_id": "remote_exec",
                        "reason": "测试试图淘汰受保护红线规则",
                    },
                ],
            },
            ensure_ascii=False,
        )

        feishu_msgs: list[str] = []
        git_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            exe = Path(cmd[0]).name
            if exe == "agy":
                return subprocess.CompletedProcess(cmd, 0, stdout=model_payload, stderr="")
            if exe == "lark-cli":
                feishu_msgs.append(kwargs.get("input", ""))
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "data": {"message_id": "om_2"}}', stderr="")
            if exe == "git":
                git_cmds.append(list(cmd))
                if "diff" in cmd and "--cached" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "rev-parse" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="a1b2c3d\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        retro = retro_mod.Retrospect(
            self.cfg,
            files=self.files,
            run=fake_run,
            now=lambda: now,
            hwf_home=self.root,
        )
        # 默认关闭 auto_evolve_gates（不自动加规/调阈值）
        res_default = retro.execute_review(
            since,
            now,
            slot_id="2026-11-24-12:00-def",
            notify=False,
            verify_gates_fn=lambda _: (True, "ok"),
        )
        self.assertEqual(res_default["gate_evolution"]["applied"], [])

        # 显式开启 apply_gates=True 时，仍保留受保护红线拦检与运行态覆盖隔离能力
        res = retro.execute_review(
            since,
            now,
            slot_id="2026-11-24-12:00",
            notify=True,
            apply_gates=True,
            verify_gates_fn=lambda _: (True, "ok"),
        )

        evo = res["gate_evolution"]
        self.assertEqual(len(evo["applied"]), 2)
        self.assertEqual(len(evo["rejected"]), 1)
        self.assertEqual(evo["rejected"][0]["rule_id"], "remote_exec")
        self.assertFalse(evo["git"]["committed"])
        self.assertFalse(any(op in c for c in git_cmds for op in ("add", "commit", "push")))

        # 运行态演进落盘至 state/jev-gates.override.json，保持 jev-gates.json 基线只读未改脏
        ov_path = self.files.dir / "jev-gates.override.json"
        self.assertTrue(ov_path.is_file())
        base_cfg = json.loads((self.root / "jev-gates.json").read_text(encoding="utf-8"))
        self.assertNotIn("hardcoded_localhost_prod", {r["rule_id"] for r in base_cfg["gate4_semantic_lint"]})
        updated_cfg = retro_mod.JG.load_gates_config(self.root, state_dir=self.files.dir)
        g4_ids = {r["rule_id"] for r in updated_cfg["gate4_semantic_lint"]}
        self.assertIn("hardcoded_localhost_prod", g4_ids)
        self.assertIn("remote_exec", g4_ids)
        self.assertAlmostEqual(updated_cfg["thresholds"]["proactive_same_as_min"]["value"], 0.78)

        self.assertEqual(len(feishu_msgs), 1)
        self.assertIn("Jev 关卡本轮已自动更新并过单测", feishu_msgs[0])
        self.assertIn("hardcoded_localhost_prod", feishu_msgs[0])

        html_doc = self.files.latest_report.read_text(encoding="utf-8")
        self.assertIn("Jev 关卡本轮演进记录", html_doc)
        self.assertIn("最小可行 RSI · 5 项零打标维护信号", html_doc)
        self.assertNotIn("self-improve.py propose", html_doc)
        self.assertIn("hardcoded_localhost_prod", html_doc)
        self.assertIn("护栏拦截", html_doc)
        self.assertIn("复制待办指令给 Agent", html_doc)
        self.assertIn("本周期核心四问自检", html_doc)
        self.assertIn("data-act='do'", html_doc)
        svg_part = html_doc.split("<svg", 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("#", svg_part.replace("url(#arrow)", ""))

    def test_collect_gitlab_issues_fetches_notes_desc_paginated_for_long_threads(self) -> None:
        since_ts = ts_of(2026, 11, 24, 12, 0)
        now_ts = ts_of(2026, 11, 27, 12, 0)
        queries: list[str] = []

        # 模拟超过 100 条系统动态的长工单：第 1 页含最新用户问题与 Agent 实质回复 + 98 条系统动态，
        # 第 2 页含更早期的窗口内互动；若仍用旧版 sort=asc&per_page=80 会完全截断掉最新回复并误报漏回。
        page1 = [
            {
                "id": 502,
                "system": False,
                "created_at": "2026-11-27T10:15:00+08:00",
                "author": {"username": "pjhagent"},
                "body": "已完成验证并附录屏证据。",
            },
            {
                "id": 501,
                "system": False,
                "created_at": "2026-11-27T10:00:00+08:00",
                "author": {"username": "pengjh"},
                "body": "请补充一下验证结果",
            },
        ] + [
            {
                "id": 500 - i,
                "system": True,
                "created_at": "2026-11-26T12:00:00+08:00",
                "author": {"username": "pjhagent"},
                "body": "changed labels",
            }
            for i in range(98)
        ]
        page2 = [
            {
                "id": 301,
                "system": False,
                "created_at": "2026-11-23T09:05:00+08:00",
                "author": {"username": "pjhagent"},
                "body": "窗口前已答复",
            },
            {
                "id": 300,
                "system": False,
                "created_at": "2026-11-23T09:00:00+08:00",
                "author": {"username": "pengjh"},
                "body": "窗口前的早期留言",
            },
        ]

        def fake_run(cmd, **kwargs):
            path = cmd[-1]
            queries.append(path)
            if path.endswith("/issues/504"):
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        "iid": 504, "title": "长评论单", "state": "opened",
                        "labels": ["状态:待上线"], "web_url": "https://git.example/frontend/web-v1/-/issues/504",
                    }),
                    stderr="",
                )
            if "page=2" in path:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(page2), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(page1), stderr="")

        rows = retro_mod._collect_gitlab_issues(
            "git.example",
            {"frontend/web-v1": str(self.repo_dir)},
            {"pengjh"},
            {"frontend/web-v1": {504}},
            since_ts,
            now_ts,
            fake_run,
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["user_notes_in_window"], 1)
        self.assertEqual(row["agent_substantive_notes_in_window"], 1)
        self.assertIsNone(row["unanswered_user_note_id"])
        self.assertAlmostEqual(row["reply_latency_median_min"], 15.0, places=1)
        note_queries = [q for q in queries if "/notes?" in q]
        self.assertTrue(any("sort=desc&per_page=100" in q for q in note_queries))
        self.assertTrue(any("page=2" in q for q in note_queries))

    def test_workflow_health_telemetry_and_html_render(self) -> None:
        """M6：周期复盘客观采集协议体积（>20KB 标黄）、低使用脚本列表、评审/清脑分布与软规则代谢，并写入 HTML 与飞书摘要。"""
        fake_hwf = self.root / "hwf"
        (fake_hwf / "scripts").mkdir(parents=True, exist_ok=True)
        (fake_hwf / "PROTOCOL.md").write_bytes(b"a" * (21 * 1024))

        tdir = self.repo_dir / ".hwf" / "tmp" / "frontend-web-v1-705"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "review-budget.json").write_text(json.dumps({
            "task": "frontend-web-v1-705",
            "worktrees": {
                "/wt/705": {
                    "history": [
                        {"at": "2026-11-24 10:00:00", "verdict": "needs_fix"},
                        {"at": "2026-11-24 10:15:00", "verdict": "pass"},
                    ],
                    "arch_ruling_unlocks": [
                        {"consumed": True, "consumed_at": "2026-11-24 10:15:00"}
                    ],
                }
            },
        }), encoding="utf-8")

        since_ts = datetime(2026, 11, 24, 0, 0).timestamp()
        inbox_lines = [
            "2026-11-24T10:20:00 auto-cleared long scheduler s1 (w1:p1, dispatches=8>=8) -> cleared",
            "2026-11-24T10:21:00 defer auto-clear for s1 (w1:p1, turns=12>=12): active member still running",
            "2026-11-24T10:30:00 rotated oversized idle scheduler s2 (w1:p2, turns=2, dispatches=1) -> cleared",
        ]
        jev_summary = {
            "window_by_gate": {},
            "rules_30d": {
                "gate4_semantic_lint": [
                    {"rule_id": "remote_exec", "protected": True, "hits_30d": 3},
                    {"rule_id": "filler_comments", "protected": False, "hits_30d": 2},
                ]
            },
            "retirement_candidates": [{"rule_id": "legacy_upload_url"}],
            "retired_rules_count": 1,
        }
        health = retro_mod._collect_workflow_health(
            fake_hwf,
            {"frontend/web-v1": str(self.repo_dir)},
            inbox_lines,
            since_ts,
            jev_summary,
        )
        self.assertTrue(health["protocol"]["warn"])
        self.assertEqual(health["low_usage_scripts"], [])
        self.assertEqual(health["review_budget"]["pass_rounds"], 1)
        self.assertEqual(health["review_budget"]["needs_fix_rounds"], 1)
        self.assertEqual(health["review_budget"]["unlock_count"], 1)
        self.assertEqual(health["auto_clear"]["cleared"], 1)
        self.assertEqual(health["auto_clear"]["by_reason"].get("dispatches"), 1)
        self.assertEqual(health["auto_clear"]["deferred"], 1)
        self.assertEqual(health["auto_clear"]["idle_rotated"], 1)
        self.assertEqual(health["soft_rules"]["non_protected_total"], 1)
        self.assertEqual(health["soft_rules"]["retirement_candidates"], 1)
        self.assertTrue(any("20 KB" in w for w in health["warnings"]))

        digest = {
            "window": {"since_label": "11-24 00:00", "until_label": "11-24 12:00"},
            "delivery": {
                "active_tasks_count": 0,
                "active_tasks": [],
                "scheduler_omp_sessions": [],
                "watch_guard_events_count": 0,
                "hygiene": {"live_member_panes": 0, "idle_member_panes": 0, "duplicate_idle_same_role": {}, "worktree_count": 0},
            },
            "feishu_bridge": {
                "active_threads_count": 0,
                "held_unsent_notes_count": 0,
                "pending_intents_count": 0,
                "log_summary": {
                    "created_issues": 0, "bound_issues": 0, "intent_failed": 0,
                    "api_or_catchup_errors": 0, "poll_failed": 0, "unreachable_chats_repeated": {},
                },
            },
            "gitlab_inbox": {
                "open_origins_count": 0,
                "proactive_verdicts_in_window": {},
                "proactive_marks_in_window": {},
                "log_summary": {
                    "launched_team_up": 0, "protocol_update_broadcasts": 0, "poll_failed": 0,
                    "poll_timeouts": 0, "prompt_rejected": 0, "status_query_failed": 0, "resume_stage_failed": 0,
                },
            },
            "jev_gates": jev_summary,
            "workflow_health": health,
        }
        analysis = {
            "headline": "健康度体检测试",
            "problem_plain": "协议略超标",
            "solution_plain": "精简冗余条款",
            "why_plain": "避免上下文膨胀",
            "items": [],
        }
        html = retro_mod.render_html_report(digest, analysis, generated_at=since_ts + 3600)
        self.assertIn("流程健康度体检", html)
        self.assertIn("低用脚本：无", html)
        md = retro_mod.format_feishu_markdown(digest, analysis, self.root / "r.html")
        self.assertIn("流程健康度提醒", md)

    def test_minimal_rsi_five_signals_uncovered_gap_and_real_low_usage_scripts(self) -> None:
        """最小可行 RSI：真实零引用脚本统计、长停机窗口缺口报告、扫尾异常上浮与 5 项零打标维护信号聚合。"""
        fake_hwf = self.root / "hwf_rsi"
        (fake_hwf / "scripts").mkdir(parents=True, exist_ok=True)
        (fake_hwf / "PROTOCOL.md").write_text("# 协议\n使用 task-record.py\n", encoding="utf-8")
        (fake_hwf / "scripts" / "task-record.py").write_text("# used\n", encoding="utf-8")
        (fake_hwf / "scripts" / "orphan-tool.py").write_text("# unused\n", encoding="utf-8")
        self.assertEqual(retro_mod._detect_low_usage_scripts(fake_hwf), ["orphan-tool.py"])

        # 造一个带先红后绿 test-evidence 留证的任务目录
        now_ts = ts_of(2026, 11, 24, 12, 0)
        since_ts = now_ts - 3600
        tdir = self.repo_dir / ".hwf" / "tmp" / "frontend-web-v1-811"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "STATE.md").write_text("# frontend-web-v1-811\n- 流程模式：常规\n", encoding="utf-8")
        (tdir / "test-evidence" / "red").mkdir(parents=True, exist_ok=True)
        (tdir / "test-evidence" / "green").mkdir(parents=True, exist_ok=True)
        (tdir / "test-evidence" / "red" / "run.json").write_text(
            json.dumps({
                "phase": "red", "case": "case-811", "head": "1" * 40,
                "dirty_count": 0, "test_exit_code": 1, "source_unchanged": True,
            }), encoding="utf-8"
        )
        (tdir / "test-evidence" / "green" / "run.json").write_text(
            json.dumps({
                "phase": "green", "case": "case-811", "head": "2" * 40,
                "dirty_count": 0, "test_exit_code": 0, "source_unchanged": True,
            }), encoding="utf-8"
        )
        for p in tdir.rglob("run.json"):
            os.utime(p, (now_ts - 120, now_ts - 120))

        gap = {"from": "2026-10-01T12:00:00+08:00", "to": "2026-11-03T12:00:00+08:00", "gap_hours": 792.0}
        sw_err = [{"repo": "frontend/web-v1", "stage": "synthesize", "error": "timeout"}]
        dg = retro_mod.collect_digest(
            self.cfg, self.files, since_ts, now_ts,
            run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
            hwf_home=fake_hwf, uncovered_gap=gap, sweep_errors=sw_err,
        )
        self.assertEqual(dg["window"]["uncovered_gap"]["gap_hours"], 792.0)
        self.assertEqual(dg["verify_bases"]["sweep_errors"], sw_err)
        self.assertEqual(dg["workflow_health"]["low_usage_scripts"], ["orphan-tool.py"])
        self.assertTrue(any("回看窗口被截断" in w for w in dg["workflow_health"]["warnings"]))
        self.assertTrue(any("执行异常" in w for w in dg["workflow_health"]["warnings"]))
        ms = dg["maintenance_signals"]
        self.assertEqual(ms["red_green_proven"]["proven_tasks"], 1)
        self.assertEqual(ms["red_green_proven"]["proven_task_ids"], ["frontend-web-v1-811"])
        self.assertIn("independent_catches", ms)
        self.assertIn("gate_duration_hotspots", ms)
        self.assertIn("flaky_or_env_instability", ms)
        self.assertIn("review_convergence_and_fp", ms)

    def test_balance_check_anti_patch_prompt_high_friction_and_light_html(self) -> None:
        """周期复盘体现「松绑但不放纵、反纯打补丁」：识别高豁免软规则、解析 balance_check/category、渲染双向体检与仅加法提醒。"""
        # 1) Prompt 体现最小可行 RSI（5 项零打标信号、松绑但不放纵、停止自动造规则、放开 3 次只读硬限）
        prompt = retro_mod.ANALYSIS_PROMPT_TEMPLATE
        self.assertIn("松绑但不放纵", prompt)
        self.assertIn("停止自动造规则", prompt)
        self.assertIn("maintenance_signals", prompt)
        self.assertIn("balance_check", prompt)
        self.assertIn('"松绑减负"', prompt)
        self.assertIn("不设 3 次硬限", prompt)
        self.assertNotIn("最多只允许调用 3 次", prompt)
        self.assertIn("MEMORY.md", prompt)

        # 2) _collect_workflow_health 识别高豁免软规则与高频 unclear
        fake_hwf = self.root / "hwf_friction"
        (fake_hwf / "scripts").mkdir(parents=True, exist_ok=True)
        (fake_hwf / "PROTOCOL.md").write_text("# ok\n", encoding="utf-8")
        tdir = self.repo_dir / ".hwf" / "tmp" / "frontend-web-v1-709"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "review-budget.json").write_text(json.dumps({
            "task": "frontend-web-v1-709",
            "worktrees": {
                "/wt/709": {
                    "history": [
                        {"at": "2026-11-24 10:00:00", "verdict": "unclear"},
                        {"at": "2026-11-24 10:05:00", "verdict": "unclear"},
                    ],
                }
            },
        }), encoding="utf-8")
        since_ts = datetime(2026, 11, 24, 0, 0).timestamp()
        jev_summary = {
            "window_by_gate": {},
            "rules_30d": {
                "gate4_semantic_lint": [
                    {
                        "rule_id": "overstrict_hint",
                        "title_zh": "过紧提示项",
                        "protected": False,
                        "evals_30d": 10,
                        "hits_30d": 2,
                        "exempts_30d": 4,
                    },
                    {
                        "rule_id": "remote_exec",
                        "title_zh": "禁远程执行",
                        "protected": True,
                        "evals_30d": 10,
                        "hits_30d": 1,
                        "exempts_30d": 5,
                    },
                ]
            },
            "retirement_candidates": [],
            "retired_rules_count": 0,
        }
        health = retro_mod._collect_workflow_health(
            fake_hwf, {"frontend/web-v1": str(self.repo_dir)}, [], since_ts, jev_summary
        )
        hf = health["soft_rules"]["high_friction_rules"]
        self.assertEqual(len(hf), 1)
        self.assertEqual(hf[0]["rule_id"], "overstrict_hint")
        self.assertTrue(any("overstrict_hint" in w for w in health["warnings"]))
        self.assertTrue(any("unclear" in w for w in health["warnings"]))

        # 3) parse_analysis_json 解析新字段并向后兼容旧格式
        legacy = retro_mod.parse_analysis_json(SAMPLE_MODEL_JSON)
        self.assertEqual(legacy["items"][0]["category"], "修缺陷提效")
        self.assertEqual(legacy["balance_check"]["keep_strict"], "")

        rich_raw = json.dumps({
            "headline": "本周期底线稳固，需清理高豁免软规则避免误伤。",
            "problem_plain": "overstrict_hint 频繁误伤正常提交，开发被迫反复申请豁免。",
            "solution_plain": "优先调松或淘汰该软规则，不新叠全局条款。",
            "why_plain": "减少无谓摩擦，同时保住四道硬底线不松动。",
            "balance_check": {
                "keep_strict": "四道核心硬底线零绕过，角色独立校验正常拦截。",
                "loosen_or_prune": "overstrict_hint 近 30 天豁免 4 次，建议调松阈值或直接淘汰。",
                "patch_guard": "本轮仅新增 1 项确无脚本替代的跨仓规则，其余走减法。",
            },
            "items": [
                {
                    "priority": "P1",
                    "area": "Jev关卡",
                    "category": "新增规则",
                    "title": "补一条跨仓硬约束测试",
                    "symptom_and_evidence": "重复出现 2 次跨仓问题",
                    "root_cause": "暂无脚本检测",
                    "action": "新增跨仓规则并设置 30 天零命中退场条件",
                    "effort": "小",
                }
            ],
            "gate_updates": [],
        }, ensure_ascii=False)
        parsed = retro_mod.parse_analysis_json(rich_raw)
        self.assertEqual(parsed["items"][0]["category"], "新增规则")
        self.assertIn("零绕过", parsed["balance_check"]["keep_strict"])

        # 4) HTML 报告：双向体检、仅加法提示、浅色主题（无 prefers-color-scheme: dark）及飞书摘要
        digest = {
            "window": {"since_label": "11-24 00:00", "until_label": "11-24 12:00"},
            "delivery": {
                "active_tasks_count": 1,
                "active_tasks": [],
                "scheduler_omp_sessions": [],
                "watch_guard_events_count": 0,
                "hygiene": {"live_member_panes": 0, "idle_member_panes": 0, "duplicate_idle_same_role": {}, "worktree_count": 0},
            },
            "feishu_bridge": {
                "active_threads_count": 0,
                "held_unsent_notes_count": 0,
                "pending_intents_count": 0,
                "log_summary": {
                    "created_issues": 0, "bound_issues": 0, "intent_failed": 0,
                    "api_or_catchup_errors": 0, "poll_failed": 0, "unreachable_chats_repeated": {},
                },
            },
            "gitlab_inbox": {
                "open_origins_count": 0,
                "proactive_verdicts_in_window": {},
                "proactive_marks_in_window": {},
                "log_summary": {
                    "launched_team_up": 0, "protocol_update_broadcasts": 0, "poll_failed": 0,
                    "poll_timeouts": 0, "prompt_rejected": 0, "status_query_failed": 0, "resume_stage_failed": 0,
                },
            },
            "jev_gates": jev_summary,
            "workflow_health": health,
        }
        html_doc = retro_mod.render_html_report(digest, parsed, generated_at=since_ts + 3600)
        self.assertIn("松绑但不放纵 · 双向体检", html_doc)
        self.assertIn("不放纵 · 硬底线核查", html_doc)
        self.assertIn("该松绑 · 减法与去摩擦", html_doc)
        self.assertIn("反打补丁自检", html_doc)
        self.assertIn("本轮只提出了「新增规则」而没有「松绑减负」项", html_doc)
        self.assertIn("高豁免误伤 1", html_doc)
        self.assertNotIn("prefers-color-scheme: dark", html_doc)

        md = retro_mod.format_feishu_markdown(digest, parsed, self.root / "r.html")
        self.assertIn("Jev关卡 · 新增规则", md)
        self.assertIn("松绑但不放纵体检", md)
        self.assertIn("守底线：", md)
        self.assertIn("可松绑：", md)

    def test_collect_gitlab_issues_ignores_user_note_addressed_to_others(self) -> None:
        since_ts = ts_of(2026, 11, 24, 12, 0)
        now_ts = ts_of(2026, 11, 27, 12, 0)
        notes = [
            {
                "id": 602, "system": False, "created_at": "2026-11-27T10:30:00+08:00",
                "author": {"username": "pengjh"}, "body": "@alice 复现不了",
            },
            {
                "id": 601, "system": False, "created_at": "2026-11-27T10:00:00+08:00",
                "author": {"username": "pjhagent"}, "body": "建议先找提出人核实",
            },
        ]

        def fake_run(cmd, **kwargs):
            path = cmd[-1]
            if path == "user":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"username": "pjhagent"}), stderr="")
            if path.endswith("/issues/690"):
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        "iid": 690, "title": "Safari 拖拽", "state": "opened",
                        "labels": [], "web_url": "https://git.example/frontend/web-v1/-/issues/690",
                    }),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(notes), stderr="")

        rows = retro_mod._collect_gitlab_issues(
            "git.example", {"frontend/web-v1": str(self.repo_dir)}, {"pengjh"},
            {"frontend/web-v1": {690}}, since_ts, now_ts, fake_run,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_notes_in_window"], 0)
        self.assertIsNone(rows[0]["unanswered_user_note_id"])

    def test_collect_memory_health_detects_broken_anchors_structure_staleness_dream_and_task_refs(self) -> None:
        """周期复盘应准确量化记忆有效性：锚点失真、结构错误、陈旧条目、dream 整理间隔、未覆盖仓与交付任务引用率。"""
        now = ts_of(2026, 12, 23, 12, 0)
        since = ts_of(2026, 12, 19, 12, 0)

        # 构造测试业务仓（包含真实锚点文件）与一个未建记忆的仓库
        (self.repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "src" / "live.ts").write_text("export const ok = 1;\n", encoding="utf-8")
        other_repo = self.root / "svc-other"
        other_repo.mkdir(parents=True, exist_ok=True)
        cfg = {
            **self.cfg,
            "projects": {
                "group/web-v1": str(self.repo_dir),
                "group/svc-other": str(other_repo),
            },
        }

        # 构造本周期 2 个活跃任务：1 个引用了记忆，1 个未引用
        t1 = self.repo_dir / ".hwf" / "tmp" / "group-web-v1-10"
        t2 = self.repo_dir / ".hwf" / "tmp" / "group-web-v1-11"
        (t1 / "analysis").mkdir(parents=True)
        t2.mkdir(parents=True)
        (t1 / "STATE.md").write_text("# #10\n", encoding="utf-8")
        (t1 / "analysis" / "01-arch.md").write_text("已核对 ~/.agents/memory/web-v1/MEMORY.md 与 ok-entry.md\n", encoding="utf-8")
        (t2 / "STATE.md").write_text("# #11\n纯普通分析未提记忆\n", encoding="utf-8")
        for fp in (t1 / "STATE.md", t1 / "analysis" / "01-arch.md", t2 / "STATE.md"):
            os.utime(fp, (now - 3600, now - 3600))

        # 构造隔离记忆库并初始化 git 历史（模拟 20 天前的 dream 整理与窗口内新增提交）
        mem = self.root / "memory"
        (mem / "_global").mkdir(parents=True)
        (mem / "web-v1").mkdir(parents=True)
        (mem / "_global" / "MEMORY.md").write_text("- [偏好](pref.md) — 全局偏好\n", encoding="utf-8")
        (mem / "_global" / "pref.md").write_text(
            "---\nname: pref\ndescription: 全局偏好\ntype: user\ncreated_by: codex\nupdated_by: codex\n---\n内容\n",
            encoding="utf-8",
        )
        (mem / "web-v1" / "MEMORY.md").write_text(
            "- [有效锚点](ok-entry.md) — 有效\n"
            "- [失真锚点](stale-broken.md) — 锚点已删且陈旧\n",
            encoding="utf-8",
        )
        ok_p = mem / "web-v1" / "ok-entry.md"
        ok_p.write_text(
            "---\nname: ok-entry\ndescription: 有效条目\ntype: project\ncreated_by: codex\nupdated_by: codex\n"
            "anchors: [src/live.ts]\n---\n内容\n",
            encoding="utf-8",
        )
        bad_p = mem / "web-v1" / "stale-broken.md"
        bad_p.write_text(
            "---\nname: stale-broken\ndescription: 失效锚点\ntype: project\ncreated_by: codex\nupdated_by: codex\n"
            "anchors:\n  - src/deleted.ts\n---\n引用 [[missing-link]]\n",
            encoding="utf-8",
        )
        orphan_p = mem / "web-v1" / "orphan.md"
        orphan_p.write_text("无 frontmatter 的孤儿文件\n", encoding="utf-8")
        old_ts = now - 40 * 86400
        os.utime(bad_p, (old_ts, old_ts))
        os.utime(ok_p, (now - 1800, now - 1800))

        # 写入真实 git 提交历史以验证 dream 间隔与窗口提交统计
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "tester", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        subprocess.run(["git", "init", "-q"], cwd=mem, check=True)
        subprocess.run(["git", "add", "."], cwd=mem, check=True)
        dream_date = str(int(now - 20 * 86400)) + " +0800"
        subprocess.run(
            ["git", "commit", "-q", "-m", "memory: dream 整理"],
            cwd=mem, check=True, env={**git_env, "GIT_AUTHOR_DATE": dream_date, "GIT_COMMITTER_DATE": dream_date},
        )
        # 复原 bad_p 的旧 mtime
        os.utime(bad_p, (old_ts, old_ts))

        def real_git_only(cmd, **kwargs):
            if Path(cmd[0]).name == "git":
                return subprocess.run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        digest = retro_mod.collect_digest(
            cfg, self.files, since, now,
            run=real_git_only, hwf_home=self.root,
            omp_root=self.root / "no-omp", worktrees_root=self.root / "no-wt",
            memory_root=mem,
        )
        mh = digest["memory_health"]
        self.assertTrue(mh["available"])
        self.assertEqual(mh["total_projects"], 2)
        self.assertEqual(mh["total_entries"], 4)
        self.assertEqual(mh["broken_anchors_count"], 1)
        self.assertTrue(any("src/deleted.ts" in s for s in mh["broken_anchors_samples"]))
        self.assertGreaterEqual(mh["structural_errors_count"], 2)  # orphan + missing frontmatter
        self.assertEqual(mh["broken_wikilinks_count"], 1)
        self.assertEqual(mh["stale_30d_count"], 1)
        self.assertAlmostEqual(mh["days_since_last_dream"], 20.0, delta=0.5)
        self.assertEqual(mh["tasks_referencing_memory"], 1)
        self.assertEqual(mh["active_tasks_count"], 2)
        self.assertAlmostEqual(mh["memory_reference_rate"], 0.5, places=3)
        self.assertEqual(mh["uncovered_projects"], ["group/svc-other"])
        self.assertTrue(any("代码锚点失效" in w for w in mh["warnings"]))
        self.assertTrue(any("dream" in w for w in mh["warnings"]))

        # 缺失记忆库目录时应优雅降级不报错
        digest_none = retro_mod.collect_digest(
            cfg, self.files, since, now,
            run=real_git_only, hwf_home=self.root,
            omp_root=self.root / "no-omp", worktrees_root=self.root / "no-wt",
            memory_root=self.root / "no-memory-dir",
        )
        self.assertFalse(digest_none["memory_health"]["available"])

    def test_memory_and_sedimentation_effectiveness_prompt_parse_html_and_feishu(self) -> None:
        """提示词、JSON 解析、浅色 HTML 报告与飞书摘要均须完整呈现记忆有效性与验证沉淀有效性。"""
        prompt = retro_mod.ANALYSIS_PROMPT_TEMPLATE
        self.assertIn("memory_health", prompt)
        self.assertIn("verify_bases.sedimentation", prompt)
        self.assertIn("effectiveness_check", prompt)
        self.assertIn('"记忆库"', prompt)
        self.assertIn('"验证沉淀"', prompt)

        rich_raw = json.dumps({
            "headline": "本周期需清理失效记忆锚点并提高验证沉淀自动化转化率。",
            "problem_plain": "部分记忆锚点已随重构失效，评审沉淀多为纯文字缺少正则导致积压。",
            "solution_plain": "跑一次 dream 清理失真锚点，并推动评审沉淀补齐可执行正则。",
            "why_plain": "避免陈旧记忆误导分析，同时让验证沉淀真正转化为硬门禁拦截。",
            "balance_check": {
                "keep_strict": "四道核心底线零绕过。",
                "loosen_or_prune": "下线失真记忆条目并清理沉睡规则。",
                "patch_guard": "优先修流程模板与清理积压，不新增全局纸条。",
            },
            "effectiveness_check": {
                "memory": "2 库 10 条，发现 2 处代码锚点失真，本周期任务引用率 50%。",
                "sedimentation": "自动化转化率 40%（2/5），主要卡在 3 条纯文字候选缺少正则。",
            },
            "items": [
                {
                    "priority": "P1",
                    "area": "记忆库",
                    "category": "松绑减负",
                    "title": "清理失真代码锚点记忆",
                    "symptom_and_evidence": "2 处代码锚点已不存在",
                    "root_cause": "代码重构后未同步整理记忆",
                    "action": "运行 memory-dream 清理失效条目",
                    "effort": "小",
                },
                {
                    "priority": "P2",
                    "area": "验证沉淀",
                    "category": "修缺陷提效",
                    "title": "消化验证沉淀待拍板积压",
                    "symptom_and_evidence": "自动化转化率 40%，积压 3 条 manual_guard_candidate",
                    "root_cause": "评审沉淀行未附可执行正则",
                    "action": "对可静态匹配的模式补齐 regex 片段并清理冗余候选",
                    "effort": "小",
                },
            ],
            "gate_updates": [],
        }, ensure_ascii=False)
        parsed = retro_mod.parse_analysis_json(rich_raw)
        self.assertEqual([it["area"] for it in parsed["items"]], ["记忆库", "验证沉淀"])
        self.assertIn("2 处代码锚点失真", parsed["effectiveness_check"]["memory"])
        self.assertIn("40%", parsed["effectiveness_check"]["sedimentation"])

        since_ts = ts_of(2026, 12, 19, 12, 0)
        digest = {
            "window": {"since_label": "12-19 12:00", "until_label": "12-23 12:00"},
            "delivery": {
                "active_tasks_count": 2,
                "active_tasks": [],
                "scheduler_omp_sessions": [],
                "watch_guard_events_count": 0,
                "hygiene": {"live_member_panes": 0, "idle_member_panes": 0, "duplicate_idle_same_role": {}, "worktree_count": 0},
            },
            "feishu_bridge": {
                "active_threads_count": 0, "held_unsent_notes_count": 0, "pending_intents_count": 0,
                "log_summary": {
                    "created_issues": 0, "bound_issues": 0, "intent_failed": 0,
                    "api_or_catchup_errors": 0, "poll_failed": 0, "unreachable_chats_repeated": {},
                },
            },
            "gitlab_inbox": {
                "open_origins_count": 0, "proactive_verdicts_in_window": {}, "proactive_marks_in_window": {},
                "log_summary": {
                    "launched_team_up": 0, "protocol_update_broadcasts": 0, "poll_failed": 0,
                    "poll_timeouts": 0, "prompt_rejected": 0, "status_query_failed": 0, "resume_stage_failed": 0,
                },
            },
            "jev_gates": {},
            "verify_bases": {
                "bases_count": 1,
                "overall_first_pass_rate": 0.5,
                "total_enforced_evolved_rules": 1,
                "total_pending_candidates": 3,
                "total_baseline_debt": 0,
                "cross_repo_promotion_candidates": [],
                "sedimentation": {
                    "learnings_total": 6,
                    "learnings_in_window": 4,
                    "bound_evolved_tests_total": 1,
                    "enforced_evolved_rules_total": 1,
                    "pending_total": 2,
                    "pending_actionable_total": 1,
                    "pending_keep_manual_total": 1,
                    "test_gap_total": 1,
                    "auto_archived_total": 4,
                    "pending_by_kind": {"manual_guard_candidate": 1, "rule_sandbox_rejected": 1},
                    "automation_conversion_rate": 0.4,
                    "gate_blocks_in_window": 5,
                    "evolved_test_catches_in_window": 2,
                    "warnings": ["验证沉淀自动化转化率偏低（40%，待拍板积压 2 项）"],
                },
                "repos": [{
                    "repo_id": "git.example/group/app-a",
                    "slug": "git.example__group__app-a",
                    "detected_stacks": ["node", "typescript"],
                    "always_count": 2,
                    "on_paths_count": 4,
                    "enforced_evolved_rules": 1,
                    "first_try_runs": 4,
                    "first_pass_rate": 0.5,
                    "baseline_debt_total": 0,
                    "pending_candidates": [
                        {
                            "learning_id": "lrn-gap-1",
                            "kind": "manual_guard_candidate",
                            "summary": "跨组件 AST 嵌套约束",
                            "plain_impact": "页面切换主题时局部组件样式可能失效",
                            "globs": ["src/**/*.vue"],
                            "synth_status": "needs_repo_test",
                            "synth_reason": "主干尚无针对跨组件主题嵌套的回归单测",
                        },
                        {
                            "learning_id": "lrn-act-1",
                            "kind": "rule_sandbox_rejected",
                            "summary": "禁用遗留调试参数",
                            "globs": ["scripts/**"],
                            "reject_reasons": ["历史回放误报 1 处"],
                        },
                    ],
                    "hotfix_7d": {"hotfix_count": 0},
                    "sedimentation": {
                        "learnings_total": 6,
                        "learnings_in_window": 4,
                        "bound_evolved_tests": 1,
                        "pending_total": 2,
                        "pending_actionable_total": 1,
                        "pending_keep_manual_total": 1,
                        "test_gap_total": 1,
                        "auto_archived_total": 4,
                        "automation_conversion_rate": 0.4,
                        "gate_blocks_in_window": 5,
                        "evolved_test_catches_in_window": 2,
                        "evolved_rule_hits_in_window": 1,
                        "zero_hit_enforced_rules": 0,
                    },
                }],
            },
            "memory_health": {
                "available": True,
                "total_projects": 2,
                "total_entries": 10,
                "total_kb": 12.5,
                "structural_errors_count": 0,
                "broken_anchors_count": 2,
                "broken_anchors_samples": ["app-a/note.md -> src/old.ts（app-a）"],
                "anchor_coverage_rate": 0.8,
                "days_since_last_dream": 5.0,
                "tasks_referencing_memory": 1,
                "active_tasks_count": 2,
                "memory_reference_rate": 0.5,
                "warnings": ["2 处记忆代码锚点失效（app-a/note.md -> src/old.ts）"],
                "projects": [{
                    "project": "app-a", "entries": 8, "limit": 60, "total_kb": 10.0,
                    "anchors_covered": 6, "broken_anchors": 2, "updated_in_window": 3,
                    "stale_30d": 0, "bloat_entries": 0, "structural_errors": 0,
                }],
            },
            "workflow_health": {"protocol": {"kb": 18.0}, "review_budget": {}, "soft_rules": {}, "warnings": []},
        }
        html_doc = retro_mod.render_html_report(digest, parsed, generated_at=since_ts + 3600)
        self.assertIn("team-up 周期复盘", html_doc)
        self.assertIn('"h": "team-up 周期复盘"', html_doc)
        self.assertIn("记忆与验证沉淀 · 有效性体检", html_doc)
        self.assertIn("共用记忆库有效性看板", html_doc)
        self.assertIn("通用验证基座与验证沉淀有效性看板", html_doc)
        self.assertIn("按仓库打包 · 缺失回归单测提案（共 1 仓 1 处，无需逐条核代码）", html_doc)
        self.assertIn("页面切换主题时局部组件样式可能失效", html_doc)
        self.assertIn("派 Agent 补测", html_doc)
        self.assertIn("暂不处理", html_doc)
        self.assertIn("展开技术备查明细", html_doc)
        self.assertIn("verify-evolve.py resolve", html_doc)
        # 绝不再向用户展示逐条代码级忽略清理拍板表
        self.assertNotIn("忽略清理", html_doc)
        self.assertNotIn("待拍板验证沉淀明细", html_doc)
        self.assertIn("转化率 40%", html_doc)
        self.assertIn("src/old.ts", html_doc)
        self.assertNotIn("prefers-color-scheme", html_doc.lower())
        svg_part = html_doc.split("<svg", 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("#", svg_part.replace("url(#arrow)", ""))

        md = retro_mod.format_feishu_markdown(digest, parsed, self.root / "r.html")
        self.assertIn("**team-up 周期复盘（", md)
        self.assertIn("**验证沉淀有效性：**", md)
        self.assertIn("**记忆有效性：**", md)
        self.assertIn("自动化转化 40%", md)
        self.assertIn("自动归档 4", md)
        self.assertIn("缺失单测 1", md)
        self.assertIn("group/app-a", md)
        self.assertIn("页面切换主题时局部组件样式可能失效", md)
        self.assertNotIn("lrn-act-1", md)
        self.assertIn("失真 2", md)

        # 有在线 HTML 链接时，飞书消息极简 4 行直出链接，不再刷长文
        md_short = retro_mod.format_feishu_markdown(
            digest, parsed, self.root / "r.html", report_url="https://example.test/r/retro.html"
        )
        self.assertEqual(len(md_short.splitlines()), 4)
        self.assertTrue(md_short.startswith("**team-up 周期复盘（"))
        self.assertIn("https://example.test/r/retro.html", md_short)
        self.assertIn("按仓补测提案 1 仓", md_short)
        self.assertNotIn("松绑但不放纵体检", md_short)
        self.assertNotIn("记忆有效性", md_short)

    def test_extract_real_bounce_lines_excludes_passed_reviews_and_splits_env_limited(self) -> None:
        """评审通过结论、无阻断项、已修复总结与环境受限说明不得混入真实打回样本。"""
        pass_review = (
            "# 复审报告\n"
            "- **结论**：审查通过，无阻断项、无越界改动、无不可逆风险，可直接放行。\n"
            "- 阻断 / 高风险：无\n"
            "- 上一轮提出的 4 项阻断/高风险问题均已准确落地，全部通过，未发现新增回归。\n"
            "3. `00519ddab5c5` — `fix(studio): 修复画布图片同址重试与失败回执清理`\n"
        )
        b_pass, e_pass = retro_mod._extract_real_bounce_lines(pass_review, top="reviews", fn="review-final.md")
        self.assertEqual(b_pass, [])
        self.assertEqual(e_pass, [])

        reject_review = (
            "# 评审报告\n"
            "- **结论**：需修改\n"
            "- 阻断项 B1：上传占位符切换时提前释放了预览纹理，导致画布白屏\n"
            "- 阻断 / 高风险：无（其余模块）\n"
        )
        b_rej, _ = retro_mod._extract_real_bounce_lines(reject_review, top="reviews", fn="review-r1.md")
        self.assertEqual(len(b_rej), 2)
        self.assertTrue(any("提前释放了预览纹理" in x for x in b_rej))

        test_report = (
            "| 1. 高清放大等六类工具正常生成 | 部分通过（环境受限说明见右） | 真实后端实测通过 |\n"
            "| 2. 拆图审核失败卡按钮交互 | 通过（拦截复现） | 稳定构造失败卡 |\n"
            "- 发现回归失败：导出 PNG 时透明度通道丢失\n"
        )
        b_tst, e_tst = retro_mod._extract_real_bounce_lines(test_report, top="testing", fn="report.md")
        self.assertEqual(len(e_tst), 1)
        self.assertIn("环境受限", e_tst[0])
        self.assertEqual(len(b_tst), 1)
        self.assertIn("透明度通道丢失", b_tst[0])

    def test_collect_digest_counts_all_inbox_launch_and_reload_log_formats(self) -> None:
        """收件箱日志解析应兼容 launched team-up / launched URL / split-plan launched step 与 reloading: 格式。"""
        now_ts = datetime(2026, 12, 29, 12, 0, 0).timestamp()
        since_ts = now_ts - 3600
        ts = datetime.fromtimestamp(now_ts - 600).strftime("%Y-%m-%dT%H:%M:%S")
        self.files.inbox_events_log.write_text(
            "\n".join([
                f"{ts} launched team-up frontend-demo-app-84 -> delivery-scheduler-504ad1",
                f"{ts} launched https://git.example/frontend/demo-app/-/issues/29",
                f"{ts} split-plan parent #85 launched step 1 (#87, independent, slots=1/2)",
                f"{ts} reloading: gitlab-inbox.py",
                f"{ts} poll failed: start-scheduler: team-up launch failed: hc send to t2s7 did not start session (status=idle, started=false)",
            ]) + "\n",
            encoding="utf-8",
        )
        fake_run = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, '{"terminals":[]}' if "hc" in str(cmd[0]) else "", "")
        dg = retro_mod.collect_digest({"projects": {}}, self.files, since_ts, now_ts, run=fake_run, hwf_home=self.root)
        ls = dg["gitlab_inbox"]["log_summary"]
        self.assertEqual(ls["launched_team_up"], 3)
        self.assertEqual(ls["hot_reloads"], 1)
        self.assertEqual(ls["poll_failed"], 1)

    def test_build_member_digest_sanitizes_local_paths_and_excludes_private_data(self) -> None:
        """成员摘要严格脱敏：剥离 /Users 与 /home 本机路径，排除私聊会话 ID 与个人记忆正文。"""
        full = {
            "window": {"since": "2026-11-20T12:00:00+08:00", "until": "2026-11-24T12:00:00+08:00", "hours": 96.0},
            "maintenance_signals": {
                "red_green_proven": {"proven_tasks": 2, "required_tasks": 3, "active_tasks": 4, "env_error_red_runs": 1, "invalid_evidence_runs": 0},
                "independent_catches": {"gate_blocks": 5, "evolved_test_catches": 2, "evolved_test_independent_catches": 1, "hotfix_7d_total": 1},
                "gate_duration_hotspots": [{"repo_id": "git.example/fe/web", "cmd_id": "pnpm-test", "runs": 4, "total_s": 42.5}],
                "flaky_or_env_instability": {
                    "gate_env_errors": 3,
                    "flaky_shas": [{"repo_id": "git.example/fe/web", "sha": "abcdef1234567890"}],
                    "top_cmd_env_errors": {"pnpm-lint": 2},
                },
                "review_convergence_and_fp": {
                    "pass_rounds": 3, "needs_fix_rounds": 2, "escalate_rounds": 1, "arch_unlocks": 1, "user_unlocks": 0,
                    "high_friction_rules": [{"rule_id": "overstrict_hint", "hits_30d": 5, "exemptions_30d": 3}],
                },
            },
            "delivery": {
                "active_tasks_count": 4,
                "active_tasks": [{"task_id": "fe-web-101"}, {"task_id": "fe-web-102"}, {"task_id": "be-api-9"}],
                "watch_guard_events_count": 1,
                "hygiene": {"worktree_count": 2, "idle_member_panes": 1},
                "review_test_bounce_samples": ["在 /Users/alice/code/web/src/pay.ts 出现断言失败"],
                "env_limited_samples": [],
                "env_limited_test_samples": ["环境受限 /home/bob/work/app/test.spec.ts 无法联网"],
            },
            "feishu_bridge": {
                "held_unsent_notes_count": 1,
                "log_summary": {
                    "created_issues": 2, "bound_issues": 1, "intent_failed": 1,
                    "api_or_catchup_errors": 2, "poll_failed": 0, "hot_reloads": 1,
                    "unreachable_chats_repeated": {"oc_private_secret_chat": 3},
                },
            },
            "gitlab_inbox": {
                "open_origins_count": 5, "followed_issues_count": 3, "protocol_rev": "abc1234567890def",
                "proactive_verdicts_in_window": {"auto": 2},
                "log_summary": {"launched_team_up": 4, "poll_failed": 1, "poll_timeouts": 1, "prompt_rejected": 1, "hot_reloads": 2},
            },
            "jev_gates": {"total_events": 12},
            "workflow_health": {
                "protocol": {"kb": 18.2}, "auto_clear": {"cleared": 2, "deferred": 1},
                "warnings": ["脚本 /Users/alice/.hwf/scripts/x.py 触发告警"],
            },
            "memory_health": {
                "available": True, "total_entries": 15, "broken_anchors_count": 1, "structural_errors_count": 0,
                "memory_reference_rate": 0.75,
                "broken_anchors_samples": ["secret-personal-note.md -> src/private.ts"],
            },
        }
        md = retro_mod.build_member_digest(
            full, slot_id="2026-11-24-12:00", member="Alice_Dev",
            team_up_version="2.1.3", collected_at="2026-11-24T12:00:30+08:00",
        )
        raw_s = json.dumps(md, ensure_ascii=False)
        self.assertEqual(md["member"], "alice_dev")
        self.assertEqual(md["slot"], "2026-11-24-1200")
        self.assertNotIn("/Users/alice", raw_s)
        self.assertNotIn("/home/bob", raw_s)
        self.assertNotIn("oc_private_secret_chat", raw_s)
        self.assertNotIn("secret-personal-note.md", raw_s)
        self.assertIn("<local-path>", raw_s)
        self.assertEqual(md["delivery"]["repos"], {"fe-web": 2, "be-api": 1})
        self.assertEqual(md["maintenance_signals"]["red_green_proven"]["proven_tasks"], 2)
        self.assertEqual(md["maintenance_signals"]["independent_catches"]["gate_blocks"], 5)

    def test_aggregate_team_digests_sums_signals_detects_cross_patterns_and_renders_team_outputs(self) -> None:
        """多人摘要确定性聚合：汇总 5 项信号与计数、识别跨人共性痛点与版本漂移、渲染团队 HTML 与飞书摘要。"""
        base = {
            "window": {"since": "2026-11-20T12:00:00+08:00", "until": "2026-11-24T12:00:00+08:00", "since_label": "11-20 12:00", "until_label": "11-24 12:00"},
            "delivery": {
                "active_tasks_count": 0, "active_tasks": [], "scheduler_omp_sessions": [],
                "watch_guard_events_count": 0, "hygiene": {"live_member_panes": 0, "idle_member_panes": 0, "duplicate_idle_same_role": {}, "worktree_count": 0},
            },
            "feishu_bridge": {
                "active_threads_count": 0, "held_unsent_notes_count": 0, "pending_intents_count": 0,
                "log_summary": {"created_issues": 0, "bound_issues": 0, "intent_failed": 0, "api_or_catchup_errors": 0, "poll_failed": 0, "unreachable_chats_repeated": {}},
            },
            "gitlab_inbox": {
                "open_origins_count": 0, "followed_issues_count": 0, "proactive_verdicts_in_window": {}, "proactive_marks_in_window": {},
                "log_summary": {"launched_team_up": 0, "protocol_update_broadcasts": 0, "poll_failed": 0, "poll_timeouts": 0, "prompt_rejected": 0, "status_query_failed": 0, "resume_stage_failed": 0},
            },
            "jev_gates": {},
            "workflow_health": {"protocol": {"kb": 18.0}, "review_budget": {}, "soft_rules": {}, "warnings": []},
        }
        def mk(member, ver, tasks, blocks, env_err, pass_r, fix_r):
            return {
                "schema_version": 1, "slot": "2026-11-24-1200", "slot_id": "2026-11-24-12:00",
                "member": member, "team_up_version": ver, "collected_at": "2026-11-24T12:01:00+08:00",
                "maintenance_signals": {
                    "red_green_proven": {"proven_tasks": 1, "required_tasks": 1, "active_tasks": tasks, "env_error_red_runs": 0, "invalid_evidence_runs": 0},
                    "independent_catches": {"gate_blocks": blocks, "evolved_test_catches": 1, "evolved_test_independent_catches": 1, "hotfix_7d_total": 1},
                    "gate_duration_hotspots": [{"repo_id": "git.example/fe/web", "cmd_id": "pnpm-test", "runs": 3, "total_s": 25.0}],
                    "flaky_or_env_instability": {
                        "gate_env_errors": env_err, "flaky_shas": [{"repo_id": "git.example/fe/web", "sha": "deadbeef1234"}],
                        "top_cmd_env_errors": {"node-lint": env_err},
                    },
                    "review_convergence_and_fp": {
                        "pass_rounds": pass_r, "needs_fix_rounds": fix_r, "escalate_rounds": 0, "arch_unlocks": 0, "user_unlocks": 0,
                        "high_friction_rules": [{"rule_id": "overstrict_hint", "hits_30d": 2, "exemptions_30d": 2}],
                    },
                },
                "delivery": {"active_tasks_count": tasks, "repos": {"fe-web": tasks}, "watch_guard_events_count": 0, "worktree_count": 1, "idle_member_panes": 0, "bounce_samples": [], "env_limited_samples": []},
                "feishu_bridge": {"created_issues": 1, "bound_issues": 0, "intent_failed": 0, "api_or_catchup_errors": 0, "poll_failed": 0, "hot_reloads": 0, "held_unsent_notes_count": 0},
                "gitlab_inbox": {"launched_team_up": tasks, "open_origins_count": 2, "followed_issues_count": 1, "poll_failed": 1, "poll_timeouts": 0, "prompt_rejected": 0, "hot_reloads": 0, "proactive_verdicts": {"auto": 1}},
                "workflow_health": {"warnings": []},
            }
        agg = retro_mod.aggregate_team_digests(
            base, [mk("alice", "2.1.3", 3, 4, 2, 3, 1), mk("bob", "2.1.2", 2, 3, 1, 2, 2)],
            slot_id="2026-11-24-12:00",
        )
        ts = agg["team_summary"]
        self.assertTrue(ts["enabled"])
        self.assertEqual(ts["members_count"], 2)
        self.assertEqual(ts["members"], ["alice", "bob"])
        self.assertEqual(agg["delivery"]["active_tasks_count"], 5)
        self.assertEqual(agg["maintenance_signals"]["independent_catches"]["gate_blocks"], 7)
        self.assertEqual(agg["maintenance_signals"]["review_convergence_and_fp"]["pass_rounds"], 5)
        self.assertEqual(agg["maintenance_signals"]["review_convergence_and_fp"]["needs_fix_rounds"], 3)
        kinds = {p["kind"] for p in ts["cross_member_patterns"]}
        self.assertEqual(kinds, {"门禁环境故障", "高豁免误伤规则", "门禁耗时热点", "运行链路异常", "版本不一致"})

        an = retro_mod.parse_analysis_json(SAMPLE_MODEL_JSON)
        html_doc = retro_mod.render_html_report(agg, an, generated_at=ts_of(2026, 11, 24, 12, 16))
        self.assertIn("team-up 团队周期复盘", html_doc)
        self.assertIn('"h": "team-up 团队周期复盘"', html_doc)
        self.assertIn("团队成员上报与分布（共 2 人）", html_doc)
        self.assertIn("跨人共性痛点与版本一致性", html_doc)
        self.assertIn("2.1.3", html_doc)
        self.assertIn("2.1.2", html_doc)
        self.assertNotIn("prefers-color-scheme: dark", html_doc)

        md_full = retro_mod.format_feishu_markdown(agg, an, self.root / "r.html")
        self.assertTrue(md_full.startswith("**team-up 团队周期复盘（"))
        self.assertIn("2 人上报", md_full)
        self.assertIn("alice、bob", md_full)
        md_short = retro_mod.format_feishu_markdown(agg, an, self.root / "r.html", report_url="https://example.test/team.html")
        self.assertEqual(len(md_short.splitlines()), 4)
        self.assertTrue(md_short.startswith("**team-up 团队周期复盘（"))
        self.assertIn("覆盖成员：alice、bob", md_short)
        self.assertIn("跨人共性 5 项", md_short)

    def test_multi_machine_team_tick_e2e_contributor_aggregator_group_chat_and_prune(self) -> None:
        """双机端到端团队复盘：team-init、零配置成员上报、汇总机 15 分钟延迟聚合、群推送、过期清理与故障私聊告警。"""
        sync_mod = load_module("verify_sync_for_retro_e2e", "verify-sync.py")
        bare = self.root / "team-verify-bases.git"
        bare.mkdir(parents=True)
        r = subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True, text=True)

        home_a, st_a = self.root / "home-a", self.root / "home-a" / "state"
        home_b, st_b = self.root / "home-b", self.root / "home-b" / "state"
        st_a.mkdir(parents=True)
        st_b.mkdir(parents=True)
        sync_mod.init_sync(str(bare), state_root=st_a, allowed_hosts=["git.example.net"], allow_local_remote=True)
        sync_mod.init_sync(str(bare), state_root=st_b, allowed_hosts=["git.example.net"], allow_local_remote=True)

        # 预置一个 90 天前的过期摘要槽位，验证汇总机自动清理
        old_fp = st_a / "verify-bases" / "retrospect-digests" / "2026-08-01-1200" / "legacy.json"
        old_fp.parent.mkdir(parents=True, exist_ok=True)
        old_fp.write_text(json.dumps({"member": "legacy", "collected_at": "2026-08-01T12:00:00+08:00"}), encoding="utf-8")
        sync_mod.push_bases(state_root=st_a, message="seed expired digest", allow_local_remote=True)

        # Machine A 先按常驻收件箱方式启动 Retrospect（测试 team-init 写 local.json 后免重启热生效）
        (home_a / "gitlab-inbox.config.json").write_text(json.dumps({
            "host": "git.example.net", "allowed_users": ["alice"],
            "retrospect": {"enabled": True, "weekdays": [1, 4], "hour": 12, "minute": 0, "max_attempts_per_slot": 2, "retry_backoff_s": 0},
        }), encoding="utf-8")
        files_a = retro_mod.Files(st_a)
        files_b = retro_mod.Files(st_b)
        files_a.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_alice"}}))
        files_b.feishu_state.write_text(json.dumps({"secretary": {"chat_id": "oc_sec_bob"}}))
        files_a.save_state({"last_slot": "2026-11-20-12:00", "last_run_at": ts_of(2026, 11, 20, 12, 1)})
        files_b.save_state({"last_slot": "2026-11-20-12:00", "last_run_at": ts_of(2026, 11, 20, 12, 1)})

        agy_calls: list[str] = []
        feishu_calls: list[tuple[str, str]] = []
        agy_ok = [True]

        def make_runner(tag_name: str):
            def _run(cmd, **kwargs):
                exe = Path(cmd[0]).name
                if exe == "git":
                    return subprocess.run(cmd, **kwargs)
                if exe == "agy":
                    agy_calls.append(tag_name)
                    if agy_ok[0]:
                        return subprocess.CompletedProcess(cmd, 0, stdout=SAMPLE_MODEL_JSON, stderr="")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="model quota error")
                if exe == "lark-cli":
                    cid = cmd[cmd.index("--chat-id") + 1] if "--chat-id" in cmd else ""
                    feishu_calls.append((cid, kwargs.get("input", "")))
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            return _run

        now_box = [ts_of(2026, 11, 24, 12, 2)]
        cfg_a = {
            "host": "git.example.net", "allowed_users": ["alice"], "projects": {},
            "retrospect": {**self.cfg["retrospect"], "max_attempts_per_slot": 2, "retry_backoff_s": 0},
        }
        cfg_b = {
            "host": "git.example.net", "allowed_users": ["bob"], "projects": {},
            "retrospect": {**self.cfg["retrospect"], "max_attempts_per_slot": 2, "retry_backoff_s": 0},
        }
        retro_a = retro_mod.Retrospect(
            cfg_a, files=files_a, run=make_runner("alice"), now=lambda: now_box[0],
            hwf_home=home_a, allow_local_remote=True,
        )
        retro_b = retro_mod.Retrospect(
            cfg_b, files=files_b, run=make_runner("bob"), now=lambda: now_box[0],
            hwf_home=home_b, allow_local_remote=True,
        )

        # 执行 team-init：写本机 gitlab-inbox.local.json 并推 _team.json 到共享仓
        init_res = retro_mod.init_team_aggregator(
            chat_id="oc_group_ai_team", hwf_home=home_a, state_dir=st_a,
            delay_minutes=15, allow_local_remote=True,
        )
        self.assertTrue(init_res["ok"])
        self.assertEqual(init_res["aggregator"], "alice")

        # 顺带校验 gitlab-inbox.load_config 对 shared/local 的 retrospect 字典做合并而不覆盖共有字段
        merged_cfg = inbox_mod.load_config(home_a / "gitlab-inbox.config.json", home_a / "gitlab-inbox.local.json")
        self.assertEqual(merged_cfg["retrospect"]["weekdays"], [1, 4])
        self.assertEqual(merged_cfg["retrospect"]["feishu_chat_id"], "oc_group_ai_team")
        self.assertEqual(merged_cfg["retrospect"]["team_role"], "aggregator")

        # 1) Tue 12:02：成员 B（零配置）自动拉到 _team.json -> 切 contributor，只上传摘要，不调 LLM、不发飞书
        res_b = retro_b.tick()
        self.assertIsNotNone(res_b)
        self.assertEqual(res_b["member"], "bob")
        self.assertEqual(retro_b.state["last_slot"], "2026-11-24-12:00")
        self.assertEqual(agy_calls, [])
        self.assertEqual(feishu_calls, [])

        # 2) Tue 12:02：汇总机 A（免重启热读 local.json）先上传自己摘要并等待至 12:15
        self.assertIsNone(retro_a.tick())
        self.assertEqual(retro_a.state["last_digest_slot"], "2026-11-24-12:00")
        self.assertEqual(retro_a.state["last_slot"], "2026-11-20-12:00")
        self.assertEqual(agy_calls, [])

        # 3) Tue 12:16：汇总机 A 拉取全队摘要（alice + bob）、清理过期 2026-08-01 槽位、调一次 LLM、发团队群
        now_box[0] = ts_of(2026, 11, 24, 12, 16)
        res_a = retro_a.tick()
        self.assertIsNotNone(res_a)
        self.assertEqual(agy_calls, ["alice"])
        self.assertEqual(retro_a.state["last_slot"], "2026-11-24-12:00")
        self.assertEqual(res_a["digest"]["team_summary"]["members"], ["alice", "bob"])
        self.assertEqual(len(feishu_calls), 1)
        self.assertEqual(feishu_calls[0][0], "oc_group_ai_team")
        self.assertTrue(feishu_calls[0][1].startswith("**team-up 团队周期复盘（"))
        self.assertIn("alice、bob", feishu_calls[0][1])
        prompt_written = (files_a.cwd / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("team-up 多人团队汇总复盘", prompt_written)
        self.assertIn("alice、bob", prompt_written)
        # 过期槽位已从本地和远端裸仓清理
        self.assertFalse(old_fp.exists())
        ls_out = subprocess.run(
            ["git", "-C", str(bare), "ls-tree", "-r", "--name-only", "main"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertNotIn("2026-08-01-1200/legacy.json", ls_out)
        self.assertIn("retrospect-digests/2026-11-24-1200/alice.json", ls_out)
        self.assertIn("retrospect-digests/2026-11-24-1200/bob.json", ls_out)

        # 4) Fri 12:16 模型持续失败耗尽重试 -> 运维故障告警走汇总机私聊 oc_sec_alice，不刷团队大群
        agy_ok[0] = False
        feishu_calls.clear()
        now_box[0] = ts_of(2026, 11, 27, 12, 16)
        self.assertIsNone(retro_a.tick())
        self.assertEqual(feishu_calls, [])
        self.assertIsNone(retro_a.tick())
        self.assertEqual(len(feishu_calls), 1)
        self.assertEqual(feishu_calls[0][0], "oc_sec_alice")
        self.assertIn("⚠️ team-up 周期复盘执行失败告警", feishu_calls[0][1])

    def test_team_aggregator_handoff_same_user_new_machine_and_team_off_prevent_split_brain(self) -> None:
        """换汇总机防脑裂（含跨人换机、同账号换新电脑）与 team-off 全员退场/仅清本机测试。"""
        sync_mod = load_module("verify_sync_for_handoff", "verify-sync.py")
        bare = self.root / "handoff-verify-bases.git"
        bare.mkdir(parents=True)
        r = subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True, text=True)

        homes = {}
        states = {}
        files_map = {}
        for tag_name, user, sec_chat in (
            ("alice_old", "alice", "oc_sec_alice"),
            ("bob_mac1", "bob", "oc_sec_bob1"),
            ("bob_mac2", "bob", "oc_sec_bob2"),
        ):
            h = self.root / f"h-{tag_name}"
            s = h / "state"
            s.mkdir(parents=True)
            sync_mod.init_sync(str(bare), state_root=s, allowed_hosts=["git.example.net"], allow_local_remote=True)
            f = retro_mod.Files(s)
            f.feishu_state.write_text(json.dumps({"secretary": {"chat_id": sec_chat}}))
            f.save_state({"last_slot": "2026-11-20-12:00", "last_run_at": ts_of(2026, 11, 20, 12, 1)})
            (h / "gitlab-inbox.config.json").write_text(json.dumps({"host": "git.example.net", "allowed_users": [user]}))
            homes[tag_name], states[tag_name], files_map[tag_name] = h, s, f

        agy_calls: list[str] = []
        feishu_calls: list[tuple[str, str, str]] = []
        now_box = [ts_of(2026, 11, 24, 12, 16)]

        def make_retro(tag_name: str, user: str):
            def _run(cmd, **kwargs):
                exe = Path(cmd[0]).name
                if exe == "git":
                    return subprocess.run(cmd, **kwargs)
                if exe == "agy":
                    agy_calls.append(tag_name)
                    return subprocess.CompletedProcess(cmd, 0, stdout=SAMPLE_MODEL_JSON, stderr="")
                if exe == "lark-cli":
                    cid = cmd[cmd.index("--chat-id") + 1] if "--chat-id" in cmd else ""
                    feishu_calls.append((tag_name, cid, kwargs.get("input", "")))
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            cfg = {"host": "git.example.net", "allowed_users": [user], "projects": {}, "retrospect": {**self.cfg["retrospect"], "team_aggregate_delay_minutes": 15}}
            return retro_mod.Retrospect(
                cfg, files=files_map[tag_name], run=_run, now=lambda: now_box[0],
                hwf_home=homes[tag_name], allow_local_remote=True,
            )

        r_alice = make_retro("alice_old", "alice")
        r_bob1 = make_retro("bob_mac1", "bob")
        r_bob2 = make_retro("bob_mac2", "bob")

        # 1. alice 先初始化为汇总机 -> 随后 bob_mac1 直接执行 team-init 接管（故意不清 alice 本地配置）
        i_a = retro_mod.init_team_aggregator(chat_id="oc_group_1", hwf_home=homes["alice_old"], state_dir=states["alice_old"], allow_local_remote=True)
        i_b1 = retro_mod.init_team_aggregator(chat_id="oc_group_2", hwf_home=homes["bob_mac1"], state_dir=states["bob_mac1"], allow_local_remote=True)
        self.assertTrue(i_a["aggregator_id"].startswith("agg_"))
        self.assertNotEqual(i_a["aggregator_id"], i_b1["aggregator_id"])

        # Tue 12:16：旧汇总机 alice_old 拉取 _team.json 后自动让权为 contributor（不调模型、不发群、不覆写 _team.json）
        res_a = r_alice.tick()
        self.assertIsNotNone(res_a)
        self.assertEqual(res_a["member"], "alice")
        self.assertEqual(agy_calls, [])
        self.assertEqual(feishu_calls, [])
        self.assertEqual(retro_mod.read_team_meta(states["alice_old"])["aggregator"], "bob")

        # 新汇总机 bob_mac1 正常汇总并仅向 oc_group_2 发 1 条团队报告
        res_b1 = r_bob1.tick()
        self.assertIsNotNone(res_b1)
        self.assertEqual(agy_calls, ["bob_mac1"])
        self.assertEqual([(t, c) for t, c, _ in feishu_calls], [("bob_mac1", "oc_group_2")])
        self.assertEqual(res_b1["digest"]["team_summary"]["members"], ["alice", "bob"])

        # 2. 同账号换新电脑：bob_mac2（同名 bob！）执行 team-init 接管，生成新 aggregator_id
        i_b2 = retro_mod.init_team_aggregator(chat_id="oc_group_2", hwf_home=homes["bob_mac2"], state_dir=states["bob_mac2"], allow_local_remote=True)
        self.assertNotEqual(i_b2["aggregator_id"], i_b1["aggregator_id"])
        agy_calls.clear()
        feishu_calls.clear()
        now_box[0] = ts_of(2026, 11, 27, 12, 16)

        # 旧电脑 bob_mac1 虽同名 bob，但本地 team_aggregator_id 不匹配 -> 自动让权不重跑模型、不重复发群
        res_b1_yield = r_bob1.tick()
        self.assertIsNotNone(res_b1_yield)
        self.assertEqual(res_b1_yield["member"], "bob")
        self.assertEqual(agy_calls, [])
        self.assertEqual(feishu_calls, [])

        # 新电脑 bob_mac2 正常作为唯一汇总机执行一次
        res_b2 = r_bob2.tick()
        self.assertIsNotNone(res_b2)
        self.assertEqual(agy_calls, ["bob_mac2"])
        self.assertEqual([(t, c) for t, c, _ in feishu_calls], [("bob_mac2", "oc_group_2")])

        # 3. team-off --local-only 只清旧机本地配置，不影响共享仓团队模式
        off_loc = retro_mod.disable_team_retrospect(
            local_only=True, hwf_home=homes["alice_old"], state_dir=states["alice_old"], allow_local_remote=True,
        )
        self.assertTrue(off_loc["ok"])
        self.assertIn("team_role", off_loc["removed_local_keys"])
        self.assertTrue(retro_mod.read_team_meta(states["bob_mac2"])["enabled"])

        # 4. team-off 关闭全队团队模式 -> 即使 bob_mac1 仍残留旧本地配置，下个周期也自动退回 solo 且只发私聊 oc_sec_bob1（不发大群！）
        off_all = retro_mod.disable_team_retrospect(
            local_only=False, hwf_home=homes["bob_mac2"], state_dir=states["bob_mac2"], allow_local_remote=True,
        )
        self.assertTrue(off_all["ok"])
        self.assertFalse(retro_mod.read_team_meta(states["bob_mac2"])["enabled"])
        self.assertEqual(retro_mod.read_team_meta(states["bob_mac2"])["aggregator"], "")

        agy_calls.clear()
        feishu_calls.clear()
        now_box[0] = ts_of(2026, 12, 1, 12, 16)
        res_solo = r_bob1.tick()
        self.assertIsNotNone(res_solo)
        self.assertEqual(agy_calls, ["bob_mac1"])
        self.assertEqual([(t, c) for t, c, _ in feishu_calls], [("bob_mac1", "oc_sec_bob1")])
        self.assertFalse(bool((res_solo["digest"].get("team_summary") or {}).get("enabled")))

    def test_red_green_required_structured_matching_and_skip_dirs_without_state(self) -> None:
        """#5 red_green_required 不再被函数名或否定表述误标；跳过无 STATE.md 脏目录。"""
        # 负例（对应 120/124/131/97 历史误伤特征及 r1 评审反例）
        for txt in (
            "# task 120\n- 流程模式：常规\n修复 debugCanvasPerformance() 卡顿问题\n",
            "# task 124\n- 流程模式：常规\n安全扫描高危告警清零\n高危域：无\n",
            "# task 131\n- 流程模式：常规\n本次不走 debug 模式，未命中高危域\n",
            "# task 97\n在设置项中增加 debug 模式开关按钮\n",
            "# task neg1\n本次未触发高危域\n",
            "# task neg2\n本次未涉及高危路径\n",
            "# task neg3\n- 高危路径：无（仅文档）\n",
            "# task neg4\n- 高危路径：未命中（仅文档）\n",
            "# task neg5\n- 高危路径：无(docs only)\n",
            "# task neg6\n- 高危路径：未触发(纯配置)\n",
            "# task neg7\n高危路径：没有\n",
            "# task neg8\n高危路径：未修改\n",
            "# task neg9\n高危路径：未修改任何文件\n",
            "# task neg10\n是否命中高危域：否\n",
            "# task neg11\n是否命中高危域：否（仅文档）\n",
            "# task neg12\n验收条件：若涉及高危路径，须补红绿证据\n",
            "# task neg13\n如果命中高危域，请补测试\n",
            "# task neg14\n涉及高危路径时须补红绿证据\n",
            "# task upg\n- 流程模式：常规（由 debug 升级）\n",
        ):
            self.assertFalse(retro_mod._is_red_green_required(txt, high_risk_touched=False, total_ev_runs=0), txt)

        # 正例
        for txt, hr, ev in (
            ("# t\n- 流程模式：debug\n", False, 0),
            ("# t\n指令：/go debug 排查崩溃\n", False, 0),
            ("# t\n- 高危域：apps/studio/src/payment/**\n", False, 0),
            ("# t\n- 高危路径：src/pay/**\n", False, 0),
            ("# t\n- 高危路径：node_modules/foo\n", False, 0),
            ("# t\n是否命中高危域：是\n", False, 0),
            ("# t\n本次修改了高危路径\n", False, 0),
            ("# t\n本次修改了高危路径，须补红绿证据\n", False, 0),
            ("# t\n若涉及高危路径，须补红绿证据；本任务修改了高危路径\n", False, 0),
            ("# t\n- 流程模式：常规\n", True, 0),
            ("# t\n- 流程模式：常规\n", False, 1),
        ):
            self.assertTrue(retro_mod._is_red_green_required(txt, high_risk_touched=hr, total_ev_runs=ev), txt)

        # collect_digest 跳过无 STATE.md 的脏目录（如 tasks、2）并扫描 loop-*/run-*/prompt-*.md 与 review-*.md 计入记忆引用率
        now = retro_mod.time.time()
        since = now - 3600
        repo = self.root / "demo-repo"
        tmp = repo / ".hwf/tmp"
        dirty_tasks = tmp / "tasks"
        dirty_num = tmp / "2"
        dirty_tasks.mkdir(parents=True)
        dirty_num.mkdir(parents=True)
        (dirty_tasks / "junk.md").write_text("debug 高危\n", encoding="utf-8")
        (dirty_num / "summary.md").write_text("loop output\n", encoding="utf-8")

        good_task = tmp / "demo-repo-120"
        (good_task / "loop-dev/run-001").mkdir(parents=True)
        (good_task / "STATE.md").write_text("# demo-repo-120\n- 流程模式：常规\n修复 debugCanvasPerformance()\n高危告警清零\n", encoding="utf-8")
        (good_task / "loop-dev/run-001/prompt-dev-r1.md").write_text("参考 ~/.agents/memory/team-up/MEMORY.md\n", encoding="utf-8")

        hr_task = tmp / "demo-repo-121"
        (hr_task / "loop-dev/run-001").mkdir(parents=True)
        (hr_task / "STATE.md").write_text("# demo-repo-121\n- 流程模式：常规\n", encoding="utf-8")
        (hr_task / "repo-gate-latest.json").write_text(json.dumps({"high_risk_touched": ["src/auth/login.py"]}), encoding="utf-8")
        (hr_task / "loop-dev/run-001/review-r1.md").write_text("已核对共用记忆库条目。\n", encoding="utf-8")

        mem = self.root / "mem-loop"
        (mem / "_global").mkdir(parents=True)
        (mem / "_global/MEMORY.md").write_text("# Global\n", encoding="utf-8")

        cfg = dict(retro_mod.DEFAULTS, projects={"group/demo-repo": str(repo)})
        digest = retro_mod.collect_digest(
            cfg, self.files, since, now,
            run=lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", ""),
            hwf_home=self.root, omp_root=self.root / "no-omp",
            worktrees_root=self.root / "no-wt", memory_root=mem,
        )
        by_id = {t["task_id"]: t for t in digest["delivery"]["active_tasks"]}
        self.assertEqual(sorted(by_id), ["demo-repo-120", "demo-repo-121"])
        self.assertFalse(by_id["demo-repo-120"]["red_green_required"])
        self.assertTrue(by_id["demo-repo-121"]["red_green_required"])
        mh = digest["memory_health"]
        self.assertEqual(mh["tasks_referencing_memory"], 2)
        self.assertEqual(mh["active_tasks_count"], 2)
        self.assertAlmostEqual(mh["memory_reference_rate"], 1.0, places=3)


if __name__ == "__main__":
    unittest.main()
