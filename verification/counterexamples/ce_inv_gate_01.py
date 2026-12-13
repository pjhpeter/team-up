#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-01:
A single Stage-1 `arch` row in role-ledger.jsonl (written BEFORE coding to draft the acceptance card)
combined with ZERO code-review runs and ZERO review files simultaneously passes ALL THREE hard gates:
  1) independence_problems()            -> []  (PASS!)
  2) delivery_review_approval_problems() -> [] (PASS!)
  3) release_review_approval_problems()  -> [] (PASS!)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import init_git_repo, isolated_env, load_script, run_git


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["repo"]
        state_dir = env["state_dir"]
        init_git_repo(repo)
        # Create a real feature commit on release-42 with ZERO code review!
        run_git(repo, "checkout", "-b", "release-42")
        (repo / "app.py").write_text("def danger(): return 42\n", encoding="utf-8")
        run_git(repo, "add", "app.py")
        run_git(repo, "commit", "-m", "feat: unreviewed code")
        unreviewed_sha = run_git(repo, "rev-parse", "HEAD")

        tr = load_script("task-record.py")
        task = "proj-42"
        issue_url = "https://git.example.com/group/proj/-/issues/42"
        task_dir = repo / ".hwf/tmp" / task
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n"
            "- 当前阶段：待交卷\n"
            "<!-- /hwf:top -->\n",
            encoding="utf-8",
        )

        # Write realistic role-ledger.jsonl: Stage-1 arch BEFORE dev, dev wrote code, test ran, ZERO code-review!
        ledger = state_dir / "role-ledger.jsonl"
        entries = [
            {"ts": 1000, "issue": "#42", "task": task, "role": "arch", "profile": "arch", "member": "arch-1", "pane": "p1"},
            {"ts": 2000, "issue": "#42", "task": task, "role": "dev", "profile": "dev", "member": "dev-1", "pane": "p2"},
            {"ts": 3000, "issue": "#42", "task": task, "role": "test", "profile": "test", "member": "test-1", "pane": "p3"},
        ]
        ledger.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        delivery_body = (
            "已完成开发与自测，准备合并上线。\n\n"
            "| 编号 | 验收点 | 证据 |\n"
            "| --- | --- | --- |\n"
            "| AC1 | 功能正常 | 单测通过 |\n"
        )

        # Gate 1: independence_problems -> [] (Stage-1 arch counted as REVIEW_ROLES with no ts ordering!)
        p1 = tr.independence_problems(delivery_body, kind="delivery-done", repo=str(repo), task=task, issue_url=issue_url)
        # Gate 2: delivery_review_approval_problems -> [] (0 summaries and 0 manual records -> empty pass!)
        p2 = tr.delivery_review_approval_problems(delivery_body, repo=str(repo), task=task, issue_url=issue_url)
        # Gate 3: release_review_approval_problems -> [] (0 summaries and 0 manual records -> empty pass!)
        p3 = tr.release_review_approval_problems(
            str(repo), "release-42", [unreviewed_sha], task=task, task_dir=task_dir
        )

        assert p1 == [], f"Expected Gate 1 bypassed ([]), got {p1}"
        assert p2 == [], f"Expected Gate 2 bypassed ([]), got {p2}"
        assert p3 == [], f"Expected Gate 3 bypassed ([]), got {p3}"

        return (
            f"REPRODUCED [INV-GATE-01]: with 0 code-reviews and unreviewed commit {unreviewed_sha[:7]}, "
            f"Stage-1 arch ledger bypassed ALL 3 gates: independence={p1}, delivery_review={p2}, release_review={p3}"
        )


if __name__ == "__main__":
    print(reproduce())
