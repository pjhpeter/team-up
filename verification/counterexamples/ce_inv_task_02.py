#!/usr/bin/env python3
"""Real-code counterexample for INV-TASK-02:
split_plan() preserves old state=='done' by writing step['status'] = '已完成' (task-record.py:1666),
which immediately crashes render_steps() (task-record.py:1733) with RecordError when
merged_to_release/commits is empty (e.g. child closed via manual done without commits).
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

        # Create initial split plan (sync_issue=False so no network calls)
        task = "proj-42"
        issue_url = "https://git.example.com/group/proj/-/issues/42"
        plan1 = {
            "release_mode": "shared",
            "approved_by": "https://git.example.com/group/proj/-/issues/42#note_1",
            "steps": [
                {"title": "后端接口", "goal": "实现接口", "acceptance": ["单测通过"]},
                {"title": "前端页面", "goal": "联调页面", "acceptance": ["页面渲染"], "blocked_by": [1]},
            ],
        }
        tr.split_plan(str(repo), task, issue_url, plan1, sync_issue=False)

        # Simulate step 1 marked done in progress.json (no merged_to_release/commits recorded yet)
        prog_path = repo / ".hwf/tmp" / task / "progress.json"
        prog = json.loads(prog_path.read_text(encoding="utf-8"))
        prog["steps"][0]["state"] = "done"
        prog["steps"][0]["child"] = 101
        prog_path.write_text(json.dumps(prog, ensure_ascii=False, indent=2), encoding="utf-8")

        # Now call split_plan again to add a 3rd step with sync_issue=True (stub _WR.glab_api only)
        tr._WR.glab_api = lambda *a, **kw: {"description": ""}
        plan2 = {
            "release_mode": "shared",
            "approved_by": "https://git.example.com/group/proj/-/issues/42#note_1",
            "steps": [
                {"title": "后端接口", "goal": "实现接口", "acceptance": ["单测通过"]},
                {"title": "前端页面", "goal": "联调页面", "acceptance": ["页面渲染"], "blocked_by": [1]},
                {"title": "补强监控", "goal": "加指标", "acceptance": ["指标上报"], "blocked_by": [2]},
            ],
        }
        crashed = False
        err_msg = ""
        try:
            tr.split_plan(str(repo), task, issue_url, plan2, sync_issue=True)
        except tr.RecordError as exc:
            crashed = True
            err_msg = str(exc)

        assert crashed and "已完成" in err_msg, f"Expected RecordError mentioning 已完成, got crashed={crashed}, msg={err_msg!r}"
        return f"REPRODUCED [INV-TASK-02]: split_plan(sync_issue=True) crashed on its own status='已完成' -> RecordError({err_msg!r})"


if __name__ == "__main__":
    print(reproduce())
