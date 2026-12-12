#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-04:
task-record.py:_release_tip_commits() runs `git rev-list --no-merges -n 1 base..release`, inspecting
ONLY ONE single tip commit! Merging an unreviewed commit `C_unreviewed` together with an approved
newer commit `C_approved` onto `release-42` causes `_release_tip_commits` to return `[C_approved]`,
making `delivery_review_approval_problems()` return `[]` (PASS!) while `C_unreviewed` ships!
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import init_git_repo, isolated_env, load_script, run_git


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["repo"]
        init_git_repo(repo, branch="main")
        tr = load_script("task-record.py")

        # Branch 1: UNREVIEWED commit (older timestamp)
        run_git(repo, "checkout", "-b", "feat-unreviewed", "main")
        (repo / "unreviewed_secret.py").write_text("BACKDOOR = True\n", encoding="utf-8")
        run_git(repo, "add", "unreviewed_secret.py")
        os.environ["GIT_COMMITTER_DATE"] = "2026-12-01T10:00:00+0000"
        os.environ["GIT_AUTHOR_DATE"] = "2026-12-01T10:00:00+0000"
        run_git(repo, "commit", "-m", "feat: completely unreviewed code")
        c_unreviewed = run_git(repo, "rev-parse", "HEAD")

        # Branch 2: APPROVED commit (newer timestamp, independent from feat-unreviewed)
        run_git(repo, "checkout", "-b", "feat-approved", "main")
        (repo / "clean_feature.py").write_text("OK = True\n", encoding="utf-8")
        run_git(repo, "add", "clean_feature.py")
        os.environ["GIT_COMMITTER_DATE"] = "2026-12-02T10:00:00+0000"
        os.environ["GIT_AUTHOR_DATE"] = "2026-12-02T10:00:00+0000"
        run_git(repo, "commit", "-m", "feat: reviewed clean feature")
        c_approved = run_git(repo, "rev-parse", "HEAD")

        # Build release-42 merging BOTH feat-unreviewed and feat-approved!
        run_git(repo, "checkout", "-b", "release-42", "feat-unreviewed")
        os.environ["GIT_COMMITTER_DATE"] = "2026-12-03T10:00:00+0000"
        os.environ["GIT_AUTHOR_DATE"] = "2026-12-03T10:00:00+0000"
        run_git(repo, "merge", "--no-ff", "feat-approved", "-m", "Merge feat-approved into release-42")
        release_sha = run_git(repo, "rev-parse", "HEAD")
        os.environ.pop("GIT_COMMITTER_DATE", None)
        os.environ.pop("GIT_AUTHOR_DATE", None)

        # Confirm release-42 genuinely contains unreviewed_secret.py and BOTH commits!
        assert (repo / "unreviewed_secret.py").is_file()
        all_commits = run_git(repo, "rev-list", "--no-merges", "main..release-42").splitlines()
        assert c_unreviewed in all_commits and c_approved in all_commits and len(all_commits) == 2

        # Record ONLY c_approved in dev-review-loop summary
        task = "proj-42"
        issue_url = "https://git.example.com/group/proj/-/issues/42"
        summary_path = repo / ".hwf/tmp" / task / "loop-dev/summary/summary.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(
                {
                    "outcome": "approved",
                    "reason": "pass",
                    "final_sha": c_approved,
                    "review_rounds": 1,
                    "stage_tag": "dev",
                    "finished_at": time.time(),
                }
            ),
            encoding="utf-8",
        )
        (repo / ".hwf/tmp" / task / "STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n- 当前阶段：待交卷\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )

        # Real _release_tip_commits returns ONLY [c_approved], ignoring c_unreviewed!
        tips = tr._release_tip_commits(str(repo), release_sha)
        assert tips == [c_approved], f"Expected _release_tip_commits to see only [{c_approved}], got {tips}"

        # Real delivery_review_approval_problems() returns [] (PASS!) despite unreviewed commit in release-42!
        probs = tr.delivery_review_approval_problems(
            "已完成开发并汇总到 release-42。",
            repo=str(repo),
            task=task,
            issue_url=issue_url,
        )
        assert probs == [], f"Expected unreviewed commit to slip through ([]), got {probs}"

        return (
            f"REPRODUCED [INV-GATE-04]: release-42 contains 2 commits ({c_approved[:7]} approved + "
            f"{c_unreviewed[:7]} UNREVIEWED), _release_tip_commits returned only [{tips[0][:7]}], "
            f"and delivery_review_approval_problems() returned {probs} (PASS!)"
        )


if __name__ == "__main__":
    print(reproduce())
