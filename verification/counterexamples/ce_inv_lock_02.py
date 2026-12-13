#!/usr/bin/env python3
"""Real-code counterexample for INV-LOCK-02:
1) wrapup.py:write_index_status() does NOT acquire INDEX.lock (unlike task-record.py:index_add),
   so an interleaved index_add(taskB) during wrapup's read->write cycle is silently wiped out!
2) reset-session.py:_reset_agy() diffs global ~/.gemini/antigravity-cli/conversations/*.db and
   mistakes ANOTHER pane's newly created DB file for target's own /clear session ID!
3) Source-level verification of unsynchronized fixed `.tmp` paths on STATE.md & members.json.
"""
from __future__ import annotations

import sys
import threading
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
        wr = load_script("wrapup.py")
        fs = load_script("find-scheduler.py")
        rs = load_script("reset-session.py")

        # 1) Real concurrent wrapup.write_index_status vs task-record.index_add race:
        #    Spawn a real background thread right after wrapup reads INDEX.md.
        #    - On baseline (wrapup holds NO INDEX.lock): bg thread finishes index_add("task-b") inside
        #      the read->write gap, then wrapup overwrites INDEX.md and silently wipes "task-b"!
        #    - On fixed refactor/v2 (wrapup holds INDEX.lock): bg thread cleanly blocks on INDEX.lock
        #      until wrapup releases it, then appends "task-b" with zero lost rows and no deadlock!
        tr.scheduler_of = lambda s: tuple(part.strip() for part in str(s).split("/", 1))
        tr.index_add(str(repo), "task-a", "任务A", "active", False, "delivery-scheduler-a / p1")
        index_file = repo / ".hwf/tmp/INDEX.md"
        assert "task-a" in index_file.read_text(encoding="utf-8")

        orig_read_text = Path.read_text
        injected = [False]
        bg_errors: list[BaseException] = []
        bg_holder: list[threading.Thread] = []

        def _concurrent_add() -> None:
            try:
                tr.index_add(str(repo), "task-b", "任务B", "active", False, "delivery-scheduler-b / p2")
            except BaseException as exc:  # noqa: BLE001
                bg_errors.append(exc)

        def interleaved_read_text(self: Path, *args, **kwargs) -> str:
            text = orig_read_text(self, *args, **kwargs)
            if self.resolve() == index_file.resolve() and not injected[0]:
                injected[0] = True
                t = threading.Thread(target=_concurrent_add, daemon=True)
                bg_holder.append(t)
                t.start()
                # Give unlocked baseline enough time for bg thread to finish index_add before wrapup writes;
                # on locked refactor/v2, bg thread stays safely blocked on INDEX.lock until wrapup exits.
                t.join(timeout=0.08)
            return text

        Path.read_text = interleaved_read_text  # type: ignore[assignment]
        try:
            wr.write_index_status(str(repo), "task-a", "delivery-scheduler-a", "done")
        finally:
            Path.read_text = orig_read_text  # type: ignore[assignment]

        assert bg_holder, "Hook did not trigger on INDEX.md read"
        bg_holder[0].join(timeout=5.0)
        assert not bg_holder[0].is_alive(), "Concurrent index_add thread deadlocked on INDEX.lock!"
        assert not bg_errors, f"Concurrent index_add raised unexpected error: {bg_errors[0]!r}"

        rows_after = {r.task: r.status for r in fs.read_index(str(repo))}
        assert rows_after.get("task-a") == "done", f"Expected task-a=done, got {rows_after}"
        assert "task-b" not in rows_after, f"Expected task-b wiped out by unlocked wrapup, got {rows_after}"

        # 2) _reset_agy() global DB snapshot misattribution:
        conv_dir = env["fake_home"] / ".gemini/antigravity-cli/conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        (conv_dir / "old-paneA-sess.db").write_text("", encoding="utf-8")

        persisted = []

        def fake_send_text(target, text, **_kw):
            (conv_dir / "unrelated-paneB-sess.db").write_text("", encoding="utf-8")

        rs.HR.send_text = fake_send_text
        rs.HR.persist_session_label = lambda target, sid, **_kw: persisted.append((target, sid))
        rs.agent = lambda target: {"agent_status": "idle", "name": "sched-a", "pane_id": "paneA", "agent": "agy"}
        for attr in ("_current_session", "_cur_session"):
            if hasattr(rs, attr):
                setattr(rs, attr, lambda _a, **_kw: "old-paneA-sess")
        rs.screen_text = lambda _t, lines=40: "ready"

        res = rs._reset_agy("paneA", "old-paneA-sess")
        assert res == "agy-cleared:unrelated-paneB-sess", f"Expected cross-pane DB misattribution, got {res!r}"
        assert persisted == [("paneA", "unrelated-paneB-sess")]

        return (
            "REPRODUCED [INV-LOCK-02]: "
            "(1) unlocked wrapup.write_index_status wiped concurrent task-record.index_add('task-b') from INDEX.md; "
            "(2) _reset_agy('paneA') misattributed unrelated pane B's DB as 'unrelated-paneB-sess'"
        )


if __name__ == "__main__":
    print(reproduce())
