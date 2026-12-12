#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-06:
End-to-end capture + restore via real scripts/test-evidence.py violates snapshot bijection:
1) `git rm deleted_file.py` (staged deletion) removes the path from BOTH index and working tree;
   `scan_manifest()` uses `git ls-files --cached --others --exclude-standard` so `deleted_file.py`
   is omitted from source.json (no kind='deleted'). `restore_snapshot()` unpacks `git archive HEAD`
   and RESURRECTS `deleted_file.py`!
2) Replacing a tracked directory `pkg/` with an untracked regular file `pkg` crashes
   `restore_snapshot()` on `victim.unlink()` (IsADirectoryError/PermissionError)!
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import SCRIPTS_DIR, init_git_repo, isolated_env, load_script, run_git


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["repo"]
        init_git_repo(repo)
        (repo / "keep.py").write_text("X = 1\n", encoding="utf-8")
        (repo / "deleted_file.py").write_text("OLD_BUG = True\n", encoding="utf-8")
        (repo / "pkg").mkdir()
        (repo / "pkg/mod.py").write_text("Y = 2\n", encoding="utf-8")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "feat: add files")

        te = load_script("test-evidence.py")
        te_cli = str(SCRIPTS_DIR / "test-evidence.py")

        # 1) Staged deletion (`git rm deleted_file.py`) + REAL end-to-end test-evidence.py capture
        run_git(repo, "rm", "deleted_file.py")
        assert not (repo / "deleted_file.py").exists()

        ev_dir = env["tmp"] / "evidence"
        proc = subprocess.run(
            [sys.executable, te_cli, "--repo", str(repo), "--out", str(ev_dir), "--case", "c1", "--phase", "green", "--", "true"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0

        restored_dir = env["tmp"] / "restored"
        te.restore_snapshot(ev_dir, restored_dir)
        resurrected = (restored_dir / "deleted_file.py").is_file()
        assert resurrected, "Expected deleted_file.py to resurrect in restored snapshot"

        # 2) Tracked directory replaced by a regular file + REAL end-to-end capture & restore
        run_git(repo, "rm", "-r", "pkg")
        (repo / "pkg").write_text("now I am a file\n", encoding="utf-8")
        ev_dir2 = env["tmp"] / "evidence2"
        subprocess.run(
            [sys.executable, te_cli, "--repo", str(repo), "--out", str(ev_dir2), "--case", "c2", "--phase", "green", "--", "true"],
            capture_output=True,
            text=True,
            check=True,
        )
        restored_dir2 = env["tmp"] / "restored2"
        crashed_type = ""
        try:
            te.restore_snapshot(ev_dir2, restored_dir2)
        except OSError as exc:
            crashed_type = type(exc).__name__
        assert crashed_type in ("IsADirectoryError", "PermissionError", "OSError"), (
            f"Expected OSError replacing tracked dir with file, got {crashed_type!r}"
        )

        return (
            f"REPRODUCED [INV-GATE-06]: "
            f"(1) end-to-end test-evidence.py capture+restore RESURRECTED git-rm'd deleted_file.py; "
            f"(2) replacing tracked dir `pkg/` with regular file crashed restore_snapshot with {crashed_type}"
        )


if __name__ == "__main__":
    print(reproduce())
