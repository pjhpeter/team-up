#!/usr/bin/env python3
"""Real-code counterexample for INV-TASK-01:
Cross-module schema UNSAT for progress.json step['commits'].
- task-record.py:render_steps() requires list[dict] with c['sha'] (crashes on list[str]).
- gitlab-inbox.py:_step_merged_in_gitlab() stringifies each item with str(c) and passes
  "{'project': ..., 'sha': ...}" verbatim as a GitLab merge_base ref!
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
        tr = load_script("task-record.py")
        gi = load_script("gitlab-inbox.py")

        # Case A: Schema required by task-record.py (list[dict]) breaks gitlab-inbox.py!
        sha40 = "a" * 40
        dict_commits = [{"project": "group/proj", "sha": sha40}]
        tr._WR.glab_api = lambda *a, **kw: {"id": sha40}
        rendered = tr.render_steps(
            "git.example.com",
            "release-10",
            [{"title": "step1", "status": "进行中", "commits": dict_commits, "merged_to_release": False}],
        )
        assert any("已在 release-10" in line for line in rendered)

        inbox = gi.Inbox.__new__(gi.Inbox)
        inbox.host = "git.example.com"
        seen_commits: List[str] = []

        def fake_commit_in_branch(project_id: Any, commit: str, target_branch: str) -> bool:
            seen_commits.append(commit)
            return False

        inbox._gitlab_commit_in_branch = fake_commit_in_branch
        inbox.api = lambda *_a, **_kw: []

        merged = inbox._step_merged_in_gitlab(
            {"iid": 10, "project": "group/proj"},
            {"release_mode": "shared"},
            {"title": "step1", "child": None, "commits": dict_commits, "merged_to_release": False},
            {},
        )
        assert not merged
        assert len(seen_commits) == 1
        assert seen_commits[0].startswith("{"), f"Expected dict repr passed as git ref, got {seen_commits[0]!r}"

        # Case B: Schema expected by gitlab-inbox.py (list[str]) crashes task-record.py:render_steps!
        str_commits = [sha40]
        crashed = False
        err_msg = ""
        try:
            tr.render_steps(
                "git.example.com",
                "release-10",
                [{"title": "step1", "status": "进行中", "commits": str_commits, "merged_to_release": False}],
            )
        except TypeError as exc:
            crashed = True
            err_msg = str(exc)
        assert crashed, "Expected TypeError when passing list[str] commits to task-record.render_steps"

        return (
            f"REPRODUCED [INV-TASK-01]: dict commits passed verbatim as git ref {seen_commits[0]!r} to merge_base; "
            f"str commits crashed task-record.render_steps with TypeError({err_msg!r})"
        )


if __name__ == "__main__":
    print(reproduce())
