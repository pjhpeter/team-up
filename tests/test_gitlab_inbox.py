"""聚焦验证 GitLab 收件箱：发起门槛、按归属转交评论、转交失败不丢不重。"""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import shlex
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote

SPEC = importlib.util.spec_from_file_location(
    "inbox", Path(__file__).resolve().parents[1] / "scripts/gitlab-inbox.py"
)
assert SPEC is not None and SPEC.loader is not None
INBOX = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = INBOX
SPEC.loader.exec_module(INBOX)

# 模块级沙箱兜底：即便新增 TestCase 漏写 setUp，也绝不覆写本机 ~/.hwf 下的任何配置或状态文件。
_SANDBOX_DIR = Path(tempfile.mkdtemp(prefix="hwf-inbox-sandbox-"))
atexit.register(shutil.rmtree, _SANDBOX_DIR, True)
INBOX.HWF_HOME = _SANDBOX_DIR
INBOX.CONFIG_PATH = _SANDBOX_DIR / "gitlab-inbox.config.json"
INBOX.LOCAL_CONFIG_PATH = _SANDBOX_DIR / "gitlab-inbox.local.json"
INBOX.STATE_PATH = _SANDBOX_DIR / "state" / "gitlab-inbox.json"

REPO = "/repo/web-v1"
URL = "https://git.example/frontend/web-v1/-/issues/7"
SINCE = 4_000_000_000  # 参与 issue 的上一轮水位（2096 年），早于 note() 默认的创建时间 2099 年
CONFIG = {"host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
          "projects": {"frontend/web-v1": REPO}}
# 模拟 omp models find：只有这两个模型；sol 只支持 low/medium/high。
MODELS = [{"selector": "jc-gpt/gpt-6.1-sol", "id": "gpt-6.1-sol", "thinking": ["low", "medium", "high"]},
          {"selector": "devin/claude-opus-5-5", "id": "claude-opus-5-5", "thinking": ["low", "medium", "high", "max"]},
          {"selector": "devin/claude-opus-5-5-fast", "id": "claude-opus-5-5-fast", "thinking": ["low"]}]


def todo(action: str = "assigned", author: str = "pengjh", labels: tuple[str, ...] = ("herdr-auto",),
         url: str = URL, project: str = "frontend/web-v1", todo_id: int = 1, description: str = "") -> dict[str, Any]:
    return {"id": todo_id, "action_name": action, "author": {"username": author}, "target_url": url,
            "project": {"path_with_namespace": project},
            "target": {"project_id": 10, "iid": 7, "state": "opened", "labels": list(labels),
                       "description": description}}


def note(note_id: int, author: str = "pengjh", system: bool = False, body: str = "",
         created_at: str = "2099-01-01T00:00:00.000Z") -> dict[str, Any]:
    return {"id": note_id, "author": {"username": author}, "system": system, "body": body or f"body {note_id}",
            "created_at": created_at}


class FakeWorld:
    """模拟 glab / find-scheduler / hwf / herdr，记录所有副作用。"""

    def __init__(self, todos: list[dict[str, Any]], notes: list[dict[str, Any]] | None = None,
                 owners: dict[str, tuple[str | None, str | None]] | None = None, prompt_rc: int = 0):
        # owners：issue URL → (任务标识, 调度者 pane)，模拟 find-scheduler --owner-of；默认 URL 归 w1:p1。
        self.todos, self.notes = todos, notes or []
        self.owners = owners if owners is not None else {URL: ("frontend-web-v1-7", "w1:p1")}
        self.prompt_rc = prompt_rc
        self.issue_state = "opened"
        self.issue_labels = ["需求", "状态:开发中"]
        self.issue_rc = 0
        self.issue_details: dict[str, dict[str, Any]] = {}
        self.detail_queries: list[str] = []
        self.index_status = "in-progress（§0 判定中）"
        self.agent_title = "π > 派 arch 判定复杂度"
        self.prompt_panes: list[str] = []
        self.opened_assigned: list[dict[str, Any]] = []  # 指派给本账号、带开关标签、仍打开的 issue
        self.authored: list[dict[str, Any]] = []  # 本账号建的、近期有更新的 issue
        self.by_iid: list[dict[str, Any]] = []  # 按 iids[] 查到的、近期有更新的 issue
        self.closed_followed: list[dict[str, Any]] = []  # 低频清理 followed 时按 state=closed 查到的已关单
        self.agents_list: list[dict[str, Any]] = []
        self.issue_queries: list[str] = []
        self.note_queries: list[str] = []
        self.reset_rc = 0
        self.agent_status = "working"  # hc get 返回的调度者状态
        self.screen = ""  # hc read 返回的屏幕
        self.keys: list[list[str]] = []  # 每次 send-keys 发的键
        self.after_keys: str | None = "working"  # 按键后调度者变成的状态（None = 不变）
        self.resets: list[str] = []
        self.comments: list[str] = []
        self.launched: list[str] = []
        self.params: list[tuple[str, str]] = []  # 每次走入口传的 (模型, 思考强度)
        self.prompts: list[str] = []
        self.done: list[str] = []
        self.label_events: list[dict[str, Any]] = []  # resource_label_events
        self.label_updates: list[str] = []  # PUT 改标签
        self.label_update_rc = 0

    @staticmethod
    def _read_json_input(argv: list[str]) -> dict[str, Any]:
        assert "--input" in argv, argv
        assert "-H" in argv and argv[argv.index("-H") + 1] == "Content-Type: application/json", argv
        return json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8"))

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        out, rc = "", 0
        if argv[:2] == ["glab", "api"]:
            method, path = argv[5], argv[6]
            if method == "POST" and path.endswith("/notes"):
                assert "?" not in path, path
                self.comments.append(str(self._read_json_input(argv)["body"]))
            elif method == "POST":
                self.done.append(path)
            elif method == "PUT":
                rc = self.label_update_rc
                self.label_updates.append(unquote(path))
                if rc == 0:
                    # 让标签改动对后续轮询可见，贴近真实 GitLab（曾靠静态标签掩盖重复补打）。
                    params = parse_qs(path.partition("?")[2])
                    removed = {unquote(l) for part in params.get("remove_labels", []) for l in part.split(",")}
                    added = [unquote(l) for part in params.get("add_labels", []) for l in part.split(",")]
                    self.issue_labels = [l for l in self.issue_labels if l not in removed]
                    self.issue_labels += [l for l in added if l not in self.issue_labels]
                out = "{}" if rc == 0 else "403 Forbidden"
            elif "/resource_label_events" in path:
                out = json.dumps(self.label_events)
            elif path == "user":
                out = json.dumps({"username": "pjhagent"})
            elif path.startswith("todos?"):
                out = json.dumps(self.todos)
            elif "/issues?state=all" in path:
                self.issue_queries.append(path)
                base, _, query = path.partition("?")
                count = sum(not n.get("system") for n in self.notes)
                rows = []
                for iid in map(int, parse_qs(query).get("iids[]", [])):
                    if self.issue_rc != 0 or (iid != 7 and f"{base}/{iid}" not in self.issue_details):
                        continue
                    info = self.issue_details.get(f"{base}/{iid}", {"state": self.issue_state, "labels": self.issue_labels})
                    rows.append({"iid": iid, "user_notes_count": count, **info})
                out = json.dumps(rows)
            elif "/issues?state=opened" in path:
                out = json.dumps(self.opened_assigned)
            elif "/issues?state=closed" in path:
                self.issue_queries.append(path)
                out = json.dumps(self.closed_followed)
            elif "/issues?scope=all" in path:
                self.issue_queries.append(path)
                out = json.dumps(self.authored if "author_username=" in path else self.by_iid)
            elif "/notes/" in path:
                found = next((n for n in self.notes if path.endswith(f"/{n['id']}")), None)
                if found is None:
                    return subprocess.CompletedProcess(argv, 1, "", "404 Not Found")
                out = json.dumps(found)
            elif "/notes?" in path:
                self.note_queries.append(path)
                query = parse_qs(path.partition("?")[2])
                size = int(query.get("per_page", [100])[0])
                start = (int(query.get("page", [1])[0]) - 1) * size
                out = json.dumps(sorted(self.notes, key=lambda n: -n["id"])[start:start + size])
            else:
                self.detail_queries.append(path)
                rc = self.issue_rc
                out = (json.dumps(self.issue_details.get(path, {"state": self.issue_state, "labels": self.issue_labels}))
                       if rc == 0 else "GitLab unavailable")
        elif argv[1].endswith("reset-session.py"):
            rc = self.reset_rc
            self.resets.append(argv[2])
            out = "/sessions/new-session.jsonl" if rc == 0 else "busy"
        elif argv[1].endswith("find-scheduler.py"):
            assert argv[3] == "--owner-of", argv  # 收件箱只用归属查询，入口发现交给 team-up。
            task, pane = self.owners.get(argv[4], (None, None))
            out = json.dumps({"task": task, "pane": pane, "live_pane": pane, "scheduler": "delivery-scheduler-w1-p1" if task else None,
                              "status": self.index_status if task else None})
        elif argv[:2] == ["hc", "ls"]:
            terms = [_to_hc_terminal(a) for a in self.agents_list]
            out = json.dumps({"hidden_finished": 0, "terminals": terms})
        elif argv[:2] == ["hc", "get"]:
            target = argv[-1]
            found = next((a for a in self.agents_list if (a.get("address") or a.get("pane_id")) == target or a.get("name") == target), None)
            if found is not None:
                out = json.dumps(_to_hc_terminal(found))
            else:
                out = json.dumps({
                    "address": target,
                    "name": None,
                    "state": "live",
                    "status": {"state": self.agent_status},
                    "labels": {"hwf.tab_label": self.agent_title} if self.agent_title else {},
                })
        elif len(argv) >= 3 and argv[1].endswith("start-scheduler.py") and "--launch" in argv:
            def _arg_val(flag: str) -> str:
                return argv[argv.index(flag) + 1] if flag in argv else ""
            self.launched.append(_arg_val("--task"))
            self.params.append((_arg_val("--model"), _arg_val("--thinking")))
            out = json.dumps({"ok": True})
        elif argv[:3] == ["omp", "models", "find"]:
            out = json.dumps({"models": [m for m in MODELS if argv[3] in m["selector"]]})
        elif argv[:2] == ["hc", "send"]:
            rc = self.prompt_rc
            # hc send --json [--force] <target> <text>
            pos = [a for a in argv[2:] if not a.startswith("-")]
            self.prompt_panes.append(pos[0])
            self.prompts.append(pos[1])
            out = json.dumps({"ok": rc == 0}) if rc == 0 else "send failed"
        elif argv[:2] == ["hc", "read"]:
            out = json.dumps({"complete": True, "how": "screen", "text": self.screen})
        elif argv[:2] == ["hc", "keys"]:
            # hc keys --json <target> <keys...>
            idx = 3 if (len(argv) > 2 and argv[2] == "--json") else 2
            self.keys.append(argv[idx + 1:])
            if self.after_keys is not None:
                self.agent_status = self.after_keys
            out = json.dumps({"ok": True})
        return subprocess.CompletedProcess(argv, rc, out if rc == 0 else "", out if rc else "")


def _to_hc_terminal(item: dict[str, Any]) -> dict[str, Any]:
    """把测试中的简写终端描述转换为真实 hc ls/get JSON 结构。"""
    labels = dict(item.get("labels") or {})
    if item.get("workspace_id") and "herdr.space" not in labels:
        labels["herdr.space"] = str(item["workspace_id"])
    if item.get("tab_id") and "herdr.tab" not in labels:
        labels["herdr.tab"] = str(item["tab_id"])
    sess = item.get("agent_session")
    if isinstance(sess, dict) and sess.get("value") and "hwf.session" not in labels:
        labels["hwf.session"] = str(sess["value"])
    status: Any = item.get("status")
    if status is None and item.get("agent_status"):
        status = {"state": str(item["agent_status"])}
    out: dict[str, Any] = {
        "address": str(item.get("address") or item.get("pane_id") or ""),
        "name": item.get("name"),
        "state": str(item.get("state") or "live"),
        "status": status,
        "cwd": str(item.get("cwd") or ""),
        "labels": labels,
        "parent": item.get("parent"),
    }
    if item.get("agent"):
        out["agent"] = item["agent"]
    if item.get("argv"):
        out["argv"] = list(item["argv"])
    return out


def _hc_list_get_reply(
    cmd: list[str],
    items: list[dict[str, Any]],
    *,
    closed: list[str] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """统一处理 hc ls / hc get / hc kill / hc rm 测试桩。"""
    closed_set = set(closed or [])
    alive = [t for t in items if str(t.get("address") or t.get("pane_id") or "") not in closed_set]
    if cmd[:2] == ["hc", "ls"]:
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"hidden_finished": 0, "terminals": [_to_hc_terminal(t) for t in alive]}), ""
        )
    if cmd[:2] == ["hc", "get"]:
        target = cmd[-1]
        for t in alive:
            if (t.get("address") or t.get("pane_id")) == target or t.get("name") == target:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(_to_hc_terminal(t)), "")
        return subprocess.CompletedProcess(cmd, 3, "", '{"error":{"kind":"not_found"}}')
    if cmd[:2] == ["hc", "kill"]:
        target = cmd[-1]
        if closed is not None:
            closed.append(target)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
    if cmd[:2] == ["hc", "rm"]:
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
    return None


def make(world: FakeWorld, state: dict[str, Any] | None = None) -> Any:
    return INBOX.Inbox(CONFIG, state if state is not None else {}, run=world)


class InboxTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_whitelisted_labeled_assignment_launches_once(self) -> None:
        world = FakeWorld([todo()], notes=[note(5)])
        inbox = make(world)
        inbox.poll()
        self.assertEqual(len(world.launched), 1)
        self.assertIn(URL, world.launched[0])
        self.assertIn("todos/1/mark_as_done", world.done)
        # 历史评论不转交；同一 issue 再次被指派也不重复发起。
        self.assertEqual(inbox.state["origins"][URL]["last_note_id"], 5)
        self.assertEqual(world.prompts, [])
        world.todos = [todo(todo_id=2)]
        inbox.poll()
        self.assertEqual(len(world.launched), 1)
        self.assertIn("todos/2/mark_as_done", world.done)

    def test_delivery_origin_with_stage_label_but_no_type_label_gets_demand_label(self) -> None:
        # 2026-12-06 #588 / 12-07 #594：进度标签靠调度者手工维护，到关单都没打「需求」。
        state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                   "repo": REPO, "last_note_id": 5, "mode": INBOX.DELIVER}}}
        world = FakeWorld([])
        world.issue_details["projects/10/issues/7"] = {
            "state": "opened", "updated_at": "2026-12-03T01:00:00Z", "user_notes_count": 0,
            "labels": ["状态:开发中"],
        }
        inbox = make(world, state)
        inbox.poll_origins()
        self.assertIn("projects/10/issues/7?add_labels=需求", world.label_updates)
        self.assertIn("需求", inbox.labels_seen[URL])

    def test_type_label_not_added_for_chat_mode_or_existing_type(self) -> None:
        for name, labels, mode in (
            ("chat mode", ["状态:开发中"], INBOX.CHAT),
            ("chat mode unlabeled", [], INBOX.CHAT),
            ("already typed", ["需求", "状态:开发中"], INBOX.DELIVER),
            ("already subtask", ["子任务", "状态:开发中"], INBOX.DELIVER),
        ):
            with self.subTest(name):
                state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                           "repo": REPO, "last_note_id": 5, "mode": mode}}}
                world = FakeWorld([])
                world.issue_details["projects/10/issues/7"] = {
                    "state": "opened", "updated_at": "2026-12-03T01:00:00Z", "user_notes_count": 0,
                    "labels": labels,
                }
                make(world, state).poll_origins()
                self.assertEqual(world.label_updates, [])

    def test_delivery_origin_missing_or_nonstandard_stage_label_is_auto_repaired(self) -> None:
        # 交付发起单缺进度标签或被误打非标「状态:进行中」时自动修复，优先读取 STATE.md 阶段。
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / ".hwf/tmp/frontend-web-v1-7"
            state_dir.mkdir(parents=True)
            (state_dir / "STATE.md").write_text(
                "# frontend-web-v1-7\n\n<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 通知模式：免打扰\n"
                "- 当前阶段：dev-review 闭环：开发中（i7-dev）\n"
                "- 下一动作：等待评审\n- 待用户事项：无\n- 最近用户通知：\n<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            cases = [
                ("unlabeled_uses_state", [], ["projects/10/issues/7?add_labels=需求,状态:开发中"], tmp),
                ("nonstandard_subtask", ["子任务", "状态:进行中"], ["projects/10/issues/7?remove_labels=状态:进行中&add_labels=状态:开发中"], tmp),
                ("no_state_fallback_todo", ["herdr-auto"], ["projects/10/issues/7?add_labels=需求,状态:待开始"], REPO),
            ]
            for name, labels, expected, repo_path in cases:
                with self.subTest(name):
                    state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                               "repo": repo_path, "last_note_id": 5, "mode": INBOX.DELIVER}}}
                    world = FakeWorld([])
                    world.issue_details["projects/10/issues/7"] = {
                        "state": "opened", "updated_at": "2026-12-03T01:00:00Z", "user_notes_count": 0,
                        "labels": list(labels),
                    }
                    make(world, state).poll_origins()
                    self.assertEqual(world.label_updates, expected)

    def test_assignment_gates_leave_todo_untouched(self) -> None:
        cases = {"no label": todo(labels=()), "stranger": todo(author="someone"),
                 "self-assigned split": todo(author="pjhagent"), "other project": todo(project="x/y")}
        for name, item in cases.items():
            with self.subTest(name):
                world = FakeWorld([item])
                make(world).poll()
                self.assertEqual(world.launched, [])
                self.assertEqual(world.done, [])

    def test_parallel_assignments_launch_without_waiting(self) -> None:
        # 多调度者并行：在途交付不阻塞新指派，每个 issue 各走一次入口。
        other = "https://git.example/frontend/web-v1/-/issues/8"
        world = FakeWorld([todo(), todo(url=other, todo_id=2)])
        make(world).poll()
        self.assertEqual(len(world.launched), 2)
        self.assertIn("todos/2/mark_as_done", world.done)

    def test_origins_share_one_project_batch_and_only_changed_origin_retries_notes(self) -> None:
        url8 = URL.replace("/7", "/8")
        state = {"origins": {
            URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                  "repo": REPO, "last_note_id": 5},
            url8: {"project": "frontend/web-v1", "project_id": 10, "iid": 8,
                   "repo": REPO, "last_note_id": 50},
        }}
        world = FakeWorld([])
        world.issue_details["projects/10/issues/8"] = {
            "state": "opened", "updated_at": "2026-12-03T01:00:00Z", "user_notes_count": 5,
        }
        inbox = make(world, state)
        inbox.poll_origins()
        self.assertEqual(len(world.note_queries), 2)
        world.note_queries.clear()
        world.issue_queries.clear()
        inbox.poll_origins()
        self.assertEqual(world.issue_queries, ["projects/10/issues?state=all&per_page=100&iids[]=7&iids[]=8"])
        self.assertEqual(world.note_queries, [])
        world.notes.append(note(6))
        world.prompt_rc = 1
        inbox.poll_origins()
        self.assertEqual(state["origins"][URL]["last_note_id"], 5)
        self.assertTrue(state["origins"][URL]["note_retry"])
        world.prompt_rc = 0
        inbox.poll_origins()
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        self.assertNotIn("note_retry", state["origins"][URL])
        self.assertEqual(world.note_queries, [
            "projects/10/issues/7/notes?sort=desc&order_by=created_at&per_page=20&page=1",
        ] * 2)
        inbox.poll_origins()
        self.assertEqual(len(world.note_queries), 2)
        self.assertIn("body 6", world.prompts[-1])

    def test_dynamic_idle_poll_uses_five_gets_and_checks_comments_next_minute(self) -> None:
        project = "frontend/web-v1"
        other = "ops/deploy"
        other_url = f"https://git.example/{other}/-/issues/7"
        now = INBOX.parse_time("2026-12-03T01:00:00Z")
        state = {
            "follow_since": now - 60,
            "last_reopen_poll": now,
            "followed_pruned_at": now,
            "user_assigned_since": "2026-12-03T01:00:00Z",
            "user_assigned_checked_at": now,
            "closed_origins": {
                f"https://git.example/{project}/-/issues/{iid}": {
                    "project": project, "project_id": 10, "iid": iid, "closed_at": now - 2 * 86400,
                }
                for iid in range(100, 149)
            },
            "origins": {
                url: {"project": name, "project_id": pid, "iid": 7, "repo": REPO,
                      "last_note_id": 5, "note_stamp": ["2026-12-03T00:55:00Z", 1]}
                for url, name, pid in ((URL, project, 10), (other_url, other, 20))
            },
            "followed": {
                **{f"https://git.example/{project}/-/issues/{iid}": {"project": project, "iid": iid}
                   for iid in range(7, 57)},
                other_url: {"project": other, "iid": 7},
            },
        }
        change_url = URL.replace("/7", "/56")
        world = FakeWorld([], notes=[note(5, created_at="2026-12-03T00:55:00Z")],
                          owners={change_url: ("frontend-web-v1-56", "w1:p1")})
        get_paths: list[str] = []
        followed_issues = {
            str(iid): {"iid": iid, "project_id": 10, "web_url": f"https://git.example/{project}/-/issues/{iid}",
                       "state": "opened", "updated_at": "2026-12-03T00:55:00Z", "user_notes_count": 1}
            for iid in range(7, 57)
        }

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and argv[5] == "GET":
                path = unquote(argv[6])
                get_paths.append(path)
                if path.startswith("issues?") or "/issues?state=opened" in path:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if path.startswith(("projects/10/issues?", f"projects/{project}/issues?")):
                    params = parse_qs(path.partition("?")[2])
                    after = params.get("updated_after", [""])[0]
                    rows = [followed_issues[iid] for iid in params.get("iids[]", [])
                            if followed_issues[iid]["updated_at"] >= after]
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
            return world(argv, **kwargs)

        for pid in (10, 20):
            world.issue_details[f"projects/{pid}/issues/7"] = {
                "state": "opened", "updated_at": "2026-12-03T00:55:00Z", "user_notes_count": 1,
            }
        inbox = INBOX.Inbox({**CONFIG, "dynamic_projects": True, "user_token": "user-tok"}, state, run=run)
        inbox.me = "pjhagent"
        inbox.now = lambda: now
        inbox.projects[other] = REPO
        for name in (project, other):
            inbox.project_cache.seed(name, True)

        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.poll()
            self.assertEqual(len(get_paths), 5, get_paths)
            self.assertEqual(sum(path.startswith("todos?") for path in get_paths), 2)
            self.assertEqual(sum("author_username=pjhagent" in path for path in get_paths), 1)
            self.assertEqual(sum("/issues?state=all" in path for path in get_paths), 2)
            self.assertEqual(world.note_queries, [])
            now += 60
            followed_issues["56"]["updated_at"] = "2026-12-03T01:00:30Z"
            world.notes.append(note(6, created_at=followed_issues["56"]["updated_at"]))
            inbox.poll()
            self.assertEqual(world.note_queries, ["projects/10/issues/56/notes?sort=desc&per_page=100"])
            self.assertIn("body 6", world.prompts[-1])
            self.assertEqual(state["forwarded"], [6])
            now += 60
            inbox.poll()
            self.assertEqual(len(world.note_queries), 1)
            now += 180
            get_paths.clear()
            inbox.poll()
            reopen_queries = [path for path in get_paths if "/issues?state=opened" in path]
            self.assertEqual(len(reopen_queries), 1)
            self.assertEqual(len(parse_qs(reopen_queries[0].partition("?")[2])["iids[]"]), 49)
            self.assertEqual(len(get_paths), 7)

    def test_user_assignment_fallback_is_throttled_without_advancing_failed_watermark(self) -> None:
        start = INBOX.parse_time("2026-12-03T01:00:00Z")
        now = start
        assigned_queries: list[str] = []
        todo_queries: list[str] = []
        state = {"user_assigned_since": "2026-12-03T00:59:00Z", "user_todo_watermark": 0}
        issue = {"iid": 7, "project_id": 10, "web_url": URL, "state": "opened",
                 "author": {"username": "colleague"}}
        mentioned_url = URL.replace("/7", "/8")
        pending: list[dict[str, Any]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[5], "GET")
            path = argv[6]
            if path.startswith("todos?"):
                todo_queries.append(path)
                return subprocess.CompletedProcess(argv, 0, json.dumps(pending), "")
            assigned_queries.append(path)
            if len(assigned_queries) == 1:
                return subprocess.CompletedProcess(argv, 1, "", "403 Forbidden")
            return subprocess.CompletedProcess(argv, 0, json.dumps([issue]), "")

        inbox = INBOX.Inbox({**CONFIG, "user_token": "user-tok"}, state, run=run)
        inbox.me = "pjhagent"
        inbox.now = lambda: now
        inbox.poll_user_items()
        self.assertEqual(state["user_assigned_since"], "2026-12-03T00:59:00Z")
        pending.append({
            **todo(action="mentioned", author="colleague", url=mentioned_url),
            "target": {**issue, "iid": 8, "web_url": mentioned_url},
        })
        now = start + 60
        inbox.poll_user_items()
        self.assertIn(mentioned_url, state["watched_issues"])
        now = start + 299
        inbox.poll_user_items()
        self.assertEqual(len(assigned_queries), 1)
        now = start + 300
        inbox.poll_user_items()
        self.assertEqual(len(todo_queries), 4)
        self.assertEqual(len(assigned_queries), 2)
        self.assertEqual(assigned_queries[0], assigned_queries[1])
        self.assertEqual(state["user_assigned_since"], "2026-12-03T01:05:00Z")
        self.assertIn(URL, state["watched_issues"])

    def test_follow_overlap_does_not_reread_processed_issue_at_same_updated_at(self) -> None:
        state: dict[str, Any] = {}
        world = FakeWorld([], notes=[note(6)])
        inbox = make(world, state)
        issue = {"iid": 7, "project_id": 10, "updated_at": "2026-12-03T01:00:00Z"}
        self.assertTrue(inbox.poll_followed_issue(URL, REPO, issue, 0))
        self.assertTrue(inbox.poll_followed_issue(URL, REPO, issue, 0))
        self.assertEqual(len(world.note_queries), 1)
        self.assertEqual(len(world.prompts), 1)
        world.notes.append(note(7))
        self.assertTrue(inbox.poll_followed_issue(URL, REPO, {**issue, "updated_at": "2026-12-03T01:01:00Z"}, 0))
        self.assertEqual(len(world.note_queries), 2)
        self.assertIn("body 7", world.prompts[-1])

    def test_origin_replies_forward_in_order_and_skip_noise(self) -> None:
        state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                   "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        notes = [note(5), note(6, author="pjhagent"), note(7, system=True), note(8), note(9)]
        world = FakeWorld([], notes=notes)
        inbox = make(world, state)
        inbox.poll()
        self.assertEqual(len(world.prompts), 2)
        self.assertIn("note_8", world.prompts[0])
        self.assertIn("--kind answer", world.prompts[0])
        self.assertIn("body 9", world.prompts[1])
        self.assertEqual(state["origins"][URL]["last_note_id"], 9)
        inbox.poll()
        self.assertEqual(len(world.prompts), 2)

    def test_rejected_prompt_holds_watermark_for_retry(self) -> None:
        state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                   "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        world = FakeWorld([], notes=[note(6), note(7)], prompt_rc=1)
        inbox = make(world, state)
        inbox.poll()
        self.assertEqual(state["origins"][URL]["last_note_id"], 5)
        world.prompt_rc = 0
        inbox.poll()
        self.assertEqual([p.count("body 6") + p.count("body 7") for p in world.prompts[-2:]], [1, 1])
        self.assertEqual(state["origins"][URL]["last_note_id"], 7)

    def test_origin_reply_without_live_scheduler_goes_through_entry_once(self) -> None:
        state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                   "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        world = FakeWorld([], notes=[note(6), note(7)], owners={URL: ("frontend-web-v1-7", None)})
        inbox = make(world, state)
        inbox.poll()
        # 第一条走入口恢复；新调度者登记前同一任务不再走入口，第二条保留到下一轮。
        self.assertEqual((len(world.launched), world.prompts), (1, []))
        self.assertIn("note_6", world.launched[0])
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        world.owners = {URL: ("frontend-web-v1-7", "w2:p1")}
        inbox.poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("body 7", world.prompts[0])

    def test_mention_forwards_once_even_on_origin_issue(self) -> None:
        state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                   "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6)])
        make(world, state).poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("todos/1/mark_as_done", world.done)
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)

    def test_mention_routes_to_the_owning_scheduler(self) -> None:
        child = "https://git.example/frontend/web-v1/-/issues/70"
        world = FakeWorld([todo("mentioned", url=f"{child}#note_6")], notes=[note(6)],
                          owners={child: ("frontend-web-v1-7", "w3:p1")})
        prompted: list[str] = []
        original = world.__call__
        def spy(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["hc", "send"]:
                pos = [a for a in argv[2:] if not a.startswith("-")]
                prompted.append(pos[0])
            return original(argv, **kw)
        make(spy).poll()  # type: ignore[arg-type]
        self.assertEqual(prompted, ["w3:p1"])

    def test_unowned_mention_becomes_new_request(self) -> None:
        other = "https://git.example/frontend/web-v1/-/issues/99"
        world = FakeWorld([todo("mentioned", url=f"{other}#note_6")], notes=[note(6)], owners={})
        make(world).poll()
        self.assertEqual(len(world.launched), 1)
        self.assertIn("body 6", world.launched[0])
        self.assertIn("todos/1/mark_as_done", world.done)

    def origin_state(self) -> dict[str, Any]:
        return {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                  "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}

    def test_reset_comment_starts_new_session_and_resumes(self) -> None:
        state = self.origin_state()
        reset = note(6) | {"body": " /NEW \n"}
        world = FakeWorld([], notes=[reset])
        make(world, state).poll()
        self.assertEqual(world.resets, ["w1:p1"])
        # 清空指令本身不转交；新会话收到的是接续指令，用户收到确认评论。
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("frontend-web-v1-7", world.prompts[0])
        self.assertIn("@pengjh", world.comments[0])
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)

    def test_reset_waits_while_scheduler_is_working(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(6) | {"body": "/clear"}, note(7)])
        world.reset_rc = 1
        inbox = make(world, state)
        inbox.poll()
        # 清空未完成时不跳过它去转交后面的评论，避免后续指令落进旧会话。
        self.assertEqual((world.prompts, world.comments, state["origins"][URL]["last_note_id"]), ([], [], 5))
        world.reset_rc = 0
        inbox.poll()
        self.assertEqual(world.resets, ["w1:p1", "w1:p1"])
        self.assertIn("body 7", world.prompts[-1])

    def test_reset_without_live_scheduler_goes_through_entry(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/new"}], owners={URL: ("frontend-web-v1-7", None)})
        make(world, self.origin_state()).poll()
        self.assertEqual((world.resets, len(world.launched)), ([], 1))

    def test_user_closing_origin_notifies_scheduler_and_stops_tracking(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(5)])
        world.issue_state = "closed"
        make(world, state).poll()
        self.assertNotIn(URL, state["origins"])
        self.assertEqual(len(world.prompts), 1)

    def test_reset_command_tolerates_mentioning_the_agent(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/new @pjhagent"}])
        make(world, self.origin_state()).poll()
        self.assertEqual(world.resets, ["w1:p1"])

    def test_quiet_command_records_mode_forwards_once_and_confirms(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(6) | {"body": "/免打扰 @pjhagent"}])
        make(world, state).poll()
        self.assertEqual(state["origins"][URL]["notify"], "quiet")
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("免打扰", world.prompts[0])
        self.assertIn("不要再发确认评论", world.prompts[0])
        self.assertEqual(len(world.comments), 1)
        self.assertIn("已切到免打扰模式", world.comments[0])

    def test_verbose_english_alias_switches_back(self) -> None:
        state = self.origin_state()
        state["origins"][URL]["notify"] = "quiet"
        world = FakeWorld([], notes=[note(6) | {"body": "/VERBOSE"}])
        make(world, state).poll()
        self.assertEqual(state["origins"][URL]["notify"], "verbose")
        self.assertIn("已切到详尽模式", world.comments[0])

    def test_notify_command_without_delivery_only_replies(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/quiet"}], owners={})
        make(world, self.origin_state()).poll()
        self.assertEqual((world.prompts, world.launched), ([], []))
        self.assertIn("没有对应的交付", world.comments[0])

    def test_notify_retries_when_scheduler_rejects_prompt(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(6) | {"body": "/详尽"}], prompt_rc=1)
        make(world, state).poll()
        self.assertEqual((world.comments, state["origins"][URL]["last_note_id"]), ([], 5))
        self.assertNotIn("notify", state["origins"][URL])

    def test_notify_word_inside_sentence_is_a_normal_message(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/免打扰 先别发了"}])
        make(world, self.origin_state()).poll()
        self.assertIn("/免打扰 先别发了", world.prompts[0])
    def test_reset_command_with_other_words_is_a_normal_message(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/new 然后继续"}])
        make(world, self.origin_state()).poll()
        self.assertEqual(world.resets, [])
        self.assertIn("/new 然后继续", world.prompts[0])

    def test_reopened_origin_is_tracked_again_from_its_watermark(self) -> None:
        # #380 回归：关闭→重开→/new，清空指令要作用于原任务，而不是被当成普通 @ 消息。
        state = self.origin_state()
        world = FakeWorld([], notes=[note(5)])
        world.issue_state = "closed"
        inbox = make(world, state)
        inbox.poll()
        self.assertNotIn(URL, state["origins"])
        world.issue_state = "opened"
        world.opened_assigned = [{"web_url": URL}]
        world.notes = [note(5), note(6) | {"body": "/new @pjhagent"}]
        world.todos = [todo("mentioned", url=f"{URL}#note_6")]
        inbox.poll()
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        self.assertEqual(world.resets, ["w1:p1"])
        self.assertIn("todos/1/mark_as_done", world.done)

    def test_open_assigned_issue_never_launched_is_left_to_assignment(self) -> None:
        world = FakeWorld([])
        world.opened_assigned = [{"web_url": URL}]
        inbox = make(world)
        inbox.poll()
        self.assertEqual((inbox.state["origins"], world.launched), ({}, []))


    def test_comment_and_close_handles_the_comment_before_releasing(self) -> None:
        # GitLab「评论并关闭」：/new 和关闭同时到，先清空再收尾释放，不能丢掉 /new。
        state = self.origin_state()
        world = FakeWorld([], notes=[note(6) | {"body": "/new"}])
        world.issue_state = "closed"
        make(world, state).poll()
        self.assertEqual(world.resets, ["w1:p1"])
        self.assertNotIn(URL, state["origins"])
        self.assertEqual(state["closed_origins"][URL]["last_note_id"], 6)

    def test_close_waits_until_pending_comment_is_delivered(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(6)], prompt_rc=1)
        world.issue_state = "closed"
        inbox = make(world, state)
        inbox.poll()
        self.assertIn(URL, state["origins"])  # 评论没送到就不释放调度者
        world.prompt_rc = 0
        inbox.poll()
        self.assertNotIn(URL, state["origins"])
        self.assertIn("body 6", world.prompts[-2])


    def test_forwarded_comment_receipt_does_not_query_progress(self) -> None:
        # 转交成功就回执，即使 GitLab 进度查询不可用，也不能重发已送达的消息。
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6)])
        world.index_status = "delivered"
        world.agent_title = "旧任务已完成"
        world.issue_rc = 1
        inbox = make(world)
        inbox.poll()
        self.assertEqual(world.prompt_panes, ["w1:p1"])
        self.assertEqual(world.detail_queries, [])
        self.assertEqual(len(world.comments), 1)
        self.assertIn(URL, world.comments[0])
        self.assertNotIn(world.index_status, world.comments[0])
        self.assertNotIn(world.agent_title, world.comments[0])
        self.assertIn(6, inbox.state["forwarded"])
        self.assertIn("todos/1/mark_as_done", world.done)

    def test_entry_receipt_names_target_without_querying_progress(self) -> None:
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6)], owners={})
        world.issue_rc = 1
        make(world).poll()
        self.assertEqual(len(world.launched), 1)
        self.assertEqual(world.prompts, [])
        self.assertEqual(world.detail_queries, [])
        self.assertEqual(len(world.comments), 1)
        self.assertIn(URL, world.comments[0])
        self.assertIn("todos/1/mark_as_done", world.done)

    def test_no_receipt_when_delivery_fails(self) -> None:
        world = FakeWorld([], notes=[note(6)], prompt_rc=1)
        make(world, self.origin_state()).poll()
        self.assertEqual(world.comments, [])

    def test_status_is_answered_by_inbox_without_disturbing_scheduler(self) -> None:
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6) | {"body": "/status @pjhagent"}])
        make(world, self.origin_state()).poll()
        self.assertEqual(world.prompts, [])
        self.assertEqual(len(world.comments), 1)
        self.assertIn("delivery-scheduler-w1-p1", world.comments[0])
        self.assertIn("todos/1/mark_as_done", world.done)

    def test_status_reports_waiting_subtasks_instead_of_idle_for_parent_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            task_dir = repo / ".hwf/tmp/frontend-web-v1-7"
            task_dir.mkdir(parents=True)
            (task_dir / "progress.json").write_text(json.dumps({
                "issue": URL,
                "release_mode": "shared",
                "approved_by": f"{URL}#note_1",
                "steps": [
                    {"id": 1, "title": "子1", "state": "done", "child": 675},
                    {"id": 2, "title": "子2", "state": "done", "child": 676},
                    {"id": 3, "title": "子3", "state": "running", "child": 680},
                    {"id": 4, "title": "子4", "state": "running", "child": 681},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
            world.index_status = "进行中"
            world.agent_status = "done"
            state = self.origin_state()
            state["origins"][URL]["repo"] = str(repo)
            bridge = make(world, state)
            bridge.projects["frontend/web-v1"] = str(repo)
            bridge.poll()
            self.assertEqual(len(world.comments), 1)
            self.assertIn("等待子单（2/4 已完成，进行中：#680、#681）", world.comments[0])
            self.assertNotIn("空闲", world.comments[0])

    def test_status_uses_gitlab_labels_instead_of_delivered_index_and_shared_title(self) -> None:
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
        world.index_status = "delivered"
        world.agent_title = "π > #99 已交付"
        make(world).poll()
        self.assertEqual(world.detail_queries, ["projects/10/issues/7"])
        self.assertEqual(len(world.comments), 1)
        self.assertIn("状态:开发中", world.comments[0])
        self.assertNotIn(world.index_status, world.comments[0])
        self.assertNotIn("#99", world.comments[0])
        self.assertEqual((world.prompts, world.launched), ([], []))

    def test_status_includes_now_next_and_waiting_from_issue_progress_area(self) -> None:
        # 2026-11-19 #484：用户要能随时看到现在做到哪、下一步、在等谁。
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
        world.issue_details = {"projects/10/issues/7": {"state": "opened", "labels": ["状态:开发中"], "description":
                               "<!-- hwf:start -->\n## 进度\n\n**现在**：第 4 项收尾  \n**下一步**：重跑第 13 条\n"
                               "**等你处理**：拍板续传时机\n<!-- hwf:end -->\n用户原文 **现在**：不算"}}
        make(world).poll()
        self.assertIn("- 现在：第 4 项收尾\n- 下一步：重跑第 13 条\n- 等你处理：拍板续传时机\n", world.comments[0])
        self.assertEqual(world.comments[0].count("现在"), 1)

    def test_status_closed_takes_priority_over_stale_labels(self) -> None:
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
        world.issue_state = "closed"
        world.issue_labels = ["需求", "状态:等你处理"]
        make(world).poll()
        self.assertEqual(len(world.comments), 1)
        self.assertIn("已关闭", world.comments[0])
        self.assertNotIn("状态:等你处理", world.comments[0])
        self.assertEqual(world.prompts, [])

    def test_status_query_failure_does_not_fall_back_to_old_progress(self) -> None:
        for state, rc in (("opened", 1), (None, 0)):
            with self.subTest(state=state, rc=rc):
                world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
                world.issue_state, world.issue_rc = state, rc
                world.index_status = "delivered"
                world.agent_title = "π > #99 已交付"
                make(world).poll()
                self.assertEqual(world.detail_queries, ["projects/10/issues/7"])
                self.assertEqual(len(world.comments), 1)
                self.assertIn(URL, world.comments[0])
                self.assertIn("查询失败", world.comments[0])
                self.assertNotIn(world.index_status, world.comments[0])
                self.assertNotIn("#99", world.comments[0])
                self.assertNotIn("状态:开发中", world.comments[0])
                self.assertEqual((world.prompts, world.launched), ([], []))

    def test_status_uses_target_project_even_with_same_iid_and_shared_repo(self) -> None:
        other = "https://git.example/another/project/-/issues/7"
        item = todo("mentioned", project="another/project", url=f"{other}#note_6")
        item["target"]["project_id"] = 20
        world = FakeWorld([item], notes=[note(6, body="/status")], owners={other: ("frontend-web-v1-7", "w1:p1")})
        world.issue_details = {"projects/10/issues/7": {"state": "closed", "labels": []},
                               "projects/20/issues/7": {"state": "opened", "labels": ["状态:测试中"]}}
        config = CONFIG | {"projects": {"frontend/web-v1": REPO, "another/project": REPO}}
        INBOX.Inbox(config, {}, run=world).poll()
        self.assertEqual(world.detail_queries, ["projects/20/issues/7"])
        self.assertIn(other, world.comments[0])
        self.assertIn("状态:测试中", world.comments[0])
        self.assertNotIn("已关闭", world.comments[0])

    def test_referenced_issue_does_not_retarget_reply_or_approval(self) -> None:
        other = "https://git.example/frontend/web-v1/-/issues/99"
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")],
                          notes=[note(6, body=f"参考 {other} 的处理，同意合并")],
                          owners={URL: ("frontend-web-v1-7", "w1:p1"), other: ("frontend-web-v1-99", "w2:p1")})
        inbox = make(world)
        inbox.poll()
        self.assertEqual(world.prompt_panes, ["w1:p1"])
        self.assertIn(f"{URL}#note_6", world.prompts[0])
        self.assertIn(world.notes[0]["body"], world.prompts[0])
        self.assertEqual(world.launched, [])
        self.assertEqual(set(inbox.state["followed"]), {URL})
        self.assertIn(URL, world.comments[0])
        self.assertNotIn(other, world.comments[0])

    def test_status_without_labels_or_live_owner_never_uses_index_progress(self) -> None:
        for owners in ({}, {URL: ("frontend-web-v1-7", None)}):
            with self.subTest(owners=owners):
                world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")],
                                  notes=[note(6, body="/status")], owners=owners)
                world.issue_labels = ["herdr-auto"]
                world.index_status = "delivered"
                make(world).poll()
                self.assertEqual(world.detail_queries, ["projects/10/issues/7"])
                self.assertEqual(len(world.comments), 1)
                self.assertIn(URL, world.comments[0])
                self.assertNotIn(world.index_status, world.comments[0])
                self.assertNotIn("herdr-auto", world.comments[0])
                self.assertNotIn("已关闭", world.comments[0])
                self.assertEqual((world.prompts, world.launched), ([], []))

    def test_blocked_scheduler_is_reported_once_per_episode(self) -> None:
        state = self.origin_state()
        world = FakeWorld([], notes=[note(5)])
        world.agent_status = "blocked"
        inbox = make(world, state)
        inbox.poll()
        inbox.poll()
        self.assertEqual(len(world.comments), 1)
        self.assertIn("@pengjh", world.comments[0])
        world.agent_status = "working"
        inbox.poll()
        world.agent_status = "blocked"
        inbox.poll()
        self.assertEqual(len(world.comments), 2)


    def test_assignment_starts_in_chat_mode(self) -> None:
        world = FakeWorld([todo()], notes=[note(5)])
        inbox = make(world)
        inbox.poll()
        self.assertTrue(world.launched[0].startswith(INBOX.CHAT_TAG))
        self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.CHAT)

    def test_chat_mode_comment_tells_scheduler_not_to_deliver(self) -> None:
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.CHAT
        world = FakeWorld([], notes=[note(6)])
        make(world, state).poll()
        self.assertIn("对话模式", world.prompts[0])
        self.assertIn("/go", world.prompts[0])
        self.assertIn("自主只读分析", world.prompts[0])
        self.assertIn("升级 arch", world.prompts[0])

    def test_go_switches_to_delivery_with_extra_instructions(self) -> None:
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.CHAT
        world = FakeWorld([], notes=[note(6) | {"body": "@pjhagent /go 先只改文案"}])
        make(world, state).poll()
        self.assertEqual(state["origins"][URL]["mode"], INBOX.DELIVER)
        self.assertIn("发出 /go", world.prompts[0])
        self.assertIn("先只改文案", world.prompts[0])
        self.assertIn("开始跑交付流程", world.comments[0])
        # 之后的普通评论按交付模式转交。
        world.notes.append(note(7))
        make(world, state).poll()
        self.assertIn("交付模式", world.prompts[-1])

    def assert_debug_delivery_contract(self, text: str) -> None:
        self.assertIn("PROTOCOL.md", text)
        for role in ("dev", "dev-fe", "dev-be"):
            self.assertRegex(text, rf"(?<![\w-]){role}(?![\w-])")
        self.assertRegex(text, r"单元测试|单测")
        self.assertRegex(text, r"develop.*自动化.*release-<根编号>")
        self.assertNotIn("§0 复杂度判定开始", text)
        for obsolete in ("dev-mini", "dev-fe-mini", "dev-be-mini", "不测试", "只开发"):
            self.assertNotIn(obsolete, text)

    def test_debug_commands_route_existing_and_new_issues_to_delivery(self) -> None:
        aliases = ("debug", "DEBUG", "debug模式", "Debug 模式", "改bug", "改 BUG",
                   "修bug", "修 Bug", "极简", "极简模式", "极简 模式", "minimal", "MINIMAL")
        for alias in aliases:
            for prefix in ("", "/go ", "/GO "):
                for existing in (True, False):
                    body = f"@PJHAGENT {prefix}{alias}"
                    with self.subTest(body=body, existing=existing):
                        state = self.origin_state() if existing else {}
                        if existing:
                            state["origins"][URL]["mode"] = INBOX.CHAT
                        world = FakeWorld([] if existing else [todo("mentioned", url=f"{URL}#note_6")],
                                          notes=[note(6, body=body)], owners=None if existing else {})
                        inbox = make(world, state)
                        inbox.poll()
                        self.assertIn(URL, inbox.state["origins"])
                        self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.DELIVER)
                        self.assertEqual(inbox.state["origins"][URL]["initiator"], "pengjh")
                        dispatched = world.prompts if existing else world.launched
                        self.assertEqual(len(dispatched), 1)
                        self.assertFalse(dispatched[0].startswith(INBOX.CHAT_TAG))
                        self.assert_debug_delivery_contract(dispatched[0])
                        self.assertNotIn("用户补充", dispatched[0])
                        for obsolete in ("mini", "不测试", "只开发"):
                            self.assertNotIn(obsolete, " ".join(world.comments))

    def test_go_debug_keeps_extra_instructions(self) -> None:
        for command in ("debug", "修 Bug", "极简 模式", "MINIMAL"):
            with self.subTest(command=command):
                state = self.origin_state()
                state["origins"][URL]["mode"] = INBOX.CHAT
                extra = "按钮点不动，保留 debug 日志"
                world = FakeWorld([], notes=[note(6, body=f"/go {command} {extra}")])
                make(world, state).poll()
                self.assertEqual(state["origins"][URL]["mode"], INBOX.DELIVER)
                self.assert_debug_delivery_contract(world.prompts[0])
                self.assertIn(f"用户补充：{extra}", world.prompts[0])

    def test_debug_mentions_and_negations_remain_conversation(self) -> None:
        for body in ("不要 debug", "不要极简模式", "不是修bug", "这次不使用 minimal",
                     "debug 日志在哪里", "极简模式是什么", "请解释 /go debug", "按极简模式推进"):
            for existing in (True, False):
                with self.subTest(body=body, existing=existing):
                    state = self.origin_state() if existing else {}
                    if existing:
                        state["origins"][URL]["mode"] = INBOX.CHAT
                    world = FakeWorld([] if existing else [todo("mentioned", url=f"{URL}#note_6")],
                                      notes=[note(6, body=body)])
                    inbox = make(world, state)
                    inbox.poll()
                    if existing:
                        self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.CHAT)
                    else:
                        self.assertNotIn(URL, inbox.state["origins"])
                    self.assertEqual(len(world.prompts), 1)
                    self.assertIn(body, world.prompts[0])
                    self.assertEqual(world.launched, [])

    def test_debug_bridge_footer_routes_standalone_mode(self) -> None:
        for footer in ("_（来自飞书）_", "_（来自飞书秘书）_"):
            for existing in (True, False):
                with self.subTest(footer=footer, existing=existing):
                    state = self.origin_state() if existing else {}
                    if existing:
                        state["origins"][URL]["mode"] = INBOX.CHAT
                    body = f"极简模式\n\n{footer}"
                    world = FakeWorld([] if existing else [todo("mentioned", url=f"{URL}#note_6")],
                                      notes=[note(6, body=body)], owners=None if existing else {})
                    inbox = make(world, state)
                    inbox.poll()
                    self.assertIn(URL, inbox.state["origins"])
                    self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.DELIVER)
                    dispatched = world.prompts if existing else world.launched
                    self.assertEqual(len(dispatched), 1)
                    self.assert_debug_delivery_contract(dispatched[0])
                    self.assertNotIn("用户补充", dispatched[0])

    def test_debug_bridge_footer_preserves_noncommand_body(self) -> None:
        for footer in ("_（来自飞书）_", "_（来自飞书秘书）_"):
            for text in ("不要极简模式", "> 极简模式", "极简模式\n\n> 引用上一条消息",
                         "> 上一条消息\n\n极简模式", f"极简模式\n\n{footer}\n正文仍有内容",
                         "极简模式 _（来自其他系统）_"):
                with self.subTest(footer=footer, text=text):
                    state = self.origin_state()
                    state["origins"][URL]["mode"] = INBOX.CHAT
                    body = f"{text}\n\n{footer}"
                    world = FakeWorld([], notes=[note(6, body=body)])
                    make(world, state).poll()
                    self.assertEqual(state["origins"][URL]["mode"], INBOX.CHAT)
                    self.assertEqual(len(world.prompts), 1)
                    self.assertIn(body, world.prompts[0])
                    self.assertEqual(world.launched, [])

    def test_go_with_other_extra_is_not_debug(self) -> None:
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.CHAT
        world = FakeWorld([], notes=[note(6) | {"body": "/go 这个不要走debug"}])
        make(world, state).poll()
        self.assertIn("按 ~/.hwf/PROTOCOL.md 进入自由交付", world.prompts[0])
        self.assertIn("局部简单单走极简短路径免等确认自动推进", world.prompts[0])

    def test_minimal_commands_skip_acceptance_confirmation_and_auto_advance(self) -> None:
        for body in ("/go 极简", "极简模式", "minimal"):
            with self.subTest(body=body):
                state = self.origin_state()
                state["origins"][URL]["mode"] = INBOX.CHAT
                world = FakeWorld([], notes=[note(6, body=body)])
                make(world, state).poll()
                self.assertEqual(state["origins"][URL]["mode"], INBOX.DELIVER)
                self.assertIn("用户明确要求极简模式", world.prompts[0])
                self.assertIn("免等待用户确认验收条件与整项代码评审", world.prompts[0])
                self.assertIn("自动推进", world.prompts[0])
                self.assertIn("极简模式：免确认验收条件", " ".join(world.comments))

    def test_minimal_mode_switch_when_already_in_delivery(self) -> None:
        for body in ("极简模式", "/go 极简"):
            with self.subTest(body=body):
                state = self.origin_state()
                state["origins"][URL]["mode"] = INBOX.DELIVER
                world = FakeWorld([], notes=[note(6, body=body)])
                make(world, state).poll()
                self.assertEqual(len(world.prompts), 1)
                self.assertIn("[模式切换] 用户已显式切入极简模式", world.prompts[0])
                self.assertIn("免等用户确认验收条件", world.prompts[0])
                self.assertIn("这个 issue 已经在交付流程中了", " ".join(world.comments))

    def test_go_without_live_scheduler_launches_delivery_not_chat(self) -> None:
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.CHAT
        world = FakeWorld([], notes=[note(6) | {"body": "/go"}], owners={URL: ("frontend-web-v1-7", None)})
        make(world, state).poll()
        self.assertEqual(len(world.launched), 1)
        self.assertFalse(world.launched[0].startswith(INBOX.CHAT_TAG))

    def test_go_on_unrelated_issue_makes_it_an_origin(self) -> None:
        other = "https://git.example/frontend/web-v1/-/issues/99"
        world = FakeWorld([todo("mentioned", url=f"{other}#note_6")], notes=[note(6) | {"body": "@pjhagent /go"}],
                          owners={})
        inbox = make(world)
        inbox.poll()
        self.assertEqual(inbox.state["origins"][other]["mode"], INBOX.DELIVER)
        self.assertEqual(inbox.state["origins"][other]["initiator"], "pengjh")
        self.assertFalse(world.launched[0].startswith(INBOX.CHAT_TAG))

    def test_go_on_memo_issue_promotes_labels_to_demand_and_todo(self) -> None:
        memo_url = "https://git.example/frontend/web-v1/-/issues/98"
        t = todo("mentioned", labels=("备忘",), url=f"{memo_url}#note_6")
        t["target"]["iid"] = 98
        world = FakeWorld([t], notes=[note(6, body="@pjhagent /go")], owners={})
        world.issue_labels = ["备忘"]
        inbox = make(world)
        inbox.poll()
        self.assertEqual(inbox.state["origins"][memo_url]["mode"], INBOX.DELIVER)
        self.assertEqual(
            world.label_updates,
            ["projects/10/issues/98?remove_labels=备忘&add_labels=需求,状态:待开始"],
        )

    def test_go_on_unlabeled_and_waiting_issue_syncs_demand_and_todo_stage(self) -> None:
        # 普通无标签单与仅带「状态:等你处理」的单收到 /go 后均自动补齐标准交付标签。
        plain_url = "https://git.example/frontend/web-v1/-/issues/97"
        t1 = todo("mentioned", labels=(), url=f"{plain_url}#note_6")
        t1["target"]["iid"] = 97
        w1 = FakeWorld([t1], notes=[note(6, body="@pjhagent /go")], owners={})
        w1.issue_labels = []
        make(w1).poll()
        self.assertEqual(w1.label_updates, ["projects/10/issues/97?add_labels=需求,状态:待开始"])

        wait_url = "https://git.example/frontend/web-v1/-/issues/96"
        t2 = todo("mentioned", labels=("状态:等你处理",), url=f"{wait_url}#note_7")
        t2["target"]["iid"] = 96
        w2 = FakeWorld([t2], notes=[note(7, body="@pjhagent /go")], owners={})
        w2.issue_labels = ["状态:等你处理"]
        make(w2).poll()
        self.assertEqual(
            w2.label_updates,
            ["projects/10/issues/96?remove_labels=状态:等你处理&add_labels=需求,状态:待开始"],
        )

    def test_concurrent_go_on_sibling_issues_mentioned_in_source_state_launch_independently(self) -> None:
        # 2026-12-04 #573/#574 回归：来源任务 #309 的 STATE.md 同时提及拆出的 #573 和 #574，
        # 不管 #309 调度者在线还是离线，两张新单同时发 /go 都必须各自独立拉起，
        # 绝不塞进 #309 会话，也不共享 frontend-web-v1-309 的 600s 启动冷却锁。
        u573 = "https://git.example/frontend/web-v1/-/issues/573"
        u574 = "https://git.example/frontend/web-v1/-/issues/574"
        for borrowed_pane in (None, "w18:pVX"):
            with self.subTest(borrowed_pane=borrowed_pane):
                t573 = todo("mentioned", url=f"{u573}#note_6", todo_id=1)
                t573["target"]["iid"] = 573
                t574 = todo("mentioned", url=f"{u574}#note_7", todo_id=2)
                t574["target"]["iid"] = 574
                world = FakeWorld(
                    [t573, t574],
                    notes=[note(6, body="@pjhagent /go"), note(7, body="@pjhagent /go")],
                    owners={
                        u573: ("frontend-web-v1-309", borrowed_pane),
                        u574: ("frontend-web-v1-309", borrowed_pane),
                    },
                )
                inbox = make(world)
                inbox.poll()
                self.assertEqual(world.prompts, [])
                self.assertEqual(len(world.launched), 2)
                self.assertIn(u573, inbox.state["origins"])
                self.assertIn(u574, inbox.state["origins"])
                self.assertEqual(inbox.state["origins"][u573]["mode"], INBOX.DELIVER)
                self.assertEqual(inbox.state["origins"][u574]["mode"], INBOX.DELIVER)
                self.assertIn(u573, inbox.state["launched_at"])
                self.assertIn(u574, inbox.state["launched_at"])
                self.assertNotIn("frontend-web-v1-309", inbox.state["launched_at"])

    def test_borrowed_offline_owner_chat_mentions_do_not_share_cooldown(self) -> None:
        # 非发起 issue 的普通 @ 提及若通过 STATE.md 命中同一个离线任务，走入口冷却键应按各自 URL 隔离。
        u573 = "https://git.example/frontend/web-v1/-/issues/573"
        u574 = "https://git.example/frontend/web-v1/-/issues/574"
        t573 = todo("mentioned", url=f"{u573}#note_6", todo_id=1)
        t573["target"]["iid"] = 573
        t574 = todo("mentioned", url=f"{u574}#note_7", todo_id=2)
        t574["target"]["iid"] = 574
        world = FakeWorld(
            [t573, t574],
            notes=[note(6, body="@pjhagent 看下"), note(7, body="@pjhagent 看下")],
            owners={
                u573: ("frontend-web-v1-309", None),
                u574: ("frontend-web-v1-309", None),
            },
        )
        inbox = make(world)
        inbox.poll()
        self.assertEqual(len(world.launched), 2)
        self.assertIn(u573, inbox.state["launched_at"])
        self.assertIn(u574, inbox.state["launched_at"])
        self.assertNotIn("frontend-web-v1-309", inbox.state["launched_at"])

    def test_go_on_issue_with_own_live_chat_scheduler_still_prompts_it(self) -> None:
        # 同一 issue 先对话模式分析、已有自身任务行且调度者在线时，/go 仍直接转交该在线调度者。
        other = "https://git.example/frontend/web-v1/-/issues/99"
        t99 = todo("mentioned", url=f"{other}#note_6")
        t99["target"]["iid"] = 99
        world = FakeWorld(
            [t99],
            notes=[note(6, body="@pjhagent /go")],
            owners={other: ("frontend-web-v1-99", "w18:p99")},
        )
        inbox = make(world)
        inbox.poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertEqual(world.prompt_panes, ["w18:p99"])
        self.assertEqual(world.launched, [])
        self.assertEqual(inbox.state["origins"][other]["mode"], INBOX.DELIVER)

    def test_origin_deliver_with_bare_numeric_task_prompts_live_scheduler_instead_of_relaunching(self) -> None:
        # 回归 2026-12-11 #637：若历史/手写 INDEX 记成纯数字 637，发起单回复仍应投给在线原调度者而非重开双调度；
        # 但其他无关任务（如 309 或 frontend-web-v1-309）顺带提及 #637 时仍须拦截为 borrowed_owner。
        u637 = "https://git.example/frontend/web-v1/-/issues/637"
        origin_state = {
            "origins": {
                u637: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 637,
                    "repo": "/repo", "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER,
                }
            }
        }
        for legacy_task in ("637", "issue-637"):
            with self.subTest(legacy_task=legacy_task):
                world = FakeWorld([], notes=[note(2, body="已合并，关闭")], owners={u637: (legacy_task, "t13k")})
                inbox = make(world, json.loads(json.dumps(origin_state)))
                inbox.poll()
                self.assertEqual(world.prompt_panes, ["t13k"])
                self.assertEqual(world.launched, [])
                self.assertIn("已转交目标 issue", world.comments[0])

        # 无关任务 309 顺带提到 #637：仍视为 borrowed_owner，不误投给 t99
        world_other = FakeWorld([], notes=[note(2, body="已合并，关闭")], owners={u637: ("309", "t99")})
        inbox_other = make(world_other, json.loads(json.dumps(origin_state)))
        inbox_other.poll()
        self.assertEqual(world_other.prompt_panes, [])
        self.assertEqual(len(world_other.launched), 1)
        self.assertIn("目前没有在线负责人", world_other.comments[0])

    def test_go_while_already_delivering_only_forwards_extra(self) -> None:
        world = FakeWorld([], notes=[note(6) | {"body": "/go"}])
        state = self.origin_state()  # 旧记录没有 mode：按交付处理
        make(world, state).poll()
        self.assertEqual(world.prompts, [])
        self.assertIn("已经在交付流程中", world.comments[0])


    def test_description_params_start_scheduler_and_stick(self) -> None:
        desc = "需求说明\n/model gpt-6.1-sol\n/thinking HIGH\n"
        world = FakeWorld([todo(description=desc)], notes=[note(5)], owners={URL: ("frontend-web-v1-7", None)})
        with patch.object(INBOX.RC, "resolve_team_role", return_value={"tool": "omp"}):
            inbox = make(world)
            inbox.poll()
            # omp 调度者下模型短名解析成完整 selector；之后调度者退出、由评论走入口接手时沿用同样参数。
            self.assertEqual(world.params, [("jc-gpt/gpt-6.1-sol", "high")])
            inbox.state["launched_at"].clear()
            world.notes.append(note(6))
            inbox.poll()
            self.assertEqual(world.params[-1], ("jc-gpt/gpt-6.1-sol", "high"))

    def test_agy_scheduler_passes_model_and_validates_thinking(self) -> None:
        desc = "需求说明\n/model gemini-4-neon-high\n/thinking high\n"
        world = FakeWorld([todo(description=desc)], notes=[note(5)], owners={URL: ("frontend-web-v1-7", None)})
        with patch.object(INBOX.RC, "resolve_team_role", return_value={"tool": "agy"}):
            make(world).poll()
            self.assertEqual(world.params, [("gemini-4-neon-high", "high")])
        bad_world = FakeWorld([todo(description="/model gemini-4-neon-high\n/thinking ultra")])
        with patch.object(INBOX.RC, "resolve_team_role", return_value={"tool": "agy"}):
            inbox = make(bad_world)
            inbox.poll()
            self.assertEqual(bad_world.launched, [])
            self.assertIn("思考强度", bad_world.comments[0])

    def test_thinking_only_is_allowed(self) -> None:
        world = FakeWorld([todo(description="/thinking low")], notes=[note(5)])
        make(world).poll()
        self.assertEqual(world.params, [("", "low")])

    def test_no_params_use_defaults(self) -> None:
        world = FakeWorld([todo(description="随便写点需求，提到 /model 但不在行首")], notes=[note(5)])
        make(world).poll()
        self.assertEqual(world.params, [("", "")])

    def test_bad_params_wait_and_warn_once(self) -> None:
        cases = {"unknown model": "/model gpt-9", "ambiguous model": "/model claude-opus",
                 "unsupported thinking": "/model gpt-6.1-sol\n/thinking max"}
        with patch.object(INBOX.RC, "resolve_team_role", return_value={"tool": "omp"}):
            for name, desc in cases.items():
                with self.subTest(name):
                    world = FakeWorld([todo(description=desc)])
                    inbox = make(world)
                    inbox.poll()
                    inbox.poll()
                    self.assertEqual((world.launched, world.done, inbox.state["origins"]), ([], [], {}))
                    self.assertEqual(len(world.comments), 1)
                    self.assertIn("/model", world.comments[0])

    def test_mention_then_assignment_still_tracks_origin(self) -> None:
        # #362 事故：先 @本账号 走了入口，紧接着指派；指派落在冷却期内也必须登记为发起 issue，
        # 否则调度者一评论，GitLab 自动清掉指派待办，之后的回复与 /go 全部无人接收。
        world = FakeWorld([todo("directly_addressed", url=f"{URL}#note_6"), todo(todo_id=2)],
                          notes=[note(6)], owners={})
        inbox = make(world)
        inbox.poll()
        self.assertEqual(len(world.launched), 1)
        self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.CHAT)
        self.assertIn("todos/2/mark_as_done", world.done)
        world.todos = []
        world.owners = {URL: ("frontend-web-v1-7", "w2:p1")}
        world.notes = [note(6), note(7, author="pjhagent"), note(8) | {"body": "/go"}]
        inbox.poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("/go", world.prompts[0])
        self.assertEqual(inbox.state["origins"][URL]["mode"], INBOX.DELIVER)

    def test_failed_launch_does_not_leave_a_half_registered_origin(self) -> None:
        world = FakeWorld([todo()])
        original = world.__call__
        def failing(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if len(argv) >= 3 and argv[1].endswith("start-scheduler.py") and "--launch" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "boom")
            return original(argv, **kw)
        inbox = make(failing)  # type: ignore[arg-type]
        with self.assertRaises(INBOX.InboxError):
            inbox.poll()
        self.assertEqual((inbox.state["origins"], world.done), ({}, []))


    def issue(self, url: str = URL) -> dict[str, Any]:
        return {"web_url": url, "project_id": 10, "iid": 7, "state": "opened", "description": ""}

    def test_followed_issue_reply_forwards_without_mention(self) -> None:
        # #422 回归：用户在 Agent 建的子 issue 里直接回复、没有 @，也要转给负责的调度者。
        world = FakeWorld([], notes=[note(5, created_at="2000-01-01T00:00:00Z"), note(6, author="pjhagent"),
                                     note(7, system=True), note(8, body="MR 已经合并")])
        world.authored = [self.issue()]
        inbox = make(world, {"follow_since": SINCE})
        inbox.poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("note_8", world.prompts[0])
        self.assertIn("本账号参与的 issue 下的回复", world.prompts[0])
        self.assertTrue(any("已收到" in c for c in world.comments))
        inbox.poll()  # 已转交的不重复
        self.assertEqual(len(world.prompts), 1)

    def test_followed_memo_issue_ignores_casual_comment_but_launches_on_bare_go(self) -> None:
        memo_url = "https://git.example/frontend/web-v1/-/issues/97"
        memo_issue = {**self.issue(memo_url), "iid": 97, "labels": ["备忘"]}
        world = FakeWorld([], notes=[note(8, body="下个月再看，先放着")], owners={})
        world.authored = [memo_issue]
        inbox = make(world, {"follow_since": SINCE})
        inbox.poll()
        self.assertEqual(world.launched, [])
        self.assertEqual(world.prompts, [])
        self.assertEqual(world.comments, [])
        self.assertIn(8, inbox.state["forwarded"])

        # 用户后续在该备忘轻单下直接发 /go（无需 @），立刻开工并把标签从「备忘」转为「需求 + 状态:待开始」
        world.notes.append(note(9, body="/go"))
        inbox.poll()
        self.assertEqual(len(world.launched), 1)
        self.assertEqual(inbox.state["origins"][memo_url]["mode"], INBOX.DELIVER)
        self.assertEqual(
            world.label_updates,
            ["projects/10/issues/97?remove_labels=备忘&add_labels=需求,状态:待开始"],
        )

    def test_first_follow_round_only_sets_watermark(self) -> None:
        world = FakeWorld([], notes=[note(8)])
        world.authored = [self.issue()]
        inbox = make(world)
        inbox.poll()
        self.assertEqual((world.prompts, world.issue_queries), ([], []))
        self.assertIn("follow_since", inbox.state)

    def test_followed_failure_holds_watermark(self) -> None:
        world = FakeWorld([], notes=[note(8)], prompt_rc=1)
        world.authored = [self.issue()]
        inbox = make(world, {"follow_since": SINCE})
        inbox.poll()
        self.assertEqual(inbox.state["follow_since"], SINCE)
        world.prompt_rc = 0
        inbox.poll()
        self.assertEqual(sum("body 8" in p for p in world.prompts), 2)  # 第一次被拒，第二次送达
        self.assertNotEqual(inbox.state["follow_since"], SINCE)  # 全部送达后推进到本轮时间

    def test_mentioned_issue_is_followed_afterwards(self) -> None:
        other = "https://git.example/frontend/web-v1/-/issues/9"
        world = FakeWorld([todo("mentioned", url=f"{other}#note_6")], notes=[note(6, body="@pjhagent 看下")],
                          owners={other: ("frontend-web-v1-9", "w1:p1")})
        inbox = make(world, {"follow_since": SINCE})
        inbox.poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("@提及", world.prompts[0])
        self.assertIn(other, inbox.state["followed"])
        self.assertTrue(any("iids[]=7" in q for q in world.issue_queries))
        # 之后这个 issue 里不带 @ 的回复也转交；同一条已转交的 @ 评论不会被重复处理。
        world.todos, world.notes = [], [note(6, body="@pjhagent 看下"), note(10, body="补充一句")]
        world.by_iid = [self.issue(other)]
        inbox.poll()
        self.assertEqual(len(world.prompts), 2)
        self.assertIn("note_10", world.prompts[1])

    def test_origin_issue_is_not_double_polled_as_followed(self) -> None:
        state = {"follow_since": SINCE, "origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                                      "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        world = FakeWorld([], notes=[note(6)])
        world.authored = [self.issue()]
        make(world, state).poll()
        self.assertEqual(len(world.prompts), 1)


def label_event(action: str, name: str, at: str) -> dict[str, Any]:
    return {"action": action, "label": {"name": name}, "created_at": at}


# #481 实际的标签历史（2026-11-13）：两次进出「等你处理」，最后一次之前是「开发中」
EVENTS_481 = [label_event("add", "需求", "2026-11-12T12:41"), label_event("add", "状态:待开始", "2026-11-12T12:41"),
              label_event("add", "状态:等你处理", "2026-11-13T05:29"), label_event("remove", "状态:待开始", "2026-11-13T05:29"),
              label_event("add", "状态:开发中", "2026-11-13T05:32"), label_event("remove", "状态:等你处理", "2026-11-13T05:32"),
              label_event("add", "状态:等你处理", "2026-11-13T05:36"), label_event("remove", "状态:开发中", "2026-11-13T05:36")]


class WaitingLabelTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def origin_state(self) -> dict[str, Any]:
        return {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7, "repo": REPO,
                                  "initiator": "pengjh", "last_note_id": 5}}}

    def test_previous_stage_follows_the_latest_wait(self) -> None:
        self.assertEqual(INBOX.previous_stage(EVENTS_481), "状态:开发中")
        self.assertIsNone(INBOX.previous_stage([label_event("add", "状态:等你处理", "2026-01-01")]))

    def test_user_reply_on_waiting_issue_restores_stage_and_tells_scheduler(self) -> None:
        world = FakeWorld([], notes=[note(6, body="我已经信任了"), note(7, body="还有一句")])
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        make(world, self.origin_state()).poll()
        self.assertEqual(world.label_updates,
                         ["projects/10/issues/7?add_labels=状态:开发中&remove_labels=状态:等你处理"])  # 第二条不再改
        self.assertEqual(len(world.prompts), 2)
        self.assertIn("改回「状态:开发中」", world.prompts[0])
        self.assertIn("仍需要用户处理，改回「状态:等你处理」", world.prompts[0])
        self.assertNotIn("改回「状态:开发中」", world.prompts[1])

    def test_waiting_since_creation_is_left_alone(self) -> None:
        world = FakeWorld([], notes=[note(6)])
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = [label_event("add", "状态:等你处理", "2026-01-01")]
        make(world, self.origin_state()).poll()
        self.assertEqual(world.label_updates, [])
        self.assertEqual(len(world.prompts), 1)

    def test_not_waiting_needs_no_extra_queries(self) -> None:
        world = FakeWorld([], notes=[note(6)])
        world.label_events = EVENTS_481
        make(world, self.origin_state()).poll()
        self.assertEqual(world.label_updates, [])
        self.assertNotIn("改回", world.prompts[0])

    def test_label_update_failure_still_delivers(self) -> None:
        world = FakeWorld([], notes=[note(6)])
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        world.label_update_rc = 1
        make(world, self.origin_state()).poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertNotIn("改回", world.prompts[0])
        self.assertEqual(len(world.comments), 1)  # 回执照发

    def test_status_command_does_not_touch_label(self) -> None:
        world = FakeWorld([], notes=[note(6, body="/status")])
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        make(world, self.origin_state()).poll()
        self.assertEqual(world.label_updates, [])

    def test_mention_on_waiting_issue_uses_todo_labels(self) -> None:
        world = FakeWorld([todo("mentioned", url=f"{URL}#note_6", labels=("状态:等你处理",))], notes=[note(6)])
        world.label_events = EVENTS_481
        make(world).poll()
        self.assertEqual(world.label_updates,
                         ["projects/10/issues/7?add_labels=状态:开发中&remove_labels=状态:等你处理"])

    def test_waiting_confirmation_posts_record_ack_while_question_keeps_normal_receipt(self) -> None:
        # 1. 纯确认（含带 ? 查询参数的 URL 也不算提问）：补留带 hwf-kind:record 的开工存档回执
        world = FakeWorld(
            [],
            notes=[note(6, body="同意，按这个链接做 https://example.com/p?tab=1")],
        )
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        make(world, self.origin_state()).poll()
        self.assertEqual(len(world.comments), 1)
        self.assertIn("已收到确认并开始执行（已切回「状态:开发中」）", world.comments[0])
        self.assertIn("<!-- hwf-kind:record -->", world.comments[0])

        # 2. 带显式问号的追问：保留普通转交回执，避免误标为纯确认
        world_q = FakeWorld([], notes=[note(6, body="顺便问下旧数据兼容吗？")])
        world_q.issue_labels = ["需求", "状态:等你处理"]
        world_q.label_events = EVENTS_481
        make(world_q, self.origin_state()).poll()
        self.assertEqual(len(world_q.comments), 1)
        self.assertNotIn("<!-- hwf-kind:record -->", world_q.comments[0])
        self.assertIn("已收到，已转交目标 issue", world_q.comments[0])

        # 3. 对话模式下的 /go 切回执行态同样带 hwf-kind:record 存档回执
        chat_state = self.origin_state()
        chat_state["origins"][URL]["mode"] = "chat"
        world_go = FakeWorld([], notes=[note(6, body="/go")])
        world_go.issue_labels = ["需求", "状态:等你处理"]
        world_go.label_events = EVENTS_481
        make(world_go, chat_state).poll()
        self.assertEqual(len(world_go.comments), 1)
        self.assertIn("已收到确认，开始跑交付流程", world_go.comments[0])
        self.assertIn("<!-- hwf-kind:record -->", world_go.comments[0])

        # 4. 跨模块核对：该存档回执在 retrospect 不算静默无回复，在 wrapup 不冒充实质最终答复
        spec_r = importlib.util.spec_from_file_location("retrospect_check", Path(__file__).resolve().parents[1] / "scripts/retrospect.py")
        assert spec_r is not None and spec_r.loader is not None
        retro_mod = importlib.util.module_from_spec(spec_r)
        spec_r.loader.exec_module(retro_mod)
        self.assertIsNone(retro_mod.RECEIPT_NOTE_RE.match(world.comments[0]))
        self.assertIsNone(retro_mod.RECEIPT_NOTE_RE.match(world_go.comments[0]))

    def test_bare_go_in_delivery_mode_forwards_when_waiting_user_or_state_todo(self) -> None:
        # 回归：已在交付模式时，处于等待用户拍板/待用户事项下用户回复纯 /go 绝不能被吞掉。
        # 1. 带「状态:等你处理」且有前置阶段标签：恢复阶段、转发给调度者、发确认存档回执。
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.DELIVER
        world = FakeWorld([], notes=[note(6, body="/go")])
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        make(world, state).poll()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("[用户确认]", world.prompts[0])
        self.assertIn("改回「状态:开发中」", world.prompts[0])
        self.assertEqual(
            world.label_updates,
            ["projects/10/issues/7?add_labels=状态:开发中&remove_labels=状态:等你处理"],
        )
        self.assertEqual(len(world.comments), 1)
        self.assertIn("已收到确认，已转交调度者继续推进（已切回「状态:开发中」）", world.comments[0])
        self.assertIn("<!-- hwf-kind:record -->", world.comments[0])
        self.assertNotIn("已经在交付流程中了", world.comments[0])

        # 2. 首次即为「状态:等你处理」（无历史阶段，_resume_stage 返回空串）：依然转发并清理等待标签。
        state_no_prev = self.origin_state()
        state_no_prev["origins"][URL]["mode"] = INBOX.DELIVER
        world_no_prev = FakeWorld([], notes=[note(6, body="/go")])
        world_no_prev.issue_labels = ["需求", "状态:等你处理"]
        world_no_prev.label_events = [label_event("add", "状态:等你处理", "2026-01-01")]
        make(world_no_prev, state_no_prev).poll()
        self.assertEqual(len(world_no_prev.prompts), 1)
        self.assertIn("[用户确认]", world_no_prev.prompts[0])
        self.assertEqual(
            world_no_prev.label_updates,
            ["projects/10/issues/7?remove_labels=状态:等你处理&add_labels=状态:待开始"],
        )
        self.assertIn("已收到确认，已转交调度者继续推进", world_no_prev.comments[0])
        self.assertIn("<!-- hwf-kind:record -->", world_no_prev.comments[0])

        # 3. 无等待标签但本地 STATE.md 写着非空「待用户事项」：即使调度者标 working 也必须转发。
        with tempfile.TemporaryDirectory() as tmp_repo:
            tdir = Path(tmp_repo) / ".hwf/tmp/frontend-web-v1-7"
            tdir.mkdir(parents=True)
            (tdir / "STATE.md").write_text(
                "# frontend-web-v1-7 调度记录\n\n"
                "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 通知模式：免打扰\n"
                "- 当前阶段：测试中\n"
                "- 下一动作：等待用户拍板\n"
                "- 待用户事项：在 issue #7 拍板是否回复 /go 接手修复\n"
                "- 最近用户通知：answer\n"
                "<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            cfg = {**CONFIG, "projects": {"frontend/web-v1": tmp_repo}}
            state_todo = self.origin_state()
            state_todo["origins"][URL]["repo"] = tmp_repo
            state_todo["origins"][URL]["mode"] = INBOX.DELIVER
            world_todo = FakeWorld([], notes=[note(6, body="/go")])
            world_todo.issue_labels = ["需求", "状态:测试中"]
            INBOX.Inbox(cfg, state_todo, run=world_todo).poll()
            self.assertEqual(len(world_todo.prompts), 1)
            self.assertIn("[用户确认]", world_todo.prompts[0])
            self.assertIn("已收到确认，已转交调度者继续推进", world_todo.comments[0])
            self.assertIn("<!-- hwf-kind:record -->", world_todo.comments[0])

    def test_bare_go_in_delivery_mode_wakes_offline_or_idle_scheduler_but_respects_busy(self) -> None:
        # 1. 调度者已离线：纯 /go 必须重新拉起交付调度者，不能只回「已经在交付流程中了」。
        state_off = self.origin_state()
        state_off["origins"][URL]["mode"] = INBOX.DELIVER
        world_off = FakeWorld([], notes=[note(6, body="/go")], owners={URL: ("frontend-web-v1-7", None)})
        make(world_off, state_off).poll()
        self.assertEqual(len(world_off.launched), 1)
        self.assertFalse(world_off.launched[0].startswith(INBOX.CHAT_TAG))
        self.assertIn("[接续]", world_off.launched[0])
        self.assertNotIn("已经在交付流程中了", world_off.comments[0])

        # 2. 调度者在线空闲且无后台活动/无等子单：纯 /go 必须转发唤醒。
        state_idle = self.origin_state()
        state_idle["origins"][URL]["mode"] = INBOX.DELIVER
        world_idle = FakeWorld([], notes=[note(6, body="/go")])
        world_idle.agent_status = "idle"
        make(world_idle, state_idle).poll()
        self.assertEqual(len(world_idle.prompts), 1)
        self.assertIn("[用户确认]", world_idle.prompts[0])
        self.assertIn("已转交目标 issue", world_idle.comments[0])

        # 3. 反例：调度者虽 idle 但仍有后台活动锁（如 dev-review-loop / 子成员）或在等子单：不打断。
        state_busy = self.origin_state()
        state_busy["origins"][URL]["mode"] = INBOX.DELIVER
        world_busy = FakeWorld([], notes=[note(6, body="/go")])
        world_busy.agent_status = "idle"
        with patch.object(INBOX, "_blocking", return_value="active-loop:dev-review-loop"):
            make(world_busy, state_busy).poll()
        self.assertEqual(world_busy.prompts, [])
        self.assertIn("这个 issue 已经在交付流程中了", world_busy.comments[0])

        state_sub = self.origin_state()
        state_sub["origins"][URL]["mode"] = INBOX.DELIVER
        world_sub = FakeWorld([], notes=[note(6, body="/go")])
        world_sub.agent_status = "idle"
        with patch.object(INBOX, "parent_subtask_wait", return_value={"waiting": True, "summary": "等待子单"}):
            make(world_sub, state_sub).poll()
        self.assertEqual(world_sub.prompts, [])
        self.assertIn("这个 issue 已经在交付流程中了", world_sub.comments[0])

        # 4. 通过 @提及 触发交付中等待态 /go：已切回前置阶段后不再被旧 where["labels"] 误覆盖。
        state_m = self.origin_state()
        state_m["origins"][URL]["mode"] = INBOX.DELIVER
        t_m = todo("mentioned", url=f"{URL}#note_6", labels=("需求", "状态:等你处理"))
        world_m = FakeWorld([t_m], notes=[note(6, body="@pjhagent /go")])
        world_m.issue_labels = ["需求", "状态:等你处理"]
        world_m.label_events = EVENTS_481
        make(world_m, state_m).poll()
        self.assertEqual(len(world_m.prompts), 1)
        self.assertEqual(
            world_m.label_updates,
            ["projects/10/issues/7?add_labels=状态:开发中&remove_labels=状态:等你处理"],
        )
        self.assertIn("已收到确认，已转交调度者继续推进（已切回「状态:开发中」）", world_m.comments[0])

    def test_deliver_mode_go_retries_cleanly_after_prompt_failure_without_dropping_waiting_flag(self) -> None:
        # 1. 带「状态:等你处理」的纯 /go 首轮投递失败（即使标签已先切回）：不推进水位，次轮重试仍照常转发。
        state = self.origin_state()
        state["origins"][URL]["mode"] = INBOX.DELIVER
        world = FakeWorld([], notes=[note(6, body="/go")], prompt_rc=1)
        world.issue_labels = ["需求", "状态:等你处理"]
        world.label_events = EVENTS_481
        inbox = make(world, state)
        inbox.poll()
        self.assertEqual(state["origins"][URL]["last_note_id"], 5)
        self.assertEqual(world.comments, [])
        self.assertEqual(state["origins"][URL].get("waiting_go_note_id"), 6)

        world.prompt_rc = 0
        inbox.poll()
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        self.assertNotIn("waiting_go_note_id", state["origins"][URL])
        self.assertEqual(len(world.prompts), 2)
        self.assertEqual(len(world.comments), 1)
        self.assertIn("已收到确认，已转交调度者继续推进", world.comments[0])
        self.assertIn("<!-- hwf-kind:record -->", world.comments[0])

        # 2. 带模式切换/补充的 /go 投递失败同样不得静默吞掉。
        state2 = self.origin_state()
        state2["origins"][URL]["mode"] = INBOX.DELIVER
        world2 = FakeWorld([], notes=[note(6, body="/go 极简")], prompt_rc=1)
        inbox2 = make(world2, state2)
        inbox2.poll()
        self.assertEqual(state2["origins"][URL]["last_note_id"], 5)
        self.assertEqual(world2.comments, [])

        world2.prompt_rc = 0
        inbox2.poll()
        self.assertEqual(state2["origins"][URL]["last_note_id"], 6)
        self.assertEqual(len(world2.comments), 1)
        self.assertIn("补充已转交", world2.comments[0])


class ProtocolChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        rows = [type("Row", (), {"scheduler": "delivery-scheduler-a"})(), type("Row", (), {"scheduler": ""})()]
        fake_fs = type("FS", (), {"active_rows": staticmethod(lambda repo: rows)})
        fs_patcher = patch.object(INBOX, "find_scheduler_module", lambda: fake_fs)
        fs_patcher.start()
        self.addCleanup(fs_patcher.stop)

    def world(self, rev: str) -> FakeWorld:
        world = FakeWorld([])
        inner = world.__call__
        agents = [{"name": "delivery-scheduler-a", "pane_id": "w1:p1"}, {"name": "delivery-scheduler-idle", "pane_id": "w1:p9"},
                  {"name": "i1-dev", "pane_id": "w1:p2"}]

        def call(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "git":
                return subprocess.CompletedProcess(argv, 0, rev + "\n", "")
            hc_res = _hc_list_get_reply(argv, agents)
            if hc_res is not None:
                return hc_res
            return inner(argv, **kw)
        world.call = call  # type: ignore[attr-defined]
        return world

    def run_round(self, world: FakeWorld, state: dict[str, Any]) -> None:
        INBOX.Inbox(CONFIG, state, run=world.call).poll()  # type: ignore[attr-defined]

    def test_first_run_only_records_revision(self) -> None:
        state: dict[str, Any] = {}
        world = self.world("aaaa1111")
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "aaaa1111")
        self.assertEqual(world.prompts, [])

    def test_new_revision_notifies_busy_schedulers_once(self) -> None:
        state: dict[str, Any] = {"protocol_rev": "aaaa1111"}
        world = self.world("bbbb2222")
        self.run_round(world, state)
        self.assertEqual(world.prompt_panes, ["w1:p1"])  # 没有未收尾交付的调度者不打扰
        command = next(part for part in world.prompts[0].split("`") if part.startswith("git "))
        self.assertEqual(
            shlex.split(command)[3:],
            ["diff", "aaaa1111", "bbbb2222", "--", "PROTOCOL.md", "protocol/", "skills/", "roles.yaml", "herdr/"],
        )
        self.run_round(world, state)
        self.assertEqual(len(world.prompts), 1)

    def test_topic_only_commit_notifies_and_unrelated_commit_does_not(self) -> None:
        # 真正的 Git 历史验证路径范围，避免假执行器无论查哪个文件都返回同一个版本。
        with tempfile.TemporaryDirectory(prefix="hwf-protocol-") as directory:
            root = Path(directory)

            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", directory, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "--quiet")
            git("config", "user.name", "Protocol Test")
            git("config", "user.email", "protocol-test@example.invalid")
            git("config", "commit.gpgsign", "false")
            git("config", "core.hooksPath", "/dev/null")
            (root / "PROTOCOL.md").write_text("Protocol entry\n")
            (root / "protocol").mkdir()
            topic = root / "protocol/communication.md"
            topic.write_text("Original notification rules\n")
            git("add", ".")
            git("commit", "--quiet", "-m", "Initial protocol")
            old = git("rev-parse", "HEAD")
            state: dict[str, Any] = {"protocol_rev": old}
            world = self.world("")
            original_call = world.call

            def call(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                if argv[0] == "git":
                    return subprocess.run(argv, capture_output=True, text=True)
                return original_call(argv, **kw)

            world.call = call
            topic.write_text("Updated notification rules\n")
            git("add", "protocol/")
            git("commit", "--quiet", "-m", "Update topic only")
            revised = git("rev-parse", "HEAD")
            with patch.object(INBOX, "HWF_HOME", root):
                self.run_round(world, state)
                self.assertEqual(state["protocol_rev"], revised)
                self.assertEqual(world.prompt_panes, ["w1:p1"])
                command = next(part for part in world.prompts[0].split("`") if part.startswith("git "))
                diff = git(*shlex.split(command)[3:])
                self.assertIn("+Updated notification rules", diff)
                self.run_round(world, state)
                (root / "unrelated.txt").write_text("Not a protocol change\n")
                git("add", "unrelated.txt")
                git("commit", "--quiet", "-m", "Unrelated change")
                self.run_round(world, state)
                self.assertEqual(state["protocol_rev"], revised)
                self.assertEqual(len(world.prompts), 1)
                (root / "skills/demo").mkdir(parents=True)
                (root / "skills/demo/SKILL.md").write_text("Skill rules\n")
                git("add", "skills/")
                git("commit", "--quiet", "-m", "Skill only")
                self.run_round(world, state)
                (root / "herdr").mkdir(parents=True)
                (root / "herdr/config.yaml").write_text("profiles: {}\n")
                git("add", "herdr/")
                git("commit", "--quiet", "-m", "Role config only")
                self.run_round(world, state)
                (root / "roles.yaml").write_text("default_profile: scheduler\nteam: {}\nservices: {}\n")
                git("add", "roles.yaml")
                git("commit", "--quiet", "-m", "Unified roles only")
                self.run_round(world, state)
            self.assertEqual(state["protocol_rev"], git("rev-parse", "HEAD"))
            self.assertEqual(len(world.prompts), 4)

    def test_failed_notice_keeps_old_revision_for_retry(self) -> None:
        state: dict[str, Any] = {"protocol_rev": "aaaa1111"}
        world = self.world("bbbb2222")
        world.prompt_rc = 1
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "aaaa1111")
        world.prompt_rc = 0
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "bbbb2222")
        self.assertEqual(world.prompt_panes, ["w1:p1", "w1:p1"])
        self.run_round(world, state)
        self.assertEqual(len(world.prompts), 2)

    def test_scheduler_query_failure_keeps_old_revision_for_retry(self) -> None:
        state: dict[str, Any] = {"protocol_rev": "aaaa1111"}
        world = self.world("bbbb2222")
        original_call = world.call

        def call(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(argv, 1, "", "Agent list unavailable")
            return original_call(argv, **kw)

        world.call = call
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "aaaa1111")
        self.assertEqual(world.prompts, [])
        world.call = original_call
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "bbbb2222")
        self.assertEqual(world.prompt_panes, ["w1:p1"])

    def test_find_scheduler_module_really_loads(self) -> None:
        with patch.object(INBOX, "_FIND_SCHEDULER", None):
            fs = INBOX.Inbox.__init__.__globals__["find_scheduler_module"]()
        self.assertTrue(callable(fs.active_rows))

    def test_unknown_revision_changes_nothing(self) -> None:
        state: dict[str, Any] = {"protocol_rev": "aaaa1111"}
        world = self.world("")
        self.run_round(world, state)
        self.assertEqual(state["protocol_rev"], "aaaa1111")
        self.assertEqual(world.prompts, [])


if __name__ == "__main__":
    unittest.main()


# 2026-11-03 #452 调度者实际卡住的 omp 提问框（herdr agent read --source visible 截取）。
OMP_ASK = """
 ⎋ Asking how to unblock arch
╭─ Ask ─────────────────────────────────────────────────────────────╮
│ Claude Code 登录失效，arch 起不来。怎么继续？                       │
├───────────────────────────────────────────────────────────────────┤
│ ❯ ○ 我去 /login，完成后你重派 arch (Recommended)                   │
│       你在任意终端执行 claude → 输入 /login 完成登录，回一句「好了」。 │
│   ○ 换 omp + devin/claude-opus-5-5 顶上                            │
│       我立刻用 omp 执行体起一个分析会话，不用你动终端。              │
│   ○ 按额度降级用 jc-gpt/gpt-6-astra                                 │
│       用 jc-gpt/gpt-6-astra + thinking medium 起新的独立会话。       │
│   ○ Other (type your own)                                          │
├───────────────────────────────────────────────────────────────────┤
│ ⏎ select · n note · ↑/↓ move · ⎋ cancel · ⌥H hide                  │
╰───────────────────────────────────────────────────────────────────╯
"""

CLAUDE_PERMISSION = """
⏺ Bash(rm -rf build)
╭──────────────────────────────────────────╮
│ Bash command                             │
│                                          │
│   rm -rf build                           │
│                                          │
│ Do you want to proceed?                  │
│   1. Yes                                 │
│ ❯ 2. Yes, and don't ask again            │
│   3. No, and tell Claude what to do differently (esc) │
╰──────────────────────────────────────────╯
"""


class ParseDialogTest(unittest.TestCase):
    def test_omp_ask_box(self) -> None:
        dialog = INBOX.parse_dialog(OMP_ASK)
        assert dialog is not None
        self.assertEqual(dialog["question"], "Claude Code 登录失效，arch 起不来。怎么继续？")
        self.assertEqual([o["label"] for o in dialog["options"]][:2],
                         ["我去 /login，完成后你重派 arch (Recommended)", "换 omp + devin/claude-opus-5-5 顶上"])
        self.assertIn("回一句「好了」", dialog["options"][0]["detail"])
        self.assertEqual([o["typing"] for o in dialog["options"]], [False, False, False, True])
        self.assertEqual(dialog["cursor"], 0)

    def test_claude_numbered_prompt_tracks_cursor(self) -> None:
        dialog = INBOX.parse_dialog(CLAUDE_PERMISSION)
        assert dialog is not None
        self.assertEqual(dialog["question"], "Do you want to proceed?")
        self.assertEqual(len(dialog["options"]), 3)
        self.assertEqual(dialog["cursor"], 1)
        self.assertTrue(dialog["options"][2]["typing"])

    def test_unreadable_screens_are_left_to_the_user(self) -> None:
        self.assertIsNone(INBOX.parse_dialog("just some output\n"))
        self.assertIsNone(INBOX.parse_dialog("Pick one\n❯ ○ only option\n"))
        self.assertIsNone(INBOX.parse_dialog("Pick\n1. a\n3. b\n"))
        self.assertIsNone(INBOX.parse_dialog("Pick\n❯ 1. [ ] a\n  2. [x] b\n"))


class RemoteChoiceTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = {"origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7,
                                        "repo": REPO, "initiator": "pengjh", "last_note_id": 5}}}
        self.world = FakeWorld([], notes=[note(5)])
        self.world.agent_status = "blocked"
        self.world.screen = OMP_ASK
        self.inbox = make(self.world, self.state)
        self.inbox.sleep = lambda _: None

    def reply(self, note_id: int, body: str, author: str = "pengjh") -> None:
        self.world.notes.append(note(note_id, author=author, body=body))
        self.inbox.poll()

    def test_blocked_dialog_is_posted_with_numbered_options_once(self) -> None:
        self.inbox.poll()
        self.inbox.poll()
        self.assertEqual(len(self.world.comments), 1)
        posted = self.world.comments[0]
        self.assertIn("@pengjh", posted)
        self.assertIn("1. 我去 /login", posted)
        self.assertIn("4. Other (type your own)（要打字，只能到电脑上选）", posted)

    def test_number_reply_from_feishu_presses_keys_and_reports(self) -> None:
        self.inbox.poll()
        self.reply(6, "3\n\n_（来自飞书）_")
        self.assertEqual(self.world.keys, [["down", "down", "enter"]])
        self.assertEqual(self.world.prompts, [])  # 数字是作答，不转交调度者
        self.assertIn("已替你选了第 3 项", self.world.comments[-1])
        self.assertNotIn("blocked_dialog", self.state["origins"][URL])
        self.assertEqual(self.state["origins"][URL]["last_note_id"], 6)

    def test_first_option_is_just_enter_and_words_are_accepted(self) -> None:
        self.inbox.poll()
        self.reply(6, "选 1")
        self.assertEqual(self.world.keys, [["enter"]])

    def test_changed_dialog_is_not_answered(self) -> None:
        self.inbox.poll()
        self.world.screen = OMP_ASK.replace("怎么继续？", "要重试吗？")
        self.reply(6, "1")
        self.assertEqual(self.world.keys, [])
        self.assertIn("题目已经换了", self.world.comments[-1])
        self.assertIn("要重试吗？", self.world.comments[-1])
        self.reply(7, "2")  # 按新题目作答
        self.assertEqual(self.world.keys, [["down", "enter"]])

    def test_typing_option_and_out_of_range_are_refused(self) -> None:
        self.inbox.poll()
        self.reply(6, "4")
        self.reply(7, "9")
        self.assertEqual(self.world.keys, [])
        self.assertIn("要打字回答", self.world.comments[-2])
        self.assertIn("没有第 9 项", self.world.comments[-1])

    def test_still_blocked_on_same_question_is_reported(self) -> None:
        self.world.after_keys = None
        self.inbox.poll()
        self.reply(6, "2")
        self.assertIn("可能没生效", self.world.comments[-1])

    def test_number_after_scheduler_moved_on_presses_nothing(self) -> None:
        self.inbox.poll()
        self.world.agent_status = "working"
        self.world.notes.append(note(6, body="1"))
        self.inbox.handle_note(URL, REPO, self.world.notes[-1], self.state["origins"][URL])
        self.assertEqual(self.world.keys, [])
        self.assertIn("已经不在选择界面", self.world.comments[-1])

    def test_unreadable_blocked_screen_keeps_old_reminder(self) -> None:
        self.world.screen = "Allow tool? weird ui"
        self.inbox.poll()
        self.reply(6, "1")
        self.assertEqual(self.world.keys, [])
        self.assertIn("请到电脑上打开它的窗口处理", self.world.comments[0])


class LoadConfigTest(unittest.TestCase):
    """入库配置 + 本机配置合并：只盯两边都有的项目，本机可覆盖其余键，旧格式照常可用。"""

    def setUp(self) -> None:
        import tempfile
        self.dir = Path(tempfile.mkdtemp(prefix="hwf-inbox-cfg-"))
        self.shared, self.local = self.dir / "shared.json", self.dir / "local.json"

    def load(self, shared, local=None):
        self.shared.write_text(json.dumps(shared))
        if local is not None:
            self.local.write_text(json.dumps(local))
        return INBOX.load_config(self.shared, self.local)

    def test_merges_and_skips_projects_without_local_path(self) -> None:
        cfg = self.load({"host": "h", "allowed_users": ["u"], "label": "l", "projects": ["a/b", "c/d"]},
                        {"projects": {"a/b": "/r/ab", "x/y": "/r/xy"}, "allowed_users": ["v"]})
        self.assertEqual(cfg["projects"], {"a/b": "/r/ab"})
        self.assertEqual(cfg["allowed_users"], ["v"])
        self.assertEqual(cfg["host"], "h")

    def test_old_single_file_format_still_works(self) -> None:
        cfg = self.load({"host": "h", "allowed_users": ["u"], "label": "l", "projects": {"a/b": "/r/ab"}})
        self.assertEqual(cfg["projects"], {"a/b": "/r/ab"})

    def test_missing_shared_config_returns_none(self) -> None:
        self.assertIsNone(INBOX.load_config(self.dir / "nope.json", self.local))


class HotReloadTest(unittest.TestCase):
    def test_detects_valid_script_change_and_skips_syntax_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-inbox-reload-") as tmp:
            root = Path(tmp)
            s1 = root / "gitlab-inbox.py"
            s2 = root / "find-scheduler.py"
            s1.write_text("x = 1\n", encoding="utf-8")
            s2.write_text("y = 2\n", encoding="utf-8")
            paths = (s1, s2)
            base = INBOX.snapshot_mtimes(paths)
            self.assertEqual(INBOX.reloadable_changes(base, paths), [])

            # 语法错误的中间态不触发重载，避免常驻进程重启后直接崩溃。
            s1.write_text("def broken(:\n", encoding="utf-8")
            os_utime_ns = base[s1] + 1_000_000
            import os
            os.utime(s1, ns=(os_utime_ns, os_utime_ns))
            self.assertEqual(INBOX.reloadable_changes(base, paths), [])

            # 写入合法代码后触发重载。
            s1.write_text("x = 3\n", encoding="utf-8")
            os.utime(s1, ns=(os_utime_ns + 2_000_000, os_utime_ns + 2_000_000))
            self.assertEqual(INBOX.reloadable_changes(base, paths), [s1])

    def test_skips_reload_when_entry_symbol_or_import_broken_and_recovers(self) -> None:
        import os
        with tempfile.TemporaryDirectory(prefix="hwf-inbox-verify-") as tmp:
            root = Path(tmp)
            pkg = root / "hwf_core"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("VAL = 1\n", encoding="utf-8")
            sub = pkg / "sub.py"
            sub.write_text("from . import VAL\nX = VAL\n", encoding="utf-8")
            gi = root / "gitlab-inbox.py"
            gi.write_text(
                "from hwf_core.sub import X\n"
                "class Inbox:\n"
                "    def poll(self): return X\n"
                "def main(): return 0\n",
                encoding="utf-8",
            )
            paths = (gi, sub)
            verify = ((gi, ("Inbox.poll", "main")),)
            base = INBOX.snapshot_mtimes(paths)
            logs: list[str] = []

            # 1. 语法合法但缺少 Inbox.poll（复现编辑中途保存的半成品）→ 拦下并记录日志。
            gi.write_text("class Inbox:\n    pass\ndef main(): return 0\n", encoding="utf-8")
            t1 = base[gi] + 1_000_000
            os.utime(gi, ns=(t1, t1))
            with patch.object(INBOX, "log", side_effect=logs.append):
                self.assertEqual(INBOX.reloadable_changes(base, paths, verify=verify), [])
            self.assertTrue(any("Inbox" in msg and "poll" in msg for msg in logs), logs)

            # 2. 依赖包内子模块改坏（语法合法但导入报 ImportError）→ 同样拦下。
            gi.write_text(
                "from hwf_core.sub import X\n"
                "class Inbox:\n"
                "    def poll(self): return X\n"
                "def main(): return 0\n",
                encoding="utf-8",
            )
            sub.write_text("from . import MISSING_SYM\nX = MISSING_SYM\n", encoding="utf-8")
            t2 = t1 + 2_000_000
            os.utime(gi, ns=(t2, t2))
            os.utime(sub, ns=(t2, t2))
            logs.clear()
            with patch.object(INBOX, "log", side_effect=logs.append):
                self.assertEqual(INBOX.reloadable_changes(base, paths, verify=verify), [])
            self.assertTrue(any("ImportError" in msg for msg in logs), logs)

            # 3. 恢复合法实现后（沿用原 base），自动放行热重载。
            sub.write_text("from . import VAL\nX = VAL + 1\n", encoding="utf-8")
            t3 = t2 + 2_000_000
            os.utime(sub, ns=(t3, t3))
            self.assertEqual(INBOX.reloadable_changes(base, paths, verify=verify), [gi, sub])

    def test_skips_reload_when_file_changes_during_verification(self) -> None:
        import os
        with tempfile.TemporaryDirectory(prefix="hwf-inbox-race-") as tmp:
            root = Path(tmp)
            gi = root / "gitlab-inbox.py"
            gi.write_text("class Inbox:\n    def poll(self): return 1\n", encoding="utf-8")
            paths = (gi,)
            base = INBOX.snapshot_mtimes(paths)
            gi.write_text("class Inbox:\n    def poll(self): return 2\n", encoding="utf-8")
            t1 = base[gi] + 1_000_000
            os.utime(gi, ns=(t1, t1))

            from hwf_core import io as core_io
            orig_verify = core_io.verify_reload_targets

            def mutate_during_probe(*args, **kwargs):
                res = orig_verify(*args, **kwargs)
                gi.write_text("class Inbox:\n    def poll(self): return 3\n", encoding="utf-8")
                os.utime(gi, ns=(t1 + 2_000_000, t1 + 2_000_000))
                return res

            logs: list[str] = []
            with patch.object(core_io, "verify_reload_targets", side_effect=mutate_during_probe), \
                 patch.object(INBOX, "log", side_effect=logs.append):
                self.assertEqual(INBOX.reloadable_changes(base, paths, verify=((gi, ("Inbox.poll",)),)), [])
            self.assertTrue(any("changed during verification" in msg for msg in logs), logs)

    def test_real_reload_targets_pass_verification(self) -> None:
        from hwf_core.io import verify_reload_targets
        self.assertIsNone(verify_reload_targets(INBOX.reload_targets()))


class ClosedChatOriginAndBackoffTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-close-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_chat_mode_closed_origin_prompts_silent_wrapup_and_clears_stage_labels(self) -> None:
        state = {
            "origins": {
                URL: {
                    "project": "frontend/web-v1",
                    "project_id": 10,
                    "iid": 7,
                    "repo": REPO,
                    "initiator": "pengjh",
                    "mode": INBOX.CHAT,
                    "last_note_id": 5,
                }
            }
        }
        world = FakeWorld([], notes=[note(5)])
        world.issue_state = "closed"
        world.issue_labels = ["需求", "状态:待开始", "状态:等你处理", "herdr-auto"]
        make(world, state).poll()
        self.assertNotIn(URL, state["origins"])
        self.assertEqual(world.label_updates, ["projects/10/issues/7?remove_labels=状态:待开始,状态:等你处理"])
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("cancelled（对话模式未开工，用户已关闭 issue）", world.prompts[0])
        self.assertIn("禁止在 issue 发追问评论", world.prompts[0])

    def test_deliver_mode_closed_origin_still_checks_evidence_and_clears_stage_labels(self) -> None:
        state = {
            "origins": {
                URL: {
                    "project": "frontend/web-v1",
                    "project_id": 10,
                    "iid": 7,
                    "repo": REPO,
                    "initiator": "pengjh",
                    "mode": INBOX.DELIVER,
                    "last_note_id": 5,
                }
            }
        }
        world = FakeWorld([], notes=[note(5)])
        world.issue_state = "closed"
        world.issue_labels = ["状态:待上线", "herdr-auto"]
        make(world, state).poll()
        self.assertEqual(world.label_updates, ["projects/10/issues/7?remove_labels=状态:待上线"])
        self.assertIn("请用户重开继续或明确取消", world.prompts[0])
        self.assertIn("门槛 4", world.prompts[0])
        self.assertNotIn("§9", world.prompts[0])

    def test_closed_origin_skips_prompt_when_index_already_terminal(self) -> None:
        # #518 回归：wrapup.py 正常关单并把 INDEX 置为终态后，收件箱只清残留标签并迁入 closed_origins，不再重复唤醒调度者。
        for terminal in (
            "closed（已合入 main !2354 @ 14a9b75b70，按发起人授权关闭）",
            "delivered（已上线）",
            "done",
            "cancelled（用户取消）",
        ):
            with self.subTest(terminal=terminal):
                state = {
                    "origins": {
                        URL: {
                            "project": "frontend/web-v1",
                            "project_id": 10,
                            "iid": 7,
                            "repo": REPO,
                            "initiator": "pengjh",
                            "mode": INBOX.CHAT,
                            "last_note_id": 5,
                        }
                    }
                }
                world = FakeWorld([], notes=[note(5)])
                world.issue_state = "closed"
                world.issue_labels = ["状态:待上线", "herdr-auto"]
                world.index_status = terminal
                make(world, state).poll()
                self.assertNotIn(URL, state["origins"])
                self.assertIn(URL, state["closed_origins"])
                self.assertEqual(world.label_updates, ["projects/10/issues/7?remove_labels=状态:待上线"])
                self.assertEqual(world.prompts, [])

    def test_chat_origin_syncs_to_deliver_from_local_state_on_poll_and_close(self) -> None:
        # 调度者已在 STATE.md 切入交付流程但收件箱 mode 仍停留在 CHAT：轮询自动同步为 DELIVER，
        # 后续评论与未收尾关单均按交付模式处理，不再错贴对话模式取消指令。
        with tempfile.TemporaryDirectory(prefix="hwf-inbox-sync-repo-") as repo_tmp:
            task_dir = Path(repo_tmp) / ".hwf/tmp/frontend-web-v1-7"
            task_dir.mkdir(parents=True)
            (task_dir / "STATE.md").write_text(
                "# frontend-web-v1-7\n\n"
                "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 通知模式：免打扰\n"
                "- 当前阶段：开发中（已确认验收卡）\n"
                "- 下一动作：等待 dev 提交\n"
                "- 待用户事项：无\n"
                "- 最近用户通知：无\n"
                "<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            state = {
                "origins": {
                    URL: {
                        "project": "frontend/web-v1",
                        "project_id": 10,
                        "iid": 7,
                        "repo": repo_tmp,
                        "initiator": "pengjh",
                        "mode": INBOX.CHAT,
                        "last_note_id": 5,
                    }
                }
            }
            world = FakeWorld([], notes=[note(5), note(6, body="可以继续推进")])
            world.issue_state = "opened"
            make(world, state).poll()
            self.assertEqual(state["origins"][URL]["mode"], INBOX.DELIVER)
            self.assertEqual(len(world.prompts), 1)
            self.assertIn("交付模式", world.prompts[0])
            self.assertNotIn("对话模式", world.prompts[0])

            # 未跑 wrapup（INDEX 仍 in-progress）时用户手动关单，也按交付模式核验而非对话静默取消
            state["origins"][URL]["mode"] = INBOX.CHAT
            world.prompts.clear()
            world.issue_state = "closed"
            make(world, state).poll()
            self.assertEqual(len(world.prompts), 1)
            self.assertIn("请用户重开继续或明确取消", world.prompts[0])
            self.assertNotIn("对话模式未开工", world.prompts[0])

            # 反例：STATE 仍在「验收卡待用户确认（未开工）」时绝不误切换成交付模式
            (task_dir / "STATE.md").write_text(
                "# frontend-web-v1-7\n\n"
                "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 通知模式：免打扰\n"
                "- 当前阶段：验收卡待用户确认（未开工）\n"
                "- 下一动作：等待用户确认\n"
                "- 待用户事项：确认验收卡\n"
                "- 最近用户通知：无\n"
                "<!-- /hwf:top -->\n",
                encoding="utf-8",
            )
            self.assertFalse(INBOX.task_in_delivery_mode(repo_tmp, "frontend-web-v1-7"))

    def test_backoff_and_failure_suppression_recover_cleanly(self) -> None:
        self.assertEqual(INBOX.compute_poll_backoff(60, 0), 60)
        self.assertEqual(INBOX.compute_poll_backoff(60, 1), 60)
        self.assertEqual(INBOX.compute_poll_backoff(60, 2), 120)
        self.assertEqual(INBOX.compute_poll_backoff(60, 3), 240)
        self.assertEqual(INBOX.compute_poll_backoff(60, 4), 300)
        self.assertEqual(INBOX.compute_poll_backoff(60, 12), 300)

        tracker = INBOX.PollFailureTracker(heartbeat_every=3)
        self.assertEqual(tracker.record_failure(RuntimeError("TLS handshake timeout")), "poll failed: TLS handshake timeout")
        self.assertIsNone(tracker.record_failure(RuntimeError("TLS handshake timeout")))
        hb = tracker.record_failure(RuntimeError("TLS handshake timeout"))
        self.assertIsNotNone(hb)
        assert hb is not None
        self.assertIn("3 consecutive rounds", hb)
        # 错误原因变化时立即输出，不等下一次心跳周期
        changed = tracker.record_failure(RuntimeError("502 Bad Gateway"))
        self.assertEqual(changed, "poll failed: 502 Bad Gateway")
        recovered = tracker.record_success()
        self.assertEqual(recovered, "poll recovered after 4 consecutive failure(s)")
        self.assertEqual(tracker.consecutive_failures, 0)
        self.assertIsNone(tracker.record_success())


class FakeInboxJev:
    def __init__(self, go_prob: float = 0.0, flow: str = "standard", flow_prob: float = 0.92, fail: bool = False) -> None:
        self.go_prob = go_prob
        self.flow = flow
        self.flow_prob = flow_prob
        self.fail = fail
        self.calls = 0
        self.last_state: Any = None

    def decide(self, *, state: Any = None, questions: Any = None, **_: Any) -> Any:
        self.calls += 1
        self.last_state = state
        if self.fail:
            raise INBOX.JC.JevUnavailableError("offline")
        other = round(1.0 - self.flow_prob, 4)
        if self.flow == "standard":
            probs = {"standard": self.flow_prob, "debug": other, "minimal": 0.0}
        elif self.flow == "minimal":
            probs = {"standard": other, "debug": 0.0, "minimal": self.flow_prob}
        else:
            probs = {"standard": other, "debug": self.flow_prob, "minimal": 0.0}
        return INBOX.JC.JevResult.from_payload({
            "model": "jev-1.14.0",
            "answers": {
                "go_authorized": {"type": "noul", "noul": self.go_prob},
                "flow": {"type": "choice", "choice": self.flow, "confidence": 0.90, "probabilities": probs},
            },
        })


class NaturalGoTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="hwf-inbox-jev-")
        patcher = patch.object(INBOX, "STATE_PATH", Path(tmp) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _chat_state(self) -> dict[str, Any]:
        return {
            "origins": {
                URL: {
                    "project": "frontend/web-v1",
                    "project_id": 10,
                    "iid": 7,
                    "repo": REPO,
                    "initiator": "pengjh",
                    "mode": INBOX.CHAT,
                    "last_note_id": 5,
                }
            }
        }

    def test_watched_scripts_includes_jev_client(self) -> None:
        paths = INBOX.watched_scripts()
        names = {p.name for p in paths}
        self.assertIn("jev_client.py", names)
        self.assertIn("gitlab-inbox.py", names)
        self.assertIn("io.py", names)
        self.assertIn("state_docs.py", names)

    def test_high_confidence_natural_go_switches_chat_to_deliver_and_preserves_full_text(self) -> None:
        # 自然语言开工已收口到带上下文的主模型/调度者，收件箱不再用 Jev 概率脚本擅自切 DELIVER，原文透传给调度者
        state = self._chat_state()
        world = FakeWorld([], notes=[note(5), note(6, body="方案没问题，按这个开始写代码交付吧")])
        jev = FakeInboxJev(go_prob=0.95, flow="standard")
        INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
        self.assertEqual(jev.calls, 0)
        self.assertEqual(state["origins"][URL]["mode"], INBOX.CHAT)
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("方案没问题，按这个开始写代码交付吧", world.prompts[0])

    def test_natural_debug_go_switches_to_debug_flow(self) -> None:
        # 非显式命令不走 Jev 概率切流，原话透传；显式 /go debug 才由收件箱确定性切 debug
        state = self._chat_state()
        world = FakeWorld([], notes=[note(5), note(6, body="直接按 debug 模式把这个线上小 bug 修掉")])
        jev = FakeInboxJev(go_prob=0.94, flow="debug", flow_prob=0.91)
        INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
        self.assertEqual(jev.calls, 0)
        self.assertEqual(state["origins"][URL]["mode"], INBOX.CHAT)
        self.assertIn("直接按 debug 模式把这个线上小 bug 修掉", world.prompts[0])

    def test_natural_minimal_go_switches_to_minimal_flow(self) -> None:
        state = self._chat_state()
        world = FakeWorld([], notes=[note(5), note(6, body="按极简模式直接推进吧")])
        jev = FakeInboxJev(go_prob=0.95, flow="minimal", flow_prob=0.92)
        INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
        self.assertEqual(jev.calls, 0)
        self.assertEqual(state["origins"][URL]["mode"], INBOX.CHAT)
        self.assertIn("按极简模式直接推进吧", world.prompts[0])

    def test_discussion_or_jev_unavailable_stays_in_chat_mode(self) -> None:
        for name, jev in (
            ("below_threshold", FakeInboxJev(go_prob=0.65, flow="standard")),
            ("unavailable", FakeInboxJev(fail=True)),
        ):
            with self.subTest(name):
                state = self._chat_state()
                world = FakeWorld([], notes=[note(5), note(6, body="如果改成异步会不会丢消息？先评估下")])
                INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
                self.assertEqual(state["origins"][URL]["mode"], INBOX.CHAT)
                self.assertEqual(len(world.prompts), 1)
                self.assertNotIn("从对话模式切换到交付流程", world.prompts[0])

    def test_deliver_mode_never_queries_jev(self) -> None:
        state = self._chat_state()
        state["origins"][URL]["mode"] = INBOX.DELIVER
        world = FakeWorld([], notes=[note(5), note(6, body="顺便补一条边界用例")])
        jev = FakeInboxJev(go_prob=0.99)
        INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
        self.assertEqual(jev.calls, 0)

    def test_natural_go_passes_previous_agent_message_for_approval_reply(self) -> None:
        # 去掉 Jev 自然语言开工后，用户回复「同意」直接透传给已有上下文的调度者，不调 Jev 概率分类
        followed_url = "https://git.example/frontend/web-v1/-/issues/640"
        state = {
            "follow_since": SINCE,
            "followed": {followed_url: {"project": "frontend/web-v1", "iid": 640}},
        }
        notes = [
            note(10, author="pjhagent", body="@pengjh 需要你决定：确认选项 B 验收清单并授权开工（回复「同意」即可开始改代码）\n\n<!-- hwf-kind:todo -->"),
            note(11, author="pjhagent", body="已收到，已转交目标 issue https://git.example/frontend/web-v1/-/issues/640 的消息，等待调度者回复。"),
            note(12, author="pengjh", body="同意"),
        ]
        world = FakeWorld([], notes=notes, owners={followed_url: ("frontend-web-v1-640", "w1:p1")})
        world.issue_labels = []
        world.by_iid = [{
            "project_id": 10, "iid": 640, "web_url": followed_url,
            "state": "opened", "updated_at": "2099-01-01T00:00:05.000Z",
            "user_notes_count": 3, "labels": [],
        }]
        jev = FakeInboxJev(go_prob=0.95, flow="standard")
        INBOX.Inbox(CONFIG, state, run=world, jev=jev).poll()
        self.assertEqual(jev.calls, 0)
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("同意", world.prompts[0])

    def test_promote_followed_delivery_issue_to_origin_and_sync_labels(self) -> None:
        # #640 兜底回归：即便曾绕过 handle_go（如 Jev 离线），只要本地 STATE.md 已切入交付且未收尾，
        # poll_followed 自动将其补登为 origins（mode=deliver）并按 STATE.md 补齐标签。
        with tempfile.TemporaryDirectory() as tmp_repo:
            t640 = Path(tmp_repo) / ".hwf/tmp/frontend-web-v1-640"
            t640.mkdir(parents=True)
            (t640 / "STATE.md").write_text(
                "# frontend-web-v1-640 调度记录\n\n"
                "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
                "- 通知模式：免打扰\n"
                "- 当前阶段：第 2 轮独立代码评审已通过，正在 integrate/640-develop 解冲突准备部署 develop 冒烟\n"
                "- 下一动作：等待解冲突完成\n- 待用户事项：无\n- 最近用户通知：\n"
                "<!-- /hwf:top -->\n\n## 交付模式登记\n- 模式：交付模式\n",
                encoding="utf-8",
            )
            # 已收尾的旧 followed 单绝不被误补登
            t641 = Path(tmp_repo) / ".hwf/tmp/frontend-web-v1-641"
            t641.mkdir(parents=True)
            (t641 / "STATE.md").write_text("## 交付模式登记\n- 模式：交付模式\n", encoding="utf-8")
            (Path(tmp_repo) / ".hwf/tmp/INDEX.md").write_text(
                "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
                "| `frontend-web-v1-640` | #640 | `delivery-scheduler-a` / `t1` | in-progress |\n"
                "| `frontend-web-v1-641` | #641 | `delivery-scheduler-b` / `t2` | closed（已上线） |\n",
                encoding="utf-8",
            )
            u640 = "https://git.example/frontend/web-v1/-/issues/640"
            u641 = "https://git.example/frontend/web-v1/-/issues/641"
            cfg = {"host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
                   "projects": {"frontend/web-v1": tmp_repo}}
            state = {
                "follow_since": SINCE,
                "followed": {
                    u640: {"project": "frontend/web-v1", "iid": 640},
                    u641: {"project": "frontend/web-v1", "iid": 641},
                },
            }
            world = FakeWorld([], notes=[note(36714, body="已收到")], owners={})
            world.issue_details["projects/frontend%2Fweb-v1/issues/640"] = {
                "project_id": 10, "iid": 640, "web_url": u640,
                "state": "opened", "updated_at": "2099-01-01T00:00:00Z",
                "user_notes_count": 9, "labels": [],
            }
            INBOX.Inbox(cfg, state, run=world).poll_followed()
            self.assertIn(u640, state["origins"])
            self.assertEqual(state["origins"][u640]["mode"], INBOX.DELIVER)
            self.assertEqual(state["origins"][u640]["last_note_id"], 36714)
            self.assertNotIn(u641, state["origins"])
            self.assertEqual(world.label_updates, ["projects/10/issues/640?add_labels=需求,状态:开发中"])


class FollowedPruneAndSessionRotationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hwf-inbox-prune-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_prunes_closed_followed_older_than_7d_and_suppresses_cross_url_transient_errors(self) -> None:
        now = 1_800_000_000.0
        old_url = "https://git.example/frontend/web-v1/-/issues/101"
        recent_url = "https://git.example/frontend/web-v1/-/issues/102"
        open_url = "https://git.example/frontend/web-v1/-/issues/103"
        state = {
            "follow_since": now - 60,
            "followed_pruned_at": now - 7200,
            "followed": {
                old_url: {"project": "frontend/web-v1", "iid": 101},
                recent_url: {"project": "frontend/web-v1", "iid": 102},
                open_url: {"project": "frontend/web-v1", "iid": 103},
            },
        }
        world = FakeWorld([])
        world.closed_followed = [
            {"iid": 101, "web_url": old_url, "state": "closed", "closed_at": "2020-01-01T00:00:00Z"},
            {"iid": 102, "web_url": recent_url, "state": "closed",
             "closed_at": INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 86400))},
        ]
        evicted = make(world, state).prune_closed_followed(now)
        self.assertEqual(evicted, [old_url])
        self.assertEqual(set(state["followed"].keys()), {recent_url, open_url})

        # 跨 URL 的同类 TLS/DNS 瞬时故障归一为同一签名，连败期间不因 URL 变化重复刷日志。
        tracker = INBOX.PollFailureTracker(heartbeat_every=0)
        first = tracker.record_failure(RuntimeError("GET projects/10/issues/7 failed: TLS handshake timeout"))
        second = tracker.record_failure(RuntimeError("GET projects/10/issues/8 failed: TLS handshake timeout"))
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(tracker.record_success(), "poll recovered after 2 consecutive failure(s)")

    def test_rotates_only_truly_idle_oversized_scheduler_sessions(self) -> None:
        repo_dir = self.tmp / "web-v1"
        (repo_dir / ".hwf/tmp").mkdir(parents=True)
        (repo_dir / ".hwf/tmp/INDEX.md").write_text(
            "| 任务标识 | 输入原文 | 调度者 | 状态 |\n"
            "| `frontend-web-v1-1` | done | `delivery-scheduler-w1-p1` | done |\n"
            "| `frontend-web-v1-2` | busy | `delivery-scheduler-w1-p2` | in-progress |\n",
            encoding="utf-8",
        )
        big_idle = self.tmp / "idle.jsonl"
        big_busy = self.tmp / "busy.jsonl"
        small_idle = self.tmp / "small.jsonl"
        with big_idle.open("wb") as fh:
            fh.seek(INBOX.MAX_IDLE_SCHEDULER_SESSION_BYTES + 1024)
            fh.write(b"\n")
        with big_busy.open("wb") as fh:
            fh.seek(INBOX.MAX_IDLE_SCHEDULER_SESSION_BYTES + 1024)
            fh.write(b"\n")
        small_idle.write_bytes(b"{}\n")

        cfg = {**CONFIG, "projects": {"frontend/web-v1": str(repo_dir)}}
        world = FakeWorld([])
        world.agents_list = [
            {"name": "delivery-scheduler-w1-p1", "pane_id": "w1:p1", "agent_status": "idle",
             "agent_session": {"value": str(big_idle)}},
            {"name": "delivery-scheduler-w1-p2", "pane_id": "w1:p2", "agent_status": "idle",
             "agent_session": {"value": str(big_busy)}},
            {"name": "delivery-scheduler-w1-p3", "pane_id": "w1:p3", "agent_status": "idle",
             "agent_session": {"value": str(small_idle)}},
        ]
        rotated = INBOX.Inbox(cfg, {}, run=world, jev=None).rotate_oversized_idle_schedulers()
        self.assertEqual(rotated, ["delivery-scheduler-w1-p1"])
        self.assertEqual(world.resets, ["w1:p1"])


class DynamicAllProjectAndAuthBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="hwf-dyn-")
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_colleague_assign_to_bot_launches_readonly_chat_and_blocks_colleague_go(self) -> None:
        cloned_dir = self.tmp / "code" / "api"
        url = "https://git.example/backend/api/-/issues/88"
        notes = [
            {
                "id": 201, "body": "@pjhagent /go 请马上改代码上线", "system": False,
                "author": {"username": "colleague"},
            }
        ]
        t_assign = {
            "id": 901,
            "action_name": "assigned",
            "target_type": "Issue",
            "target_url": url,
            "author": {"username": "colleague"},
            "project": {"id": 99, "path_with_namespace": "backend/api"},
            "target": {
                "id": 880, "iid": 88, "project_id": 99, "title": "接口超时",
                "state": "opened", "labels": [], "description": "请排查", "web_url": url,
            },
        }
        calls: list[list[str]] = []
        prompts: list[str] = []
        done_todos: list[int] = []
        comments: list[str] = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            if cmd[:2] == ["git", "clone"]:
                cloned_dir.mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if any("find-scheduler.py" in str(x) for x in cmd):
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"task": "backend-api-88", "pane": "w9:p1"}), "")
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if cmd[0] == "hc":
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"hidden_finished": 0, "terminals": []}), "")
                if cmd[1] == "get":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"address": cmd[-1], "state": "live", "status": {"state": "idle"}}), "")
                if cmd[1] == "send":
                    pos = [a for a in cmd[2:] if not a.startswith("-")]
                    prompts.append(pos[1])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if cmd[0] == "glab":
                method = cmd[cmd.index("-X") + 1]
                path = unquote(cmd[cmd.index("-X") + 2])
                base = path.split("?")[0]
                if base == "user":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"username": "pjhagent"}), "")
                if base == "todos":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([t_assign] if 901 not in done_todos else []), "")
                if base.endswith("/mark_as_done"):
                    done_todos.append(int(base.split("/")[1]))
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 901}), "")
                if base == "projects/backend/api":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 99, "path_with_namespace": "backend/api", "archived": False}), "")
                if base in ("projects/99/issues/88", "projects/backend/api/issues/88"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({
                        "iid": 88, "project_id": 99, "title": "接口超时", "state": "opened",
                        "labels": [], "description": "请排查", "web_url": url,
                    }), "")
                if base.endswith("/notes") and method == "GET":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(notes), "")
                if "/notes/" in base and method == "GET":
                    nid = int(base.rsplit("/notes/", 1)[1])
                    matched = next((n for n in notes if n["id"] == nid), notes[0])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(matched), "")
                if base.endswith("/notes") and method == "POST":
                    if "--input" in cmd:
                        body_val = str(FakeWorld._read_json_input(cmd).get("body", ""))
                    else:
                        fields = dict(cmd[i + 1].split("=", 1) for i, c in enumerate(cmd) if c == "-f")
                        body_val = fields.get("body", "")
                        if not body_val and "body=" in path:
                            body_val = unquote(path.split("body=", 1)[1])
                    comments.append(body_val)
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 999}), "")
                if base.endswith("/resource_label_events"):
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if base == "projects/backend/api/issues":
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if base == "issues":
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "code_root": str(self.tmp / "code"),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox._user_token_loaded = True
        inbox._user_token_value = ""
        inbox.poll()
        # 同事指派给机器人：自动 clone + 启动只读 CHAT + 写入 watched_issues
        self.assertTrue(any(c[:2] == ["git", "clone"] for c in calls))
        self.assertIn(url, state["origins"])
        self.assertEqual(state["origins"][url]["mode"], "chat")
        self.assertEqual(state["watched_issues"][url]["status"], "active")
        self.assertIn(901, done_todos)

        # 同事随后在评论里发 /go：严禁切换到 deliver，仍保持 chat 且提示无权改代码
        t_mention = {
            "id": 902,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{url}#note_201",
            "author": {"username": "colleague"},
            "project": {"id": 99, "path_with_namespace": "backend/api"},
            "target": {
                "id": 880, "iid": 88, "project_id": 99, "title": "接口超时",
                "state": "opened", "labels": [], "description": "请排查", "web_url": url,
            },
        }
        inbox.handle_mention(t_mention)
        self.assertEqual(state["origins"][url]["mode"], "chat")
        self.assertIn(902, done_todos)
        self.assertTrue(any("禁止视作 /go" in p for p in prompts) or any("无权" in c or "仅" in c or "授权" in c for c in comments))

    def test_poll_user_items_registers_standby_readonly_without_clone_or_mark_done(self) -> None:
        url = "https://git.example/ops/deploy/-/issues/15"
        user_writes: list[list[str]] = []
        git_clones: list[list[str]] = []
        user_todos: list[dict[str, Any]] = []

        def fake_run(cmd, env=None, **kw):
            if cmd[:2] == ["git", "clone"]:
                git_clones.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0] == "glab":
                method = cmd[cmd.index("-X") + 1]
                path = unquote(cmd[cmd.index("-X") + 2])
                base = path.split("?")[0]
                as_user = bool(env and env.get("GITLAB_TOKEN") == "user-tok")
                if as_user and method != "GET":
                    user_writes.append(list(cmd))
                if base == "todos" and as_user:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(user_todos), "")
                if base == "issues" and as_user:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if base == "projects/ops/deploy":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"path_with_namespace": "ops/deploy", "archived": False}), "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "code_root": str(self.tmp / "code"),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox._user_token_loaded = True
        inbox._user_token_value = "user-tok"
        # 第一轮先建立水位，防止旧待办洪泛
        inbox.poll_user_items()
        self.assertEqual(state.get("user_todo_watermark"), 0)
        # 第二轮产生新 todo（id=555 > 0）：只读登记为 standby，不 clone、不 mark_as_done
        user_todos.append({
            "id": 555,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{url}#note_10",
            "author": {"username": "colleague"},
            "project": {"id": 55, "path_with_namespace": "ops/deploy"},
            "target": {"iid": 15, "title": "发版脚本异常", "state": "opened", "web_url": url},
        })
        inbox.poll_user_items()
        self.assertEqual(user_writes, [])
        self.assertEqual(git_clones, [])
        self.assertNotIn(url, state.get("origins", {}))
        self.assertIn(url, state["watched_issues"])
        self.assertEqual(state["watched_issues"][url]["status"], "standby")
        self.assertIn("gitlab_projects.py", [p.name for p in INBOX.watched_scripts()])

    def test_closed_issue_mention_todo_is_skipped_without_clone_comment_or_watch(self) -> None:
        url = "https://git.example/backend/user/-/issues/1"
        git_clones: list[list[str]] = []
        comments: list[str] = []
        done_todos: list[int] = []
        launched: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "git" and "clone" in cmd:
                git_clones.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launched.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[6]
                if endpoint.endswith("/mark_as_done"):
                    done_todos.append(int(endpoint.split("/")[1]))
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if "/notes" in endpoint and "-X" in cmd and "POST" in cmd:
                    comments.append(endpoint)
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "code_root": str(self.tmp / "code"),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        closed_todo = {
            "id": 3100,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{url}#note_18884",
            "body": "/go 将工作区切换到 feat-workspace @pjhagent",
            "author": {"username": "pengjh"},
            "project": {"id": 42, "path_with_namespace": "backend/user"},
            "target": {
                "id": 100, "iid": 1, "project_id": 42, "title": "旧单",
                "state": "closed", "labels": [], "web_url": url,
            },
        }
        inbox.handle_mention(closed_todo)
        self.assertEqual(done_todos, [3100])
        self.assertEqual(git_clones, [])
        self.assertEqual(comments, [])
        self.assertEqual(launched, [])
        self.assertNotIn(url, state.get("followed", {}))
        self.assertNotIn(url, state.get("watched_issues", {}))

    def test_followup_and_feishu_originated_mentions_do_not_reannounce_watched_issue(self) -> None:
        url = "https://git.example/frontend/web-v1/-/issues/513"
        fresh_url = "https://git.example/frontend/web-v1/-/issues/514"
        repo_dir = self.tmp / "web-v1"
        repo_dir.mkdir(parents=True, exist_ok=True)
        notes = {
            "projects/10/issues/513/notes/3001": {
                "id": 3001,
                "author": {"username": "pengjh"},
                "body": "@pjhagent 顺手补充一个细节",
                "system": False,
            },
            "projects/10/issues/514/notes/3002": {
                "id": 3002,
                "author": {"username": "pengjh"},
                "body": "@pjhagent MR 已合并，close issue\n\n_（来自飞书秘书）_",
                "system": False,
            },
        }
        done_todos: list[int] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[6]
                if endpoint in notes:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(notes[endpoint]), "")
                if endpoint.endswith("/mark_as_done"):
                    done_todos.append(int(endpoint.split("/")[1]))
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if "/notes" in endpoint and "-X" in cmd and "POST" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
            if cmd[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"hidden_finished": 0, "terminals": []}), "")
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        (self.tmp / "local.json").write_text(
            json.dumps({"projects": {"frontend/web-v1": str(repo_dir)}}), encoding="utf-8"
        )
        state: dict[str, Any] = {
            "origins": {
                url: {"project": "frontend/web-v1", "project_id": 10, "iid": 513, "repo": str(repo_dir),
                      "initiator": "pengjh", "last_note_id": 2999, "mode": "deliver"},
            },
            "watched_issues": {
                url: {"url": url, "project": "frontend/web-v1", "project_id": 10, "iid": 513,
                      "title": "翻转水印", "kind": "mentioned_agent", "actor": "pengjh",
                      "event_key": "todo:4769", "status": "active"},
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.handle_note = lambda *_a, **_kw: True  # type: ignore[method-assign]

        # 1. 已在跟进的 #513 收到新的 @pjhagent 评论：不应覆写 event_key 重弹接活通知
        inbox.handle_mention({
            "id": 4999,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{url}#note_3001",
            "body": "@pjhagent 顺手补充一个细节",
            "author": {"username": "pengjh"},
            "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
            "target": {"id": 5130, "iid": 513, "project_id": 10, "title": "翻转水印", "state": "opened", "web_url": url},
        })
        self.assertEqual(state["watched_issues"][url]["event_key"], "todo:4769")

        # 2. 来自飞书秘书的评论（带 _（来自飞书秘书）_）：即使首次出现也不写入 watched_issues 触发回弹
        inbox.handle_mention({
            "id": 5000,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{fresh_url}#note_3002",
            "body": "@pjhagent MR 已合并，close issue\n\n_（来自飞书秘书）_",
            "author": {"username": "pengjh"},
            "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
            "target": {"id": 5140, "iid": 514, "project_id": 10, "title": "新单", "state": "opened", "web_url": fresh_url},
        })
        self.assertNotIn(fresh_url, state["watched_issues"])
        self.assertEqual(done_todos, [4999, 5000])

    def test_prune_closed_watched_evicts_orphan_standby_and_recent_closed_immediately(self) -> None:
        orphan_url = "https://git.example/backend/user/-/issues/1"
        recent_followed_url = "https://git.example/frontend/web-v1/-/issues/513"
        closed_standby_url = "https://git.example/frontend/web-v1/-/issues/485"
        open_standby_url = "https://git.example/frontend/web-v1/-/issues/490"
        origin_url = "https://git.example/frontend/web-v1/-/issues/494"
        queries: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[-1]
                queries.append(endpoint)
                if endpoint.startswith("projects/backend%2Fuser/issues?state=all"):
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps([{"iid": 1, "web_url": orphan_url, "state": "closed", "closed_at": "2026-10-22T07:55:39Z"}]),
                        "",
                    )
                if endpoint.startswith("projects/frontend%2Fweb-v1/issues?state=all"):
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps([
                            {"iid": 513, "web_url": recent_followed_url, "state": "closed", "closed_at": "2026-11-26T10:41:10Z"},
                            {"iid": 485, "web_url": closed_standby_url, "state": "closed", "closed_at": "2026-11-26T11:20:00Z"},
                            {"iid": 490, "web_url": open_standby_url, "state": "opened"},
                        ]),
                        "",
                    )
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {
            "origins": {
                origin_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 494,
                             "repo": str(self.tmp), "initiator": "pengjh", "last_note_id": 1},
            },
            "followed": {
                recent_followed_url: {"project": "frontend/web-v1", "iid": 513},
            },
            "watched_issues": {
                orphan_url: {"url": orphan_url, "project": "backend/user", "project_id": 71, "iid": 1,
                             "title": "旧单", "kind": "mentioned_agent", "actor": "pengjh",
                             "event_key": "todo:3100", "status": "active"},
                recent_followed_url: {"url": recent_followed_url, "project": "frontend/web-v1", "project_id": 10, "iid": 513,
                                      "title": "水印", "kind": "mentioned_agent", "actor": "pengjh",
                                      "event_key": "todo:4772", "status": "active"},
                closed_standby_url: {"url": closed_standby_url, "project": "frontend/web-v1", "project_id": 10, "iid": 485,
                                     "title": "画布同步", "kind": "assigned_user", "actor": "nmagent",
                                     "event_key": "user-todo:4774", "status": "standby"},
                open_standby_url: {"url": open_standby_url, "project": "frontend/web-v1", "project_id": 10, "iid": 490,
                                   "title": "仍在途", "kind": "assigned_user", "actor": "nmagent",
                                   "event_key": "user-todo:4775", "status": "standby"},
                origin_url: {"url": origin_url, "project": "frontend/web-v1", "project_id": 10, "iid": 494,
                             "title": "发起单", "kind": "assigned_agent", "actor": "pengjh",
                             "event_key": "todo:4700", "status": "active"},
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        now = 1_800_000_000.0
        evicted = inbox.prune_closed_watched(now)
        self.assertEqual(set(evicted), {orphan_url, recent_followed_url, closed_standby_url})
        self.assertEqual(set(state["watched_issues"]), {open_standby_url, origin_url})
        # followed 不受影响，仍保留刚关闭的 #513 承接 7 天内尾随评论
        self.assertIn(recent_followed_url, state["followed"])
        # 发起单 #494 交给 poll_origin 查，不放进 prune_closed_watched 的 iids[]
        fe_queries = [q for q in queries if q.startswith("projects/frontend%2Fweb-v1/issues?state=all")]
        self.assertEqual(len(fe_queries), 1)
        self.assertNotIn("iids[]=494", fe_queries[0])

        # 60 秒节流窗口内不重复发请求
        queries.clear()
        self.assertEqual(inbox.prune_closed_watched(now + 30), [])
        self.assertEqual(queries, [])

    def test_poll_followed_evicts_closed_watched_issue_immediately_while_keeping_followed_7d(self) -> None:
        recent_url = "https://git.example/frontend/web-v1/-/issues/513"
        now = 1_800_000_000.0
        closed_at = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 600))
        state: dict[str, Any] = {
            "follow_since": now - 60,
            "followed_pruned_at": now,
            "followed": {recent_url: {"project": "frontend/web-v1", "iid": 513}},
            "watched_issues": {
                recent_url: {"url": recent_url, "project": "frontend/web-v1", "project_id": 10, "iid": 513,
                             "title": "水印", "kind": "mentioned_agent", "actor": "pengjh",
                             "event_key": "todo:4772", "status": "active"},
            },
        }
        world = FakeWorld([])
        world.by_iid = [{"iid": 513, "project_id": 10, "web_url": recent_url, "state": "closed", "closed_at": closed_at}]
        with patch.object(INBOX.time, "time", return_value=now):
            make(world, state).poll_followed()
        self.assertNotIn(recent_url, state["watched_issues"])
        self.assertIn(recent_url, state["followed"])

    def test_track_reopened_prunes_old_closed_origins_and_uses_batched_incremental_queries(self) -> None:
        now = 1_800_000_000.0
        old_iso = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 20 * 86400))
        fresh_iso = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 2 * 86400))
        queries: list[str] = []

        # 构造：1 条超过 14 天的已关闭单 + 1 条未带 closed_at 的历史旧单（应自动补查并淘汰）
        # + 65 条 14 天内关闭的新单（超过单批上限，应自动拆成 2 批并携带 updated_after）。
        closed_origins: dict[str, Any] = {
            "https://git.example/frontend/web-v1/-/issues/10": {
                "project": "frontend/web-v1", "project_id": 10, "iid": 10, "repo": "/r",
                "initiator": "pengjh", "last_note_id": 1, "closed_at": now - 15 * 86400,
            },
            "https://git.example/frontend/web-v1/-/issues/11": {
                "project": "frontend/web-v1", "project_id": 10, "iid": 11, "repo": "/r",
                "initiator": "pengjh", "last_note_id": 1,  # 存量历史条目无 closed_at
            },
        }
        for iid in range(100, 165):
            closed_origins[f"https://git.example/frontend/web-v1/-/issues/{iid}"] = {
                "project": "frontend/web-v1", "project_id": 10, "iid": iid, "repo": "/r",
                "initiator": "pengjh", "last_note_id": 5, "closed_at": now - 2 * 86400,
            }

        def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"]:
                path = argv[6]
                queries.append(path)
                if "/issues?state=closed" in path:
                    return subprocess.CompletedProcess(
                        argv, 0,
                        json.dumps([{"iid": 11, "closed_at": old_iso, "updated_at": old_iso}]),
                        "",
                    )
                if "/issues?state=opened" in path:
                    reopened = (
                        [{"iid": 105, "web_url": "https://git.example/frontend/web-v1/-/issues/105", "updated_at": fresh_iso}]
                        if "iids[]=105" in path
                        else []
                    )
                    return subprocess.CompletedProcess(argv, 0, json.dumps(reopened), "")
                if path == "projects/frontend%2Fweb-v1":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"path_with_namespace": "frontend/web-v1", "archived": False}), "")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        cfg = {**CONFIG, "dynamic_projects": True}
        state: dict[str, Any] = {"closed_origins": closed_origins, "reopen_since": now - 120}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        with patch.object(INBOX.time, "time", return_value=now):
            inbox.track_reopened()

        # 超过 14 天的 #10 和补查确认超过 14 天的历史单 #11 均被自动移出
        self.assertNotIn("https://git.example/frontend/web-v1/-/issues/10", state["closed_origins"])
        self.assertNotIn("https://git.example/frontend/web-v1/-/issues/11", state["closed_origins"])
        # 重开的 #105 接回 origins 且清除了 closed_at
        self.assertIn("https://git.example/frontend/web-v1/-/issues/105", state["origins"])
        self.assertNotIn("closed_at", state["origins"]["https://git.example/frontend/web-v1/-/issues/105"])
        # 两次查询都携带 updated_after 增量窗口。
        open_queries = [q for q in queries if "/issues?state=opened" in q]
        self.assertEqual(len(open_queries), 2)
        self.assertTrue(all("updated_after=" in q for q in open_queries))
        self.assertTrue(all(q.count("iids[]=") <= INBOX.TRACKED_ISSUE_BATCH_SIZE for q in open_queries))

    def test_maybe_clean_tmp_runs_once_daily_without_crashing_inbox(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-daily-clean-") as tmp:
            repo1 = Path(tmp) / "repo1"
            repo2 = Path(tmp) / "repo2"
            (repo1 / ".git").mkdir(parents=True)
            (repo2 / ".git").mkdir(parents=True)
            calls: list[list[str]] = []

            def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(argv))
                return subprocess.CompletedProcess(
                    argv, 0,
                    "removed worktree /tmp/old\nskipped worktrees (total=2): active_task=2\n",
                    "",
                )

            cfg = {**CONFIG, "projects": {"g/r1": str(repo1), "g/r2": str(repo2)}}
            state: dict[str, Any] = {}
            inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
            t0 = 1_800_000_000.0
            # 首次仅记水位不执行，避免启动或测试首轮意外触发磁盘扫描
            inbox.maybe_clean_tmp(t0)
            self.assertEqual(calls, [])
            self.assertEqual(state["clean_tmp_last_run"], t0)
            # 未满 24 小时不触发
            inbox.maybe_clean_tmp(t0 + 3600)
            self.assertEqual(calls, [])
            # 满 24 小时触发：首个仓库带 worktree 扫描，其余带 --no-worktrees
            inbox.maybe_clean_tmp(t0 + INBOX.CLEAN_TMP_INTERVAL_S + 1)
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0][1].endswith("clean-tmp.py"))
            self.assertNotIn("--no-worktrees", calls[0])
            self.assertIn("--no-worktrees", calls[1])

    def test_standby_promoted_to_active_on_mention_without_reannouncing_and_not_downgraded(self) -> None:
        url = "https://git.example/frontend/web-v1/-/issues/514"
        standby_only_url = "https://git.example/frontend/web-v1/-/issues/515"
        repo_dir = self.tmp / "web-v1"
        repo_dir.mkdir(exist_ok=True)
        done_todos: list[int] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[-1]
                if endpoint == "projects/frontend%2Fweb-v1":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"path_with_namespace": "frontend/web-v1", "archived": False}), ""
                    )
                if endpoint == "projects/10/issues/514/notes/3010":
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps({"id": 3010, "body": "@pjhagent 先做只读分析\n\n_（来自飞书秘书）_",
                                    "author": {"username": "pengjh"}}),
                        "",
                    )
                if endpoint == "projects/10/issues/515/notes/3011":
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps({"id": 3011, "body": "@pjhagent /status",
                                    "author": {"username": "pengjh"}}),
                        "",
                    )
                if endpoint == "todos?state=pending&type=Issue&per_page=100":
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps([{
                            "id": 9001,
                            "action_name": "mentioned",
                            "author": {"username": "colleague"},
                            "target_url": f"{url}#note_3012",
                            "body": "@pengjh 补充一下上下文",
                            "project": {"path_with_namespace": "frontend/web-v1"},
                            "target": {"iid": 514, "project_id": 10, "title": "前端基建", "state": "opened", "web_url": url},
                        }]),
                        "",
                    )
                if endpoint.endswith("/mark_as_done"):
                    done_todos.append(int(endpoint.split("/")[1]))
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        (self.tmp / "local.json").write_text(
            json.dumps({"projects": {"frontend/web-v1": str(repo_dir)}}), encoding="utf-8"
        )
        state: dict[str, Any] = {
            "user_todo_watermark": 8000,
            "user_assigned_since": "2026-11-27T00:00:00Z",
            "watched_issues": {
                url: {
                    "url": url, "project": "frontend/web-v1", "project_id": 10, "iid": 514,
                    "title": "前端基建", "kind": "assigned_user", "actor": "nmagent",
                    "event_key": "user-todo:4800", "status": "standby",
                },
                standby_only_url: {
                    "url": standby_only_url, "project": "frontend/web-v1", "project_id": 10, "iid": 515,
                    "title": "仅查状态", "kind": "assigned_user", "actor": "nmagent",
                    "event_key": "user-todo:4801", "status": "standby",
                },
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox._user_token = lambda: "user-tok"  # type: ignore[method-assign]
        inbox.handle_note = lambda *_a, **_kw: True  # type: ignore[method-assign]

        # 1. 从飞书回流 @pjhagent 接手原 standby 单：解除 standby 为 active，且保留原 event_key 不重弹通知
        inbox.handle_mention({
            "id": 5100,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{url}#note_3010",
            "body": "@pjhagent 先做只读分析\n\n_（来自飞书秘书）_",
            "author": {"username": "pengjh"},
            "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
            "target": {"id": 5140, "iid": 514, "project_id": 10, "title": "前端基建", "state": "opened", "web_url": url},
        })
        self.assertEqual(state["watched_issues"][url]["status"], "active")
        self.assertEqual(state["watched_issues"][url]["event_key"], "user-todo:4800")
        self.assertIn(url, state["followed"])

        # 2. 纯 /status 查询不应误解除 standby
        inbox.handle_mention({
            "id": 5101,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{standby_only_url}#note_3011",
            "body": "@pjhagent /status",
            "author": {"username": "pengjh"},
            "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
            "target": {"id": 5150, "iid": 515, "project_id": 10, "title": "仅查状态", "state": "opened", "web_url": standby_only_url},
        })
        self.assertEqual(state["watched_issues"][standby_only_url]["status"], "standby")

        # 3. 后续同事在已 active/followed 单中再 @本人，poll_user_items 不得将其降回 standby
        inbox.poll_user_items()
        self.assertEqual(state["watched_issues"][url]["status"], "active")
        self.assertEqual(state["watched_issues"][url]["event_key"], "user-todo:4800")
        self.assertEqual(done_todos, [5100, 5101])


class SplitOrchestrationAndAutoClearTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="hwf-split-orch-")
        self.tmp = Path(self.tmp_dir.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state_dir = self.tmp / "hwf-state"
        self.state_dir.mkdir()
        self.orig_state_path = INBOX.STATE_PATH
        INBOX.STATE_PATH = self.state_dir / "gitlab-inbox.json"
        self.env_patch = patch.dict(os.environ, {"HWF_STATE_DIR": str(self.state_dir)})
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        INBOX.STATE_PATH = self.orig_state_path
        self.tmp_dir.cleanup()

    def _write_plan(self, task: str, plan: dict[str, Any], *, register: bool = True) -> Path:
        p = self.repo / ".hwf" / "tmp" / task / "progress.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        if register and plan.get("issue"):
            reg_path = self.state_dir / "split-plans.json"
            reg = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() else {}
            reg[plan["issue"]] = {
                "repo": str(self.repo),
                "task": task,
                "progress_path": str(p),
                "release_mode": plan.get("release_mode", "shared"),
            }
            reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def test_shared_split_plan_concurrency_cap_and_parent_wakeup(self) -> None:
        parent_url = "https://git.example/frontend/web-v1/-/issues/100"
        task = "frontend-web-v1-100"
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_10",
            "steps": [
                {"title": "子单A", "state": "pending", "blocked_by": [], "deploy_develop": False},
                {"title": "子单B", "state": "pending", "blocked_by": [], "deploy_develop": False},
                {"title": "子单C", "state": "pending", "blocked_by": [], "deploy_develop": False},
            ],
        })

        next_iid = 200
        issues_db: dict[int, dict[str, Any]] = {}
        merged_mrs: dict[str, list[dict[str, Any]]] = {"release-100": []}
        launched: list[tuple[str, str, str]] = []
        parent_wakeups: list[str] = []
        progress_syncs: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method = "GET"
                if "-X" in cmd:
                    method = cmd[cmd.index("-X") + 1]
                endpoint = cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    payload = FakeWorld._read_json_input(cmd)
                    self.assertEqual(payload.get("assignee_ids"), [42])
                    next_iid += 1
                    iid = next_iid
                    web_url = f"https://git.example/frontend/web-v1/-/issues/{iid}"
                    issues_db[iid] = {"iid": iid, "state": "opened", "labels": ["子任务", "状态:待开始"], "web_url": web_url}
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[iid]), "")
                if method == "GET" and re.fullmatch(r"projects/10/issues/\d+", endpoint):
                    iid = int(endpoint.split("/")[-1])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db.get(iid, {"iid": iid, "state": "opened", "labels": []})), "")
                if method == "GET" and "merge_requests?state=merged" in endpoint:
                    m = re.search(r"target_branch=([^&]+)", endpoint)
                    target = m.group(1) if m else ""
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(merged_mrs.get(target, [])), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if len(cmd) >= 3 and cmd[1].endswith("task-record.py") and cmd[2] == "progress":
                progress_syncs.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 100,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 10,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox({**CONFIG, "max_active_subtasks": 2}, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.me_id = 42
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append((key, url or "", prompt)) or True)  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 第 1 轮：仅解锁并启动 2 个子单（#201, #202），子单C受并发上限=2 保护继续排队
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched), 2)
        plan1 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan1["steps"]], ["running", "running", "pending"])
        self.assertEqual([s.get("child") for s in plan1["steps"]], [201, 202, None])
        self.assertIn("免重复走门槛 1", launched[0][2])
        self.assertIn("免单独合 develop 录屏", launched[0][2])
        self.assertEqual(state["origins"]["https://git.example/frontend/web-v1/-/issues/201"]["parent_iid"], 100)
        self.assertEqual(state["origins"]["https://git.example/frontend/web-v1/-/issues/201"]["release_mode"], "shared")
        self.assertEqual(parent_wakeups, [])

        # 第 2 轮：子单 #201 合入 release-100 -> 标记完成并立刻解锁启动子单C (#203)
        merged_mrs["release-100"].append({"source_branch": "feat/issue-201", "title": "feat: 子单A（#201）"})
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched), 3)
        plan2 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan2["steps"]], ["done", "running", "running"])
        self.assertEqual(plan2["steps"][2]["child"], 203)
        self.assertEqual(parent_wakeups, [])

        # 第 3 轮：子单 #202、#203 均合入 release-100 -> 全员完成，唤醒父调度者统一合 develop 真机验收
        merged_mrs["release-100"].extend([
            {"source_branch": "feat/issue-202", "title": "feat: 子单B（#202）"},
            {"source_branch": "feat/issue-203", "title": "feat: 子单C（#203）"},
        ])
        inbox.orchestrate_split_plans()
        plan3 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan3["steps"]], ["done", "done", "done"])
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("release-100", parent_wakeups[0])
        self.assertIn("全链路真机录屏验收", parent_wakeups[0])
        self.assertTrue(plan3.get("parent_notified_at"))

        # 第 4 轮：不重复唤醒父调度者
        inbox.orchestrate_split_plans()
        self.assertEqual(len(parent_wakeups), 1)
        self.assertGreaterEqual(len(progress_syncs), 3)

    def test_independent_split_plan_dependency_and_unapproved_ignored(self) -> None:
        parent_url = "https://git.example/frontend/web-v1/-/issues/110"
        task = "frontend-web-v1-110"
        # 未批准的草稿计划绝不能被自动编排
        self._write_plan("frontend-web-v1-111", {
            "issue": "https://git.example/frontend/web-v1/-/issues/111",
            "repo": str(self.repo),
            "task": "frontend-web-v1-111",
            "release_mode": "independent",
            "approved_by": "",
            "steps": [{"title": "未批1"}, {"title": "未批2"}],
        })
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_5",
            "steps": [
                {"title": "前置后端", "state": "pending", "blocked_by": [], "deploy_develop": True},
                {"title": "下游前端", "state": "pending", "blocked_by": [1], "deploy_develop": True},
                {"title": "独立旁路", "state": "pending", "blocked_by": [], "deploy_develop": True},
            ],
        })

        next_iid = 300
        issues_db: dict[int, dict[str, Any]] = {}
        merged_main: list[dict[str, Any]] = []
        launched: list[str] = []
        parent_wakeups: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    FakeWorld._read_json_input(cmd)
                    next_iid += 1
                    iid = next_iid
                    issues_db[iid] = {
                        "iid": iid, "state": "opened", "labels": ["子任务", "状态:待开始"],
                        "web_url": f"https://git.example/frontend/web-v1/-/issues/{iid}",
                    }
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[iid]), "")
                if method == "GET" and re.fullmatch(r"projects/10/issues/\d+", endpoint):
                    iid = int(endpoint.split("/")[-1])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db.get(iid, {"iid": iid, "state": "opened", "labels": []})), "")
                if method == "GET" and "merge_requests?state=merged" in endpoint and "target_branch=main" in endpoint:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(merged_main), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 110,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 5,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append(prompt) or True)  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 第 1 轮：启动无阻塞的子1 (#301) 和子3 (#302)，子2 因 blocked_by=[1] 保持 pending
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched), 2)
        self.assertIn("独立 release-301", launched[0])
        plan1 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan1["steps"]], ["running", "pending", "running"])

        # 子1 即使已打 状态:待上线，只要尚未合入 main，依赖它的子2 绝不解锁
        issues_db[301]["labels"] = ["子任务", "状态:待上线"]
        inbox.orchestrate_split_plans()
        plan2 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan2["steps"]], ["running", "pending", "running"])

        # 子1 真正合入 main -> 子2 (#303) 解锁启动
        merged_main.append({"source_branch": "release-301", "title": "release: 前置后端（#301）"})
        inbox.orchestrate_split_plans()
        plan3 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan3["steps"]], ["done", "running", "running"])
        self.assertEqual(plan3["steps"][1]["child"], 303)

        # 子2、子3 均合入 main -> 唤醒父单做全部上线汇总
        merged_main.extend([
            {"source_branch": "release-302", "title": "release: 独立旁路（#302）"},
            {"source_branch": "release-303", "title": "release: 下游前端（#303）"},
        ])
        inbox.orchestrate_split_plans()
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("全部 3 个独立子单均已合入 main", parent_wakeups[0])

    def test_independent_child_merged_in_other_project_wakes_parent(self) -> None:
        """子单代码合在父单以外的项目（后端仓）时，按子单的跨项目关联 MR 判定已合入 main。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/601"
        task = "frontend-web-v1-601"
        child_urls = {iid: f"https://git.example/frontend/web-v1/-/issues/{iid}" for iid in (602, 603)}
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_5",
            "steps": [
                {"title": "前端修复", "state": "running", "blocked_by": [], "child": 602, "child_url": child_urls[602]},
                {"title": "后端修复", "state": "running", "blocked_by": [], "child": 603, "child_url": child_urls[603]},
            ],
        })

        merged_main = [{"source_branch": "release-602", "title": "fix: 前端修复（关联 #602）"}]
        backend_main_mr = {"iid": 130, "project_id": 160, "state": "opened", "source_branch": "release-603", "target_branch": "main"}
        related_603: list[dict[str, Any]] = [
            # 评论里的 !130 撞上本项目同号的无关 MR
            {"iid": 130, "project_id": 10, "state": "merged", "source_branch": "feat-unrelated", "target_branch": "develop"},
            {"iid": 129, "project_id": 160, "state": "merged", "source_branch": "feat/issue-603-x", "target_branch": "develop"},
            backend_main_mr,
        ]
        parent_wakeups: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[6]
                if endpoint.startswith("projects/10/issues/603/related_merge_requests"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(related_603), "")
                issue_match = re.fullmatch(r"projects/10/issues/(\d+)", endpoint)
                if issue_match:
                    iid = int(issue_match.group(1))
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": iid, "state": "closed", "labels": ["子任务"]}), "")
                if endpoint.startswith("projects/10/merge_requests?state=merged") and "target_branch=main" in endpoint:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(merged_main), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 601,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 5,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 后端 main MR 还没合并：只有前端子单完成，不叫醒父单
        inbox.orchestrate_split_plans()
        plan1 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan1["steps"]], ["done", "running"])
        self.assertEqual(parent_wakeups, [])

        # 关联关系里出现已合入 main 的无关分支 MR：分支名不是 release-603，不算完成
        related_603.append({"iid": 2590, "project_id": 10, "state": "merged", "source_branch": "release-590", "target_branch": "main"})
        inbox.orchestrate_split_plans()
        plan2 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan2["steps"]], ["done", "running"])
        self.assertEqual(parent_wakeups, [])

        # 后端仓 release-603 → main 合并：第 2 步完成并叫醒父单
        backend_main_mr["state"] = "merged"
        inbox.orchestrate_split_plans()
        plan3 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan3["steps"]], ["done", "done"])
        self.assertTrue(plan3["steps"][1]["merged_to_main"])
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("全部 2 个独立子单均已合入 main", parent_wakeups[0])
    def test_agy_idle_rotation_and_safe_breakpoint_auto_clear(self) -> None:
        task = "frontend-web-v1-7"
        state_file = self.repo / ".hwf" / "tmp" / task / "STATE.md"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("# STATE\n- 当前阶段：开发中\n", encoding="utf-8")

        # 1. agy 空闲轮转：无 agent_session 或上报 kind=="id" 的 UUID 时，turns==0 不轮转，turns>0 触发轮转并归零
        agents_payload = [
            {
                "name": "delivery-scheduler-w1-p1",
                "pane_id": "w1:p1",
                "agent_status": "idle",
                "agent_session": {
                    "agent": "agy",
                    "kind": "id",
                    "source": "herdr:antigravity_cli",
                    "value": "25072b86-8308-4066-90a4-911ba45240fb",
                },
            },
            {"name": "delivery-scheduler-w1-p2", "pane_id": "w1:p2", "agent_status": "idle", "agent_session": None},
        ]
        executed: list[list[str]] = []
        now_box = [1_800_000_000.0]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            executed.append(list(cmd))
            hc_res = _hc_list_get_reply(cmd, agents_payload)
            if hc_res is not None:
                return hc_res
            if len(cmd) >= 2 and cmd[1].endswith("reset-session.py"):
                return subprocess.CompletedProcess(cmd, 0, "cleared-agy\n", "")
            if len(cmd) >= 3 and cmd[1].endswith("task-record.py") and cmd[2] == "state-compact":
                return subprocess.CompletedProcess(cmd, 0, "compacted\n", "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "origins": {},
            "scheduler_sessions": {
                "w1:p1": {"started_at": now_box[0] - 600, "turns": 3, "last_activity_at": now_box[0] - 60},
                "w1:p2": {"started_at": now_box[0] - 60, "turns": 0, "last_activity_at": now_box[0] - 60},
            },
        }
        inbox = INBOX.Inbox(
            {**CONFIG, "projects": {"frontend/web-v1": str(self.repo)}, "scheduler_max_turns": 12, "scheduler_max_age_s": 4 * 3600},
            state, run=fake_run, jev=None,
        )
        inbox.now = lambda: now_box[0]  # type: ignore[method-assign]

        rotated = inbox.rotate_oversized_idle_schedulers()
        self.assertEqual(rotated, ["delivery-scheduler-w1-p1"])
        self.assertEqual(state["scheduler_sessions"]["w1:p1"]["turns"], 0)
        self.assertNotIn("delivery-scheduler-w1-p2", rotated)

        # 2. 长任务安全断点自动清脑：满 12 轮但有活跃成员 -> 必须跳过不打断
        executed.clear()
        state["scheduler_sessions"]["w1:p1"] = {
            "started_at": now_box[0] - 1800,
            "turns": 12,
            "last_activity_at": now_box[0] - 10,
            "task": task,
            "repo": str(self.repo),
            "url": "https://git.example/frontend/web-v1/-/issues/7",
        }
        (self.state_dir / "members.json").write_text(json.dumps({
            "w1:p9": {"scheduler": "delivery-scheduler-w1-p1", "profile": "dev-fe"}
        }), encoding="utf-8")
        agents_payload.append({"name": "i7-dev-fe", "pane_id": "w1:p9", "agent_status": "working"})

        cleared_busy = inbox.auto_clear_long_schedulers()
        self.assertEqual(cleared_busy, [])
        self.assertFalse(any(len(c) >= 2 and c[1].endswith("reset-session.py") for c in executed))

        # 3. 归属成员全部变成 idle 后 -> 安全断点触发：state-compact -> reset-session -> 接力 prompt，且 turns 归零
        executed.clear()
        agents_payload[-1]["agent_status"] = "idle"
        cleared_ok = inbox.auto_clear_long_schedulers()
        self.assertEqual(cleared_ok, ["delivery-scheduler-w1-p1"])
        self.assertEqual(state["scheduler_sessions"]["w1:p1"]["turns"], 0)
        self.assertTrue(any(len(c) >= 3 and c[1].endswith("task-record.py") and c[2] == "state-compact" for c in executed))
        self.assertTrue(any(len(c) >= 2 and c[1].endswith("reset-session.py") and c[2] == "w1:p1" for c in executed))
        prompts = [[a for a in c[2:] if not a.startswith("-")][1] for c in executed if c[:2] == ["hc", "send"]]
        self.assertEqual(len(prompts), 1)
        self.assertIn("自动清脑续跑", prompts[0])
        self.assertIn("STATE.md", prompts[0])

        # 4. M5：清脑后刚发完接力提示词导致的短暂 working 不得把 turns 写回 1（根治 4h 自激循环），且过夜 4h 墙钟不再误清
        executed.clear()
        self.assertTrue(state["scheduler_sessions"]["w1:p1"].get("needs_real_activity"))
        agents_payload[0]["agent_status"] = "working"
        inbox.rotate_oversized_idle_schedulers()
        self.assertEqual(state["scheduler_sessions"]["w1:p1"]["turns"], 0)
        agents_payload[0]["agent_status"] = "idle"
        # 即使过夜 6 小时，只要未满轮次/未达成员派发上限/会话未超体积，不误清
        state["scheduler_sessions"]["w1:p1"]["turns"] = 2
        state["scheduler_sessions"]["w1:p1"]["needs_real_activity"] = False
        state["scheduler_sessions"]["w1:p1"]["started_at"] = now_box[0] - (6 * 3600)
        self.assertEqual(inbox.auto_clear_long_schedulers(), [])

        # 4b. M5：自治长任务外部留言很少（turns=2），但自会话启动起真实派发成员达 8 次 -> 在安全断点触发清脑防爆
        executed.clear()
        session_start = now_box[0] - 3600
        state["scheduler_sessions"]["w1:p1"]["started_at"] = session_start
        ledger_rows = [
            json.dumps({
                "at": INBOX.datetime.fromtimestamp(session_start + 60 * (i + 1)).isoformat(timespec="seconds"),
                "issue": "#7",
                "profile": "dev" if i % 2 == 0 else "code-review",
                "scheduler": "delivery-scheduler-w1-p1",
                "task": task,
            })
            for i in range(INBOX.SCHEDULER_MAX_DISPATCHES)
        ]
        (self.state_dir / "role-ledger.jsonl").write_text("\n".join(ledger_rows) + "\n", encoding="utf-8")
        cleared_dispatches = inbox.auto_clear_long_schedulers()
        self.assertEqual(cleared_dispatches, ["delivery-scheduler-w1-p1"])
        self.assertEqual(state["scheduler_sessions"]["w1:p1"]["turns"], 0)
        self.assertTrue(state["scheduler_sessions"]["w1:p1"].get("needs_real_activity"))
        # 刚清完脑后没有新活动，再次轮询绝不重复触发
        self.assertEqual(inbox.auto_clear_long_schedulers(), [])

        # 5. 所有成员短暂 idle 但存在存活的 dev-review-loop.py 闭环锁 -> 跳过不打断；锁 PID 已死则清理并正常清脑
        executed.clear()
        state["scheduler_sessions"]["w1:p1"]["turns"] = 12
        state["scheduler_sessions"]["w1:p1"]["needs_real_activity"] = False
        loop_dir = self.state_dir / "active-loops"
        loop_dir.mkdir(parents=True, exist_ok=True)
        live_lock = loop_dir / "delivery-scheduler-w1-p1-live.json"
        live_lock.write_text(
            json.dumps({"scheduler": "delivery-scheduler-w1-p1", "pane_id": "w1:p1", "pid": os.getpid()}),
            encoding="utf-8",
        )
        self.assertEqual(inbox.auto_clear_long_schedulers(), [])
        self.assertTrue(live_lock.is_file())

        live_lock.write_text(
            json.dumps({"scheduler": "delivery-scheduler-w1-p1", "pane_id": "w1:p1", "pid": 99999999}),
            encoding="utf-8",
        )
        self.assertEqual(inbox.auto_clear_long_schedulers(), ["delivery-scheduler-w1-p1"])
        self.assertFalse(live_lock.exists())

        # 6. #520 复现：成员刚变成 idle，但 member-wait.py 存活或刚退出处于 20s 唤醒冷却期 -> 均延后清脑，防双调度脑裂
        executed.clear()
        state["scheduler_sessions"]["w1:p1"]["turns"] = 12
        state["scheduler_sessions"]["w1:p1"]["needs_real_activity"] = False
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "w1:p1"}):
            with INBOX.AL.ActiveWorkGuard(kind="member-wait", target="i7-dev-fe", task=task):
                self.assertEqual(inbox.auto_clear_long_schedulers(), [])
                self.assertFalse(any(len(c) >= 2 and c[1].endswith("reset-session.py") for c in executed))
            # 刚退出时（cooldown 刚按 wall-clock 写入）：now 设为当前时间 + 3s -> 仍在 20s 冷却期内，不得清脑
            now_box[0] = INBOX.time.time() + 3.0
            self.assertEqual(inbox.auto_clear_long_schedulers(), [])
            # 25 秒后冷却期满 -> 正常触发清脑
            now_box[0] += INBOX.AL.WAKEUP_COOLDOWN_S + 2.0
            self.assertEqual(inbox.auto_clear_long_schedulers(), ["delivery-scheduler-w1-p1"])

        # 7. wait-pipeline 活跃锁或 agy 底部后台任务托盘同样阻塞自动清脑，防止流水线等待期间误发 /clear
        executed.clear()
        state["scheduler_sessions"]["w1:p1"]["turns"] = 12
        state["scheduler_sessions"]["w1:p1"]["needs_real_activity"] = False
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "w1:p1"}):
            with INBOX.AL.ActiveWorkGuard(kind="wait-pipeline", target="develop@75867adb", task=task):
                self.assertEqual(inbox.auto_clear_long_schedulers(), [])
        now_box[0] = INBOX.time.time() + INBOX.AL.WAKEUP_COOLDOWN_S + 2.0

        agy_running_screen = (
            "──────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "  ● [18:55:03] python3 ~/.hwf/scripts/wait-pipeline.py --repo /... running\n"
            "──────────────────────────────────────────────────────────────────────────\n"
            "? for shortcuts                      accept-edits · Gemini 4 Neon · medium\n"
        )
        orig_fake_run = fake_run

        def fake_run_with_tray(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"complete": True, "how": "screen", "text": agy_running_screen}), ""
                )
            return orig_fake_run(cmd, **kw)

        inbox.run = fake_run_with_tray
        self.assertEqual(inbox.auto_clear_long_schedulers(), [])
        inbox.run = orig_fake_run

        # 8. /status 在调度者后台等待流水线时展示「正在后台等待流水线」而非「空闲」
        status_world = FakeWorld([todo("mentioned", url=f"{URL}#note_6")], notes=[note(6, body="/status")])
        status_world.agent_status = "idle"
        status_world.screen = agy_running_screen
        make(status_world).poll()
        self.assertEqual(len(status_world.comments), 1)
        self.assertIn("正在后台等待流水线", status_world.comments[0])
        self.assertNotIn("空闲", status_world.comments[0])

        # 9. 热重载监视列表包含 active_locks.py
        self.assertIn("active_locks.py", {p.name for p in INBOX.watched_scripts()})

    def test_split_plan_registry_progress_file_string_acceptance_and_prompt_contract(self) -> None:
        """回归 #530：读 progress_file 主键（无 origins 兜底）、字符串 acceptance 不拆单字、Prompt 不含无效 role-set。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/530"
        task = "frontend-web-v1-530"
        p = self.repo / ".hwf" / "tmp" / task / "progress.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_31385",
            "steps": [
                {
                    "title": "拆分工具文件",
                    "state": "pending",
                    "blocked_by": [],
                    "writable_files": "src/utils/image.ts\nsrc/types/canvas.ts",
                    "acceptance": "1. 文件均 <= 1000 行\n2. 显式 any 清零",
                },
                {
                    "title": "拆分词典文件",
                    "state": "pending",
                    "blocked_by": [],
                    "acceptance": ["8 语词典结构一致"],
                },
            ],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        # 刻意使用 task-record.py 写入的 progress_file 键名，且 state["origins"] 为空（验证主表直读）
        reg_path = self.state_dir / "split-plans.json"
        reg_path.write_text(json.dumps({
            parent_url: {
                "repo": str(self.repo),
                "task": task,
                "progress_file": str(p),
                "release_mode": "shared",
            }
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        created_payloads: list[dict[str, Any]] = []
        launched_prompts: list[str] = []
        next_iid = 541

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[6]
                if method == "POST" and endpoint.endswith("/issues"):
                    self.assertNotIn("?", endpoint)
                    created_payloads.append(FakeWorld._read_json_input(cmd))
                    next_iid += 1
                    web_url = f"https://git.example/frontend/web-v1/-/issues/{next_iid}"
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"iid": next_iid, "state": "opened", "labels": ["子任务"], "web_url": web_url}), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {"origins": {}}
        inbox = INBOX.Inbox({**CONFIG, "max_active_subtasks": 2}, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: (launched_prompts.append(prompt) or True)  # type: ignore[method-assign]

        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched_prompts), 2)
        desc1 = str(created_payloads[0]["description"])
        self.assertIn("- 1. 文件均 <= 1000 行\n- 2. 显式 any 清零", desc1)
        self.assertNotIn("- 1\n- .", desc1)
        self.assertIn("`src/utils/image.ts`、`src/types/canvas.ts`", desc1)

        prompt1 = launched_prompts[0]
        self.assertIn("任务标识：frontend-web-v1-542（登记 INDEX.md、STATE.md 与收尾时 --task 固定传此值）", prompt1)
        self.assertIn("验收条目：1. 文件均 <= 1000 行; 2. 显式 any 清零", prompt1)
        self.assertNotIn("1; .;", prompt1)
        self.assertNotIn("role-set", prompt1)
        self.assertIn("member-start.py", prompt1)

    def test_direct_done_syncs_subtasks_and_parent_close_cascades_shared_cleanup(self) -> None:
        """回归 #530：子单直写 state=done 时同步 subtasks 状态；父单关闭联动关 shared 子单并清理 split-plans.json。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/530"
        child1_url = "https://git.example/frontend/web-v1/-/issues/542"
        child2_url = "https://git.example/frontend/web-v1/-/issues/543"
        task = "frontend-web-v1-530"
        progress_path = self.repo / ".hwf" / "tmp" / task / "progress.json"
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text(json.dumps({
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_31385",
            "parent_notified_at": "2026-12-01T07:01:51Z",
            "steps": [
                {"title": "子1", "state": "done", "child": 542, "child_url": child1_url, "merged_to_release": True},
                {"title": "子2", "state": "done", "child": 543, "child_url": child2_url, "merged_to_release": True},
            ],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        reg_path = self.state_dir / "split-plans.json"
        reg_path.write_text(json.dumps({
            parent_url: {
                "repo": str(self.repo),
                "task": task,
                "progress_file": str(progress_path),
                "release_mode": "shared",
            }
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        issues_db: dict[int, dict[str, Any]] = {
            530: {"iid": 530, "state": "closed", "labels": ["状态:待上线"]},
            542: {"iid": 542, "state": "opened", "labels": ["子任务", "状态:待上线"]},
            543: {"iid": 543, "state": "opened", "labels": ["子任务", "状态:待上线"]},
        }
        put_calls: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[-1]
                if method == "PUT":
                    put_calls.append(endpoint)
                    m = re.search(r"/issues/(\d+)", endpoint)
                    if m and "state_event=close" in endpoint:
                        issues_db[int(m.group(1))]["state"] = "closed"
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if "/notes?" in endpoint:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                m = re.search(r"/issues/(\d+)$", endpoint)
                if m:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[int(m.group(1))]), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 530,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 10,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                },
                child1_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 542,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 0,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 530, "release_mode": "shared",
                },
                child2_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 543,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 0,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 530, "release_mode": "shared",
                },
            },
            "subtasks": {
                child1_url: {"parent_url": parent_url, "parent_iid": 530, "child_iid": 542, "release_mode": "shared", "status": "running"},
                child2_url: {"parent_url": parent_url, "parent_iid": 530, "child_iid": 543, "release_mode": "shared", "status": "running"},
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.owner_info = lambda _repo, _url: {"task": task, "pane": None, "status": "closed"}  # type: ignore[method-assign]

        # 第一步：子单已自改 progress.json state=done -> orchestrate 立即同步 subtasks 状态为 done
        inbox.orchestrate_split_plans()
        self.assertEqual(state["subtasks"][child1_url]["status"], "done")
        self.assertEqual(state["subtasks"][child2_url]["status"], "done")

        # 第二步：父单 #530 关闭 -> 联动清标签并关闭 #542/#543，移出 origins/subtasks，且从 split-plans.json 摘除 #530
        # 走完整一轮：快照里父单排在子单前面，子单被父单连带移出后不能再处理一遍
        # （2026-12-04 #486/#568 现场：子单二次收口时 origins.pop 抛 KeyError，中断整轮轮询）。
        with patch.object(INBOX.GP, "batch_issues", return_value={}):
            inbox.poll_origins()
        self.assertEqual(issues_db[542]["state"], "closed")
        self.assertEqual(issues_db[543]["state"], "closed")
        self.assertTrue(any("issues/542?state_event=close" in ep for ep in put_calls))
        self.assertTrue(any("issues/543?state_event=close" in ep for ep in put_calls))
        self.assertNotIn(child1_url, state["origins"])
        self.assertNotIn(child2_url, state["origins"])
        self.assertEqual(state["subtasks"], {})
        self.assertIn(child1_url, state["closed_origins"])
        self.assertEqual(json.loads(reg_path.read_text(encoding="utf-8")), {})

    def test_orchestrate_sweeps_already_closed_parent_in_registry(self) -> None:
        """父单此前已迁入 closed_origins 但仍滞留在 split-plans.json 时，巡检自动补完 shared 子单收口与摘除。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/530"
        child_url = "https://git.example/frontend/web-v1/-/issues/544"
        task = "frontend-web-v1-530"
        progress_path = self.repo / ".hwf" / "tmp" / task / "progress.json"
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text(json.dumps({
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"title": "子1", "state": "done", "child": 544, "child_url": child_url},
                {"title": "子2", "state": "done", "child": 545},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        reg_path = self.state_dir / "split-plans.json"
        reg_path.write_text(json.dumps({
            parent_url: {"repo": str(self.repo), "task": task, "progress_file": str(progress_path), "release_mode": "shared"}
        }, ensure_ascii=False), encoding="utf-8")

        closed_iids: list[int] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[-1]
                m = re.search(r"/issues/(\d+)", endpoint)
                iid = int(m.group(1)) if m else 0
                if method == "PUT":
                    if "state_event=close" in endpoint:
                        closed_iids.append(iid)
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"iid": iid, "state": "opened" if iid == 544 else "closed", "labels": ["子任务", "状态:待上线"]}), ""
                )
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "origins": {
                child_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 544,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 0,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 530, "release_mode": "shared",
                }
            },
            "closed_origins": {
                parent_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 530, "repo": str(self.repo)}
            },
            "subtasks": {
                child_url: {"parent_url": parent_url, "parent_iid": 530, "child_iid": 544, "release_mode": "shared", "status": "running"}
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.orchestrate_split_plans()
        self.assertEqual(closed_iids, [544])
        self.assertNotIn(child_url, state["origins"])
        self.assertEqual(state["subtasks"], {})
        self.assertEqual(json.loads(reg_path.read_text(encoding="utf-8")), {})

    def test_orchestrate_syncs_done_shared_subtask_label_to_ready_to_ship_and_skips_closed_or_waiting(self) -> None:
        """回归 #19/#20：已合入完成的 shared 子单自动从「状态:开发中」切为「状态:待上线」，不覆写已关闭或「等你处理」子单。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/15"
        c1_url = "https://git.example/frontend/web-v1/-/issues/19"
        c2_url = "https://git.example/frontend/web-v1/-/issues/20"
        c3_url = "https://git.example/frontend/web-v1/-/issues/21"
        c4_url = "https://git.example/frontend/web-v1/-/issues/22"
        task = "frontend-web-v1-15"
        progress_path = self.repo / ".hwf" / "tmp" / task / "progress.json"
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text(json.dumps({
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "main_branch": "main",
            "max_concurrency": 1,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"id": 1, "title": "子1", "state": "done", "child": 19, "child_url": c1_url, "merged_to_release": True},
                {"id": 2, "title": "子2", "state": "done", "child": 20, "child_url": c2_url, "merged_to_release": True},
                {"id": 3, "title": "子3", "state": "done", "child": 21, "child_url": c3_url, "merged_to_release": True},
                {"id": 4, "title": "子4", "state": "running", "child": 22, "child_url": c4_url},
            ],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.state_dir / "split-plans.json").write_text(json.dumps({
            parent_url: {"repo": str(self.repo), "task": task, "progress_file": str(progress_path), "release_mode": "shared"},
        }, ensure_ascii=False), encoding="utf-8")

        issues_db: dict[int, dict[str, Any]] = {
            19: {"iid": 19, "state": "opened", "labels": ["子任务", "状态:开发中"]},
            20: {"iid": 20, "state": "opened", "labels": ["子任务", "状态:等你处理"]},
            21: {"iid": 21, "state": "closed", "labels": ["子任务"]},
            22: {"iid": 22, "state": "opened", "labels": ["子任务", "状态:开发中"]},
        }
        put_calls: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[-1]
                m = re.search(r"/issues/(\d+)", endpoint)
                iid = int(m.group(1)) if m else 0
                if method == "PUT":
                    put_calls.append(endpoint)
                    if iid in issues_db:
                        from urllib.parse import parse_qs, urlsplit
                        qs = parse_qs(urlsplit(endpoint).query)
                        cur = list(issues_db[iid]["labels"])
                        for r in ",".join(qs.get("remove_labels", [])).split(","):
                            if r and r in cur:
                                cur.remove(r)
                        for a in ",".join(qs.get("add_labels", [])).split(","):
                            if a and a not in cur:
                                cur.append(a)
                        issues_db[iid]["labels"] = cur
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if "merge_requests?state=merged" in endpoint:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([
                        {"source_branch": "feat/issue-22", "title": "feat: 子4（#22）"},
                    ]), "")
                if iid in issues_db:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[iid]), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 15,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 10, "mode": INBOX.DELIVER,
                },
                c1_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 19, "repo": str(self.repo),
                    "initiator": "pengjh", "last_note_id": 0, "mode": INBOX.DELIVER,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 15, "release_mode": "shared",
                },
                c2_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 20, "repo": str(self.repo),
                    "initiator": "pengjh", "last_note_id": 0, "mode": INBOX.DELIVER,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 15, "release_mode": "shared",
                },
                c4_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 22, "repo": str(self.repo),
                    "initiator": "pengjh", "last_note_id": 0, "mode": INBOX.DELIVER,
                    "is_subtask": True, "parent_url": parent_url, "parent_iid": 15, "release_mode": "shared",
                },
            },
            "closed_origins": {
                c3_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 21, "closed_at": 1.0},
            },
            "subtasks": {
                c1_url: {"parent_url": parent_url, "parent_iid": 15, "child_iid": 19, "release_mode": "shared", "status": "done"},
                c2_url: {"parent_url": parent_url, "parent_iid": 15, "child_iid": 20, "release_mode": "shared", "status": "done"},
                c4_url: {"parent_url": parent_url, "parent_iid": 15, "child_iid": 22, "release_mode": "shared", "status": "running"},
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.deliver = lambda *_a, **_kw: "sent"  # type: ignore[method-assign]
        # 模拟 poll_origins 已缓存过 labels_seen（含同轮刚关闭的 #21）
        inbox.labels_seen[c1_url] = ["子任务", "状态:开发中"]
        inbox.labels_seen[c2_url] = ["子任务", "状态:等你处理"]
        inbox.labels_seen[c3_url] = ["子任务"]

        inbox.orchestrate_split_plans()
        # #19（已 done 旧标签开发中）与 #22（刚合入转 done）均自动切为「状态:待上线」且不加「需求」
        self.assertEqual(issues_db[19]["labels"], ["子任务", "状态:待上线"])
        self.assertEqual(issues_db[22]["labels"], ["子任务", "状态:待上线"])
        # #20 保持人工「状态:等你处理」不被覆盖；#21 已关闭绝不被重新打标签
        self.assertEqual(issues_db[20]["labels"], ["子任务", "状态:等你处理"])
        self.assertEqual(issues_db[21]["labels"], ["子任务"])
        self.assertFalse(any("/issues/20" in ep for ep in put_calls))
        self.assertFalse(any("/issues/21" in ep for ep in put_calls))

        # 幂等：下一轮不再对已同步的 #19 / #22 发 PUT
        puts_before = len(put_calls)
        inbox.orchestrate_split_plans()
        self.assertEqual(len(put_calls), puts_before)

    def test_reap_idle_schedulers_closes_all_finished_by_default_and_supports_explicit_keep(self) -> None:
        """默认每仓保留 0 个：已完工的子单与普通单调度者全部自动关闭；显式配置保留 1 个时兼容保留最近活跃者；在途/多窗格 tab/未关单绝不误关。"""
        # 造 6 个调度者：
        # p1: shared 子单 #542 已 done（子单 issue 仍 opened）→ 应立即关闭（subtask）
        # p2: independent 子单 #543 已 done 但 issue 仍 opened → 必须保留直到用户关单
        # p3: independent 子单 #544 已 closed（在 closed_origins 中）→ 应立即关闭（subtask）
        # p4: 普通单 #540 已 closed（较早活跃）→ 默认关闭；keep=1 时亦作为多余空闲关闭
        # p5: 普通单 #545 已 closed（最近活跃）→ 默认关闭；仅在显式配置 max_idle_schedulers_per_repo=1 时保留
        # p6: 普通单 #546 已 closed，但同 tab 内还有另一个窗格 → 必须跳过保护
        index_dir = self.repo / ".hwf" / "tmp"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "INDEX.md").write_text(
            "# 调度登记\n\n"
            "| 任务标识 | 需求摘要 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `frontend-web-v1-542` | #542 | `delivery-scheduler-w18-p1` / `w18:p1` | done（已合入 release-530） |\n"
            "| `frontend-web-v1-543` | #543 | `delivery-scheduler-w18-p2` / `w18:p2` | done（待用户关单） |\n"
            "| `frontend-web-v1-544` | #544 | `delivery-scheduler-w18-p3` / `w18:p3` | closed |\n"
            "| `frontend-web-v1-540` | #540 | `delivery-scheduler-w18-p4` / `w18:p4` | closed |\n"
            "| `frontend-web-v1-545` | #545 | `delivery-scheduler-w18-p5` / `w18:p5` | closed |\n"
            "| `frontend-web-v1-546` | #546 | `delivery-scheduler-w18-p6` / `w18:p6` | closed |\n",
            encoding="utf-8",
        )

        terminals = [
            {"name": f"delivery-scheduler-w18-p{i}", "pane_id": f"w18:p{i}", "workspace_id": "w18",
             "tab_id": f"w18:t{i}", "cwd": str(self.repo), "agent_status": "idle"}
            for i in range(1, 7)
        ] + [
            {"pane_id": "w18:p6b", "workspace_id": "w18", "tab_id": "w18:t6"},  # 同 tab 额外终端保护 p6
            {"pane_id": "w18:p0", "workspace_id": "w18", "tab_id": "w18:t0"},   # 常驻桥接终端
        ]

        closed_panes: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, terminals, closed=closed_panes)
            if hc_res is not None:
                return hc_res
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        u542 = "https://git.bootingai.net/frontend/web-v1/-/issues/542"
        u543 = "https://git.bootingai.net/frontend/web-v1/-/issues/543"
        u544 = "https://git.bootingai.net/frontend/web-v1/-/issues/544"

        def make_state() -> dict[str, Any]:
            return {
                "origins": {
                    u542: {"project": "frontend/web-v1", "project_id": 10, "iid": 542, "repo": str(self.repo),
                           "is_subtask": True, "release_mode": "shared"},
                    u543: {"project": "frontend/web-v1", "project_id": 10, "iid": 543, "repo": str(self.repo),
                           "is_subtask": True, "release_mode": "independent"},
                },
                "closed_origins": {
                    u544: {"project": "frontend/web-v1", "project_id": 10, "iid": 544, "repo": str(self.repo),
                           "is_subtask": True, "release_mode": "independent"},
                },
                "scheduler_sessions": {
                    "w18:p1": {"last_activity_at": 100.0},
                    "w18:p4": {"last_activity_at": 200.0},
                    "w18:p5": {"last_activity_at": 500.0},
                },
                "launched_at": {"old-task": 100.0},
            }

        # 1. 默认配置（max_idle_schedulers_per_repo = 0）：关闭全部已完工调度者（p1、p3、p4、p5）
        state = make_state()
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: 1000.0
        self.assertEqual(inbox.max_idle_schedulers_per_repo, 0)

        # 刚走入口的宽限期内绝不回收
        state["launched_at"]["fresh"] = 950.0
        self.assertEqual(inbox.reap_idle_schedulers(), [])
        self.assertEqual(closed_panes, [])

        del state["launched_at"]["fresh"]
        reaped = inbox.reap_idle_schedulers()
        self.assertEqual(
            set(reaped),
            {"delivery-scheduler-w18-p1", "delivery-scheduler-w18-p3",
             "delivery-scheduler-w18-p4", "delivery-scheduler-w18-p5"},
        )
        self.assertEqual(set(closed_panes), {"w18:p1", "w18:p3", "w18:p4", "w18:p5"})
        for pid in ("w18:p1", "w18:p4", "w18:p5"):
            self.assertNotIn(pid, state["scheduler_sessions"])

        # 2. 显式配置 max_idle_schedulers_per_repo = 1：仍兼容保留最近活跃的普通空闲调度者 p5
        closed_panes.clear()
        state_keep = make_state()
        inbox_keep = INBOX.Inbox({**CONFIG, "max_idle_schedulers_per_repo": 1}, state_keep, run=fake_run, jev=None)
        inbox_keep.now = lambda: 1000.0
        reaped_keep = inbox_keep.reap_idle_schedulers()
        self.assertEqual(
            set(reaped_keep),
            {"delivery-scheduler-w18-p1", "delivery-scheduler-w18-p3", "delivery-scheduler-w18-p4"},
        )
        self.assertEqual(set(closed_panes), {"w18:p1", "w18:p3", "w18:p4"})
        self.assertIn("w18:p5", state_keep["scheduler_sessions"])

    def test_reap_idle_schedulers_ignores_superseded_open_row(self) -> None:
        """被其他调度者接手并收尾的任务，其历史旧行仍写 in-progress 时，不再阻碍原调度者自动回收。"""
        index_dir = self.repo / ".hwf" / "tmp"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "INDEX.md").write_text(
            "# 调度登记\n\n"
            "| 任务标识 | 需求摘要 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `frontend-web-v1-309` | #309 旧 | `delivery-scheduler-w18-pa` / `w18:pA` | in-progress |\n"
            "| `frontend-web-v1-309` | #309 新 | `delivery-scheduler-w18-pb` / `w18:pB` | done |\n",
            encoding="utf-8",
        )
        terminals = [
            {"name": "delivery-scheduler-w18-pa", "pane_id": "w18:pA", "workspace_id": "w18",
             "tab_id": "w18:tA", "cwd": str(self.repo), "agent_status": "idle"},
            {"pane_id": "w18:p0", "workspace_id": "w18", "tab_id": "w18:t0"},
        ]
        closed_panes: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, terminals, closed=closed_panes)
            if hc_res is not None:
                return hc_res
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        inbox = INBOX.Inbox(CONFIG, {}, run=fake_run, jev=None)
        inbox.now = lambda: 1000.0
        self.assertEqual(inbox.reap_idle_schedulers(), ["delivery-scheduler-w18-pa"])
        self.assertEqual(closed_panes, ["w18:pA"])

    def test_reap_idle_schedulers_respects_claims_and_live_subagents(self) -> None:
        """占座期内的调度者与名下仍有存活子代理的调度者，即使对应已完工子单也绝不关闭。"""
        index_dir = self.repo / ".hwf" / "tmp"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "INDEX.md").write_text(
            "# 调度登记\n\n"
            "| 任务标识 | 需求摘要 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `frontend-web-v1-601` | #601 | `delivery-scheduler-w1-p1` / `w1:p1` | done |\n"
            "| `frontend-web-v1-602` | #602 | `delivery-scheduler-w2-p1` / `w2:p1` | done |\n",
            encoding="utf-8",
        )
        terminals = [
            {"name": "delivery-scheduler-w1-p1", "pane_id": "w1:p1", "workspace_id": "w1",
             "tab_id": "w1:t1", "cwd": str(self.repo), "agent_status": "idle"},
            {"name": "delivery-scheduler-w2-p1", "pane_id": "w2:p1", "workspace_id": "w2",
             "tab_id": "w2:t1", "cwd": str(self.repo), "agent_status": "idle"},
            {"name": "i602-dev", "pane_id": "w2:p2", "workspace_id": "w2",
             "parent": "w2:p1", "cwd": str(self.repo), "agent_status": "idle"},  # 挂载在 w2:p1 下的存活子代理
            {"pane_id": "w1:p0", "workspace_id": "w1", "tab_id": "w1:t0"},
        ]
        claims_file = self.state_dir / "scheduler-claims.json"
        claims_file.write_text(json.dumps({"w1:p1": 950.0}), encoding="utf-8")

        closed_panes: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, terminals, closed=closed_panes)
            if hc_res is not None:
                return hc_res
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        u601 = "https://git.bootingai.net/frontend/web-v1/-/issues/601"
        u602 = "https://git.bootingai.net/frontend/web-v1/-/issues/602"
        state: dict[str, Any] = {
            "closed_origins": {
                u601: {"project": "frontend/web-v1", "project_id": 10, "iid": 601, "repo": str(self.repo), "is_subtask": True},
                u602: {"project": "frontend/web-v1", "project_id": 10, "iid": 602, "repo": str(self.repo), "is_subtask": True},
            },
        }
        fs = INBOX.find_scheduler_module()
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: 1000.0
        with unittest.mock.patch.object(fs, "CLAIMS_PATH", claims_file):
            self.assertEqual(inbox.reap_idle_schedulers(), [])
            self.assertEqual(closed_panes, [])
            # 占座期内同样跳过 rotate_oversized_idle_schedulers，不误清刚分配的调度者
            state["scheduler_sessions"] = {"w1:p1": {"started_at": 100.0, "turns": 3, "last_activity_at": 200.0}}
            self.assertEqual(inbox.rotate_oversized_idle_schedulers(), [])

            # 占座过期后，w1:p1 可安全关闭，w2:p1 因名下仍有存活子代理仍不关闭
            claims_file.write_text(json.dumps({"w1:p1": 100.0}), encoding="utf-8")
            self.assertEqual(inbox.reap_idle_schedulers(), ["delivery-scheduler-w1-p1"])
            self.assertEqual(closed_panes, ["w1:p1"])

    def test_poll_closes_finished_normal_scheduler_without_spurious_clear_during_grace(self) -> None:
        """默认 keep=0：启动宽限期内暂缓关闭也暂缓 /clear；宽限期过后直接关闭 tab，不再清脑留空壳。"""
        index_dir = self.repo / ".hwf" / "tmp"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "INDEX.md").write_text(
            "# 调度登记\n\n"
            "| 任务标识 | 需求摘要 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `frontend-web-v1-701` | #701 | `delivery-scheduler-w18-p70` / `w18:p70` | closed |\n",
            encoding="utf-8",
        )
        terminals = [
            {"name": "delivery-scheduler-w18-p70", "pane_id": "w18:p70", "workspace_id": "w18",
             "tab_id": "w18:t70", "cwd": str(self.repo), "agent_status": "idle"},
            {"pane_id": "w18:p0", "workspace_id": "w18", "tab_id": "w18:t0"},
        ]
        closed_panes: list[str] = []
        reset_panes: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, terminals, closed=closed_panes)
            if hc_res is not None:
                return hc_res
            if len(cmd) >= 2 and cmd[1].endswith("reset-session.py"):
                reset_panes.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, "agy-cleared:1\n", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        now_box = [1000.0]
        state: dict[str, Any] = {
            "origins": {},
            "launched_at": {"other-fresh": 950.0},
            "scheduler_sessions": {
                "w18:p70": {"started_at": 100.0, "turns": 3, "last_activity_at": 500.0},
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.me_id = 1
        inbox.now = lambda: now_box[0]  # type: ignore[method-assign]
        with patch.object(inbox, "notify_protocol_change"), \
             patch.object(inbox, "track_reopened"), \
             patch.object(inbox, "poll_api", return_value=[]), \
             patch.object(inbox, "poll_origins", return_value={}), \
             patch.object(inbox, "orchestrate_split_plans", return_value=0), \
             patch.object(inbox, "poll_followed"), \
             patch.object(inbox, "poll_user_items"), \
             patch.object(inbox, "prune_closed_watched"), \
             patch.object(inbox, "maybe_clean_tmp"):
            # 1. 宽限期内：既不关也不白跑 reset-session.py
            inbox.poll()
            self.assertEqual(closed_panes, [])
            self.assertEqual(reset_panes, [])

            # 2. 宽限期结束后：直接关闭 tab，依然不白跑 reset-session.py
            now_box[0] = 1200.0
            inbox.poll()
            self.assertEqual(closed_panes, ["w18:p70"])
            self.assertEqual(reset_panes, [])
            self.assertNotIn("w18:p70", state["scheduler_sessions"])

    def test_ensure_child_issue_and_comment_send_long_body_via_json_input(self) -> None:
        """回归 #521：创建子单和发表评论必须走 JSON 请求体（--input + Content-Type），避免长描述触发 HTTP/2 ENHANCE_YOUR_CALM。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/521"
        long_items = [f"验收点 {i}：" + ("验证长中文验收条件与边界行为回归测试" * 20) for i in range(1, 12)]
        long_comment = "长评论回执：\n" + ("这是一段超过 12KB 的评论内容用于验证请求体传参。" * 200)
        captured: list[tuple[str, str, dict[str, Any], Path]] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "GET":
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                self.assertNotIn("?", endpoint)
                payload = FakeWorld._read_json_input(cmd)
                input_file = Path(cmd[cmd.index("--input") + 1])
                captured.append((method, endpoint, payload, input_file))
                if endpoint == "projects/10/issues":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": 554, "state": "opened", "labels": ["子任务", "状态:待开始"],
                            "web_url": "https://git.example/frontend/web-v1/-/issues/554",
                        }), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 999}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        inbox = INBOX.Inbox(CONFIG, {"origins": {}}, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.me_id = 42
        parent_origin = {"project": "frontend/web-v1", "project_id": 10, "iid": 521, "repo": str(self.repo)}
        plan = {"issue": parent_url, "release_mode": "shared", "approved_by": f"{parent_url}#note_1"}
        step: dict[str, Any] = {
            "title": "画布核心模块拆解",
            "state": "pending",
            "blocked_by": [1],
            "writable_files": ["src/views/canvas/index.vue"],
            "acceptance": long_items,
        }

        child_iid, child_url = inbox._ensure_child_issue(parent_origin, plan, step, 2)
        self.assertEqual(child_iid, 554)
        self.assertEqual(child_url, "https://git.example/frontend/web-v1/-/issues/554")
        inbox.comment({"project_id": 10, "iid": 521}, long_comment)

        self.assertEqual(len(captured), 3)
        m1, ep1, p1, tmp1 = captured[0]
        self.assertEqual((m1, ep1), ("POST", "projects/10/issues"))
        self.assertEqual(p1["title"], "[父#521 · 子2] 画布核心模块拆解")
        self.assertEqual(p1["labels"], "子任务,状态:待开始")
        self.assertEqual(p1["assignee_ids"], [42])
        self.assertGreater(len(p1["description"].encode("utf-8")), 10000)
        self.assertIn(long_items[-1], p1["description"])
        self.assertFalse(tmp1.exists())

        # 自动补建父子 GitLab /links 关联
        m_link, ep_link, p_link, tmp_link = captured[1]
        self.assertEqual((m_link, ep_link), ("POST", "projects/10/issues/521/links"))
        self.assertEqual(p_link, {"target_project_id": 10, "target_issue_iid": 554})
        self.assertFalse(tmp_link.exists())

        m2, ep2, p2, tmp2 = captured[2]
        self.assertEqual((m2, ep2), ("POST", "projects/10/issues/521/notes"))
        self.assertEqual(p2, {"body": long_comment})
        self.assertFalse(tmp2.exists())

    def test_split_step_create_failure_escalates_parent_once_and_clears_on_recovery(self) -> None:
        """回归 #521：子单连续建单失败达阈值时必须唤醒父调度者一次兜底（不刷屏），恢复成功后清零失败状态。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/521"
        task = "frontend-web-v1-521"
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "release_branch": "release-521",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_10",
            "steps": [
                {"title": "子1已完成", "state": "done", "child": 553, "blocked_by": []},
                {"title": "子2核心收口", "state": "pending", "blocked_by": [1]},
            ],
        })
        fail_create = True
        deliver_returns: list[Any] = [None, "sent", "sent"]
        parent_wakeups: list[str] = []
        launched: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    if fail_create:
                        return subprocess.CompletedProcess(
                            cmd, 1, "", "http2: server sent GOAWAY and closed the connection; ErrCode=ENHANCE_YOUR_CALM"
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": 554, "state": "opened", "labels": ["子任务", "状态:待开始"],
                            "web_url": "https://git.example/frontend/web-v1/-/issues/554",
                        }), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        def fake_deliver(repo: str, url: str, text: str, mode: str = INBOX.CHAT) -> Any:
            ret = deliver_returns.pop(0) if deliver_returns else "sent"
            if ret is not None:
                parent_wakeups.append(text)
            return ret

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 521,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 10,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.sleep = lambda _s: None
        inbox.now = lambda: 1000.0
        inbox.deliver = fake_deliver  # type: ignore[method-assign]
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append(url or "") or True)  # type: ignore[method-assign]

        fail_key = f"{parent_url}#2"
        # 第 1 次失败：仅累计不升级
        inbox.orchestrate_split_plans()
        self.assertEqual(parent_wakeups, [])
        self.assertEqual(state["split_step_failures"][fail_key]["count"], 1)
        self.assertIsNone(state["split_step_failures"][fail_key]["escalated_at"])

        # 第 2 次失败但 deliver 返回 None（父窗格暂时不可投递）：不标记 escalated_at，下轮继续补发
        inbox.orchestrate_split_plans()
        self.assertEqual(parent_wakeups, [])
        self.assertEqual(state["split_step_failures"][fail_key]["count"], 2)
        self.assertIsNone(state["split_step_failures"][fail_key]["escalated_at"])

        # 第 3 次失败：deliver 成功，唤醒父调度者一次
        inbox.orchestrate_split_plans()
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("[子任务编排阻塞]", parent_wakeups[0])
        self.assertIn("父单 #521 第 2 号子单「子2核心收口」", parent_wakeups[0])
        self.assertIn("ENHANCE_YOUR_CALM", parent_wakeups[0])
        self.assertIn(str(progress_path), parent_wakeups[0])
        self.assertIsNotNone(state["split_step_failures"][fail_key]["escalated_at"])

        # 第 4 次失败：已升级过，绝不重复刷屏
        inbox.orchestrate_split_plans()
        self.assertEqual(len(parent_wakeups), 1)
        self.assertEqual(state["split_step_failures"][fail_key]["count"], 4)

        # 恢复成功：创建并启动 #554，自动清除失败记录
        fail_create = False
        inbox.orchestrate_split_plans()
        self.assertEqual(launched, ["https://git.example/frontend/web-v1/-/issues/554"])
        self.assertNotIn(fail_key, state["split_step_failures"])
        plan_after = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual(plan_after["steps"][1]["state"], "running")
        self.assertEqual(plan_after["steps"][1]["child"], 554)

    def test_split_step_launch_failure_persists_child_and_escalates_parent_once(self) -> None:
        """子单建单成功但连续拉起失败：先落盘 child 编号不重复建单，达阈值后唤醒父调度者一次，恢复后清零。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/522"
        task = "frontend-web-v1-522"
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "release_branch": "release-522",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"title": "子1独立实现", "state": "pending", "blocked_by": []},
                {"title": "子2收口联动", "state": "pending", "blocked_by": [1]},
            ],
        })
        create_calls = 0
        launch_mode = "error"
        parent_wakeups: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal create_calls
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    create_calls += 1
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": 560, "state": "opened", "labels": ["子任务", "状态:待开始"],
                            "web_url": "https://git.example/frontend/web-v1/-/issues/560",
                        }), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        def fake_launch(repo: str, prompt: str, key: str, url: str | None = None) -> bool:
            if launch_mode == "error":
                raise INBOX.InboxError("herdr daemon unavailable")
            if launch_mode == "false":
                return False
            return True

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 522,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: 2000.0
        inbox.launch = fake_launch  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        fail_key = f"{parent_url}#1"
        # 第 1 轮：建单成功落盘 #560，拉起抛错 -> 不重复建单、暂不升级
        inbox.orchestrate_split_plans()
        self.assertEqual(create_calls, 1)
        self.assertEqual(parent_wakeups, [])
        self.assertEqual(json.loads(progress_path.read_text(encoding="utf-8"))["steps"][0]["child"], 560)
        self.assertEqual(state["split_step_failures"][fail_key]["stage"], "launch")
        self.assertEqual(state["split_step_failures"][fail_key]["count"], 1)

        # 第 2 轮：复用已落盘的 #560，launch 返回 False -> 连续 2 次失败，唤醒父调度者一次
        launch_mode = "false"
        inbox.orchestrate_split_plans()
        self.assertEqual(create_calls, 1)
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("拉起子单 #560 独立调度者失败", parent_wakeups[0])
        self.assertIn("失败阶段：launch", parent_wakeups[0])

        # 第 3 轮：继续失败，不重复唤醒
        inbox.orchestrate_split_plans()
        self.assertEqual(len(parent_wakeups), 1)

        # 第 4 轮：launch 恢复成功 -> 进入 running 并清除失败记录
        launch_mode = "ok"
        inbox.orchestrate_split_plans()
        self.assertEqual(create_calls, 1)
        self.assertNotIn(fail_key, state["split_step_failures"])
        self.assertEqual(json.loads(progress_path.read_text(encoding="utf-8"))["steps"][0]["state"], "running")

    def test_ensure_child_issue_blocks_duplicate_existing_subtask_and_escalates_once(self) -> None:
        """回归 #607/#650/#651：父单下已存在同标题历史子单时，收件箱立即拦截并首次告警父调度者，支持显式退路或回填恢复。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/607"
        task = "frontend-web-v1-607"
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_37090",
            "steps": [
                {"title": "底座令牌对齐、领域色补齐与画布选区蓝迁移", "state": "pending", "blocked_by": []},
                {"title": "[第三批 P2-C1] 底座样式收口", "state": "pending", "blocked_by": []},
            ],
        })
        created_titles: list[str] = []
        parent_wakeups: list[str] = []
        launched: list[str] = []
        next_iid = 651

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "GET" and endpoint.startswith("projects/10/issues?state=all"):
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{
                            "iid": 608,
                            "state": "closed",
                            "title": "[父#607 · 子1] 底座令牌对齐、领域色补齐与画布选区蓝迁移",
                            "web_url": "https://git.example/frontend/web-v1/-/issues/608",
                        }]), ""
                    )
                if method == "POST" and endpoint == "projects/10/issues":
                    payload = FakeWorld._read_json_input(cmd)
                    created_titles.append(str(payload.get("title") or ""))
                    next_iid += 1
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": next_iid, "state": "opened", "labels": ["子任务", "状态:待开始"],
                            "web_url": f"https://git.example/frontend/web-v1/-/issues/{next_iid}",
                        }), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 607,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 37090,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: 3000.0
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append(url or "") or True)  # type: ignore[method-assign]

        # 第 1 轮：step 1 命中历史已关闭子单 #608 被拦截并立即告警父调度者一次；step 2 不重名正常建单 #652
        inbox.orchestrate_split_plans()
        self.assertEqual(created_titles, ["[父#607 · 子2] [第三批 P2-C1] 底座样式收口"])
        self.assertEqual(launched, ["https://git.example/frontend/web-v1/-/issues/652"])
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("命中已有同标题子单", parent_wakeups[0])
        self.assertIn("#608", parent_wakeups[0])
        self.assertIn("allow_duplicate=true", parent_wakeups[0])
        self.assertEqual(state["split_step_failures"][f"{parent_url}#1"]["stage"], "duplicate")

        # 第 2 轮：仍被拦截但绝不重复刷屏告警
        inbox.orchestrate_split_plans()
        self.assertEqual(len(created_titles), 1)
        self.assertEqual(len(parent_wakeups), 1)

        # 第 3 轮：显式退路 allow_duplicate=True 放行建单并自动清除失败记录
        cur = json.loads(progress_path.read_text(encoding="utf-8"))
        cur["steps"][0]["allow_duplicate"] = True
        progress_path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        inbox.orchestrate_split_plans()
        self.assertEqual(len(created_titles), 2)
        self.assertNotIn(f"{parent_url}#1", state["split_step_failures"])

    def test_orchestrate_split_plans_merges_concurrent_progress_json_update_without_clobbering(self) -> None:
        """收件箱建单期间外部更新了 progress.json 时，写回仅增量合并而不把外部新计划/已锁正的 done 步骤冲回旧快照。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/608"
        task = "frontend-web-v1-608"
        progress_path = self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"id": 1, "title": "旧步A", "state": "pending", "blocked_by": []},
                {"id": 2, "title": "新步B", "state": "pending", "blocked_by": []},
            ],
        })
        next_iid = 700

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    next_iid += 1
                    iid = next_iid
                    if iid == 701:
                        # 模拟收件箱刚建出 #701 期间，父调度者已把 step 1 恢复为历史 #501 done 并追加 step 3
                        extern = json.loads(progress_path.read_text(encoding="utf-8"))
                        extern["steps"][0].update({"state": "done", "status": "已完成", "child": 501, "merged_to_main": True})
                        extern["steps"].append({"id": 3, "title": "外部追加步C", "state": "pending", "blocked_by": [2]})
                        progress_path.write_text(json.dumps(extern, ensure_ascii=False, indent=2), encoding="utf-8")
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": iid, "state": "opened", "labels": ["子任务", "状态:待开始"],
                            "web_url": f"https://git.example/frontend/web-v1/-/issues/{iid}",
                        }), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 608,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: True  # type: ignore[method-assign]

        inbox.orchestrate_split_plans()
        saved = json.loads(progress_path.read_text(encoding="utf-8"))
        # 外部追加的 step 3 完整保留，step 1 的 done + #501 未被冲掉，step 2 正常合入新拉起的 #702
        self.assertEqual(len(saved["steps"]), 3)
        self.assertEqual(saved["steps"][0]["state"], "done")
        self.assertEqual(saved["steps"][0]["child"], 501)
        self.assertEqual(saved["steps"][1]["state"], "running")
        self.assertEqual(saved["steps"][1]["child"], 702)
        self.assertEqual(saved["steps"][2]["title"], "外部追加步C")

    def test_closed_subtask_comment_not_resurrected_by_handle_mention_or_poll_followed(self) -> None:
        """回归 #651：已关闭子单收到 @ 提及或非 /status 评论时，handle_mention 写入 forwarded 且 poll_followed 同步拦截不复活调度者。"""
        closed_url = "https://git.example/frontend/web-v1/-/issues/651"
        now = 1_800_000_000.0
        note_ts = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 5))
        launched: list[str] = []
        posted_comments: list[str] = []
        done_todos: list[int] = []

        notes_by_iid = [
            {"id": 37121, "author": {"username": "pengjh"}, "body": "@pjhagent 怎么重复派单了？", "system": False, "created_at": note_ts},
            {"id": 37122, "author": {"username": "pengjh"}, "body": "追问一句，不用重启", "system": False, "created_at": note_ts},
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[-1]
                if method == "POST" and endpoint.endswith("/mark_as_done"):
                    done_todos.append(int(endpoint.split("/")[1]))
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if method == "POST" and "/notes" in endpoint:
                    posted_comments.append(endpoint)
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if method == "GET" and endpoint == "projects/frontend%2Fweb-v1":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"id": 10, "path_with_namespace": "frontend/web-v1", "archived": False}), ""
                    )
                if method == "GET" and endpoint.startswith("issues?scope=all") and "author_username=pjhagent" in endpoint:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([{
                        "iid": 651, "project_id": 10, "web_url": closed_url,
                        "state": "closed", "labels": ["子任务"], "updated_at": note_ts,
                    }]), "")
                if method == "GET" and endpoint.startswith("projects/10/issues/651/notes?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(notes_by_iid), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        cfg = {
            **CONFIG,
            "projects": {},
            "code_root": str(self.tmp / "code"),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {
            "origins": {},
            "closed_origins": {closed_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 651, "repo": str(self.repo), "is_subtask": True}},
            "follow_since": now - 60,
            "followed_pruned_at": now,
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append(key) or True)  # type: ignore[method-assign]

        # 1. handle_mention 跳过已关闭 #651 的 #37121 并同步记入 forwarded
        inbox.handle_mention({
            "id": 9001,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{closed_url}#note_37121",
            "body": "@pjhagent 怎么重复派单了？",
            "author": {"username": "pengjh"},
            "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
            "target": {"iid": 651, "project_id": 10, "title": "[父#607 · 子9]", "state": "closed", "labels": ["子任务"], "web_url": closed_url},
        })
        self.assertEqual(done_todos, [9001])
        self.assertIn(37121, state["forwarded"])

        # 2. poll_followed 即使按 author_username=机器人捞回已关闭子单 #651，也不会拉起调度者或回复评论
        with patch.object(INBOX.time, "time", return_value=now):
            inbox.poll_followed()
        self.assertEqual(launched, [])
        self.assertEqual(posted_comments, [])
        self.assertIn(37122, state["forwarded"])

    def test_idle_rotation_clears_stale_task_binding_and_auto_clear_heals_from_index(self) -> None:
        """回归 #651/#652：空闲轮转必须清空旧任务绑定；历史残留脏绑定在 auto_clear_long_schedulers 中按 INDEX.md 自动自愈。"""
        task_652 = "frontend-web-v1-652"
        url_652 = "https://git.example/frontend/web-v1/-/issues/652"
        index_file = self.repo / ".hwf" / "tmp" / "INDEX.md"
        index_file.parent.mkdir(parents=True, exist_ok=True)
        index_file.write_text(
            "# 交付索引\n\n"
            "| 任务标识 | 需求 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            f"| `{task_652}` | [父#607 · 子19] C1 | `delivery-scheduler-dacdde` / `t16w` | in-progress |\n",
            encoding="utf-8",
        )
        state_652 = self.repo / ".hwf" / "tmp" / task_652 / "STATE.md"
        state_652.parent.mkdir(parents=True, exist_ok=True)
        state_652.write_text("# STATE\n- 当前阶段：开发中\n", encoding="utf-8")

        agents_payload = [
            {"name": "delivery-scheduler-idle1", "pane_id": "t16a", "agent_status": "idle", "agent_session": None},
            {"name": "delivery-scheduler-dacdde", "pane_id": "t16w", "agent_status": "working", "agent_session": None},
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, agents_payload)
            if hc_res is not None:
                return hc_res
            if len(cmd) >= 2 and cmd[1].endswith("reset-session.py"):
                return subprocess.CompletedProcess(cmd, 0, "cleared-agy\n", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        now = 1_800_000_000.0
        state: dict[str, Any] = {
            "origins": {
                url_652: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 652,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER,
                }
            },
            "scheduler_sessions": {
                "t16a": {
                    "started_at": now - 600, "turns": 2, "last_activity_at": now - 60,
                    "name": "delivery-scheduler-idle1",
                    "task": "frontend-web-v1-650", "repo": str(self.repo),
                    "url": "https://git.example/frontend/web-v1/-/issues/650",
                },
                "t16w": {
                    "started_at": now - 60, "turns": 1, "last_activity_at": now - 60,
                    "name": "delivery-scheduler-dacdde",
                    "task": "frontend-web-v1-651", "repo": str(self.repo),
                    "url": "https://git.example/frontend/web-v1/-/issues/651",
                },
            },
        }
        inbox = INBOX.Inbox(
            {**CONFIG, "projects": {"frontend/web-v1": str(self.repo)}},
            state, run=fake_run, jev=None,
        )
        inbox.now = lambda: now  # type: ignore[method-assign]

        # 1. 空闲轮转 t16a 后，旧任务的 task/repo/url 必须全部清空，只保留 name 与清零计数
        rotated = inbox.rotate_oversized_idle_schedulers()
        self.assertEqual(rotated, ["delivery-scheduler-idle1"])
        self.assertEqual(state["scheduler_sessions"]["t16a"]["turns"], 0)
        self.assertEqual(state["scheduler_sessions"]["t16a"].get("name"), "delivery-scheduler-idle1")
        for stale in ("task", "repo", "url"):
            self.assertNotIn(stale, state["scheduler_sessions"]["t16a"])

        # 2. auto_clear_long_schedulers 即使 t16w 正在 working，也按 INDEX.md 自动把残留的 #651 纠偏为 #652
        inbox.auto_clear_long_schedulers()
        self.assertEqual(state["scheduler_sessions"]["t16w"]["task"], task_652)
        self.assertEqual(state["scheduler_sessions"]["t16w"]["url"], url_652)

    def test_prune_closed_watched_evicts_deleted_issue_404_and_keeps_unconfirmed(self) -> None:
        open_url = "https://git.example/frontend/web-v1/-/issues/556"
        closed_url = "https://git.example/frontend/web-v1/-/issues/485"
        deleted_url = "https://git.example/frontend/web-v1/-/issues/539"
        flaky_url = "https://git.example/frontend/web-v1/-/issues/557"
        queries: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                endpoint = cmd[-1]
                queries.append(endpoint)
                if endpoint.startswith("projects/frontend%2Fweb-v1/issues?state=all"):
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        json.dumps([
                            {"iid": 556, "web_url": open_url, "state": "opened"},
                            {"iid": 485, "web_url": closed_url, "state": "closed"},
                        ]),
                        "",
                    )
                if endpoint == "projects/frontend%2Fweb-v1/issues/539":
                    return subprocess.CompletedProcess(cmd, 1, "", "glab: 404 Not found (HTTP 404)")
                if endpoint == "projects/frontend%2Fweb-v1/issues/557":
                    return subprocess.CompletedProcess(cmd, 1, "", "glab: 500 Internal Server Error (HTTP 500)")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {
            "origins": {},
            "followed": {deleted_url: {"project": "frontend/web-v1", "iid": 539}},
            "watched_issues": {
                open_url: {"url": open_url, "project": "frontend/web-v1", "project_id": 10, "iid": 556,
                           "title": "在途", "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:1", "status": "active"},
                closed_url: {"url": closed_url, "project": "frontend/web-v1", "project_id": 10, "iid": 485,
                             "title": "已关闭", "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:2", "status": "standby"},
                deleted_url: {"url": deleted_url, "project": "frontend/web-v1", "project_id": 10, "iid": 539,
                              "title": "已删除", "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:3", "status": "standby"},
                flaky_url: {"url": flaky_url, "project": "frontend/web-v1", "project_id": 10, "iid": 557,
                            "title": "复核失败", "kind": "assigned_user", "actor": "nm", "event_key": "user-todo:4", "status": "active"},
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        evicted = inbox.prune_closed_watched(1_800_000_000.0)
        self.assertEqual(set(evicted), {closed_url, deleted_url})
        self.assertEqual(set(state["watched_issues"]), {open_url, flaky_url})
        self.assertNotIn(deleted_url, state["followed"])
        self.assertIn("projects/frontend%2Fweb-v1/issues/539", queries)
        self.assertIn("projects/frontend%2Fweb-v1/issues/557", queries)

    def test_poll_origin_evicts_deleted_issue_404(self) -> None:
        deleted_url = "https://git.example/frontend/web-v1/-/issues/539"

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                return subprocess.CompletedProcess(cmd, 1, "", "glab: 404 Not found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        cfg = {
            "host": "git.example",
            "agent_user": "pjhagent",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {
            "origins": {
                deleted_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 539,
                              "repo": str(self.tmp), "initiator": "pengjh", "last_note_id": 1},
            },
            "watched_issues": {
                deleted_url: {"url": deleted_url, "project": "frontend/web-v1", "project_id": 10, "iid": 539,
                              "title": "已删除", "kind": "assigned_agent", "actor": "pengjh", "event_key": "todo:1", "status": "active"},
            },
            "subtasks": {deleted_url: {"parent": "https://git.example/frontend/web-v1/-/issues/500"}},
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.poll_origin(deleted_url, state["origins"][deleted_url])
        self.assertNotIn(deleted_url, state["origins"])
        self.assertNotIn(deleted_url, state["watched_issues"])
        self.assertNotIn(deleted_url, state["subtasks"])

    def test_poll_ignores_bot_and_configured_ignored_actors_in_dynamic_mode(self) -> None:
        launched: list[str] = []
        todos_payload = [
            {
                "id": 901,
                "action_name": "mentioned",
                "target_url": "https://git.example/frontend/design-spec/-/issues/4",
                "project": {"path_with_namespace": "frontend/design-spec"},
                "author": {"username": "ci-helper", "bot": False},
                "target": {"iid": 4, "project_id": 204, "state": "opened", "title": "[例外] 自动登记", "description": "提出人：@agent"},
            },
            {
                "id": 902,
                "action_name": "mentioned",
                "target_url": "https://git.example/frontend/design-spec/-/issues/5",
                "project": {"path_with_namespace": "frontend/design-spec"},
                "author": {"username": "project_204_bot", "bot": True},
                "target": {"iid": 5, "project_id": 204, "state": "opened", "title": "bot 自动建单", "description": "提及 @agent"},
            },
            {
                "id": 903,
                "action_name": "mentioned",
                "target_url": "https://git.example/frontend/design-spec/-/issues/6",
                "project": {"path_with_namespace": "frontend/design-spec"},
                "author": {"username": "colleague", "bot": False},
                "target": {"iid": 6, "project_id": 204, "state": "opened", "title": "真人同事提需求", "description": "@agent 帮我看下"},
            },
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                path = cmd[-1]
                if path == "user":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"username": "agent", "id": 71}), "")
                if path == "projects/frontend%2Fdesign-spec":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"id": 204, "path_with_namespace": "frontend/design-spec", "archived": False}), ""
                    )
                if path.startswith("todos?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(todos_payload), "")
                if "/notes?" in path:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if path.endswith("/mark_as_done"):
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        repo_dir = self.tmp / "design-spec"
        repo_dir.mkdir()
        cfg = {
            "host": "git.example",
            "allowed_users": ["owner"],
            "ignored_actors": ["CI-Helper"],
            "label": "herdr-auto",
            "projects": {"frontend/design-spec": str(repo_dir)},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local.json"),
        }
        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.notify_protocol_change = lambda: None  # type: ignore[method-assign]
        inbox.track_reopened = lambda: None  # type: ignore[method-assign]
        inbox.poll_origins = lambda: {}  # type: ignore[method-assign]
        inbox.orchestrate_split_plans = lambda: None  # type: ignore[method-assign]
        inbox.poll_followed = lambda _shared=None: None  # type: ignore[method-assign]
        inbox.poll_user_items = lambda: None  # type: ignore[method-assign]
        inbox.prune_closed_watched = lambda _now: []  # type: ignore[method-assign]
        inbox.reap_idle_schedulers = lambda: None  # type: ignore[method-assign]
        inbox.rotate_oversized_idle_schedulers = lambda: None  # type: ignore[method-assign]
        inbox.auto_clear_long_schedulers = lambda: None  # type: ignore[method-assign]
        inbox.maybe_clean_tmp = lambda _now: None  # type: ignore[method-assign]
        inbox.launch = lambda _repo, _task, url, _origin: (launched.append(url) or True)  # type: ignore[method-assign]

        inbox.poll()
        self.assertEqual(launched, ["https://git.example/frontend/design-spec/-/issues/6"])
        self.assertEqual(list(state["origins"]), ["https://git.example/frontend/design-spec/-/issues/6"])

        # load_config 合并 shared 与 local 中的 ignored_actors 并集
        shared_p = self.tmp / "shared.json"
        local_p = self.tmp / "local_merge.json"
        shared_p.write_text(json.dumps({"host": "git.example", "allowed_users": ["owner"], "ignored_actors": ["bot-a"]}))
        local_p.write_text(json.dumps({"projects": {}, "ignored_actors": ["bot-b", "bot-a"]}))
        merged = INBOX.load_config(shared_p, local_p)
        assert merged is not None
        self.assertEqual(merged["ignored_actors"], ["bot-a", "bot-b"])

    def test_poll_isolates_poll_user_items_on_jitter_but_skips_on_server_overload(self) -> None:
        """前面多项目轮询遇到 TLS/DNS 抖动时仍要补扫本人待办并落盘，但服务端 429/5xx 过载时不继续补发请求。"""
        user_todo = {
            "id": 951,
            "action_name": "assigned",
            "target_url": "https://git.example/frontend/app/-/work_items/42",
            "project": {"path_with_namespace": "frontend/app"},
            "author": {"username": "service-bot"},
            "body": "新登记需求待处理",
            "target": {
                "iid": 42,
                "project_id": 10,
                "state": "opened",
                "title": "新登记需求待处理",
                "web_url": "https://git.example/frontend/app/-/work_items/42",
            },
        }
        repo_dir = self.tmp / "app-iso"
        repo_dir.mkdir()
        cfg = {
            "host": "git.example",
            "allowed_users": ["owner"],
            "label": "herdr-auto",
            "projects": {"frontend/app": str(repo_dir)},
            "dynamic_projects": True,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local_iso.json"),
            "user_token": "tok-user",
        }

        def make_inbox(state: dict[str, Any], run_fn: Any) -> Any:
            inbox = INBOX.Inbox(cfg, state, run=run_fn, jev=None)
            inbox.me = "agent"
            inbox.me_id = 71
            inbox.sleep = lambda _s: None  # type: ignore[method-assign]
            inbox.now = lambda: 2000.0  # type: ignore[method-assign]
            inbox.notify_protocol_change = lambda: None  # type: ignore[method-assign]
            inbox.track_reopened = lambda: None  # type: ignore[method-assign]
            inbox.orchestrate_split_plans = lambda: None  # type: ignore[method-assign]
            inbox.poll_followed = lambda _shared=None: None  # type: ignore[method-assign]
            inbox.prune_closed_watched = lambda _now: []  # type: ignore[method-assign]
            inbox.reap_idle_schedulers = lambda: None  # type: ignore[method-assign]
            inbox.rotate_oversized_idle_schedulers = lambda: None  # type: ignore[method-assign]
            inbox.auto_clear_long_schedulers = lambda: None  # type: ignore[method-assign]
            inbox.maybe_clean_tmp = lambda _now: None  # type: ignore[method-assign]
            return inbox

        # 1. poll_origins 报 TLS 超时：poll_user_items 仍补扫并登记 #42，随后如实抛出原超时错给外层退避
        def run_for_user(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                path = cmd[-1]
                env = kw.get("env") or {}
                if path == "projects/frontend%2Fapp":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"id": 10, "path_with_namespace": "frontend/app", "archived": False}), ""
                    )
                if path.startswith("todos?") and env.get("GITLAB_TOKEN") == "tok-user":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([user_todo]), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        state_jitter: dict[str, Any] = {
            "user_todo_watermark": 949,
            "user_assigned_since": "2026-12-10T14:25:29Z",
            "user_assigned_checked_at": 1990.0,
        }
        inbox_jitter = make_inbox(state_jitter, run_for_user)
        inbox_jitter.poll_origins = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            INBOX.InboxError("glab api GET projects/10/issues failed: net/http: TLS handshake timeout")
        )
        with self.assertRaisesRegex(INBOX.InboxError, "TLS handshake timeout"):
            inbox_jitter.poll()
        self.assertEqual(state_jitter["user_todo_watermark"], 951)
        self.assertIn("https://git.example/frontend/app/-/issues/42", state_jitter["watched_issues"])
        self.assertEqual(
            state_jitter["watched_issues"]["https://git.example/frontend/app/-/issues/42"]["event_key"],
            "user-todo:951",
        )

        # 2. poll_origins 报服务端 429 过载：跳过 poll_user_items 不继续加压，直接抛出过载错
        called_user_poll: list[bool] = []
        state_overload: dict[str, Any] = {"user_todo_watermark": 949}
        inbox_overload = make_inbox(state_overload, run_for_user)
        inbox_overload.poll_origins = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            INBOX.InboxError("glab api GET projects/10/issues failed: HTTP 429 Too Many Requests")
        )
        inbox_overload.poll_user_items = lambda: called_user_poll.append(True)  # type: ignore[method-assign]
        with self.assertRaisesRegex(INBOX.InboxError, "HTTP 429"):
            inbox_overload.poll()
        self.assertEqual(called_user_poll, [])

        # 3. 前面步骤正常、仅 poll_user_items 报瞬时网络错：原样抛出给外层退避
        state_user_err: dict[str, Any] = {"user_todo_watermark": 949}
        inbox_user_err = make_inbox(state_user_err, run_for_user)
        inbox_user_err.poll_origins = lambda: {}  # type: ignore[method-assign]
        inbox_user_err.poll_user_items = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            INBOX.InboxError("glab api GET todos failed: net/http: TLS handshake timeout")
        )
        with self.assertRaisesRegex(INBOX.InboxError, "TLS handshake timeout"):
            inbox_user_err.poll()

    def test_poll_user_items_watches_agent_authored_assigned_issue_but_skips_mentions_memos_and_subtasks(self) -> None:
        """机器人账号新建并指派给白名单本人的正式单应登记 standby 提醒，但 @本人 评论、备忘轻单与子任务仍跳过。"""
        u_req = "https://git.example/frontend/web-v1/-/issues/671"
        u_fallback = "https://git.example/frontend/web-v1/-/issues/672"
        u_mention = "https://git.example/frontend/web-v1/-/issues/673"
        u_memo = "https://git.example/frontend/web-v1/-/issues/674"
        u_subtask = "https://git.example/frontend/web-v1/-/issues/675"
        user_todos = [
            {
                "id": 6201,
                "action_name": "assigned",
                "target_url": "https://git.example/frontend/web-v1/-/work_items/671",
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"},
                "body": "修复全仓样式错杀",
                "target": {
                    "iid": 671,
                    "project_id": 10,
                    "state": "opened",
                    "title": "修复全仓样式错杀",
                    "labels": ["需求", "状态:待开始"],
                    "web_url": "https://git.example/frontend/web-v1/-/work_items/671",
                },
            },
            {
                "id": 6202,
                "action_name": "mentioned",
                "target_url": f"{u_mention}#note_99",
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"},
                "body": "@pengjh 方案已出，请确认",
                "target": {
                    "iid": 673,
                    "project_id": 10,
                    "state": "opened",
                    "title": "机器人回复提及本人",
                    "labels": ["需求"],
                    "web_url": u_mention,
                },
            },
            {
                "id": 6203,
                "action_name": "assigned",
                "target_url": u_memo,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"},
                "body": "记录一条备忘",
                "target": {
                    "iid": 674,
                    "project_id": 10,
                    "state": "opened",
                    "title": "顺手记的备忘轻单",
                    "labels": ["备忘"],
                    "web_url": u_memo,
                },
            },
            {
                "id": 6204,
                "action_name": "assigned",
                "target_url": u_subtask,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"},
                "body": "编排子单",
                "target": {
                    "iid": 675,
                    "project_id": 10,
                    "state": "opened",
                    "title": "[父#607 · 子1] 子任务",
                    "labels": ["子任务", "状态:待开始"],
                    "web_url": u_subtask,
                },
            },
        ]
        assigned_fallback_issues = [
            {
                "iid": 672,
                "project_id": 10,
                "state": "opened",
                "title": "兜底扫描发现的机器人建单",
                "labels": ["缺陷", "状态:待开始"],
                "author": {"username": "pjhagent"},
                "web_url": "https://git.example/frontend/web-v1/-/work_items/672",
            },
            {
                "iid": 674,
                "project_id": 10,
                "state": "opened",
                "title": "顺手记的备忘轻单",
                "labels": ["备忘"],
                "author": {"username": "pjhagent"},
                "web_url": u_memo,
            },
        ]

        def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                path = cmd[-1]
                env = kw.get("env") or {}
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("todos?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(user_todos), "")
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("issues?scope=all&state=opened&assignee_username="):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(assigned_fallback_issues), "")
                if path == "projects/frontend%2Fweb-v1":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"id": 10, "path_with_namespace": "frontend/web-v1", "archived": False}), ""
                    )
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "projects": {"frontend/web-v1": str(self.tmp / "web-v1")},
            "dynamic_projects": False,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local_self_assign.json"),
            "user_token": "tok-user",
        }
        state: dict[str, Any] = {
            "user_todo_watermark": 6200,
            "user_assigned_since": "2026-12-14T06:00:00Z",
            "user_assigned_checked_at": 1000.0,
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: 2000.0  # type: ignore[method-assign]
        inbox.poll_user_items()

        watched = state["watched_issues"]
        self.assertEqual(set(watched), {u_req, u_fallback})
        self.assertEqual(watched[u_req]["status"], "standby")
        self.assertEqual(watched[u_req]["kind"], "assigned_user")
        self.assertEqual(watched[u_req]["actor"], "pjhagent")
        self.assertEqual(watched[u_req]["event_key"], "user-todo:6201")
        self.assertEqual(watched[u_fallback]["status"], "standby")
        self.assertEqual(watched[u_fallback]["event_key"], f"user-assigned:{u_fallback}")
        self.assertNotIn(u_mention, watched)
        self.assertNotIn(u_memo, watched)
        self.assertNotIn(u_subtask, watched)

    def test_poll_user_items_skips_ignored_actor_and_bot_mentions_but_keeps_assignments(self) -> None:
        """本人待办轮询跳过 ignored_actors 与原生 bot 的纯提及（并清理已落盘的同源 standby），但保留其指派与真人提及。"""
        u_ign_mention = "https://git.example/frontend/design-spec/-/issues/8"
        u_ign_direct = "https://git.example/frontend/design-spec/-/issues/9"
        u_bot_mention = "https://git.example/frontend/design-spec/-/issues/10"
        u_ign_assign = "https://git.example/frontend/web-v1/-/issues/708"
        u_bot_assign = "https://git.example/frontend/web-v1/-/issues/709"
        u_human_mention = "https://git.example/frontend/web-v1/-/issues/710"
        u_stale_standby = "https://git.example/frontend/design-spec/-/issues/7"
        u_active_mention = "https://git.example/frontend/design-spec/-/issues/6"
        u_existing_assign = "https://git.example/frontend/web-v1/-/issues/700"
        user_todos = [
            {
                "id": 6433,
                "action_name": "mentioned",
                "target_url": "https://git.example/frontend/design-spec/-/work_items/8",
                "project": {"id": 204, "path_with_namespace": "frontend/design-spec"},
                "author": {"username": "service-bot", "bot": False},
                "body": "[设计例外] 正文复制了 @owner",
                "target": {"iid": 8, "project_id": 204, "state": "opened", "title": "[设计例外] 自动登记", "web_url": u_ign_mention},
            },
            {
                "id": 6434,
                "action_name": "directly_addressed",
                "target_url": f"{u_ign_direct}#note_1",
                "project": {"id": 204, "path_with_namespace": "frontend/design-spec"},
                "author": {"username": "SERVICE-BOT", "bot": False},
                "body": "@owner 自动抄送",
                "target": {"iid": 9, "project_id": 204, "state": "opened", "title": "服务机器人直接提及", "web_url": u_ign_direct},
            },
            {
                "id": 6435,
                "action_name": "mentioned",
                "target_url": f"{u_bot_mention}#note_2",
                "project": {"id": 204, "path_with_namespace": "frontend/design-spec"},
                "author": {"username": "project_204_bot", "bot": True},
                "body": "CI 汇报顺带提及 @owner",
                "target": {"iid": 10, "project_id": 204, "state": "opened", "title": "原生 bot 提及", "web_url": u_bot_mention},
            },
            {
                "id": 6436,
                "action_name": "assigned",
                "target_url": u_ign_assign,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "service-bot", "bot": False},
                "body": "新需求转单指派",
                "target": {"iid": 708, "project_id": 10, "state": "opened", "title": "服务机器人正式指派", "web_url": u_ign_assign},
            },
            {
                "id": 6437,
                "action_name": "assigned",
                "target_url": u_bot_assign,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "project_10_bot", "bot": True},
                "body": "原生 bot 正式指派",
                "target": {"iid": 709, "project_id": 10, "state": "opened", "title": "原生 bot 指派", "web_url": u_bot_assign},
            },
            {
                "id": 6438,
                "action_name": "mentioned",
                "target_url": f"{u_human_mention}#note_3",
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "colleague", "bot": False},
                "body": "@owner 帮忙看下这个单",
                "target": {"iid": 710, "project_id": 10, "state": "opened", "title": "真人同事提及", "web_url": u_human_mention},
            },
        ]

        def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                path = cmd[-1]
                env = kw.get("env") or {}
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("todos?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(user_todos), "")
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("issues?scope=all&state=opened&assignee_username="):
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "allowed_users": ["owner"],
            "ignored_actors": ["Service-Bot"],
            "label": "herdr-auto",
            "projects": {
                "frontend/web-v1": str(self.tmp / "web-v1"),
                "frontend/design-spec": str(self.tmp / "design-spec"),
            },
            "dynamic_projects": False,
            "code_root": str(self.tmp),
            "local_config_path": str(self.tmp / "local_ign_user_todo.json"),
            "user_token": "tok-user",
        }
        state: dict[str, Any] = {
            "user_todo_watermark": 6432,
            "user_assigned_since": "2026-12-16T03:00:00Z",
            "user_assigned_checked_at": 1990.0,
            "watched_issues": {
                u_stale_standby: {
                    "url": u_stale_standby, "project": "frontend/design-spec", "iid": 7,
                    "title": "历史遗留误登记", "kind": "mentioned_user", "actor": "service-bot",
                    "event_key": "user-todo:6400", "status": "standby",
                },
                u_active_mention: {
                    "url": u_active_mention, "project": "frontend/design-spec", "iid": 6,
                    "title": "已转正跟进的单", "kind": "mentioned_user", "actor": "service-bot",
                    "event_key": "user-todo:6399", "status": "active",
                },
                u_existing_assign: {
                    "url": u_existing_assign, "project": "frontend/web-v1", "iid": 700,
                    "title": "已登记的指派单", "kind": "assigned_user", "actor": "service-bot",
                    "event_key": "user-todo:6398", "status": "standby",
                },
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "agent"
        inbox.now = lambda: 2000.0  # type: ignore[method-assign]
        inbox.poll_user_items()

        watched = state["watched_issues"]
        self.assertEqual(state["user_todo_watermark"], 6438)
        self.assertEqual(set(watched), {u_ign_assign, u_bot_assign, u_human_mention, u_active_mention, u_existing_assign})
        self.assertEqual(watched[u_ign_assign]["kind"], "assigned_user")
        self.assertEqual(watched[u_bot_assign]["kind"], "assigned_user")
        self.assertEqual(watched[u_human_mention]["kind"], "mentioned_user")
        self.assertNotIn(u_ign_mention, watched)
        self.assertNotIn(u_ign_direct, watched)
        self.assertNotIn(u_bot_mention, watched)
        self.assertNotIn(u_stale_standby, watched)

    def test_subtask_boot_failure_auto_relaunch_once_then_circuit_break_and_clear(self) -> None:
        """回归 #671/#676：子单派单后若首轮撞风控/未建档停摆，自动清理空窗格重试 1 次；再失败则熔断唤醒父单，外部建档后自动清零。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/671"
        child_url = "https://git.example/frontend/web-v1/-/issues/676"
        task = "frontend-web-v1-671"
        self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"title": "子单B", "state": "done", "child": 675, "blocked_by": []},
                {"title": "子单C", "state": "pending", "blocked_by": []},
                {"title": "子单A", "state": "pending", "blocked_by": [2]},
            ],
        })
        now_box = [1000.0]
        launch_seq = [
            {"action": "created", "target": "delivery-scheduler-c1", "pane_id": "t1d0"},
            {"action": "created", "target": "delivery-scheduler-c2", "pane_id": "t1d1"},
        ]
        launch_calls: list[list[str]] = []
        killed: list[str] = []
        removed: list[str] = []
        parent_wakeups: list[str] = []
        live_panes: list[dict[str, Any]] = []
        screen_by_pane: dict[str, str] = {
            "t1d0": "Eligibility check failed: Your current account is not eligible for Antigravity. Verify your account to continue.",
            "t1d1": "⚠ Verification Required\nError ID: abc",
        }

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method, endpoint = cmd[5], cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({
                            "iid": 676, "state": "opened", "labels": ["子任务", "状态:待开始"], "web_url": child_url,
                        }), ""
                    )
                if method == "GET" and endpoint == "projects/10/issues/676":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"iid": 676, "state": "opened", "labels": ["子任务", "状态:待开始"]}), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launch_calls.append(cmd)
                payload = launch_seq[len(launch_calls) - 1]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            if cmd[:3] == ["hc", "ls", "--json"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": list(live_panes)}), "")
            if cmd[:3] == ["hc", "get", "--json"]:
                tgt = cmd[3]
                hit = next((p for p in live_panes if p["address"] == tgt), None)
                return subprocess.CompletedProcess(cmd, 0 if hit else 1, json.dumps(hit or {}), "" if hit else "not_found")
            if cmd[:3] == ["hc", "read", "--json"]:
                tgt = cmd[-1]
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": screen_by_pane.get(tgt, "")}), "")
            if cmd[:3] == ["hc", "kill", "--json"]:
                killed.append(cmd[3])
                live_panes[:] = [p for p in live_panes if p["address"] != cmd[3]]
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            if cmd[:3] == ["hc", "rm", "--json"]:
                removed.append(cmd[3])
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 671,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: now_box[0]  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 1. 首次派单成功并记录 pane_id / scheduler
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launch_calls), 1)
        self.assertEqual(state["subtasks"][child_url]["pane_id"], "t1d0")
        self.assertEqual(state["subtasks"][child_url]["scheduler"], "delivery-scheduler-c1")
        self.assertEqual(state["origins"][child_url]["launch_pane"], "t1d0")

        # 2. 窗格仍在 working 时绝不误重派；idle 未满 300s 也不误重派
        live_panes.append({
            "address": "t1d0", "name": "delivery-scheduler-c1", "state": "live", "turn": 0,
            "cwd": str(self.repo), "status": {"state": "working"}, "labels": {"hwf.role": "scheduler"},
        })
        now_box[0] = 1400.0
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launch_calls), 1)

        live_panes[0]["status"] = {"state": "idle"}
        now_box[0] = 1200.0  # 仅过 200s < 300s
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launch_calls), 1)

        # 3. 满 300s 仍 idle 且无 INDEX/STATE -> 清理空窗格 t1d0 并自动重试 1 次（不唤醒父单）
        now_box[0] = 1310.0
        inbox.orchestrate_split_plans()
        self.assertEqual(killed, ["t1d0"])
        self.assertEqual(removed, ["t1d0"])
        self.assertEqual(len(launch_calls), 2)
        self.assertEqual(parent_wakeups, [])
        self.assertEqual(state["subtasks"][child_url]["pane_id"], "t1d1")
        self.assertEqual(state["subtasks"][child_url]["scheduler"], "delivery-scheduler-c2")
        fkey = f"{parent_url}#2"
        self.assertEqual(state["split_step_failures"][fkey]["stage"], "boot")
        self.assertEqual(state["split_step_failures"][fkey]["count"], 1)
        self.assertIsNone(state["split_step_failures"][fkey]["escalated_at"])
        self.assertIn("Eligibility check failed", state["split_step_failures"][fkey]["error"])

        # 4. 重试窗格 t1d1 在 70s 后进入 error 且仍未建档 -> 连续 2 次失败，熔断并唤醒父单，后续不再重派
        live_panes.append({
            "address": "t1d1", "name": "delivery-scheduler-c2", "state": "live", "turn": 0,
            "cwd": str(self.repo), "status": {"state": "error"}, "labels": {"hwf.role": "scheduler"},
        })
        now_box[0] = 1380.0
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launch_calls), 2)
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("[子任务编排阻塞]", parent_wakeups[0])
        self.assertIn("失败阶段：boot", parent_wakeups[0])
        self.assertIn("Verification Required", parent_wakeups[0])
        self.assertIsNotNone(state["split_step_failures"][fkey]["escalated_at"])

        # 再次轮询：熔断保持，绝不刷第 3 次重派也不重复唤醒父单
        now_box[0] = 2500.0
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launch_calls), 2)
        self.assertEqual(len(parent_wakeups), 1)

        # 5. 合法外部解锁退路：人工恢复建档（落盘 STATE.md）后，下一轮自动清零失败记录
        st_file = self.repo / ".hwf/tmp/frontend-web-v1-676/STATE.md"
        st_file.parent.mkdir(parents=True, exist_ok=True)
        st_file.write_text("# frontend-web-v1-676\n", encoding="utf-8")
        now_box[0] = 2600.0
        inbox.orchestrate_split_plans()
        self.assertNotIn(fkey, state["split_step_failures"])

    def test_subtask_boot_recovery_clears_on_retry_success_and_skips_when_hc_unavailable(self) -> None:
        """工具解析失败（hc ls 失败）安全放行；窗格提前退出时自动重派一次，建档后清零；遗留无 pane 记录满 600s 兜底。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/680"
        child_url = "https://git.example/frontend/web-v1/-/issues/681"
        task = "frontend-web-v1-680"
        self._write_plan(task, {
            "issue": parent_url,
            "repo": str(self.repo),
            "task": task,
            "release_mode": "shared",
            "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"title": "子单1", "state": "running", "child": 681, "child_url": child_url, "blocked_by": []},
                {"title": "子单2", "state": "pending", "blocked_by": [1]},
            ],
        })
        now_box = [1100.0]
        hc_ok = False
        live_panes: list[dict[str, Any]] = []
        relaunched: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                if cmd[6] == "projects/10/issues/681":
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"iid": 681, "state": "opened", "labels": ["子任务", "状态:待开始"]}), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if cmd[:3] == ["hc", "ls", "--json"]:
                if not hc_ok:
                    return subprocess.CompletedProcess(cmd, 1, "", "herdr unavailable")
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": list(live_panes)}), "")
            if cmd[:3] == ["hc", "get", "--json"]:
                hit = next((p for p in live_panes if p["address"] == cmd[3]), None)
                return subprocess.CompletedProcess(cmd, 0 if hit else 1, json.dumps(hit or {}), "" if hit else "not_found")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 680,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                },
                child_url: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 681,
                    "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET, "is_subtask": True,
                    "parent_url": parent_url, "parent_iid": 680, "release_mode": "shared",
                },
            },
            "subtasks": {
                child_url: {
                    "parent_url": parent_url, "parent_iid": 680, "child_iid": 681,
                    "step_index": 1, "release_mode": "shared", "status": "running",
                    "launched_at": 1000.0, "pane_id": "t_gone", "scheduler": "delivery-scheduler-gone",
                }
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: now_box[0]  # type: ignore[method-assign]
        inbox.launch = lambda repo, prompt, key, url=None: (relaunched.append(url or "") or True)  # type: ignore[method-assign]

        # 1. hc ls 不可用时安全跳过，不误重派
        inbox.orchestrate_split_plans()
        self.assertEqual(relaunched, [])
        self.assertEqual(state["split_step_failures"], {})

        # 2. 若其他窗格已打 hwf.issue=681 且正在 working，不误重派
        hc_ok = True
        live_panes.append({
            "address": "t_alt", "name": "delivery-scheduler-alt", "state": "live", "turn": 0,
            "cwd": str(self.repo), "status": {"state": "working"},
            "labels": {"hwf.role": "scheduler", "hwf.issue": "681"},
        })
        inbox.orchestrate_split_plans()
        self.assertEqual(relaunched, [])

        # 3. 无活跃窗格且原 pane t_gone 已退出（100s >= 60s）-> 自动重派 1 次
        live_panes.clear()
        inbox.orchestrate_split_plans()
        self.assertEqual(relaunched, [child_url])
        fkey = f"{parent_url}#1"
        self.assertEqual(state["split_step_failures"][fkey]["stage"], "boot")
        self.assertEqual(state["split_step_failures"][fkey]["count"], 1)

        # 4. 重派成功并建档 STATE.md -> 下一轮自动清零 boot 失败记录
        st_file = self.repo / ".hwf/tmp/frontend-web-v1-681/STATE.md"
        st_file.parent.mkdir(parents=True, exist_ok=True)
        st_file.write_text("# frontend-web-v1-681\n", encoding="utf-8")
        now_box[0] = 1200.0
        inbox.orchestrate_split_plans()
        self.assertNotIn(fkey, state["split_step_failures"])

    def test_split_plan_per_plan_concurrency_not_starved_by_other_plan_and_syncs_parent_label(self) -> None:
        """其他父单占满 1 个全局名额时，不得饿死 max_concurrency=1 的父单；拉起子单时校准父单残留标签。"""
        url_a = "https://git.example/frontend/web-v1/-/issues/733"
        url_b = "https://git.example/frontend/web-v1/-/issues/727"
        url_a1 = "https://git.example/frontend/web-v1/-/issues/734"
        url_a2 = "https://git.example/frontend/web-v1/-/issues/735"
        self._write_plan("frontend-web-v1-733", {
            "issue": url_a,
            "repo": str(self.repo),
            "task": "frontend-web-v1-733",
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 2,
            "approved_by": f"{url_a}#note_1",
            "steps": [
                {"id": 1, "title": "A1", "state": "running", "status": "进行中", "child": 734, "child_url": url_a1, "blocked_by": []},
                {"id": 2, "title": "A2", "state": "running", "status": "进行中", "child": 735, "child_url": url_a2, "blocked_by": []},
            ],
        })
        p_b = self._write_plan("frontend-web-v1-727", {
            "issue": url_b,
            "repo": str(self.repo),
            "task": "frontend-web-v1-727",
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 1,
            "approved_by": f"{url_b}#note_1",
            "steps": [
                {"id": 1, "title": "B1", "state": "done", "status": "已完成", "child": 728, "merged_to_main": True, "blocked_by": []},
                {"id": 2, "title": "B2", "state": "done", "status": "已完成", "child": 732, "merged_to_main": True, "blocked_by": [1]},
                {"id": 3, "title": "B3", "state": "pending", "status": "未开始", "blocked_by": [2]},
                {"id": 4, "title": "B4", "state": "pending", "status": "未开始", "blocked_by": [2]},
            ],
        })
        # 父单 #727 STATE.md 已清空待用户事项，但 GitLab 标签滞留在「状态:等你处理」
        state_b = self.repo / ".hwf/tmp/frontend-web-v1-727/STATE.md"
        state_b.write_text(
            "# frontend-web-v1-727 调度记录\n\n<!-- hwf:top -->\n"
            "- 当前阶段：交付模式-第2批进行中（#732）\n- 待用户事项：无\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )

        next_iid = 742
        issues_db: dict[int, dict[str, Any]] = {
            727: {"iid": 727, "state": "opened", "labels": ["状态:等你处理", "需求"]},
            733: {"iid": 733, "state": "opened", "labels": ["状态:开发中", "需求"]},
            734: {"iid": 734, "state": "opened", "labels": ["子任务", "状态:待上线"]},
            735: {"iid": 735, "state": "opened", "labels": ["子任务", "状态:开发中"]},
        }
        put_calls: list[str] = []
        launched: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal next_iid
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                endpoint = cmd[6]
                if method == "POST" and endpoint == "projects/10/issues":
                    FakeWorld._read_json_input(cmd)
                    next_iid += 1
                    iid = next_iid
                    issues_db[iid] = {
                        "iid": iid, "state": "opened", "labels": ["子任务", "状态:待开始"],
                        "web_url": f"https://git.example/frontend/web-v1/-/issues/{iid}",
                    }
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[iid]), "")
                if method == "GET" and re.fullmatch(r"projects/10/issues/\d+", endpoint):
                    iid = int(endpoint.split("/")[-1])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issues_db[iid]), "")
                if method == "PUT":
                    put_calls.append(endpoint)
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                url_a: {"project": "frontend/web-v1", "project_id": 10, "iid": 733, "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET},
                url_b: {"project": "frontend/web-v1", "project_id": 10, "iid": 727, "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET},
                url_a1: {"project": "frontend/web-v1", "project_id": 10, "iid": 734, "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET, "is_subtask": True, "parent_url": url_a, "parent_iid": 733},
                url_a2: {"project": "frontend/web-v1", "project_id": 10, "iid": 735, "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET, "is_subtask": True, "parent_url": url_a, "parent_iid": 733},
            },
            "subtasks": {
                url_a1: {"parent_url": url_a, "parent_iid": 733, "child_iid": 734, "step_index": 1, "release_mode": "independent", "status": "running"},
                url_a2: {"parent_url": url_a, "parent_iid": 733, "child_iid": 735, "step_index": 2, "release_mode": "independent", "status": "running"},
            },
        }
        inbox = INBOX.Inbox({**CONFIG, "max_active_subtasks": 2}, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append(url or "") or True)  # type: ignore[method-assign]

        # 1. 全局上限=2，Plan A 仅占 1 槽（#734 已待上线不占槽，#735 开发中占 1 槽）：
        #    Plan B（max_concurrency=1，自身占 0 槽）必须正常启动 B3，同时 B4 受自身并发=1 保护保持 pending。
        inbox.orchestrate_split_plans()
        self.assertEqual(launched, ["https://git.example/frontend/web-v1/-/issues/743"])
        plan_b = json.loads(p_b.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan_b["steps"]], ["done", "done", "running", "pending"])
        # 父单 #727 标签同步切回「状态:开发中」并清掉「状态:等你处理」
        self.assertTrue(any("projects/10/issues/727?" in u and "remove_labels=" in u and "add_labels=" in u for u in put_calls), put_calls)
        self.assertEqual(inbox.labels_seen.get(url_b), ["需求", "状态:开发中"])

        # 2. 若全局上限已满（#734 与 #735 均在开发中，占满 2/2 槽），新父单不得突破全局上限
        url_c = "https://git.example/frontend/web-v1/-/issues/750"
        self._write_plan("frontend-web-v1-750", {
            "issue": url_c,
            "repo": str(self.repo),
            "task": "frontend-web-v1-750",
            "release_mode": "independent",
            "main_branch": "main",
            "max_concurrency": 1,
            "approved_by": f"{url_c}#note_1",
            "steps": [
                {"id": 1, "title": "C1", "state": "pending", "status": "未开始", "blocked_by": []},
                {"id": 2, "title": "C2", "state": "pending", "status": "未开始", "blocked_by": [1]},
            ],
        })
        issues_db[750] = {"iid": 750, "state": "opened", "labels": ["状态:等你处理", "需求"]}
        issues_db[734]["labels"] = ["子任务", "状态:开发中"]
        state["origins"][url_c] = {
            "project": "frontend/web-v1", "project_id": 10, "iid": 750, "repo": str(self.repo),
            "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
        }
        # 同时验证：若父单 STATE.md 确有待用户事项，即使拉起子单也不得擅自覆盖「状态:等你处理」
        (self.repo / ".hwf/tmp/frontend-web-v1-750/STATE.md").write_text(
            "# frontend-web-v1-750\n\n<!-- hwf:top -->\n- 当前阶段：拆单编排中\n- 待用户事项：请先确认发布窗口\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )
        launched.clear()
        put_calls.clear()
        inbox.orchestrate_split_plans()
        self.assertEqual(launched, [])

        # 释放 Plan A 的全局槽位（#734/#735 待上线，#743 仍在开发中占 Plan B 的 1/1 槽）：
        # B4 继续受 Plan B 自身并发=1 约束不启动；C1 占第 2 个全局槽位启动，且父单 #750 因有待用户事项保留「状态:等你处理」
        for iid in (734, 735):
            issues_db[iid]["labels"] = ["子任务", "状态:待上线"]
        inbox.orchestrate_split_plans()
        self.assertEqual(launched, ["https://git.example/frontend/web-v1/-/issues/744"])
        self.assertEqual(json.loads(p_b.read_text(encoding="utf-8"))["steps"][3]["state"], "pending")
        self.assertFalse(any("projects/10/issues/750" in u for u in put_calls), put_calls)

        # 3. 回归 #15 排队饿死：#734/#735 处于「状态:等你处理」时同样不占全局并发槽位，新父单 #760 必须正常启动
        url_d = "https://git.example/frontend/web-v1/-/issues/760"
        self._write_plan("frontend-web-v1-760", {
            "issue": url_d,
            "repo": str(self.repo),
            "task": "frontend-web-v1-760",
            "release_mode": "shared",
            "main_branch": "main",
            "max_concurrency": 1,
            "approved_by": f"{url_d}#note_1",
            "steps": [
                {"id": 1, "title": "D1", "state": "pending", "status": "未开始", "blocked_by": []},
                {"id": 2, "title": "D2", "state": "pending", "status": "未开始", "blocked_by": [1]},
            ],
        })
        issues_db[760] = {"iid": 760, "state": "opened", "labels": ["状态:方案中", "需求"]}
        issues_db[734]["labels"] = ["子任务", "状态:等你处理"]
        issues_db[735]["labels"] = ["子任务", "状态:等你处理"]
        issues_db[744]["labels"] = ["子任务", "状态:待上线"]
        state["origins"][url_d] = {
            "project": "frontend/web-v1", "project_id": 10, "iid": 760, "repo": str(self.repo),
            "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
        }
        launched.clear()
        inbox.orchestrate_split_plans()
        self.assertEqual(launched, ["https://git.example/frontend/web-v1/-/issues/745"])


class ClosedFollowedSchedulerTests(unittest.TestCase):
    """回归 #686：非 origin 的 followed 对话单手动关闭后，须通知专属在线调度者静默收尾且防重、防误杀、防漏检。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hwf-closed-followed-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "web-v1"
        (self.repo / ".hwf/tmp").mkdir(parents=True)
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_closed_followed_chat_issue_notifies_scheduler_once_and_re_notifies_after_reopen(self) -> None:
        u686 = "https://git.example/frontend/web-v1/-/issues/686"
        now = 1_800_000_000.0
        closed_at_1 = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 30))
        closed_at_2 = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now + 120))
        cfg = {**CONFIG, "projects": {"frontend/web-v1": str(self.repo)}}
        state: dict[str, Any] = {
            "follow_since": now - 60,
            "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
            "watched_issues": {
                u686: {"url": u686, "project": "frontend/web-v1", "project_id": 10, "iid": 686,
                       "title": "示例分析问题", "kind": "mentioned_agent", "actor": "pengjh",
                       "event_key": "todo:6247", "status": "active"},
            },
        }
        world = FakeWorld([], owners={u686: ("frontend-web-v1-686", "t1gv")})
        world.index_status = "对话只读分析完成（待用户拍板或 /go）"
        world.by_iid = [{
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": closed_at_1, "updated_at": closed_at_1,
            "labels": ["缺陷", "状态:等你处理"],
        }]
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state, run=world)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertNotIn(u686, state["watched_issues"])
        self.assertIn(u686, state["followed"])
        self.assertEqual(world.label_updates, ["projects/10/issues/686?remove_labels=状态:等你处理"])
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("cancelled（对话模式未开工，用户已关闭 issue）", world.prompts[0])
        self.assertIn("禁止在 issue 发追问评论", world.prompts[0])
        self.assertEqual(state["followed"][u686]["closed_notified"], closed_at_1)

        # 重叠窗口下一轮再拉到同一关闭事件，即使调度者还没写完 INDEX 也不重复轰炸
        world.prompts.clear()
        world.label_updates.clear()
        with patch.object(INBOX.time, "time", return_value=now + 30):
            inbox = INBOX.Inbox(cfg, state, run=world)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(world.prompts, [])

        # 重开后清除 closed_notified，再次关闭应能重新通知（即使无 closed_at 仅靠状态复位也可重新通知）
        world.by_iid = [{
            "iid": 686, "project_id": 10, "web_url": u686, "state": "opened",
            "updated_at": INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now + 60)),
            "labels": [],
        }]
        with patch.object(INBOX.time, "time", return_value=now + 80):
            inbox = INBOX.Inbox(cfg, state, run=world)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertNotIn("closed_notified", state["followed"][u686])

        world.by_iid = [{
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": closed_at_2, "updated_at": closed_at_2, "labels": [],
        }]
        with patch.object(INBOX.time, "time", return_value=now + 130):
            inbox = INBOX.Inbox(cfg, state, run=world)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("cancelled（对话模式未开工，用户已关闭 issue）", world.prompts[0])

    def test_closed_followed_skips_borrowed_owner_and_terminal_index(self) -> None:
        u686 = "https://git.example/frontend/web-v1/-/issues/686"
        now = 1_800_000_000.0
        closed_at = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 20))
        cfg = {**CONFIG, "projects": {"frontend/web-v1": str(self.repo)}}

        # 1. 借壳引用：owner 实际是另一单 #500（STATE 顺带提了 #686），绝不能误发 cancel 指令给 #500 的调度者
        state_bor: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_bor = FakeWorld([], owners={u686: ("frontend-web-v1-500", "t500")})
        world_bor.index_status = "in-progress"
        world_bor.by_iid = [{"iid": 686, "project_id": 10, "web_url": u686, "state": "closed", "closed_at": closed_at}]
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_bor, run=world_bor)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(world_bor.prompts, [])

        # 2. INDEX 已终态：不再打扰调度者
        state_done: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_done = FakeWorld([], owners={u686: ("frontend-web-v1-686", "t1gv")})
        world_done.index_status = "cancelled（对话模式未开工，用户已关闭 issue）"
        world_done.by_iid = [{"iid": 686, "project_id": 10, "web_url": u686, "state": "closed", "closed_at": closed_at}]
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_done, run=world_done)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(world_done.prompts, [])

    def test_closed_followed_reconciles_missed_window_via_shared_or_direct_inspect_and_boot_grace(self) -> None:
        u686 = "https://git.example/frontend/web-v1/-/issues/686"
        now = 1_800_000_000.0
        old_closed = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 600))
        (self.repo / ".hwf/tmp/INDEX.md").write_text(
            "# 任务索引\n\n| 任务标识 | 输入原文 | 调度者 | 状态 |\n|---|---|---|---|\n"
            f"| `frontend-web-v1-686` | {u686} | `delivery-scheduler-d72dab` | 对话只读分析完成 |\n",
            encoding="utf-8",
        )
        cfg = {**CONFIG, "projects": {"frontend/web-v1": str(self.repo)}}

        # 1. 超过 updated_after 窗口，但同项目 shared 已经批量拉回：0 额外详情 API 请求即刻通知
        state_sh: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_sh = FakeWorld([], owners={u686: ("frontend-web-v1-686", "t1gv")})
        world_sh.index_status = "对话只读分析完成"
        shared = {"frontend/web-v1": [{
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": old_closed, "updated_at": old_closed, "labels": [],
        }]}
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_sh, run=world_sh)
            inbox.me = "pjhagent"
            inbox.poll_followed(shared=shared)
        self.assertEqual(world_sh.detail_queries, [])
        self.assertEqual(len(world_sh.prompts), 1)
        self.assertIn("cancelled（对话模式未开工，用户已关闭 issue）", world_sh.prompts[0])

        # 2. 无 shared 且错过窗口：定向查一次详情并通知在线调度者
        state_dir: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_dir = FakeWorld([], owners={u686: ("frontend-web-v1-686", "t1gv")})
        world_dir.index_status = "对话只读分析完成"
        world_dir.issue_details["projects/frontend%2Fweb-v1/issues/686"] = {
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": old_closed, "updated_at": old_closed, "labels": [],
        }
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_dir, run=world_dir)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(world_dir.detail_queries, ["projects/frontend%2Fweb-v1/issues/686"])
        self.assertEqual(len(world_dir.prompts), 1)

        # 3. 无 shared 且调度者早已离线（无启动宽限）：固化 closed_notified，下一轮不再重复查 GitLab
        state_dead: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_dead = FakeWorld([], owners={})
        world_dead.issue_details["projects/frontend%2Fweb-v1/issues/686"] = {
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": old_closed, "updated_at": old_closed, "labels": [],
        }
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_dead, run=world_dead)
            inbox.me = "pjhagent"
            inbox.poll_followed()
            world_dead.detail_queries.clear()
            inbox.poll_followed()
        self.assertEqual(world_dead.detail_queries, [])
        self.assertEqual(state_dead["followed"][u686]["closed_notified"], old_closed)

        # 4. 刚启动 120s 建档宽限期内尚未建档：首轮不固化标记，调度者建档后下一轮成功补发关闭指令
        state_boot: dict[str, Any] = {
            "follow_since": now - 60, "followed_pruned_at": now,
            "launched_at": {u686: now - 30},
            "followed": {u686: {"project": "frontend/web-v1", "iid": 686}},
        }
        world_boot = FakeWorld([], owners={})
        world_boot.by_iid = [{
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": old_closed, "updated_at": old_closed, "labels": [],
        }]
        with patch.object(INBOX.time, "time", return_value=now):
            inbox = INBOX.Inbox(cfg, state_boot, run=world_boot)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertNotIn("closed_notified", state_boot["followed"][u686])
        self.assertEqual(world_boot.prompts, [])

        world_boot.by_iid = []
        world_boot.owners = {u686: ("frontend-web-v1-686", "t1gv")}
        world_boot.index_status = "对话只读分析完成"
        world_boot.issue_details["projects/frontend%2Fweb-v1/issues/686"] = {
            "iid": 686, "project_id": 10, "web_url": u686, "state": "closed",
            "closed_at": old_closed, "updated_at": old_closed, "labels": [],
        }
        with patch.object(INBOX.time, "time", return_value=now + 40):
            inbox = INBOX.Inbox(cfg, state_boot, run=world_boot)
            inbox.me = "pjhagent"
            inbox.poll_followed()
        self.assertEqual(len(world_boot.prompts), 1)
        self.assertEqual(state_boot["followed"][u686]["closed_notified"], old_closed)


class AddressedToOthersSkipTests(unittest.TestCase):
    """用户评论明确 @他人 且未 @机器人 时，收件箱全链路跳过，不转调度、不发回执、不误摘等待标签。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hwf-mention-others-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_user_note_addressed_to_others_is_skipped_across_followed_origin_and_mention(self) -> None:
        # 1. 跟进单（#690 场景）：用户 @alice 未 @pjhagent -> 不转调度、不发回执、不改等待标签、记入 forwarded；
        #    同单随后不带 @ 的正常回复照常转发。
        u690 = "https://git.example/frontend/web-v1/-/issues/690"
        world_f = FakeWorld(
            [],
            notes=[
                note(38621, author="pengjh", body="@alice 复现不了"),
                note(38617, author="pjhagent", body="建议先向提出人核实 3 个细节"),
            ],
            owners={u690: ("frontend-web-v1-690", "w1:p1")},
        )
        world_f.issue_labels = ["需求", "状态:等你处理"]
        world_f.label_events = EVENTS_481
        state_f: dict[str, Any] = {"follow_since": SINCE, "followed": {u690: {"project": "frontend/web-v1", "iid": 690}}}
        inbox_f = make(world_f, state_f)
        inbox_f.me = "pjhagent"
        issue_690 = {
            "project_id": 10, "iid": 690, "web_url": u690, "state": "opened",
            "labels": ["需求", "状态:等你处理"], "updated_at": "2099-01-01T00:00:00Z", "user_notes_count": 2,
        }
        self.assertTrue(inbox_f.poll_followed_issue(u690, REPO, issue_690, SINCE, project="frontend/web-v1"))
        self.assertEqual(world_f.prompts, [])
        self.assertEqual(world_f.comments, [])
        self.assertEqual(world_f.label_updates, [])
        self.assertIn(38621, state_f["forwarded"])

        world_f.notes.insert(0, note(38630, author="pengjh", body="同事说 Safari 18 必现，再查下"))
        self.assertTrue(inbox_f.poll_followed_issue(
            u690, REPO, {**issue_690, "updated_at": "2099-01-01T00:05:00Z", "user_notes_count": 3},
            SINCE, project="frontend/web-v1",
        ))
        self.assertEqual(len(world_f.prompts), 1)
        self.assertIn("Safari 18 必现", world_f.prompts[0])
        self.assertEqual(len(world_f.comments), 1)

        # 2. 发起单（origin）：@别人 跳过且不误摘「状态:等你处理」；同时 @机器人 或仅引用块里带 @pengjh 照常转发。
        world_o = FakeWorld(
            [],
            notes=[
                note(11, author="pengjh", body="@alice 后端这个字段什么时候上"),
                note(12, author="pengjh", body="@alice @pjhagent 你们一起确认下"),
                note(13, author="pengjh", body="> @pengjh 请确认下面 3 点\n\n同意方案 A"),
            ],
            owners={URL: ("frontend-web-v1-7", "w1:p1")},
        )
        world_o.issue_labels = ["需求", "状态:等你处理"]
        world_o.label_events = EVENTS_481
        state_o: dict[str, Any] = {
            "origins": {
                URL: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 7,
                    "repo": REPO, "initiator": "pengjh", "last_note_id": 10, "mode": "deliver",
                }
            }
        }
        inbox_o = make(world_o, state_o)
        inbox_o.me = "pjhagent"
        inbox_o.poll_origin(URL, state_o["origins"][URL])
        self.assertEqual(len(world_o.prompts), 2)
        self.assertNotIn("后端这个字段什么时候上", "\n".join(world_o.prompts))
        self.assertIn("你们一起确认下", world_o.prompts[0])
        self.assertIn("同意方案 A", world_o.prompts[1])
        self.assertEqual(state_o["origins"][URL]["last_note_id"], 13)
        self.assertIn(11, state_o["forwarded"])

        # 2b. 仅包含 @别人 的 origin 单不误摘「状态:等你处理」
        world_o2 = FakeWorld(
            [],
            notes=[note(14, author="pengjh", body="@alice 确认下接口字段")],
            owners={URL: ("frontend-web-v1-7", "w1:p1")},
        )
        world_o2.issue_labels = ["需求", "状态:等你处理"]
        world_o2.label_events = EVENTS_481
        state_o2: dict[str, Any] = {
            "origins": {
                URL: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 7,
                    "repo": REPO, "initiator": "pengjh", "last_note_id": 13, "mode": "deliver",
                }
            }
        }
        inbox_o2 = make(world_o2, state_o2)
        inbox_o2.me = "pjhagent"
        inbox_o2.poll_origin(URL, state_o2["origins"][URL])
        self.assertEqual(world_o2.prompts, [])
        self.assertEqual(world_o2.comments, [])
        self.assertEqual(world_o2.label_updates, [])
        self.assertEqual(state_o2["origins"][URL]["last_note_id"], 14)

        # 3. handle_mention（如 @all 或评论编辑后仅剩 @他人）：跳过不转、不发回执、不删打开单的 watched_issues。
        world_m = FakeWorld(
            [todo("mentioned", url=f"{URL}#note_20", todo_id=200)],
            notes=[note(20, author="pengjh", body="@all 大家同步下本周排期")],
            owners={URL: ("frontend-web-v1-7", "w1:p1")},
        )
        state_m: dict[str, Any] = {
            "watched_issues": {URL: {"url": URL, "project": "frontend/web-v1", "iid": 7, "status": "active"}},
        }
        inbox_m = make(world_m, state_m)
        inbox_m.me = "pjhagent"
        inbox_m.handle_mention(world_m.todos[0])
        self.assertEqual(world_m.prompts, [])
        self.assertEqual(world_m.comments, [])
        self.assertIn(20, state_m["forwarded"])
        self.assertIn(URL, state_m["watched_issues"])
        self.assertIn("todos/200/mark_as_done", world_m.done)

        # 4. 正文 @all（未 @机器人）不启动新会话，直接标 todo 已读。
        world_b = FakeWorld(
            [todo("mentioned", url=URL, todo_id=201, description="@all 全体研发周会纪要")],
            owners={},
        )
        cfg_dyn = {**CONFIG, "dynamic_projects": True}
        inbox_b = INBOX.Inbox(cfg_dyn, {}, run=world_b)
        inbox_b.me = "pjhagent"
        inbox_b.handle_mention(world_b.todos[0])
        self.assertEqual(world_b.launched, [])
        self.assertIn("todos/201/mark_as_done", world_b.done)

    def test_deleted_note_todo_404_and_feishu_retraction_note(self) -> None:
        # 1. 飞书撤回删除 GitLab 评论后，残留的 @mention todo 查评返回 404 时静默标已读跳过，不阻塞轮询
        world_404 = FakeWorld(
            [todo("mentioned", url=f"{URL}#note_999", todo_id=301)],
            notes=[],
            owners={URL: ("frontend-web-v1-7", "w1:p1")},
        )
        state_404: dict[str, Any] = {}
        inbox_404 = make(world_404, state_404)
        inbox_404.me = "pjhagent"
        inbox_404.handle_mention(world_404.todos[0])
        self.assertEqual(world_404.prompts, [])
        self.assertEqual(world_404.comments, [])
        self.assertIn(999, state_404["forwarded"])
        self.assertIn("todos/301/mark_as_done", world_404.done)

        retract_body = "@pjhagent ⚠️ 用户已撤回刚才从飞书发出的上一条消息（原 #note_100 已删除），请忽略。\n\n_（来自飞书撤回同步）_"

        # 2. 飞书撤回同步评论：在线调度者收到提醒，但不摘「状态:等你处理」、不发回执评论、不增加轮次
        world_live = FakeWorld(
            [],
            notes=[note(302, author="pengjh", body=retract_body)],
            owners={URL: ("frontend-web-v1-7", "w1:p1")},
        )
        world_live.issue_labels = ["需求", "状态:等你处理"]
        world_live.label_events = EVENTS_481
        state_live: dict[str, Any] = {
            "origins": {
                URL: {
                    "project": "frontend/web-v1", "project_id": 10, "iid": 7,
                    "repo": REPO, "initiator": "pengjh", "last_note_id": 300, "mode": "deliver",
                }
            }
        }
        inbox_live = make(world_live, state_live)
        inbox_live.me = "pjhagent"
        inbox_live.poll_origin(URL, state_live["origins"][URL])
        self.assertEqual(len(world_live.prompts), 1)
        self.assertIn("已撤回", world_live.prompts[0])
        self.assertEqual(world_live.comments, [])
        self.assertEqual(world_live.label_updates, [])
        self.assertEqual(state_live.get("scheduler_sessions", {}), {})

        # 3. 飞书撤回同步评论：无在线调度者时不新拉起会话，直接标记已处理
        world_idle = FakeWorld(
            [todo("mentioned", url=f"{URL}#note_303", todo_id=304)],
            notes=[note(303, author="pengjh", body=retract_body)],
            owners={},
        )
        world_idle.issue_labels = ["需求", "状态:等你处理"]
        state_idle: dict[str, Any] = {}
        inbox_idle = make(world_idle, state_idle)
        inbox_idle.me = "pjhagent"
        inbox_idle.handle_mention(world_idle.todos[0])
        self.assertEqual(world_idle.launched, [])
        self.assertEqual(world_idle.prompts, [])
        self.assertEqual(world_idle.comments, [])
        self.assertEqual(world_idle.label_updates, [])
        self.assertIn(303, state_idle["forwarded"])
        self.assertIn("todos/304/mark_as_done", world_idle.done)


class LinkedParentAndCancelledReapTests(unittest.TestCase):
    """回归 2026-12-15 #702：已取消调度者回收不占坑、跨仓关联单不误推 standby 且 /go 防双调度撞车。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hwf-linked-cancelled-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "web-v1"
        (self.repo / ".hwf/tmp").mkdir(parents=True)
        for p in (
            patch.object(INBOX, "STATE_PATH", self.tmp / "state.json"),
            patch.dict(os.environ, {"HWF_STATE_DIR": str(self.tmp)}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_reap_idle_schedulers_reaps_cancelled_open_origin_while_keeping_done_open_origin(self) -> None:
        """2026-12-15 #702 回归：issue 未关闭仍在 origins 时，已 cancelled 让位退场的调度者必须自动回收，done 待关单仍保留。"""
        index_dir = self.repo / ".hwf" / "tmp"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / "INDEX.md").write_text(
            "# 调度登记\n\n"
            "| 任务标识 | 需求摘要 | 调度者 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `frontend-web-v1-702` | #702 | `delivery-scheduler-w18-p1` / `w18:p1` | cancelled（重复调度让位） |\n"
            "| `frontend-web-v1-703` | #703 | `delivery-scheduler-w18-p2` / `w18:p2` | done（待用户关单） |\n",
            encoding="utf-8",
        )
        terminals = [
            {"name": "delivery-scheduler-w18-p1", "pane_id": "w18:p1", "workspace_id": "w18",
             "tab_id": "w18:t1", "cwd": str(self.repo), "agent_status": "done"},
            {"name": "delivery-scheduler-w18-p2", "pane_id": "w18:p2", "workspace_id": "w18",
             "tab_id": "w18:t2", "cwd": str(self.repo), "agent_status": "done"},
            {"pane_id": "w18:p0", "workspace_id": "w18", "tab_id": "w18:t0"},
        ]
        closed_panes: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            hc_res = _hc_list_get_reply(cmd, terminals, closed=closed_panes)
            if hc_res is not None:
                return hc_res
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        u702 = "https://git.example/frontend/web-v1/-/issues/702"
        u703 = "https://git.example/frontend/web-v1/-/issues/703"
        state: dict[str, Any] = {
            "origins": {
                u702: {"project": "frontend/web-v1", "project_id": 10, "iid": 702, "repo": str(self.repo), "mode": "deliver"},
                u703: {"project": "frontend/web-v1", "project_id": 10, "iid": 703, "repo": str(self.repo), "mode": "deliver"},
            },
            "scheduler_sessions": {
                "w18:p1": {"last_activity_at": 100.0},
                "w18:p2": {"last_activity_at": 200.0},
            },
        }
        inbox_file = self.tmp / "reap-cancelled-inbox.json"
        inbox_file.write_text(json.dumps(state), encoding="utf-8")
        fs = INBOX.find_scheduler_module()
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: 1000.0
        with patch.object(fs, "INBOX_STATE", inbox_file):
            reaped = inbox.reap_idle_schedulers()
        self.assertEqual(reaped, ["delivery-scheduler-w18-p1"])
        self.assertEqual(closed_panes, ["w18:p1"])
        self.assertNotIn("w18:p1", state["scheduler_sessions"])
        self.assertIn("w18:p2", state["scheduler_sessions"])

    def test_poll_user_items_skips_standby_for_bot_issue_linked_to_active_delivery_parent(self) -> None:
        """2026-12-15 #702 回归：机器人为在途交付父单建的跨仓关联单不误登 standby 催 /go；对话父单、已关父单、人工建单与独立单照常提醒。"""
        parent_deliver = "https://git.example/frontend/monorepo/-/issues/4"
        parent_chat = "https://git.example/frontend/monorepo/-/issues/9"
        parent_closed = "https://git.example/frontend/monorepo/-/issues/1"
        u_linked_desc = "https://git.example/frontend/web-v1/-/issues/702"
        u_linked_title = "https://git.example/frontend/web-v1/-/issues/703"
        u_chat_parent = "https://git.example/frontend/web-v1/-/issues/704"
        u_closed_parent = "https://git.example/frontend/web-v1/-/issues/705"
        u_human_linked = "https://git.example/frontend/web-v1/-/issues/706"
        u_plain_bot = "https://git.example/frontend/web-v1/-/issues/707"
        u_fallback_linked = "https://git.example/frontend/web-v1/-/issues/708"

        user_todos = [
            {
                "id": 6301, "action_name": "assigned", "target_url": u_linked_desc,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"}, "body": "架构联动",
                "target": {
                    "iid": 702, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "pjhagent"},
                    "title": "[架构联动] 路由守卫联动",
                    "description": f"关联父单：{parent_deliver}（已获用户确认：{parent_deliver}#note_38866）\n",
                    "web_url": u_linked_desc,
                },
            },
            {
                "id": 6302, "action_name": "assigned", "target_url": u_linked_title,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"}, "body": "架构联动标题",
                "target": {
                    "iid": 703, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "pjhagent"},
                    "title": "[架构联动] 路由守卫（关联 frontend/monorepo#4）",
                    "description": "无显式父单行，靠标题括号识别",
                    "web_url": u_linked_title,
                },
            },
            {
                "id": 6303, "action_name": "assigned", "target_url": u_chat_parent,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"}, "body": "对话父单",
                "target": {
                    "iid": 704, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "pjhagent"},
                    "title": "对话阶段预建关联单",
                    "description": f"关联父单：{parent_chat}\n",
                    "web_url": u_chat_parent,
                },
            },
            {
                "id": 6304, "action_name": "assigned", "target_url": u_closed_parent,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"}, "body": "历史父单",
                "target": {
                    "iid": 705, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "pjhagent"},
                    "title": "关联历史已关闭父单",
                    "description": f"关联父单：{parent_closed}\n",
                    "web_url": u_closed_parent,
                },
            },
            {
                "id": 6305, "action_name": "assigned", "target_url": u_human_linked,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "alice"}, "body": "人工建单",
                "target": {
                    "iid": 706, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "alice"},
                    "title": "同事手建的关联单",
                    "description": f"关联父单：{parent_deliver}\n",
                    "web_url": u_human_linked,
                },
            },
            {
                "id": 6306, "action_name": "assigned", "target_url": u_plain_bot,
                "project": {"id": 10, "path_with_namespace": "frontend/web-v1"},
                "author": {"username": "pjhagent"}, "body": "独立哨兵单",
                "target": {
                    "iid": 707, "project_id": 10, "state": "opened", "labels": ["需求"],
                    "author": {"username": "pjhagent"},
                    "title": "CI 哨兵发现的问题",
                    "description": "正常独立需求单，无父单",
                    "web_url": u_plain_bot,
                },
            },
        ]
        fallback_issues = [
            {
                "iid": 708, "project_id": 10, "state": "opened", "labels": ["需求"],
                "author": {"username": "pjhagent"},
                "title": "兜底扫描里的跨仓联动单",
                "description": "父单：frontend/monorepo#4\n",
                "web_url": u_fallback_linked,
            },
        ]

        def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                path, env = cmd[-1], kw.get("env") or {}
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("todos?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(user_todos), "")
                if env.get("GITLAB_TOKEN") == "tok-user" and path.startswith("issues?scope=all&state=opened&assignee_username="):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(fallback_issues), "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
            "projects": {"frontend/web-v1": str(self.repo)}, "dynamic_projects": False,
            "code_root": str(self.tmp), "local_config_path": str(self.tmp / "local-linked.json"),
            "user_token": "tok-user",
        }
        state: dict[str, Any] = {
            "origins": {
                parent_deliver: {"project": "frontend/monorepo", "project_id": 155, "iid": 4,
                                 "repo": str(self.tmp / "monorepo"), "mode": "deliver"},
                parent_chat: {"project": "frontend/monorepo", "project_id": 155, "iid": 9,
                              "repo": str(self.tmp / "monorepo"), "mode": "chat"},
            },
            "user_todo_watermark": 6300,
            "user_assigned_since": "2026-12-15T10:00:00Z",
            "user_assigned_checked_at": 1000.0,
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: 2000.0  # type: ignore[method-assign]
        inbox.poll_user_items()

        watched = state["watched_issues"]
        self.assertEqual(set(watched), {u_chat_parent, u_closed_parent, u_human_linked, u_plain_bot})
        for skipped in (u_linked_desc, u_linked_title, u_fallback_linked):
            self.assertNotIn(skipped, watched)

    def test_handle_go_and_note_route_linked_issue_to_live_parent_with_standalone_and_offline_escape(self) -> None:
        """2026-12-15 #702 回归：对归属在途交付父单的跨仓单发 /go 或追问时转交在线父单防双调度；带「独立」或父单离线/终态时自动放行。"""
        parent_url = "https://git.example/frontend/monorepo/-/issues/4"
        child_url = "https://git.example/frontend/web-v1/-/issues/702"
        parent_repo = str(self.tmp / "monorepo")
        child_where = {
            "project": "frontend/web-v1", "project_id": 10, "iid": 702, "state": "opened",
            "labels": ["需求"], "author": {"username": "pjhagent"},
            "title": "[架构联动] 路由守卫（关联 frontend/monorepo#4）",
            "description": f"关联父单：{parent_url}（已获用户确认）\n",
            "web_url": child_url,
        }

        def make_parent_state() -> dict[str, Any]:
            return {
                "origins": {
                    parent_url: {
                        "project": "frontend/monorepo", "project_id": 155, "iid": 4,
                        "repo": parent_repo, "initiator": "pengjh", "last_note_id": 1, "mode": "deliver",
                    }
                }
            }

        # 1. 父单调度者在线且在途：/go 拦截不新建双调度，转发给父单并提示「/go 独立」退路（引用里带独立不误解锁）
        world_live = FakeWorld([], owners={parent_url: ("frontend-monorepo-4", "t1k8")})
        world_live.index_status = "in-progress"
        st_live = make_parent_state()
        inbox_live = make(world_live, st_live)
        inbox_live.me = "pjhagent"
        self.assertTrue(inbox_live.handle_note(
            child_url, REPO, note(10, body="@pjhagent /go\n\n> 引用：拆为 独立 单"), child_where))
        self.assertNotIn(child_url, st_live["origins"])
        self.assertEqual(world_live.launched, [])
        self.assertEqual(world_live.prompt_panes, ["t1k8"])
        self.assertIn("防重拉提示", world_live.prompts[0])
        self.assertIn("/go 独立", world_live.comments[0])
        self.assertIn("已将消息转交父单调度者", world_live.comments[0])

        # 2. 同条件下普通追问也直接转交在线父单，不在 web-v1 另起空白对话调度者
        world_q = FakeWorld([], owners={parent_url: ("frontend-monorepo-4", "t1k8")})
        world_q.index_status = "in-progress"
        st_q = make_parent_state()
        inbox_q = make(world_q, st_q)
        inbox_q.me = "pjhagent"
        self.assertTrue(inbox_q.handle_note(child_url, REPO, note(11, body="@pjhagent 顺便检查团队目录"), child_where))
        self.assertNotIn(child_url, st_q["origins"])
        self.assertEqual(world_q.launched, [])
        self.assertEqual(world_q.prompt_panes, ["t1k8"])
        self.assertIn("顺便检查团队目录", world_q.prompts[0])

        # 3. 合法外部解锁退路：/go 独立 debug 直接放行独立拉起，并保留 debug 模式语义
        world_esc = FakeWorld([], owners={parent_url: ("frontend-monorepo-4", "t1k8")})
        world_esc.index_status = "in-progress"
        st_esc = make_parent_state()
        inbox_esc = make(world_esc, st_esc)
        inbox_esc.me = "pjhagent"
        self.assertTrue(inbox_esc.handle_note(child_url, REPO, note(12, body="@pjhagent /go 独立 debug"), child_where))
        self.assertIn(child_url, st_esc["origins"])
        self.assertEqual(len(world_esc.launched), 1)
        self.assertIn("debug 模式", world_esc.launched[0])
        self.assertEqual(world_esc.prompt_panes, [])

        # 4. 父单调度者已离线或已终态：自动放行独立拉起，绝不死锁
        for case, owners_map, idx_st in (
            ("offline", {parent_url: ("frontend-monorepo-4", None)}, "in-progress"),
            ("terminal", {parent_url: ("frontend-monorepo-4", "t1k8")}, "done"),
        ):
            with self.subTest(case=case):
                world_off = FakeWorld([], owners=owners_map)
                world_off.index_status = idx_st
                st_off = make_parent_state()
                inbox_off = make(world_off, st_off)
                inbox_off.me = "pjhagent"
                self.assertTrue(inbox_off.handle_note(child_url, REPO, note(13, body="@pjhagent /go"), child_where))
                self.assertIn(child_url, st_off["origins"])
                self.assertEqual(len(world_off.launched), 1)
                self.assertEqual(world_off.prompt_panes, [])

    def test_cross_repo_split_plan_existing_issue_package_gate_and_unlock_on_closed(self) -> None:
        """跨仓拆单端到端：绑定已有跨仓单、unlock_on=closed、wait_for_package 门禁、历史评论水位与跨仓合并判定。"""
        mono_repo = self.tmp / "look-monorepo"
        web_repo = self.tmp / "web-v1"
        mono_repo.mkdir(parents=True, exist_ok=True)
        web_repo.mkdir(parents=True, exist_ok=True)
        parent_url = "https://git.example/frontend/look-monorepo/-/issues/14"
        child1_url = "https://git.example/frontend/look-monorepo/-/issues/16"
        child2_url = "https://git.example/frontend/web-v1/-/issues/720"
        task = "frontend-look-monorepo-14"
        progress_path = mono_repo / ".hwf" / "tmp" / task / "progress.json"
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text(json.dumps({
            "issue": parent_url, "repo": str(mono_repo), "task": task,
            "release_mode": "independent", "main_branch": "main", "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_40143",
            "steps": [
                {"title": "抽离 @look/ui 发包", "state": "pending", "blocked_by": [],
                 "child": 16, "child_url": child1_url, "unlock_on": "closed"},
                {"title": "web-v1 消费 @look/ui", "state": "pending", "blocked_by": [1],
                 "project": "frontend/web-v1", "child": 720, "child_url": child2_url,
                 "wait_for_package": [{"name": "@look/ui", "version": "0.1.0"}]},
            ],
        }, ensure_ascii=False), encoding="utf-8")

        mono_mrs: list[dict[str, Any]] = []
        web_mrs: list[dict[str, Any]] = []
        issue_states = {("155", 16): "opened", ("10", 720): "opened", ("frontend%2Fweb-v1", 720): "opened"}
        packages_list: list[dict[str, Any]] = []
        created_issues: list[str] = []
        launched: list[tuple[str, str, str, str]] = []
        parent_wakeups: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                ep = cmd[6]
                if method == "POST" and ep.endswith("/issues"):
                    created_issues.append(ep)
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                if ep == "projects/155/issues/16":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({
                        "iid": 16, "project_id": 155, "state": issue_states[("155", 16)], "labels": ["子任务"],
                    }), "")
                if ep in ("projects/10/issues/720", "projects/frontend%2Fweb-v1/issues/720"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({
                        "iid": 720, "project_id": 10, "state": issue_states[("10", 720)], "labels": ["需求"],
                    }), "")
                if ep == "projects/10/issues/720/notes?sort=desc&per_page=1":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([{"id": 40001}]), "")
                if ep.startswith("projects/155/merge_requests?state=merged"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(mono_mrs), "")
                if ep.startswith("projects/10/merge_requests?state=merged") or ep.startswith("projects/frontend%2Fweb-v1/merge_requests?state=merged"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(web_mrs), "")
                if ep.startswith("projects/frontend%2Flook-monorepo/packages?"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(packages_list), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
            "projects": {"frontend/look-monorepo": str(mono_repo), "frontend/web-v1": str(web_repo)},
            "dynamic_projects": False,
        }
        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/look-monorepo", "project_id": 155, "iid": 14,
                    "repo": str(mono_repo), "initiator": "pengjh", "last_note_id": 40143,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            },
            "watched_issues": {
                child2_url: {
                    "url": child2_url, "project": "frontend/web-v1", "project_id": 10, "iid": 720,
                    "title": "[架构联动] 第三阶段", "kind": "assigned_user", "actor": "pjhagent",
                    "event_key": "user-todo:6539", "status": "standby",
                }
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append((repo, key, url or "", prompt)) or True)  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 1. 启动步骤 1（复用已有 #16，不重复建单）；步骤 2 受 blocked_by 保持 pending
        inbox.orchestrate_split_plans()
        self.assertEqual(created_issues, [])
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0][:3], (str(mono_repo), "frontend-look-monorepo-16", child1_url))

        # 2. 步骤 1 MR 合入 main 但 #16 尚未关闭 -> 因 unlock_on=closed 暂不解锁步骤 2
        mono_mrs.append({"source_branch": "release-16", "title": "feat: @look/ui（#16）"})
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched), 1)
        self.assertEqual(json.loads(progress_path.read_text(encoding="utf-8"))["steps"][0]["state"], "running")

        # 3. #16 关闭 -> 步骤 1 完成，但 @look/ui@0.1.0 还在 processing 未就绪 -> wait_for_package 拦住步骤 2
        issue_states[("155", 16)] = "closed"
        packages_list.append({"name": "@look/ui", "version": "0.1.0", "status": "processing"})
        inbox.orchestrate_split_plans()
        self.assertEqual(len(launched), 1)
        plan3 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan3["steps"]], ["done", "pending"])

        # 4. @look/ui@0.1.0 发布成功 -> 自动在 web-v1 仓拉起 #720，复用已有 issue，保留历史评论水位，并转正 watched_issues
        packages_list[0]["status"] = "default"
        inbox.orchestrate_split_plans()
        self.assertEqual(created_issues, [])
        self.assertEqual(len(launched), 2)
        self.assertEqual(launched[1][:3], (str(web_repo), "frontend-web-v1-720", child2_url))
        self.assertIn("跨仓接力：目标仓库 frontend/web-v1", launched[1][3])
        self.assertIn("免重复走门槛 1", launched[1][3])
        self.assertEqual(state["origins"][child2_url]["project"], "frontend/web-v1")
        self.assertEqual(state["origins"][child2_url]["project_id"], 10)
        self.assertEqual(state["origins"][child2_url]["repo"], str(web_repo))
        self.assertEqual(state["origins"][child2_url]["last_note_id"], 40001)
        self.assertEqual(state["watched_issues"][child2_url]["status"], "active")
        self.assertEqual(state["subtasks"][child2_url]["project"], "frontend/web-v1")

        # 5. web-v1 仓 release-720 合入 main -> 步骤 2 标记 done，唤醒父单 #14 并标出跨仓编号 frontend/web-v1#720
        web_mrs.append({"source_branch": "release-720", "title": "feat: 消费 @look/ui（#720）"})
        inbox.orchestrate_split_plans()
        plan5 = json.loads(progress_path.read_text(encoding="utf-8"))
        self.assertEqual([s["state"] for s in plan5["steps"]], ["done", "done"])
        self.assertEqual(len(parent_wakeups), 1)
        self.assertIn("frontend/web-v1#720", parent_wakeups[0])

    def test_cross_repo_split_plan_auto_creates_child_in_target_project_and_handles_missing_repo(self) -> None:
        """跨仓步骤未绑定已有单时自动在目标项目建单；目标仓缺失时走熔断告警、绝不误在父仓启动。"""
        mono_repo = self.tmp / "mono-auto"
        web_repo = self.tmp / "web-auto"
        mono_repo.mkdir(parents=True, exist_ok=True)
        web_repo.mkdir(parents=True, exist_ok=True)
        parent_url = "https://git.example/frontend/look-monorepo/-/issues/30"
        task = "frontend-look-monorepo-30"
        progress_path = mono_repo / ".hwf" / "tmp" / task / "progress.json"
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text(json.dumps({
            "issue": parent_url, "repo": str(mono_repo), "task": task,
            "release_mode": "independent", "main_branch": "main", "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"title": "目标仓自动建单", "project": "frontend/web-v1", "state": "pending", "blocked_by": []},
                {"title": "缺失仓库的步骤", "project": "backend/missing-svc", "state": "pending", "blocked_by": []},
            ],
        }, ensure_ascii=False), encoding="utf-8")

        created: list[tuple[str, dict[str, Any]]] = []
        launched: list[tuple[str, str]] = []
        escalations: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                ep = cmd[6]
                if method == "POST" and ep.endswith("/issues"):
                    payload = FakeWorld._read_json_input(cmd)
                    created.append((ep, payload))
                    if "web-v1" in ep:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({
                            "iid": 801, "project_id": 10, "state": "opened", "title": payload["title"],
                            "web_url": "https://git.example/frontend/web-v1/-/issues/801",
                        }), "")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({
                        "iid": 901, "project_id": 99, "state": "opened", "title": payload["title"],
                        "web_url": "https://git.example/backend/missing-svc/-/issues/901",
                    }), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
            "projects": {"frontend/look-monorepo": str(mono_repo), "frontend/web-v1": str(web_repo)},
            "dynamic_projects": False,
        }
        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/look-monorepo", "project_id": 155, "iid": 30,
                    "repo": str(mono_repo), "initiator": "pengjh", "last_note_id": 1,
                    "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                }
            }
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.me_id = 42
        inbox.launch = lambda repo, prompt, key, url=None: (launched.append((repo, url or "")) or True)  # type: ignore[method-assign]
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (escalations.append(text) or "sent")  # type: ignore[method-assign]

        inbox.orchestrate_split_plans()
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0][0], "projects/frontend%2Fweb-v1/issues")
        self.assertEqual(created[0][1]["title"], "[父 frontend/look-monorepo#30 · 子1] 目标仓自动建单")
        # 仅 web-v1 启动成功；missing-svc 未在父仓启动
        self.assertEqual(launched, [(str(web_repo), "https://git.example/frontend/web-v1/-/issues/801")])
        self.assertEqual(state["origins"]["https://git.example/frontend/web-v1/-/issues/801"]["project_id"], 10)
        # 再跑一轮 -> missing-svc 连续 2 次缺本地仓库，升级通知父调度者
        inbox.orchestrate_split_plans()
        self.assertEqual(len(escalations), 1)
        self.assertIn("no local repo for backend/missing-svc", escalations[0])

    def test_parent_close_notifies_linked_standby_issues_and_guards_false_positives(self) -> None:
        """交付父单关闭时，向声明关联它的打开跨仓单发 parent_ready 提醒；过滤上游父单/子任务/备忘/已关/对话与取消父单。"""
        mono_repo = self.tmp / "mono-close"
        (mono_repo / ".hwf/tmp").mkdir(parents=True, exist_ok=True)
        parent_url = "https://git.example/frontend/look-monorepo/-/issues/14"
        u_standby = "https://git.example/frontend/web-v1/-/issues/720"
        u_link_only = "https://git.example/frontend/web-v1/-/issues/725"
        u_grandparent = "https://git.example/frontend/look-monorepo/-/issues/4"
        u_subtask = "https://git.example/frontend/look-monorepo/-/issues/17"
        u_memo = "https://git.example/frontend/web-v1/-/issues/726"
        u_closed_link = "https://git.example/frontend/web-v1/-/issues/727"
        u_active_link = "https://git.example/frontend/web-v1/-/issues/728"

        links_payload = [
            {"iid": 4, "project_id": 155, "state": "opened", "labels": ["需求"],
             "title": "[架构] 总路线", "description": "总父单", "web_url": u_grandparent},
            {"iid": 17, "project_id": 155, "state": "opened", "labels": ["子任务", "状态:待开始"],
             "title": "[父#14 · 子2]", "description": f"父单：{parent_url}", "web_url": u_subtask},
            {"iid": 725, "project_id": 10, "state": "opened", "labels": ["需求", "状态:待开始"],
             "title": "[架构联动] 交付期间新建联动单", "description": f"关联父单：{parent_url}\n", "web_url": u_link_only},
            {"iid": 726, "project_id": 10, "state": "opened", "labels": ["备忘"],
             "title": "顺手记（关联 frontend/look-monorepo#14）", "description": f"关联父单：{parent_url}", "web_url": u_memo},
            {"iid": 727, "project_id": 10, "state": "closed", "labels": ["需求"],
             "title": "已关闭联动单", "description": f"关联父单：{parent_url}", "web_url": u_closed_link},
            {"iid": 728, "project_id": 10, "state": "opened", "labels": ["需求"],
             "title": "已在推进联动单", "description": f"关联父单：{parent_url}", "web_url": u_active_link},
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                ep = cmd[6]
                if ep == "projects/155/issues/14/links":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(links_payload), "")
                if ep == "projects/10/issues/720":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({
                        "iid": 720, "project_id": 10, "state": "opened", "labels": ["状态:待开始", "需求"],
                        "title": "[架构联动] 第三阶段（关联 frontend/look-monorepo#14）",
                    }), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
            "projects": {"frontend/look-monorepo": str(mono_repo), "frontend/web-v1": str(self.repo)},
            "dynamic_projects": False,
        }
        state: dict[str, Any] = {
            "origins": {
                parent_url: {
                    "project": "frontend/look-monorepo", "project_id": 155, "iid": 14,
                    "repo": str(mono_repo), "initiator": "pengjh", "last_note_id": 40427,
                    "mode": INBOX.DELIVER, "note_stamp": ["2026-12-17T06:42:50Z", 28],
                }
            },
            "watched_issues": {
                u_standby: {
                    "url": u_standby, "project": "frontend/web-v1", "project_id": 10, "iid": 720,
                    "title": "[架构联动] 第三阶段（关联 frontend/look-monorepo#14）",
                    "kind": "assigned_user", "actor": "pjhagent", "event_key": "user-todo:6539", "status": "standby",
                },
                u_active_link: {
                    "url": u_active_link, "project": "frontend/web-v1", "project_id": 10, "iid": 728,
                    "title": "已在推进联动单", "kind": "assigned_user", "actor": "pjhagent",
                    "event_key": "user-todo:6540", "status": "active",
                },
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.owner_info = lambda repo, url: {"task": None, "pane": None, "status": ""}  # type: ignore[method-assign]
        closed_issue = {"iid": 14, "project_id": 155, "state": "closed", "labels": ["需求"],
                        "updated_at": "2026-12-17T06:42:50Z", "user_notes_count": 28}
        inbox.poll_origin(parent_url, state["origins"][parent_url], issue=closed_issue)

        w = state["watched_issues"]
        self.assertEqual(w[u_standby]["kind"], "parent_ready")
        self.assertEqual(w[u_standby]["status"], "standby")
        self.assertEqual(w[u_standby]["event_key"], f"parent-closed:{parent_url}")
        self.assertEqual(w[u_standby]["actor"], "frontend/look-monorepo#14")
        self.assertEqual(w[u_standby]["parent_url"], parent_url)
        # 通过 /links 发现的交付期新建联动单也被登记提醒
        self.assertIn(u_link_only, w)
        self.assertEqual(w[u_link_only]["kind"], "parent_ready")
        # 绝不误报上游父单、子任务、备忘、已关闭单；不覆写已活跃单
        for bad in (u_grandparent, u_subtask, u_memo, u_closed_link):
            self.assertNotIn(bad, w)
        self.assertEqual(w[u_active_link]["status"], "active")
        self.assertEqual(w[u_active_link]["event_key"], "user-todo:6540")

        # 取消退场的父单或对话模式父单关闭 -> 绝不误发可开工提醒
        (mono_repo / ".hwf/tmp/INDEX.md").write_text(
            "# 调度登记\n\n| 任务标识 | 摘要 | 调度者 | 状态 |\n| --- | --- | --- | --- |\n"
            "| `frontend-look-monorepo-14` | #14 | `delivery-scheduler-a` | cancelled（用户取消） |\n",
            encoding="utf-8",
        )
        for mode_case in (INBOX.CHAT, INBOX.DELIVER):
            st2: dict[str, Any] = {"origins": {}, "watched_issues": {}}
            inbox2 = INBOX.Inbox(cfg, st2, run=fake_run, jev=None)
            inbox2.me = "pjhagent"
            cnt = inbox2._notify_linked_standby_on_parent_close(parent_url, {
                "project": "frontend/look-monorepo", "project_id": 155, "iid": 14,
                "repo": str(mono_repo), "mode": mode_case,
            })
            self.assertEqual(cnt, 0)
            self.assertEqual(st2["watched_issues"], {})

    def test_step_merged_ignores_unrelated_mr_description_mentioning_child_iid(self) -> None:
        """回归 #733/#734：无关 MR 描述写「未混入 #734」绝不得误判 #734 已合入 main。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/733"
        child_url = "https://git.example/frontend/web-v1/-/issues/734"
        merged_main = [
            {
                "iid": 2987, "state": "merged", "source_branch": "integ/mao-to-main-20261218", "target_branch": "main",
                "title": "feat: 首页改版", "description": "未混入任何 develop 独有提交，如 #734 / #738",
            },
            {
                "iid": 2988, "state": "merged", "source_branch": "feat/other", "target_branch": "main",
                "title": "docs: 关联 #734 说明", "description": "",
            },
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                ep = cmd[6]
                if ep.startswith("projects/10/merge_requests?state=merged") and "target_branch=main" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(merged_main), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        inbox = INBOX.Inbox(CONFIG, {"origins": {}}, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        po = {"project": "frontend/web-v1", "project_id": 10, "iid": 733, "repo": str(self.repo)}
        plan = {"issue": parent_url, "release_mode": "independent", "main_branch": "main"}
        step = {"id": 1, "title": "App", "child": 734, "child_url": child_url, "state": "running"}

        self.assertFalse(inbox._step_merged_in_gitlab(po, plan, step, {}))
        merged_main.append({
            "iid": 2969, "state": "merged", "source_branch": "release-734", "target_branch": "main",
            "title": "feat: 活动主题", "description": "",
        })
        self.assertTrue(inbox._step_merged_in_gitlab(po, plan, step, {}))

    def test_independent_subtasks_all_delivered_wakes_parent_for_unified_acceptance_and_rewakes_on_new_delivery(self) -> None:
        """回归 #733：跨仓/同仓 independent 子单全部交卷待上线时，自动唤醒父单汇总验收；返工重交后再唤醒一次。"""
        mono_repo = self.tmp / "mono"
        mono_repo.mkdir(parents=True, exist_ok=True)
        parent_url = "https://git.example/frontend/web-v1/-/issues/733"
        c1_url = "https://git.example/frontend/web-v1/-/issues/734"
        c2_url = "https://git.example/frontend/look-monorepo/-/issues/23"
        task = "frontend-web-v1-733"
        pp = self.repo / ".hwf/tmp" / task / "progress.json"
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text(json.dumps({
            "issue": parent_url, "repo": str(self.repo), "task": task,
            "release_mode": "independent", "main_branch": "main", "max_concurrency": 2,
            "approved_by": f"{parent_url}#note_1",
            "steps": [
                {"id": 1, "title": "App 活动", "state": "running", "blocked_by": [], "child": 734, "child_url": c1_url},
                {"id": 2, "title": "官网活动", "project": "frontend/look-monorepo", "state": "running", "blocked_by": [], "child": 23, "child_url": c2_url},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        c1_notes = self.repo / ".hwf/tmp/frontend-web-v1-734/notes.jsonl"
        c2_notes = mono_repo / ".hwf/tmp/frontend-look-monorepo-23/notes.jsonl"
        c1_notes.parent.mkdir(parents=True, exist_ok=True)
        c2_notes.parent.mkdir(parents=True, exist_ok=True)
        c1_notes.write_text(json.dumps({
            "at": "2026-12-18T10:08:44Z", "kind": "delivery-done", "link": f"{c1_url}#note_41457",
            "delivery_meta": {"mr_urls": ["https://git.example/frontend/web-v1/-/merge_requests/2969"]},
        }) + "\n", encoding="utf-8")

        c1_labels = ["子任务", "状态:待上线"]
        c2_labels = ["子任务", "状态:开发中"]
        wakeups: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["glab", "api"]:
                ep = cmd[6]
                if ep == "projects/10/issues/734":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": 734, "state": "opened", "labels": c1_labels}), "")
                if ep in ("projects/155/issues/23", "projects/frontend%2Flook-monorepo/issues/23"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": 23, "state": "opened", "labels": c2_labels}), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 733, "repo": str(self.repo), "initiator": "pengjh", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET},
                c1_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 734, "repo": str(self.repo), "is_subtask": True, "parent_url": parent_url, "parent_iid": 733, "release_mode": "independent"},
                c2_url: {"project": "frontend/look-monorepo", "project_id": 155, "iid": 23, "repo": str(mono_repo), "is_subtask": True, "parent_url": parent_url, "parent_iid": 733, "release_mode": "independent"},
            },
            "subtasks": {
                c1_url: {"parent_url": parent_url, "parent_iid": 733, "child_iid": 734, "step_index": 1, "release_mode": "independent", "status": "running"},
                c2_url: {"parent_url": parent_url, "parent_iid": 733, "child_iid": 23, "step_index": 2, "release_mode": "independent", "project": "frontend/look-monorepo", "status": "running"},
            },
        }
        cfg = {**CONFIG, "projects": {**CONFIG["projects"], "frontend/look-monorepo": str(mono_repo)}}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (wakeups.append(text) or "sent")  # type: ignore[method-assign]

        # 1. 仅子1交卷、子2仍在开发中 -> 不提前打扰父单
        inbox.orchestrate_split_plans()
        self.assertEqual(wakeups, [])

        # 2. 子2也交卷进入待上线 -> 唤醒父单统一汇总两项子单交卷与 MR
        c2_labels[:] = ["子任务", "状态:待上线"]
        c2_notes.write_text(json.dumps({
            "at": "2026-12-18T10:55:02Z", "kind": "delivery-done", "link": f"{c2_url}#note_41493",
            "delivery_meta": {"mr_urls": ["https://git.example/frontend/look-monorepo/-/merge_requests/286"]},
        }) + "\n", encoding="utf-8")
        inbox.orchestrate_split_plans()
        self.assertEqual(len(wakeups), 1)
        self.assertIn("[子任务待父单统一验收]", wakeups[0])
        self.assertIn("#note_41457", wakeups[0])
        self.assertIn("#note_41493", wakeups[0])
        self.assertIn("merge_requests/2969", wakeups[0])
        self.assertIn("merge_requests/286", wakeups[0])

        # 3. 同一波交卷不重复唤醒
        inbox.orchestrate_split_plans()
        self.assertEqual(len(wakeups), 1)

        # 4. 返工后子2产生新 delivery-done -> 自动再次唤醒父单更新汇总
        with c2_notes.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": "2026-12-18T11:30:00Z", "kind": "delivery-done", "link": f"{c2_url}#note_41552"}) + "\n")
        inbox.orchestrate_split_plans()
        self.assertEqual(len(wakeups), 2)
        self.assertIn("#note_41552", wakeups[1])
        self.assertIn("41552", json.loads(pp.read_text(encoding="utf-8")).get("parent_acceptance_notified_key", ""))

    def test_orchestrate_split_plans_syncs_child_live_status_and_logs_key_events(self) -> None:
        """回归 #35：orchestrate_split_plans 须同步子单「待上线 / 等你处理 / 进行中」到 progress.json，并记录建单、改状态、完成与唤醒事件日志。"""
        mono_repo = self.repo.parent / "media-repo"
        mono_repo.mkdir(parents=True, exist_ok=True)
        parent_url = "https://git.example/frontend/web-v1/-/issues/35"
        c1_url = "https://git.example/frontend/web-v1/-/issues/38"
        c2_url = "https://git.example/backend/media/-/issues/3"
        pp = self.repo / ".hwf/tmp/frontend-web-v1-35/progress.json"
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text(json.dumps({
            "issue": parent_url, "repo": str(self.repo), "task": "frontend-web-v1-35",
            "release_mode": "independent", "approved_by": f"{parent_url}#note_1", "max_concurrency": 2,
            "steps": [
                {"id": 1, "title": "前端降档", "child": 38, "child_url": c1_url, "state": "running", "status": "进行中"},
                {"id": 2, "title": "后端小图", "project": "backend/media", "child": 3, "child_url": c2_url, "state": "running", "status": "进行中"},
                {"id": 3, "title": "下游补图", "blocked_by": [2], "state": "pending", "status": "未开始"},
            ],
        }), encoding="utf-8")
        c1_notes = self.repo / ".hwf/tmp/frontend-web-v1-38/notes.jsonl"
        c2_notes = mono_repo / ".hwf/tmp/backend-media-3/notes.jsonl"
        c1_notes.parent.mkdir(parents=True, exist_ok=True)
        c2_notes.parent.mkdir(parents=True, exist_ok=True)
        c2_notes.write_text(json.dumps({
            "at": "2026-12-21T16:27:17Z", "kind": "delivery-done", "link": f"{c2_url}#note_43377",
            "delivery_meta": {"mr_urls": ["https://git.example/backend/media/-/merge_requests/69"]},
        }) + "\n", encoding="utf-8")

        c1_labels = ["子任务", "状态:等你处理"]
        c2_labels = ["子任务", "状态:待上线"]
        merged_media_mrs: list[dict[str, Any]] = []
        progress_syncs: list[list[str]] = []
        wakeups: list[str] = []
        events: list[str] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 3 and "task-record.py" in cmd[1] and cmd[2] == "progress":
                progress_syncs.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            if cmd[:2] == ["glab", "api"]:
                ep = cmd[6]
                if ep == "projects/10/issues/38":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": 38, "state": "opened", "labels": c1_labels}), "")
                if ep in ("projects/149/issues/3", "projects/backend%2Fmedia/issues/3"):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": 3, "state": "opened", "labels": c2_labels}), "")
                if "projects/149/merge_requests" in ep or "projects/backend%2Fmedia/merge_requests" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(merged_media_mrs), "")
                if ep == "projects/10/issues" and "-X" in cmd and "POST" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"iid": 39, "project_id": 10, "web_url": "https://git.example/frontend/web-v1/-/issues/39"}), "")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 35, "repo": str(self.repo), "initiator": "alice", "last_note_id": 1, "mode": INBOX.DELIVER, "notify": INBOX.QUIET},
                c1_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 38, "repo": str(self.repo), "is_subtask": True, "parent_url": parent_url, "parent_iid": 35, "release_mode": "independent"},
                c2_url: {"project": "backend/media", "project_id": 149, "iid": 3, "repo": str(mono_repo), "is_subtask": True, "parent_url": parent_url, "parent_iid": 35, "release_mode": "independent"},
            },
            "subtasks": {
                c1_url: {"parent_url": parent_url, "parent_iid": 35, "child_iid": 38, "step_index": 1, "release_mode": "independent", "status": "running"},
                c2_url: {"parent_url": parent_url, "parent_iid": 35, "child_iid": 3, "step_index": 2, "release_mode": "independent", "project": "backend/media", "status": "running"},
            },
        }
        cfg = {**CONFIG, "projects": {**CONFIG["projects"], "backend/media": str(mono_repo)}}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (wakeups.append(text) or "sent")  # type: ignore[method-assign]
        inbox.launch = lambda repo, prompt, key, url=None: True  # type: ignore[method-assign]

        with patch.object(INBOX, "log", side_effect=events.append):
            # 1. 子1 等你处理、子2 待上线 -> 立即同步回 progress.json 并刷新父单描述，不提前唤醒汇总
            inbox.orchestrate_split_plans()
            plan1 = json.loads(pp.read_text(encoding="utf-8"))
            self.assertEqual([s["status"] for s in plan1["steps"][:2]], ["等你处理", "待上线"])
            self.assertEqual([s["state"] for s in plan1["steps"][:2]], ["running", "running"])
            self.assertEqual(len(progress_syncs), 1)
            self.assertEqual(wakeups, [])
            self.assertTrue(any("status -> 等你处理" in e for e in events), events)
            self.assertTrue(any("status -> 待上线" in e for e in events), events)

            # 2. 同状态再次轮询不重复写盘/刷描述
            inbox.orchestrate_split_plans()
            self.assertEqual(len(progress_syncs), 1)

            # 3. 子1 恢复测试中 -> 状态切回进行中
            c1_labels[:] = ["子任务", "状态:测试中"]
            inbox.orchestrate_split_plans()
            plan2 = json.loads(pp.read_text(encoding="utf-8"))
            self.assertEqual([s["status"] for s in plan2["steps"][:2]], ["进行中", "待上线"])
            self.assertEqual(len(progress_syncs), 2)

            # 4. 子1 交卷进待上线 -> 状态同步为待上线 + 唤醒父单统一验收 + 记录唤醒日志
            c1_labels[:] = ["子任务", "状态:待上线"]
            c1_notes.write_text(json.dumps({
                "at": "2026-12-22T03:01:06Z", "kind": "delivery-done", "link": f"{c1_url}#note_43447",
                "delivery_meta": {"mr_urls": ["https://git.example/frontend/web-v1/-/merge_requests/350"]},
            }) + "\n", encoding="utf-8")
            inbox.orchestrate_split_plans()
            plan3 = json.loads(pp.read_text(encoding="utf-8"))
            self.assertEqual([s["status"] for s in plan3["steps"][:2]], ["待上线", "待上线"])
            self.assertEqual(len(wakeups), 1)
            self.assertTrue(any("woken for batch acceptance" in e for e in events), events)

            # 5. 子2 合入 main -> 记完成日志并自动解锁拉起子3（记拉起日志）
            merged_media_mrs.append({"source_branch": "release-3", "target_branch": "main", "state": "merged"})
            inbox.orchestrate_split_plans()
            self.assertTrue(any("marked done" in e for e in events), events)
            self.assertTrue(any("launched step 3" in e for e in events), events)

    def test_recover_errored_schedulers_auto_resumes_transient_network_error_and_circuit_breaks(self) -> None:
        """回归 #23（t1tt 15:40 断网死机 2 小时）：屏尾报网络错误自动发「继续」续跑，无效/超次熔断并通知父单，恢复后自动清零。"""
        parent_url = "https://git.example/frontend/web-v1/-/issues/733"
        child_url = "https://git.example/frontend/look-monorepo/-/issues/23"
        sends: list[tuple[str, str]] = []
        parent_alerts: list[str] = []
        screen_text = (
            "● Called 1 MCP tool (datagrip/execute_sql_query)\n"
            "⚠ There was a network issue connecting to the server, please try again.\n"
            "Error ID: 7a6e0d46-02c8-4945-88d4-efcfc0b9b82e-87\n"
            "────────────────────────────────────────\n"
            ">\n"
            "? for shortcuts\n"
        )
        agent_status = "idle"
        now_t = 1_000_000.0

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": [{
                    "pane_id": "t1tt", "name": "delivery-scheduler-05a290", "state": "live",
                    "agent": "agy", "agent_status": agent_status, "cwd": str(self.repo),
                }]}), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": screen_text}), "")
            if cmd[:2] == ["hc", "send"]:
                sends.append((cmd[-2], cmd[-1]))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"sent": True}), "")
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        state: dict[str, Any] = {
            "origins": {
                parent_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 733, "repo": str(self.repo)},
                child_url: {"project": "frontend/look-monorepo", "project_id": 155, "iid": 23, "repo": str(self.repo),
                            "is_subtask": True, "parent_url": parent_url, "parent_iid": 733},
            },
            "scheduler_sessions": {
                "t1tt": {"name": "delivery-scheduler-05a290", "repo": str(self.repo), "task": "frontend-look-monorepo-23", "url": child_url},
            },
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: now_t
        inbox.me = "pjhagent"
        inbox.deliver = lambda repo, url, text, mode=INBOX.CHAT: (parent_alerts.append(text) or "sent")  # type: ignore[method-assign]

        # 1. 首次命中屏尾网络报错 -> 自动发「继续」续跑
        resumed1 = inbox.recover_errored_schedulers()
        self.assertEqual(resumed1, ["delivery-scheduler-05a290"])
        self.assertEqual(sends, [("t1tt", "继续")])
        self.assertEqual(parent_alerts, [])
        self.assertNotIn("escalated_at", state["scheduler_recoveries"]["t1tt"])

        # 2. 发完「继续」终端毫无变化（相同 digest）-> 立即熔断升级并通知父单，不再刷「继续」
        now_t += 60
        resumed2 = inbox.recover_errored_schedulers()
        self.assertEqual(resumed2, [])
        self.assertEqual(len(sends), 1)
        self.assertIn("escalated_at", state["scheduler_recoveries"]["t1tt"])
        self.assertEqual(len(parent_alerts), 1)
        self.assertIn("子单调度者异常中断", parent_alerts[0])

        # 3. 历史旧报错留在滚屏上方、下方已产出正常回复 -> 自动清零恢复状态，绝不误触发
        screen_text = (
            "⚠ There was a network issue connecting to the server, please try again.\n"
            "Error ID: 7a6e0d46-02c8-4945-88d4-efcfc0b9b82e-87\n"
            "已完成官网活动改造并在 #23 交卷。\n"
        )
        now_t += 60
        self.assertEqual(inbox.recover_errored_schedulers(), [])
        self.assertNotIn("t1tt", state["scheduler_recoveries"])

        # 4. 硬认证错误（401 / token expired）-> 不发「继续」，直接熔断升级
        screen_text = "Error: 401 Unauthorized - token has expired, please login again\n"
        now_t += 60
        self.assertEqual(inbox.recover_errored_schedulers(), [])
        self.assertEqual(len(sends), 1)
        self.assertIn("escalated_at", state["scheduler_recoveries"]["t1tt"])
        self.assertIn("登录/代理/额度异常", state["scheduler_recoveries"]["t1tt"]["reason"])

    def test_launch_bypasses_cooldown_when_previous_target_exited_and_blocks_while_live(self) -> None:
        """回归 #758：600 秒冷却期内原窗格仍存活时拦截防重拉，确认原窗格已退出/关闭后立即放行重拉并刷新目标。"""
        u758 = "https://git.example/frontend/web-v1/-/issues/758"
        now_t = 1_000_000.0
        launched: list[str] = []
        launch_seq = [
            {"action": "created", "target": "delivery-scheduler-be97f1", "pane_id": "t215"},
            {"action": "created", "target": "delivery-scheduler-48ec01", "pane_id": "t217"},
            {"action": "reused", "target": "t1h7", "pane_id": "t1h7", "session": "/s.jsonl"},
        ]
        live_terms: list[dict[str, Any]] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launched.append(cmd[cmd.index("--task") + 1])
                return subprocess.CompletedProcess(cmd, 0, json.dumps(launch_seq[len(launched) - 1]), "")
            if cmd[:3] == ["hc", "ls", "--json"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": list(live_terms)}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: now_t

        # 1. 对话模式首次拉起 t215（不在 origins 中），记录 launch_targets
        self.assertTrue(inbox.launch(str(self.repo), "分析 #758", u758, u758))
        self.assertEqual(len(launched), 1)
        self.assertEqual(state["launch_targets"][u758]["pane_id"], "t215")
        self.assertEqual(state["launch_targets"][u758]["scheduler"], "delivery-scheduler-be97f1")

        # 2. 2 分钟后 t215 仍在线 -> 保持 600 秒冷却拦截防双调度
        live_terms.append({"address": "t215", "name": "delivery-scheduler-be97f1", "state": "live"})
        now_t += 120
        self.assertFalse(inbox.launch(str(self.repo), "继续 #758", u758, u758))
        self.assertEqual(len(launched), 1)

        # 3. 用户关闭 t215（状态 finished）后再重新派发 -> 立即放行拉起 t217，不卡满 600 秒
        live_terms[0]["state"] = "finished"
        now_t += 60
        self.assertTrue(inbox.launch(str(self.repo), "重新派发 #758", u758, u758))
        self.assertEqual(len(launched), 2)
        self.assertEqual(state["launch_targets"][u758]["pane_id"], "t217")
        self.assertEqual(state["launch_targets"][u758]["scheduler"], "delivery-scheduler-48ec01")

        # 4. 新拉起的 t217 在线时继续受冷却保护；退出后复用 t1h7 也遵守相同规则
        live_terms[:] = [{"address": "t217", "name": "delivery-scheduler-48ec01", "state": "live"}]
        now_t += 30
        self.assertFalse(inbox.launch(str(self.repo), "重复 #758", u758, u758))
        self.assertEqual(len(launched), 2)

        live_terms.clear()
        now_t += 30
        self.assertTrue(inbox.launch(str(self.repo), "再派 #758", u758, u758))
        self.assertEqual(len(launched), 3)
        self.assertEqual(state["launch_targets"][u758]["pane_id"], "t1h7")

        live_terms[:] = [{"address": "t1h7", "name": "delivery-scheduler-reuse", "state": "live"}]
        now_t += 30
        self.assertFalse(inbox.launch(str(self.repo), "复用保护 #758", u758, u758))
        self.assertEqual(len(launched), 3)

    def test_launch_cooldown_respects_other_live_scheduler_claiming_same_repo_issue(self) -> None:
        """原窗格已退出但同仓已有另一调度者挂了 hwf.issue 标签时仍拦截；不同仓同编号或已消失窗格不误拦。"""
        u758 = "https://git.example/frontend/web-v1/-/issues/758"
        other_repo = self.tmp / "look-monorepo"
        other_repo.mkdir(parents=True, exist_ok=True)
        now_t = 1_000_000.0
        launched: list[str] = []
        ls_terms: list[dict[str, Any]] = []
        get_map: dict[str, tuple[int, str, str]] = {}

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launched.append(cmd[cmd.index("--task") + 1])
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"action": "created", "target": "delivery-scheduler-new", "pane_id": "t220"}), ""
                )
            if cmd[:3] == ["hc", "ls", "--json"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": list(ls_terms)}), "")
            if cmd[:3] == ["hc", "get", "--json"]:
                rc, out, err = get_map[cmd[3]]
                return subprocess.CompletedProcess(cmd, rc, out, err)
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "launched_at": {u758: now_t - 60},
            "launch_targets": {u758: {"pane_id": "t215", "scheduler": "delivery-scheduler-old"}},
        }
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: now_t

        # 1. 同仓另一在线调度者（hc ls 无 labels，经 hc get 读到 hwf.issue=758）-> 仍保持冷却不重拉
        ls_terms[:] = [{"address": "t218", "name": "delivery-scheduler-alt", "state": "live"}]
        get_map["t218"] = (0, json.dumps({
            "address": "t218", "name": "delivery-scheduler-alt", "state": "live", "cwd": str(self.repo),
            "labels": {"hwf.role": "scheduler", "hwf.issue": "758", "hwf.repo": str(self.repo)},
        }), "")
        self.assertFalse(inbox.launch(str(self.repo), "重派 #758", u758, u758))
        self.assertEqual(launched, [])

        # 2. 不同仓同编号（look-monorepo#758）+ 刚退出的窗格（not_found）-> 不误拦，正常放行重拉
        ls_terms[:] = [
            {"address": "t218", "name": "delivery-scheduler-other-repo", "state": "live"},
            {"address": "t219", "name": "delivery-scheduler-gone", "state": "live"},
        ]
        get_map["t218"] = (0, json.dumps({
            "address": "t218", "name": "delivery-scheduler-other-repo", "state": "live", "cwd": str(other_repo),
            "labels": {"hwf.role": "scheduler", "hwf.issue": "758", "hwf.repo": str(other_repo)},
        }), "")
        get_map["t219"] = (3, "", json.dumps({"error": {"kind": "not_found", "message": 'no terminal "t219"'}}))
        self.assertTrue(inbox.launch(str(self.repo), "重派 #758", u758, u758))
        self.assertEqual(len(launched), 1)
        self.assertEqual(state["launch_targets"][u758]["pane_id"], "t220")

    def test_launch_cooldown_fails_closed_on_hc_errors_or_missing_target_and_falls_back_to_origin_pane(self) -> None:
        """hc 异常或无历史窗格记录时 fail-closed 保留冷却；旧态 origins.launch_pane 退出后可自动兜底放行。"""
        u758 = "https://git.example/frontend/web-v1/-/issues/758"
        now_t = 1_000_000.0
        launched: list[str] = []
        hc_ls_rc, hc_get_rc = 1, 1
        ls_terms: list[dict[str, Any]] = []

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launched.append(cmd[cmd.index("--task") + 1])
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"action": "created", "target": "delivery-scheduler-ok", "pane_id": "t230"}), ""
                )
            if cmd[:3] == ["hc", "ls", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, hc_ls_rc, json.dumps({"terminals": list(ls_terms)}) if hc_ls_rc == 0 else "", "daemon down"
                )
            if cmd[:3] == ["hc", "get", "--json"]:
                return subprocess.CompletedProcess(cmd, hc_get_rc, "", "timeout")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        # 1. 无历史窗格记录（旧状态）-> fail-closed 保持冷却
        state: dict[str, Any] = {"launched_at": {u758: now_t - 60}}
        inbox = INBOX.Inbox(CONFIG, state, run=fake_run, jev=None)
        inbox.now = lambda: now_t
        hc_ls_rc = 0
        self.assertFalse(inbox.launch(str(self.repo), "旧态 #758", u758, u758))

        # 2. 有 launch_targets 但 hc ls 失败 -> fail-closed 保持冷却
        state["launch_targets"] = {u758: {"pane_id": "t215", "scheduler": "delivery-scheduler-old"}}
        hc_ls_rc = 1
        self.assertFalse(inbox.launch(str(self.repo), "hc-ls失败 #758", u758, u758))

        # 3. hc ls 成功但查其他在线调度者详情报非 not_found 错误 -> fail-closed 保持冷却
        hc_ls_rc = 0
        ls_terms[:] = [{"address": "t218", "name": "delivery-scheduler-alt", "state": "live"}]
        hc_get_rc = 1
        self.assertFalse(inbox.launch(str(self.repo), "hc-get失败 #758", u758, u758))
        self.assertEqual(launched, [])

        # 4. 升级前仅留在 origins[url].launch_pane 的旧记录，原窗格已退出 -> 兜底识别并放行
        state.pop("launch_targets", None)
        state["origins"] = {
            u758: {"project": "frontend/web-v1", "project_id": 10, "iid": 758,
                   "repo": str(self.repo), "initiator": "pengjh", "launch_pane": "t215"},
        }
        ls_terms.clear()
        self.assertTrue(inbox.launch(str(self.repo), "旧origin兜底 #758", u758, u758))
        self.assertEqual(len(launched), 1)
        self.assertEqual(state["launch_targets"][u758]["pane_id"], "t230")


class ProactiveFollowedTests(unittest.TestCase):
    """验证 proactive.py 自动只读评论的 issue 会被收件箱纳入 followed，直接回复裸 /go 可被接住。"""

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="hwf-proactive-follow-")
        self.addCleanup(self.td.cleanup)
        self.tmp = Path(self.td.name)
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "gitlab-inbox.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_observe(self, rows: list[dict[str, Any]]) -> Path:
        p = self.tmp / "proactive-observe.jsonl"
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_proactive_commented_issue_accepts_bare_go_without_mention(self) -> None:
        """动态项目模式下，proactive 自动评论后无需 @机器人，后续回复裸 /go 能直接拉起交付。"""
        proj = "frontend/web-v1"
        u768 = f"https://git.example/{proj}/-/issues/768"
        t_comment = INBOX.parse_time("2026-12-19T11:20:12Z")
        now = t_comment + 60
        self._write_observe([{
            "id": "O-0180",
            "at": "2026-12-19T11:20:12Z",
            "key": f"issue:{proj}#768",
            "kind": "gitlab_issue",
            "url": u768,
            "verdict": "accepted",
            "auto_action": {
                "status": "commented",
                "target": "projects/frontend%2Fweb-v1/issues/768/notes",
                "comment_url": f"{u768}#note_42220",
                "rules": ["R2"],
            },
        }])

        issue_row = {
            "iid": 768,
            "project_id": 10,
            "web_url": u768,
            "state": "opened",
            "labels": [],
            "updated_at": "2026-12-19T11:20:12Z",
            "user_notes_count": 2,
        }
        world = FakeWorld(
            [],
            notes=[note(42220, author="pjhagent", body="只读分析；回复 `/go`。", created_at="2026-12-19T11:20:12Z")],
            owners={},
        )
        world.issue_labels = []
        get_paths: list[str] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and argv[5] == "GET":
                path = unquote(argv[6])
                get_paths.append(path)
                if path.startswith("issues?") or "/issues?state=opened" in path:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if path.startswith(f"projects/{proj}/issues?"):
                    params = parse_qs(path.partition("?")[2])
                    after = params.get("updated_after", [""])[0]
                    rows = [issue_row] if ("768" in params.get("iids[]", []) and (not after or issue_row["updated_at"] >= after)) else []
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
            return world(argv, **kwargs)

        state: dict[str, Any] = {
            "follow_since": now - 60,
            "last_reopen_poll": now,
            "followed_pruned_at": now,
            "watched_issues": {
                u768: {"url": u768, "project": proj, "project_id": 10, "iid": 768, "status": "standby"},
            },
        }
        inbox = INBOX.Inbox({**CONFIG, "dynamic_projects": True}, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: now
        inbox.project_cache.seed(proj, True)

        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            # 第 1 轮：同步 O-0180 进入 followed，补扫一次无用户新回复后清掉一次性补扫标记
            inbox.poll()
            self.assertIn(u768, state["followed"])
            self.assertIn("O-0180", state["proactive_followed"])
            self.assertNotIn("proactive_since", state["followed"][u768])
            self.assertNotIn("after_note_id", state["followed"][u768])
            self.assertEqual(world.launched, [])

            # 第 2 轮：2 小时后用户直接回裸 /go（不带 @pjhagent，无待办）
            now = INBOX.parse_time("2026-12-19T13:40:30Z")
            state["follow_since"] = now - 60
            issue_row["updated_at"] = "2026-12-19T13:40:03Z"
            issue_row["user_notes_count"] = 3
            world.notes.append(note(42337, author="pengjh", body="/go", created_at="2026-12-19T13:40:03Z"))
            inbox.poll()

            self.assertIn(u768, state["origins"])
            self.assertEqual(state["origins"][u768]["mode"], INBOX.DELIVER)
            self.assertEqual(state["watched_issues"][u768]["status"], "active")
            self.assertIn(42337, state["forwarded"])
            self.assertEqual(len(world.launched), 1)
            self.assertIn("发出 /go", world.launched[0])
            self.assertTrue(any("开始跑交付流程" in c for c in world.comments))

    def test_proactive_catchup_recovers_early_bare_go_without_replaying_pre_proactive_notes(self) -> None:
        """即使裸 /go 发生在 follow_since 之前，首次同步补扫仍按 after_note_id 精确补接且不重放分析前的旧评论。"""
        proj = "frontend/web-v1"
        u768 = f"https://git.example/{proj}/-/issues/768"
        now = INBOX.parse_time("2026-12-19T14:40:00Z")
        self._write_observe([{
            "id": "O-0180",
            "at": "2026-12-19T11:20:12Z",
            "key": f"issue:{proj}#768",
            "kind": "gitlab_issue",
            "url": u768,
            "verdict": "accepted",
            "auto_action": {
                "status": "commented",
                "comment_url": f"{u768}#note_42220",
            },
        }])

        issue_row = {
            "iid": 768,
            "project_id": 10,
            "web_url": u768,
            "state": "opened",
            "labels": [],
            "updated_at": "2026-12-19T13:40:03Z",
            "user_notes_count": 3,
        }
        world = FakeWorld(
            [],
            notes=[
                note(42000, author="pengjh", body="分析前的历史评论", created_at="2026-12-19T11:19:50Z"),
                note(42220, author="pjhagent", body="只读分析；回复 `/go`。", created_at="2026-12-19T11:20:12Z"),
                note(42337, author="pengjh", body="/go", created_at="2026-12-19T13:40:03Z"),
            ],
            owners={},
        )
        world.issue_labels = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and argv[5] == "GET":
                path = unquote(argv[6])
                if "author_username=" in path:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if path.startswith(f"projects/{proj}/issues?"):
                    params = parse_qs(path.partition("?")[2])
                    after = params.get("updated_after", [""])[0]
                    rows = [issue_row] if ("768" in params.get("iids[]", []) and (not after or issue_row["updated_at"] >= after)) else []
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
            return world(argv, **kwargs)

        state: dict[str, Any] = {
            "follow_since": now - 60,  # 14:39，远晚于 13:40 的 /go
            "last_reopen_poll": now,
            "followed_pruned_at": now,
        }
        inbox = INBOX.Inbox(CONFIG, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: now

        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.poll()

        self.assertIn(u768, state["origins"])
        self.assertEqual(state["origins"][u768]["mode"], INBOX.DELIVER)
        self.assertIn(42337, state["forwarded"])
        self.assertNotIn(42000, state["forwarded"])
        self.assertEqual(len(world.launched), 1)
        self.assertNotIn("proactive_since", state["followed"][u768])
        self.assertNotIn("after_note_id", state["followed"][u768])

    def test_proactive_sync_filters_and_retries_transient_project_check(self) -> None:
        """忽略流水线/非accepted/超7天旧单/已结单，已同步记录不重复拉回，项目校验瞬时失败下轮重试。"""
        proj = "frontend/web-v1"
        now = INBOX.parse_time("2026-12-19T15:00:00Z")
        u_old = f"https://git.example/{proj}/-/issues/550"
        u_closed = f"https://git.example/{proj}/-/issues/744"
        u_orig = f"https://git.example/{proj}/-/issues/758"
        u_new = f"https://git.example/{proj}/-/issues/775"
        self._write_observe([
            {"id": "O-0100", "at": "2026-12-19T12:00:00Z", "kind": "gitlab_pipeline", "url": "https://git.example/frontend/web-v1/-/pipelines/9",
             "verdict": "accepted", "auto_action": {"status": "commented"}},
            {"id": "O-0101", "at": "2026-12-19T12:00:00Z", "kind": "gitlab_issue", "url": f"https://git.example/{proj}/-/issues/770",
             "verdict": "would_accept"},
            {"id": "O-0102", "at": "2026-12-01T12:00:00Z", "kind": "gitlab_issue", "url": u_old,
             "verdict": "accepted", "auto_action": {"status": "commented", "comment_url": f"{u_old}#note_10"}},
            {"id": "O-0103", "at": "2026-12-17T12:00:00Z", "kind": "gitlab_issue", "url": u_closed,
             "verdict": "accepted", "auto_action": {"status": "commented", "comment_url": f"{u_closed}#note_20"}},
            {"id": "O-0104", "at": "2026-12-19T12:00:00Z", "kind": "gitlab_issue", "url": u_orig,
             "verdict": "accepted", "auto_action": {"status": "commented", "comment_url": f"{u_orig}#note_30"}},
            {"id": "O-0105", "at": "2026-12-19T14:00:00Z", "kind": "gitlab_issue", "url": u_new,
             "verdict": "accepted", "auto_action": {"status": "commented", "comment_url": f"{u_new}#note_40"}},
        ])

        state: dict[str, Any] = {
            "origins": {u_orig: {"project": proj, "project_id": 10, "iid": 758, "repo": REPO}},
            "closed_origins": {u_closed: {"project": proj, "project_id": 10, "iid": 744, "closed_at": INBOX.parse_time("2026-12-18T12:00:00Z")}},
        }
        fail_proj = [True]

        def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and argv[5] == "GET" and unquote(argv[6]) == f"projects/{proj}":
                if fail_proj[0]:
                    return subprocess.CompletedProcess(argv, 1, "", "503 Service Unavailable")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"archived": False}), "")
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        inbox = INBOX.Inbox({**CONFIG, "dynamic_projects": True}, state, run=run, jev=None)
        inbox.now = lambda: now
        inbox.sleep = lambda _: None

        # 第 1 次：项目校验持续失败 -> 不缓存文件签名，也不提前标 O-0105 为已同步
        self.assertEqual(inbox.sync_proactive_followed(), [])
        self.assertNotIn(u_new, state["followed"])
        self.assertNotIn("O-0105", state["proactive_followed"])
        self.assertNotIn(u_old, state["followed"])
        self.assertNotIn(u_closed, state["followed"])
        self.assertNotIn(u_orig, state["followed"])

        # 第 2 次：重试成功 -> 仅加入 u_new
        fail_proj[0] = False
        self.assertEqual(inbox.sync_proactive_followed(), [u_new])
        self.assertEqual(list(state["followed"]), [u_new])
        self.assertEqual(state["followed"][u_new]["after_note_id"], 40)

        # 模拟日后关单被清出 followed，再重写/触碰文件，已同步的 O-0105 绝不再拉回
        state["followed"].pop(u_new)
        inbox._pro_obs_sig = None
        self.assertEqual(inbox.sync_proactive_followed(), [])
        self.assertNotIn(u_new, state["followed"])

    def test_proactive_scout_to_inbox_bare_go_end_to_end(self) -> None:
        """真实 proactive.Scout 落盘 proactive-observe.jsonl 后，收件箱能端到端接住裸 /go。"""
        pro_spec = importlib.util.spec_from_file_location(
            "proactive_e2e", Path(__file__).resolve().parents[1] / "scripts/proactive.py"
        )
        assert pro_spec is not None and pro_spec.loader is not None
        pro_mod = importlib.util.module_from_spec(pro_spec)
        pro_spec.loader.exec_module(pro_mod)

        proj = "frontend/web-v1"
        u768 = f"https://git.example/{proj}/-/issues/768"
        rules = self.tmp / "proactive-rules.md"
        rules.write_text(
            "## R2 有人报了 bug 但没人管\n- 档位：auto\n- 来源：GitLab issue\n"
            "- 什么情况：具体缺陷\n- 做什么：只读分析\n- 额外要求：不改代码\n",
            encoding="utf-8",
        )
        t0 = INBOX.parse_time("2026-12-19T09:00:00Z")
        cur_t = [t0]
        repo_dir = self.tmp / "repo-web-v1"
        repo_dir.mkdir()
        notes_store: list[dict[str, Any]] = []
        issue_obj: dict[str, Any] = {
            "iid": 768, "project_id": 10, "title": "切换会话跳动", "description": "点了没反应",
            "labels": [], "assignees": [{"username": "pengjh"}], "author": {"username": "nmagent"},
            "created_at": pro_mod.iso(t0 - 3 * 3600), "updated_at": pro_mod.iso(t0 - 3 * 3600),
            "web_url": u768, "state": "opened", "user_notes_count": 0,
        }

        def pro_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "glab":
                method, path = cmd[cmd.index("-X") + 1], unquote(cmd[cmd.index("-X") + 2])
                if method == "POST":
                    body = dict(cmd[i + 1].split("=", 1) for i, c in enumerate(cmd) if c == "-f").get("body", "")
                    notes_store.append(note(42220, author="pjhagent", body=body, created_at=pro_mod.iso(cur_t[0])))
                    issue_obj["updated_at"] = pro_mod.iso(cur_t[0])
                    issue_obj["user_notes_count"] = len(notes_store)
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 42220, "body": body}), "")
                base = path.split("?")[0]
                if base == "user":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"username": "pjhagent"}), "")
                if base == "todos":
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if base == "issues":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([issue_obj]), "")
                if base == f"projects/{proj}/issues/768":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issue_obj), "")
                if base == f"projects/{proj}/issues/768/notes":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(notes_store), "")
            if cmd[0] in ("omp", "pi"):
                is_ro = "--tools" in cmd and cmd[cmd.index("--tools") + 1] in ("read,grep,glob", "read,grep,find,ls")
                txt = (
                    "只读分析完成；如需开始修改与交付，请在此回复 `/go`。"
                    if is_ro else json.dumps({"summary": "bug", "plan": "只读分析", "flag": "",
                                             "rules": [{"id": "R2", "hit": True, "why": "缺陷"}]})
                )
                payload = {"type": "turn_end", "message": {"content": [{"type": "text", "text": txt}],
                                                           "usage": {"totalTokens": 100}, "stopReason": "stop"}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload, ensure_ascii=False), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        scout = pro_mod.Scout(
            {"host": "git.example", "projects": [proj], "allowed_users": ["pengjh"],
             "local_projects": {proj: str(repo_dir)}},
            files=pro_mod.Files(self.tmp), run=pro_run, now=lambda: cur_t[0], rules_path=rules, jev=None,
        )
        scout._user_token_loaded, scout._user_token_value = True, ""
        scout.tick()  # 首次建水位
        cur_t[0] += pro_mod.DEFAULTS["gitlab_every_s"] + 1
        scout.tick()  # 命中 R2，发 #note_42220 并写入 proactive-observe.jsonl
        self.assertEqual(len(notes_store), 1)
        self.assertIn("/go", notes_store[0]["body"])

        # 用户随后在 GitLab 直接回复裸 /go（不带 @pjhagent）
        cur_t[0] += 1800
        notes_store.append(note(42337, author="pengjh", body="/go", created_at=pro_mod.iso(cur_t[0])))
        issue_obj["updated_at"] = pro_mod.iso(cur_t[0])
        issue_obj["user_notes_count"] = len(notes_store)

        world = FakeWorld([], notes=notes_store, owners={})
        world.issue_labels = []
        world.by_iid = [issue_obj]
        state: dict[str, Any] = {"follow_since": cur_t[0] + 600, "last_reopen_poll": cur_t[0] + 600,
                                 "followed_pruned_at": cur_t[0] + 600}
        inbox = INBOX.Inbox(CONFIG, state, run=world, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: cur_t[0] + 600
        with patch.object(INBOX.time, "time", side_effect=lambda: cur_t[0] + 600):
            inbox.poll()

        self.assertIn(u768, state["origins"])
        self.assertEqual(state["origins"][u768]["mode"], INBOX.DELIVER)
        self.assertIn(42337, state["forwarded"])
        self.assertEqual(len(world.launched), 1)

    def test_proactive_catchup_preserves_retry_on_delivery_failure_and_skips_notes_to_others(self) -> None:
        """补扫阶段派发失败时保留补扫标记供下轮重试；回复 @他人 仍正常跳过不误拉起。"""
        proj = "frontend/web-v1"
        u768 = f"https://git.example/{proj}/-/issues/768"
        now = INBOX.parse_time("2026-12-19T14:40:00Z")
        self._write_observe([{
            "id": "O-0181",
            "at": "2026-12-19T11:20:12Z",
            "key": f"issue:{proj}#768",
            "kind": "gitlab_issue",
            "url": u768,
            "verdict": "accepted",
            "auto_action": {"status": "commented", "comment_url": f"{u768}#note_500"},
        }])

        issue_row = {
            "iid": 768, "project_id": 10, "web_url": u768, "state": "opened",
            "labels": [], "updated_at": "2026-12-19T13:40:03Z", "user_notes_count": 3,
        }
        world = FakeWorld(
            [],
            notes=[
                note(500, author="pjhagent", body="只读分析", created_at="2026-12-19T11:20:12Z"),
                note(501, author="pengjh", body="@colleague 帮我看下这个", created_at="2026-12-19T13:30:00Z"),
                note(502, author="pengjh", body="/go", created_at="2026-12-19T13:40:03Z"),
            ],
            owners={u768: ("frontend-web-v1-768", "w1:p1")},
            prompt_rc=1,  # 第 1 轮模拟投递失败
        )
        world.issue_labels = []
        world.by_iid = [issue_row]

        state: dict[str, Any] = {"follow_since": now - 60, "last_reopen_poll": now, "followed_pruned_at": now}
        inbox = INBOX.Inbox(CONFIG, state, run=world, jev=None)
        inbox.me = "pjhagent"
        inbox.now = lambda: now

        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.poll()
            # @colleague 已被跳过记入 forwarded；/go 因 prompt_rc=1 失败，补扫标记保留等待重试
            self.assertIn(501, state["forwarded"])
            self.assertNotIn(502, state["forwarded"])
            self.assertEqual(state["followed"][u768]["after_note_id"], 500)
            self.assertNotIn(u768, state["origins"])

            # 第 2 轮恢复投递 -> 重试成功，拉起交付并清理补扫标记
            world.prompt_rc = 0
            now += 60
            inbox.poll()
            self.assertIn(502, state["forwarded"])
            self.assertIn(u768, state["origins"])
            self.assertEqual(state["origins"][u768]["mode"], INBOX.DELIVER)
            self.assertNotIn("proactive_since", state["followed"][u768])
            self.assertNotIn("after_note_id", state["followed"][u768])


class RepoSwitchSingleSchedulerTests(unittest.TestCase):
    """回归：切换项目本地克隆目录配置后，在途任务不得因 @提及/跟进 查新目录而多开双调度。"""

    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="hwf-repo-switch-")
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _repo_aware_runner(
        owners_by_repo: dict[tuple[str, str], tuple[str | None, str | None]],
        *,
        notes: list[dict[str, Any]] | None = None,
        todos: list[dict[str, Any]] | None = None,
        agents: list[dict[str, Any]] | None = None,
        by_iid: list[dict[str, Any]] | None = None,
        issue_details: dict[str, dict[str, Any]] | None = None,
    ):
        notes_list = list(notes or [])
        todos_list = list(todos or [])
        agents_list = list(agents or [])
        by_iid_list = list(by_iid or [])
        details = dict(issue_details or {})
        rec: dict[str, Any] = {
            "prompts": [], "launches": [], "comments": [], "done": [], "owner_queries": [],
        }

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"]:
                method, path = argv[5], argv[6]
                if method == "POST" and path.endswith("/notes"):
                    rec["comments"].append(str(FakeWorld._read_json_input(argv)["body"]))
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
                if method == "POST":
                    rec["done"].append(path)
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
                if method == "PUT":
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
                if path == "user":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"username": "pjhagent"}), "")
                if path.startswith("todos?"):
                    return subprocess.CompletedProcess(argv, 0, json.dumps(todos_list), "")
                if path.startswith("projects/") and "/issues?state=all" in path:
                    base, _, query = path.partition("?")
                    rows = []
                    for iid in map(int, parse_qs(query).get("iids[]", [])):
                        if (info := details.get(f"{base}/{iid}")) is not None:
                            rows.append({"iid": iid, **info})
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
                if "/issues?scope=all" in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([] if "author_username=" in path else by_iid_list), "")
                if "/issues?" in path:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if "/notes/" in path:
                    hit = next((n for n in notes_list if path.endswith(f"/{n['id']}")), None)
                    return subprocess.CompletedProcess(argv, 0 if hit else 1, json.dumps(hit) if hit else "", "" if hit else "404")
                if "/notes?" in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(sorted(notes_list, key=lambda n: -n["id"])), "")
                if path.startswith("projects/") and "/issues/" in path and path in details:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(details[path]), "")
                if path.startswith("projects/") and "/issues" not in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"archived": False}), "")
                return subprocess.CompletedProcess(argv, 0, "{}", "")
            if len(argv) >= 5 and argv[1].endswith("find-scheduler.py") and argv[3] == "--owner-of":
                repo_arg, url_arg = argv[2], argv[4]
                rec["owner_queries"].append((repo_arg, url_arg))
                tk, pn = owners_by_repo.get((repo_arg, url_arg), (None, None))
                return subprocess.CompletedProcess(
                    argv, 0,
                    json.dumps({
                        "task": tk, "pane": pn, "live_pane": pn,
                        "scheduler": f"delivery-scheduler-{pn}" if tk else None,
                        "status": "in-progress" if tk else None,
                    }),
                    "",
                )
            if len(argv) >= 3 and argv[1].endswith("start-scheduler.py") and "--launch" in argv:
                repo_val = argv[argv.index("--repo") + 1] if "--repo" in argv else ""
                task_val = argv[argv.index("--task") + 1] if "--task" in argv else ""
                rec["launches"].append((repo_val, task_val))
                return subprocess.CompletedProcess(
                    argv, 0,
                    json.dumps({"ok": True, "pane_id": "t-new", "scheduler": "delivery-scheduler-new", "launch_target": "delivery-scheduler-new"}),
                    "",
                )
            if argv[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"hidden_finished": 0, "terminals": [_to_hc_terminal(a) for a in agents_list]}), ""
                )
            if argv[:2] == ["hc", "get"]:
                target = argv[-1]
                hit = next((a for a in agents_list if (a.get("address") or a.get("pane_id")) == target), None)
                if hit is not None:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(_to_hc_terminal(hit)), "")
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"address": target, "state": "live", "status": {"state": "working"}, "labels": {}}), ""
                )
            if argv[:2] == ["hc", "send"]:
                pos = [a for a in argv[2:] if not a.startswith("-")]
                rec["prompts"].append((pos[0], pos[1]))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True}), "")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        return run, rec

    def test_mention_on_existing_origin_reuses_origin_repo_after_local_config_switch(self) -> None:
        """local 配置切到新克隆目录后，对已有 origin 的 @提及 必须复用 orig['repo']，禁止双开。"""
        old_repo = self.tmp / "demo-monorepo-old"
        new_repo = self.tmp / "demo-monorepo"
        old_repo.mkdir()
        new_repo.mkdir()
        proj = "frontend/demo-monorepo"
        u15 = f"https://git.example/{proj}/-/issues/15"

        td = {
            "id": 9001,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{u15}#note_42600",
            "author": {"username": "alice"},
            "project": {"id": 155, "path_with_namespace": proj},
            "target": {
                "id": 150, "iid": 15, "project_id": 155, "title": "发布迁移",
                "state": "opened", "labels": ["需求", "状态:等你处理"], "web_url": u15,
            },
        }
        notes = [note(42600, author="alice", body="@pjhagent 有没有用到 ENV_BUCKET？\n\n_（来自飞书秘书）_")]
        owners = {
            (str(old_repo), u15): ("frontend-demo-monorepo-15", "t1x4"),
            (str(new_repo), u15): (None, None),
        }
        run, rec = self._repo_aware_runner(owners, notes=notes, todos=[td])
        cfg = {
            "host": "git.example",
            "allowed_users": ["alice"],
            "dynamic_projects": True,
            "projects": {proj: str(new_repo)},
            "code_root": str(self.tmp),
            "auto_clone": False,
        }
        state: dict[str, Any] = {
            "origins": {
                u15: {
                    "project": proj, "project_id": 155, "iid": 15,
                    "repo": str(old_repo), "initiator": "alice",
                    "last_note_id": 42599, "mode": INBOX.DELIVER,
                    "launch_pane": "t1x4", "launch_target": "delivery-scheduler-t1x4",
                },
            },
            "follow_since": 1000.0,
        }
        inbox = INBOX.Inbox(cfg, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.handle_mention(td)

        self.assertEqual(rec["launches"], [], "不应在新目录另起第二个调度者")
        self.assertEqual(len(rec["prompts"]), 1)
        self.assertEqual(rec["prompts"][0][0], "t1x4")
        self.assertIn("ENV_BUCKET", rec["prompts"][0][1])
        self.assertEqual(state["origins"][u15]["repo"], str(old_repo))
        self.assertEqual(state["origins"][u15]["launch_pane"], "t1x4")

    def test_followed_chat_session_reuses_live_old_repo_and_switches_when_dead(self) -> None:
        """非 origin 对话单在旧目录仍有存活会话时，@提及与普通跟进均复用旧目录；旧调度退出后切回新配置目录。"""
        old_repo = self.tmp / "demo-monorepo-old"
        new_repo = self.tmp / "demo-monorepo-new"
        old_repo.mkdir()
        new_repo.mkdir()
        proj = "frontend/demo-monorepo"
        u30 = f"https://git.example/{proj}/-/issues/30"

        td1 = {
            "id": 9101,
            "action_name": "mentioned",
            "target_type": "Issue",
            "target_url": f"{u30}#note_501",
            "author": {"username": "alice"},
            "project": {"id": 155, "path_with_namespace": proj},
            "target": {"id": 300, "iid": 30, "project_id": 155, "title": "排查", "state": "opened", "labels": [], "web_url": u30},
        }
        td2 = {
            **td1, "id": 9102, "target_url": f"{u30}#note_503",
        }
        notes = [
            note(501, author="alice", body="@pjhagent 继续看下", created_at="2026-12-20T10:01:00Z"),
            note(502, author="alice", body="补充一段日志", created_at="2026-12-20T10:02:00Z"),
        ]
        owners = {
            (str(old_repo), u30): ("frontend-demo-monorepo-30", "t-old"),
            (str(new_repo), u30): (None, None),
        }
        run, rec = self._repo_aware_runner(owners, notes=notes)
        cfg = {
            "host": "git.example",
            "allowed_users": ["alice"],
            "dynamic_projects": True,
            "projects": {proj: str(new_repo)},
            "code_root": str(self.tmp),
            "auto_clone": False,
        }
        state: dict[str, Any] = {
            "followed": {u30: {"project": proj, "iid": 30}},
            "scheduler_sessions": {
                "t-old": {
                    "started_at": 100.0, "turns": 2, "last_activity_at": 200.0,
                    "name": "delivery-scheduler-t-old", "repo": str(old_repo),
                    "task": "frontend-demo-monorepo-30", "url": u30,
                },
            },
            "follow_since": INBOX.parse_time("2026-12-20T10:00:00Z"),
        }
        inbox = INBOX.Inbox(cfg, state, run=run, jev=None)
        inbox.me = "pjhagent"

        # 1. @提及 命中旧目录存活会话 t-old
        inbox.handle_mention(td1)
        self.assertEqual(rec["launches"], [])
        self.assertEqual([p[0] for p in rec["prompts"]], ["t-old"])

        # 2. 不带 @提及 的普通跟进评论也复用旧目录存活会话 t-old
        iss_row = {
            "iid": 30, "project_id": 155, "web_url": u30, "state": "opened",
            "labels": [], "updated_at": "2026-12-20T10:02:05Z", "user_notes_count": 2,
        }
        self.assertTrue(inbox.poll_followed_issue(u30, "", iss_row, INBOX.parse_time("2026-12-20T10:00:00Z"), project=proj))
        self.assertEqual(rec["launches"], [])
        self.assertEqual([p[0] for p in rec["prompts"]], ["t-old", "t-old"])

        # 3. 旧调度者退出后，新 @提及 切换到新配置目录 new_repo 启动
        owners[(str(old_repo), u30)] = ("frontend-demo-monorepo-30", None)
        notes2 = [*notes, note(503, author="alice", body="@pjhagent 旧窗口关了，重开继续", created_at="2026-12-20T10:03:00Z")]
        inbox.run, rec2 = self._repo_aware_runner(owners, notes=notes2)
        inbox.handle_mention(td2)
        self.assertEqual(len(rec2["launches"]), 1)
        self.assertEqual(rec2["launches"][0][0], str(new_repo))

    def test_deliver_falls_back_to_live_same_issue_owner_in_other_clone_and_ignores_borrowed(self) -> None:
        """deliver() 兜底：即使无 origin/会话记录，另一克隆目录有同单存活调度者也直接复用；他单借壳则不劫持。"""
        old_repo = self.tmp / "clone-a"
        new_repo = self.tmp / "clone-b"
        old_repo.mkdir()
        new_repo.mkdir()
        proj = "frontend/demo-monorepo"
        u15 = f"https://git.example/{proj}/-/issues/15"
        u16 = f"https://git.example/{proj}/-/issues/16"

        agents = [
            {
                "pane_id": "t-clone-a", "name": "delivery-scheduler-a",
                "cwd": str(old_repo), "agent_status": "idle", "state": "live",
            },
        ]
        owners = {
            (str(new_repo), u15): (None, None),
            (str(old_repo), u15): ("frontend-demo-monorepo-15", "t-clone-a"),
            (str(new_repo), u16): (None, None),
            # 模拟 #15 的 STATE 顺带提到了 #16（借壳关系），不应把 #16 劫持给 #15
            (str(old_repo), u16): ("frontend-demo-monorepo-15", "t-clone-a"),
        }
        run, rec = self._repo_aware_runner(owners, agents=agents)
        cfg = {
            "host": "git.example",
            "allowed_users": ["alice"],
            "dynamic_projects": True,
            "projects": {proj: str(new_repo)},
            "code_root": str(self.tmp),
            "auto_clone": False,
        }
        inbox = INBOX.Inbox(cfg, {}, run=run, jev=None)
        inbox.me = "pjhagent"

        rcpt15 = inbox.deliver(str(new_repo), u15, "转交 #15", INBOX.DELIVER)
        self.assertIn("已转交", rcpt15 or "")
        self.assertEqual(rec["launches"], [])
        self.assertEqual(rec["prompts"], [("t-clone-a", "转交 #15" + INBOX.NOTIFY_REMINDER)])

        rcpt16 = inbox.deliver(str(new_repo), u16, "转交 #16", INBOX.DELIVER)
        self.assertIn("目前没有在线负责人", rcpt16 or "")
        self.assertEqual(len(rec["launches"]), 1)
        self.assertEqual(rec["launches"][0][0], str(new_repo))

    def test_deleted_origin_repo_self_heals_to_new_configured_repo(self) -> None:
        """当旧 origin 目录已从磁盘删除时，resolve_issue_repo/poll_origin 自动切回新配置目录并同步 origins['repo']。"""
        deleted_old = self.tmp / "deleted-old-clone"
        new_repo = self.tmp / "new-clone"
        new_repo.mkdir()
        proj = "frontend/demo-monorepo"
        u15 = f"https://git.example/{proj}/-/issues/15"

        owners = {(str(new_repo), u15): ("frontend-demo-monorepo-15", "t-new")}
        notes = [note(600, author="alice", body="继续推进")]
        run, rec = self._repo_aware_runner(
            owners,
            notes=notes,
            issue_details={
                "projects/155/issues/15": {
                    "iid": 15, "project_id": 155, "state": "opened",
                    "labels": ["需求", "状态:开发中"], "updated_at": "2026-12-20T12:00:00Z", "user_notes_count": 2,
                },
            },
        )
        cfg = {
            "host": "git.example",
            "allowed_users": ["alice"],
            "dynamic_projects": True,
            "projects": {proj: str(new_repo)},
            "code_root": str(self.tmp),
            "auto_clone": False,
        }
        state: dict[str, Any] = {
            "origins": {
                u15: {
                    "project": proj, "project_id": 155, "iid": 15,
                    "repo": str(deleted_old), "initiator": "alice",
                    "last_note_id": 599, "mode": INBOX.DELIVER,
                },
            },
        }
        inbox = INBOX.Inbox(cfg, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.poll_origin(u15, state["origins"][u15])

        self.assertEqual(state["origins"][u15]["repo"], str(new_repo))
        self.assertEqual(rec["launches"], [])
        self.assertEqual([p[0] for p in rec["prompts"]], ["t-new"])


class AgyOverlayAndSendVerificationTests(unittest.TestCase):
    """回归 #78：agy 停在 /usage（Models & Quota）弹层或发后 started=false 时，先清弹层、未启动绝不标已转交。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hwf-inbox-agy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = patch.object(INBOX, "STATE_PATH", self.tmp / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_state_path_never_points_to_real_hwf_home(self) -> None:
        real_state = (Path.home() / ".hwf" / "state" / "gitlab-inbox.json").resolve()
        self.assertNotEqual(INBOX.STATE_PATH.resolve(), real_state)
        self.assertNotEqual((_SANDBOX_DIR / "gitlab-inbox.json").resolve(), real_state)

    OVERLAY_SCREEN = (
        "────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────\n"
        "└ Models & Quota\n"
        "  ↑/↓ Scroll · pgup/pgdown Page · esc Close\n"
        "                    accept-edits · Gemini Neon · medium\n"
    )
    NORMAL_SCREEN = (
        "────────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────────\n"
        "? for shortcuts     accept-edits · Gemini Neon · medium\n"
    )

    def test_poll_origin_dismisses_agy_overlay_before_forwarding_close_note(self) -> None:
        state = {"origins": {URL: {
            "project": "frontend/web-v1", "project_id": 10, "iid": 7,
            "repo": REPO, "initiator": "pengjh", "last_note_id": 5, "mode": INBOX.DELIVER,
        }}}
        world = FakeWorld([], notes=[note(6, body="已合并，关闭")])
        world.agent_status = "idle"
        world.screen = self.OVERLAY_SCREEN
        orig_call = world.__call__

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    argv, 0,
                    json.dumps({"address": argv[-1], "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}),
                    "",
                )
            if argv[:2] == ["hc", "keys"]:
                world.keys.append(argv[argv.index(argv[-1]):])
                world.screen = self.NORMAL_SCREEN
                return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True}), "")
            if argv[:2] == ["hc", "send"]:
                pos = [a for a in argv[2:] if not a.startswith("-")]
                world.prompt_panes.append(pos[0])
                world.prompts.append(pos[1])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"started": True, "status": "idle", "turn": 9}), "")
            return orig_call(argv, **kw)

        make(run, state).poll_origins()  # type: ignore[arg-type]
        self.assertEqual(world.keys, [["esc"]])
        self.assertEqual(len(world.prompts), 1)
        self.assertIn("已合并，关闭", world.prompts[0])
        self.assertIn(6, state["forwarded"])
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        self.assertTrue(any("已转交目标 issue" in body for body in world.comments))

    def test_poll_origin_does_not_mark_forwarded_when_send_not_started_and_retries_next_poll(self) -> None:
        state = {"origins": {URL: {
            "project": "frontend/web-v1", "project_id": 10, "iid": 7,
            "repo": REPO, "initiator": "pengjh", "last_note_id": 5, "mode": INBOX.DELIVER,
        }}}
        world = FakeWorld([], notes=[note(6, body="已合并，关闭")])
        world.agent_status = "idle"
        world.screen = self.NORMAL_SCREEN
        started_flag = [False]
        orig_call = world.__call__

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    argv, 0,
                    json.dumps({"address": argv[-1], "state": "live", "status": {"app": "antigravity", "state": "idle"}, "turn": 9}),
                    "",
                )
            if argv[:2] == ["hc", "send"]:
                pos = [a for a in argv[2:] if not a.startswith("-")]
                world.prompt_panes.append(pos[0])
                world.prompts.append(pos[1])
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"started": started_flag[0], "status": "idle", "turn": 9}), ""
                )
            return orig_call(argv, **kw)

        inbox = make(run, state)  # type: ignore[arg-type]
        # 第 1 轮：hc send 退出码 0 但 started=false（消息被吞）-> 不记 forwarded、不推进 last_note_id、不回假已转交
        inbox.poll_origins()
        self.assertNotIn(6, state.get("forwarded", []))
        self.assertEqual(state["origins"][URL]["last_note_id"], 5)
        self.assertTrue(state["origins"][URL].get("note_retry"))
        self.assertEqual(world.comments, [])

        # 第 2 轮：窗格恢复正常，started=true -> 自动重试送达并标为已转发
        started_flag[0] = True
        inbox.poll_origins()
        self.assertIn(6, state["forwarded"])
        self.assertEqual(state["origins"][URL]["last_note_id"], 6)
        self.assertFalse(state["origins"][URL].get("note_retry"))
        self.assertTrue(any("已转交目标 issue" in body for body in world.comments))

    def test_recover_errored_schedulers_escalates_when_resume_prompt_not_started(self) -> None:
        err_screen = (
            "⚠ There was a network issue connecting to the server, please try again.\n"
            "Error ID: 11111111-2222-3333-4444-555555555555-1\n"
            "────────────────────────────────────────\n"
            ">\n"
            "? for shortcuts\n"
        )
        now_t = 1_000_000.0

        def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": [{
                    "pane_id": "t9er", "name": "delivery-scheduler-err", "state": "live",
                    "agent": "agy", "agent_status": "idle", "cwd": REPO,
                }]}), "")
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({
                        "address": "t9er", "name": "delivery-scheduler-err", "state": "live",
                        "status": {"app": "antigravity", "state": "idle"}, "turn": 2, "cwd": REPO,
                    }),
                    "",
                )
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": err_screen}), "")
            if cmd[:2] == ["hc", "send"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": False, "status": "idle", "turn": 2}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        state: dict[str, Any] = {
            "origins": {URL: {"project": "frontend/web-v1", "project_id": 10, "iid": 7, "repo": REPO}},
            "scheduler_sessions": {"t9er": {"name": "delivery-scheduler-err", "repo": REPO, "task": "frontend-web-v1-7", "url": URL}},
        }
        inbox = make(run, state)  # type: ignore[arg-type]
        inbox.now = lambda: now_t  # type: ignore[method-assign]
        resumed = inbox.recover_errored_schedulers()
        self.assertEqual(resumed, [])
        rec = state["scheduler_recoveries"]["t9er"]
        self.assertIn("did not start session", rec["reason"])
        self.assertTrue(rec.get("escalated_at"))

    def test_sync_untracked_evicts_work_item_alias_and_allows_future_revival(self) -> None:
        """飞书秘书写入 untracked-issues.json 后，收件箱同步清掉 origins/watched_issues/followed 且不拦截日后重新 @ 唤醒。"""
        work_item_url = "https://git.example/frontend/web-v1/-/work_items/7"
        state: dict[str, Any] = {
            "origins": {work_item_url: {"project": "frontend/web-v1", "project_id": 10, "iid": 7, "repo": REPO}},
            "watched_issues": {URL: {"project": "frontend/web-v1", "iid": 7, "status": "active", "event_key": "todo:1"}},
            "followed": {URL: {"project": "frontend/web-v1", "iid": 7}},
            "launch_targets": {URL: {"pane_id": "t1"}},
        }
        (self.tmp / "untracked-issues.json").write_text(json.dumps({
            URL: {"project": "frontend/web-v1", "iid": 7, "untracked_at": 1000.0, "event_key": "todo:1"},
        }), encoding="utf-8")
        world = FakeWorld([])
        inbox = make(world, state)
        dropped = inbox.sync_untracked()
        self.assertEqual(dropped, [URL])
        self.assertEqual(state["origins"], {})
        self.assertEqual(state["watched_issues"], {})
        self.assertEqual(state["followed"], {})
        self.assertEqual(state["launch_targets"], {})
        self.assertEqual(state["untracked_applied"].get(URL), 1000.0)

        # 日后在 GitLab 重新 @机器人 唤醒并重新入 origins：同一 untracked_at 不得被再次误删
        state["origins"][URL] = {"project": "frontend/web-v1", "project_id": 10, "iid": 7, "repo": REPO}
        self.assertEqual(inbox.sync_untracked(), [])
        self.assertIn(URL, state["origins"])

        # 退跟清单移除该单后，untracked_applied 随之清理
        (self.tmp / "untracked-issues.json").write_text("{}", encoding="utf-8")
        inbox.sync_untracked()
        self.assertNotIn(URL, state["untracked_applied"])

    def test_unindexed_live_launch_routes_followup_blocks_post_cooldown_duplicate_and_unlocks_safely(self) -> None:
        """回归 backend/asset#8：未写 INDEX 时追问直转已拉起窗格、error 期不双开也不吞消息（超 600s 同拦）、退出或改接他单立即解锁。"""
        u8 = "https://git.example/backend/asset/-/issues/8"
        u9 = "https://git.example/backend/asset/-/issues/9"
        asset_repo = self.tmp / "asset"
        (asset_repo / ".hwf/tmp").mkdir(parents=True, exist_ok=True)
        now_t = 1_000_000.0
        launched: list[str] = []
        sent: list[tuple[str, str]] = []
        live_terms: list[dict[str, Any]] = []
        launch_seq = [
            {"action": "created", "target": "delivery-scheduler-6764c2", "pane_id": "t2zn"},
            {"action": "created", "target": "delivery-scheduler-4b0bb8", "pane_id": "t2zp"},
            {"action": "created", "target": "delivery-scheduler-next99", "pane_id": "t2zq"},
        ]

        def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) >= 3 and cmd[1].endswith("start-scheduler.py") and "--launch" in cmd:
                launched.append(cmd[cmd.index("--task") + 1])
                return subprocess.CompletedProcess(cmd, 0, json.dumps(launch_seq[len(launched) - 1]), "")
            if len(cmd) >= 3 and cmd[1].endswith("find-scheduler.py"):
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"task": None, "pane": None, "live_pane": None, "scheduler": None, "status": None}), ""
                )
            if cmd[:3] == ["hc", "ls", "--json"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": list(live_terms)}), "")
            if cmd[:2] == ["hc", "send"]:
                pos = [a for a in cmd[2:] if not a.startswith("-")]
                sent.append((pos[0], pos[1]))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        cfg = {**CONFIG, "projects": {"backend/asset": str(asset_repo)}}
        state: dict[str, Any] = {}
        inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
        inbox.now = lambda: now_t  # type: ignore[method-assign]

        # 1. 首次拉起 t2zn：同步登记 launch_targets 与 scheduler_sessions（带 url/repo/task）
        rcpt1 = inbox.deliver(str(asset_repo), u8, "首次提问 #note_47212", INBOX.CHAT)
        self.assertIsNotNone(rcpt1)
        self.assertEqual(len(launched), 1)
        self.assertEqual(state["launch_targets"][u8]["pane_id"], "t2zn")
        self.assertEqual(state["scheduler_sessions"]["t2zn"]["url"], u8)
        self.assertEqual(state["scheduler_sessions"]["t2zn"]["repo"], str(asset_repo))
        self.assertEqual(state["scheduler_sessions"]["t2zn"]["task"], "backend-asset-8")

        # 2. 尚未写 INDEX.md，但 t2zn 正常 working -> 29 秒后补充提问直转 t2zn，不刷 recent、不重拉
        live_terms[:] = [{
            "address": "t2zn", "name": "delivery-scheduler-6764c2", "state": "live",
            "status": {"app": "antigravity", "state": "working"}, "cwd": str(asset_repo),
        }]
        now_t += 29
        rcpt2 = inbox.deliver(str(asset_repo), u8, "补充提问 #note_47214", INBOX.CHAT)
        self.assertIn("已转交目标 issue", rcpt2 or "")
        self.assertEqual(len(launched), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "t2zn")

        # 3. t2zn 处于 error 停机（尚未写 INDEX.md），即便超过 600 秒冷却期也绝不盲目双开、也不吞消息
        live_terms[0]["status"] = {"app": "antigravity", "state": "error"}
        now_t += 700
        self.assertIsNone(inbox.deliver(str(asset_repo), u8, "报错期补充提问", INBOX.CHAT))
        self.assertFalse(inbox.launch(str(asset_repo), "直接重拉", u8, u8))
        self.assertEqual(len(launched), 1)
        self.assertEqual(len(sent), 1)

        # 4. 外部退路 A：原窗格 t2zn 已改接 #9（scheduler_sessions 切换或 hwf.issue 变更）-> 不错发给 t2zn，立即放行给 #8 新建 t2zp
        state["scheduler_sessions"]["t2zn"]["url"] = u9
        rcpt3 = inbox.deliver(str(asset_repo), u8, "改接后重派 #8", INBOX.CHAT)
        self.assertIn("已转交调度入口", rcpt3 or "")
        self.assertEqual(len(launched), 2)
        self.assertEqual(state["launch_targets"][u8]["pane_id"], "t2zp")

        # 5. 外部退路 B：t2zp 退出关闭 -> 超过或未超冷却期均立刻解锁拉起 t2zq
        live_terms[:] = [{
            "address": "t2zp", "name": "delivery-scheduler-4b0bb8", "state": "finished",
            "cwd": str(asset_repo),
        }]
        now_t += 30
        self.assertTrue(inbox.launch(str(asset_repo), "退出后重拉", u8, u8))
        self.assertEqual(len(launched), 3)
        self.assertEqual(state["launch_targets"][u8]["pane_id"], "t2zq")

    def test_recover_errored_schedulers_handles_unindexed_boot_model_error_and_ignores_prose(self) -> None:
        """回归 backend/asset#8：对话模式首轮断网报 plan model not specified（未写 INDEX）能自动续跑并熔断，正文提及超时不误判。"""
        u8 = "https://git.example/backend/asset/-/issues/8"
        now_t = 1_000_000.0
        sends: list[tuple[str, str]] = []
        screen_text = (
            "failed to construct executor: plan model not specified; you must specify a valid model\n"
            "────────────────────────────────────────\n"
            ">\n"
            "? for shortcuts\n"
        )

        def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["hc", "ls"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"terminals": [{
                    "pane_id": "t2zn", "name": "delivery-scheduler-6764c2", "state": "live",
                    "agent": "agy", "agent_status": "idle", "cwd": REPO,
                }]}), "")
            if cmd[:2] == ["hc", "get"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "address": "t2zn", "name": "delivery-scheduler-6764c2", "state": "live",
                    "status": {"app": "antigravity", "state": "idle"}, "cwd": REPO,
                }), "")
            if cmd[:2] == ["hc", "read"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": screen_text}), "")
            if cmd[:2] == ["hc", "send"]:
                pos = [a for a in cmd[2:] if not a.startswith("-")]
                sends.append((pos[0], pos[1]))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"started": True}), "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        # 仅有 launch_targets（无 origins、无 INDEX.md、甚至旧态无 scheduler_sessions）仍可自动续跑
        state: dict[str, Any] = {
            "launch_targets": {u8: {"pane_id": "t2zn", "scheduler": "delivery-scheduler-6764c2"}},
        }
        inbox = make(run, state)  # type: ignore[arg-type]
        inbox.now = lambda: now_t  # type: ignore[method-assign]
        self.assertEqual(inbox.recover_errored_schedulers(), ["delivery-scheduler-6764c2"])
        self.assertEqual(sends, [("t2zn", "继续")])
        self.assertEqual(state["scheduler_recoveries"]["t2zn"]["url"], u8)

        # 屏尾未动 -> 熔断升级登记 escalated_at（供秘书告警），不再重复发「继续」
        now_t += 60
        self.assertEqual(inbox.recover_errored_schedulers(), [])
        self.assertEqual(len(sends), 1)
        self.assertTrue(state["scheduler_recoveries"]["t2zn"].get("escalated_at"))

        # 普通中文回复里只讨论 TLS handshake timeout（非真实报错格式）-> 自动清零，绝不误触发续跑
        screen_text = (
            "排查结论：12:15 出现 TLS handshake timeout，已在报告中说明。\n"
            "────────────────────────────────────────\n"
            ">\n"
            "? for shortcuts\n"
        )
        now_t += 60
        self.assertEqual(inbox.recover_errored_schedulers(), [])
        self.assertNotIn("t2zn", state["scheduler_recoveries"])

    def test_poll_deduplicates_deferred_note_between_handle_mention_and_poll_followed(self) -> None:
        """回归 backend/asset#8：同一轮 poll 中 handle_mention 已延迟重试的 note，poll_followed 本轮不再重复触发第二次。"""
        u8 = "https://git.example/frontend/web-v1/-/issues/8"
        now_t = 1_000_000.0
        t8 = todo("mentioned", url=f"{u8}#note_47214", todo_id=901)
        t8["target"]["iid"] = 8
        n47214 = note(47214, body="@pjhagent 补充问题")
        world = FakeWorld([t8], notes=[n47214], owners={u8: (None, None)})
        world.by_iid = [{
            "iid": 8, "project_id": 10, "web_url": u8, "state": "opened",
            "updated_at": "2026-12-30T04:15:50Z", "user_notes_count": 2,
        }]
        state: dict[str, Any] = {
            "launched_at": {u8: now_t - 60},
            "followed": {u8: {"project": "frontend/web-v1", "iid": 8}},
            "follow_since": now_t - 120,
            "last_reopen_poll": now_t,
            "followed_pruned_at": now_t,
        }
        inbox = make(world, state)
        inbox.now = lambda: now_t  # type: ignore[method-assign]
        calls: list[int] = []
        orig_handle_note = inbox.handle_note

        def wrapped_handle_note(url: str, repo: str, n: dict[str, Any], where: Any, *, recent_notes=None) -> bool:
            calls.append(int(n["id"]))
            return orig_handle_note(url, repo, n, where, recent_notes=recent_notes)

        inbox.handle_note = wrapped_handle_note  # type: ignore[method-assign]
        inbox.poll()
        self.assertEqual(calls, [47214])  # 本轮仅尝试 1 次，不会在 poll_followed 再打第 2 次 recent
        self.assertIsNone(inbox._deferred_notes)

        # 下一轮清空 _deferred_notes，正常继续重试
        now_t += 60
        inbox.poll()
        self.assertEqual(calls, [47214, 47214])

    def test_24h_fast_reopen_buffer_detects_qa_reopen_immediately_and_clears_on_user_reply(self) -> None:
        """关闭 24h 内被外部验收机器人打回重开时，60s 内即恢复 origins 并写 watched_issues 重开提醒，不自动派调度；用户回复后立刻派调度并清重开标记。"""
        u131 = "https://git.example/frontend/web-v1/-/issues/131"
        proj = "frontend/web-v1"
        now = INBOX.parse_time("2026-12-31T06:35:13Z")
        reopen_iso = "2026-12-31T06:49:40Z"
        reply_iso = "2026-12-31T07:06:21Z"
        issue_state = ["closed"]
        issue_labels = [["需求"]]
        notes_store = [
            note(48137, author="pjhagent", body="**收尾回执**", created_at="2026-12-31T06:35:10Z"),
        ]
        world = FakeWorld([], notes=notes_store, owners={u131: (None, None)})

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"]:
                method, path = argv[5], unquote(argv[6])
                if method == "GET":
                    if path == "user":
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"username": "pjhagent", "id": 9}), "")
                    if path.startswith("todos?") or path.startswith("issues?"):
                        return subprocess.CompletedProcess(argv, 0, "[]", "")
                    if path.startswith(f"projects/{proj}/issues?state=opened"):
                        rows = (
                            [{
                                "iid": 131, "project_id": 155, "web_url": u131,
                                "title": "图片缩放清晰度不稳定", "state": "opened",
                                "updated_at": reopen_iso if len(notes_store) == 2 else reply_iso,
                                "user_notes_count": len(notes_store), "labels": list(issue_labels[0]),
                            }]
                            if issue_state[0] == "opened" else []
                        )
                        return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
                    if path.startswith(("projects/155/issues?state=all", f"projects/{proj}/issues?state=all")):
                        rows = [{
                            "iid": 131, "project_id": 155, "web_url": u131,
                            "title": "图片缩放清晰度不稳定", "state": issue_state[0],
                            "updated_at": reply_iso if len(notes_store) >= 3 else reopen_iso,
                            "user_notes_count": len(notes_store), "labels": list(issue_labels[0]),
                        }]
                        return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
                    if path.startswith("projects/155/issues/131/notes?"):
                        return subprocess.CompletedProcess(argv, 0, json.dumps(list(reversed(notes_store))), "")
                if method == "PUT" and "projects/155/issues/131?" in path:
                    params = parse_qs(path.partition("?")[2])
                    for part in params.get("add_labels", []):
                        for lb in part.split(","):
                            if lb and lb not in issue_labels[0]:
                                issue_labels[0].append(lb)
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
            return world(argv, **kw)

        state: dict[str, Any] = {
            "origins": {
                u131: {
                    "project": proj, "project_id": 155, "iid": 131, "repo": str(self.tmp),
                    "initiator": "pengjh", "last_note_id": 48137, "mode": INBOX.DELIVER,
                    "note_stamp": ["2026-12-31T06:35:10Z", 1],
                },
            },
            "watched_issues": {
                u131: {"url": u131, "project": proj, "project_id": 155, "iid": 131,
                       "title": "图片缩放清晰度不稳定", "kind": "assigned_user",
                       "actor": "qa-bot", "event_key": "user-todo:7955", "status": "active"},
            },
            "follow_since": now - 60,
            "last_reopen_poll": now,
            "followed_pruned_at": now,
        }
        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "ignored_actors": ["qa-bot"],
            "label": "herdr-auto", "projects": {proj: str(self.tmp)}, "dynamic_projects": True,
        }
        inbox = INBOX.Inbox(cfg, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.project_cache.seed(proj, True)

        # 1. 关单迁入 closed_origins，并移出 watched_issues
        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.now = lambda: now  # type: ignore[method-assign]
            inbox.poll()
        self.assertNotIn(u131, state["origins"])
        self.assertIn(u131, state["closed_origins"])
        self.assertNotIn(u131, state["watched_issues"])

        # 2. 60 秒后（远未到 5 分钟慢扫周期！）外部验收机器人打回重开并留言
        now += 60
        state["last_reopen_poll"] = now  # 显式锁定慢扫未到期，验证走的是 24h 高频缓冲
        issue_state[0] = "opened"
        notes_store.append(note(
            48152, author="qa-bot",
            body="提出人在飞书验收不通过，任务已重新打开，请继续修复。\n\n**不通过原因**\n> 缩放后图片仍偶尔模糊",
            created_at=reopen_iso,
        ))
        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.now = lambda: now  # type: ignore[method-assign]
            inbox.poll()
        self.assertIn(u131, state["origins"])
        self.assertNotIn(u131, state["closed_origins"])
        self.assertEqual(state["origins"][u131]["last_note_id"], 48152)
        self.assertEqual(state["origins"][u131]["reopen_actor"], "qa-bot")
        self.assertIn("缩放后图片仍偶尔模糊", state["origins"][u131]["reopen_excerpt"])
        self.assertGreater(state["origins"][u131]["reopened_at"], 0)
        # 写入 watched_issues 重开提醒事件供飞书秘书立刻推送，但绝不自动拉起调度者
        self.assertIn(u131, state["watched_issues"])
        wi = state["watched_issues"][u131]
        self.assertEqual(wi["kind"], "reopened")
        self.assertEqual(wi["actor"], "qa-bot")
        self.assertEqual(wi["event_key"], f"reopened:{u131}:note:48152")
        self.assertEqual(wi["note_url"], f"{u131}#note_48152")
        self.assertIn("缩放后图片仍偶尔模糊", wi["excerpt"])
        self.assertEqual(world.launched, [])

        # 3. 用户随后在 GitLab 直接评论（无需 @机器人）：立刻拉起新调度者并清除 reopened_at 标记
        now += 60
        notes_store.append(note(48185, author="pengjh", body="图片档位逻辑仔细检查下", created_at=reply_iso))
        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.now = lambda: now  # type: ignore[method-assign]
            inbox.poll()
        self.assertEqual(len(world.launched), 1)
        self.assertIn("图片档位逻辑仔细检查下", world.launched[0])
        self.assertNotIn("reopened_at", state["origins"][u131])
        self.assertNotIn("reopen_excerpt", state["origins"][u131])

    def test_24h_fast_reopen_suppresses_redundant_card_when_allowed_user_comments_immediately(self) -> None:
        """白名单用户自己重开并同步评论时，60s 内同轮恢复并直接派调度，不额外推送「暂未拉起」重开卡。"""
        u120 = "https://git.example/frontend/web-v1/-/issues/120"
        proj = "frontend/web-v1"
        now = INBOX.parse_time("2026-12-30T13:12:00Z")
        notes_store = [
            note(47578, author="pjhagent", body="**收尾回执**", created_at="2026-12-30T11:47:58Z"),
            note(47659, author="pengjh", body="补充截图，排查一下卡顿", created_at="2026-12-30T13:11:57Z"),
        ]
        world = FakeWorld([], notes=notes_store, owners={u120: (None, None)})

        def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and argv[5] == "GET":
                path = unquote(argv[6])
                if path == "user":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"username": "pjhagent", "id": 9}), "")
                if path.startswith("todos?") or path.startswith("issues?"):
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if path.startswith((f"projects/{proj}/issues?state=opened", "projects/155/issues?state=all")):
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{
                        "iid": 120, "project_id": 155, "web_url": u120, "title": "页面卡顿",
                        "state": "opened", "updated_at": "2026-12-30T13:11:57Z",
                        "user_notes_count": 2, "labels": ["需求", "状态:开发中"],
                    }]), "")
                if path.startswith("projects/155/issues/120/notes?"):
                    return subprocess.CompletedProcess(argv, 0, json.dumps(list(reversed(notes_store))), "")
            return world(argv, **kw)

        state: dict[str, Any] = {
            "closed_origins": {
                u120: {
                    "project": proj, "project_id": 155, "iid": 120, "repo": str(self.tmp),
                    "initiator": "pengjh", "last_note_id": 47578, "mode": INBOX.DELIVER,
                    "closed_at": now - 3600,
                },
            },
            "follow_since": now - 60,
            "last_reopen_poll": now,
            "followed_pruned_at": now,
        }
        cfg = {
            "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
            "projects": {proj: str(self.tmp)}, "dynamic_projects": True,
        }
        inbox = INBOX.Inbox(cfg, state, run=run, jev=None)
        inbox.me = "pjhagent"
        inbox.project_cache.seed(proj, True)
        with patch.object(INBOX.time, "time", side_effect=lambda: now):
            inbox.now = lambda: now  # type: ignore[method-assign]
            inbox.poll()
        self.assertIn(u120, state["origins"])
        self.assertNotIn(u120, state["watched_issues"])
        self.assertEqual(len(world.launched), 1)
        self.assertIn("排查一下卡顿", world.launched[0])
        self.assertNotIn("reopened_at", state["origins"][u120])

    def test_closed_watched_24h_buffer_restores_standby_reopen_and_expires_after_24h(self) -> None:
        """非 origin 待处理单关闭后纳入 24h closed_watched 缓冲：24h 内重开自动恢复并推提醒，超过 24h 自动淘汰；已取消跟踪单绝不复活。"""
        proj = "frontend/web-v1"
        u_recent = f"https://git.example/{proj}/-/issues/801"
        u_expire = f"https://git.example/{proj}/-/issues/802"
        u_old = f"https://git.example/{proj}/-/issues/803"
        now = 1_800_000_000.0
        iso_recent = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 300))
        iso_old = INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now - 3 * 86400))
        reopen_open: set[int] = set()

        def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"]:
                path = unquote(argv[6])
                if "/issues?state=all" in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([
                        {"iid": 801, "project_id": 10, "web_url": u_recent, "title": "刚关待处理单",
                         "state": "closed", "closed_at": iso_recent},
                        {"iid": 802, "project_id": 10, "web_url": u_expire, "title": "将过期单",
                         "state": "closed", "closed_at": iso_recent},
                        {"iid": 803, "project_id": 10, "web_url": u_old, "title": "三天前旧单",
                         "state": "closed", "closed_at": iso_old},
                    ]), "")
                if "/issues?state=opened" in path:
                    rows = [
                        {"iid": 801, "project_id": 10, "web_url": u_recent, "title": "刚关待处理单",
                         "state": "opened", "updated_at": INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now + 60))}
                    ] if 801 in reopen_open and "iids[]=801" in path else []
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
                if "/issues/801/notes?" in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([]), "")
                if "/issues/801/resource_state_events?" in path:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([
                        {"id": 99, "state": "reopened", "user": {"username": "qa_reviewer"},
                         "created_at": INBOX.time.strftime("%Y-%m-%dT%H:%M:%SZ", INBOX.time.gmtime(now + 55))},
                    ]), "")
                if path == f"projects/{proj}":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"path_with_namespace": proj, "archived": False}), "")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        state: dict[str, Any] = {
            "last_reopen_poll": now,
            "watched_issues": {
                u_recent: {"url": u_recent, "project": proj, "project_id": 10, "iid": 801,
                           "title": "刚关待处理单", "kind": "assigned_user", "actor": "qa-bot",
                           "event_key": "user-todo:801", "status": "standby"},
                u_expire: {"url": u_expire, "project": proj, "project_id": 10, "iid": 802,
                           "title": "将过期单", "kind": "assigned_user", "actor": "qa-bot",
                           "event_key": "user-todo:802", "status": "standby"},
                u_old: {"url": u_old, "project": proj, "project_id": 10, "iid": 803,
                        "title": "三天前旧单", "kind": "assigned_user", "actor": "qa-bot",
                        "event_key": "user-todo:803", "status": "standby"},
            },
        }
        inbox = INBOX.Inbox({**CONFIG, "dynamic_projects": True}, state, run=fake_run, jev=None)
        inbox.me = "pjhagent"
        inbox.project_cache.seed(proj, True)

        # 1. prune_closed_watched：24h 内关闭的 #801/#802 进 closed_watched，三天前旧单 #803 不缓冲
        inbox.prune_closed_watched(now)
        self.assertEqual(state["watched_issues"], {})
        self.assertIn(u_recent, state["closed_watched"])
        self.assertIn(u_expire, state["closed_watched"])
        self.assertNotIn(u_old, state["closed_watched"])

        # 2. 60 秒后 #801 被 qa_reviewer 无评论重开：高频缓冲立刻恢复并借 resource_state_events 填操作人
        reopen_open.add(801)
        with patch.object(INBOX.time, "time", return_value=now + 60):
            inbox.track_reopened()
        self.assertNotIn(u_recent, state["closed_watched"])
        self.assertIn(u_recent, state["watched_issues"])
        w801 = state["watched_issues"][u_recent]
        self.assertEqual(w801["kind"], "reopened")
        self.assertEqual(w801["status"], "standby")
        self.assertEqual(w801["actor"], "qa_reviewer")
        self.assertEqual(w801["event_key"], f"reopened:{u_recent}:ev:99")

        # 3. 超过 24 小时后，未重开的 #802 从 closed_watched 自动过期清理
        with patch.object(INBOX.time, "time", return_value=now + INBOX.REOPEN_FAST_WINDOW_S + 10):
            inbox.track_reopened()
        self.assertNotIn(u_expire, state["closed_watched"])

    def test_track_reopened_does_not_advance_slow_poll_watermark_on_transient_error(self) -> None:
        """慢扫期遇瞬时 API 报错时不得提前推进 last_reopen_poll，确保下一轮可立即补查而非空等 5 分钟。"""
        proj = "frontend/web-v1"
        u90 = f"https://git.example/{proj}/-/issues/90"
        now = 1_800_000_000.0
        fail_once = [True]

        def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["glab", "api"] and "/issues?state=opened" in argv[6]:
                if fail_once[0]:
                    fail_once[0] = False
                    return subprocess.CompletedProcess(argv, 1, "", "502 Bad Gateway")
                return subprocess.CompletedProcess(argv, 0, json.dumps([
                    {"iid": 90, "project_id": 10, "web_url": u90, "title": "两天前单", "state": "opened"},
                ]), "")
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        state: dict[str, Any] = {
            "last_reopen_poll": now - 400,
            "reopen_since": now - 400,
            "closed_origins": {
                u90: {"project": proj, "project_id": 10, "iid": 90, "repo": "/r",
                      "initiator": "pengjh", "last_note_id": 1, "closed_at": now - 2 * 86400},
            },
        }
        inbox = INBOX.Inbox({**CONFIG, "dynamic_projects": True}, state, run=fake_run, jev=None)
        inbox.project_cache.seed(proj, True)
        with patch.object(INBOX.time, "time", return_value=now):
            with self.assertRaises(INBOX.InboxError):
                inbox.track_reopened()
        self.assertEqual(state["last_reopen_poll"], now - 400)
        self.assertEqual(state["reopen_since"], now - 400)

        # 下一轮（仅隔 60 秒）立刻重试成功并恢复
        with patch.object(INBOX.time, "time", return_value=now + 60):
            inbox.track_reopened()
        self.assertIn(u90, state["origins"])
        self.assertEqual(state["last_reopen_poll"], now + 60)

    def test_cross_repo_split_plan_auto_initializes_target_labels_board_and_local_exclude(self) -> None:
        """跨仓拆单首次触达未初始化目标项目时，收件箱自动补齐 GitLab 标签/需求看板与本地 exclude 且不脏仓、按项目缓存、403 不阻断建单。"""
        with tempfile.TemporaryDirectory(prefix="hwf-xrepo-init-") as td:
            root = Path(td)
            fe_repo = root / "web-v1"
            be_repo = root / "svc-be"
            ro_repo = root / "svc-ro"
            fe_repo.mkdir()
            for rdir in (be_repo, ro_repo):
                rdir.mkdir()
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=rdir, check=True)
                subprocess.run(["git", "config", "user.name", "t"], cwd=rdir, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=rdir, check=True)
                (rdir / "app.go").write_text("package main\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=rdir, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=rdir, check=True)

            parent_url = "https://git.example/frontend/web-v1/-/issues/910"
            task = "frontend-web-v1-910"
            pp = fe_repo / ".hwf" / "tmp" / task / "progress.json"
            pp.parent.mkdir(parents=True)
            pp.write_text(json.dumps({
                "issue": parent_url, "repo": str(fe_repo), "task": task,
                "release_mode": "independent", "main_branch": "main", "max_concurrency": 3,
                "approved_by": f"{parent_url}#note_1",
                "steps": [
                    {"title": "后端限额错误码", "project": "backend/svc-be", "state": "pending", "blocked_by": []},
                    {"title": "三方仓只读兼容", "project": "backend/svc-ro", "state": "pending", "blocked_by": []},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            labels: list[dict[str, Any]] = []
            boards: list[dict[str, Any]] = []
            label_gets = 0
            next_id = [100]
            created_children: list[str] = []
            launched: list[tuple[str, str]] = []

            def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                nonlocal label_gets
                if cmd and cmd[0] == "git":
                    return subprocess.run(cmd, **kw)
                if cmd[:2] == ["glab", "api"]:
                    method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
                    ep = unquote(cmd[6])
                    base = ep.split("?")[0]
                    payload = FakeWorld._read_json_input(cmd) if "--input" in cmd else {}
                    if "svc-ro" in base and (base.endswith("/labels") or base.endswith("/boards")):
                        return subprocess.CompletedProcess(cmd, 1, "", "403 Forbidden")
                    if base == "projects/backend/svc-be/labels":
                        if method == "GET":
                            label_gets += 1
                            return subprocess.CompletedProcess(cmd, 0, json.dumps(labels), "")
                        next_id[0] += 1
                        rec = {"id": next_id[0], **payload}
                        labels.append(rec)
                        return subprocess.CompletedProcess(cmd, 0, json.dumps(rec), "")
                    if base == "projects/backend/svc-be/boards":
                        if method == "GET":
                            return subprocess.CompletedProcess(cmd, 0, json.dumps(boards), "")
                        next_id[0] += 1
                        rec = {"id": next_id[0], "name": payload.get("name"), "lists": []}
                        boards.append(rec)
                        return subprocess.CompletedProcess(cmd, 0, json.dumps(rec), "")
                    if base.startswith("projects/backend/svc-be/boards/") and base.endswith("/lists") and method == "POST":
                        bid = int(base.split("/")[-2])
                        lb = next(x for x in labels if str(x["id"]) == str(payload.get("label_id")))
                        next(b for b in boards if b["id"] == bid)["lists"].append({"label": lb})
                        return subprocess.CompletedProcess(cmd, 0, "{}", "")
                    if base.endswith("/issues") and method == "POST":
                        created_children.append(base)
                        iid = 500 + len(created_children)
                        proj = base.removeprefix("projects/").removesuffix("/issues")
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({
                            "iid": iid, "project_id": 77 if "svc-be" in proj else 88,
                            "web_url": f"https://git.example/{proj}/-/issues/{iid}",
                        }), "")
                    if base.endswith("/issues") and method == "GET":
                        return subprocess.CompletedProcess(cmd, 0, "[]", "")
                    return subprocess.CompletedProcess(cmd, 0, "{}", "")
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            cfg = {
                "host": "git.example", "allowed_users": ["pengjh"], "label": "herdr-auto",
                "projects": {
                    "frontend/web-v1": str(fe_repo),
                    "backend/svc-be": str(be_repo),
                    "backend/svc-ro": str(ro_repo),
                },
                "dynamic_projects": False, "max_active_subtasks": 3,
            }
            state: dict[str, Any] = {
                "origins": {
                    parent_url: {
                        "project": "frontend/web-v1", "project_id": 10, "iid": 910,
                        "repo": str(fe_repo), "initiator": "pengjh", "last_note_id": 1,
                        "mode": INBOX.DELIVER, "notify": INBOX.QUIET,
                    }
                }
            }
            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                inbox = INBOX.Inbox(cfg, state, run=fake_run, jev=None)
                inbox.me, inbox.me_id = "pjhagent", 42
                inbox.launch = lambda repo, prompt, key, url=None: (launched.append((repo, url or "")) or True)  # type: ignore[method-assign]
                inbox.orchestrate_split_plans()

            # 1) backend/svc-be 自动补齐 10 个标准标签与 6 列需求看板，且工作树零脏文件、.git/info/exclude 含 .hwf/tmp/
            self.assertEqual(len(labels), 10)
            self.assertEqual(len(boards), 1)
            self.assertEqual(len(boards[0]["lists"]), 6)
            self.assertEqual(label_gets, 1)
            self.assertIn(".hwf/tmp/", (be_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertEqual(
                subprocess.run(["git", "status", "--porcelain"], cwd=be_repo, capture_output=True, text=True, check=True).stdout.strip(),
                "",
            )
            # 2) backend/svc-ro 返回 403 时不阻断建单和拉起，且两个跨仓子单均正常启动
            self.assertEqual(len(created_children), 2)
            self.assertEqual(len(launched), 2)
            # 3) 缓存生效：再触达 backend/svc-be 时不再重复查标签接口
            inbox._ensure_cross_repo_platform_ready("backend/svc-be", "backend%2Fsvc-be", str(be_repo))
            self.assertEqual(label_gets, 1)


class StandbyAutoAnalyzeTests(unittest.TestCase):
    """验证指派给白名单本人的正式新单满可配置延迟（默认 3 分钟）后自动拉起只读调度者与全部防护边界。"""

    def _make_env(self, root: Path, *, cfg_extra: dict[str, Any] | None = None, state: dict[str, Any] | None = None):
        repo = root / "look-monorepo"
        repo.mkdir(parents=True, exist_ok=True)
        local_cfg = root / "gitlab-inbox.local.json"
        issues: dict[int, dict[str, Any]] = {}
        notes_by_iid: dict[int, list[dict[str, Any]]] = {}
        user_todos: list[dict[str, Any]] = []
        launched: list[tuple[str, str, str, str]] = []
        now_box = [1_798_700_000.0]

        def fake_run(cmd, env=None, **kw):
            if cmd[0] != "glab":
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            method = cmd[cmd.index("-X") + 1]
            path = unquote(cmd[cmd.index("-X") + 2])
            base = path.split("?")[0]
            as_user = bool(env and env.get("GITLAB_TOKEN") == "user-tok")
            if base == "user":
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 71, "username": "pjhagent"}), "")
            if base == "todos":
                return subprocess.CompletedProcess(cmd, 0, json.dumps(user_todos if as_user else []), "")
            if base == "issues":
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            if base == "projects/frontend/look-monorepo":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"path_with_namespace": "frontend/look-monorepo", "archived": False}), "",
                )
            if "/issues/" in base and base.endswith("/notes"):
                iid = int(base.split("/issues/")[1].split("/")[0])
                return subprocess.CompletedProcess(cmd, 0, json.dumps(notes_by_iid.get(iid, [])), "")
            if "/issues/" in base and method == "GET":
                iid = int(base.split("/issues/")[1].split("/")[0])
                if iid not in issues:
                    return subprocess.CompletedProcess(cmd, 1, "", "404 Not Found")
                return subprocess.CompletedProcess(cmd, 0, json.dumps(issues[iid]), "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        cfg = {
            "host": "git.example",
            "allowed_users": ["pengjh"],
            "label": "herdr-auto",
            "ignored_actors": ["nmagent"],
            "projects": {"frontend/look-monorepo": str(repo)},
            "dynamic_projects": True,
            "local_config_path": str(local_cfg),
            **(cfg_extra or {}),
        }
        st: dict[str, Any] = state if state is not None else {}
        inbox = INBOX.Inbox(cfg, st, run=fake_run, jev=None)
        inbox.me, inbox.me_id = "pjhagent", 71
        inbox.now = lambda: now_box[0]  # type: ignore[method-assign]
        inbox._user_token_loaded = True
        inbox._user_token_value = "user-tok"
        inbox.launch = lambda r, t, k, u=None: (launched.append((r, t, k, u or "")) or True)  # type: ignore[method-assign]
        return inbox, st, repo, local_cfg, issues, notes_by_iid, user_todos, launched, now_box

    def test_assigned_issue_auto_analyzes_after_default_3min_and_ignores_nmagent_notes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inbox, st, repo, _, issues, notes_by_iid, user_todos, launched, now_box = self._make_env(
                root, state={"user_todo_watermark": 100, "user_assigned_since": "2026-12-31T00:00:00Z", "user_assigned_checked_at": 1_798_700_000.0},
            )
            url = "https://git.example/frontend/look-monorepo/-/issues/201"
            iss = {
                "iid": 201, "project_id": 155, "title": "修复模糊图片预览",
                "description": "图片打开时先糊后清", "state": "opened", "labels": ["需求"],
                "assignees": [{"username": "pengjh"}], "author": {"username": "nmagent"},
                "web_url": url, "updated_at": INBOX.iso_utc(now_box[0]),
            }
            issues[201] = iss
            notes_by_iid[201] = [
                {"id": 502, "system": False, "author": {"username": "nmagent"}, "body": "预诊卡", "created_at": INBOX.iso_utc(now_box[0] + 10)},
                {"id": 501, "system": True, "author": {"username": "nmagent"}, "body": "assigned to @pengjh", "created_at": INBOX.iso_utc(now_box[0])},
            ]
            user_todos.append({
                "id": 101, "action_name": "assigned", "created_at": INBOX.iso_utc(now_box[0] - 10),
                "author": {"username": "nmagent"}, "project": {"id": 155, "path_with_namespace": "frontend/look-monorepo"},
                "target_url": url, "target": iss,
            })

            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                inbox.poll_user_items()
                self.assertEqual(launched, [])
                self.assertEqual(st["watched_issues"][url]["status"], "standby")
                self.assertEqual(st["watched_issues"][url]["auto_analyze_delay_s"], 180)
                self.assertEqual(st["watched_issues"][url]["standby_since_ts"], now_box[0])

                # 2 分 59 秒未到点，不触发
                now_box[0] += 179
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertEqual(launched, [])

                # 满 3 分钟：nmagent 的预诊卡不阻断，自动拉起只读调度者并转 active
                now_box[0] += 1
                res = inbox.auto_analyze_standby()
                self.assertEqual(res, [url])
                self.assertEqual(len(launched), 1)
                self.assertIn(INBOX.CHAT_TAG, launched[0][1])
                self.assertIn("满 3 分钟未处理", launched[0][1])
                self.assertEqual(st["origins"][url]["mode"], INBOX.CHAT)
                self.assertEqual(st["origins"][url]["initiator"], "pengjh")
                self.assertEqual(st["origins"][url]["last_note_id"], 502)
                self.assertEqual(st["watched_issues"][url]["status"], "active")
                self.assertTrue(st["watched_issues"][url]["auto_analyze_done"])

                # 再调用不会重复拉起
                now_box[0] += 600
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertEqual(len(launched), 1)

    def test_configurable_delay_hot_reload_and_zero_delay_immediate_launch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inbox, st, _, local_cfg, issues, notes_by_iid, user_todos, launched, now_box = self._make_env(
                root,
                cfg_extra={"auto_analyze_assigned_delay_seconds": -5},  # 负数回退默认 180s
                state={"user_todo_watermark": 100, "user_assigned_since": "2026-12-31T00:00:00Z", "user_assigned_checked_at": 1_798_700_000.0},
            )
            self.assertEqual(inbox.auto_analyze_delay_s(), 180)
            url = "https://git.example/frontend/look-monorepo/-/issues/202"
            iss = {
                "iid": 202, "project_id": 155, "title": "配置热生效验证",
                "description": "desc", "state": "opened", "labels": ["需求"],
                "assignees": [{"username": "pengjh"}], "author": {"username": "nmagent"},
                "web_url": url, "updated_at": INBOX.iso_utc(now_box[0]),
            }
            issues[202] = iss
            notes_by_iid[202] = []
            user_todos.append({
                "id": 102, "action_name": "assigned", "created_at": INBOX.iso_utc(now_box[0]),
                "author": {"username": "nmagent"}, "project": {"id": 155, "path_with_namespace": "frontend/look-monorepo"},
                "target_url": url, "target": iss,
            })
            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                inbox.poll_user_items()
                now_box[0] += 60
                # 默认 180s，60s 尚未到点
                self.assertEqual(inbox.auto_analyze_standby(), [])
                # 热修改 gitlab-inbox.local.json 为 60 秒，免重启立刻生效
                local_cfg.write_text(json.dumps({"auto_analyze_assigned_delay_seconds": 60}), encoding="utf-8")
                self.assertEqual(inbox.auto_analyze_delay_s(), 60)
                self.assertEqual(inbox.auto_analyze_standby(), [url])

                # 设为 0 秒时，同轮 poll() 登记后立即拉起
                local_cfg.write_text(json.dumps({"auto_analyze_assigned_delay_seconds": 0}), encoding="utf-8")
                url0 = "https://git.example/frontend/look-monorepo/-/issues/203"
                iss0 = {**iss, "iid": 203, "title": "零延迟单", "web_url": url0}
                issues[203] = iss0
                notes_by_iid[203] = []
                user_todos.append({
                    "id": 103, "action_name": "assigned", "created_at": INBOX.iso_utc(now_box[0]),
                    "author": {"username": "nmagent"}, "project": {"id": 155, "path_with_namespace": "frontend/look-monorepo"},
                    "target_url": url0, "target": iss0,
                })
                inbox.poll_user_items()
                self.assertEqual(inbox.auto_analyze_standby(), [url0])
                self.assertNotIn("满 ", launched[-1][1])

    def test_auto_analyze_guardrails_skip_legacy_memo_reassigned_closed_handled_and_caps_burst(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t0 = 1_798_700_000.0
            base_url = "https://git.example/frontend/look-monorepo/-/issues"
            st: dict[str, Any] = {
                "watched_issues": {
                    # 1. 升级前遗留 standby（无 standby_since_ts）→ 绝不追溯拉起
                    f"{base_url}/301": {"url": f"{base_url}/301", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 301, "title": "旧单", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:1", "status": "standby"},
                    # 2. 纯 @提及 / 重开单 → 不自动拉起
                    f"{base_url}/302": {"url": f"{base_url}/302", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 302, "title": "纯提及", "kind": "mentioned_user", "actor": "colleague",
                                        "event_key": "user-todo:2", "status": "standby", "standby_since_ts": t0 - 600},
                    # 3. 3 分钟内已被改指派给他人 → 跳过
                    f"{base_url}/303": {"url": f"{base_url}/303", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 303, "title": "已转派", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:3", "status": "standby", "standby_since_ts": t0 - 600, "assigned_ts": t0 - 600},
                    # 4. 3 分钟内已打「备忘」标签 → 跳过
                    f"{base_url}/304": {"url": f"{base_url}/304", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 304, "title": "改备忘", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:4", "status": "standby", "standby_since_ts": t0 - 600, "assigned_ts": t0 - 600},
                    # 5. 3 分钟内已被关闭 → 归档移除，不拉起
                    f"{base_url}/305": {"url": f"{base_url}/305", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 305, "title": "已关单", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:5", "status": "standby", "standby_since_ts": t0 - 600, "assigned_ts": t0 - 600},
                    # 6. 指派后本人直接评论（即便落在 assigned_ts 与 standby_since_ts 之间）→ 跳过
                    f"{base_url}/306": {"url": f"{base_url}/306", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 306, "title": "本人已复", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:6", "status": "standby", "standby_since_ts": t0 - 500, "assigned_ts": t0 - 600},
                    # 7–9. 三张同时到点的合格单 → 单轮限流 2 张（按最早优先），第 3 张下轮补拉
                    f"{base_url}/307": {"url": f"{base_url}/307", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 307, "title": "合格1", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:7", "status": "standby", "standby_since_ts": t0 - 300, "assigned_ts": t0 - 300},
                    f"{base_url}/308": {"url": f"{base_url}/308", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 308, "title": "合格2", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:8", "status": "standby", "standby_since_ts": t0 - 250, "assigned_ts": t0 - 250},
                    f"{base_url}/309": {"url": f"{base_url}/309", "project": "frontend/look-monorepo", "project_id": 155,
                                        "iid": 309, "title": "合格3", "kind": "assigned_user", "actor": "nmagent",
                                        "event_key": "user-todo:9", "status": "standby", "standby_since_ts": t0 - 200, "assigned_ts": t0 - 200},
                }
            }
            inbox, st, _, _, issues, notes_by_iid, _, launched, now_box = self._make_env(root, state=st)
            now_box[0] = t0
            mk = lambda iid, **kw: {
                "iid": iid, "project_id": 155, "title": f"单{iid}", "description": "", "state": "opened",
                "labels": ["需求"], "assignees": [{"username": "pengjh"}], "author": {"username": "nmagent"},
                "web_url": f"{base_url}/{iid}", "updated_at": INBOX.iso_utc(t0), **kw,
            }
            issues[303] = mk(303, assignees=[{"username": "colleague"}])
            issues[304] = mk(304, labels=["备忘"])
            issues[305] = mk(305, state="closed", closed_at=INBOX.iso_utc(t0 - 10))
            issues[306] = mk(306)
            notes_by_iid[306] = [
                {"id": 601, "system": False, "author": {"username": "pengjh"}, "body": "下周看", "created_at": INBOX.iso_utc(t0 - 550)},
            ]
            for iid in (307, 308, 309):
                issues[iid] = mk(iid)
                notes_by_iid[iid] = []

            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                first = inbox.auto_analyze_standby()
                self.assertEqual(first, [f"{base_url}/307", f"{base_url}/308"])
                self.assertNotIn(f"{base_url}/301", st["origins"])
                self.assertNotIn(f"{base_url}/302", st["origins"])
                self.assertTrue(st["watched_issues"][f"{base_url}/303"]["auto_analyze_done"])
                self.assertTrue(st["watched_issues"][f"{base_url}/304"]["auto_analyze_done"])
                self.assertNotIn(f"{base_url}/305", st["watched_issues"])
                self.assertTrue(st["watched_issues"][f"{base_url}/306"]["auto_analyze_done"])
                # 下一轮补拉第 3 张
                second = inbox.auto_analyze_standby()
                self.assertEqual(second, [f"{base_url}/309"])

    def test_auto_analyze_launch_failure_rolls_back_and_stops_after_max_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t0 = 1_798_700_000.0
            url = "https://git.example/frontend/look-monorepo/-/issues/310"
            st: dict[str, Any] = {
                "watched_issues": {
                    url: {"url": url, "project": "frontend/look-monorepo", "project_id": 155,
                          "iid": 310, "title": "启动失败单", "kind": "assigned_user", "actor": "nmagent",
                          "event_key": "user-todo:10", "status": "standby",
                          "standby_since_ts": t0 - 300, "assigned_ts": t0 - 300},
                }
            }
            inbox, st, _, _, issues, notes_by_iid, _, _, now_box = self._make_env(root, state=st)
            now_box[0] = t0
            issues[310] = {
                "iid": 310, "project_id": 155, "title": "启动失败单", "description": "", "state": "opened",
                "labels": ["需求"], "assignees": [{"username": "pengjh"}], "author": {"username": "nmagent"},
                "web_url": url, "updated_at": INBOX.iso_utc(t0),
            }
            notes_by_iid[310] = []
            calls = [0]

            def fail_launch(*a, **kw):
                calls[0] += 1
                raise INBOX.InboxError("hc down")

            inbox.launch = fail_launch  # type: ignore[method-assign]
            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertNotIn(url, st["origins"])
                self.assertFalse(st["watched_issues"][url].get("auto_analyze_done"))
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertNotIn(url, st["origins"])
                self.assertTrue(st["watched_issues"][url].get("auto_analyze_done"))
                # 熔断后不再无限重试
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertEqual(calls[0], INBOX.AUTO_ANALYZE_MAX_ATTEMPTS)

    def test_auto_analyze_skips_open_prerequisite_and_parent_close_wakes_it(self) -> None:
        """回归 agent-worker#7/#8：正文声明前置依赖 #6 且 #6 未关闭时不自动拉起只读调度者；#6 关闭后触发 parent_ready 唤醒。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t0 = 1_798_700_000.0
            u6 = "https://git.example/frontend/look-monorepo/-/issues/6"
            u7 = "https://git.example/frontend/look-monorepo/-/issues/7"
            u8 = "https://git.example/frontend/look-monorepo/-/issues/8"
            st: dict[str, Any] = {
                "origins": {
                    u6: {"project": "frontend/look-monorepo", "project_id": 155, "iid": 6,
                         "repo": str(root / "look-monorepo"), "initiator": "pengjh",
                         "last_note_id": 1, "mode": INBOX.DELIVER},
                },
                "watched_issues": {
                    u7: {"url": u7, "project": "frontend/look-monorepo", "project_id": 155,
                         "iid": 7, "title": "[P1-A] 外部 MCP", "kind": "assigned_user", "actor": "pjhagent",
                         "event_key": "user-assigned:7", "status": "standby",
                         "standby_since_ts": t0 - 300, "assigned_ts": t0 - 300},
                    u8: {"url": u8, "project": "frontend/look-monorepo", "project_id": 155,
                         "iid": 8, "title": "[P1-B] 内置插件", "kind": "assigned_user", "actor": "pjhagent",
                         "event_key": "user-assigned:8", "status": "standby",
                         "standby_since_ts": t0 - 300, "assigned_ts": t0 - 300},
                },
            }
            inbox, st, repo, _, issues, notes_by_iid, _, launched, now_box = self._make_env(root, state=st)
            now_box[0] = t0
            issues[6] = {
                "iid": 6, "project_id": 155, "title": "[P0] 底座", "description": "", "state": "opened",
                "labels": ["状态:开发中", "需求"], "assignees": [{"username": "pengjh"}],
                "author": {"username": "pjhagent"}, "web_url": u6, "updated_at": INBOX.iso_utc(t0),
            }
            issues[7] = {
                "iid": 7, "project_id": 155, "title": "[P1-A] 外部 MCP",
                "description": (
                    "# 背景与前置依赖\n\n"
                    "- **前置依赖**：必须先完成并合入 P0 安全与工具底座 `#6`"
                    f"（https://git.example/frontend/look-monorepo/-/work_items/6）。\n"
                    "- **并列关系**：可与 `#8` 并行开发。\n"
                ),
                "state": "opened", "labels": ["herdr-auto", "状态:待开始", "需求"],
                "assignees": [{"username": "pengjh"}], "author": {"username": "pjhagent"},
                "web_url": u7, "updated_at": INBOX.iso_utc(t0),
            }
            issues[8] = {
                "iid": 8, "project_id": 155, "title": "[P1-B] 内置插件",
                "description": "- **前置依赖**：必须先完成 `#6`。\n",
                "state": "opened", "labels": ["herdr-auto", "状态:待开始", "需求"],
                "assignees": [{"username": "pengjh"}], "author": {"username": "pjhagent"},
                "web_url": u8, "updated_at": INBOX.iso_utc(t0),
            }
            notes_by_iid[7], notes_by_iid[8] = [], []

            # 1. 验证 extract_prerequisite_urls 精准提取 #6，不把「并列关系 #8」当成前置
            self.assertEqual(
                INBOX.GP.extract_prerequisite_urls(issues[7], host="git.example", project="frontend/look-monorepo"),
                [u6],
            )
            self.assertEqual(
                INBOX.GP.extract_prerequisite_urls(issues[8], host="git.example", project="frontend/look-monorepo"),
                [u6],
            )
            self.assertEqual(
                INBOX.GP.extract_prerequisite_urls(
                    {"description": "- **前置依赖**：无\n- 参考 #99", "web_url": u8},
                    host="git.example", project="frontend/look-monorepo",
                ),
                [],
            )

            with patch.object(INBOX, "STATE_PATH", root / "state.json"):
                # 2. #6 仍在开发中：#7 与 #8 不自动拉起只读调度者，且记录 linked_parents=[u6]
                self.assertEqual(inbox.auto_analyze_standby(), [])
                self.assertEqual(launched, [])
                self.assertEqual(st["watched_issues"][u7]["linked_parents"], [u6])
                self.assertEqual(st["watched_issues"][u8]["linked_parents"], [u6])
                self.assertTrue(st["watched_issues"][u7]["auto_analyze_done"])

                # 3. #6 交付关闭后，_notify_linked_standby_on_parent_close 唤醒 #7 与 #8 为 parent_ready
                p6 = st["origins"].pop(u6)
                issues[6]["state"] = "closed"
                cnt = inbox._notify_linked_standby_on_parent_close(u6, p6)
                self.assertEqual(cnt, 2)
                self.assertEqual(st["watched_issues"][u7]["kind"], "parent_ready")
                self.assertEqual(st["watched_issues"][u8]["kind"], "parent_ready")
