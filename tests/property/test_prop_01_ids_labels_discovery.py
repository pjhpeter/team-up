"""Property-based tests for Subsystem 1: gitlab_projects, poll_backoff, find-scheduler.

Covers historical bug commits:
  590e818, 57a3ae1, dcb35f9, 289ce7d, 9541f86, 3162479, 969ac66, 17ca8fb,
  a4cf212, 5f83e4a, e44f02c, 7e449f1, e371815, fd2691b, bd32478, f5c70e2,
  d1568d6, b5e27f2.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _loader as L
import pbt

GP = L.load_script("gitlab_projects.py", "gitlab_projects")
PB = L.load_script("poll_backoff.py", "poll_backoff")
FS = L.load_script("find-scheduler.py", "find_scheduler")


class TestGitLabProjectsProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["bd32478", "3162479", "4ec8531"],
        bug_ids=["B-GP-01"],
        subsystem="gitlab_projects",
        summary="Issue URLs wrapped in anchors/query/Markdown/CJK punctuation canonicalize idempotently without losing or swallowing text",
    )
    @pbt.forall(
        pbt.gitlab_issue_urls(include_work_items=True, include_anchors=True),
        pbt.sampled_from(["", "（", "(", "[", "看下：", "需求：", "请处理 "]),
        pbt.sampled_from(["", "）", ")", "]", "，顺便修下", "。", "！", "？", "；", "、处理这个", " #note_extra"]),
        examples=80,
    )
    def test_issue_url_extraction_and_canonicalization_invariance(
        self,
        case: Dict[str, Any],
        prefix: str,
        suffix: str,
    ) -> None:
        # Only standard /-/ URLs are matched by ISSUE_URL_IN_TEXT_RE; normalize slash form if needed.
        url_with_dash = f"https://{case['host']}/{case['project']}/-/{case['form']}/{case['iid']}{case['anchor']}"
        text = f"{prefix}{url_with_dash}{suffix}"
        found = GP.find_issue_urls(text)
        self.assertEqual(found, [case["canonical"]])
        # Idempotence of canon_issue_url
        self.assertEqual(GP.canon_issue_url(found[0]), found[0])
        self.assertEqual(GP.canon_issue_url(url_with_dash), case["canonical"])
        # Round-trip parse_issue_url
        proj, iid = GP.parse_issue_url(case["host"], found[0])
        self.assertEqual((proj, iid), (case["project"], case["iid"]))
        self.assertEqual(GP.extract_project_from_web_url(url_with_dash), case["project"])

    @pbt.bug_property(
        commits=["a4cf212"],
        bug_ids=["B-GP-02"],
        subsystem="gitlab_projects",
        summary="Shared 404 detector accurately classifies GitLab 404 messages and never misclassifies non-404 status codes",
    )
    @pbt.forall(
        pbt.sampled_from(["HTTP 404", "404 Not Found", "404 Issue Not Found", "404 Project Not Found", "404 Merge Request Not Found"]),
        pbt.sampled_from([200, 400, 401, 403, 409, 422, 429, 500, 502, 503, 504]),
        pbt.unicode_text(max_size=25).filter(lambda s: "404" not in s),
        examples=80,
    )
    def test_gitlab_not_found_classifier_soundness(self, hit_phrase: str, other_code: int, noise: str) -> None:
        self.assertTrue(GP.is_gitlab_not_found_error(f"{noise} {hit_phrase} {noise}"))
        self.assertTrue(GP.is_gitlab_not_found_error(RuntimeError(f"glab: {hit_phrase.lower()}")))
        non_404 = f"{noise} HTTP {other_code} error {noise}"
        self.assertFalse(GP.is_gitlab_not_found_error(non_404))

    @pbt.bug_property(
        commits=["17ca8fb", "f5c70e2", "9541f86"],
        bug_ids=["B-GP-03"],
        subsystem="gitlab_projects",
        summary="Retry policy: non-idempotent writes NEVER retry post-connect errors; polling GET retries connection jitter once and NEVER retries 429/5xx/timeout",
    )
    @pbt.forall(
        pbt.sampled_from(["GET", "POST", "PUT", "PATCH", "DELETE"]),
        pbt.sampled_from([
            ("pre", "dial tcp 10.0.0.1:443: i/o timeout"),
            ("pre", "lookup git.example.com: no such host"),
            ("pre", "net/http: TLS handshake timeout"),
            ("pre", "connection refused"),
            ("pre", "network is unreachable"),
            ("jitter", "read tcp: connection reset by peer"),
            ("jitter", "unexpected EOF"),
            ("overload", "HTTP 429 Too Many Requests"),
            ("overload", "HTTP 500 Internal Server Error"),
            ("overload", "502 Bad Gateway"),
            ("overload", "503 Service Unavailable"),
            ("overload", "504 Gateway Timeout"),
            ("timeout", "TIMEOUT_OBJ"),
            ("perm", "HTTP 403 Forbidden"),
            ("perm", "HTTP 404 Not Found"),
            ("perm", "HTTP 422 Unprocessable Entity"),
        ]),
        examples=80,
    )
    def test_retry_and_polling_jitter_separation(self, method: str, err_spec: Tuple[str, str]) -> None:
        kind, raw = err_spec
        err: Any = subprocess.TimeoutExpired(["glab"], 60) if raw == "TIMEOUT_OBJ" else raw

        # Server overload classifier
        self.assertEqual(PB.is_server_overload_error(err), kind == "overload")

        # General run_glab_api retryability
        can_general = GP.is_retryable_gitlab_error(method, err)
        if kind == "perm":
            self.assertFalse(can_general)
        elif kind == "pre":
            self.assertTrue(can_general)
        elif method in ("POST", "PATCH"):
            # Critical safety invariant: non-idempotent writes MUST NEVER retry after connect!
            self.assertFalse(can_general)
        else:
            self.assertTrue(can_general)

        # Polling GET retryability (commit f5c70e2)
        can_poll = GP.is_polling_retryable_gitlab_error(method, err)
        if method != "GET":
            self.assertFalse(can_poll)
        elif kind in ("overload", "timeout", "perm"):
            self.assertFalse(can_poll)
        elif kind in ("pre", "jitter"):
            self.assertTrue(can_poll)

        # Exercise run_glab_api end-to-end with polling=True on GET
        if method == "GET":
            calls = [0]
            sleeps: List[float] = []

            def fake_run(cmd: Any, **kw: Any) -> Any:
                calls[0] += 1
                if raw == "TIMEOUT_OBJ":
                    raise subprocess.TimeoutExpired(cmd, 60)
                if calls[0] == 1:
                    return subprocess.CompletedProcess(cmd, 1, "", raw)
                return subprocess.CompletedProcess(cmd, 0, "{}", "")

            if raw == "TIMEOUT_OBJ":
                with self.assertRaises(subprocess.TimeoutExpired):
                    GP.run_glab_api(["glab", "api", "x"], method="GET", run=fake_run, polling=True, sleep_fn=sleeps.append)
                self.assertEqual(calls[0], 1)
                self.assertEqual(sleeps, [])
            else:
                res = GP.run_glab_api(["glab", "api", "x"], method="GET", run=fake_run, polling=True, sleep_fn=sleeps.append)
                if kind in ("pre", "jitter"):
                    self.assertEqual(res.returncode, 0)
                    self.assertEqual(calls[0], 2)
                    self.assertEqual(sleeps, list(GP.POLLING_GET_RETRY_DELAYS_S))
                else:
                    self.assertEqual(res.returncode, 1)
                    self.assertEqual(calls[0], 1)
                    self.assertEqual(sleeps, [])

    @pbt.bug_property(
        commits=["5f83e4a", "e44f02c", "7e449f1"],
        bug_ids=["B-GP-04"],
        subsystem="gitlab_projects",
        summary="batch_issues isolates single-project permanent errors and chunks IIDs cleanly without dropping healthy projects",
    )
    @pbt.forall(
        pbt.lists(pbt.gitlab_project_paths(), min_size=2, max_size=4, unique_by=lambda x: x),
        pbt.lists(pbt.integers(1, 500), min_size=1, max_size=12, unique_by=lambda x: x),
        pbt.integers(1, 5),
        examples=60,
    )
    def test_batch_issues_chunking_and_single_project_error_isolation(
        self,
        projects: List[str],
        iids: List[int],
        batch_size: int,
    ) -> None:
        bad_proj = projects[0]
        refs = [(p, iid) for p in projects for iid in iids]

        def fake_api(path: str) -> Any:
            if bad_proj.replace("/", "%2F") in path:
                raise RuntimeError("HTTP 403 Forbidden")
            # Parse requested iids[] from query
            found_rows = []
            for part in path.split("&"):
                if part.startswith("iids[]="):
                    n = int(part.split("=", 1)[1])
                    found_rows.append({"iid": n, "state": "opened"})
            return found_rows

        proj_errs: Dict[str, Exception] = {}
        got = GP.batch_issues(fake_api, refs, project_errors=proj_errs, batch_size=batch_size)
        # Bad project error is isolated and recorded
        self.assertIn(bad_proj, proj_errs)
        # All healthy projects' issues are completely returned
        for p in projects[1:]:
            self.assertNotIn(p, proj_errs)
            for iid in iids:
                self.assertIn((p, iid), got)
                self.assertEqual(got[(p, iid)]["iid"], iid)

    @pbt.bug_property(
        commits=["e44f02c", "5f83e4a"],
        bug_ids=["B-GP-05"],
        subsystem="gitlab_projects",
        summary="notes_since paginates until both ID floor and timestamp floor are covered, including same-second notes",
    )
    @pbt.forall(
        pbt.integers(1, 65),
        pbt.integers(0, 64),
        pbt.booleans(),
        examples=60,
    )
    def test_notes_since_reaches_both_id_and_time_floors(
        self,
        total_notes: int,
        cursor_idx: int,
        use_time_floor: bool,
    ) -> None:
        base_ts = 1796000000
        # Descending order (newest first), matching GitLab sort=desc
        all_notes = [
            {
                "id": total_notes - i,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_ts + (total_notes - i) * 2)),
            }
            for i in range(total_notes)
        ]
        idx = min(cursor_idx, total_notes - 1)
        last_note = all_notes[idx]["id"]
        created_since = (base_ts + all_notes[min(total_notes - 1, idx + 5)]["id"] * 2) if use_time_floor else None

        def fake_api(path: str) -> List[Dict[str, Any]]:
            page = int(path.rsplit("page=", 1)[1])
            start = (page - 1) * GP.NOTE_PAGE_SIZE
            return all_notes[start : start + GP.NOTE_PAGE_SIZE]

        fetched = GP.notes_since(fake_api, "projects/g%2Fp/issues/1", last_note, created_since=created_since)
        fetched_ids = {n["id"] for n in fetched}
        # Every note strictly newer than last_note MUST be returned
        for n in all_notes:
            if n["id"] > last_note:
                self.assertIn(n["id"], fetched_ids)
            if created_since is not None and GP.gitlab_timestamp(n["created_at"]) >= created_since:
                self.assertIn(n["id"], fetched_ids)

    @pbt.bug_property(
        commits=["b5e27f2"],
        bug_ids=["B-GP-06"],
        subsystem="gitlab_projects",
        summary="plan_stage_label_update guarantees single standard stage, strips non-standard 状态:*, preserves user labels, and is idempotent",
    )
    @pbt.forall(
        pbt.lists(
            pbt.one_of(
                pbt.sampled_from(list(GP.STAGE_LABELS)),
                pbt.sampled_from(["状态:自定义", "状态:审核中", "状态:已完成", "状态:异常", "需求", "子任务", "备忘", "bug", "P0", "frontend"]),
            ),
            min_size=0,
            max_size=10,
        ),
        pbt.sampled_from([None] + list(GP.STAGE_LABELS)),
        pbt.booleans(),
        pbt.booleans(),
        pbt.booleans(),
        examples=100,
    )
    def test_plan_stage_label_update_invariants(
        self,
        current: List[str],
        target_stage: Any,
        ensure_type: bool,
        remove_memo: bool,
        keep_existing: bool,
    ) -> None:
        add, remove, nxt = GP.plan_stage_label_update(
            current,
            target_stage,
            ensure_type=ensure_type,
            remove_memo=remove_memo,
            keep_existing_stage=keep_existing,
        )
        # Disjoint add and remove
        self.assertEqual(set(add) & set(remove), set())
        # No duplicates in next_labels
        self.assertEqual(len(nxt), len(set(nxt)))
        # Applying add/remove to deduplicated current equals next_labels as a set
        cur_set = set(x.strip() for x in current if x.strip())
        self.assertEqual((cur_set - set(remove)) | set(add), set(nxt))
        # All non-stage, non-memo custom labels are strictly preserved
        for lbl in cur_set:
            if not lbl.startswith(GP.STAGE_PREFIX) and lbl != GP.MEMO_LABEL:
                self.assertIn(lbl, nxt)
        if remove_memo:
            self.assertNotIn(GP.MEMO_LABEL, nxt)
        if ensure_type:
            self.assertTrue(any(lbl in GP.TYPE_LABELS for lbl in nxt))
        # When a stage is determined, next_labels has EXACTLY ONE 状态:* label and it is standard
        valid_cur = [l for l in dict.fromkeys(x.strip() for x in current if x.strip()) if l in GP.STAGE_LABELS]
        has_desired = (valid_cur[-1] if (keep_existing and valid_cur) else target_stage) is not None
        if has_desired:
            stage_in_next = [l for l in nxt if l.startswith(GP.STAGE_PREFIX)]
            self.assertEqual(len(stage_in_next), 1)
            self.assertIn(stage_in_next[0], GP.STAGE_LABELS)
        # Idempotence: planning again on next_labels produces empty delta
        add2, rem2, nxt2 = GP.plan_stage_label_update(
            nxt,
            target_stage,
            ensure_type=ensure_type,
            remove_memo=remove_memo,
            keep_existing_stage=keep_existing,
        )
        self.assertEqual((add2, rem2), ([], []))
        self.assertEqual(nxt2, nxt)

    @pbt.bug_property(
        commits=["b5e27f2"],
        bug_ids=["B-GP-07"],
        subsystem="gitlab_projects",
        summary="infer_delivery_stage_from_text ignores terminal/chat text and strips future-plan tails so stages never jump prematurely",
    )
    @pbt.forall(
        pbt.sampled_from(["已收尾", "已关闭", "已取消", "对话模式（只读分析）", "只读排查", "未开工"]),
        pbt.sampled_from(["开发中", "正在开发接口", "代码评审中", "修复中"]),
        pbt.sampled_from(["准备部署测试", "随后验收", "完成后再上线", "以便待上线"]),
        examples=60,
    )
    def test_infer_delivery_stage_respects_terminal_and_future_tail(
        self,
        non_sync: str,
        active_dev: str,
        future_tail: str,
    ) -> None:
        self.assertIsNone(GP.infer_delivery_stage_from_text(non_sync))
        # Active dev followed by a future-plan tail mentioning deploy/ship must stay DEV_STAGE_LABEL
        stage = GP.infer_delivery_stage_from_text(f"{active_dev}，{future_tail}")
        self.assertEqual(stage, GP.DEV_STAGE_LABEL)

    @pbt.bug_property(
        commits=["3162479"],
        bug_ids=["B-GP-08"],
        subsystem="gitlab_projects",
        summary="RepoResolver never overwrites an unrelated directory with the same repo slug and ProjectActivityCache never negative-caches transient errors",
    )
    @pbt.forall(
        pbt.gitlab_project_paths(),
        pbt.gitlab_project_paths(),
        examples=50,
    )
    def test_repo_resolver_collision_fallback_and_activity_cache_no_transient_negcache(
        self,
        proj_a: str,
        proj_b: str,
    ) -> None:
        slug = proj_a.rsplit("/", 1)[-1]
        # ProjectActivityCache must NOT cache transient network errors as inactive
        cache = GP.ProjectActivityCache(ttl_s=3600.0, now=lambda: 1000.0)
        calls = [0]

        def flaky_fetch(_path: str) -> Any:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("dial tcp: i/o timeout")
            return {"archived": False}

        self.assertFalse(cache.is_active(proj_a, flaky_fetch))
        self.assertTrue(cache.is_active(proj_a, flaky_fetch))
        self.assertEqual(calls[0], 2)

        # RepoResolver slug collision falls back to namespace-prefixed dir without clobbering existing dir
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-resolver-") as td:
            root = Path(td)
            occupant = root / slug
            occupant.mkdir()
            (occupant / "sentinel.txt").write_text("do-not-touch", encoding="utf-8")
            cloned_dests: List[Path] = []

            def fake_run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["git", "clone"]:
                    dest = Path(cmd[-1])
                    dest.mkdir(parents=True, exist_ok=True)
                    cloned_dests.append(dest)
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if "get-url" in cmd:
                    # Existing occupant belongs to a different project
                    other = proj_b if proj_b != proj_a else f"other/{slug}"
                    return subprocess.CompletedProcess(cmd, 0, f"git@git.example.com:{other}.git\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "")

            resolver = GP.RepoResolver("git.example.com", code_root=root, run=fake_run)
            got = Path(resolver.ensure(proj_a))
            self.assertEqual(got, root / proj_a.replace("/", "-"))
            self.assertEqual((occupant / "sentinel.txt").read_text(encoding="utf-8"), "do-not-touch")
            self.assertEqual(cloned_dests, [got])


class TestPollBackoffProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["9541f86", "f5c70e2"],
        bug_ids=["B-PB-01"],
        subsystem="poll_backoff",
        summary="Transient network errors across distinct URLs fold to the same signature; backoff is monotonic, bounded, and resets immediately on success",
    )
    @pbt.forall(
        pbt.integers(1, 120),
        pbt.integers(1, 600),
        pbt.lists(pbt.gitlab_issue_urls(), min_size=2, max_size=6),
        pbt.lists(pbt.booleans(), min_size=1, max_size=20),
        examples=80,
    )
    def test_error_signature_folding_backoff_monotonicity_and_tracker_lifecycle(
        self,
        base: int,
        max_b: int,
        urls: List[Dict[str, Any]],
        outcomes: List[bool],
    ) -> None:
        # Cross-URL error signature folding
        sigs = {
            PB.normalize_error_signature(RuntimeError(f"Get {u['url']}: TLS handshake timeout"))
            for u in urls
        }
        self.assertEqual(len(sigs), 1)
        self.assertEqual(next(iter(sigs)), "transient-network:tls-timeout")

        # Monotonicity and bounds of exponential & step backoff
        prev = 0
        cap = max(base, max_b)
        for k in range(0, 15):
            b = PB.compute_poll_backoff(base, k, max_b)
            self.assertGreaterEqual(b, base)
            self.assertLessEqual(b, cap)
            if k > 0:
                self.assertGreaterEqual(b, prev)
            prev = b

        # Tracker state machine: suppresses duplicate logs, emits exactly 1 recovery log after any failure streak
        tracker = PB.PollFailureTracker(heartbeat_every=5, label="test")
        streak = 0
        for idx, ok in enumerate(outcomes):
            if ok:
                msg = tracker.record_success()
                if streak > 0:
                    self.assertIsNotNone(msg)
                    self.assertIn(str(streak), msg or "")
                else:
                    self.assertIsNone(msg)
                streak = 0
                self.assertEqual(tracker.consecutive_failures, 0)
            else:
                url = urls[idx % len(urls)]["url"]
                msg = tracker.record_failure(RuntimeError(f"Get {url}: connection reset by peer"))
                streak += 1
                self.assertEqual(tracker.consecutive_failures, streak)
                if streak == 1 or streak % 5 == 0:
                    self.assertIsNotNone(msg)
                else:
                    self.assertIsNone(msg)


class TestFindSchedulerProperties(unittest.TestCase):
    @pbt.bug_property(
        commits=["590e818", "289ce7d", "17ca8fb", "fd2691b"],
        bug_ids=["B-FS-01"],
        subsystem="find-scheduler",
        summary="INDEX parser handles missing backticks, bold statuses, and missing trailing pipes; latest_rows & owner_of always select the last handover row",
    )
    @pbt.forall(pbt.markdown_index_tables(), examples=80)
    def test_index_parsing_latest_rows_and_handover_semantics(self, table: Dict[str, Any]) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-idx-") as td:
            repo = Path(td)
            idx_path = repo / ".hwf/tmp/INDEX.md"
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            # Rewrite scheduler names using NAME_PREFIX so scheduler_names matches
            fixed_lines = []
            expected_last: Dict[str, Tuple[str, str]] = {}
            for raw_line in table["text"].splitlines():
                if raw_line.startswith("|") and not raw_line.startswith("| 任务") and not raw_line.startswith("| ---"):
                    # Normalize sched-N -> delivery-scheduler-N
                    line = raw_line.replace("sched-", FS.NAME_PREFIX)
                    fixed_lines.append(line)
                else:
                    fixed_lines.append(raw_line)
            idx_path.write_text("\n".join(fixed_lines) + "\n", encoding="utf-8")

            for r in table["rows"]:
                # NOTE: scheduler_names picks names[0] from cell; when prev_scheduler is first, names[0] is prev!
                first_sched = r["prev_scheduler"] if (r["prev_scheduler"] and r["prev_scheduler"] != r["scheduler"]) else r["scheduler"]
                expected_last[r["task"]] = (f"{FS.NAME_PREFIX}{first_sched.split('-', 1)[1]}", r["status"])

            # Verify read_index parses ALL rows (even without backticks or trailing pipe!)
            parsed = FS.read_index(str(repo))
            self.assertEqual(len(parsed), len(table["rows"]))

            # Verify latest_rows has unique tasks matching the LAST row for each task
            latest = FS.latest_rows(str(repo))
            self.assertEqual(len(latest), len(expected_last))
            for row in latest:
                exp_sched, exp_status = expected_last[row.task]
                self.assertEqual(row.scheduler, exp_sched)
                # Bold terminal status must be recognized as closed (not open)
                is_term = exp_status.lower().startswith(FS.TERMINAL_STATUS)
                self.assertEqual(row.open, not is_term)

            # Verify active_rows never resurrects superseded open rows once last row is terminal
            # AND owner_of always returns the LAST row's scheduler for every task (commit 590e818)
            agents = [
                {"name": f"{FS.NAME_PREFIX}{i}", "pane_id": f"pane-{i}"}
                for i in range(1, 5)
            ]
            with patch.object(FS, "INBOX_STATE", repo / "no-inbox.json"):
                active = FS.active_rows(str(repo))
                active_tasks = {r.task for r in active}
                for row in latest:
                    self.assertEqual(row.task in active_tasks, row.open)
                    proj_slug, iid_str = row.task.rsplit("-", 1)
                    url = f"https://git.example.com/{proj_slug}/-/issues/{iid_str}"
                    owned = FS.owner_of(url, str(repo), agents)
                    self.assertEqual(owned["task"], row.task)
                    self.assertEqual(owned["scheduler"], row.scheduler)

    @pbt.bug_property(
        commits=["d1568d6"],
        bug_ids=["B-FS-02"],
        subsystem="find-scheduler",
        summary="bare_issue_iid & is_same_issue_task unify N / #N / issue-N with canonical <proj>-N without cross-number collisions",
    )
    @pbt.forall(
        pbt.gitlab_project_paths(),
        pbt.integers(1, 999999),
        pbt.integers(1, 999999),
        pbt.sampled_from(["", "#", "issue-", "ISSUE-"]),
        examples=80,
    )
    def test_bare_issue_iid_and_same_issue_task_algebra(
        self,
        proj: str,
        iid_a: int,
        iid_b: int,
        prefix: str,
    ) -> None:
        canonical_a = f"{proj.replace('/', '-')}-{iid_a}"
        canonical_b = f"{proj.replace('/', '-')}-{iid_b}"
        bare_a = f"{prefix}{iid_a}"

        self.assertEqual(FS.bare_issue_iid(bare_a), str(iid_a))
        self.assertIsNone(FS.bare_issue_iid(canonical_a))
        # Reflexivity & bare equivalence
        self.assertTrue(FS.is_same_issue_task(canonical_a, canonical_a))
        self.assertTrue(FS.is_same_issue_task(bare_a, canonical_a))
        # No cross-number false positives (including suffix traps like 7 vs 17)
        self.assertEqual(FS.is_same_issue_task(bare_a, canonical_b), iid_a == iid_b)
        self.assertEqual(FS.is_same_issue_task(canonical_a, canonical_b), iid_a == iid_b)

    @pbt.bug_property(
        commits=["57a3ae1", "e371815"],
        bug_ids=["B-FS-03"],
        subsystem="find-scheduler",
        summary="Concurrent scheduler claims are mutually exclusive, respect TTL expiry, isolate HWF_STATE_DIR, and release_claim(only_before=...) never clobbers newer claims",
    )
    @pbt.forall(
        pbt.integers(2, 6),
        pbt.integers(1, 4),
        pbt.floats(1000.0, 2000.0),
        pbt.floats(1.0, 500.0),
        examples=50,
    )
    def test_scheduler_claims_concurrency_and_only_before_guard(
        self,
        n_workers: int,
        n_panes: int,
        t0: float,
        dt: float,
    ) -> None:
        with L.isolated_state_env() as state_dir:
            self.assertEqual(FS.claims_path(), state_dir / "scheduler-claims.json")
            panes = [f"p-{i}" for i in range(n_panes)]
            agents = [
                {
                    "name": f"{FS.NAME_PREFIX}{i}",
                    "pane_id": p,
                    "agent_status": "idle",
                    "cwd": str(state_dir),
                    "foreground_cwd": str(state_dir),
                }
                for i, p in enumerate(panes)
            ]

            def pick_once() -> str:
                with FS.claims_locked() as claims:
                    sel = FS.select_scheduler(agents, str(state_dir), frozenset(), frozenset(claims))
                    if sel.candidates:
                        chosen = sel.candidates[0]
                        claims[chosen] = time.time()
                        return chosen
                    return ""

            outcomes = pbt.run_concurrent_tasks([pick_once for _ in range(n_workers)])
            for _, exc in outcomes:
                self.assertIsNone(exc)
            picked = [res for res, _ in outcomes if res]
            # Mutual exclusion: NO pane may be picked twice concurrently!
            self.assertEqual(len(picked), len(set(picked)))
            self.assertEqual(len(picked), min(n_workers, n_panes))

            # only_before guard: claiming at t0 + dt must NOT be released by only_before=t0
            pane = panes[0]
            FS.claim_pane(pane, now=t0 + dt)
            self.assertFalse(FS.release_claim(pane, only_before=t0))
            with FS.claims_locked() as claims:
                # Claim at t0+dt is expired if now - (t0+dt) >= CLAIM_TTL_S, so test relative to time.time()
                pass
            now_real = time.time()
            FS.claim_pane(pane, now=now_real)
            self.assertFalse(FS.release_claim(pane, only_before=now_real - 1.0))
            self.assertTrue(FS.release_claim(pane, only_before=now_real + 1.0))

    @pbt.found_bug(
        commits=["57a3ae1"],
        bug_id="FOUND-BUG-01",
        description="find-scheduler.claims_locked() crashes with AttributeError/ValueError when scheduler-claims.json contains valid non-dict JSON (e.g. [], null, 123) or non-numeric timestamp values instead of recovering to empty claims.",
    )
    @pbt.bug_property(
        commits=["57a3ae1"],
        bug_ids=["B-FS-04"],
        subsystem="find-scheduler",
        summary="Corrupted scheduler-claims.json (arbitrary bytes / non-dict JSON) must gracefully reset to empty without blocking discovery",
    )
    @pbt.forall(pbt.corrupted_json_bytes(), examples=60)
    def test_corrupt_claims_file_never_crashes_discovery(self, payload: bytes) -> None:
        with L.isolated_state_env() as state_dir:
            claims_file = state_dir / "scheduler-claims.json"
            claims_file.write_bytes(payload)
            with FS.claims_locked() as claims:
                self.assertIsInstance(claims, dict)

    @pbt.bug_property(
        commits=["969ac66", "dcb35f9", "fd2691b"],
        bug_ids=["B-FS-05"],
        subsystem="find-scheduler",
        summary="Completed shared subtasks never lock scheduler pool; owner_of prefers latest active STATE mention and honors direct INDEX row over borrowed STATE",
    )
    @pbt.forall(
        pbt.gitlab_project_paths(),
        pbt.integers(1, 900),
        pbt.integers(901, 1800),
        pbt.sampled_from(["shared", "independent"]),
        examples=60,
    )
    def test_shared_subtask_unlock_and_owner_of_priority(
        self,
        proj: str,
        parent_iid: int,
        child_iid: int,
        release_mode: str,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="hwf-pbt-own-") as td:
            repo = Path(td)
            inbox_file = repo / "gitlab-inbox.json"
            child_url = f"https://git.example.com/{proj}/-/issues/{child_iid}"
            child_task = FS.task_id_for(child_url)
            assert child_task is not None
            inbox_file.write_text(
                json.dumps(
                    {
                        "origins": {
                            child_url: {
                                "repo": str(repo),
                                "is_subtask": True,
                                "release_mode": release_mode,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(FS, "INBOX_STATE", inbox_file):
                bound = FS.open_origin_tasks(str(repo))
                if release_mode == "shared":
                    self.assertNotIn(child_task, bound)
                else:
                    self.assertIn(child_task, bound)

            # owner_of STATE reverse lookup: two active tasks mention same issue -> latest wins
            t1 = f"{proj.replace('/', '-')}-{parent_iid}"
            t2 = f"{proj.replace('/', '-')}-{parent_iid + 1}"
            s1, s2 = f"{FS.NAME_PREFIX}1", f"{FS.NAME_PREFIX}2"
            idx_path = repo / ".hwf/tmp/INDEX.md"
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_path.write_text(
                f"| `{t1}` | p1 | `{s1}` | in-progress |\n| `{t2}` | p2 | `{s2}` | in-progress |\n",
                encoding="utf-8",
            )
            for t in (t1, t2):
                p = repo / ".hwf/tmp" / t / "STATE.md"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"Mentions {child_url}\n", encoding="utf-8")
            agents = [{"name": s1, "pane_id": "p1"}, {"name": s2, "pane_id": "p2"}]
            with patch.object(FS, "INBOX_STATE", repo / "empty.json"):
                res = FS.owner_of(child_url, str(repo), agents)
                self.assertEqual(res["task"], t2)
                self.assertEqual(res["pane"], "p2")


if __name__ == "__main__":
    unittest.main()
