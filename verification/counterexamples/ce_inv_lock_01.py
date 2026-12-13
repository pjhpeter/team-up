#!/usr/bin/env python3
"""Real-code counterexample for INV-LOCK-01:
1) ActiveWorkGuard.cleanup() unlinks the lock file BEFORE calling _record_cooldown()
   (active_locks.py:189-194), creating a race window where has_live_active_lock() returns None!
2) Malformed non-int pid in active-loops/*.json crashes has_live_active_lock() with unhandled
   ValueError (active_locks.py:243 is outside try/except), DoSing checks for all schedulers!
3) _pid_alive(pid) checks ONLY os.kill(pid, 0) without start_time/cmdline -> PID reuse by an
   unrelated live process permanently locks out auto-clear!
4) find_live_waiter_process() breaks on python option argument `ignore` in
   `python3 -W ignore scripts/member-wait.py --task t1`, missing a live waiter!
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        al = load_script("active_locks.py")
        state_dir = env["state_dir"]

        # 1) Unlink-before-cooldown TOCTOU gap: probe has_live_active_lock INSIDE _record_cooldown
        #    (exact moment AFTER L190 path.unlink() and BEFORE L214 _atomic_write_json(marker))!
        observed_gap = []
        guard = al.ActiveWorkGuard(
            kind="dev-review-loop",
            scheduler="sched-a",
            pane_id="pane-1",
            task="proj-10",
            install_signal_handlers=False,
        )
        guard.__enter__()
        assert al.has_live_active_lock("sched-a", "pane-1", task="proj-10", state_root=state_dir) is not None

        orig_record = guard._record_cooldown

        def probe_during_handoff() -> None:
            # At this point L190 ALREADY unlinked the lock file, and cooldown file does NOT exist yet!
            res = al.has_live_active_lock("sched-a", "pane-1", task="proj-10", state_root=state_dir)
            observed_gap.append(res)
            orig_record()

        guard._record_cooldown = probe_during_handoff
        guard.cleanup()
        assert observed_gap == [None], f"Expected TOCTOU gap (None) before cooldown write, got {observed_gap}"

        # Clean cooldown for next sub-checks
        for f in al.cooldown_dir(state_dir).glob("*.json"):
            f.unlink()

        # 2) PID reuse permanent deadlock: lock owned by an unrelated live PID (current process)
        #    with fake started_at from 30 days ago and non-member-wait cmdline still blocks forever!
        loop_dir = al.active_loops_dir(state_dir)
        loop_dir.mkdir(parents=True, exist_ok=True)
        reused_lock = loop_dir / "dev-review-loop-sched-a-reused.json"
        reused_lock.write_text(
            json.dumps(
                {
                    "kind": "dev-review-loop",
                    "scheduler": "sched-a",
                    "pane_id": "pane-1",
                    "pid": os.getpid(),  # unrelated live process reusing an old PID
                    "task": "ancient-task",
                    "started_at": 1.0,  # epoch 1970 (ancient!)
                }
            ),
            encoding="utf-8",
        )
        pid_reuse_reason = al.has_live_active_lock("sched-a", "pane-1", state_root=state_dir)
        assert pid_reuse_reason is not None and f"pid={os.getpid()}" in pid_reuse_reason
        reused_lock.unlink()

        # 3) Malformed non-int pid crashes has_live_active_lock() instead of skipping corrupt file
        bad_lock = loop_dir / "corrupt.json"
        bad_lock.write_text(json.dumps({"pid": "not-an-int", "scheduler": "other"}), encoding="utf-8")
        crashed_val_err = False
        try:
            al.has_live_active_lock("sched-a", "pane-1", state_root=state_dir)
        except ValueError:
            crashed_val_err = True
        assert crashed_val_err, "Expected unhandled ValueError on non-int pid"
        bad_lock.unlink()

        # 4) find_live_waiter_process misses `python3 -W ignore scripts/member-wait.py --task proj-10`
        fake_ps = (
            "12345 /usr/bin/python3 -W ignore /tmp/scripts/member-wait.py "
            "--target dev-1 --task proj-10\n"
        )
        missed = al.find_live_waiter_process(["dev-1"], ["pane-dev"], task="proj-10", ps_output=fake_ps)
        assert missed is None, f"Expected python -W ignore waiter to be missed, got {missed!r}"

        return (
            "REPRODUCED [INV-LOCK-01]: "
            "(1) cleanup() unlink->cooldown gap returned has_live_active_lock=None; "
            "(2) ancient PID-reused lock blocked permanently; "
            "(3) non-int pid crashed has_live_active_lock with ValueError; "
            "(4) `python3 -W ignore member-wait.py` missed by find_live_waiter_process"
        )


if __name__ == "__main__":
    print(reproduce())
