#!/usr/bin/env python3
"""Real-code counterexample for INV-TASK-03:
1) task-record.py:progress() releases progress.lock BEFORE network glab_api, then overwrites
   progress.json with stale record (only reloads latest when steps is None), losing concurrent
   gitlab-inbox.py child=101/state='done' updates.
2) gitlab-inbox.py:_save_progress_plan() falls back from missing upd_child=101 to title match,
   marking a brand-new reset batch step (same title, child=None, state='pending') as 'done'!
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import init_git_repo, isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["repo"]
        init_git_repo(repo)
        tr = load_script("task-record.py")
        gi = load_script("gitlab-inbox.py")

        task = "proj-55"
        issue_url = "https://git.example.com/group/proj/-/issues/55"
        prog_path = repo / ".hwf/tmp" / task / "progress.json"
        prog_path.parent.mkdir(parents=True, exist_ok=True)

        # Initial plan written by split_plan
        tr.split_plan(
            str(repo),
            task,
            issue_url,
            {
                "release_mode": "shared",
                "approved_by": f"{issue_url}#note_1",
                "steps": [
                    {"title": "实现缓存", "goal": "加缓存", "acceptance": ["单测通过"]},
                    {"title": "接入接口", "goal": "连接口", "acceptance": ["联调通过"], "blocked_by": [1]},
                ],
            },
            sync_issue=False,
        )

        # Part 1: During progress(steps=...) network glab_api call (lock already released!),
        # concurrent gitlab-inbox creates child=101 & marks merged_to_release=True on disk.
        stored_desc = [""]
        inbox_wrote = [False]

        def concurrent_inbox_during_glab(host, method, api, *fields, **kwargs):
            if not inbox_wrote[0]:
                inbox_wrote[0] = True
                cur = json.loads(prog_path.read_text(encoding="utf-8"))
                cur["steps"][0]["child"] = 101
                cur["steps"][0]["state"] = "done"
                cur["steps"][0]["merged_to_release"] = True
                prog_path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            if method == "PUT":
                for f in fields:
                    if isinstance(f, str) and f.startswith("description="):
                        stored_desc[0] = f[len("description="):]
                return {"description": stored_desc[0]}
            return {"description": stored_desc[0]}

        tr._WR.glab_api = concurrent_inbox_during_glab
        tr.progress(
            str(repo),
            task,
            issue_url,
            steps={"steps": [{"title": "实现缓存", "status": "进行中"}, {"title": "接入接口", "status": "未开始"}]},
        )
        after_prog = json.loads(prog_path.read_text(encoding="utf-8"))
        lost_child = after_prog["steps"][0].get("child")
        lost_state = after_prog["steps"][0].get("state")
        assert lost_child is None and lost_state != "done", (
            f"Expected lost update from progress() TOCTOU, got {after_prog['steps'][0]}"
        )

        # Part 2: _save_progress_plan stale title-fallback mis-marks a brand-new reset batch step!
        orig_plan = {
            "release_mode": "shared",
            "steps": [{"title": "实现缓存", "child": 101, "state": "running"}],
        }
        orig_raw = json.dumps(orig_plan, ensure_ascii=False, indent=2)
        # Meanwhile scheduler replaced progress.json with a NEW batch (--allow-reset-completed):
        # same title "实现缓存", but brand-new pending step with child=None!
        new_batch_plan = {
            "release_mode": "shared",
            "steps": [{"title": "实现缓存", "child": None, "state": "pending", "status": "未开始"}],
        }
        prog_path.write_text(json.dumps(new_batch_plan, ensure_ascii=False, indent=2), encoding="utf-8")

        inbox = gi.Inbox.__new__(gi.Inbox)
        saved = inbox._save_progress_plan(
            prog_path,
            orig_plan,
            orig_raw=orig_raw,
            step_updates=[
                {"kind": "mark_done", "step_index": 1, "child": 101, "title": "实现缓存", "merged_to_release": True}
            ],
        )
        corrupted_step = saved["steps"][0]
        assert corrupted_step["state"] == "done" and corrupted_step["child"] is None, (
            f"Expected title-fallback mis-marking on new batch step, got {corrupted_step}"
        )

        return (
            f"REPRODUCED [INV-TASK-03]: (1) progress() TOCTOU wiped concurrent child=101/done back to "
            f"child={lost_child}, state={lost_state!r}; "
            f"(2) _save_progress_plan marked brand-new child=None step as state={corrupted_step['state']!r} via title fallback"
        )


if __name__ == "__main__":
    print(reproduce())
