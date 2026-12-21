"""聚焦验证交付收尾脚本：只关本调度者的成员、只删满足条件的 worktree、有残留时不改 INDEX。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("wrapup", Path(__file__).resolve().parents[1] / "scripts/wrapup.py")
assert SPEC is not None and SPEC.loader is not None
WR = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = WR
SPEC.loader.exec_module(WR)

TASK = "proj-47"
SCHED = "delivery-scheduler-w1-ps"
ISSUE = "https://git.example.com/group/proj/-/work_items/47"
INDEX = f"""# 任务索引

| 任务标识 | 输入原文 | 调度者 | 状态 |
|---|---|---|---|
| `proj-40` | 旧任务 | `{SCHED}` / `w1:pS` | done（旧） |
| `{TASK}` | 修 bug | `{SCHED}` / `w1:pS` | in-progress（开发中） |
| `proj-48` | 别人的 | `delivery-scheduler-w1-px` / `w1:pX` | in-progress |
"""


def done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


class FakeGit:
    """按 worktree 记 HEAD/分支/是否干净/是否已进 release，模拟脚本用到的几条 git 命令。"""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.trees: dict[str, dict] = {repo: {"head": "m" * 40, "branch": "main"}}
        self.fetch_ok = True
        self.removed: list[str] = []

    def add(self, path: str, **info: object) -> str:
        self.trees[path] = {"head": "a" * 40, "branch": None, "dirty": False, "upstream": None, "ahead": 0,
                            "in": set(), "cherry_in": set()} | info
        Path(path).mkdir(parents=True, exist_ok=True)  # 脚本按目录发现 worktree
        return path

    def __call__(self, path: str, *args: str) -> subprocess.CompletedProcess[str]:
        tree = self.trees.get(path, {})
        if args[:2] == ("worktree", "list"):
            out = ""
            for p, t in self.trees.items():
                if t.get("bare"):
                    out += f"worktree {p}\nbare\n\n"
                    continue
                out += f"worktree {p}\nHEAD {t['head']}\n" + (f"branch refs/heads/{t['branch']}\n" if t["branch"]
                                                              else "detached\n") + "\n"
            return done(0, out)
        if args[0] == "fetch":
            return done(0 if self.fetch_ok else 1, err="network")
        if args[:2] == ("branch", "-r"):
            return done(0, "origin/merge/47\n" if tree.get("remote_has") else "")
        if args[0] == "rev-parse":
            return done(0, tree["upstream"] + "\n") if tree.get("upstream") else done(128, err="no upstream")
        if args[0] == "rev-list":
            return done(0, f"{tree['ahead']}\n")
        if args[:2] == ("diff", "--quiet"):
            return done(1 if tree.get("dirty") else 0)
        if args[:2] == ("diff", "--cached"):
            staged = tree.get("staged")
            return done(0, f":100644 100644 {'0' * 40} {staged} M\tfile.ts\n" if staged else "")
        if args[0] == "ls-files":
            return done(0, "notes.md\n" if tree.get("untracked") else "")
        if args[0] == "log":
            return done(0, f":100644 100644 {'0' * 40} {tree['history']} M\tfile.ts\n" if tree.get("history") else "")
        if args[0] == "merge-base":
            return done(0 if args[3] in tree["in"] else 1)
        if args[0] == "cherry":
            return done(0, ("- " if args[1] in tree["cherry_in"] else "+ ") + "abc123\n")
        if args[:2] == ("worktree", "remove"):
            self.trees.pop(args[3])
            shutil.rmtree(args[3])
            self.removed.append(args[3])
            return done()
        if args[:2] == ("worktree", "prune"):
            return done()
        raise AssertionError(f"unexpected git {path} {args}")


def agent(name: str | None, pane: str, tab: str = "w1:t1", cwd: str = "/repo") -> dict:
    return {"name": name, "pane_id": pane, "tab_id": tab, "workspace_id": pane.split(":")[0], "cwd": cwd,
            "foreground_cwd": cwd, "agent_status": "idle"}


class FakeHerdr:
    def __init__(self, agents: list[dict], extra_panes: list[dict] | None = None, stuck: set[str] | None = None,
                 tabs: list[dict] | None = None) -> None:
        self.agents = agents
        self.panes = [dict(a) for a in agents] + (extra_panes or [])
        self.stuck = stuck or set()
        self.tabs = tabs or []
        self.closed: list[str] = []

    def list_agents(self) -> list[dict]:
        alive = {p["pane_id"] for p in self.panes}
        return [dict(a) for a in self.agents if a["pane_id"] in alive]

    def list_terminals(self, **_kw: object) -> list[dict]:
        return [dict(p) for p in self.panes]

    def app_tab_labels(self) -> dict[str, str]:
        return {str(t["tab_id"]): str(t.get("label") or "") for t in self.tabs}

    def close_terminal(self, target: str) -> None:
        self.closed.append(target)
        if target not in self.stuck:
            self.panes = [p for p in self.panes if p["pane_id"] != target]

    def patch_wr(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(WR, "list_agents", self.list_agents))
        stack.enter_context(patch.object(WR, "list_terminals", self.list_terminals))
        stack.enter_context(patch.object(WR, "app_tab_labels", self.app_tab_labels))
        stack.enter_context(patch.object(WR, "close_terminal", self.close_terminal))
        return stack


class FakeGlab:
    def __init__(self) -> None:
        self.notes: dict[int, str] = {}
        self.issue_notes: list[dict] = []
        self.authored = {50: {"author": {"username": "pengjh"}}, 51: {"author": {"username": "pjhagent"}},
                         52: {"author": {"username": "pengjh"}, "system": True}}
        self.issue_state = "opened"
        self.issue_labels: list[str] = []
        self.removed_labels: list[str] = []
        self.close_sticks = True
        self.issue_links: list[dict] | object = []
        self.children: dict[str, dict] = {}
        self.child_removed_labels: dict[str, list[str]] = {}
        self.child_close_sticks: dict[str, bool] = {}
        self.links_queries: list[str] = []

    def __call__(self, host: str, method: str, path: str, *fields: str) -> dict | list:
        if path == "user":
            return {"username": "pjhagent"}
        if path.endswith("/links"):
            self.links_queries.append(path)
            return list(self.issue_links) if isinstance(self.issue_links, list) else self.issue_links  # type: ignore[return-value]
        m_iss = WR.re.fullmatch(r"projects/[^/]+/issues/(\d+)", path)
        if m_iss:
            iid = m_iss.group(1)
            if iid == "47":
                if method == "PUT":
                    if fields and fields[0].startswith("remove_labels="):
                        removed = fields[0].split("=", 1)[1].split(",")
                        self.removed_labels.extend(removed)
                        self.issue_labels = [lb for lb in self.issue_labels if lb not in removed]
                        return {}
                    assert fields == ("state_event=close",), fields
                    self.issue_state = "closed" if self.close_sticks else self.issue_state
                    return {}
                return {"iid": 47, "project_id": 155, "state": self.issue_state, "labels": list(self.issue_labels)}
            ch = self.children[iid]
            if method == "PUT":
                if fields and fields[0].startswith("remove_labels="):
                    removed = fields[0].split("=", 1)[1].split(",")
                    self.child_removed_labels.setdefault(iid, []).extend(removed)
                    ch["labels"] = [lb for lb in ch.get("labels", []) if lb not in removed]
                    return {}
                assert fields == ("state_event=close",), fields
                if self.child_close_sticks.get(iid, True):
                    ch["state"] = "closed"
                return {}
            return {"iid": int(iid), "project_id": ch.get("project_id", 155),
                    "state": ch["state"], "labels": list(ch.get("labels", [])), "title": ch.get("title", "")}
        if "/notes?" in path:
            return list(self.issue_notes)
        if method == "POST":
            note_id = 900 + len(self.notes)
            self.notes[note_id] = fields[0].split("=", 1)[1]
            return {"id": note_id}
        note_id = int(path.rsplit("/", 1)[1])
        if note_id in self.authored:
            return self.authored[note_id]
        return {"id": note_id, "body": self.notes[note_id]}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.repo = str(base / "proj")
        (base / "proj/.hwf/tmp").mkdir(parents=True)
        (base / "proj/.hwf/tmp/INDEX.md").write_text(INDEX, encoding="utf-8")
        self.state = base / "state"
        self.state.mkdir()
        self.wt = str(base / "worktrees/proj")
        for key, value in {"HWF_WORKTREE_ROOT": str(base / "worktrees"), "HWF_STATE_DIR": str(self.state),
                           "HC_TERMINAL_ID": "w1:pS"}.items():
            patcher = patch.dict(os.environ, {key: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.git = FakeGit(self.repo)
        self.glab = FakeGlab()
        self.services = done(0, "stop: pid=101 ports=[3167]\nport 3167 free\n")
        self.scripts: list[tuple[str, ...]] = []
        for target, value in (("git", self.git), ("glab_api", self.glab), ("run_script", self.fake_script),
                              ("CLOSE_WAIT_S", 0)):
            patcher = patch.object(WR, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_script(self, filename: str, *args: str) -> subprocess.CompletedProcess[str]:
        self.scripts.append((filename, *args))
        if filename == "stop-test-services.py":
            return self.services
        return done(0, json.dumps({"released": ["13800000000"]}))

    def registry(self, entries: dict[str, str]) -> None:
        data = {pane: {"scheduler": owner, "profile": "dev", "tab_id": "w1:t1", "at": "x"}
                for pane, owner in entries.items()}
        (self.state / "members.json").write_text(json.dumps(data), encoding="utf-8")

    def run_wrapup(self, herdr: FakeHerdr, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with herdr.patch_wr(), redirect_stdout(out):
            code = WR.main(["--repo", self.repo, "--task", TASK, "--issue", ISSUE, "--release", "release-40",
                            "--status", "done（已上线）", "--port", "3167", *extra])
        return code, out.getvalue()

    def index_status(self) -> str:
        line = next(l for l in Path(self.repo, ".hwf/tmp/INDEX.md").read_text().splitlines() if f"`{TASK}`" in l)
        return line.split("|")[4].strip()

    def team(self, user_cwd: str = "/repo") -> list[dict]:
        dev = f"{self.wt}/{TASK}-dev"
        return [agent(SCHED, "w1:pS"), agent("i47-dev", "w1:pA", cwd=dev), agent("i47-test", "w1:pB", cwd=dev),
                agent("i40-arch", "w1:pC"), agent("i47-precheck", "w1:pD"), agent("i48-dev", "w1:pE"),
                agent(None, "w1:pU", cwd=user_cwd)]


class WrapupTest(Case):
    def test_closes_own_members_removes_shipped_worktrees_and_marks_index(self) -> None:
        self.registry({"w1:pA": SCHED, "w1:pB": SCHED, "w1:pC": SCHED, "w1:pE": "delivery-scheduler-w1-px"})
        dev = self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", upstream="origin/fix/47", **{"in": {"origin/release-40"}})
        nested = self.git.add(f"{dev}/.hwf/tmp/base", **{"in": {"origin/main"}})
        picked = self.git.add(f"{self.wt}/{TASK}-release", branch="merge/47", remote_has=True,
                              cherry_in={"origin/release-40"})
        dirty = self.git.add(f"{self.wt}/{TASK}-wip", branch="wip", dirty=True, **{"in": {"origin/main"}})
        unshipped = self.git.add(f"{self.wt}/{TASK}-exp", branch="exp", upstream="origin/exp", ahead=2)
        other = self.git.add(f"{self.wt}/{TASK}0-dev", **{"in": {"origin/main"}})  # proj-470 不是本任务
        herdr = FakeHerdr(self.team())
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        # 登记在本调度者名下的（含旧任务残留 i40-arch）+ 本调度者 tab 里未登记的 i47-*；不碰调度者、别人的、用户 pane
        self.assertEqual(sorted(herdr.closed), ["w1:pA", "w1:pB", "w1:pC", "w1:pD"])
        self.assertEqual(self.git.removed, [nested, dev, picked])  # 里层先删
        self.assertIn(other, self.git.trees)
        receipt = next(iter(self.glab.notes.values()))
        self.assertIn("**收尾回执**", receipt)
        self.assertIn(f"{dirty}（有未提交改动）", receipt)
        self.assertIn(unshipped, receipt)
        self.assertIn("exp：有 2 个提交未推送", receipt)
        self.assertIn("merge/47：未设上游，HEAD 已在 origin/merge/47", receipt)
        self.assertIn("wip：未推送（远端分支里都没有当前 HEAD）", receipt)
        self.assertIn("i47-dev / w1:pA", receipt)
        self.assertIn("已关闭 pid 101（端口 3167）", receipt)
        self.assertIn("测试账号：已释放 1 个", receipt)
        self.assertNotIn("13800000000", receipt)
        self.assertEqual(self.index_status(), "done（已上线）")
        self.assertIn("收尾回执", Path(self.repo, f".hwf/tmp/{TASK}/STATE.md").read_text())
        self.assertEqual(set(json.loads((self.state / "members.json").read_text())), {"w1:pE"})
        self.assertIn(("test-account.py", "release", "--task", TASK), self.scripts)
        stops = [s for s in self.scripts if s[0] == "stop-test-services.py"]
        self.assertEqual(len(stops), 2)  # 成员关闭前后各一次

    def test_removes_develop_only_and_index_only_worktrees_keeps_unsaved(self) -> None:
        develop = self.git.add(f"{self.wt}/{TASK}-develop", branch="fix/47-develop", remote_has=True)
        stale_index = self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", upstream="origin/fix/47",
                                   **{"in": {"origin/release-40"}}, staged="b" * 40, history="b" * 40)
        unknown_index = self.git.add(f"{self.wt}/{TASK}-tmp", branch="fix/47-tmp", upstream="origin/fix/47-tmp",
                                     **{"in": {"origin/release-40"}}, staged="c" * 40)
        untracked = self.git.add(f"{self.wt}/{TASK}-notes", branch="fix/47-notes", upstream="origin/fix/47-notes",
                                 **{"in": {"origin/release-40"}}, untracked=True)
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.git.removed), sorted([develop, stale_index]))
        receipt = next(iter(self.glab.notes.values()))
        self.assertIn(f"{unknown_index}（暂存区有未提交的内容）", receipt)
        self.assertIn(f"{untracked}（有未跟踪文件）", receipt)

    def test_worktree_still_used_by_other_pane_is_kept(self) -> None:
        dev = self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", upstream="origin/fix/47", **{"in": {"origin/main"}})
        herdr = FakeHerdr(self.team(user_cwd=f"{self.wt}/{TASK}-dev/src"))
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertNotIn(dev, self.git.removed)
        self.assertIn("还有 pane 在用：w1:pU", next(iter(self.glab.notes.values())))

    def test_bare_repo_dir_is_reported_not_touched(self) -> None:
        bare = self.git.add(f"{self.wt}/{TASK}-origin.git", bare=True)
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.git.removed, [])
        self.assertIn(f"{bare}（是裸仓库，不是 worktree，脚本不处理）", next(iter(self.glab.notes.values())))
        self.assertNotIn(bare, [a for s in self.scripts if s[0] == "stop-test-services.py" for a in s])

    def test_service_residue_keeps_worktrees_and_index(self) -> None:
        self.services = done(1, "RESIDUE: port 3167 busy (pid=55)\n")
        dev = self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", **{"in": {"origin/main"}})
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 1)
        self.assertEqual(self.git.removed, [])
        self.assertIn(f"{dev}（测试服务没关干净，先不删）", out)
        self.assertIn("收尾未完成", next(iter(self.glab.notes.values())))
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_pane_still_alive_after_close_fails(self) -> None:
        self.registry({"w1:pA": SCHED})
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i47-dev", "w1:pA")], stuck={"w1:pA"})
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 1)
        self.assertIn("关闭后回读仍在", out)
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_sibling_open_task_limits_to_this_issue(self) -> None:
        index = Path(self.repo, ".hwf/tmp/INDEX.md")
        index.write_text(index.read_text().replace("done（旧）", "in-progress（兄弟任务）"), encoding="utf-8")
        self.registry({"w1:pA": SCHED, "w1:pC": SCHED})
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i47-dev", "w1:pA"), agent("i40-arch", "w1:pC")])
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(herdr.closed, ["w1:pA"])

    def test_registered_unnamed_agent_and_exited_shell_are_closed(self) -> None:
        self.registry({"w1:pA": SCHED, "w1:pB": SCHED})
        unnamed = agent(None, "w1:pA") | {"label": "dev-gpt-#47 构建", "agent": "codex"}
        shell = agent(None, "w1:pB") | {"label": "dev-gpt-#47 测试", "agent_status": "unknown"}
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), unnamed], [shell])
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(herdr.closed), ["w1:pA", "w1:pB"])
        self.assertEqual(WR._MS.read_registry(), {})

    def test_exited_shell_in_issue_member_tab_without_label_number_or_registry_is_closed(self) -> None:
        reg_data = {
            "w1:pREG": {"scheduler": SCHED, "profile": "code-review", "tab_id": "w1:t2", "at": "x"},
        }
        (self.state / "members.json").write_text(json.dumps(reg_data), encoding="utf-8")
        reg_shell = {
            "pane_id": "w1:pREG",
            "tab_id": "w1:t2",
            "workspace_id": "w1",
            "cwd": "/repo",
            "foreground_cwd": "/repo",
            "agent_status": "unknown",
            "label": "code-review-gpt-6.2-astra-核验最小范围",
        }
        orphan_shell = {
            "pane_id": "w1:pORPHAN",
            "tab_id": "w1:t3",
            "workspace_id": "w1",
            "cwd": "/repo",
            "foreground_cwd": "/repo",
            "agent_status": "unknown",
            "label": "test-gpt-6.2-sol-#47 冒烟恢复",
        }
        other_orphan = {
            "pane_id": "w1:pOTHER",
            "tab_id": "w1:t4",
            "workspace_id": "w1",
            "cwd": "/repo",
            "foreground_cwd": "/repo",
            "agent_status": "unknown",
            "label": "test-gpt-6.2-sol-#48 冒烟恢复",
        }
        tabs = [
            {"tab_id": "w1:t1", "workspace_id": "w1", "label": "#47 调度 修 bug"},
            {"tab_id": "w1:t2", "workspace_id": "w1", "label": "#47 成员"},
            {"tab_id": "w1:t3", "workspace_id": "w1", "label": "#47 成员"},
            {"tab_id": "w1:t4", "workspace_id": "w1", "label": "#48 成员"},
        ]
        herdr = FakeHerdr([agent(SCHED, "w1:pS")], [reg_shell, orphan_shell, other_orphan], tabs=tabs)
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(herdr.closed), ["w1:pORPHAN", "w1:pREG"])
        self.assertEqual(WR._MS.read_registry(), {})

    def test_registered_pane_with_unverifiable_identity_blocks_completion(self) -> None:
        for replacement in (agent(None, "w1:pA"), agent("another-agent", "w1:pA")):
            with self.subTest(replacement=replacement):
                self.registry({"w1:pA": SCHED})
                herdr = FakeHerdr([agent(SCHED, "w1:pS"), replacement])
                code, out = self.run_wrapup(herdr)
                self.assertEqual(code, 1, out)
                self.assertEqual(herdr.closed, [])
                self.assertIn("w1:pA", out)
                self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_registered_unnamed_working_agent_is_not_closed(self) -> None:
        self.registry({"w1:pA": SCHED})
        member = agent(None, "w1:pA") | {"label": "dev-gpt-#47 构建", "agent": "codex", "agent_status": "working"}
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), member])
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 1, out)
        self.assertEqual(herdr.closed, [])
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_unnamed_sibling_is_kept_without_blocking_this_issue(self) -> None:
        index = Path(self.repo, ".hwf/tmp/INDEX.md")
        index.write_text(index.read_text().replace("done（旧）", "in-progress（兄弟任务）"), encoding="utf-8")
        self.registry({"w1:pA": SCHED})
        member = agent(None, "w1:pA") | {"label": "dev-gpt-#40 构建", "agent": "codex"}
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), member])
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(herdr.closed, [])

    def test_cross_space_subagent_is_closed_and_scheduler_self_is_kept(self) -> None:
        self.registry({"w2:pA": SCHED})
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i47-dev", "w2:pA")])
        code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(herdr.closed, ["w2:pA"])
        self.assertIn("w1:pS", [p["pane_id"] for p in herdr.panes])
        self.assertIn("已关闭 i47-dev / w2:pA", next(iter(self.glab.notes.values())))

    def test_refuses_other_schedulers_task_before_touching_anything(self) -> None:
        self.registry({"w1:pA": SCHED})
        herdr = FakeHerdr([agent("delivery-scheduler-w1-px", "w1:pS"), agent("i47-dev", "w1:pA")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            code, _ = self.run_wrapup(herdr, "--scheduler", "delivery-scheduler-w1-px")
        self.assertEqual(code, 1)
        self.assertIn("只能收尾自己的任务", err.getvalue())
        self.assertEqual(herdr.closed, [])
        self.assertEqual(self.scripts, [])

    def test_explicit_scheduler_terminal_id_resolves_and_invalid_name_rejected(self) -> None:
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i47-dev", "w1:pA")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            code, _ = self.run_wrapup(herdr, "--scheduler", "w1:pS", "--dry-run")
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("规范化调度者", err.getvalue())

        for bad in ("t999", "w1:pA"):
            err = io.StringIO()
            with patch("sys.stderr", err):
                code, _ = self.run_wrapup(herdr, "--scheduler", bad, "--dry-run")
            self.assertEqual(code, 1, f"should reject --scheduler {bad!r}")
            self.assertIn("delivery-scheduler-", err.getvalue())

    def test_status_must_be_terminal(self) -> None:
        with patch("sys.stderr", io.StringIO()):
            out = io.StringIO()
            with FakeHerdr([agent(SCHED, "w1:pS")]).patch_wr(), redirect_stdout(out):
                code = WR.main(["--repo", self.repo, "--task", TASK, "--issue", ISSUE, "--release", "r",
                                "--status", "blocked"])
        self.assertEqual(code, 1)
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_dry_run_changes_nothing(self) -> None:
        self.registry({"w1:pA": SCHED})
        self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", **{"in": {"origin/main"}})
        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i47-dev", "w1:pA", cwd=f"{self.wt}/{TASK}-dev")])
        code, out = self.run_wrapup(herdr, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(herdr.closed, [])
        self.assertEqual(self.git.removed, [])
        self.assertEqual(self.glab.notes, {})
        self.assertIn("将关闭 i47-dev / w1:pA", out)
        self.assertIn(f"将删除 {self.wt}/{TASK}-dev", out)
        self.assertNotIn(("test-account.py", "release", "--task", TASK), self.scripts)
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_without_close_request_issue_stays_open(self) -> None:
        code, out = self.run_wrapup(FakeHerdr(self.team()))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.glab.issue_state, "opened")

    def test_close_request_from_user_closes_issue_after_receipt(self) -> None:
        code, out = self.run_wrapup(FakeHerdr(self.team()), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.glab.issue_state, "closed")
        self.assertIn(f"按 @pengjh 的要求关闭（{ISSUE}#note_50）", next(iter(self.glab.notes.values())))
        self.assertTrue(self.index_status().startswith("done"))

    def test_close_request_must_be_users_note_on_this_issue(self) -> None:
        for link in (f"{ISSUE}#note_51", f"{ISSUE}#note_52", ISSUE,
                     "https://git.example.com/group/proj/-/work_items/48#note_50"):
            herdr = FakeHerdr(self.team())
            with patch("sys.stderr", io.StringIO()):
                code, _ = self.run_wrapup(herdr, "--close-request", link)
            self.assertEqual(code, 1, link)
            self.assertEqual((herdr.closed, self.glab.notes, self.glab.issue_state), ([], {}, "opened"), link)
        self.assertTrue(self.index_status().startswith("in-progress"))

    def test_residue_keeps_issue_open_even_with_close_request(self) -> None:
        self.services = done(1, "RESIDUE: port 3167 busy (pid=55)\n")
        self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", **{"in": {"origin/main"}})
        code, _ = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 1)
        self.assertEqual(self.glab.issue_state, "opened")
        self.assertIn("收尾未完成，先不关闭", next(iter(self.glab.notes.values())))

    def test_close_readback_failure_keeps_index(self) -> None:
        self.glab.close_sticks = False
        code, out = self.run_wrapup(FakeHerdr(self.team()), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 1, out)
        self.assertIn("关闭 issue", out)
        self.assertTrue(self.index_status().startswith("in-progress"))

    def test_receipt_readback_mismatch_keeps_index(self) -> None:
        def bad_glab(host: str, method: str, path: str, *fields: str) -> dict:
            return {"id": 1} if method == "POST" else {"id": 1, "body": "被改过"}
        with patch.object(WR, "glab_api", bad_glab), patch("sys.stderr", io.StringIO()):
            code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 1)
        self.assertIn("回读内容不一致", out)
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_matches_exact_task_dir_and_scoped_issue_dir_and_cleans_dead_registry(self) -> None:
        self.registry({"w1:pGONE": SCHED, "w1:pE": "delivery-scheduler-w1-px"})
        exact = self.git.add(f"{self.wt}/{TASK}", branch="fix/47", **{"in": {"origin/main"}})
        issue_wt = self.git.add(f"{self.wt}/issue-47-be", branch="fix/47-be", **{"in": {"origin/main"}})
        not_this_issue = self.git.add(f"{self.wt}/issue-470-be", branch="fix/470", **{"in": {"origin/main"}})
        # 另一个独立仓库下的同名 issue-47-* 不得被误删。
        other_repo = str(Path(self.repo).parent / "unrelated-repo")
        other_git = FakeGit(other_repo)
        foreign_wt = other_git.add(f"{Path(self.wt).parent}/unrelated-repo/issue-47-other", **{"in": {"origin/main"}})

        def mux_git(path: str, *args: str) -> subprocess.CompletedProcess[str]:
            if path.startswith(other_repo) or "unrelated-repo" in path:
                return other_git(path, *args)
            return self.git(path, *args)

        # 在 STATE.md 明确登记过的兄弟仓库 issue-47-be 则纳入本任务清理。
        sibling_repo = str(Path(self.repo).parent / "member-be")
        sibling_git = FakeGit(sibling_repo)
        sibling_wt = sibling_git.add(f"{Path(self.wt).parent}/member-be/issue-47-fix", **{"in": {"origin/main"}})
        state_md = Path(self.repo, f".hwf/tmp/{TASK}/STATE.md")
        state_md.parent.mkdir(parents=True, exist_ok=True)
        state_md.write_text(f"- 后端 worktree：`{sibling_wt}`\n", encoding="utf-8")

        def mux_git2(path: str, *args: str) -> subprocess.CompletedProcess[str]:
            if path.startswith(other_repo) or "unrelated-repo" in path:
                return other_git(path, *args)
            if path.startswith(sibling_repo) or "member-be" in path:
                return sibling_git(path, *args)
            return self.git(path, *args)

        herdr = FakeHerdr([agent(SCHED, "w1:pS"), agent("i48-dev", "w1:pE")])
        with patch.object(WR, "git", mux_git2):
            code, out = self.run_wrapup(herdr)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.git.removed), sorted([exact, issue_wt]))
        self.assertEqual(sibling_git.removed, [sibling_wt])
        self.assertIn(not_this_issue, self.git.trees)
        self.assertIn(foreign_wt, other_git.trees)
        self.assertEqual(set(json.loads((self.state / "members.json").read_text())), {"w1:pE"})

    def test_close_issue_clears_stale_stage_labels_and_silent_cancel_skips_note(self) -> None:
        self.glab.issue_labels = ["需求", "状态:待上线", "状态:等你处理"]
        code, out = self.run_wrapup(FakeHerdr(self.team()), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.glab.removed_labels, ["状态:待上线", "状态:等你处理"])

        # 对话模式未开工关单：--no-issue-note + cancelled 不发 GitLab 评论，也不要求 --release
        self.glab.notes.clear()
        buf = io.StringIO()
        with FakeHerdr([agent(SCHED, "w1:pS")]).patch_wr(), redirect_stdout(buf):
            code2 = WR.main([
                "--repo", self.repo, "--task", TASK, "--issue", ISSUE,
                "--status", "cancelled（对话模式未开工，用户已关闭 issue）", "--no-issue-note",
            ])
        self.assertEqual(code2, 0, buf.getvalue())
        self.assertEqual(self.glab.notes, {})
        self.assertTrue(self.index_status().startswith("cancelled"))

    def test_claims_sibling_issue_worktree_recorded_by_repo_and_branch(self) -> None:
        wt_root = Path(self.wt).parent
        base = wt_root.parent
        sibling_repo = str(base / "member-be")
        other_repo = str(base / "other-be")
        sibling_git = FakeGit(sibling_repo)
        other_git = FakeGit(other_repo)
        sibling_wt = sibling_git.add(f"{wt_root}/member-be/issue-47-api", branch="feat/issue-47-api",
                                     **{"in": {"origin/main"}})
        foreign_wt = other_git.add(f"{wt_root}/other-be/issue-47-api", branch="feat/issue-47-api",
                                   **{"in": {"origin/main"}})
        state_md = Path(self.repo, f".hwf/tmp/{TASK}/STATE.md")
        state_md.parent.mkdir(parents=True, exist_ok=True)
        # 仅登记兄弟仓库名与分支名（未贴完整绝对路径）时，也应认领该兄弟仓库 worktree，同时不误删无关仓库。
        state_md.write_text("- 跨仓改动：后端 `member-be` 分支 `feat/issue-47-api` 已合入 develop\n", encoding="utf-8")

        def mux_git(path: str, *args: str) -> subprocess.CompletedProcess[str]:
            if path.startswith(other_repo) or "other-be" in path:
                return other_git(path, *args)
            if path.startswith(sibling_repo) or "member-be" in path:
                return sibling_git(path, *args)
            return self.git(path, *args)

        with patch.object(WR, "git", mux_git):
            code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 0, out)
        self.assertEqual(sibling_git.removed, [sibling_wt])
        self.assertIn(foreign_wt, other_git.trees)

    def test_blocks_wrapup_on_unanswered_user_note_and_allows_answered_or_close_request(self) -> None:
        self.glab.issue_notes = [
            {"id": 82, "author": {"username": "pjhagent"}, "system": False, "body": "阶段推进\n<!-- hwf-kind:stage -->"},
            {"id": 81, "author": {"username": "pengjh"}, "system": False, "body": "顺便问下旧数据兼容吗？"},
            {"id": 80, "author": {"username": "pjhagent"}, "system": False, "body": "已完成\n<!-- hwf-kind:delivery-done -->"},
        ]
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 1)
        self.assertEqual(self.glab.notes, {})
        self.assertEqual(self.index_status(), "in-progress（开发中）")

        # 补发实质回复（answer）后放行；或者最新用户留言本身就是 --close-request 关单指令时放行。
        self.glab.issue_notes = [
            {"id": 50, "author": {"username": "pengjh"}, "system": False, "body": "没问题，关闭 issue 吧"},
            {"id": 83, "author": {"username": "pjhagent"}, "system": False, "body": "旧数据自动兼容。\n<!-- hwf-kind:answer -->"},
            *self.glab.issue_notes,
        ]
        code2, out2 = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code2, 0, out2)
        self.assertEqual(self.glab.issue_state, "closed")

    def test_unanswered_user_note_paginates_desc_across_over_100_system_notes(self) -> None:
        queries: list[str] = []
        # 第 1 页满 100 条系统动态，第 2 页才是最新用户留言（模拟超百条系统事件的长工单）。
        page1 = [
            {"id": 300 - i, "author": {"username": "pjhagent"}, "system": True, "body": "changed labels"}
            for i in range(100)
        ]
        page2 = [
            {"id": 190, "author": {"username": "pengjh"}, "system": False, "body": "这里还要确认一下"},
            {"id": 180, "author": {"username": "pjhagent"}, "system": False, "body": "此前回复\n<!-- hwf-kind:answer -->"},
        ]

        def fake_api(host: str, method: str, path: str, *fields: str):
            queries.append(path)
            if path == "user":
                return {"username": "pjhagent"}
            if "page=2" in path:
                return page2
            return page1

        issue = WR.parse_issue(ISSUE)
        with patch.object(WR, "glab_api", side_effect=fake_api):
            found = WR.unanswered_user_note(issue)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 190)
        self.assertTrue(any("sort=desc&per_page=100" in q for q in queries))
        self.assertTrue(any("page=2" in q for q in queries))

    def test_unanswered_user_note_ignores_inbox_status_reply_after_user_question(self) -> None:
        # 用户提问后又查了一次 /status，收件箱自动回复的状态摘要不能遮盖那条未答复的真实提问。
        self.glab.issue_notes = [
            {"id": 92, "author": {"username": "pjhagent"}, "system": False,
             "body": "@pengjh 目标 issue https://git.example.com/group/proj/-/issues/47：打开中；状态:方案中。\n会话状态：调度者空闲。"},
            {"id": 91, "author": {"username": "pengjh"}, "system": False, "body": "/status"},
            {"id": 90, "author": {"username": "pengjh"}, "system": False, "body": "这个改动会影响旧版桌面端吗？"},
            {"id": 85, "author": {"username": "pjhagent"}, "system": False, "body": "上次回复\n<!-- hwf-kind:answer -->"},
        ]
        found = WR.unanswered_user_note(WR.parse_issue(ISSUE))
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 90)

    def test_wrapup_syncs_state_top_block_claims_new_worktree_and_checks_explicit_port(self) -> None:
        state_md = Path(self.repo, f".hwf/tmp/{TASK}/STATE.md")
        state_md.parent.mkdir(parents=True, exist_ok=True)
        # 新命名 <repo>-<iid>-* 与 STATE 中显式列出的独立 worktree 均应被认领；470 不能被误伤
        new_wt = self.git.add(f"{self.wt}/frontend-proj-47-fix", branch="fix/issue-47-ui", **{"in": {"origin/develop"}})
        explicit_wt = self.git.add(f"{self.wt}/custom-hotfix-dir", branch="hotfix/misc", **{"in": {"origin/main"}})
        other_issue_wt = self.git.add(f"{self.wt}/frontend-proj-470-other", branch="feat/issue-470", **{"in": {"origin/main"}})
        state_md.write_text(
            "<!-- hwf:top -->\n"
            f"- 任务：`{TASK}`\n"
            f"- 发起 issue：{ISSUE}\n"
            "- 当前阶段：开发中\n"
            "- 下一动作：等待评审\n"
            "- 待用户事项：合并 MR\n"
            "<!-- /hwf:top -->\n"
            f"- 附加目录：`{explicit_wt}`\n",
            encoding="utf-8",
        )
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--port", "4173")
        self.assertEqual(code, 0, out)
        self.assertIn(new_wt, self.git.removed)
        self.assertIn(explicit_wt, self.git.removed)
        self.assertIn(other_issue_wt, self.git.trees)
        updated_state = state_md.read_text(encoding="utf-8")
        self.assertIn("- 当前阶段：已收尾：done（已上线）", updated_state)
        self.assertIn("- 下一动作：无", updated_state)
        self.assertIn("- 待用户事项：无", updated_state)
        self.assertIn(f"- 任务：`{TASK}`", updated_state)

    def test_update_state_top_closed_migrates_handwritten_state_without_top_block(self) -> None:
        # 2026-12-04 #574：调度者手写 STATE 没有 hwf:top 标记，收尾时顶栏更新被静默跳过，
        # 关单后文件还写着「待上线、等待用户验收」。
        state_md = Path(self.repo, f".hwf/tmp/{TASK}/STATE.md")
        state_md.parent.mkdir(parents=True, exist_ok=True)
        state_md.write_text(
            f"# 任务状态：{TASK}\n\n"
            f"- 任务标识：{TASK}\n"
            "- 通知模式：免打扰（默认）\n"
            "- 当前阶段：待上线 — 已完成真机验收，等用户验收\n"
            "- 下一动作：等待用户验收并决定是否合并\n"
            "- 待用户事项：请对照录屏验收并回复\n\n"
            "## 摸底与分流结论\n- 常规单\n",
            encoding="utf-8",
        )
        self.assertTrue(WR.update_state_top_closed(self.repo, TASK, "closed（用户已合并）"))
        text = state_md.read_text(encoding="utf-8")
        top = text.split("## 摸底与分流结论")[0]
        self.assertIn("<!-- hwf:top", top)
        self.assertIn("- 通知模式：免打扰（默认）", top)
        self.assertIn("- 当前阶段：已收尾：closed（用户已合并）", top)
        self.assertIn("- 下一动作：无", top)
        self.assertIn("- 待用户事项：无", top)
        self.assertIn("## 摸底与分流结论", text)
        # 第二次收尾走既有区块分支，不重复插入
        self.assertTrue(WR.update_state_top_closed(self.repo, TASK, "closed（二次确认）"))
        self.assertEqual(state_md.read_text(encoding="utf-8").count("hwf:top 本段"), 1)

    def test_update_state_top_closed_without_any_top_info_still_creates_block(self) -> None:
        state_md = Path(self.repo, f".hwf/tmp/{TASK}/STATE.md")
        state_md.parent.mkdir(parents=True, exist_ok=True)
        state_md.write_text(f"# {TASK} 调度记录\n\n## 过程\n- 开发完成\n", encoding="utf-8")
        self.assertTrue(WR.update_state_top_closed(self.repo, TASK, "done（已上线）"))
        text = state_md.read_text(encoding="utf-8")
        self.assertIn("- 通知模式：免打扰（默认）", text)
        self.assertIn("- 当前阶段：已收尾：done（已上线）", text)
        self.assertIn("## 过程", text)

    def test_wrapup_checks_explicit_port_even_when_no_worktrees(self) -> None:
        # 没有任何 task worktree 时，只传 --port 仍应调用 stop-test-services.py 检查端口
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--port", "4199")
        self.assertEqual(code, 0, out)
        stop_calls = [call for call in self.scripts if call[0] == "stop-test-services.py"]
        self.assertTrue(stop_calls)
        self.assertTrue(any("--port=4199" in call for call in stop_calls))

    def test_saved_ref_accepts_origin_develop_and_master_patch_matches(self) -> None:
        dev_wt = self.git.add(f"{self.wt}/proj-47-dev", branch="feat/47", cherry_in={"origin/develop"})
        master_wt = self.git.add(f"{self.wt}/proj-47-master", branch="feat/47-m", **{"in": {"origin/master"}})
        self.assertEqual(WR.saved_ref(dev_wt, release=None), "origin/develop")
        self.assertEqual(WR.saved_ref(master_wt, release=None), "origin/master")

    def test_wrapup_releases_prior_scheduler_claim_when_no_open_siblings(self) -> None:
        claims_file = self.state / "scheduler-claims.json"
        now = WR.time.time()
        claims_file.write_text(json.dumps({"w1:pS": now - 30, "w1:pOTHER": now - 10}), encoding="utf-8")
        code, out = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code, 0, out)
        saved = json.loads(claims_file.read_text(encoding="utf-8"))
        self.assertNotIn("w1:pS", saved)
        self.assertIn("w1:pOTHER", saved)

        # 若名下仍有其他未收尾兄弟任务，不释放占座
        index_path = Path(self.repo, ".hwf/tmp/INDEX.md")
        index_path.write_text(
            INDEX + f"| `proj-49` | 兄弟任务 | `{SCHED}` / `w1:pS` | in-progress |\n",
            encoding="utf-8",
        )
        claims_file.write_text(json.dumps({"w1:pS": WR.time.time() - 5}), encoding="utf-8")
        code2, out2 = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code2, 0, out2)
        self.assertIn("w1:pS", json.loads(claims_file.read_text(encoding="utf-8")))

        # 若该兄弟任务已被其他调度者接手并收尾，历史旧行不再阻塞占座释放
        index_path.write_text(
            INDEX
            + f"| `proj-49` | 兄弟任务 | `{SCHED}` / `w1:pS` | in-progress |\n"
            + "| `proj-49` | 兄弟任务 | `delivery-scheduler-w1-pother` / `w1:pOTHER` | closed |\n",
            encoding="utf-8",
        )
        claims_file.write_text(json.dumps({"w1:pS": WR.time.time() - 5}), encoding="utf-8")
        code3, out3 = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]))
        self.assertEqual(code3, 0, out3)
        self.assertNotIn("w1:pS", json.loads(claims_file.read_text(encoding="utf-8")))

    def test_resolve_task_id_maps_bare_id_to_canonical_and_preserves_legacy_row(self) -> None:
        index_path = Path(self.repo, ".hwf/tmp/INDEX.md")
        issue_637 = "https://git.example.com/frontend/web-v1/-/issues/637"
        index_path.write_text(
            INDEX + f"| `frontend-web-v1-637` | 子单 | `{SCHED}` / `w1:pS` | in-progress |\n",
            encoding="utf-8",
        )
        self.assertEqual(WR.resolve_task_id(self.repo, "637", issue_637), "frontend-web-v1-637")
        self.assertEqual(WR.resolve_task_id(self.repo, "#637", issue_637), "frontend-web-v1-637")
        self.assertEqual(WR.resolve_task_id(self.repo, "issue-637", issue_637), "frontend-web-v1-637")
        # 编号与 issue URL 不匹配时不胡乱映射
        self.assertEqual(WR.resolve_task_id(self.repo, "638", issue_637), "638")
        # 若 INDEX 本身已有历史纯数字行，优先保留原行
        index_path.write_text(
            INDEX + f"| `637` | 历史纯数字子单 | `{SCHED}` / `w1:pS` | in-progress |\n",
            encoding="utf-8",
        )
        self.assertEqual(WR.resolve_task_id(self.repo, "637", issue_637), "637")

    def test_unanswered_user_note_ignores_notes_addressed_to_others(self) -> None:
        # Agent 回复后，用户仅 @别人 的评论不应阻挡收尾；若更早仍有真正未答问题则照常拦下。
        self.glab.issue_notes = [
            {"id": 95, "author": {"username": "pengjh"}, "system": False, "body": "@alice 复现不了"},
            {"id": 90, "author": {"username": "pjhagent"}, "system": False, "body": "建议找提出人核实\n<!-- hwf-kind:answer -->"},
        ]
        self.assertIsNone(WR.unanswered_user_note(WR.parse_issue(ISSUE)))

        self.glab.issue_notes = [
            {"id": 96, "author": {"username": "pengjh"}, "system": False, "body": "@alice 复现不了"},
            {"id": 92, "author": {"username": "pengjh"}, "system": False, "body": "还有个兼容问题顺便看下"},
            {"id": 90, "author": {"username": "pjhagent"}, "system": False, "body": "建议找提出人核实\n<!-- hwf-kind:answer -->"},
        ]
        found = WR.unanswered_user_note(WR.parse_issue(ISSUE))
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 92)

        # 同时 @Agent 与他人仍算有效留言
        self.glab.issue_notes = [
            {"id": 97, "author": {"username": "pengjh"}, "system": False, "body": "@alice @pjhagent 一起看下"},
            {"id": 90, "author": {"username": "pjhagent"}, "system": False, "body": "建议找提出人核实\n<!-- hwf-kind:answer -->"},
        ]
        found2 = WR.unanswered_user_note(WR.parse_issue(ISSUE))
        self.assertIsNotNone(found2)
        self.assertEqual(found2["id"], 97)

    def _add_child_link(
        self, iid: int, *, state: str = "opened", labels: list[str] | None = None,
        title: str | None = None, desc: str | None = None, project: str = "group/proj", project_id: int = 155,
    ) -> dict:
        item = {
            "iid": iid,
            "project_id": project_id,
            "state": state,
            "labels": list(labels if labels is not None else ["子任务", "状态:待开始"]),
            "title": title if title is not None else f"[父#47 · 子{iid}] 子任务 {iid}",
            "description": desc if desc is not None else f"父单：https://git.example.com/group/proj/-/issues/47\n说明",
            "web_url": f"https://git.example.com/{project}/-/work_items/{iid}",
        }
        assert isinstance(self.glab.issue_links, list)
        self.glab.issue_links.append(item)
        self.glab.children[str(iid)] = {"state": state, "labels": list(item["labels"]), "project_id": project_id, "title": item["title"]}
        return item

    def test_close_request_blocks_when_open_prebuilt_children_unaddressed(self) -> None:
        self._add_child_link(16, title="[父#47 · 子1] 抽离组件库")
        self._add_child_link(17, title="[父#47 · 子2] 拆 OAuth 壳子")
        dev = self.git.add(f"{self.wt}/{TASK}-dev", branch="fix/47", **{"in": {"origin/main"}})
        herdr = FakeHerdr(self.team())
        err = io.StringIO()
        with patch("sys.stderr", err):
            code, _ = self.run_wrapup(herdr, "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 1)
        self.assertIn("未处置的打开子单", err.getvalue())
        self.assertIn("#16", err.getvalue())
        self.assertIn("#17", err.getvalue())
        self.assertIn("--close-child 16", err.getvalue())
        self.assertIn("--keep-child 17", err.getvalue())
        # 前置 fail-fast：不动成员、worktree、评论、父单或 INDEX
        self.assertEqual(herdr.closed, [])
        self.assertEqual(self.git.removed, [])
        self.assertIn(dev, self.git.trees)
        self.assertEqual(self.glab.notes, {})
        self.assertEqual(self.glab.issue_state, "opened")
        self.assertEqual(self.index_status(), "in-progress（开发中）")

    def test_close_request_explicit_close_and_keep_children_and_dry_run(self) -> None:
        self._add_child_link(16, title="[父#47 · 子1] 已在父单直做完成")
        self._add_child_link(17, title="[父#47 · 子2] 暂缓子单 A")
        self._add_child_link(18, title="[父#47 · 子3] 暂缓子单 B")
        # 预演先验不改远端状态
        code_dry, out_dry = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]),
            "--close-request", f"{ISSUE}#note_50", "--close-child", "#16", "--keep-child", "17,18", "--dry-run",
        )
        self.assertEqual(code_dry, 0, out_dry)
        self.assertIn("将关闭 #16；保留打开 #17、#18", out_dry)
        self.assertEqual(self.glab.issue_state, "opened")
        self.assertEqual(self.glab.children["16"]["state"], "opened")

        # 正式收尾：#16 随父单关闭并清状态标签；#17/#18 保持打开并写入回执
        code, out = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]),
            "--close-request", f"{ISSUE}#note_50", "--close-child", "#16", "--keep-child", "17,18",
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.glab.issue_state, "closed")
        self.assertEqual(self.glab.children["16"]["state"], "closed")
        self.assertEqual(self.glab.child_removed_labels.get("16"), ["状态:待开始"])
        self.assertEqual(self.glab.children["17"]["state"], "opened")
        self.assertEqual(self.glab.children["18"]["state"], "opened")
        receipt = next(iter(self.glab.notes.values()))
        self.assertIn("- 子单：随父单关闭 #16；保留打开 #17、#18（如需取消请告知）", receipt)
        self.assertNotIn("**残留**", receipt)
        self.assertTrue(self.index_status().startswith("done"))

    def test_child_matching_ignores_other_parents_non_subtasks_and_subtask_self_while_closing_cross_repo(self) -> None:
        # 1. 其他父单的子单（仅前置依赖 #47，正文声明父单为 #99）-> 不应误拦
        self._add_child_link(
            19, title="[父#99 · 子1] 下阶段任务",
            desc="父单：https://git.example.com/group/proj/-/issues/99\n前置：https://git.example.com/group/proj/-/issues/47",
        )
        # 2. 同仓普通需求联动单（无 子任务 标签）-> 不应误拦
        self._add_child_link(
            20, labels=["需求", "状态:待开始"], title="下阶段父单",
            desc="关联父单：https://git.example.com/group/proj/-/issues/47",
        )
        # 3. 跨仓子任务（不同 project）-> 纳入父单统一收尾处置，传 --close-child group/other#23 可随父单关闭
        self._add_child_link(
            23, project="group/other", project_id=10, title="[父 group/proj#47 · 子1] 跨仓子单",
            desc="父单：https://git.example.com/group/proj/-/issues/47",
        )
        # 4. 本父单已提前关闭的子单 -> 不阻塞，且作为幂等 --close-child 允许传入
        self._add_child_link(15, state="closed", labels=["子任务"])
        code, out = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]),
            "--close-request", f"{ISSUE}#note_50", "--close-child", "15", "--close-child", "group/other#23",
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.glab.issue_state, "closed")
        self.assertEqual(self.glab.children["23"]["state"], "closed")
        self.assertEqual(self.glab.children["19"]["state"], "opened")

        # 5. 正文无「父单：」行时回退匹配标题 [父#47 ...]；正文写「父单：#47（承接 #4）」也匹配 #47
        self.glab.issue_state = "opened"
        self.glab.issue_links = []
        self._add_child_link(21, title="[父#47 · 子1] 仅标题声明", desc="无父单行")
        self._add_child_link(22, title="普通标题", desc="父单：#47（承接 #4）")
        found = WR.fetch_parent_child_issues(WR.parse_issue(ISSUE))
        self.assertEqual([c["iid"] for c in found], ["21", "22"])

        # 6. 若本单本身带「子任务」标签，直接跳过 /links 检查（防兄弟子单互链误拦）
        self.glab.issue_labels = ["子任务", "状态:待上线"]
        self.glab.links_queries.clear()
        self.assertEqual(WR.fetch_parent_child_issues(WR.parse_issue(ISSUE)), [])
        self.assertEqual(self.glab.links_queries, [])

    def test_progress_json_fallback_discovers_and_auto_closes_same_and_cross_repo_independent_children(self) -> None:
        """回归 #733：即使 GitLab /links 为空，仍从 progress.json 发现同仓与跨仓子单，已完成子单随父单自动关闭。"""
        self.glab.issue_links = []  # 模拟旧父单未建 /links
        self.glab.children["734"] = {
            "state": "opened", "labels": ["子任务", "状态:待上线"], "title": "[父#47 · 子1] App", "project_id": 155,
        }
        self.glab.children["23"] = {
            "state": "opened", "labels": ["子任务", "状态:待上线"], "title": "[父 group/proj#47 · 子2] 官网", "project_id": 200,
        }
        prog = Path(self.repo, f".hwf/tmp/{TASK}/progress.json")
        prog.parent.mkdir(parents=True, exist_ok=True)
        prog.write_text(json.dumps({
            "issue": ISSUE,
            "release_mode": "independent",
            "steps": [
                {"id": 1, "child": 734, "child_url": "https://git.example.com/group/proj/-/issues/734", "state": "running"},
                {"id": 2, "project": "frontend/look-monorepo", "child": 23,
                 "child_url": "https://git.example.com/frontend/look-monorepo/-/issues/23", "state": "done"},
            ],
        }), encoding="utf-8")

        # #734 未完成（running）且未表态 -> 拦截，仅要求处置 #734（已完成跨仓子单 #23 自动随关）
        err = io.StringIO()
        with patch("sys.stderr", err):
            code, _ = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 1)
        self.assertIn("--close-child 734", err.getvalue())
        self.assertNotIn("frontend/look-monorepo#23", err.getvalue())

        # 显式 --close-child 734 -> 一次性关闭父单 #47、同仓子单 #734 与跨仓已完成子单 frontend/look-monorepo#23
        code2, out2 = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]),
            "--close-request", f"{ISSUE}#note_50", "--close-child", "734",
        )
        self.assertEqual(code2, 0, out2)
        self.assertEqual(self.glab.issue_state, "closed")
        self.assertEqual(self.glab.children["734"]["state"], "closed")
        self.assertEqual(self.glab.children["23"]["state"], "closed")
        self.assertEqual(self.glab.child_removed_labels.get("734"), ["状态:待上线"])
        self.assertEqual(self.glab.child_removed_labels.get("23"), ["状态:待上线"])
        receipt = next(iter(self.glab.notes.values()))
        self.assertIn("随父单关闭 #734、frontend/look-monorepo#23", receipt)

    def test_shared_split_plan_done_children_auto_close_while_unfinished_blocks_and_keep_wins(self) -> None:
        self._add_child_link(10, title="[父#47 · 子1] 已合 release")
        self._add_child_link(11, title="[父#47 · 子2] 已合 release 但用户要求保留")
        self._add_child_link(12, title="[父#47 · 子3] 未完成")
        prog = Path(self.repo, f".hwf/tmp/{TASK}/progress.json")
        prog.parent.mkdir(parents=True, exist_ok=True)
        prog.write_text(json.dumps({
            "release_mode": "shared",
            "steps": [
                {"child": 10, "state": "done"},
                {"child": 11, "state": "done"},
                {"child": 12, "state": "pending"},
            ],
        }), encoding="utf-8")
        # #12 未完成 -> 仍拦下，仅要求对 #12 表态（#10/#11 已由 shared+done 自动涵盖）
        err = io.StringIO()
        with patch("sys.stderr", err):
            code, _ = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code, 1)
        self.assertIn("#12", err.getvalue())
        self.assertNotIn("--close-child 10", err.getvalue())

        # 对 #12 显式 --close-child 且对已完成 #11 显式 --keep-child -> #10/#12 关闭，#11 尊重显式保留
        code2, out2 = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]),
            "--close-request", f"{ISSUE}#note_50", "--close-child", "12", "--keep-child", "11",
        )
        self.assertEqual(code2, 0, out2)
        self.assertEqual(self.glab.children["10"]["state"], "closed")
        self.assertEqual(self.glab.children["12"]["state"], "closed")
        self.assertEqual(self.glab.children["11"]["state"], "opened")

    def test_child_flags_reject_invalid_combos_foreign_id_and_readback_failure(self) -> None:
        self._add_child_link(16)
        # 未传 --close-request 不能传 --close-child / --keep-child
        with patch("sys.stderr", io.StringIO()):
            code, _ = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-child", "16")
        self.assertEqual(code, 1)
        # 同一子单不能既关又留
        with patch("sys.stderr", io.StringIO()):
            code2, _ = self.run_wrapup(
                FakeHerdr([agent(SCHED, "w1:pS")]),
                "--close-request", f"{ISSUE}#note_50", "--close-child", "16", "--keep-child", "16",
            )
        self.assertEqual(code2, 1)
        # 非本父单子单拒绝误关
        err3 = io.StringIO()
        with patch("sys.stderr", err3):
            code3, _ = self.run_wrapup(
                FakeHerdr([agent(SCHED, "w1:pS")]),
                "--close-request", f"{ISSUE}#note_50", "--close-child", "16", "--close-child", "999",
            )
        self.assertEqual(code3, 1)
        self.assertIn("#999", err3.getvalue())
        # /links 接口返回异常时显式报错不静默放行
        self.glab.issue_links = {"error": "bad"}
        with patch("sys.stderr", io.StringIO()):
            code4, _ = self.run_wrapup(FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50")
        self.assertEqual(code4, 1)
        # 子单关闭回读失败时不改 INDEX
        self.glab.issue_links = []
        self._add_child_link(16)
        self.glab.child_close_sticks["16"] = False
        code5, out5 = self.run_wrapup(
            FakeHerdr([agent(SCHED, "w1:pS")]), "--close-request", f"{ISSUE}#note_50", "--close-child", "16",
        )
        self.assertEqual(code5, 1, out5)
        self.assertIn("关闭子单 #16", out5)
        self.assertEqual(self.index_status(), "in-progress（开发中）")


if __name__ == "__main__":
    unittest.main()
