#!/usr/bin/env python3
"""Real-code counterexample for INV-INBOX-01:
1) gitlab-inbox.py:poll_user_items() fetches only 1 page (per_page=100, newest-first) and advances
   user_todo_watermark = max(ids). When >100 todos arrive during downtime (e.g. IDs 1..120),
   todos 1..20 are skipped and watermark jumps to 120, PERMANENTLY losing todos 1..20!
2) gitlab-inbox.py:poll_followed_issue() caches `follow_processed[url] = updated_at` (1-second
   GitLab timestamp). A second comment arriving within the same second keeps the same `updated_at`
   and is permanently skipped!
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, List

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env():
        gi = load_script("gitlab-inbox.py")
        gi.save_state = lambda *_a, **_kw: None

        # Part 1: poll_user_items >100 todos watermark jump
        inbox = gi.Inbox.__new__(gi.Inbox)
        inbox.host = "git.example.com"
        inbox.me = "bot"
        inbox.allowed = {"alice"}
        inbox.ignored_actors = set()
        inbox.state = {
            "origins": {},
            "followed": {},
            "watched_issues": {},
            "user_todo_watermark": 0,
            "forwarded": [],
            "follow_processed": {},
        }
        inbox._user_token = lambda: "fake-token"
        inbox.is_project_allowed = lambda _p: True
        inbox.now = lambda: 1_700_000_000.0
        registered_iids: List[int] = []

        def fake_register(**kw: Any) -> None:
            registered_iids.append(kw["iid"])

        inbox.register_watched_issue = fake_register

        # Simulate 120 pending todos on GitLab (IDs 1..120). GitLab returns page 1 newest-first: IDs 120..21!
        all_todos = [
            {
                "id": tid,
                "action_name": "mentioned",
                "author": {"username": "alice"},
                "project": {"path_with_namespace": "group/proj"},
                "target": {
                    "iid": tid,
                    "project_id": 1,
                    "state": "opened",
                    "title": f"issue {tid}",
                    "web_url": f"https://git.example.com/group/proj/-/issues/{tid}",
                },
                "target_url": f"https://git.example.com/group/proj/-/issues/{tid}#note_{tid}",
                "body": "hi",
            }
            for tid in range(1, 121)
        ]

        def fake_poll_api_1(path: str, **_kw: Any) -> Any:
            if path.startswith("todos?"):
                # Page 1 newest-first, per_page=100 -> IDs 120..21 (omits 1..20!)
                return list(reversed(all_todos))[:100]
            return []

        inbox.poll_api = fake_poll_api_1
        inbox.poll_user_items()

        wm = inbox.state["user_todo_watermark"]
        lost_todos = [i for i in range(1, 21) if i not in registered_iids]
        assert wm == 120 and len(lost_todos) == 20, (
            f"Expected watermark=120 and 20 lost todos (1..20), got wm={wm}, lost={len(lost_todos)}"
        )

        # Part 2: poll_followed_issue same-second updated_at skip
        handled_note_ids: List[int] = []
        issue_url = "https://git.example.com/group/proj/-/issues/77"
        same_ts = "2026-12-12T10:00:00Z"
        issue_obj = {
            "project_id": 1,
            "iid": 77,
            "state": "opened",
            "labels": [],
            "updated_at": same_ts,
        }
        notes_on_server = [
            {"id": 501, "system": False, "author": {"username": "alice"}, "created_at": same_ts, "body": "msg 1"}
        ]

        inbox.poll_api = lambda _path, **_kw: list(notes_on_server)
        inbox.handle_note = lambda _u, _r, note, _w, **_kw: handled_note_ids.append(note["id"]) or True
        inbox.remember = lambda nid: inbox.state["forwarded"].append(nid)

        # Poll 1: receives note 501, records follow_processed[url] = same_ts
        assert inbox.poll_followed_issue(issue_url, "/tmp/repo", issue_obj, floor=0.0, project="group/proj")
        assert handled_note_ids == [501]

        # Another comment arrives within the SAME second (same updated_at string on GitLab!)
        notes_on_server.append(
            {"id": 502, "system": False, "author": {"username": "alice"}, "created_at": same_ts, "body": "msg 2"}
        )
        # Poll 2: short-circuits on L2293 `processed.get(url) == updated_at` and NEVER fetches note 502!
        assert inbox.poll_followed_issue(issue_url, "/tmp/repo", issue_obj, floor=0.0, project="group/proj")
        assert 502 not in handled_note_ids, f"Expected note 502 skipped due to same updated_at, got {handled_note_ids}"

        return (
            f"REPRODUCED [INV-INBOX-01]: "
            f"(1) poll_user_items jumped watermark to {wm}, permanently dropping todos 1..20 (count={len(lost_todos)}); "
            f"(2) poll_followed_issue skipped same-second note #502 (handled={handled_note_ids})"
        )


if __name__ == "__main__":
    print(reproduce())
