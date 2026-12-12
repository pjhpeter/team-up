#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-02:
1) _load_task_role_ledger() matches role-ledger.jsonl purely by bare `#iid` with NO repo/project check!
   Repo A's `#10` code-review & test records satisfy Repo B's `#10` independence_problems() gate!
2) _has_trusted_manual_reviewer() returns True whenever the ledger has zero rows for the task!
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
        repo_b = env["tmp"] / "repo_b"
        init_git_repo(repo_b)
        state_dir = env["state_dir"]
        tr = load_script("task-record.py")

        task_b = "proj-b-10"
        issue_url_b = "https://git.example.com/group/proj-b/-/issues/10"
        (repo_b / ".hwf/tmp" / task_b).mkdir(parents=True, exist_ok=True)
        (repo_b / ".hwf/tmp" / task_b / "STATE.md").write_text(
            "<!-- hwf:top 本段只由 task-record.py 改 -->\n- 当前阶段：待交卷\n<!-- /hwf:top -->\n",
            encoding="utf-8",
        )

        # Ledger contains ONLY Repo A's #10 code-review & test records (different repo & task name!)
        ledger = state_dir / "role-ledger.jsonl"
        entries = [
            {"ts": 1000, "issue": "#10", "task": "proj-a-10", "repo": "/tmp/repo_a", "role": "code-review", "profile": "code-review", "member": "cr-a", "pane": "pa1"},
            {"ts": 1100, "issue": "#10", "task": "proj-a-10", "repo": "/tmp/repo_a", "role": "test", "profile": "test", "member": "test-a", "pane": "pa2"},
            # Repo B only ran dev (ZERO code-review, ZERO test!)
            {"ts": 2000, "issue": "#10", "task": task_b, "repo": str(repo_b), "role": "dev", "profile": "dev", "member": "dev-b", "pane": "pb1"},
        ]
        ledger.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        loaded = tr._load_task_role_ledger(str(repo_b), task_b, issue_url_b)
        leaked_roles = [r["role"] for r in loaded if r.get("task") == "proj-a-10"]
        assert "code-review" in leaked_roles and "test" in leaked_roles, f"Expected cross-repo leak, got {loaded}"

        probs = tr.independence_problems(
            "已完成开发，准备交卷。",
            kind="delivery-done",
            repo=str(repo_b),
            task=task_b,
            issue_url=issue_url_b,
        )
        assert probs == [], f"Expected Repo B #10 to falsely pass via Repo A #10 ledger, got {probs}"

        # Sub-violation 2: empty ledger makes _has_trusted_manual_reviewer() return True!
        ledger.unlink()
        trusted_on_empty = tr._has_trusted_manual_reviewer(str(repo_b), "proj-b-999", "https://git.example.com/group/proj-b/-/issues/999", "release-999")
        assert trusted_on_empty is True, f"Expected True on empty ledger, got {trusted_on_empty}"

        return (
            f"REPRODUCED [INV-GATE-02]: (1) Repo A #10 roles {leaked_roles} leaked into Repo B #10 and passed "
            f"independence_problems()={probs}; (2) _has_trusted_manual_reviewer() returned {trusted_on_empty} on empty ledger"
        )


if __name__ == "__main__":
    print(reproduce())
