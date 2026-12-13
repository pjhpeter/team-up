#!/usr/bin/env python3
"""Real-code counterexample for INV-CLEAN-01:
wrapup.py:task_worktrees() falsely claims OTHER active tasks' REAL git worktrees via two bugs:
1) _explicitly_listed_in_state() checks `tail in state_text` with NO path boundary:
   Task 99's STATE.md records its own worktree `myrepo/proj-99-dev`, and active Task 9's real
   worktree `myrepo/proj-9` satisfies `"myrepo/proj-9" in "myrepo/proj-99-dev"` == True!
2) `iid_token_re` matches ANY bounded number segment in a worktree directory name of the same repo:
   Closing Task 42 claims active Task 100's real worktree `myrepo/proj-100-fix-42-compat`!
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import init_git_repo, isolated_env, load_script, run_git


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["tmp"] / "myrepo"
        wt_root = env["wt_root"]
        init_git_repo(repo)
        wr = load_script("wrapup.py")

        wt_repo_dir = wt_root / "myrepo"
        wt_repo_dir.mkdir(parents=True, exist_ok=True)

        # Create 4 REAL git worktrees in isolated temp wt_root:
        wt_task9 = wt_repo_dir / "proj-9"                 # ACTIVE Task 9!
        wt_task99 = wt_repo_dir / "proj-99-dev"           # Closing Task 99
        wt_task42 = wt_repo_dir / "proj-42-dev"           # Closing Task 42
        wt_task100 = wt_repo_dir / "proj-100-fix-42-compat"  # ACTIVE Task 100!

        run_git(repo, "worktree", "add", "-b", "branch-9", str(wt_task9))
        run_git(repo, "worktree", "add", "-b", "branch-99", str(wt_task99))
        run_git(repo, "worktree", "add", "-b", "branch-42", str(wt_task42))
        run_git(repo, "worktree", "add", "-b", "branch-100", str(wt_task100))

        # Task 99's STATE.md records ONLY its own worktree path `myrepo/proj-99-dev`!
        state99 = repo / ".hwf/tmp/proj-99/STATE.md"
        state99.parent.mkdir(parents=True, exist_ok=True)
        state99.write_text(f"- 工作树：{wt_task99}\n", encoding="utf-8")

        # 1) Closing Task 99 calls task_worktrees("proj-99", main_repo=repo, iid="99")
        claimed_by_99 = [Path(w.path).resolve() for w in wr.task_worktrees("proj-99", main_repo=str(repo), iid="99")]
        assert wt_task9.resolve() in claimed_by_99, (
            f"Expected active Task 9 worktree {wt_task9} falsely claimed by Task 99 wrapup, got {claimed_by_99}"
        )

        # 2) Closing Task 42 calls task_worktrees("proj-42", main_repo=repo, iid="42")
        claimed_by_42 = [Path(w.path).resolve() for w in wr.task_worktrees("proj-42", main_repo=str(repo), iid="42")]
        assert wt_task100.resolve() in claimed_by_42, (
            f"Expected active Task 100 worktree {wt_task100} falsely claimed by Task 42 wrapup, got {claimed_by_42}"
        )

        return (
            "REPRODUCED [INV-CLEAN-01]: "
            f"(1) wrapup.task_worktrees('proj-99') falsely claimed ACTIVE Task 9's real worktree `myrepo/proj-9`; "
            f"(2) wrapup.task_worktrees('proj-42', iid='42') falsely claimed ACTIVE Task 100's real worktree `myrepo/proj-100-fix-42-compat`"
        )


if __name__ == "__main__":
    print(reproduce())
