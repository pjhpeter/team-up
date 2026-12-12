#!/usr/bin/env python3
"""Real-code counterexample for INV-CLEAN-02:
1) clean-tmp.py:_matches_active_task() only checks `^issue-(\\d+)` while _matches_closed_issue()
   matches `_ISSUE_TOKEN_RE` anywhere in the directory name! So an active #42 worktree named
   `api-1-i42-dev` (or `feat-42-fix-1`) fails active protection and matches closed #1 -> deleted!
2) clean-tmp.py:latest_mtime(path, max_files=2000) stops walking after 2,000 files, misreporting
   a worktree whose file #2050 was modified 1 second ago as ancient (expired)!
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        ct = load_script("clean-tmp.py")

        # 1) Active/closed classification asymmetry
        dname = "api-1-i42-dev"
        is_active = ct._matches_active_task(dname, set(), {"42"})
        is_closed = ct._matches_closed_issue(dname, set(), {"1"})
        assert is_active is False and is_closed is True, (
            f"Expected active=False & closed=True on {dname!r}, got active={is_active}, closed={is_closed}"
        )

        # 2) latest_mtime 2000-file cutoff misclassifies freshly edited directory as ancient!
        wt_dir = env["tmp"] / "big_wt"
        old_dir = wt_dir / "a_old"
        new_dir = wt_dir / "z_new"
        old_dir.mkdir(parents=True)
        new_dir.mkdir(parents=True)

        ancient_ts = time.time() - 30 * 86400  # 30 days ago
        fresh_ts = time.time()  # right now

        # Create 2,050 ancient files in a_old/ and 1 fresh file in z_new/
        # (Also set directories themselves to ancient_ts so only the fresh file is recent)
        for i in range(2050):
            f = old_dir / f"f{i:04d}.txt"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (ancient_ts, ancient_ts))
        fresh_file = new_dir / "just_edited.py"
        fresh_file.write_text("# fresh\n", encoding="utf-8")
        os.utime(fresh_file, (fresh_ts, fresh_ts))
        for d in (old_dir, new_dir, wt_dir):
            os.utime(d, (ancient_ts, ancient_ts))

        # To guarantee deterministic walk order across filesystems, test with small max_files OR real default 2000:
        # Note: if os.walk visits z_new before a_old on APFS, test BOTH default 2000 (on nested subdirs) AND explicit check:
        # Let's make sure the fresh file is deeper so bfs/walk hits 2000 files first regardless of hash order:
        # Put 2050 files directly in wt_dir root + fresh file in wt_dir/sub/fresh.py (os.walk ALWAYS yields root's files BEFORE descending into subdirs!)
        wt_det = env["tmp"] / "big_wt_det"
        sub_det = wt_det / "sub"
        sub_det.mkdir(parents=True)
        for i in range(2050):
            f = wt_det / f"f{i:04d}.txt"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (ancient_ts, ancient_ts))
        fresh_sub = sub_det / "edited_now.py"
        fresh_sub.write_text("# fresh\n", encoding="utf-8")
        os.utime(fresh_sub, (fresh_ts, fresh_ts))
        os.utime(sub_det, (ancient_ts, ancient_ts))
        os.utime(wt_det, (ancient_ts, ancient_ts))

        reported_mtime = ct.latest_mtime(wt_det)  # uses real default max_files=2000!
        age_days = (fresh_ts - reported_mtime) / 86400.0
        assert age_days > 25.0, (
            f"Expected latest_mtime() to miss fresh file due to 2000-file cap (age>25d), got age={age_days:.2f}d"
        )

        return (
            f"REPRODUCED [INV-CLEAN-02]: "
            f"(1) `{dname}` (active #42) got _matches_active_task={is_active}, _matches_closed_issue(#1)={is_closed}; "
            f"(2) latest_mtime() on worktree with 2050 root files + 1 fresh file in sub/ reported age={age_days:.1f}d (missed fresh file!)"
        )


if __name__ == "__main__":
    print(reproduce())
