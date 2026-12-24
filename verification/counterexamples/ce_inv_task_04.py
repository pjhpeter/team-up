#!/usr/bin/env python3
"""Real-code counterexample for INV-TASK-04:
gitlab-inbox.py:_step_merged_in_gitlab() uses substring matching `any(tok in src ...)` without a
trailing non-digit boundary. Merging `issue-123-fix` falsely matches child_iid=12 (`"issue-12" in "issue-123-fix"`),
marking subtask #12 as merged/done and prematurely unlocking dependent steps!
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env():
        gi = load_script("gitlab-inbox.py")
        inbox = gi.Inbox.__new__(gi.Inbox)
        inbox.host = "git.example.com"

        # Fake GitLab merged MR list containing ONLY an unrelated MR from issue #123
        fake_mrs = [
            {
                "iid": 900,
                "source_branch": "issue-123-unrelated-fix",
                "target_branch": "release-50",
                "title": "fix: unrelated work for #123",
                "description": "closes #123",
                "state": "merged",
            }
        ]
        inbox.api = lambda *_a, **_kw: fake_mrs

        # Step belongs to child_iid=12, which has NOT merged any MR!
        step_12 = {"title": "子任务12", "child": 12, "merged_to_release": False, "commits": []}
        merged = inbox._step_merged_in_gitlab(
            {"iid": 50, "project": "group/proj"},
            {"release_mode": "shared"},
            step_12,
            {},
        )
        assert merged is True, "Expected substring collision: child_iid=12 falsely matched issue-123-unrelated-fix"
        return (
            "REPRODUCED [INV-TASK-04]: _step_merged_in_gitlab(child=12) returned True on merged MR "
            "source_branch='issue-123-unrelated-fix' (no trailing non-digit boundary)"
        )


if __name__ == "__main__":
    print(reproduce())
