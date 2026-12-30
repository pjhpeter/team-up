"""聚焦验证 task-record.py：INDEX 行格式由脚本保证、免打扰拦下阶段进度、请用户同意前先自查做不做得了。"""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import subprocess
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("task_record", ROOT / "scripts/task-record.py")
assert SPEC is not None and SPEC.loader is not None
TR = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TR
SPEC.loader.exec_module(TR)

TASK = "group-proj-47"
SCHED = "delivery-scheduler-w1-ps"
ISSUE = "https://git.example.com/group/proj/-/work_items/47"
MR = "https://git.example.com/group/proj/-/merge_requests/9"


def list_agents() -> list[dict[str, Any]]:
    return [{"name": SCHED, "pane_id": "w1:pS"}]


class FakeGlab:
    """按路径回放 GitLab 接口；POST 评论后可回读。"""

    def __init__(self) -> None:
        self.mr: dict[str, Any] = {"state": "opened", "has_conflicts": False, "target_branch": "main",
                                   "user": {"can_merge": True}}
        self.closes_issues: list[dict[str, Any]] = []
        self.level = 30
        self.protected_tags: Any = []
        self.posted: list[str] = []
        self.issue_notes: list[dict[str, Any]] = []
        self.issue_labels: Any = None
        self.issue_state: str = "opened"
        self.issue_description: str = ""
        self.label_updates: list[tuple[str, ...]] = []
        self.put_paths: list[str] = []
        self.label_update_error: Any = None

    def __call__(self, host: str, method: str, path: str, *fields: str) -> Any:
        if path == "user":
            return {"username": "pjhagent"}
        if "/notes?" in path:
            return list(self.issue_notes)
        if method == "POST":
            self.posted.append(fields[0].split("=", 1)[1])
            return {"id": 900 + len(self.posted)}
        if "/notes/" in path:
            return {"body": self.posted[int(path.rsplit("/", 1)[1]) - 901]}
        if path.endswith("/closes_issues"):
            return self.closes_issues
        if "/merge_requests/" in path:
            return self.mr
        if path.endswith("/protected_tags?per_page=100"):
            if isinstance(self.protected_tags, Exception):
                raise self.protected_tags
            return self.protected_tags
        if "/issues/" in path and method == "GET" and (self.issue_labels is not None or self.issue_description is not None):
            return {
                "state": self.issue_state,
                "labels": list(self.issue_labels or ()),
                "description": self.issue_description,
            }
        if "/issues/" in path and method == "PUT":
            self.put_paths.append(path)
            for item in fields:
                k, _, v = item.partition("=")
                if k == "description":
                    self.issue_description = v
            if self.issue_labels is not None:
                if isinstance(self.label_update_error, Exception):
                    raise self.label_update_error
                self.label_updates.append(tuple(fields))
                for item in fields:
                    k, _, v = item.partition("=")
                    names = [x for x in v.split(",") if x]
                    if k == "remove_labels":
                        self.issue_labels = [lb for lb in self.issue_labels if lb not in names]
                    elif k == "add_labels":
                        for lb in names:
                            if lb not in self.issue_labels:
                                self.issue_labels.append(lb)
            return {
                "state": self.issue_state,
                "labels": list(self.issue_labels or ()),
                "description": self.issue_description,
            }
        return {"permissions": {"project_access": None, "group_access": {"access_level": self.level}}}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.realpath(tmp.name)
        self.glab = FakeGlab()
        for target, value in (("list_agents", list_agents), ("glab_api", self.glab)):
            patcher = patch.object(TR._WR, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"HC_TERMINAL_ID": "w1:pS"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self) -> str:
        return TR.state_path(self.repo, TASK).read_text(encoding="utf-8")

    def note(self, kind: str, body: str = "正文", *wills: str) -> tuple[int, str]:
        return TR.note(self.repo, TASK, ISSUE, kind, body, wills)


class IndexTests(Case):
    def test_added_row_is_routable_and_keeps_pipes_in_one_cell(self) -> None:
        TR.index_add(self.repo, TASK, "第一行 | 带竖线\n第二行", "in-progress", False, None)
        owner = TR._FS.owner_of(ISSUE, self.repo, [{"name": SCHED, "pane_id": "w1:pS"}])
        self.assertEqual((owner["task"], owner["pane"], owner["status"]), (TASK, "w1:pS", "in-progress"))

    def test_status_change_goes_to_own_row_and_terminal_status_is_refused(self) -> None:
        TR.index_add(self.repo, TASK, "需求", "in-progress", False, None)
        TR.index_set(self.repo, TASK, "blocked（等用户）", None)
        self.assertEqual(TR._FS.read_index(self.repo)[-1].status, "blocked（等用户）")
        with self.assertRaises(TR.RecordError):
            TR.index_set(self.repo, TASK, "done（已上线）", None)
        with self.assertRaises(TR._WR.WrapupError):
            TR.index_set(self.repo, TASK, "blocked", "delivery-scheduler-w1-px")

    def test_bare_issue_task_id_is_normalized_from_origin_remote(self) -> None:
        # 2026-12-04 #579（issue-579）与 2026-12-11 #634/#637（纯数字 637）：
        # 裸编号未规范化时收件箱按 frontend-web-v1-<编号> 查负责人失配，会误判离线并双开调度。
        with self.assertRaises(TR.RecordError):
            TR.normalize_task_id(self.repo, "637")
        subprocess.run(["git", "init", "-b", "main", self.repo], check=True, capture_output=True)
        subprocess.run(["git", "-C", self.repo, "remote", "add", "origin",
                        "git@git.example.com:frontend/web-v1.git"], check=True, capture_output=True)
        self.assertEqual(TR.normalize_task_id(self.repo, "issue-579"), "frontend-web-v1-579")
        self.assertEqual(TR.normalize_task_id(self.repo, "ISSUE-637"), "frontend-web-v1-637")
        self.assertEqual(TR.normalize_task_id(self.repo, "637"), "frontend-web-v1-637")
        self.assertEqual(TR.normalize_task_id(self.repo, "#637"), "frontend-web-v1-637")
        self.assertEqual(TR.normalize_task_id(self.repo, "frontend-web-v1-579"), "frontend-web-v1-579")
        self.assertEqual(TR.main(["index-add", "--repo", self.repo, "--task", "issue-579",
                                  "--input", "需求"]), 0)
        self.assertEqual(TR._FS.read_index(self.repo)[-1].task, "frontend-web-v1-579")
        self.assertEqual(TR.main(["index-add", "--repo", self.repo, "--task", "637",
                                  "--input", "子单需求"]), 0)
        self.assertEqual(TR._FS.read_index(self.repo)[-1].task, "frontend-web-v1-637")
        self.assertEqual(TR.main(["state-set", "--repo", self.repo, "--task", "#637",
                                  "--field", "当前阶段", "--value", "开发中"]), 0)
        self.assertTrue(TR.state_path(self.repo, "frontend-web-v1-637").is_file())

    def test_queued_row_has_no_owner(self) -> None:
        TR.index_add(self.repo, TASK, "排队的需求", "queued", True, None)
        row = TR._FS.read_index(self.repo)[-1]
        self.assertEqual((row.task, row.scheduler, row.open), (TASK, "", True))

    def test_status_change_repairs_row_missing_trailing_pipe(self) -> None:
        # 2026-11-15 #483：手写的行末尾少了「 |」，index-set 和 wrapup 都报找不到行。
        path = Path(self.repo) / TR._FS.INDEX_RELATIVE
        path.parent.mkdir(parents=True)
        path.write_text(f"| `{TASK}` | 需求 | `{SCHED}` / `w1:pS` | blocked：等用户。\n", encoding="utf-8")
        TR.index_set(self.repo, TASK, "in-progress", None)
        self.assertEqual(path.read_text(encoding="utf-8"),
                         f"| `{TASK}` | 需求 | `{SCHED}` / `w1:pS` | in-progress |\n")

    def test_explicit_scheduler_terminal_id_resolves_to_scheduler_name(self) -> None:
        # 2026-12-21：调度者误传 --scheduler "$HC_TERMINAL_ID" 写进 INDEX.md，
        # 导致 find-scheduler 识别不到归属、巡检误报「调度者已退出」。
        err = io.StringIO()
        with patch("sys.stderr", err):
            line = TR.index_add(self.repo, TASK, ISSUE, "开发中", False, "w1:pS")
        self.assertIn(f"`{SCHED}` / `w1:pS`", line)
        self.assertIn("规范化调度者", err.getvalue())
        owner = TR._FS.owner_of(ISSUE, self.repo, [{"name": SCHED, "pane_id": "w1:pS"}])
        self.assertEqual((owner["task"], owner["pane"], owner["scheduler"]), (TASK, "w1:pS", SCHED))
        with patch("sys.stderr", io.StringIO()):
            TR.index_set(self.repo, TASK, "测试中", "w1:pS")
        self.assertEqual(TR._FS.read_index(self.repo)[-1].status, "测试中")

    def test_explicit_scheduler_rejects_invalid_or_non_scheduler_and_allows_offline_valid_name(self) -> None:
        agents = [{"name": SCHED, "pane_id": "w1:pS"}, {"name": "i47-dev-be", "pane_id": "w1:pM"}]
        with patch.object(TR._WR, "list_agents", return_value=agents):
            for bad in ("t999", "w1:pM", "delivery-scheduler-", "   ", f"{SCHED} | bad"):
                with self.assertRaises(TR.RecordError, msg=f"should reject {bad!r}"):
                    TR.index_add(self.repo, TASK, ISSUE, "in-progress", False, bad)
            # 非调度者终端省略 --scheduler 也应被拒绝，不把成员名写进 INDEX
            with patch.dict(os.environ, {"HC_TERMINAL_ID": "w1:pM"}):
                with self.assertRaises(TR.RecordError):
                    TR.index_add(self.repo, TASK, ISSUE, "in-progress", False, None)
        self.assertFalse((Path(self.repo) / TR._FS.INDEX_RELATIVE).exists())

        # 合法的 delivery-scheduler-* 名称不依赖 hc / list_agents（离线退路）
        with patch.object(TR._WR, "list_agents", side_effect=RuntimeError("hc offline")):
            line = TR.index_add(self.repo, TASK, ISSUE, "in-progress", False, f"`{SCHED}`")
            self.assertIn(f"`{SCHED}`", line)
            with self.assertRaises(TR.RecordError) as ctx:
                TR.scheduler_of("t999")
            self.assertIn("反查终端失败", str(ctx.exception))

        # 存储层兜底：INDEX_STORE.append_row 同样拒绝非 delivery-scheduler-* 的 owner_scheduler
        with self.assertRaises(ValueError):
            TR.INDEX_STORE.append_row(self.repo, TASK, ISSUE, "`t27r`", "in-progress", owner_scheduler="t27r")


class StateTests(Case):
    def test_top_block_keeps_existing_body_and_other_fields(self) -> None:
        path = TR.state_path(self.repo, TASK)
        path.parent.mkdir(parents=True)
        path.write_text("# 调度记录\n\n- 通知模式：详尽（用户 note_1）\n- 历史：很长\n", encoding="utf-8")
        TR.state_set(self.repo, TASK, "当前阶段", "§7\n代码评审")
        TR.state_set(self.repo, TASK, "下一动作", "派 test")
        top = TR.read_top(self.state())
        self.assertEqual((top["通知模式"], top["当前阶段"], top["下一动作"]), ("详尽", "§7 代码评审", "派 test"))
        self.assertIn("- 历史：很长", self.state())
        self.assertEqual(self.state().count(TR.TOP_OPEN), 1)

    def test_state_set_migrates_handwritten_top_fields_into_block(self) -> None:
        # 2026-12-04 #574：调度者手写 STATE 没有 hwf:top 标记，脚本读顶栏三项全空。
        path = TR.state_path(self.repo, TASK)
        path.parent.mkdir(parents=True)
        path.write_text(
            f"# 任务状态：{TASK}\n\n"
            "- 通知模式：免打扰（默认）\n"
            "- 当前阶段：待上线 — 等用户验收\n"
            "- 下一动作：等用户决定是否合并\n"
            "- 待用户事项：请对照录屏验收\n\n"
            "## 摸底与分流结论\n- 常规单\n",
            encoding="utf-8",
        )
        TR.state_set(self.repo, TASK, "下一动作", "无")
        top = TR.read_top(self.state())
        self.assertEqual(top["通知模式"], "免打扰")
        self.assertEqual(top["当前阶段"], "待上线 — 等用户验收")
        self.assertEqual(top["待用户事项"], "请对照录屏验收")
        self.assertEqual(top["下一动作"], "无")
        self.assertEqual(self.state().count(TR.TOP_OPEN), 1)
        self.assertIn("## 摸底与分流结论", self.state())

    def test_mode_must_be_one_of_two(self) -> None:
        with self.assertRaises(TR.RecordError):
            TR.state_set(self.repo, TASK, "通知模式", "安静")

    def test_state_compact_archives_old_sections_and_long_bullet_logs_losslessly(self) -> None:
        path = TR.state_path(self.repo, TASK)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 同时覆盖两种膨胀形态：过多 `## 阶段` 章节 + 单个 `## 成员与收取` 章节内大量 `- ` 流水（含代码块保护）
        sections = [
            "# group-proj-47 调度记录",
            "",
            "## 来源与授权",
            "- 发起人：@pengjh",
            "- 授权：已确认 /go",
            "",
            "## 调度与基线",
            "- 主仓库：/repo",
            "- 关键分支：feat/47",
            "```bash",
            "## 代码围栏内的注释标题不应被误切分",
            "- fence 内条目",
            "```",
            "",
        ]
        for idx in range(1, 11):
            sections.extend([f"## 第 {idx} 轮评审归档", f"- 轮次 {idx} 结论：通过", ""])
        sections.append("## 成员与收取")
        for b in range(1, 101):
            sections.append(f"- 2026-11-23 10:{b % 60:02d} 交接记录 #{b}（session=s{b}）")
            sections.append(f"  补充说明行 #{b}")
        path.write_text("\n".join(sections) + "\n", encoding="utf-8")

        # state_set 在超阈值（>220 行）时自动触发无损归档
        TR.state_set(self.repo, TASK, "当前阶段", "§9 待上线")
        compacted = self.state()
        hist = TR.state_history_path(self.repo, TASK).read_text(encoding="utf-8")

        # 1) 顶部块、常驻章节、代码块完整保留
        self.assertEqual(TR.read_top(compacted)["当前阶段"], "§9 待上线")
        self.assertIn("## 来源与授权", compacted)
        self.assertIn("## 调度与基线", compacted)
        self.assertIn("## 代码围栏内的注释标题不应被误切分", compacted)

        # 2) 早期评审章节迁入 STATE-history.md，最近章节保留在 STATE.md
        self.assertNotIn("## 第 1 轮评审归档", compacted)
        self.assertIn("## 第 1 轮评审归档", hist)
        self.assertIn("## 第 10 轮评审归档", compacted)

        # 3) 单个 `## 成员与收取` 早期条目迁入 STATE-history.md，最新 25 条留在 STATE.md
        self.assertNotIn("交接记录 #1（session=s1）", compacted)
        self.assertIn("交接记录 #1（session=s1）", hist)
        self.assertIn("补充说明行 #1", hist)
        self.assertIn("交接记录 #75（session=s75）", hist)
        self.assertIn("交接记录 #76（session=s76）", compacted)
        self.assertIn("交接记录 #100（session=s100）", compacted)
        self.assertIn("早期累计 75 条历史记录已无损归档", compacted)
        self.assertLess(compacted.count("\n"), 180)


class NoteTests(Case):
    def test_quiet_mode_holds_stage_archives_step_and_only_tracks_user_facing_notice(self) -> None:
        self.assertEqual(self.note("stage")[0], TR.EXIT_HELD)
        self.assertEqual(self.glab.posted, [])
        todo_code, todo_link = self.note("todo", "需要你决定：选 A 还是 B", "none")
        self.assertEqual(todo_code, TR.EXIT_OK)
        self.assertEqual(self.glab.posted[-1], "需要你决定：选 A 还是 B\n\n<!-- hwf-kind:todo -->")
        self.assertIn(todo_link, TR.read_top(self.state())["最近用户通知"])

        # 免打扰下 step-done 与 record 照常写 GitLab 备查，但带对应 hwf-kind 且不覆盖「最近用户通知」。
        valid_table = (
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |\n"
            "| --- | --- | --- |\n"
            "| 1. 按钮展示与点击 | 通过 | 主流程 00:02–00:11：<br>![AC1](/uploads/0123456789abcdef0123456789abcdef/ac1.mp4)<br>"
            "直链： https://git.example.com/-/project/10/uploads/0123456789abcdef0123456789abcdef/ac1.mp4 |"
        )
        step_body = f"步骤 1 完成\n\n{valid_table}"
        step_code, _ = self.note("step-done", step_body)
        rec_code, _ = self.note("record", "已评审用例存档")
        self.assertEqual((step_code, rec_code), (TR.EXIT_OK, TR.EXIT_OK))
        self.assertEqual(self.glab.posted[-2:], [
            f"{step_body}\n\n<!-- hwf-kind:step-done -->",
            "已评审用例存档\n\n<!-- hwf-kind:record -->",
        ])
        self.assertIn(todo_link, TR.read_top(self.state())["最近用户通知"])

        done_code, done_link = self.note("delivery-done", f"整项交付完成\n\n{valid_table}")
        self.assertEqual(done_code, TR.EXIT_OK)
        self.assertTrue(self.glab.posted[-1].endswith("<!-- hwf-kind:delivery-done -->"))
        self.assertIn(done_link, TR.read_top(self.state())["最近用户通知"])

    def test_verbose_mode_sends_stage_progress(self) -> None:
        TR.state_set(self.repo, TASK, "通知模式", "详尽（用户 note_3）")
        self.assertEqual(self.note("stage", "本轮评审通过")[0], TR.EXIT_OK)

    def test_quiet_mode_blocks_unsolicited_answer_without_new_user_note(self) -> None:
        # 1) 全新工单尚无面向用户的 Agent 回复（即使已有收件箱回执和 record 备案）：首次 answer（如对话模式首轮分析）放行。
        self.glab.issue_notes = [
            {"id": 102, "author": {"username": "pjhagent"}, "system": False, "body": "备案\n<!-- hwf-kind:record -->"},
            {"id": 101, "author": {"username": "pjhagent"}, "system": False,
             "body": "已收到目标 issue https://git.example.com/group/proj/-/issues/47 的消息。目前没有在线负责人，已转交调度入口，等待接手后回复。"},
        ]
        code0, _ = self.note("answer", "首次只读分析结论")
        self.assertEqual(code0, TR.EXIT_OK)

        # 2) 已发过 answer 回复用户后，即使用户中间发了 /status 且收件箱回了状态文本，也没有新的用户提问：再发 answer 须拦下。
        self.glab.issue_notes = [
            {"id": 115, "author": {"username": "pjhagent"}, "system": False,
             "body": "@pengjh 目标 issue https://git.example.com/group/proj/-/issues/47：打开中；状态:方案中。\n会话状态：调度者空闲。"},
            {"id": 114, "author": {"username": "pengjh"}, "system": False, "body": "/status"},
            {"id": 113, "author": {"username": "pjhagent"}, "system": False, "body": "阶段存档\n<!-- hwf-kind:record -->"},
            {"id": 112, "author": {"username": "pjhagent"}, "system": False, "body": "已答复\n<!-- hwf-kind:answer -->"},
            {"id": 110, "author": {"username": "pengjh"}, "system": False, "body": "现在进展如何？"},
        ]
        code1, msg1 = self.note("answer", "Windows CI 第一轮失败，正在继续排查")
        self.assertEqual(code1, TR.EXIT_HELD)
        self.assertIn("没有新的用户留言或提问", msg1)
        self.assertIn("#note_112", msg1)

        # 同期真正的 todo / risk / record 仍照常放行。
        self.assertEqual(self.note("todo", "需要你决定：是否切方案 B", "none")[0], TR.EXIT_OK)
        self.assertEqual(self.note("risk", "发现安全风险：隔离容器退出")[0], TR.EXIT_OK)
        self.assertEqual(self.note("record", "补充备案")[0], TR.EXIT_OK)

        # 3) 用户发出新的非纯指令留言后（即使中间已有收件箱回执和 step-done 归档，也未推飞书）：answer 恢复放行。
        self.glab.issue_notes = [
            {"id": 122, "author": {"username": "pjhagent"}, "system": False, "body": "步骤 1 完成\n<!-- hwf-kind:step-done -->"},
            {"id": 121, "author": {"username": "pjhagent"}, "system": False,
             "body": "已收到，已转交目标 issue https://git.example.com/group/proj/-/issues/47 的消息，等待调度者回复。"},
            {"id": 120, "author": {"username": "pengjh"}, "system": False, "body": "那图片缓存这一项结论如何？"},
            {"id": 112, "author": {"username": "pjhagent"}, "system": False, "body": "已答复\n<!-- hwf-kind:answer -->"},
        ]
        code2, _ = self.note("answer", "图片缓存热态命中已验证通过。")
        self.assertEqual(code2, TR.EXIT_OK)

        # 4) 详尽模式下不拦截 answer。
        TR.state_set(self.repo, TASK, "通知模式", "详尽（用户 note_125）")
        self.glab.issue_notes = [
            {"id": 130, "author": {"username": "pjhagent"}, "system": False, "body": "已答复\n<!-- hwf-kind:answer -->"},
            {"id": 120, "author": {"username": "pengjh"}, "system": False, "body": "那图片缓存这一项结论如何？"},
        ]
        self.assertEqual(self.note("answer", "详尽模式补充进展")[0], TR.EXIT_OK)

    def test_same_body_is_sent_once(self) -> None:
        self.note("answer", "结论")
        self.assertEqual(self.note("answer", "结论")[0], TR.EXIT_HELD)
        self.assertEqual(len(self.glab.posted), 1)

    def test_todo_needs_declared_action(self) -> None:
        with self.assertRaises(TR.RecordError):
            self.note("todo", "请同意合并")
        self.assertEqual(self.note("todo", "请你自己合并", "none")[0], TR.EXIT_OK)

    def test_asking_approval_for_a_merge_we_cannot_do_is_held(self) -> None:
        # 2026-11-15 #483：用户同意合并后才发现本账号没有 main 的合并权限。
        self.glab.mr["user"]["can_merge"] = False
        code, text = self.note("todo", "同意的话我来合并", f"merge={MR}")
        self.assertEqual((code, self.glab.posted), (TR.EXIT_HELD, []))
        self.assertIn("没有把", text)

    def test_mergeable_request_is_sent(self) -> None:
        self.assertEqual(self.note("todo", "同意的话我来合并", f"merge={MR}")[0], TR.EXIT_OK)

    def test_mr_that_autoclose_open_issue_is_blocked_even_with_will_none(self) -> None:
        # 2026-11-21 #484：前端 main MR 标题写了 fix: #484，调度者用 --will none 请用户点合并，一点就把 #484 自动关了。
        self.glab.closes_issues = [{"iid": 484, "state": "opened"}]
        code1, text1 = self.note("todo", "同意的话我来合并", f"merge={MR}")
        self.assertEqual((code1, self.glab.posted), (TR.EXIT_HELD, []))
        self.assertIn("自动关闭 #484", text1)
        self.assertNotIn("--will none", text1)

        code2, text2 = self.note("todo", f"请点击合并：{MR}", "none")
        self.assertEqual((code2, self.glab.posted), (TR.EXIT_HELD, []))
        self.assertIn("自动关闭 #484", text2)

        code3, _ = self.note("delivery-done", f"交付完成，上线 MR：{MR}")
        self.assertEqual((code3, self.glab.posted), (TR.EXIT_HELD, []))

        # 登记池存档（record）、已关闭的子 issue 或已合并的历史 MR 不误拦。
        self.assertEqual(self.note("record", f"登记池备忘：{MR}")[0], TR.EXIT_OK)
        self.glab.closes_issues = [{"iid": 485, "state": "closed"}]
        self.assertEqual(self.note("todo", f"请点击合并：{MR}", "none")[0], TR.EXIT_OK)
        self.glab.closes_issues = [{"iid": 484, "state": "opened"}]
        self.glab.mr["state"] = "merged"
        merged_step = (
            f"步骤 1 已合并测试分支：{MR}\n\n"
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |\n"
            "| --- | --- | --- |\n"
            "| 1. 接口返回校验 | 通过 | 纯后端接口单测：`tests/api.spec.ts` 8 条通过 |"
        )
        self.assertEqual(self.note("step-done", merged_step)[0], TR.EXIT_OK)

    def test_delivery_and_step_done_enforce_outer_acceptance_reconciliation_table(self) -> None:
        sec1 = "11111111111111111111111111111111"
        sec2 = "22222222222222222222222222222222"
        good_row_1 = (
            f"| E1 · 顶部提示关闭 | 通过 | ![E1](/uploads/{sec1}/ac1-close.mp4)<br>"
            f"时间段：00:01.5–00:12.0<br>直链：https://git.example.com/-/project/10/uploads/{sec1}/ac1-close.mp4 |"
        )

        # 1) 完全不带对账表 -> 拦下
        code, msg = self.note("delivery-done", "整项交付完成，请合并上线 MR")
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("缺少「验收标准逐条对账表」", msg)

        # 2) 对账表只藏在 <details> 折叠区里（#495 漏法） -> 拦下
        folded_only = (
            "整项交付完成\n\n<details><summary>完整内容</summary>\n\n"
            f"| 验收项 | 结果 | 录屏与时间段 |\n| --- | --- | --- |\n{good_row_1}\n\n</details>"
        )
        code, msg = self.note("delivery-done", folded_only)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("<details>", msg)

        # 3) 编号跳漏（只贴 E1 与 E5，漏掉 E2/E3/E4 —— #496 漏法） -> 拦下
        skipped_nums = "\n".join([
            "整项交付完成",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            good_row_1,
            f"| E5 · 冒烟切页 | 通过 | ![E5](/uploads/{sec2}/ac5.mp4) 00:00–00:08 "
            f"https://git.example.com/-/project/10/uploads/{sec2}/ac5.mp4 |",
        ])
        code, msg = self.note("delivery-done", skipped_nums)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("2、3、4", msg)

        # 4) 仅贴静态截图充数、未写无法录屏原因（#495 第 2/3/4 条漏法） -> 拦下
        screenshot_only = "\n".join([
            "步骤 1 完成",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            f"| 1. 右键粘贴避让 | 通过 | ![截图](/uploads/{sec1}/shot.png) "
            f"https://git.example.com/-/project/10/uploads/{sec1}/shot.png |",
        ])
        code, msg = self.note("step-done", screenshot_only)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("仅贴静态截图", msg)

        # 5) 播放器被包进反引号、缺飞书直链或缺时间段 -> 分别拦下
        backticked = "\n".join([
            "| 验收项 | 结果 | 录屏与时间段 |",
            "| --- | --- | --- |",
            f"| 1. 弹窗关闭 | 通过 | `![AC1](/uploads/{sec1}/ac1.mp4)` 00:02–00:09 "
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
        ])
        self.assertIn("反引号", self.note("step-done", backticked)[1])

        no_direct = "\n".join([
            "| 验收项 | 结果 | 录屏与时间段 |",
            "| --- | --- | --- |",
            f"| 1. 弹窗关闭 | 通过 | ![AC1](/uploads/{sec1}/ac1.mp4) 00:02–00:09 |",
        ])
        self.assertIn("/-/project/", self.note("step-done", no_direct)[1])

        no_time = "\n".join([
            "| 验收项 | 结果 | 录屏与时间段 |",
            "| --- | --- | --- |",
            f"| 1. 弹窗关闭 | 通过 | ![AC1](/uploads/{sec1}/ac1.mp4) "
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
        ])
        self.assertIn("时间段", self.note("step-done", no_time)[1])

        # 6) 手拼旧式 `/<组>/<项目>/uploads/...` 404 链接（#499 漏法） -> answer/todo/delivery-done 全部拦下
        bad_url_body = f"补发录屏：https://git.example.com/group/proj/uploads/{sec1}/ac1.mp4"
        code, msg = self.note("answer", bad_url_body)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("404", msg)

        # 7) 4 列/5 列拆出附件直链、序号或摘要列，或 3 列列序错位 -> 拦下（防止超长直链挤扁播放器）
        split_link_4col = "\n".join([
            "整项交付完成",
            "",
            "| 序号与验收项 | 结论 | 过程录屏与时间段 | 附件直链 |",
            "| --- | --- | --- | --- |",
            f"| 1. 大图超限提示 | 通过 | 主流程 00:00-02:30：<br>![AC1](/uploads/{sec1}/ac1.mp4) | "
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
        ])
        code, msg = self.note("delivery-done", split_link_4col)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("固定 3 列", msg)
        self.assertIn("当前 4 列", msg)

        split_5col = "\n".join([
            "整项交付完成",
            "",
            "| 验收项 | 结果 | 录屏与时间段 | 附件直链 | 核验摘要 |",
            "| --- | --- | --- | --- | --- |",
            f"| 1. 图标样式 | 通过 | 00:10-00:15<br>![AC1](/uploads/{sec1}/ac1.mp4) | "
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 | 浅色正常 |",
        ])
        code, msg = self.note("delivery-done", split_5col)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("固定 3 列", msg)
        self.assertIn("当前 5 列", msg)

        wrong_order_3col = "\n".join([
            "整项交付完成",
            "",
            "| 验收项 | 过程录屏与时间段 | 结果 |",
            "| --- | --- | --- |",
            f"| 1. 核心流程 | 00:00-00:15<br>![AC1](/uploads/{sec1}/ac1.mp4)<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 | 通过 |",
        ])
        code, msg = self.note("delivery-done", wrong_order_3col)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("固定 3 列", msg)

        # 8) 固定 3 列但内嵌录屏或截图未用 <br> 独立成行 -> 拦下；按 3 列 + <br> 纵排（含多段视频与补充截图） -> 放行
        inline_video = "\n".join([
            "整项交付完成",
            "",
            "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |",
            "| --- | --- | --- |",
            f"| 1. 弹窗关闭 | 通过 | ![AC1](/uploads/{sec1}/ac1.mp4) （时间段：00:00-00:19）<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
        ])
        code, msg = self.note("delivery-done", inline_video)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("未用 <br> 独立成行", msg)

        unified_3col = "\n".join([
            "整项交付完成",
            "",
            "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |",
            "|---|---|---|",
            f"| 1. 主流程与滚动固定 | 通过 | 测试站实测通过。<br>主流程 00:00-00:19：<br>"
            f"![AC1 主流程](/uploads/{sec1}/ac1.mp4)<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 <br>"
            f"细节对比截图：<br>![AC1 细节](/uploads/{sec2}/ac1-detail.png)<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec2}/ac1-detail.png |",
        ])
        code, msg = self.note("delivery-done", unified_3col)
        self.assertEqual(code, TR.EXIT_OK, msg)

    def test_card_count_recorded_mp4_and_todo_final_acceptance_bypass_are_enforced(self) -> None:
        sec1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        sec2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        # 写入含 3 条确认验收条件的需求理解卡，以及 testing/ 下录制好的 .mp4 文件。
        planning_dir = TR.state_path(self.repo, TASK).parent / "planning"
        planning_dir.mkdir(parents=True, exist_ok=True)
        card_3 = CARD.replace(
            "验收前提：无特殊前提",
            "3. 既有重复卡流程不回归 ｜ 证据：定向单测通过输出\n\n验收前提：无特殊前提",
        )
        (planning_dir / "01-arch.md").write_text(card_3, encoding="utf-8")
        testing_dir = TR.state_path(self.repo, TASK).parent / "testing" / "r1"
        testing_dir.mkdir(parents=True, exist_ok=True)
        (testing_dir / "ac1-toolbar.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42video")

        # 1) testing/ 有已录制的 .mp4，但全表 0 段视频 -> 拦下
        zero_video_table = "\n".join([
            "整项交付完成",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            "| 1. 工具栏不换行 | 通过 | 纯单测：`tests/toolbar.spec.ts` 4 条通过 |",
            "| 2. 断网重试按钮 | 通过 | 用户同意免测 #note_12 |",
            "| 3. 既有重复卡回归 | 通过 | 纯单测：`tests/dup.vitest.ts` 6 条通过 |",
        ])
        code, msg = self.note("delivery-done", zero_video_table)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("testing/ 目录已录制 .mp4", msg)

        # 2) 理解卡确认 3 条，但对账表只列了前 2 条 -> 拦下
        only_two_rows = "\n".join([
            "整项交付完成",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            f"| 1. 工具栏不换行 | 通过 | ![AC1](/uploads/{sec1}/ac1.mp4) 00:01–00:08 "
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
            "| 2. 断网重试按钮 | 通过 | 用户同意免真机验证 #note_18 |",
        ])
        code, msg = self.note("delivery-done", only_two_rows)
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("确认了 3 条验收条件", msg)

        # 3) 用 --kind todo 宣告「最终验收通过」却不附逐条对账表（#499 note_28782 绕过路径） -> 拦下
        code, msg = self.note("todo", "§9.1 最终验收通过，请先部署后端再合并上线", "none")
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("验收标准逐条对账表", msg)

        # 4) 补齐全部 3 条（含真机视频、无法录屏截图回退、纯单测）并在折叠区放完整报告 -> 放行
        complete_delivery = "\n".join([
            "整项交付完成，上线 MR 待你点击合并。",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            f"| 1. 工具栏不换行 | 通过 | ![AC1](/uploads/{sec1}/ac1.mp4)<br>00:01–00:08<br>"
            f"https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
            f"| 2. 断网重试按钮 | 通过 | 沙箱断网代理切换瞬态无法录屏，附同轮截图：<br>![AC2](/uploads/{sec2}/ac2.png)<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec2}/ac2.png |",
            "| 3. 既有重复卡回归 | 通过 | 纯单测：`tests/dup.vitest.ts` 6 条通过 |",
            "",
            "<details><summary>完整内容</summary>\n\n详细评审与归档流水\n\n</details>",
        ])
        code, _ = self.note("delivery-done", complete_delivery)
        self.assertEqual(code, TR.EXIT_OK)

        # 已发过 delivery-done 后，后续补充 todo 不再重复要求对账表
        self.assertEqual(self.note("todo", "补充提醒：最终验收通过的前置后端已部署，请合并", "none")[0], TR.EXIT_OK)

    def test_delivery_done_independence_gate(self) -> None:
        sec1 = "cccccccccccccccccccccccccccccccc"
        video_delivery = "\n".join([
            "整项交付完成，上线 MR 待你合并。",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            f"| 1. 核心流程 | 通过 | 主流程 00:01–00:08：<br>![AC1](/uploads/{sec1}/ac1.mp4)<br>"
            f"直链： https://git.example.com/-/project/10/uploads/{sec1}/ac1.mp4 |",
        ])
        unit_only_delivery = "\n".join([
            "整项交付完成，上线 MR 待你合并。",
            "",
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
            "| --- | --- | --- |",
            "| 1. 后端接口校验 | 通过 | 纯单测：`pytest tests/test_api.py` 12 条通过 |",
        ])
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Path(state_dir) / "role-ledger.jsonl"

            def write_ledger(rows: list[dict[str, str]]) -> None:
                ledger.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"HWF_STATE_DIR": state_dir}):
                # 1) 正文显式写 dev 自审 -> 即使无台账也直接拦下
                code, msg = self.note("delivery-done", f"由 dev 自审通过。\n\n{unit_only_delivery}")
                self.assertEqual(code, TR.EXIT_HELD)
                self.assertIn("独立性硬门禁", msg)

                # 2) 常规交付仅有 dev，无 code-review、无 test -> 拦下并指出两者缺失
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                ])
                code, msg = self.note("delivery-done", video_delivery)
                self.assertEqual(code, TR.EXIT_HELD)
                self.assertIn("缺少独立代码评审记录", msg)
                self.assertIn("缺少独立测试角色记录", msg)

                # 3) dev 与 code-review 撞同一个 pane/session -> 拦下
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "code-review", "name": "p-47-cr", "pane_id": "p1", "session": "s2"},
                    {"issue": "#47", "profile": "test", "name": "p-47-test", "pane_id": "p3", "session": "s3"},
                ])
                code, msg = self.note("delivery-done", video_delivery)
                self.assertEqual(code, TR.EXIT_HELD)
                self.assertIn("成员独立性冲突", msg)
                self.assertIn("同窗格 p1", msg)

                # 4) 纯单测交付：dev + 独立 code-review（无 test） -> 放行
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "code-review", "name": "p-47-cr", "pane_id": "p2", "session": "s2"},
                ])
                code, _ = self.note("delivery-done", unit_only_delivery)
                self.assertEqual(code, TR.EXIT_OK)

                # 5) debug 模式免 code-review，但必须有独立 test（不与 dev 重合）
                TR.state_set(self.repo, TASK, "当前阶段", "debug 模式验证完成")
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "test", "name": "p-47-test", "pane_id": "p3", "session": "s3"},
                ])
                code, _ = self.note("delivery-done", video_delivery + "\n\n（debug 模式交付）")
                self.assertEqual(code, TR.EXIT_OK)

                # 5b) 极简短路径（摸底确认为简单需求并经用户确认验收卡）：免 code-review，但仍硬校验独立 test 且 dev != test
                TR.state_set(self.repo, TASK, "当前阶段", "极简短路径验证完成")
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                ])
                code, msg = self.note("delivery-done", video_delivery + "\n\n（极简短路径交付）")
                self.assertEqual(code, TR.EXIT_HELD)
                self.assertIn("缺少独立测试角色记录", msg)
                self.assertNotIn("缺少独立代码评审记录", msg)

                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "test", "name": "p-47-test", "pane_id": "p1", "session": "s2"},
                ])
                code, msg = self.note("delivery-done", video_delivery + "\n\n（极简短路径撞窗格）")
                self.assertEqual(code, TR.EXIT_HELD)
                self.assertIn("成员独立性冲突", msg)

                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "test", "name": "p-47-test", "pane_id": "p3", "session": "s3"},
                ])
                code, _ = self.note("delivery-done", video_delivery + "\n\n（极简短路径独立真机交付）")
                self.assertEqual(code, TR.EXIT_OK)

                # 6) 常规交付三角色完全独立 -> 放行
                TR.state_set(self.repo, TASK, "当前阶段", "常规交付验收完成")
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "code-review", "name": "p-47-cr", "pane_id": "p2", "session": "s2"},
                    {"issue": "#47", "profile": "test", "name": "p-47-test", "pane_id": "p3", "session": "s3"},
                ])
                code, _ = self.note("delivery-done", video_delivery + "\n\n（常规全独立交付）")
                self.assertEqual(code, TR.EXIT_OK)

                # 6b) 独立 test-desktop（Electron / Computer Use 专职验收）同样受独立性硬门禁认可
                write_ledger([
                    {"issue": "#47", "profile": "dev", "name": "p-47-dev", "pane_id": "p1", "session": "s1"},
                    {"issue": "#47", "profile": "code-review", "name": "p-47-cr", "pane_id": "p2", "session": "s2"},
                    {"issue": "#47", "profile": "test-desktop", "name": "p-47-test-desktop", "pane_id": "p4", "session": "s4"},
                ])
                code, _ = self.note("delivery-done", video_delivery + "\n\n（桌面端独立交付）")
                self.assertEqual(code, TR.EXIT_OK)

    def test_protected_tag_blocks_and_unreadable_rule_is_disclosed(self) -> None:
        will = "tag=https://git.example.com/group/proj@2.7.20"
        self.glab.protected_tags = [{"name": "*", "create_access_levels": [{"access_level": 40}]}]
        self.assertEqual(self.note("todo", "同意的话我打 tag", will)[0], TR.EXIT_HELD)
        self.glab.protected_tags = TR._WR.WrapupError("403 Forbidden")
        self.assertEqual(self.note("todo", "同意的话我打 tag", will)[0], TR.EXIT_OK)
        self.assertIn("读不到", self.glab.posted[-1])


SHIPPED, PENDING = "a" * 40, "b" * 40
OLD_DESCRIPTION = """<!-- hwf:start 以下由交付流程维护 -->
## 进度
- [x] 1. 手勾的步骤，后面跟着一长串分支和流水线

## 上线清单
| 仓库 | release 分支 | 改了什么 | 有没有数据库改动 |
| --- | --- | --- | --- |
| frontend/web-v1 | release-47 | 接口接入 | 无 |

---
<!-- hwf:end -->

## 用户原文
别动我"""


class ProgressGlab:
    """issue 描述可读写；merge_base 只把 SHIPPED 判为已进 release。"""

    def __init__(self) -> None:
        self.description = OLD_DESCRIPTION
        self.puts = 0
        self.issue_notes: list[dict[str, Any]] = []

    def __call__(self, host: str, method: str, path: str, *fields: str) -> Any:
        if path == "user":
            return {"username": "pjhagent"}
        if "/notes?" in path:
            return list(self.issue_notes)
        if "merge_base" in path:
            sha = path.split("refs[]=")[1].split("&")[0]
            return {"id": sha if sha == SHIPPED else "c" * 40}
        if method == "PUT":
            self.puts += 1
            self.description = fields[0].split("=", 1)[1]
            return {}
        return {"description": self.description}


class ProgressTests(Case):
    def setUp(self) -> None:
        super().setUp()
        self.issue = ProgressGlab()
        patcher = patch.object(TR._WR, "glab_api", self.issue)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.steps = {"steps": [
            {"title": "接口接入", "commits": [{"project": "group/proj", "sha": SHIPPED}]},
            {"title": "页面改版", "status": "待汇总", "remaining": "等待合入发布分支", "blocked_by": [1],
             "commits": [{"project": "group/proj", "sha": PENDING}]},
            {"title": "桌面端移植", "blocked_by": [2]}]}

    def test_ticks_only_what_reached_release_and_keeps_user_text(self) -> None:
        # 2026-11-19 #484：代码还没进 release-484 就手勾了 9 项。
        TR.state_set(self.repo, TASK, "当前阶段", "页面改版开发中")
        TR.progress(self.repo, TASK, ISSUE, self.steps)
        text = self.issue.description
        self.assertIn("- [x] 1. 接口接入（已在 release-47）", text)
        self.assertIn("- [ ] 2. **待汇总**｜页面改版。等待合入发布分支（依赖步骤 1）", text)
        self.assertIn("- [ ] 3. **待核实**｜桌面端移植（依赖步骤 2）", text)
        self.assertIn("**现在**：页面改版开发中", text)
        self.assertIn("**等你处理**：无", text)
        self.assertIn("| frontend/web-v1 | release-47 | 接口接入 | 无 |", text)
        self.assertTrue(text.rstrip().endswith("## 用户原文\n别动我"))
        self.assertEqual(text.count(TR.AREA_OPEN), 1)
        self.assertNotIn("手勾的步骤", text)

    def test_state_change_refreshes_issue_without_restating_steps(self) -> None:
        # 2026-11-19 #484：进展只记在 STATE 和评论里，正文 7 小时没变。
        TR.progress(self.repo, TASK, ISSUE, self.steps)
        TR.state_set(self.repo, TASK, "待用户事项", "请拍板续传时机 note_27074")
        self.assertIn("**等你处理**：请拍板续传时机 note_27074", self.issue.description)
        TR.state_set(self.repo, TASK, "最近用户通知", "note_1")
        self.assertEqual(self.issue.puts, 2)

    def test_long_lines_are_refused_before_anything_is_written(self) -> None:
        TR.progress(self.repo, TASK, ISSUE, self.steps)
        with self.assertRaises(TR.RecordError):
            TR.state_set(self.repo, TASK, "当前阶段", "细" * (TR.NOW_LIMIT + 1))
        with self.assertRaises(TR.RecordError):
            TR.progress(self.repo, TASK, steps={"steps": [{"title": "长" * (TR.TITLE_LIMIT + 1)}]})
        self.assertEqual(self.issue.puts, 1)

    def test_missing_release_branch_means_nothing_ticked(self) -> None:
        def no_branch(host: str, method: str, path: str, *fields: str) -> Any:
            if "merge_base" in path:
                raise TR._WR.WrapupError("glab api GET 失败：Could not find ref: release-47")
            return self.issue(host, method, path, *fields)
        with patch.object(TR._WR, "glab_api", no_branch):
            TR.progress(self.repo, TASK, ISSUE, self.steps)
        self.assertNotIn("[x]", self.issue.description)


CARD = """## 给用户的摘要
直达路径。

## 完整内容
复杂度判定：直达路径

### 现状
- 入口在 src/views/Foo.vue:12，复用 useBar（src/composables/useBar.ts:40）

**历史与坑：**
- 已查 git log、关联 issue、记忆库，无相关记录

**验收条件**
1. 宽 1200px 时工具栏不换行 ｜ 证据：该宽度下的页面截图
2. 保存失败时出现重试按钮
   ｜ **证据：** 断网后点击保存的截图

验收前提：无特殊前提

关键决定：无
"""


class CardCheckTests(unittest.TestCase):
    def test_complete_card_passes(self) -> None:
        self.assertEqual(TR.card_check(CARD), [])

    def test_minimal_path_card_passes(self) -> None:
        minimal = CARD.replace("复杂度判定：直达路径", "复杂度判定：极简路径\n先出方案：不要\n防风险：不要")
        self.assertEqual(TR.card_check(minimal), [])

    def test_acceptance_without_evidence_is_reported_by_number(self) -> None:
        problems = TR.card_check(CARD.replace(" ｜ 证据：该宽度下的页面截图", ""))
        self.assertEqual(len(problems), 1)
        self.assertIn("第 1 条", problems[0])

    def test_old_style_verdict_without_card_is_held(self) -> None:
        old = "复杂度判定：直达路径\n理由：小改动\n依据：src/a.ts:3\n关键决定：无\n"
        self.assertEqual(len(TR.card_check(old)), 4)

    def test_acceptance_prerequisites_must_be_written(self) -> None:
        problems = TR.card_check(CARD.replace("验收前提：无特殊前提\n", ""))
        self.assertEqual(len(problems), 1)
        self.assertIn("验收前提", problems[0])

    def test_status_quo_needs_file_line(self) -> None:
        problems = TR.card_check(CARD.replace("src/views/Foo.vue:12", "Foo 页面").replace("（src/composables/useBar.ts:40）", ""))
        self.assertEqual(len(problems), 1)
        self.assertIn("现状", problems[0])

    def test_command_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "verdict.md"
            path.write_text(CARD, encoding="utf-8")
            self.assertEqual(TR.main(["card-check", "--file", str(path)]), TR.EXIT_OK)
            path.write_text("复杂度判定：直达路径\n", encoding="utf-8")
            self.assertEqual(TR.main(["card-check", "--file", str(path)]), TR.EXIT_HELD)


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.remote = str(root / "origin.git")
        self.repo = str(root / "work")
        self._git(str(root), "init", "--bare", self.remote)
        self._git(str(root), "clone", self.remote, self.repo)
        self._git(self.repo, "config", "user.email", "test@example.com")
        self._git(self.repo, "config", "user.name", "Tester")
        self._git(self.repo, "config", "commit.gpgsign", "false")
        self._git(self.repo, "config", "core.hooksPath", "/dev/null")
        self._git(self.repo, "checkout", "-b", "main")
        self._write("app.ts", "export const v = 1;\n")
        self._write("shared.ts", "export const s = 'base';\n")
        self._commit("init main")
        self._git(self.repo, "push", "-u", "origin", "main")
        self._git(self.repo, "push", "origin", "main:develop")
        self._git(self.repo, "push", "origin", "main:release-47")

    def _git(self, cwd: str, *args: str) -> str:
        res = TR._WR.git(cwd, *args)
        if res.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {res.stderr}\n{res.stdout}")
        return res.stdout.strip()

    def _write(self, rel: str, content: str) -> None:
        target = Path(self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _commit(self, msg: str) -> str:
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-m", msg)
        return self._git(self.repo, "rev-parse", "HEAD")

    def test_clean_single_branch_matches_release_tree_and_develop(self) -> None:
        self._git(self.repo, "checkout", "-b", "feat/issue-47", "origin/release-47")
        self._write("app.ts", "export const v = 2;\n")
        feat_sha = self._commit("feat: update v")
        # 模拟 develop 另有无关文件改动，再合入本需求分支。
        self._git(self.repo, "checkout", "-b", "dev-local", "origin/develop")
        self._write("other.ts", "export const other = true;\n")
        self._commit("feat: unrelated develop work")
        self._git(self.repo, "merge", "--no-ff", feat_sha, "-m", "merge feat into develop")
        self._git(self.repo, "push", "origin", "dev-local:develop")
        # 合入 release-47。
        self._git(self.repo, "checkout", "-b", "rel-local", "origin/release-47")
        self._git(self.repo, "merge", "--no-ff", feat_sha, "-m", "merge feat into release-47")
        self._git(self.repo, "push", "origin", "rel-local:release-47")

        code = TR.main([
            "release-check", "--repo", self.repo, "--release", "release-47",
            "--base", "origin/main", "--develop", "origin/develop", "--commit", feat_sha,
        ])
        self.assertEqual(code, TR.EXIT_OK)
        report = TR.release_check(self.repo, "release-47", "origin/main", [feat_sha], "origin/develop")
        self.assertTrue(report["same_tree_as_single_commit"])
        self.assertEqual(report["changed_files"], ["app.ts"])
        self.assertEqual(report["problems"], [])

    def test_foreign_commit_on_release_is_held(self) -> None:
        self._git(self.repo, "checkout", "-b", "feat/issue-47", "origin/release-47")
        self._write("app.ts", "export const v = 2;\n")
        feat_sha = self._commit("feat: update v")
        self._git(self.repo, "checkout", "-b", "rel-local", "origin/release-47")
        self._git(self.repo, "merge", "--no-ff", feat_sha, "-m", "merge feat")
        self._write("rogue.ts", "export const bad = 1;\n")
        self._commit("chore: accidental extra commit")
        self._git(self.repo, "push", "origin", "rel-local:release-47")

        report = TR.release_check(self.repo, "release-47", "origin/main", [feat_sha])
        self.assertFalse(report["same_tree_as_single_commit"])
        self.assertTrue(any("非本需求提交" in p for p in report["problems"]))
        self.assertEqual(
            TR.main(["release-check", "--repo", self.repo, "--release", "release-47", "--commit", feat_sha]),
            TR.EXIT_HELD,
        )

    def test_unauthorized_develop_merge_into_feature_branch_is_held(self) -> None:
        self._git(self.repo, "checkout", "-b", "dev-local", "origin/develop")
        self._write("dev_only.ts", "export const devOnly = 1;\n")
        self._commit("feat: develop only wiring")
        self._git(self.repo, "push", "origin", "dev-local:develop")

        self._git(self.repo, "checkout", "-b", "feat/issue-47", "origin/release-47")
        self._write("app.ts", "export const v = 2;\n")
        self._commit("feat: update v")
        self._git(self.repo, "merge", "--no-ff", "origin/develop", "-m", "bad: merge develop into feature")
        polluted_sha = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "push", "origin", f"{polluted_sha}:refs/heads/release-47")

        report = TR.release_check(self.repo, "release-47", "origin/main", [polluted_sha], "origin/develop")
        self.assertTrue(any("未批准合并提交" in p for p in report["problems"]))

    def test_shared_file_diff_with_develop_returns_held_for_review(self) -> None:
        self._git(self.repo, "checkout", "-b", "feat/issue-47", "origin/release-47")
        self._write("shared.ts", "export const s = 'issue-47';\n")
        feat_sha = self._commit("feat: touch shared")
        self._git(self.repo, "push", "origin", f"{feat_sha}:refs/heads/release-47")
        # develop 上同一文件另有其他需求的后续改动。
        self._git(self.repo, "checkout", "-b", "dev-local", "origin/develop")
        self._git(self.repo, "merge", "--no-ff", feat_sha, "-m", "merge 47")
        self._write("shared.ts", "export const s = 'issue-47 + other';\n")
        self._commit("feat: other task also touched shared.ts")
        self._git(self.repo, "push", "origin", "dev-local:develop")

        report = TR.release_check(self.repo, "release-47", "origin/main", [feat_sha], "origin/develop")
        self.assertEqual(report["develop_diff_files"], ["shared.ts"])
        self.assertTrue(any("shared.ts" in p for p in report["problems"]))

    def test_parallel_develop_cherry_pick_passes_via_patch_verification(self) -> None:
        # 复现 #519：同一文件在 develop 上有其他需求改了互不冲突的不同区域，本需求以 cherry-pick 集成
        base_lines = [f"export const line{i} = {i};\n" for i in range(1, 16)]
        self._git(self.repo, "checkout", "main")
        self._write("parallel.ts", "".join(base_lines))
        self._commit("chore: seed parallel.ts")
        self._git(self.repo, "push", "origin", "main")
        self._git(self.repo, "push", "origin", "main:develop")
        self._git(self.repo, "push", "origin", "main:release-47")

        # 本需求在 release-47 上改底部第 14、15 行（2 个 commit）
        self._git(self.repo, "checkout", "-b", "feat/issue-47-p", "origin/release-47")
        rel_lines = list(base_lines)
        rel_lines[13] = "export const line14 = 140;\n"
        self._write("parallel.ts", "".join(rel_lines))
        c1 = self._commit("feat: update line14")
        rel_lines[14] = "export const line15 = 150;\n"
        self._write("parallel.ts", "".join(rel_lines))
        c2 = self._commit("feat: update line15")
        self._git(self.repo, "push", "origin", f"{c2}:refs/heads/release-47")

        # develop 上其他需求改了第 1 行，再 cherry-pick 本需求的 c1、c2
        self._git(self.repo, "checkout", "-b", "dev-parallel", "origin/develop")
        dev_lines = list(base_lines)
        dev_lines[0] = "export const line1 = 999;\n"
        self._write("parallel.ts", "".join(dev_lines))
        self._commit("feat: other task modified line1")
        self._git(self.repo, "cherry-pick", c1, c2)
        self._git(self.repo, "push", "origin", "dev-parallel:develop")

        report = TR.release_check(self.repo, "release-47", "origin/main", [c1, c2], "origin/develop")
        self.assertEqual(report["develop_diff_files"], [])
        self.assertEqual(report["develop_patch_matched_files"], ["parallel.ts"])
        self.assertEqual(report["problems"], [])
        text = TR.format_release_check(report)
        self.assertIn("matched (patch-verified: parallel.ts)", text)
        self.assertIn("status: ok", text)
        self.assertEqual(
            TR.main([
                "release-check", "--repo", self.repo, "--release", "release-47",
                "--base", "origin/main", "--develop", "origin/develop", "--commit", c1, "--commit", c2,
            ]),
            TR.EXIT_OK,
        )

    def test_unmerged_or_altered_cherry_pick_on_develop_remains_held(self) -> None:
        base_lines = [f"export const line{i} = {i};\n" for i in range(1, 16)]
        self._git(self.repo, "checkout", "main")
        self._write("parallel.ts", "".join(base_lines))
        self._commit("chore: seed parallel.ts")
        self._git(self.repo, "push", "origin", "main")
        self._git(self.repo, "push", "origin", "main:develop")
        self._git(self.repo, "push", "origin", "main:release-47")

        self._git(self.repo, "checkout", "-b", "feat/issue-47-u", "origin/release-47")
        rel_lines = list(base_lines)
        rel_lines[13] = "export const line14 = 140;\n"
        self._write("parallel.ts", "".join(rel_lines))
        c1 = self._commit("feat: update line14")
        self._git(self.repo, "push", "origin", f"{c1}:refs/heads/release-47")

        # 场景 1：develop 上压根没合入本需求
        r_unmerged = TR.release_check(self.repo, "release-47", "origin/main", [c1], "origin/develop")
        self.assertEqual(r_unmerged["develop_diff_files"], ["parallel.ts"])
        self.assertEqual(r_unmerged["develop_patch_matched_files"], [])
        self.assertTrue(r_unmerged["problems"])

        # 场景 2：develop 上手工改动了该行内容导致 patch-id 与补丁均不同
        self._git(self.repo, "checkout", "-b", "dev-altered", "origin/develop")
        dev_lines = list(base_lines)
        dev_lines[0] = "export const line1 = 999;\n"
        dev_lines[13] = "export const line14 = 141;\n"
        self._write("parallel.ts", "".join(dev_lines))
        self._commit("feat: manually tweaked line14 on develop")
        self._git(self.repo, "push", "origin", "dev-altered:develop")

        r_altered = TR.release_check(self.repo, "release-47", "origin/main", [c1], "origin/develop")
        self.assertEqual(r_altered["develop_diff_files"], ["parallel.ts"])
        self.assertEqual(r_altered["develop_patch_matched_files"], [])
        self.assertTrue(r_altered["problems"])


class ContentGuardTests(Case):
    def test_deterministic_secret_regex_holds_note_offline(self) -> None:
        tok = "glpat-" + "A9b8C7d6E5f4G3h2J1k0L9m8"
        code, msg = self.note("answer", f"已排障完成，临时调试令牌 {tok} 供参考")
        self.assertEqual(code, TR.EXIT_HELD)
        self.assertIn("高危私钥/Token", msg)
        self.assertEqual(self.glab.posted, [])

    def test_jev_holds_plaintext_password_and_allows_non_sensitive_long_notes(self) -> None:
        class FakeNoteJev:
            def __init__(self, secret: float) -> None:
                self.secret = secret
                self.seen_questions: list[str] = []

            def decide(self, *, questions: Any = None, **_: Any) -> Any:
                self.seen_questions = sorted((questions or {}).keys())
                ans: dict[str, Any] = {"secret_exposed": {"type": "noul", "noul": self.secret}}
                return TR._JC.JevResult.from_payload({"model": "jev-1.14.0", "answers": ans})

        with patch.object(TR._m("_JG"), "HWF_HOME", Path(__file__).resolve().parents[1]):
            jev_bad = FakeNoteJev(secret=0.92)
            code1, msg1 = TR.note(
                self.repo, TASK, ISSUE, "answer",
                "测试账号 admin@example.com 的密码是 P@ssw0rd2026!，已验证登录。",
                [], jev=jev_bad,
            )
            self.assertEqual(code1, TR.EXIT_HELD)
            self.assertIn("明文密码或敏感密钥", msg1)
            self.assertEqual(jev_bad.seen_questions, ["secret_exposed"])
            self.assertEqual(self.glab.posted, [])

            # 已砍掉文风类 missing_top_conclusion 规则，非敏感长评论不再被 Jev 误拦
            jev_ok = FakeNoteJev(secret=0.01)
            long_rambling = "首先我去查了 nginx 日志和网关转发配置，接着对比了三个文件的超时参数，" * 14 + "所以最后请拍板选方案 A。"
            code2, _ = TR.note(
                self.repo, TASK, ISSUE, "todo", long_rambling, ["none"],
                jev=jev_ok,
            )
            self.assertEqual(code2, TR.EXIT_OK)
            self.assertEqual(jev_ok.seen_questions, ["secret_exposed"])

    def test_state_set_waiting_user_holds_when_origin_issue_has_unanswered_user_note(self) -> None:
        # 先发一条 stage 评论写入 notes.jsonl，登记原 issue URL。
        TR.state_set(self.repo, TASK, "通知模式", "详尽")
        code0, _ = self.note("stage", "进入集成验证")
        self.assertEqual(code0, TR.EXIT_OK)

        # 用户追问晚于最近实质回复（仅有一条 stage 不算答复用户）：切等待态返回 EXIT_HELD(3)。
        self.glab.issue_notes = [
            {"id": 910, "author": {"username": "pjhagent"}, "system": False, "body": "内部阶段\n<!-- hwf-kind:stage -->"},
            {"id": 909, "author": {"username": "pengjh"}, "system": False, "body": "这个开关会影响存量画布吗？"},
            {"id": 905, "author": {"username": "pjhagent"}, "system": False, "body": "前期确认\n<!-- hwf-kind:todo -->"},
        ]
        out = io.StringIO()
        with redirect_stdout(out):
            rc_wait = TR.main([
                "state-set", "--repo", self.repo, "--task", TASK,
                "--field", "待用户事项", "--value", "请合并 release MR",
            ])
            rc_stage = TR.main([
                "state-set", "--repo", self.repo, "--task", TASK,
                "--field", "当前阶段", "--value", "状态:待上线",
            ])
        self.assertEqual(rc_wait, TR.EXIT_HELD)
        self.assertEqual(rc_stage, TR.EXIT_HELD)
        self.assertIn("尚未得到实质回复", out.getvalue())

        # 非等待用户的状态推进不受阻拦。
        self.assertEqual(
            TR.main(["state-set", "--repo", self.repo, "--task", TASK, "--field", "当前阶段", "--value", "开发中"]),
            TR.EXIT_OK,
        )

        # 补发 answer 实质答复后，切等待态正常放行。
        self.glab.issue_notes.insert(
            0, {"id": 911, "author": {"username": "pjhagent"}, "system": False, "body": "不影响存量画布。\n<!-- hwf-kind:answer -->"}
        )
        self.assertEqual(
            TR.main([
                "state-set", "--repo", self.repo, "--task", TASK,
                "--field", "待用户事项", "--value", "请合并 release MR",
            ]),
            TR.EXIT_OK,
        )

    def test_brief_html_renders_recovery_page_with_svg_four_questions_and_reply_dock(self) -> None:
        st_path = TR.state_path(self.repo, TASK)
        st_path.parent.mkdir(parents=True, exist_ok=True)
        st_path.write_text(
            f"# {TASK} 调度记录\n\n"
            f"{TR.TOP_OPEN}\n"
            "- 通知模式：免打扰\n"
            "- 当前阶段：评审与冒烟验收\n"
            "- 下一动作：等待用户确认上线顺序\n"
            "- 待用户事项：请确认是否先上线后端再合并前端 MR\n"
            "- 最近用户通知：https://git.example.com/frontend/web-v1/-/issues/484#note_10\n"
            f"{TR.TOP_CLOSE}\n\n"
            "## 关键决定\n"
            "- 理由：复用现有上传队列，不另起新协议。\n"
            "- 刻意不做：暂不重构旧版移动端入口。\n\n"
            "## 历史与坑\n"
            "- 回滚方案：如接口不兼容，先回退前端版本并保留新字段向后兼容。\n"
            "- 这次踩坑与收获：上传前校验写席位，避免无权限用户静默失败。\n",
            encoding="utf-8",
        )
        (st_path.parent / "reviews").mkdir(exist_ok=True)
        (st_path.parent / "reviews" / "r1.md").write_text("通过\n", encoding="utf-8")
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = TR.main(["brief-html", "--repo", self.repo, "--task", TASK])
        self.assertEqual(rc, TR.EXIT_OK)
        brief_path = Path(out_buf.getvalue().strip())
        self.assertTrue(brief_path.is_file())
        doc = brief_path.read_text(encoding="utf-8")
        self.assertIn("30 秒恢复现场", doc)
        self.assertIn("刻意不做：暂不重构旧版移动端入口", doc)
        self.assertIn("4. 核心四问自检", doc)
        self.assertIn("一键复制回复指令", doc)
        self.assertIn("r1.md", doc)
        # 结构 SVG 遵守透明底主题变量铁线（仅允许 url(#arrow)）
        svg_part = doc.split("<svg", 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("#", svg_part.replace("url(#arrow)", ""))

    def test_split_plan_validation_registration_and_progress_render(self) -> None:
        state_dir = Path(self.repo) / ".test-hwf-state"
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            # 缺少 approved_by 被拒
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "shared",
                    "steps": [{"title": "子1"}, {"title": "子2"}],
                })
            # 环依赖被拒
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "shared",
                    "approved_by": f"{ISSUE}#note_1",
                    "steps": [
                        {"title": "子1", "blocked_by": [2]},
                        {"title": "子2", "blocked_by": [1]},
                    ],
                })
            # 非法 release_mode / 并发上限超 cap 被拒
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "unknown",
                    "approved_by": f"{ISSUE}#note_1",
                    "steps": [{"title": "子1"}, {"title": "子2"}],
                })
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "shared",
                    "approved_by": f"{ISSUE}#note_1",
                    "max_concurrency": 9,
                    "steps": [{"title": "子1"}, {"title": "子2"}],
                })

            # shared 模式正常落盘并通过 CLI 子命令调用
            plan_file = Path(self.repo) / "plan.json"
            plan_file.write_text(json.dumps({
                "release_mode": "一起上线",
                "approved_by": f"{ISSUE}#note_10",
                "steps": [
                    {"title": "后端接口", "writable_files": ["api/a.py"], "acceptance": ["接口返回 200"]},
                    {"title": "前端接入", "blocked_by": [1], "writable_files": ["web/a.ts"], "acceptance": ["界面正常展示"]},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = TR.main([
                    "split-plan", "--repo", self.repo, "--task", TASK,
                    "--issue", ISSUE, "--plan-file", str(plan_file), "--no-sync",
                ])
            self.assertEqual(rc, TR.EXIT_OK)
            self.assertIn("一起上线", out_buf.getvalue())
            saved = json.loads((TR.state_path(self.repo, TASK).parent / "progress.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["release_mode"], "shared")
            self.assertEqual(saved["max_concurrency"], TR.DEFAULT_MAX_SUBTASKS)
            self.assertFalse(saved["steps"][0]["deploy_develop"])
            self.assertEqual(saved["steps"][1]["blocked_by"], [1])

            # 注册表已写入
            reg = json.loads((state_dir / "split-plans.json").read_text(encoding="utf-8"))
            self.assertIn(ISSUE, reg)
            self.assertEqual(reg[ISSUE]["release_mode"], "shared")

            # 进度表渲染包含状态、依赖与目标分支标记
            saved_done_step = {**saved["steps"][0], "state": "done", "merged_to_release": True}
            md_shared = "\n".join(TR.render_steps(
                "https://git.example.com/frontend/web-v1", "release-484",
                [saved_done_step, saved["steps"][1]], release_mode="shared",
            ))
            self.assertIn("已在 release-484", md_shared)
            self.assertIn("依赖步骤 1", md_shared)

            # independent 模式默认 deploy_develop=True 且目标为 main
            saved_ind = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_11",
                "steps": [
                    {"title": "独立功能 A", "state": "done", "merged_to_main": True},
                    {"title": "独立功能 B", "blocked_by": [1]},
                ],
            }, sync_issue=False)
            self.assertTrue(saved_ind["steps"][0]["deploy_develop"])
            md_ind = "\n".join(TR.render_steps(
                "https://git.example.com/frontend/web-v1", "release-484",
                saved_ind["steps"], release_mode="independent", main_branch="main",
            ))
            self.assertIn("已合入 main", md_ind)

            # 字符串形态 acceptance / writable_files 自动规范化为非空列表，绝不按单字拆碎
            norm_str = TR.validate_split_plan({
                "release_mode": "shared",
                "approved_by": f"{ISSUE}#note_12",
                "steps": [
                    {
                        "title": "子1",
                        "acceptance": "1. src/a.ts <= 1000 行\n2. 显式 any 清零",
                        "writable_files": "src/a.ts\nsrc/b.ts",
                    },
                    {"title": "子2", "acceptance": ["单测全绿"]},
                ],
            })
            self.assertEqual(norm_str["steps"][0]["acceptance"], ["1. src/a.ts <= 1000 行", "2. 显式 any 清零"])
            self.assertEqual(norm_str["steps"][0]["writable_files"], ["src/a.ts", "src/b.ts"])

            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "shared",
                    "approved_by": f"{ISSUE}#note_12",
                    "steps": [{"title": "子1", "acceptance": 123}, {"title": "子2"}],
                })

            # 注销拆单注册表后条目被移除
            self.assertTrue(TR.unregister_split_plan(ISSUE))
            self.assertFalse(TR.unregister_split_plan(ISSUE))
            reg_after = json.loads((state_dir / "split-plans.json").read_text(encoding="utf-8"))
            self.assertNotIn(ISSUE, reg_after)

    def test_split_plan_new_batch_resets_step_state_and_clears_parent_notified_at(self) -> None:
        """回归 #634：同一父单重开新批次时绝不按数组下标继承上一批完成态，并清理旧 parent_notified_at。"""
        state_dir = Path(self.repo) / ".test-hwf-state-batch"
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            pf = TR.progress_path(self.repo, TASK)
            pf.parent.mkdir(parents=True, exist_ok=True)
            batch1 = {
                "issue": ISSUE,
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_10",
                "max_concurrency": 2,
                "main_branch": "main",
                "parent_notified_at": "2026-12-10T16:18:01Z",
                "steps": [
                    {
                        "id": 1,
                        "title": "底座令牌对齐",
                        "blocked_by": [],
                        "status": "已完成",
                        "state": "done",
                        "child": 608,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/608",
                        "merged_to_main": True,
                        "mr_iid": 2601,
                    },
                    {
                        "id": 2,
                        "title": "接入守卫并全仓复扫",
                        "blocked_by": [1],
                        "status": "已完成",
                        "state": "done",
                        "child": 630,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/630",
                        "merged_to_main": True,
                        "mr_iid": 2695,
                    },
                ],
            }
            pf.write_text(json.dumps(batch1, ensure_ascii=False, indent=2), encoding="utf-8")

            # 1a. 回归 #607/#650/#651：新批次换了 approved_by，若把上一批已完成步骤重新塞入且未带 child，
            #     默认直接阻止写盘以防静默重置为 pending 并被收件箱抢跑重复派单
            with self.assertRaises(TR.RecordError) as ctx:
                TR.split_plan(self.repo, TASK, ISSUE, {
                    "release_mode": "independent",
                    "approved_by": f"{ISSUE}#note_20",
                    "max_concurrency": 2,
                    "steps": [
                        {"title": "[第二批 P1-B1] 公共 UI 原语"},
                        {"title": "接入守卫并全仓复扫", "blocked_by": [1]},
                        {"title": "[第二批 P1-B10] 下线旧 Spinner", "blocked_by": [1, 2]},
                    ],
                }, sync_issue=False)
            self.assertIn("已阻止写盘", str(ctx.exception))
            self.assertIn("原 #630", str(ctx.exception))
            # 确认磁盘上的 progress.json 未被污染或降级
            untouched = json.loads(pf.read_text(encoding="utf-8"))
            self.assertEqual([s["state"] for s in untouched["steps"]], ["done", "done"])
            self.assertEqual([s["child"] for s in untouched["steps"]], [608, 630])

            # 1b. 新批次使用带批次前缀的新标题（不与上一批已完成步骤重名）-> 正常放行并清除 parent_notified_at
            saved_batch2 = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_20",
                "max_concurrency": 2,
                "steps": [
                    {"title": "[第二批 P1-B1] 公共 UI 原语"},
                    {"title": "[第二批 P1-B10] 接入守卫并全仓复扫", "blocked_by": [1]},
                ],
            }, sync_issue=False)
            self.assertNotIn("parent_notified_at", saved_batch2)
            for step in saved_batch2["steps"]:
                self.assertEqual(step["state"], "pending")
                self.assertEqual(step["status"], "未开始")
                for leaked in ("child", "child_url", "merged_to_main", "merged_to_release", "commits", "mr_iid"):
                    self.assertNotIn(leaked, step)

            # 1c. 显式退路：确需复用完全相同标题重派时，传 allow_reset_completed=True 放行并清除 parent_notified_at
            pf.write_text(json.dumps(batch1, ensure_ascii=False, indent=2), encoding="utf-8")
            saved_forced = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_20",
                "max_concurrency": 2,
                "steps": [
                    {"title": "[第二批 P1-B1] 公共 UI 原语"},
                    {"title": "接入守卫并全仓复扫", "blocked_by": [1]},
                ],
            }, sync_issue=False, allow_reset_completed=True)
            self.assertNotIn("parent_notified_at", saved_forced)
            self.assertEqual([s["state"] for s in saved_forced["steps"]], ["pending", "pending"])
            self.assertNotIn("child", saved_forced["steps"][1])

            # 2. 即使调度者忘了换 approved_by，只要步骤标题不同也绝不按数组下标错继承旧完成态
            pf.write_text(json.dumps(batch1, ensure_ascii=False, indent=2), encoding="utf-8")
            saved_same_approval = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_10",
                "steps": [
                    {"title": "[第二批 P1-B1] 全新步骤一"},
                    {"title": "[第二批 P1-B2] 全新步骤二", "blocked_by": [1]},
                ],
            }, sync_issue=False)
            self.assertNotIn("parent_notified_at", saved_same_approval)
            for step in saved_same_approval["steps"]:
                self.assertEqual(step["state"], "pending")
                self.assertNotIn("child", step)
                self.assertNotIn("merged_to_main", step)

    def test_split_plan_same_batch_matches_by_title_and_child_preserves_status(self) -> None:
        """同批次插入/重排步骤时按 child 或标题精准继承状态并同步 status；全完成幂等重跑保留 parent_notified_at。"""
        state_dir = Path(self.repo) / ".test-hwf-state-preserve"
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            pf = TR.progress_path(self.repo, TASK)
            pf.parent.mkdir(parents=True, exist_ok=True)
            commit_a = "a" * 40
            running_plan = {
                "issue": ISSUE,
                "release_mode": "shared",
                "approved_by": f"{ISSUE}#note_10",
                "max_concurrency": 2,
                "main_branch": "main",
                "steps": [
                    {
                        "id": 1,
                        "title": "后端接口",
                        "blocked_by": [],
                        "status": "已完成",
                        "state": "done",
                        "child": 701,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/701",
                        "merged_to_release": True,
                        "commits": [{"project": "frontend/web-v1", "sha": commit_a}],
                    },
                    {
                        "id": 2,
                        "title": "旧前端方案",
                        "blocked_by": [1],
                        "status": "未开始",
                        "state": "pending",
                    },
                    {
                        "id": 3,
                        "title": "联调收尾",
                        "blocked_by": [1, 2],
                        "status": "进行中",
                        "state": "running",
                        "child": 703,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/703",
                    },
                ],
            }
            pf.write_text(json.dumps(running_plan, ensure_ascii=False, indent=2), encoding="utf-8")

            # 1. 运行中修订计划（拆开第 2 步导致原第 3 步顺延到第 4 步，且换了补充批准评论）
            revised = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "shared",
                "approved_by": f"{ISSUE}#note_99",
                "steps": [
                    {"title": "后端接口"},
                    {"title": "前端页面 A", "blocked_by": [1]},
                    {"title": "前端页面 B", "blocked_by": [1]},
                    {"title": "联调收尾", "blocked_by": [1, 2, 3]},
                ],
            }, sync_issue=False)
            s1, s2, s3, s4 = revised["steps"]
            self.assertEqual(s1["child"], 701)
            self.assertEqual(s1["state"], "done")
            self.assertEqual(s1["status"], "已完成")
            self.assertTrue(s1["merged_to_release"])
            self.assertEqual(s1["commits"], [{"project": "frontend/web-v1", "sha": commit_a}])
            # 原下标 2 是 running 的 #703，绝不能张冠李戴套给新插入的「前端页面 B」
            self.assertEqual(s2["state"], "pending")
            self.assertNotIn("child", s2)
            self.assertEqual(s3["state"], "pending")
            self.assertNotIn("child", s3)
            # 顺延到第 4 位的「联调收尾」精准跟上 #703 与进行中状态
            self.assertEqual(s4["child"], 703)
            self.assertEqual(s4["state"], "running")
            self.assertEqual(s4["status"], "进行中")

            # 2. 旧批次全完成且已有 parent_notified_at：
            #    2a) 同批次原样幂等重跑 -> 保持 done 且保留 parent_notified_at（不重复唤醒父单）
            done_plan = {
                "issue": ISSUE,
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_10",
                "max_concurrency": 2,
                "main_branch": "main",
                "parent_notified_at": "2026-12-10T16:18:01Z",
                "steps": [
                    {
                        "id": 1,
                        "title": "子单甲",
                        "blocked_by": [],
                        "status": "已完成",
                        "state": "done",
                        "child": 801,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/801",
                        "merged_to_main": True,
                        "mr_iid": 3001,
                    },
                    {
                        "id": 2,
                        "title": "子单乙",
                        "blocked_by": [1],
                        "status": "已完成",
                        "state": "done",
                        "child": 802,
                        "child_url": "https://git.example.com/frontend/web-v1/-/issues/802",
                        "merged_to_main": True,
                        "mr_iid": 3002,
                    },
                ],
            }
            pf.write_text(json.dumps(done_plan, ensure_ascii=False, indent=2), encoding="utf-8")
            idempotent = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_10",
                "steps": [
                    {"title": "子单甲"},
                    {"title": "子单乙", "blocked_by": [1]},
                ],
            }, sync_issue=False)
            self.assertEqual(idempotent.get("parent_notified_at"), "2026-12-10T16:18:01Z")
            self.assertEqual([s["child"] for s in idempotent["steps"]], [801, 802])
            self.assertEqual([s["status"] for s in idempotent["steps"]], ["已完成", "已完成"])

            #    2b) 新批次显式携带旧 child（例如手工合并两批步骤时）-> 按 child 续接元数据，且清除 parent_notified_at
            merged_batches = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_20",
                "steps": [
                    {"title": "子单甲（历史归档）", "child": 801},
                    {"title": "新批次第一步", "blocked_by": [1]},
                ],
            }, sync_issue=False)
            self.assertNotIn("parent_notified_at", merged_batches)
            self.assertEqual(merged_batches["steps"][0]["state"], "done")
            self.assertEqual(merged_batches["steps"][0]["status"], "已完成")
            self.assertEqual(merged_batches["steps"][0]["mr_iid"], 3001)
            self.assertTrue(merged_batches["steps"][0]["merged_to_main"])
            self.assertEqual(merged_batches["steps"][1]["state"], "pending")
            self.assertNotIn("child", merged_batches["steps"][1])

    def test_progress_readonly_sync_does_not_clobber_concurrent_progress_json_updates(self) -> None:
        """只读刷新根 issue 描述（不传 steps）时，不在网络请求结束后用旧快照覆写 progress.json。"""
        pf = TR.progress_path(self.repo, TASK)
        pf.parent.mkdir(parents=True, exist_ok=True)
        initial = {
            "issue": ISSUE,
            "release_mode": "independent",
            "approved_by": f"{ISSUE}#note_10",
            "max_concurrency": 2,
            "main_branch": "main",
            "steps": [
                {"id": 1, "title": "步骤一", "state": "pending", "status": "未开始", "blocked_by": []},
                {"id": 2, "title": "步骤二", "state": "pending", "status": "未开始", "blocked_by": [1]},
            ],
        }
        pf.write_text(json.dumps(initial, ensure_ascii=False, indent=2), encoding="utf-8")

        stored_desc = {"value": "原始需求描述"}

        def fake_glab_api(host: str, method: str, path: str, *fields: str) -> dict[str, Any]:
            if method == "GET":
                # 模拟收件箱在 progress() 调 GitLab API 期间并发往 progress.json 写入新子单 #652
                updated = json.loads(pf.read_text(encoding="utf-8"))
                updated["steps"][0]["child"] = 652
                updated["steps"][0]["state"] = "running"
                updated["steps"][0]["status"] = "进行中"
                pf.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
                return {"description": stored_desc["value"]}
            if method == "PUT":
                for f in fields:
                    if f.startswith("description="):
                        stored_desc["value"] = f.split("=", 1)[1]
                return {}
            return {}

        with patch.object(TR._WR, "glab_api", side_effect=fake_glab_api):
            TR.progress(self.repo, TASK)

        after = json.loads(pf.read_text(encoding="utf-8"))
        self.assertEqual(after["steps"][0]["child"], 652)
        self.assertEqual(after["steps"][0]["state"], "running")

    def test_cross_repo_split_plan_validation_render_and_collision_safety(self) -> None:
        """跨仓拆单校验、发包前置条件规范化、跨仓进度渲染与同号子单防覆盖。"""
        state_dir = Path(self.repo) / ".test-hwf-state-xrepo"
        state_dir.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            # 1. shared 模式禁止跨仓步骤
            with self.assertRaises(TR.RecordError) as ctx_sh:
                TR.split_plan(self.repo, TASK, ISSUE, {
                    "release_mode": "shared",
                    "approved_by": f"{ISSUE}#note_1",
                    "steps": [
                        {"title": "上游出包", "project": "group/proj"},
                        {"title": "下游消费", "project": "frontend/web-v1", "blocked_by": [1]},
                    ],
                }, sync_issue=False)
            self.assertIn("independent", str(ctx_sh.exception))

            # 2. child_url 与 project / child 冲突必须拦截
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "independent",
                    "approved_by": f"{ISSUE}#note_1",
                    "steps": [
                        {"title": "步1"},
                        {"title": "步2", "project": "other/repo",
                         "child_url": "https://git.example.com/frontend/web-v1/-/issues/720"},
                    ],
                })
            with self.assertRaises(TR.RecordError):
                TR.validate_split_plan({
                    "release_mode": "independent",
                    "approved_by": f"{ISSUE}#note_1",
                    "steps": [
                        {"title": "步1"},
                        {"title": "步2", "child": 999,
                         "child_url": "https://git.example.com/frontend/web-v1/-/issues/720"},
                    ],
                })

            # 3. 合法跨仓 independent 计划：绑定 work_items 规范为 issues、自动推断 project/child、解析 wait_for_package 与 unlock_on
            rec = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_10",
                "steps": [
                    {
                        "title": "抽离 @look/ui 并发布私包",
                        "child_url": "https://git.example.com/group/proj/-/work_items/16",
                        "unlock_on": "关闭",
                    },
                    {
                        "title": "主站消费 @look/ui",
                        "child_url": "https://git.example.com/frontend/web-v1/-/work_items/720",
                        "blocked_by": [1],
                        "main_branch": "main",
                        "wait_for_package": ["group/proj:@look/ui@0.1.0"],
                    },
                    {
                        "title": "移动端适配",
                        "project": "frontend/mobile-app",
                        "blocked_by": [1],
                        "wait_for_package": "@look/ui",
                    },
                ],
            }, sync_issue=False)
            s1, s2, s3 = rec["steps"]
            self.assertEqual((s1["project"], s1["child"], s1["unlock_on"]), ("group/proj", 16, "closed"))
            self.assertEqual(s1["child_url"], "https://git.example.com/group/proj/-/issues/16")
            self.assertEqual((s2["project"], s2["child"]), ("frontend/web-v1", 720))
            self.assertEqual(s2["child_url"], "https://git.example.com/frontend/web-v1/-/issues/720")
            self.assertEqual(s2["wait_for_package"], [{"name": "@look/ui", "version": "0.1.0", "project": "group/proj"}])
            self.assertEqual(s3["wait_for_package"], [{"name": "@look/ui"}])

            # 4. render_steps 展示跨仓链接、发包前提与目标仓
            lines = TR.render_steps(
                "git.example.com", "release-47", rec["steps"],
                release_mode="independent", main_branch="main", default_project="group/proj",
            )
            self.assertIn("→ #16（子 issue）", lines[0])
            self.assertIn("→ https://git.example.com/frontend/web-v1/-/issues/720（跨仓子 issue）", lines[1])
            self.assertIn("待发包 @look/ui@0.1.0", lines[1])
            self.assertIn("目标仓：frontend/mobile-app", lines[2])

            # 5. 跨仓同号子单（repo-a#10 已完成，repo-b#10 未开始）绝不互相踩踏
            pf = TR.progress_path(self.repo, TASK)
            pf.write_text(json.dumps({
                "issue": ISSUE, "release_mode": "independent", "approved_by": f"{ISSUE}#note_20",
                "steps": [
                    {"title": "仓A任务", "project": "team/repo-a", "child": 10,
                     "child_url": "https://git.example.com/team/repo-a/-/issues/10",
                     "state": "done", "status": "已完成", "merged_to_main": True},
                    {"title": "仓B任务", "project": "team/repo-b", "child": 10,
                     "child_url": "https://git.example.com/team/repo-b/-/issues/10",
                     "state": "pending", "status": "未开始"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            res = TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_20",
                "steps": [
                    {"title": "仓A任务改名", "project": "team/repo-a", "child": 10},
                    {"title": "仓B任务改名", "project": "team/repo-b", "child": 10},
                ],
            }, sync_issue=False)
            self.assertEqual(res["steps"][0]["state"], "done")
            self.assertEqual(res["steps"][1]["state"], "pending")

    def test_card_check_enforces_explicit_release_mode_when_split_present(self) -> None:
        base_card = (
            "## 现状\n- 参考 src/app.ts:12\n\n"
            "## 历史与坑\n- 已查记忆库无同类坑\n\n"
            "## 验收条件\n1. 列表页展示新按钮 ｜ 证据：操作录屏\n\n"
            "## 验收前提\n- 无特殊前提\n\n"
            "## 子单拆解\n- 子1：后端接口\n- 子2：前端页面\n"
        )
        # 含子单拆解但未明确发布方式 -> 拦截
        self.assertTrue(any("发布方式" in p for p in TR.card_check(base_card)))
        # 明确写明「发布方式：一起上线」 -> 通过
        ok_card = base_card + "\n## 发布方式\n一起上线（共用父单 release）\n"
        self.assertEqual(TR.card_check(ok_card), [])

    def test_cross_child_role_independence_check(self) -> None:
        state_dir = Path(self.repo) / ".test-hwf-state-ind"
        state_dir.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            # 父单 484 关联子单 #501、#502
            TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "shared",
                "approved_by": f"{ISSUE}#note_1",
                "steps": [
                    {"title": "子1", "child": 501, "state": "done", "merged_to_release": True},
                    {"title": "子2", "child": 502, "state": "done", "merged_to_release": True},
                ],
            }, sync_issue=False)

            def write_ledger(rows: list[dict[str, Any]]) -> None:
                TR.role_ledger_path().write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8",
                )

            # 1. 子单 501/502 各自 dev != code-review，且均不与父单 #47 的 test 重合 -> 通过
            write_ledger([
                {"issue": "#501", "profile": "dev", "name": "i501-dev", "pane_id": "w1:p1", "session": "s-dev-1"},
                {"issue": "#501", "profile": "code-review", "name": "i501-rev", "pane_id": "w1:p2", "session": "s-rev-1"},
                {"issue": "#502", "profile": "dev", "name": "i502-dev", "pane_id": "w1:p3", "session": "s-dev-2"},
                {"issue": "#502", "profile": "code-review", "name": "i502-rev", "pane_id": "w1:p4", "session": "s-rev-2"},
                {"issue": "#47", "profile": "test", "name": "i47-test", "pane_id": "w1:p5", "session": "s-test"},
            ])
            self.assertEqual(
                TR.independence_problems("整项交付完成", kind="delivery-done", repo=self.repo, task=TASK, issue_url=ISSUE),
                [],
            )

            # 2. 子单 502 内部 dev 与 code-review 复用同一窗格 -> 拦截并点名 #502
            write_ledger([
                {"issue": "#501", "profile": "dev", "name": "i501-dev", "pane_id": "w1:p1", "session": "s-dev-1"},
                {"issue": "#501", "profile": "code-review", "name": "i501-rev", "pane_id": "w1:p2", "session": "s-rev-1"},
                {"issue": "#502", "profile": "dev", "name": "i502-dev", "pane_id": "w1:p3", "session": "s-dev-2"},
                {"issue": "#502", "profile": "code-review", "name": "i502-rev", "pane_id": "w1:p3", "session": "s-rev-2"},
                {"issue": "#47", "profile": "test", "name": "i47-test", "pane_id": "w1:p5", "session": "s-test"},
            ])
            probs = TR.independence_problems("整项交付完成", kind="delivery-done", repo=self.repo, task=TASK, issue_url=ISSUE)
            self.assertTrue(any("#502" in p and "重合" in p for p in probs), probs)

            # 3. 子单 502 缺少独立代码评审记录 -> 拦截并点名 #502（父子拆单大任务不因「极简」豁免子单评审）
            write_ledger([
                {"issue": "#501", "profile": "dev", "name": "i501-dev", "pane_id": "w1:p1", "session": "s-dev-1"},
                {"issue": "#501", "profile": "code-review", "name": "i501-rev", "pane_id": "w1:p2", "session": "s-rev-1"},
                {"issue": "#502", "profile": "dev", "name": "i502-dev", "pane_id": "w1:p3", "session": "s-dev-2"},
                {"issue": "#47", "profile": "test", "name": "i47-test", "pane_id": "w1:p5", "session": "s-test"},
            ])
            probs_missing = TR.independence_problems("整项交付完成（极简短路径）", kind="delivery-done", repo=self.repo, task=TASK, issue_url=ISSUE)
            self.assertTrue(any("#502" in p and "缺少独立代码评审" in p for p in probs_missing), probs_missing)

            # 4. 父单 #47 的 test 与子单 501 dev 共用同一 session -> 拦截
            write_ledger([
                {"issue": "#501", "profile": "dev", "name": "i501-dev", "pane_id": "w1:p1", "session": "s-dev-1"},
                {"issue": "#501", "profile": "code-review", "name": "i501-rev", "pane_id": "w1:p2", "session": "s-rev-1"},
                {"issue": "#502", "profile": "dev", "name": "i502-dev", "pane_id": "w1:p3", "session": "s-dev-2"},
                {"issue": "#502", "profile": "code-review", "name": "i502-rev", "pane_id": "w1:p4", "session": "s-rev-2"},
                {"issue": "#47", "profile": "test", "name": "i47-test", "pane_id": "w1:p5", "session": "s-dev-1"},
            ])
            probs2 = TR.independence_problems("整项交付完成", kind="delivery-done", repo=self.repo, task=TASK, issue_url=ISSUE)
            self.assertTrue(any("真机验收者" in p and "重合" in p for p in probs2), probs2)

    def test_release_check_and_delivery_done_enforce_approved_head_and_dedup(self) -> None:
        import subprocess
        # 复现 #549：先过审 c1，后续又提交 c2 但 r5 评审打回（escalate）未过审，再测同版本防重复交卷
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
            def git(*args: str) -> str:
                r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
                return r.stdout.strip()
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "T")
            git("checkout", "-b", "main")
            (repo / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "init")
            git("push", "-u", "origin", "main")
            git("push", "origin", "main:develop")
            git("push", "origin", "main:release-549")

            git("checkout", "-b", "feat-549", "origin/release-549")
            (repo / "app.ts").write_text("export const x = 2;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "feat: approved c1")
            c1 = git("rev-parse", "HEAD")

            (repo / "app.ts").write_text("export const x = 3;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "fix: unapproved c2")
            c2 = git("rev-parse", "HEAD")
            git("push", "origin", f"{c2}:refs/heads/release-549")
            git("branch", "-f", "release-549", c2)

            task = "frontend-web-v1-549"
            issue = "https://git.example.com/frontend/web-v1/-/issues/549"
            tdir = repo / ".hwf/tmp" / task
            (tdir / "loop-web-v1-r4/run-001").mkdir(parents=True)
            (tdir / "loop-web-v1-r5/run-001").mkdir(parents=True)
            (tdir / "loop-web-v1-r4/run-001/summary.json").write_text(json.dumps({
                "outcome": "approved",
                "reason": "review_approved",
                "final_sha": c1,
                "review_rounds": 1,
                "stage_tag": "web-v1-r4",
                "finished_at": 1000.0,
            }), encoding="utf-8")
            (tdir / "loop-web-v1-r5/run-001/summary.json").write_text(json.dumps({
                "outcome": "escalate",
                "reason": "max_review_rounds_reached",
                "final_sha": c2,
                "review_rounds": 1,
                "stage_tag": "web-v1-r5",
                "finished_at": 2000.0,
            }), encoding="utf-8")

            # 1) release-check 核验未过审的 c2 -> 拦死
            rel_bad = TR.release_check(str(repo), "release-549", "origin/main", [c2], fetch=False)
            self.assertTrue(any("未通过独立代码评审" in p for p in rel_bad["problems"]), rel_bad["problems"])

            # 2) delivery-done 同样被「终版 HEAD 已过审」硬门禁拦死
            body1 = "\n".join([
                "整项交付完成，MR：https://git.example.com/frontend/web-v1/-/merge_requests/2410",
                "",
                "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
                "| --- | --- | --- |",
                "| 1. 优惠券口径 | 通过 | 纯单测：`pnpm test:vitest` 16 条通过 |",
            ])
            state_dir = root / "hwf-state"
            state_dir.mkdir()
            (state_dir / "role-ledger.jsonl").write_text("\n".join([
                json.dumps({"issue": "#549", "profile": "dev", "name": "i549-dev", "pane_id": "p1", "session": "s1"}),
                json.dumps({"issue": "#549", "profile": "code-review", "name": "i549-cr", "pane_id": "p2", "session": "s2"}),
            ]) + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
                TR.state_set(str(repo), task, "当前阶段", "待上线")
                code_bad, msg_bad = TR.note(str(repo), task, issue, "delivery-done", body1, [], jev=None)
                self.assertEqual(code_bad, TR.EXIT_HELD)
                self.assertIn("终版 HEAD 已过审", msg_bad)

                # 3) 补齐 c2 的过审闭环记录 -> release-check 与首次 delivery-done 均放行
                (tdir / "loop-web-v1-r6/run-001").mkdir(parents=True)
                (tdir / "loop-web-v1-r6/run-001/summary.json").write_text(json.dumps({
                    "outcome": "approved",
                    "reason": "review_approved",
                    "final_sha": c2,
                    "review_rounds": 1,
                    "stage_tag": "web-v1-r6",
                    "finished_at": 3000.0,
                }), encoding="utf-8")
                rel_ok = TR.release_check(str(repo), "release-549", "origin/main", [c2], fetch=False)
                self.assertEqual(rel_ok["problems"], [])

                code_ok, link1 = TR.note(str(repo), task, issue, "delivery-done", body1, [], jev=None)
                self.assertEqual(code_ok, TR.EXIT_OK, link1)

                # 4) 同一版本微调正文措辞再次发 delivery-done -> 被防重复交卷拦截
                body2 = body1 + "\n\n补充说明：再次确认待合主线。"
                code_dup, msg_dup = TR.note(str(repo), task, issue, "delivery-done", body2, [], jev=None)
                self.assertEqual(code_dup, TR.EXIT_HELD)
                self.assertIn("同一交付版本", msg_dup)

                # 5) 合入新过审提交 c3 更新 release-549 -> 允许发送新的 delivery-done
                (repo / "app.ts").write_text("export const x = 4;\n", encoding="utf-8")
                git("add", "app.ts")
                git("commit", "-m", "fix: approved c3")
                c3 = git("rev-parse", "HEAD")
                git("branch", "-f", "release-549", c3)
                (tdir / "loop-web-v1-r7/run-001").mkdir(parents=True)
                (tdir / "loop-web-v1-r7/run-001/summary.json").write_text(json.dumps({
                    "outcome": "approved",
                    "reason": "review_approved",
                    "final_sha": c3,
                    "review_rounds": 1,
                    "stage_tag": "web-v1-r7",
                    "finished_at": 4000.0,
                }), encoding="utf-8")
                code_ok2, _ = TR.note(str(repo), task, issue, "delivery-done", body2, [], jev=None)
                self.assertEqual(code_ok2, TR.EXIT_OK)

    def test_manual_review_accepted_in_both_release_check_and_delivery_done_with_ledger_guard(self) -> None:
        """M1 双向认可手工评审：切回单步独立评审时 release-check 与 delivery-done 同步认可带 SHA 的可信手工稿，拦截无独立评审流水的伪造稿。"""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

            (repo / "app.ts").write_text("export const v = 1;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "init")
            git("push", "-u", "origin", "main")
            git("branch", "release-702", "origin/main")

            git("checkout", "-b", "feat-702", "release-702")
            (repo / "app.ts").write_text("export const v = 2;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "feat: loop failed commit")
            c1 = git("rev-parse", "HEAD")

            (repo / "app.ts").write_text("export const v = 3;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "fix: manual reviewed commit")
            c2 = git("rev-parse", "HEAD")
            git("branch", "-f", "release-702", c2)
            git("push", "origin", f"{c2}:refs/heads/release-702")

            task = "frontend-web-v1-702"
            issue = "https://git.example.com/frontend/web-v1/-/issues/702"
            tdir = repo / ".hwf/tmp" / task
            (tdir / "loop-dev/run-001").mkdir(parents=True)
            (tdir / "loop-dev/run-001/summary.json").write_text(json.dumps({
                "outcome": "escalate",
                "reason": "max_review_rounds_reached",
                "final_sha": c1,
                "review_rounds": 2,
                "stage_tag": "dev",
                "finished_at": 1000.0,
            }), encoding="utf-8")

            # 调度者改走单步独立评审，将过审稿落盘到 reviews/code-review-r3.md（含 c2 SHA）
            rev_dir = tdir / "reviews"
            rev_dir.mkdir(parents=True)
            (rev_dir / "code-review-r3.md").write_text(
                f"评审版本 release-702...{c2[:12]} 已修齐全部问题。\n\n常规评审通过\n",
                encoding="utf-8",
            )

            body = "\n".join([
                "整项交付完成，MR：https://git.example.com/frontend/web-v1/-/merge_requests/2501",
                "",
                "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
                "| --- | --- | --- |",
                "| 1. 逻辑修复 | 通过 | 纯单测：`pnpm test:vitest` 通过 |",
            ])
            state_dir = root / "hwf-state"
            state_dir.mkdir()
            ledger = state_dir / "role-ledger.jsonl"

            # 1) role-ledger 仅有 dev 没有独立评审角色 -> 两处硬拦截（防调度者自写假评审稿）
            ledger.write_text(
                json.dumps({"issue": "#702", "profile": "dev", "name": "i702-dev", "pane_id": "p1", "session": "s1"}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
                TR.state_set(str(repo), task, "当前阶段", "待上线")
                rel_untrusted = TR.release_check(str(repo), "release-702", "origin/main", [c2], fetch=False)
                self.assertTrue(any("缺少独立评审角色记录" in p for p in rel_untrusted["problems"]), rel_untrusted["problems"])
                code_untrusted, msg_untrusted = TR.note(str(repo), task, issue, "delivery-done", body, [], jev=None)
                self.assertEqual(code_untrusted, TR.EXIT_HELD)
                self.assertIn("缺少独立代码评审记录", msg_untrusted)

                # 2) 补齐独立 code-review 流水记录 -> release-check 与 delivery-done 两处同步放行
                ledger.write_text(
                    json.dumps({"issue": "#702", "profile": "dev", "name": "i702-dev", "pane_id": "p1", "session": "s1"}) + "\n"
                    + json.dumps({"issue": "#702", "profile": "code-review", "name": "i702-cr", "pane_id": "p2", "session": "s2"}) + "\n",
                    encoding="utf-8",
                )
                rel_ok = TR.release_check(str(repo), "release-702", "origin/main", [c2], fetch=False)
                self.assertEqual(rel_ok["problems"], [])
                code_ok, msg_ok = TR.note(str(repo), task, issue, "delivery-done", body, [], jev=None)
                self.assertEqual(code_ok, TR.EXIT_OK, msg_ok)

    def test_manual_review_accepts_loop_suffixed_ledger_and_top_level_review_file_with_isolation(self) -> None:
        """回归 #94：闭环带后缀任务名台账 + 顶层 review-r3.md 应直接通过 release-check，同时严守跨仓/跨单/重合隔离。"""
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            origin = root / "origin.git"
            repo = root / "demo-monorepo"
            other_repo = root / "other-repo"
            other_repo.mkdir()
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)

            def git(*args: str) -> str:
                r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
                return r.stdout.strip()

            git("config", "user.email", "t@example.com")
            git("config", "user.name", "Test")
            (repo / "app.ts").write_text("export const v = 1;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "init")
            git("branch", "-M", "main")
            git("push", "-u", "origin", "main")
            git("checkout", "-b", "release-94", "origin/main")
            (repo / "app.ts").write_text("export const v = 2;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "feat: r1")
            c1 = git("rev-parse", "HEAD")
            (repo / "app.ts").write_text("export const v = 3;\n", encoding="utf-8")
            git("add", "app.ts")
            git("commit", "-m", "fix: r3 manual reviewed")
            c2 = git("rev-parse", "HEAD")
            git("push", "origin", f"{c2}:refs/heads/release-94")

            task = "frontend-demo-monorepo-94"
            issue = "https://git.example.com/frontend/demo-monorepo/-/issues/94"
            tdir = repo / ".hwf/tmp" / task
            (tdir / "loop-demo-monorepo-dev-fe/run-001").mkdir(parents=True)
            (tdir / "loop-demo-monorepo-dev-fe/run-001/summary.json").write_text(
                json.dumps({"outcome": "escalate", "final_sha": c1}), encoding="utf-8",
            )
            # 调度者把单步终审稿直接写在任务根目录 review-r3.md（未手动搬进 reviews/），且存在派活提示 dispatch-review-r3.md
            (tdir / "dispatch-review-r3.md").write_text(f"请核验 {c2}，通过则写 常规评审通过。\n", encoding="utf-8")
            (tdir / "review-r3.md").write_text(f"评审版本 release-94...{c2}。\n\n常规评审通过\n", encoding="utf-8")

            body = "\n".join([
                "整项交付完成，MR：https://git.example.com/frontend/demo-monorepo/-/merge_requests/579",
                "",
                "| 验收项 | 结果 | 录屏与时间段（或免录说明） |",
                "| --- | --- | --- |",
                "| 1. 空安全 | 通过 | 纯单测：`pnpm test` 通过 |",
            ])
            state_dir = root / "hwf-state"
            state_dir.mkdir()
            ledger = state_dir / "role-ledger.jsonl"

            def write_ledger(rows: list[dict]) -> None:
                ledger.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
                TR.state_set(str(repo), task, "当前阶段", "待上线")

                # 1) 真实 #94 场景：dev/code-review 带 dev-review-loop 后缀任务名，arch/test 用精确任务名
                write_ledger([
                    {"ts": 1000, "issue": "#94", "issue_url": issue, "project": "frontend/demo-monorepo", "repo": str(repo),
                     "profile": "dev-fe", "name": "i94-dev-fe", "pane_id": "p-dev", "session": "s-dev",
                     "task": f"{task}-demo-monorepo-dev-fe开发"},
                    {"ts": 1100, "issue": "#94", "issue_url": issue, "project": "frontend/demo-monorepo", "repo": str(repo),
                     "profile": "arch", "name": "i94-arch", "pane_id": "p-arch", "session": "s-arch", "task": task},
                    {"ts": 1200, "issue": "#94", "issue_url": issue, "project": "frontend/demo-monorepo", "repo": str(repo),
                     "profile": "code-review", "name": "i94-code-review", "pane_id": "p-cr", "session": "s-cr",
                     "task": f"{task}-demo-monorepo-dev-fe评审"},
                    {"ts": 1300, "issue": "#94", "issue_url": issue, "project": "frontend/demo-monorepo", "repo": str(repo),
                     "profile": "test", "name": "i94-test", "pane_id": "p-test", "session": "s-test", "task": task},
                ])
                rel_ok = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertEqual(rel_ok["problems"], [])
                code_ok, msg_ok = TR.note(str(repo), task, issue, "delivery-done", body, [], jev=None)
                self.assertEqual(code_ok, TR.EXIT_OK, msg_ok)

                # 2) 同仓同 issue 下调度者传入自定义短标签（如 #94冲突复核）同样命中
                write_ledger([
                    {"ts": 1000, "issue": "#94", "repo": str(repo), "profile": "dev-fe", "name": "i94-dev-fe",
                     "pane_id": "p-dev", "session": "s-dev", "task": task},
                    {"ts": 1200, "issue": "#94", "repo": str(repo), "profile": "code-review", "name": "i94-cr",
                     "pane_id": "p-cr", "session": "s-cr", "task": "#94冲突复核"},
                ])
                rel_custom = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertEqual(rel_custom["problems"], [])

                # 3) 安全回归：评审者与闭环带后缀 dev 共用同一 pane_id 必须拦截（不可漏读 dev）
                write_ledger([
                    {"ts": 1000, "issue": "#94", "repo": str(repo), "profile": "dev-fe", "name": "i94-dev-fe",
                     "pane_id": "p-same", "session": "s-dev", "task": f"{task}-demo-monorepo-dev-fe开发"},
                    {"ts": 1200, "issue": "#94", "repo": str(repo), "profile": "code-review", "name": "i94-cr",
                     "pane_id": "p-same", "session": "s-cr", "task": task},
                ])
                rel_overlap = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertTrue(any("缺少独立评审角色记录" in p for p in rel_overlap["problems"]), rel_overlap["problems"])

                # 4) 安全回归 INV-GATE-02：其他仓库 #94 的 code-review 绝不能跨仓放行本仓 #94
                write_ledger([
                    {"ts": 1000, "issue": "#94", "repo": str(repo), "profile": "dev-fe", "name": "i94-dev-fe",
                     "pane_id": "p-dev", "session": "s-dev", "task": task},
                    {"ts": 1200, "issue": "#94", "repo": str(other_repo), "profile": "code-review", "name": "i94-cr",
                     "pane_id": "p-cr", "session": "s-cr", "task": "other-repo-94-dev评审"},
                ])
                rel_xrepo = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertTrue(any("缺少独立评审角色记录" in p for p in rel_xrepo["problems"]), rel_xrepo["problems"])

                # 5) 安全回归：同仓不同 issue（#93 误填了 #94 的 task）绝不能被 #94 借用
                write_ledger([
                    {"ts": 1000, "issue": "#94", "repo": str(repo), "profile": "dev-fe", "name": "i94-dev-fe",
                     "pane_id": "p-dev", "session": "s-dev", "task": task},
                    {"ts": 1200, "issue": "#93", "repo": str(repo), "profile": "code-review", "name": "i93-cr",
                     "pane_id": "p-cr", "session": "s-cr", "task": task},
                ])
                rel_xiid = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertTrue(any("缺少独立评审角色记录" in p for p in rel_xiid["problems"]), rel_xiid["problems"])

                # 6) 仅有派活提示 dispatch-review-r3.md 而无评审结果稿 -> 必须拦截
                (tdir / "review-r3.md").unlink()
                write_ledger([
                    {"ts": 1000, "issue": "#94", "repo": str(repo), "profile": "dev-fe", "name": "i94-dev-fe",
                     "pane_id": "p-dev", "session": "s-dev", "task": task},
                    {"ts": 1200, "issue": "#94", "repo": str(repo), "profile": "code-review", "name": "i94-cr",
                     "pane_id": "p-cr", "session": "s-cr", "task": task},
                ])
                rel_prompt_only = TR.release_check(str(repo), "release-94", "origin/main", [c2], task=task, fetch=False)
                self.assertTrue(any("未通过独立代码评审" in p for p in rel_prompt_only["problems"]), rel_prompt_only["problems"])

    def test_tiny_mode_exemption_supports_natural_phrases_without_negative_false_positive(self) -> None:
        """M3 精准免审匹配：肯定表述放行，否定句（如不允许免评审/子单不因极简免审）与已升级回常规的声明绝不误豁免。"""
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付路径：极简短路径（用户确认）"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付路径：极简短路径（摸底判简单局部，免确认自动推进）"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付路径：不需要用户再确认验收条件，直接走极简模式"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付路径：无需确认验收清单直接进极简短路径"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付路径：不用发验收卡直接走极简模式"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 交付模式：简单单免审（已确认）"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 验收卡口径：免代码评审，保留独立真机验收"))
        self.assertTrue(TR._is_debug_or_tiny_exempt("- 当前模式：debug 模式", allow_tiny=False))

        # 否定句绝不误放行
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 拆单约束：子单绝不因「极简」免审"))
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 本项目不允许免评审，所有改动必须经独立 code-review"))
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 风险高，非极简短路径，严禁免代码评审"))
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 不要直接走极简模式"))
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 禁止走极简短路径"))
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 无需确认验收卡，但不走极简模式"))
        # 中途从极简升级回常规后，旧的极简记录不再豁免
        self.assertFalse(
            TR._is_debug_or_tiny_exempt(
                "- 初始路径：极简短路径\n- 变更记录：dev 动手后发现触及公共状态，已升级为常规交付，补做独立评审\n"
            )
        )
        # 拆单父单（allow_tiny=False）禁止因极简/免评审豁免
        self.assertFalse(TR._is_debug_or_tiny_exempt("- 交付路径：极简短路径（简单单免审）", allow_tiny=False))


class StageLabelSyncTests(Case):
    def test_note_todo_and_delivery_done_auto_sync_labels(self) -> None:
        self.glab.issue_labels = []
        # 1) 对话模式下发 todo：只贴「状态:等你处理」，不提前补「需求」
        code, _ = self.note("todo", "请确认验收清单后回复同意开工", "none")
        self.assertEqual(code, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["状态:等你处理"])

        # 2) 进入交付模式后再发 todo：自动补「需求」并保持单「状态:等你处理」
        state_file = TR.state_path(self.repo, TASK)
        state_file.write_text(
            state_file.read_text(encoding="utf-8") + "\n## 交付模式登记\n- 发起 issue：" + ISSUE + "\n",
            encoding="utf-8",
        )
        self.glab.issue_labels = ["状态:开发中"]
        code, _ = self.note("todo", "第 2 条阻塞请拍板", "none")
        self.assertEqual(code, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"])

        # 3) 发 delivery-done：自动切「状态:待上线」，清旧状态与「备忘」，补「需求」
        self.glab.issue_labels = ["备忘", "状态:测试中"]
        body = (
            "整项交付完成，MR：https://git.example.com/group/proj/-/merge_requests/9\n\n"
            "| 验收项 | 结果 | 录屏与时间段（或免录说明） |\n"
            "| --- | --- | --- |\n"
            "| 1. 核心功能 | 通过 | 纯单测：`pytest` 通过 |\n"
        )
        with patch.object(TR, "independence_problems", return_value=[]), \
             patch.object(TR, "delivery_review_approval_problems", return_value=[]):
            code, _ = self.note("delivery-done", body)
        self.assertEqual(code, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:待上线"])

    def test_state_set_delivery_stage_syncs_and_skips_chat_or_closed(self) -> None:
        TR.index_add(self.repo, TASK, f"{ISSUE} 测试同步", "in-progress", False, None)
        self.glab.issue_labels = []

        # 对话模式改阶段：绝不误打交付标签
        TR.state_set(self.repo, TASK, "当前阶段", "对话模式-arch 只读分析中")
        self.assertEqual(self.glab.issue_labels, [])

        # 切入交付并清掉历史错打的「状态:进行中」
        self.glab.issue_labels = ["子任务", "状态:进行中"]
        TR.state_set(self.repo, TASK, "当前阶段", "交付模式-集成分支解冲突准备部署 develop 冒烟")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:开发中"])

        # 进入测试阶段
        TR.state_set(self.repo, TASK, "当前阶段", "已合入 develop，正在等待部署流水线")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:测试中"])

        # 设待用户事项自动切等你处理；清空待用户事项后自动恢复为当前阶段
        TR.state_set(self.repo, TASK, "待用户事项", "请确认测试账号")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:等你处理"])
        TR.state_set(self.repo, TASK, "待用户事项", "无")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:测试中"])

        # 已关闭 issue 绝不重打状态标签
        self.glab.issue_state = "closed"
        self.glab.issue_labels = ["子任务"]
        TR.state_set(self.repo, TASK, "当前阶段", "开发中")
        self.assertEqual(self.glab.issue_labels, ["子任务"])

    def test_label_sync_failure_never_blocks_note_or_state_set(self) -> None:
        TR.index_add(self.repo, TASK, f"{ISSUE} 容错", "in-progress", False, None)
        self.glab.issue_labels = []
        self.glab.label_update_error = TR._WR.WrapupError("403 Forbidden")
        code, link = self.note("todo", "请确认方案", "none")
        self.assertEqual(code, TR.EXIT_OK)
        self.assertIn("#note_", link)
        TR.state_set(self.repo, TASK, "当前阶段", "交付模式-开发中")
        self.assertIn("交付模式-开发中", self.state())

    def test_state_set_parenthesized_no_user_todo_syncs_delivery_stage_not_waiting(self) -> None:
        TR.index_add(self.repo, TASK, f"{ISSUE} 括号无待办", "in-progress", False, None)
        self.glab.issue_labels = ["需求", "状态:待开始"]
        TR.state_set(self.repo, TASK, "当前阶段", "开发中(i47-dev-fe)")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

        # 带括号说明的「无（交付进行中）」等空语义写法，不得误切为「状态:等你处理」
        for empty_val in ("无（交付进行中）", "无 (已恢复)", "暂无（推进中）；", "没有", "N/A", "—"):
            TR.state_set(self.repo, TASK, "待用户事项", empty_val)
            self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"], msg=f"failed for {empty_val!r}")

        # CLI state-set 写入「无（交付进行中）」即使有未答用户留言，也不应触发「不能切入等待态」拦截
        self.glab.issue_notes = [
            {"id": 9001, "body": "请顺便看下日志", "system": False, "author": {"username": "alice"}},
        ]
        out = io.StringIO()
        with redirect_stdout(out):
            rc = TR.main([
                "state-set", "--repo", self.repo, "--task", TASK,
                "--field", "待用户事项", "--value", "无（交付进行中）",
            ])
        self.assertEqual(rc, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

        # CLI 写入含实质待办的「无，但...」时，有未答用户留言则应正确拦下
        with redirect_stdout(out):
            rc_held = TR.main([
                "state-set", "--repo", self.repo, "--task", TASK,
                "--field", "待用户事项", "--value", "无，但请确认开关",
            ])
        self.assertEqual(rc_held, TR.EXIT_HELD)

        # 含实质待办的「无，但...」「无权限...」仍必须切为「状态:等你处理」
        for real_todo in ("无，但请确认开关", "无权限访问库，请授权"):
            TR.state_set(self.repo, TASK, "待用户事项", real_todo)
            self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"], msg=f"failed for {real_todo!r}")

    def test_ready_to_ship_stage_keeps_ready_label_when_user_todo_describes_merge_review(self) -> None:
        TR.index_add(self.repo, TASK, f"{ISSUE} 交卷待上线", "in-progress", False, None)
        self.glab.issue_labels = ["子任务", "状态:待上线"]
        TR.state_set(self.repo, TASK, "当前阶段", "待上线（已部署 develop，MR !286 待用户验收合并）")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:待上线"])

        # 交卷后写入「待用户事项」提醒验收/合 MR，标签必须保持「状态:待上线」，不得反手覆盖成「状态:等你处理」
        TR.state_set(self.repo, TASK, "待用户事项", "请审阅录屏并决定是否合并 main MR !286 及关单")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:待上线"])

        # 若阶段退回开发中/阻塞且仍有待用户事项，照常切回「状态:等你处理」
        TR.state_set(self.repo, TASK, "当前阶段", "开发中（MR 流水线失败回改）")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:等你处理"])

    def test_state_set_resumed_stage_no_waiting_flicker_and_clear_todo_exits_waiting(self) -> None:
        """回归 #21：收件箱已把标签恢复到「开发中」后，先改「当前阶段」不拿旧待办覆写回「等你处理」；清空待办必退出「等你处理」。"""
        TR.index_add(self.repo, TASK, f"{ISSUE} 恢复执行防翻回", "in-progress", False, None)
        self.glab.issue_labels = ["子任务", "状态:等你处理"]
        TR.state_set(self.repo, TASK, "当前阶段", "交付中：阶段 1 完成，等用户确认 Runner")
        TR.state_set(self.repo, TASK, "待用户事项", "请确认 Runner 与 Node 版本")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:等你处理"])

        # 模拟用户回复后收件箱已将 GitLab 标签切回「状态:开发中」，但 STATE.md 的旧「待用户事项」尚未清空
        self.glab.issue_labels = ["子任务", "状态:开发中"]
        TR.state_set(
            self.repo, TASK, "当前阶段",
            "交付中：@pengjh 已拍板放宽 node 版本至 >=24.14.0 <25 并完成 Runner 绑定，正派 dev-fe 修改并准备重跑 stage",
        )
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:开发中"])

        # 即便 GitLab 仍滞留「状态:等你处理」且阶段文案未命中具体关键词，子单清空「待用户事项」也必须切回「状态:开发中」
        sp = TR.state_path(self.repo, TASK)
        sp.write_text(sp.read_text(encoding="utf-8") + "\n## 任务上下文\n- 发布模式：`shared`\n", encoding="utf-8")
        self.glab.issue_labels = ["子任务", "状态:等你处理"]
        TR.state_set(self.repo, TASK, "当前阶段", "阶段 2 核验处理")
        TR.state_set(self.repo, TASK, "待用户事项", "无（stage 第二轮演练推进中）")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:开发中"])

    def test_step_done_marks_shared_subtask_ready_to_ship_without_touching_root_issue(self) -> None:
        """shared 子单发 step-done 自动切「状态:待上线」（保「子任务」）；普通根单多步骤 step-done 保持原标签。"""
        state_dir = Path(self.repo) / ".test-hwf-state-step-done"
        parent_url = "https://git.example.com/group/proj/-/issues/15"
        child_url = ISSUE  # https://git.example.com/group/proj/-/issues/47
        parent_pf = TR.progress_path(self.repo, "group-proj-15")
        parent_pf.parent.mkdir(parents=True, exist_ok=True)
        parent_pf.write_text(json.dumps({
            "issue": parent_url,
            "release_mode": "shared",
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"id": 1, "title": "子1", "child": 47, "child_url": child_url, "state": "running"},
                {"id": 2, "title": "子2", "child": 48, "state": "pending"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "split-plans.json").write_text(json.dumps({
            parent_url: {"release_mode": "shared", "progress_file": str(parent_pf)},
        }, ensure_ascii=False), encoding="utf-8")

        valid_table = (
            "| 验收标准 | 结果 | 过程录屏与时间段 / 验证证据 |\n"
            "| --- | --- | --- |\n"
            "| 1. 核心单测与门禁通过 | 通过 | 免录屏（shared 子单由父单统一录屏）。单测全绿。 |"
        )
        TR.index_add(self.repo, TASK, f"{child_url} shared 子1", "in-progress", False, None)
        TR.state_set(self.repo, TASK, "当前阶段", "开发中")
        self.glab.issue_labels = ["子任务", "状态:开发中"]
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            code, _ = self.note("step-done", f"步骤完成\n\n{valid_table}")
        self.assertEqual(code, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:待上线"])

        # 非 shared 子单（无 split-plans 命中）的普通多步骤 step-done 不切「状态:待上线」
        self.glab.issue_labels = ["需求", "状态:开发中"]
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(Path(self.repo) / ".empty-state-dir")}):
            code2, _ = self.note("step-done", f"普通步骤 2 完成\n\n{valid_table}")
        self.assertEqual(code2, TR.EXIT_OK)
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

    def test_progress_syncs_live_split_summary_into_parent_now_line(self) -> None:
        """拆单父单未齐活时，progress 描述顶部「现在」动态反映子单进度；全部完成后回归父单自身 STATE 阶段。"""
        TR.index_add(self.repo, TASK, f"{ISSUE} 父单", "in-progress", False, None)
        TR.state_set(self.repo, TASK, "当前阶段", "交付中：已创建 release-47 并登记 shared 拆单，等待子1 #19 推进")
        TR.state_set(self.repo, TASK, "待用户事项", "无（后续阶段再配合验证）")
        pf = TR.progress_path(self.repo, TASK)
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({
            "issue": ISSUE,
            "release_mode": "shared",
            "approved_by": f"{ISSUE}#note_1",
            "steps": [
                {"id": 1, "title": "子1", "child": 19, "state": "done", "merged_to_release": True},
                {"id": 2, "title": "子2", "child": 20, "state": "done", "merged_to_release": True},
                {"id": 3, "title": "子3", "child": 21, "state": "running", "status": "进行中"},
            ],
        }, ensure_ascii=False), encoding="utf-8")

        TR.progress(self.repo, TASK, ISSUE)
        self.assertIn("- **现在**：交付中：等待子单（2/3 已完成，进行中：#21）", self.glab.issue_description)

        # 全部子单完成后，顶部「现在」回归父单自身 STATE「当前阶段」
        pf.write_text(json.dumps({
            "issue": ISSUE,
            "release_mode": "shared",
            "approved_by": f"{ISSUE}#note_1",
            "steps": [
                {"id": 1, "title": "子1", "child": 19, "state": "done", "merged_to_release": True},
                {"id": 2, "title": "子2", "child": 20, "state": "done", "merged_to_release": True},
                {"id": 3, "title": "子3", "child": 21, "state": "done", "merged_to_release": True},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        TR.state_set(self.repo, TASK, "当前阶段", "测试中：父单统一合 develop 真机录屏")
        TR.progress(self.repo, TASK, ISSUE)
        self.assertIn("- **现在**：测试中：父单统一合 develop 真机录屏", self.glab.issue_description)

    def test_quiet_parent_answer_allowed_once_after_newer_subtask_delivery(self) -> None:
        """回归 #733：免打扰父单发出「已转交子单」后，子单出现更新的 delivery-done 时放行一次汇总 answer，之后再度锁住防刷屏。"""
        TR.index_add(self.repo, TASK, f"{ISSUE} 父单", "in-progress", False, None)
        pf = TR.progress_path(self.repo, TASK)
        pf.parent.mkdir(parents=True, exist_ok=True)
        child_url = "https://git.example.com/group/proj/-/issues/734"
        pf.write_text(json.dumps({
            "issue": ISSUE,
            "release_mode": "independent",
            "approved_by": f"{ISSUE}#note_1",
            "steps": [{"id": 1, "title": "子1", "child": 734, "child_url": child_url, "state": "running"}],
        }, ensure_ascii=False), encoding="utf-8")

        # 模拟用户留言 #10，父单已于 09:33 回复 #11（之后无新用户留言）
        self.glab.issue_notes = [
            {"id": 11, "created_at": "2026-12-18T09:33:00Z", "author": {"username": "pjhagent"}, "body": "已转子单\n<!-- hwf-kind:answer -->"},
            {"id": 10, "created_at": "2026-12-18T09:31:00Z", "author": {"username": "pengjh"}, "body": "改开关"},
        ]
        # 1. 子单尚未新交卷 -> 仍被免打扰水位锁拦截
        code_held, msg_held = self.note("answer", "中间播报")
        self.assertEqual(code_held, TR.EXIT_HELD, msg_held)

        # 2. 子单在 10:08 落盘新的 delivery-done -> 父单允许发一次汇总 answer
        child_notes = Path(self.repo) / ".hwf/tmp/group-proj-734/notes.jsonl"
        child_notes.parent.mkdir(parents=True, exist_ok=True)
        child_notes.write_text(json.dumps({
            "at": "2026-12-18T10:08:44Z", "issue": child_url, "kind": "delivery-done", "link": f"{child_url}#note_41457",
        }) + "\n", encoding="utf-8")
        code_ok, msg_ok = self.note("answer", "两个子单均已完成交付，请在父单统一验收")
        self.assertEqual(code_ok, TR.EXIT_OK, msg_ok)

        # 3. 父单汇总发出后，未出现更新子单交卷或新用户留言 -> 再次发 answer 重新被拦截
        code_dup, msg_dup = self.note("answer", "再提醒一遍")
        self.assertEqual(code_dup, TR.EXIT_HELD, msg_dup)

    def test_find_url_matches_own_task_and_never_mutates_parent_issue_labels(self) -> None:
        """回归 #759 -> #758：子单 STATE.md 顶栏先引用父单批准链接时，state-set 只能同步本子单，绝不串改父单标签。"""
        child_task = "group-proj-759"
        parent_url = "https://git.example.com/group/proj/-/issues/758"
        child_url = "https://git.example.com/group/proj/-/issues/759"
        sp = TR.state_path(self.repo, child_task)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(
            f"# 任务状态：{child_task}\n\n"
            f"{TR.TOP_OPEN}\n"
            "- 通知模式：免打扰\n"
            "- 当前阶段：摸底中\n"
            "- 下一动作：开工\n"
            "- 待用户事项：无\n"
            f"- 最近用户通知：无（子单批准沿用父单 {parent_url}#note_41690）\n"
            f"{TR.TOP_CLOSE}\n\n"
            "## 基本信息\n"
            f"- Issue：{child_url}（父单 {parent_url} 子 1）\n"
            "- 发布模式：`independent`\n",
            encoding="utf-8",
        )
        self.glab.issue_labels = ["子任务", "状态:待开始"]
        TR.state_set(self.repo, child_task, "当前阶段", "开发中(i759-dev)")
        self.assertEqual(self.glab.issue_labels, ["子任务", "状态:开发中"])
        self.assertTrue(self.glab.put_paths)
        self.assertTrue(all(p.endswith("/issues/759") for p in self.glab.put_paths), self.glab.put_paths)

        # 若子单 STATE.md 仅提及父单链接而缺失本子单链接，绝不降级命中父单
        only_parent_task = "group-proj-760"
        sp2 = TR.state_path(self.repo, only_parent_task)
        sp2.parent.mkdir(parents=True, exist_ok=True)
        sp2.write_text(
            f"# {only_parent_task}\n\n{TR.TOP_OPEN}\n- 当前阶段：开发中\n- 待用户事项：无\n"
            f"- 最近用户通知：沿用父单 {parent_url}#note_41690\n{TR.TOP_CLOSE}\n",
            encoding="utf-8",
        )
        self.assertIsNone(TR._find_url(self.repo, only_parent_task, sp2.read_text(encoding="utf-8")))

    def test_split_plan_clears_stale_user_todo_and_promotes_parent_to_developing(self) -> None:
        """回归 #758：新批准拆单登记后自动清空审批前残留的「待用户事项」，刷新顶栏并把父单切入「状态:开发中」。"""
        state_dir = Path(self.repo) / ".test-hwf-state-split-sync"
        TR.index_add(self.repo, TASK, f"{ISSUE} 父单拆单", "in-progress", False, None)
        self.glab.issue_labels = ["需求", "状态:等你处理"]
        TR.state_set(self.repo, TASK, "当前阶段", "方案中：已发验收卡待确认")
        TR.state_set(self.repo, TASK, "待用户事项", "请确认 8 条验收条件与拆单计划")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"])

        # 用户回复同意后收件箱先把标签切回「状态:待开始」，父单随后登记 split-plan
        self.glab.issue_labels = ["需求", "状态:待开始"]
        with patch.dict(os.environ, {"HWF_STATE_DIR": str(state_dir)}):
            TR.split_plan(self.repo, TASK, ISSUE, {
                "release_mode": "independent",
                "approved_by": f"{ISSUE}#note_41690",
                "steps": [
                    {"title": "一期 A：CI 上传顺序"},
                    {"title": "一期 B1：服务端字段兼容"},
                ],
            }, sync_issue=True)

        top = TR.read_top(self.state())
        self.assertEqual(top["待用户事项"], "无")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])
        self.assertIn("- **现在**：交付中：等待子单（0/2 已完成，待拉起 2 个）", self.glab.issue_description)
        self.assertIn("- **等你处理**：无", self.glab.issue_description)

        # 拆单推进期若真遇阻塞，仍可正常切回「状态:等你处理」
        TR.state_set(self.repo, TASK, "待用户事项", "子单 #759 启动失败熔断，请检查终端后回复继续")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"])

    def test_state_set_from_todo_stage_no_waiting_flicker_and_rejects_internal_wait_todo(self) -> None:
        """回归 #758：恢复到「状态:待开始」后先改当前阶段不翻回等你处理；拦截把等收件箱/子单推进误写入待用户事项。"""
        TR.index_add(self.repo, TASK, f"{ISSUE} 父单状态护栏", "in-progress", False, None)
        self.glab.issue_labels = ["需求", "状态:等你处理"]
        TR.state_set(self.repo, TASK, "当前阶段", "方案中：待确认拆单")
        TR.state_set(self.repo, TASK, "待用户事项", "请确认拆单方案")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"])

        # 1. 收件箱恢复为「状态:待开始」后，调度者先改当前阶段为「开发中」，绝不拿旧待办反手打回「状态:等你处理」
        self.glab.issue_labels = ["需求", "状态:待开始"]
        TR.state_set(self.repo, TASK, "当前阶段", "开发中（已登记分开上线拆单，由收件箱编排首批子单 A/B1）")
        self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

        # 2. CLI 拒绝把「等待收件箱/子单自动推进（含非阻塞括号备注）」写入「待用户事项」
        for bad_todo in (
            "等待收件箱自动拉起并推进子单（另：运维/后端确认项有结论可随时在 #758 补充）",
            "等待首批子单（#759、backend/admin#1）推进",
            "等子单全部交卷后统一汇总",
            "子单推进中",
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = TR.main([
                    "state-set", "--repo", self.repo, "--task", TASK,
                    "--field", "待用户事项", "--value", bad_todo,
                ])
            self.assertEqual(rc, TR.EXIT_HELD, msg=f"should hold {bad_todo!r}, got {out.getvalue()}")
            self.assertIn("待用户事项", out.getvalue())
            self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

        # 3. 明确无待办语义（含「无需处理」「暂无需用户操作」「无（可随时补充）」）正常放行并维持「状态:开发中」
        for ok_empty in (
            "无（运维/后端确认项有结论可随时在 #758 补充）",
            "无需处理",
            "暂无需用户操作（等子单推进）",
            "暂无待用户事项",
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = TR.main([
                    "state-set", "--repo", self.repo, "--task", TASK,
                    "--field", "待用户事项", "--value", ok_empty,
                ])
            self.assertEqual(rc, TR.EXIT_OK, msg=f"should allow {ok_empty!r}, got {out.getvalue()}")
            self.assertEqual(self.glab.issue_labels, ["需求", "状态:开发中"])

        # 4. 真实阻塞或故障升级待办照常放行并切为「状态:等你处理」
        for real_todo in (
            "子单 #759 启动失败熔断，请检查终端后回复继续",
            "请确认运维缓存策略后回复",
        ):
            self.glab.issue_labels = ["需求", "状态:开发中"]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = TR.main([
                    "state-set", "--repo", self.repo, "--task", TASK,
                    "--field", "待用户事项", "--value", real_todo,
                ])
            self.assertEqual(rc, TR.EXIT_OK, msg=f"should allow {real_todo!r}, got {out.getvalue()}")
            self.assertEqual(self.glab.issue_labels, ["需求", "状态:等你处理"])

    def test_render_steps_and_wait_summary_show_child_ready_to_ship_and_waiting_statuses(self) -> None:
        """回归 #35：子单处于待上线或等你处理时，父单进度清单与等待摘要须如实区分，不再笼统写死进行中。"""
        TR.index_add(self.repo, TASK, f"{ISSUE} 拆单子单实时状态", "in-progress", False, None)
        TR.state_set(self.repo, TASK, "当前阶段", "开发中")
        TR.state_set(self.repo, TASK, "待用户事项", "无")
        steps = [
            {
                "id": 1, "title": "前端降档", "project": "group/proj",
                "state": "running", "status": "等你处理", "child": 38,
                "child_url": "https://git.example.com/group/proj/-/issues/38",
            },
            {
                "id": 2, "title": "后端小图", "project": "backend/media",
                "state": "running", "status": "待上线", "child": 3,
                "child_url": "https://git.example.com/backend/media/-/issues/3",
            },
            {"id": 3, "title": "补图链路", "project": "backend/board", "blocked_by": [2], "state": "pending", "status": "未开始"},
            {"id": 4, "title": "代理变换", "project": "group/proj", "blocked_by": [1], "state": "pending", "status": "未开始"},
        ]
        rendered = "\n".join(TR.render_steps(
            "git.example.com", "release-47", steps,
            release_mode="independent", main_branch="main", default_project="group/proj",
        ))
        self.assertIn("- [ ] 1. **等你处理**｜前端降档 → #38（子 issue）", rendered)
        self.assertIn("- [ ] 2. **待上线**｜后端小图 → https://git.example.com/backend/media/-/issues/3（跨仓子 issue）", rendered)
        self.assertEqual(
            TR.format_split_steps_wait_summary(steps, default_project="group/proj"),
            "等待子单（0/4 已完成，待上线：backend/media#3；等你处理：#38）",
        )
        # 后端合入后子3启动、子1待上线：三类状态按 待上线 / 进行中 清晰展示
        steps_next = [
            {**steps[0], "status": "待上线"},
            {**steps[1], "state": "done", "status": "已完成", "merged_to_main": True},
            {**steps[2], "state": "running", "status": "进行中", "child": 3, "child_url": "https://git.example.com/backend/board/-/issues/3"},
            steps[3],
        ]
        self.assertEqual(
            TR.format_split_steps_wait_summary(steps_next, default_project="group/proj"),
            "等待子单（1/4 已完成，待上线：#38；进行中：backend/board#3）",
        )
        # 写入 progress.json 并执行 progress 同步到 issue 描述
        pf = TR.progress_path(self.repo, TASK)
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({
            "issue": ISSUE, "release_mode": "independent", "approved_by": f"{ISSUE}#note_1",
            "main_branch": "main", "steps": steps,
        }, ensure_ascii=False), encoding="utf-8")
        TR.progress(self.repo, TASK, ISSUE)
        self.assertIn("- **现在**：交付中：等待子单（0/4 已完成，待上线：backend/media#3；等你处理：#38）", self.glab.issue_description)
        self.assertIn("- [ ] 1. **等你处理**｜前端降档 → #38（子 issue）", self.glab.issue_description)
        self.assertIn("- [ ] 2. **待上线**｜后端小图 → https://git.example.com/backend/media/-/issues/3（跨仓子 issue）", self.glab.issue_description)

    def test_render_acceptance_table_and_cli_evidence_json_pass_table_validator(self) -> None:
        ev = {
            "items": [
                {
                    "id": 1,
                    "criterion": "导出按钮点击后正常下载",
                    "result": "通过",
                    "summary": "develop 站点实测通过（SHA abc12345）",
                    "media": [
                        {
                            "label": "导出主流程",
                            "time_range": "00:00-00:18",
                            "alt": "AC1 导出主流程",
                            "markdown_path": "/uploads/0123456789abcdef0123456789abcdef/ac1.mp4",
                            "web_url": "https://git.example.com/-/project/42/uploads/0123456789abcdef0123456789abcdef/ac1.mp4",
                        }
                    ],
                },
                {
                    "criterion": "后端单测覆盖边界错误",
                    "result": "通过",
                    "summary": "纯后端接口变更无前端页面，已通过 pytest 28/28 单元测试与接口实测",
                },
            ]
        }
        tbl = TR.render_acceptance_table(ev)
        self.assertEqual(TR.acceptance_table_problems(tbl, kind="delivery-done"), [])
        body = TR._inject_evidence_table("## 交付结论\n已完成。\n\n<details><summary>详情</summary>ok</details>\n", ev)
        self.assertLess(body.index("| 验收标准 |"), body.index("<details>"))
        self.assertEqual(TR.acceptance_table_problems(body, kind="delivery-done"), [])

        # CLI render-table 正常输出
        ev_file = Path(self.repo) / ".hwf/tmp/ev.json"
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")
        out_md = Path(self.repo) / ".hwf/tmp/tbl.md"
        rc = TR.main(["render-table", "--evidence-json", str(ev_file), "--out", str(out_md)])
        self.assertEqual(rc, TR.EXIT_OK)
        self.assertEqual(TR.acceptance_table_problems(out_md.read_text(encoding="utf-8"), kind="delivery-done"), [])


if __name__ == "__main__":
    unittest.main()
