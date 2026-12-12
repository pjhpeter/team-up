#!/usr/bin/env python3
"""Real-code counterexample for INV-GUARD-01:
agy-scheduler-guard.py's silent-stall guard (find_silent_stall) is 100% dead code on REAL
task-record.py INDEX.md and STATE.md output due to a triple contract mismatch:
  1) parse_index_last_rows() strips outer `|` -> 4 cells, then rejects `len(cells) < 5` (drops every row!)
  2) Even if 5 cells existed, cells[3] is "`delivery-scheduler-a` / `p1`" != "delivery-scheduler-a"
  3) TOP_OPEN="<!-- hwf-state-top -->" != task-record.py's "<!-- hwf:top 本段只由 task-record.py 改 -->"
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
        ag = load_script("agy-scheduler-guard.py")

        # Produce REAL INDEX.md and STATE.md using task-record.py!
        tr.scheduler_of = lambda s: tuple(part.strip() for part in str(s).split("/", 1))
        tr.index_add(str(repo), "proj-88", "修复支付超时", "active", False, "delivery-scheduler-a / pane-sched")
        tr.state_set(str(repo), "proj-88", "当前阶段", "开发中")
        tr.state_set(str(repo), "proj-88", "待用户事项", "无")

        index_text = (repo / ".hwf/tmp/INDEX.md").read_text(encoding="utf-8")
        state_text = (repo / ".hwf/tmp/proj-88/STATE.md").read_text(encoding="utf-8")

        # Sub-violation 1: parse_index_last_rows drops the real 4-column INDEX row!
        parsed_rows = ag.parse_index_last_rows(index_text)
        assert parsed_rows == [], f"Expected parse_index_last_rows to drop all real rows, got {parsed_rows}"

        # Sub-violation 2: parse_state_top returns {} on real task-record STATE.md!
        parsed_top = ag.parse_state_top(state_text)
        assert parsed_top == {}, f"Expected parse_state_top to return empty dict on real STATE.md, got {parsed_top}"

        # Sub-violation 3: find_silent_stall returns None on a genuinely silently stalled scheduler!
        stall = ag.find_silent_stall(
            fully_idle=True,
            agents=[{"name": "delivery-scheduler-a", "pane_id": "pane-sched", "agent_status": "idle"}],
            self_pane="pane-sched",
            registry={},
            self_scheduler="delivery-scheduler-a",
            repo_dir=str(repo),
            read_file=lambda p: Path(p).read_text(encoding="utf-8") if Path(p).is_file() else "",
        )
        assert stall is None, f"Expected find_silent_stall to return None (dead code), got {stall!r}"

        return (
            "REPRODUCED [INV-GUARD-01]: on real task-record.py INDEX.md + STATE.md, "
            f"parse_index_last_rows()={parsed_rows}, parse_state_top()={parsed_top}, find_silent_stall()={stall!r}"
        )


if __name__ == "__main__":
    print(reproduce())
