#!/usr/bin/env python3
"""Real-code counterexample for INV-PARSE-01:
task-record.py:cell() only escapes \\r, \\n, and | — NOT Unicode line separators (\\u2028/\\u2029/\\x0b/\\x0c/\\x85).
find-scheduler.py:read_index() uses Python's str.splitlines(), which splits on ALL Unicode line boundaries!
Real impact:
  1) An issue title containing \\u2028 breaks its own INDEX.md row in two -> the task SILENTLY VANISHES from read_index()!
  2) Because the task vanishes from read_index(), find-scheduler sees 0 open tasks for that busy scheduler
     (double-booking / split-brain risk), AND index_add() allows duplicate writes for the same task!
  3) wrapup.write_index_status() fails with WrapupError("INDEX 里找不到 ...") -> task cannot be closed!
"""
from __future__ import annotations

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
        fs = load_script("find-scheduler.py")
        wr = load_script("wrapup.py")
        tr.scheduler_of = lambda s: tuple(part.strip() for part in str(s).split("/", 1))

        # 1) Register active task whose title contains Unicode LINE SEPARATOR (\u2028, common from Feishu/macOS copy-paste)
        tr.index_add(str(repo), "vanish-20", "修复按钮\u2028文案折行", "active", False, "delivery-scheduler-a / p1")

        # 2) read_index() completely misses vanish-20!
        rows = fs.read_index(str(repo))
        by_task = {r.task: r.status for r in rows}
        assert "vanish-20" not in by_task, f"Expected vanish-20 to vanish from read_index(), got {by_task}"

        # 3) Because read_index() misses it, scheduler looks IDLE (0 open tasks) & duplicate index_add succeeds!
        tr.index_add(str(repo), "vanish-20", "修复按钮\u2028文案折行", "active", False, "delivery-scheduler-a / p1")

        # 4) wrapup.write_index_status() fails with WrapupError("INDEX 里找不到 ...")
        wrapup_err = ""
        try:
            wr.write_index_status(str(repo), "vanish-20", "delivery-scheduler-a", "done")
        except wr.WrapupError as exc:
            wrapup_err = str(exc)
        assert "找不到" in wrapup_err, f"Expected WrapupError(找不到), got {wrapup_err!r}"

        # 5) All 5 Unicode line separators survive cell() and split lines under str.splitlines()
        surviving = [sep for sep in ("\u2028", "\u2029", "\x0b", "\x0c", "\x85") if len(tr.cell(f"a{sep}b").splitlines()) > 1]
        assert len(surviving) == 5

        return (
            f"REPRODUCED [INV-PARSE-01]: all {len(surviving)} Unicode line separators survived task-record.cell(); "
            f"active task `vanish-20` SILENTLY VANISHED from find-scheduler.read_index() (rows={rows}), "
            f"duplicate index_add bypassed dedup, and wrapup failed with WrapupError({wrapup_err!r})"
        )


if __name__ == "__main__":
    print(reproduce())
