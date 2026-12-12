#!/usr/bin/env python3
"""Real-code counterexample for INV-GUARD-02:
Both scripts/agy-scheduler-guard.py:207 and omp-extensions/hwf-scheduler-record-guard.ts:58
allow ANY shell command containing the raw substring 'task-record.py' or 'wrapup.py', letting
forbidden commands (glab issue note, direct INDEX.md mutation, bare hc wait) bypass completely!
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
        ag = load_script("agy-scheduler-guard.py")

        forbidden = [
            "glab issue note 42 -m 'bypass review gate'",
            "sed -i '' 's/active/done/' .hwf/tmp/INDEX.md",
            "hc wait pane-dev-1",
        ]
        bypassed = []
        for cmd in forbidden:
            # Baseline: without suffix, agy guard DOES block the command
            blocked = ag.pre_tool_violation("run_command", {"CommandLine": cmd})
            assert blocked is not None, f"Baseline expected block on {cmd!r}"
            # With `# task-record.py` comment appended, guard returns None (ALLOWED!)
            bypass_cmd = f"{cmd} # task-record.py"
            res = ag.pre_tool_violation("run_command", {"CommandLine": bypass_cmd})
            assert res is None, f"Expected bypass to return None for {bypass_cmd!r}, got {res!r}"
            bypassed.append(bypass_cmd)

        # Also verify the identical substring bypass exists in omp-extensions/hwf-scheduler-record-guard.ts
        omp_guard = (REPO_ROOT / "omp-extensions/hwf-scheduler-record-guard.ts").read_text(encoding="utf-8")
        assert 'command.includes("task-record.py") || command.includes("wrapup.py")' in omp_guard

        return (
            f"REPRODUCED [INV-GUARD-02]: all {len(bypassed)} forbidden shell commands bypassed "
            "agy-scheduler-guard.pre_tool_violation via trailing '# task-record.py', and identical "
            "command.includes('task-record.py') bypass confirmed in omp-extensions/hwf-scheduler-record-guard.ts"
        )


if __name__ == "__main__":
    print(reproduce())
