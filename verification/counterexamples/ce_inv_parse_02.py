#!/usr/bin/env python3
"""Real-code counterexample for INV-PARSE-02:
find-scheduler.py:task_id_for() maps GitLab project paths using `project.replace('/', '-')`,
collapsing distinct projects/issues onto the IDENTICAL task_id:
  - group/foo-bar#1  -> 'group-foo-bar-1'
  - group/foo/bar#1  -> 'group-foo-bar-1'
  - group-foo/bar#1  -> 'group-foo-bar-1'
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
        fs = load_script("find-scheduler.py")
        u1 = "https://git.example.com/group/foo-bar/-/issues/1"
        u2 = "https://git.example.com/group/foo/bar/-/issues/1"
        u3 = "https://git.example.com/group-foo/bar/-/issues/1"
        t1, t2, t3 = fs.task_id_for(u1), fs.task_id_for(u2), fs.task_id_for(u3)
        assert t1 == t2 == t3 == "group-foo-bar-1", f"Expected 3-way collision, got {(t1, t2, t3)}"
        return (
            f"REPRODUCED [INV-PARSE-02]: 3 distinct GitLab issue URLs ({u1}, {u2}, {u3}) "
            f"all collided to identical task_id={t1!r}"
        )


if __name__ == "__main__":
    print(reproduce())
