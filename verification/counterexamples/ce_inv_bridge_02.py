#!/usr/bin/env python3
"""Real-code counterexample for INV-BRIDGE-02:
task_intent.py:validate_intent() deduplicates batch items by bare `iid` (`seen: set[int]`) instead of
`(project, iid)`, falsely rejecting a valid cross-project batch targeting `group/proj-a#10` and `group/proj-b#10`!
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
        ti = load_script("task_intent.py")
        text = "分别跟进 group/proj-a#10 前端改版 和 group/proj-b#10 后端鉴权"
        candidates = [
            {"iid": 10, "project": "group/proj-a", "state": "opened", "title": "前端改版"},
            {"iid": 10, "project": "group/proj-b", "state": "opened", "title": "后端鉴权"},
        ]
        raw = {
            "action": "batch",
            "actions": [
                {
                    "action": "relay",
                    "issue": 10,
                    "mode": "analyze",
                    "reply": "",
                    "reference": "explicit",
                    "evidence": "group/proj-a#10",
                    "text": "group/proj-a#10 前端改版",
                },
                {
                    "action": "relay",
                    "issue": 10,
                    "mode": "analyze",
                    "reply": "",
                    "reference": "explicit",
                    "evidence": "group/proj-b#10",
                    "text": "group/proj-b#10 后端鉴权",
                },
            ],
        }
        # Sanity check: each individual action satisfies strict single-intent schema
        first_single = {k: v for k, v in raw["actions"][0].items() if k != "text"}
        assert ti.validate_intent(
            first_single, text=text, candidates=candidates, linked_issue=None, recent=[]
        ) is not None, "Calibrated single-action schema unexpectedly failed"

        res = ti.validate_intent(
            raw,
            text=text,
            candidates=candidates,
            linked_issue=None,
            recent=[],
        )
        assert res is None, f"Expected cross-project batch to be falsely dropped (None), got {res!r}"
        return (
            "REPRODUCED [INV-BRIDGE-02]: validate_intent() dropped valid cross-project batch "
            "[(group/proj-a, #10), (group/proj-b, #10)] -> returned None due to bare IID dedup"
        )


if __name__ == "__main__":
    print(reproduce())
