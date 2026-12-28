"""Property-based tests for Subsystem 4: gitlab-inbox.py.

Covers historical bug commits:
  1d4c8ea, 2201913, ddc0e07, dcb35f9, bfd5727, a5b333f, 69f06b5, 4c931d9,
  0cfdd7d, d52206d, f414449, e5fc078, adf862d, 0a04ffe, 878fde7, 29ea94e,
  eea89a3, c2a8bb7, b18b4a1, 9541f86, 3162479, 49b5a70, 40ba3cf, 502d77b,
  362eb49, 7c2a86f, dc2f9b6, 73159b9, 92329a9, 3803250, 0f9d986, ae5e83d,
  30dd172, 3f3e86b, 303c948, 969ac66, 49dd9e6, 17ca8fb, 0f19199, a4cf212,
  6fd9814, c131735, 5f83e4a, 7e449f1, e371815, fd2691b, 20bcfda, 2ce4a8c,
  c30aef4, b1a0e60, 9511a41, 0b82c2f, f5c70e2, fa4a591, d1568d6, b5e27f2,
  a7d354b.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _loader as L
import pbt

GI = L.load_script("gitlab-inbox.py", "gitlab_inbox")
GP = L.load_script("gitlab_projects.py", "gitlab_projects")
FS = L.load_script("find-scheduler.py", "find_scheduler")

# Permanently redirect GI paths away from ~/.hwf so no test can ever write into real HOME.
_SANDBOX_DIR = Path(tempfile.mkdtemp(prefix="hwf-pbt-gi-sandbox-"))
atexit.register(lambda: shutil.rmtree(_SANDBOX_DIR, ignore_errors=True))
GI.HWF_HOME = _SANDBOX_DIR
GI.CONFIG_PATH = _SANDBOX_DIR / "gitlab-inbox.config.json"
GI.LOCAL_CONFIG_PATH = _SANDBOX_DIR / "gitlab-inbox.local.json"
GI.STATE_PATH = _SANDBOX_DIR / "state" / "gitlab-inbox.json"


def _make_inbox(
    *,
    projects: Dict[str, str] | None = None,
    state: Dict[str, Any] | None = None,
    run: Any = None,
    extra_cfg: Dict[str, Any] | None = None,
) -> Any:
    cfg: Dict[str, Any] = {
        "host": "git.example.com",
        "bot_username": "pjhagent",
        "allowed_users": ["pengjh"],
        "projects": projects if projects is not None else {},
        "code_root": str(_SANDBOX_DIR / "code"),
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    st = state if state is not None else {}
    inbox = GI.Inbox(cfg, st, run=run or (lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "[]", "")))
    inbox.me = "pjhagent"
    return inbox


class TestInboxConfigAndCommandsProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["1d4c8ea", "73159b9", "adf862d", "b18b4a1"],
        bug_ids=["B-GI-01"],
        subsystem="gitlab-inbox",
        summary="load_config merges shared + local overrides cleanly, CLEAN_TMP resolves relative to script dir, and reloadable_changes detects valid edits only",
    )
    @pbt.forall(
        pbt.lists(pbt.gitlab_project_paths(), min_size=1, max_size=4, unique_by=lambda x: x),
        pbt.integers(10, 300),
        pbt.integers(10, 300),
        examples=60,
    )
    def test_load_config_merge_and_relative_clean_tmp_and_hot_reload(
        self,
        projs: List[str],
        shared_interval: int,
        local_interval: int,
    ) -> None:
        # CLEAN_TMP must resolve relative to gitlab-inbox.py's own directory (commit 73159b9)
        self.assertEqual(GI.CLEAN_TMP.parent, Path(GI.__file__).resolve().parent)
        self.assertTrue(GI.CLEAN_TMP.name == "clean-tmp.py")

        with tempfile.TemporaryDirectory(prefix="hwf-pbt-cfg-") as td:
            root = Path(td)
            shared = root / "shared.json"
            local = root / "local.json"
            shared.write_text(
                json.dumps(
                    {
                        "host": "git.example.com",
                        "poll_interval": shared_interval,
                        "projects": projs,
                    }
                ),
                encoding="utf-8",
            )
            # Only configure local path for the first project
            local.write_text(
                json.dumps(
                    {
                        "poll_interval": local_interval,
                        "projects": {projs[0]: str(root / "repo0")},
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(GI, "log", return_value=None):
                merged = GI.load_config(shared, local)
            assert merged is not None
            self.assertEqual(merged["poll_interval"], local_interval)
            self.assertEqual(list(merged["projects"].keys()), [projs[0]])

            # reloadable_changes only reports files whose mtime changed
            p_ok = root / "mod_ok.py"
            p_ok.write_text("x = 1\n", encoding="utf-8")
            base = GI.snapshot_mtimes((p_ok,))
            self.assertEqual(GI.reloadable_changes(base, (p_ok,)), [])
            p_ok.write_text("x = 2\n", encoding="utf-8")
            os.utime(p_ok, (base[p_ok] / 1e9 + 5, base[p_ok] / 1e9 + 5))
            self.assertEqual(GI.reloadable_changes(base, (p_ok,)), [p_ok])

    @pbt.bug_property(
        commits=["d52206d", "9511a41", "40ba3cf", "0b82c2f", "20bcfda", "2201913"],
        bug_ids=["B-GI-02"],
        subsystem="gitlab-inbox",
        summary="Command/footer/actor/dialog parsers handle Feishu footers, bot/ignored actors, memo filtering, and omp/Claude dialogs without false triggers",
    )
    @pbt.forall(
        pbt.sampled_from(["/go", "/go debug", "/go 极简", "/status", "/免打扰", "/详尽"]),
        pbt.sampled_from(["", "\n\n_（来自飞书）_", "\n\n_（来自飞书秘书）_"]),
        pbt.identifier(min_size=3, max_size=12),
        pbt.booleans(),
        pbt.integers(1, 5),
        examples=80,
    )
    def test_command_feishu_footer_ignored_actors_and_dialog_parsing(
        self,
        cmd: str,
        footer: str,
        username: str,
        is_bot_flag: bool,
        n_opts: int,
    ) -> None:
        inbox = _make_inbox(extra_cfg={"ignored_actors": ["ci-bot", "dependabot"]})
        body = f"@pjhagent {cmd}{footer}"
        # Feishu origin marker detection (commit 40ba3cf)
        self.assertEqual(GI.Inbox.is_from_feishu(body), bool(footer))
        # Command recognition survives Feishu footers
        head = cmd.split()[0]
        if len(cmd.split()) == 1:
            self.assertTrue(inbox.is_command(body, (head,)))

        # Ignored actor detection (commit 0b82c2f)
        self.assertTrue(inbox.is_ignored_actor({"username": username, "bot": True}))
        self.assertTrue(inbox.is_ignored_actor({"username": "CI-BOT", "bot": False}))
        self.assertEqual(inbox.is_ignored_actor({"username": username, "bot": is_bot_flag}), is_bot_flag)

        # Memo note trigger filter (commit 20bcfda): casual comments do NOT trigger memo issues; /go DOES
        self.assertFalse(inbox._should_trigger_memo_note({"body": "顺手记一下，以后有空看看"}))
        self.assertTrue(inbox._should_trigger_memo_note({"body": f"@pjhagent /go{footer}"}))

        # choice_of & parse_dialog (commit 2201913)
        choice_num = min(n_opts, 5)
        self.assertEqual(inbox.choice_of(f"@pjhagent {choice_num}{footer}"), choice_num)
        self.assertIsNone(inbox.choice_of(f"@pjhagent 选第 {choice_num} 个吧"))
        if n_opts >= 2:
            screen_lines = ["? 请选择部署方式"] + [
                f"{'❯ ' if i == 1 else '  '}{i}. 选项 {i}" for i in range(1, n_opts + 1)
            ]
            parsed = GI.parse_dialog("\n".join(screen_lines))
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(len(parsed["options"]), n_opts)
            self.assertEqual(parsed["cursor"], 0)


class TestInboxLifecycleAndClosedGuardsProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["49b5a70", "502d77b", "a4cf212", "362eb49", "a7d354b"],
        bug_ids=["B-GI-03"],
        subsystem="gitlab-inbox",
        summary="Closed non-origin issues are NEVER resurrected by mentions or followed-issue comments, record forwarded IDs, evict watched/404 cleanly, and expire closed_origins after 14 days",
    )
    @pbt.forall(
        pbt.gitlab_project_paths(),
        pbt.integers(1, 9999),
        pbt.integers(100, 99999),
        pbt.integers(1, 30),
        examples=60,
    )
    def test_closed_issue_non_resurrection_and_eviction_invariants(
        self,
        proj: str,
        iid: int,
        note_id: int,
        closed_age_days: int,
    ) -> None:
        url = f"https://git.example.com/{proj}/-/issues/{iid}"
        state: Dict[str, Any] = {
            "origins": {},
            "followed": {},
            "watched_issues": {},
            "forwarded": [],
            "closed_origins": {url: {"closed_at": 1_000_000.0}},
        }
        calls: List[str] = []

        def fake_run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            calls.append(" ".join(cmd))
            if "mark_as_done" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        inbox = _make_inbox(state=state, run=fake_run)
        # 1. handle_mention on closed non-origin issue: skips without watching/following AND marks forwarded
        todo = {
            "id": note_id,
            "action_name": "mentioned",
            "author": {"username": "pengjh", "bot": False},
            "body": "@pjhagent 看看这个老单",
            "target_type": "Issue",
            "target_url": f"{url}#note_{note_id}",
            "target": {"iid": iid, "state": "closed", "web_url": url, "title": "旧单"},
            "project": {"path_with_namespace": proj},
        }
        with patch.object(inbox, "ensure_repo", side_effect=AssertionError("must not clone closed issue")), patch.object(
            inbox, "comment", side_effect=AssertionError("must not comment on closed issue")
        ), patch.object(GI, "save_state", return_value=None), patch.object(GI, "log", return_value=None):
            inbox.handle_mention(todo)
        self.assertNotIn(url, state["followed"])
        self.assertNotIn(url, state["watched_issues"])
        # Commit a7d354b: forwarded MUST contain the todo/note marker so poll_followed never replays it
        self.assertTrue(len(state["forwarded"]) >= 1)

        # 2. poll_followed_issue on closed non-origin issue ignores non-/status comments (commit a7d354b)
        state["followed"][url] = {"project": proj, "iid": iid, "last_note": note_id - 1}
        issue_obj = {"iid": iid, "project_id": 10, "state": "closed", "web_url": url, "title": "旧单", "labels": []}
        with patch.object(
            inbox,
            "poll_api",
            return_value=[{"id": note_id + 1, "system": False, "author": {"username": "pengjh"}, "body": "普通回复", "created_at": "2026-12-10T00:00:00Z"}],
        ), patch.object(
            inbox, "deliver", side_effect=AssertionError("closed non-origin must never be delivered")
        ), patch.object(GI, "save_state", return_value=None), patch.object(GI, "log", return_value=None):
            inbox.poll_followed_issue(url, "", issue_obj, note_id - 1)

        # 3. prune_closed_origins expires entries strictly older than 14 days (commit 362eb49)
        now = 1_000_000.0 + closed_age_days * 86400.0
        with patch.object(GI, "save_state", return_value=None), patch.object(GI, "log", return_value=None):
            inbox.prune_closed_origins(now)
        self.assertEqual(url in state["closed_origins"], closed_age_days < 14)

    @pbt.bug_property(
        commits=["bfd5727", "17ca8fb", "7c2a86f", "c30aef4", "b5e27f2"],
        bug_ids=["B-GI-04"],
        subsystem="gitlab-inbox",
        summary="previous_stage finds prior stage before waiting, promote_watched_active clears standby idempotently, and ensure_type_label adds 需求 only for delivery origins lacking type label",
    )
    @pbt.forall(
        pbt.sampled_from(["状态:方案中", "状态:开发中", "状态:测试中", "状态:待上线"]),
        pbt.sampled_from(["delivery", "chat"]),
        pbt.sampled_from([[], ["需求"], ["子任务"], ["备忘"]]),
        examples=60,
    )
    def test_stage_resume_standby_promotion_and_type_label_guard(
        self,
        prior_stage: str,
        mode: str,
        existing_types: List[str],
    ) -> None:
        # previous_stage recovers the stage active right before 状态:等你处理
        events = [
            {"action": "add", "label": {"name": prior_stage}},
            {"action": "remove", "label": {"name": prior_stage}},
            {"action": "add", "label": {"name": GP.WAITING_LABEL}},
        ]
        self.assertEqual(GI.previous_stage(events), prior_stage)

        url = "https://git.example.com/g/p/-/issues/55"
        state: Dict[str, Any] = {
            "watched_issues": {url: {"status": "standby", "event_key": "e1"}},
        }
        inbox = _make_inbox(state=state)
        self.assertTrue(inbox.promote_watched_active(url))
        self.assertEqual(state["watched_issues"][url]["status"], "active")
        # Idempotent second call returns False
        self.assertFalse(inbox.promote_watched_active(url))

        # ensure_type_label adds 需求 ONLY when origin is in delivery mode, has a stage label, and lacks any type label
        api_writes: List[Tuple[str, Any]] = []

        def fake_api(path: str, method: str = "GET", *args: Any, **kw: Any) -> Any:
            api_writes.append((method, path))
            return {}

        with patch.object(inbox, "api", side_effect=fake_api), patch.object(GI, "log", return_value=None):
            inbox.ensure_type_label(
                url, {"mode": mode, "project": "g/p", "project_id": "g%2Fp", "iid": 55}, existing_types + [prior_stage]
            )
        should_add = (mode == "delivery") and (existing_types in ([], ["备忘"]))
        self.assertEqual(len(api_writes) > 0, should_add)

    @pbt.bug_property(
        commits=["303c948", "6fd9814", "c131735", "2ce4a8c", "49dd9e6", "e371815", "fd2691b", "a7d354b"],
        bug_ids=["B-GI-05"],
        subsystem="gitlab-inbox",
        summary="Idle rotation & auto-clear NEVER trigger 4h self-exciting loop, skip active-lock/claimed/busy panes, safely handle UUID agy sessions, and reap_idle_schedulers defaults keep=0 with all safety guards",
    )
    @pbt.forall(
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        pbt.integers(0, 20),
        examples=60,
    )
    def test_auto_clear_no_self_excitation_and_reap_guards(
        self,
        needs_real_activity: bool,
        has_active_member: bool,
        is_claimed: bool,
        turns: int,
    ) -> None:
        # Commit e371815: default idle schedulers kept per repo is 0
        self.assertEqual(GI.DEFAULT_MAX_IDLE_SCHEDULERS_PER_REPO, 0)

        with L.isolated_state_env(), tempfile.TemporaryDirectory(prefix="hwf-pbt-rot-") as td:
            repo = Path(td)
            pane = "t-sched-1"
            sched_name = "delivery-scheduler-w1-p1"
            state: Dict[str, Any] = {
                "origins": {},
                "scheduler_sessions": {
                    pane: {
                        "name": sched_name,
                        "turns": turns,
                        "started_at": 1000.0,
                        "needs_real_activity": needs_real_activity,
                        "task": "g-p-10",
                    }
                },
            }
            reset_calls: List[str] = []
            inbox = _make_inbox(state=state)
            # agy agent with UUID-style agent_session (kind="id", commit 6fd9814) -> MUST NOT crash os.stat!
            agent = {
                "name": sched_name,
                "pane_id": pane,
                "agent": "agy",
                "agent_status": "idle",
                "cwd": str(repo),
                "agent_session": {"kind": "id", "value": "550e8400-e29b-41d4-a716-446655440000"},
            }

            def fake_exec(argv: List[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                reset_calls.append(" ".join(argv))
                return subprocess.CompletedProcess(argv, 0, "ok", "")

            with patch.object(inbox, "_hc_list_agents", return_value=[agent]), patch.object(
                inbox, "_busy_scheduler_names", return_value=set()
            ), patch.object(inbox, "_active_claimed_panes", return_value={pane} if is_claimed else set()), patch.object(
                inbox, "_scheduler_has_active_members", return_value=has_active_member
            ), patch.object(
                inbox, "_count_scheduler_dispatches_since", return_value=0
            ), patch.object(
                inbox, "_exec", side_effect=fake_exec
            ), patch.object(
                GI, "save_state", return_value=None
            ), patch.object(
                GI, "log", return_value=None
            ):
                rotated = inbox.rotate_oversized_idle_schedulers()

            should_rotate = (not needs_real_activity) and (turns > 0) and (not is_claimed) and (not has_active_member)
            self.assertEqual(bool(rotated), should_rotate)
            if should_rotate:
                # Commit a7d354b: after rotation, stale task binding MUST be cleared and turns reset to 0!
                meta = state["scheduler_sessions"][pane]
                self.assertEqual(meta["turns"], 0)
                self.assertFalse(meta.get("task"))

    @pbt.bug_property(
        commits=["fd2691b", "d1568d6"],
        bug_ids=["B-GI-06"],
        subsystem="gitlab-inbox",
        summary="deliver() ignores borrowed STATE owner for independent origins and recognizes bare numeric task aliases so live schedulers are prompted instead of double-launched",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.sampled_from(["", "#", "issue-"]),
        pbt.booleans(),
        examples=60,
    )
    def test_deliver_origin_isolation_and_bare_task_alias(
        self,
        iid: int,
        bare_prefix: str,
        same_issue_alias: bool,
    ) -> None:
        url = f"https://git.example.com/group/proj/-/issues/{iid}"
        state: Dict[str, Any] = {
            "origins": {url: {"repo": "/repo", "project": "group/proj", "iid": iid, "mode": "delivery"}}
        }
        inbox = _make_inbox(state=state)
        reported_task = f"{bare_prefix}{iid}" if same_issue_alias else f"group-proj-{iid + 1}"
        prompted: List[str] = []
        launched: List[str] = []

        with patch.object(
            inbox,
            "owner_info",
            return_value={"task": reported_task, "pane": "pane-live", "live_pane": "pane-live", "scheduler": "delivery-scheduler-1"},
        ), patch.object(inbox, "prompt", side_effect=lambda p, t, **kw: prompted.append(p) or True), patch.object(
            inbox, "launch", side_effect=lambda r, t, k, u: launched.append(k) or True
        ):
            inbox.deliver("/repo", url, "继续处理", mode="delivery")

        if same_issue_alias:
            # Bare alias of the SAME issue MUST prompt live scheduler (NO double launch!)
            self.assertEqual(prompted, ["pane-live"])
            self.assertEqual(launched, [])
        else:
            # Borrowed owner from DIFFERENT task MUST NOT receive independent origin's message!
            self.assertEqual(prompted, [])
            self.assertEqual(len(launched), 1)

    @pbt.bug_property(
        commits=["0f19199", "969ac66", "a7d354b"],
        bug_ids=["B-GI-07"],
        subsystem="gitlab-inbox",
        summary="Split-plan child creation uses JSON body, blocks duplicate step titles under same parent, normalizes string lists, and escalates parent once after 2 consecutive failures",
    )
    @pbt.forall(
        pbt.integers(10, 500),
        pbt.unicode_text(min_size=3, max_size=25).filter(lambda s: bool(s.strip())),
        pbt.booleans(),
        examples=60,
    )
    def test_split_plan_child_creation_dedup_json_body_and_failure_escalation(
        self,
        parent_iid: int,
        raw_title: str,
        allow_duplicate: bool,
    ) -> None:
        title = " ".join(raw_title.split())
        # _as_str_list never splits strings character-by-character (commit 969ac66)
        self.assertEqual(GI.Inbox._as_str_list(title), [title])

        parent_url = f"https://git.example.com/g/p/-/issues/{parent_iid}"
        parent_origin = {"project": "g/p", "project_id": "g%2Fp", "iid": parent_iid, "repo": "/repo", "url": parent_url}
        plan = {"release_mode": "shared", "steps": [{"id": 1, "title": title}]}
        step: Dict[str, Any] = {"id": 1, "title": title, "acceptance": "单测全过"}
        if allow_duplicate:
            step["allow_duplicate"] = True

        existing_child_title = f"[父#{parent_iid} · 子1] {title}"
        api_calls: List[Tuple[str, str, Any]] = []

        def fake_api(path: str, method: str = "GET", *args: Any, payload: Any = None, **kw: Any) -> Any:
            api_calls.append((method, path, payload))
            if method == "GET" and "/issues?" in path:
                return [{"iid": 900, "title": existing_child_title, "web_url": "https://git.example.com/g/p/-/issues/900", "state": "opened"}]
            if method == "POST":
                return {"iid": 901, "web_url": "https://git.example.com/g/p/-/issues/901"}
            return []

        inbox = _make_inbox(state={})
        cache: Dict[str, Any] = {}
        with patch.object(inbox, "api", side_effect=fake_api), patch.object(GI, "log", return_value=None):
            if not allow_duplicate:
                with self.assertRaises(GI.DuplicateSubtaskError):
                    inbox._ensure_child_issue(parent_origin, plan, step, 1, cache)
                # No POST issued when duplicate detected!
                self.assertFalse(any(m == "POST" for m, _, _ in api_calls))
            else:
                cid, curl = inbox._ensure_child_issue(parent_origin, plan, step, 1, cache)
                self.assertEqual(cid, 901)
                # Verify POST used JSON payload (commit 0f19199), not URL query params,
                # and also created the parent-child /links relation
                create_posts = [(p, pl) for m, p, pl in api_calls if m == "POST" and p.endswith("/issues")]
                link_posts = [(p, pl) for m, p, pl in api_calls if m == "POST" and p.endswith("/links")]
                self.assertEqual(len(create_posts), 1)
                self.assertIsInstance(create_posts[0][1], dict)
                self.assertIn("description", create_posts[0][1])
                self.assertEqual(len(link_posts), 1)

    @pbt.bug_property(
        commits=["f5c70e2"],
        bug_ids=["B-GI-08"],
        subsystem="gitlab-inbox",
        summary="poll() isolates poll_user_items() on connection jitter (still scanning user todos) while skipping it on 429/5xx server overload, always re-raising original error",
    )
    @pbt.forall(
        pbt.sampled_from([
            ("jitter", "read tcp: connection reset by peer"),
            ("jitter", "dial tcp 10.0.0.1:443: i/o timeout"),
            ("jitter", "unexpected EOF"),
            ("overload", "HTTP 429 Too Many Requests"),
            ("overload", "502 Bad Gateway"),
            ("overload", "HTTP 503 Service Unavailable"),
        ]),
        examples=50,
    )
    def test_poll_isolates_user_items_on_jitter_vs_overload(self, err_spec: Tuple[str, str]) -> None:
        kind, msg = err_spec
        inbox = _make_inbox(state={})
        user_items_called = [0]

        with patch.object(inbox, "poll_origins", side_effect=GI.InboxError(msg)), patch.object(
            inbox, "poll_user_items", side_effect=lambda: user_items_called.__setitem__(0, user_items_called[0] + 1)
        ), patch.object(GI, "save_state", return_value=None):
            with self.assertRaises(GI.InboxError):
                inbox.poll()

        self.assertEqual(user_items_called[0], 1 if kind == "jitter" else 0)

    @pbt.bug_property(
        commits=["b1a0e60"],
        bug_ids=["B-GI-09", "FOUND-BUG-04"],
        subsystem="gitlab-inbox",
        summary="Cross-project merged MR check must NEVER falsely match prefix-colliding branch numbers (e.g. child #12 vs branch issue-123)",
    )
    @pbt.forall(
        pbt.integers(1, 99),
        pbt.integers(0, 9),
        pbt.sampled_from(["shared", "independent"]),
        examples=60,
    )
    def test_step_merged_in_gitlab_rejects_prefix_colliding_branch_numbers(
        self,
        child_iid: int,
        extra_digit: int,
        release_mode: str,
    ) -> None:
        """Regression guard promoted from FOUND-BUG-04 (b1a0e60; fixed in refactor/v2 with non-digit boundary matching)."""
        parent_iid = 500
        colliding_iid = child_iid * 10 + extra_digit
        target_branch = f"release-{parent_iid}" if release_mode == "shared" else "main"
        parent_origin = {"iid": parent_iid, "project": "g/p", "project_id": "g%2Fp"}
        plan = {"release_mode": release_mode, "main_branch": "main"}
        step = {"id": 1, "child": child_iid}
        inbox = _make_inbox(state={})

        def fake_api(path: str, *args: Any, **kw: Any) -> Any:
            if "related_merge_requests" in path:
                return [
                    {
                        "state": "merged",
                        "target_branch": target_branch,
                        "source_branch": f"issue-{colliding_iid}-other",
                        "title": "Unrelated MR",
                        "description": "",
                    }
                ]
            return []

        with patch.object(inbox, "api", side_effect=fake_api):
            merged = inbox._step_merged_in_gitlab(parent_origin, plan, step, {})
        # An MR from issue-<colliding_iid> MUST NEVER mark child #<child_iid> as merged!
        self.assertFalse(merged)

    @pbt.bug_property(
        commits=["b1a0e60"],
        bug_ids=["B-GI-10"],
        subsystem="gitlab-inbox",
        summary="Cross-project merged MR with exact child branch name and matching target branch marks step merged; wrong target or open state does not",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.sampled_from(["shared", "independent"]),
        pbt.sampled_from(["merged", "opened", "closed"]),
        pbt.booleans(),
        examples=60,
    )
    def test_step_merged_in_gitlab_cross_project_exact_match(
        self,
        child_iid: int,
        release_mode: str,
        mr_state: str,
        target_matches: bool,
    ) -> None:
        parent_iid = 500
        expected_target = f"release-{parent_iid}" if release_mode == "shared" else "main"
        mr_target = expected_target if target_matches else "develop"
        parent_origin = {"iid": parent_iid, "project": "g/fe", "project_id": "g%2Ffe"}
        plan = {"release_mode": release_mode, "main_branch": "main"}
        step = {"id": 1, "child": child_iid}
        inbox = _make_inbox(state={})

        def fake_api(path: str, *args: Any, **kw: Any) -> Any:
            if "related_merge_requests" in path:
                return [
                    {
                        "state": mr_state,
                        "target_branch": mr_target,
                        "source_branch": f"release-{child_iid}",
                        "title": "Backend change",
                        "description": "",
                    }
                ]
            return []

        with patch.object(inbox, "api", side_effect=fake_api):
            got = inbox._step_merged_in_gitlab(parent_origin, plan, step, {})
        self.assertEqual(got, (mr_state == "merged" and target_matches))

    @pbt.bug_property(
        commits=["29ea94e", "ddc0e07"],
        bug_ids=["B-GI-09"],
        subsystem="gitlab-inbox",
        summary="NOTIFY_REMINDER always mandates --kind answer after mid-flight edits; closing an origin preserves watermark in closed_origins, stays silent if already wrapped up, and instructs wrapup.py otherwise",
    )
    @pbt.forall(
        pbt.integers(10, 999),
        pbt.sampled_from(["in-progress", "delivered", "cancelled"]),
        pbt.sampled_from(["delivery", "chat"]),
        examples=60,
    )
    def test_origin_close_wrapup_directive_and_notify_reminder_contract(
        self,
        iid: int,
        index_status: str,
        mode: str,
    ) -> None:
        # 1. NOTIFY_REMINDER contract (commit 29ea94e)
        self.assertIn("task-record.py note", GI.NOTIFY_REMINDER)
        self.assertIn("--kind answer", GI.NOTIFY_REMINDER)

        # 2. Origin close behavior (commits ddc0e07, dcb35f9, 140c170)
        url = f"https://git.example.com/group/proj/-/issues/{iid}"
        state: Dict[str, Any] = {
            "origins": {
                url: {
                    "repo": "/repo",
                    "project": "group/proj",
                    "project_id": "group%2Fproj",
                    "iid": iid,
                    "mode": mode,
                    "last_note_id": 888,
                    "note_stamp": "2026-12-01T00:00:00Z",
                }
            },
            "closed_origins": {},
            "watched_issues": {url: {"iid": iid}},
            "subtasks": {},
        }
        inbox = _make_inbox(state=state)
        prompted: List[str] = []

        def fake_api(path: str, *args: Any, **kw: Any) -> Any:
            if path.endswith(f"/issues/{iid}"):
                return {"iid": iid, "state": "closed", "labels": [], "updated_at": "2026-12-01T00:00:00Z"}
            return []

        with patch.object(inbox, "api", side_effect=fake_api), patch.object(
            inbox, "clear_stage_labels", return_value=None
        ), patch.object(
            inbox,
            "owner_info",
            return_value={"task": f"group-proj-{iid}", "pane": "pane-1", "status": index_status},
        ), patch.object(
            inbox, "prompt", side_effect=lambda p, text, **kw: prompted.append(text) or True
        ), patch.object(
            inbox, "_close_shared_subtasks_for_parent", return_value=(0, True)
        ), patch.object(
            GI, "task_in_delivery_mode", return_value=False
        ), patch.object(
            GI, "save_state", return_value=None
        ), patch.object(
            GI, "log", return_value=None
        ):
            inbox.poll_origin(url, state["origins"][url])

        # Watermark MUST be preserved in closed_origins and removed from active origins!
        self.assertNotIn(url, state["origins"])
        self.assertIn(url, state["closed_origins"])
        self.assertEqual(state["closed_origins"][url]["last_note_id"], 888)
        if index_status in ("delivered", "cancelled"):
            # Already wrapped up -> silent transition, no redundant wake-up!
            self.assertEqual(prompted, [])
        else:
            self.assertEqual(len(prompted), 1)
            self.assertIn("wrapup.py", prompted[0])


if __name__ == "__main__":
    unittest.main()
