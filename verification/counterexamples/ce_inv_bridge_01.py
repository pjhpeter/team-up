#!/usr/bin/env python3
"""Real-code counterexample for INV-BRIDGE-01:
1) feishu-bridge.py:is_bot_mention() returns True for ANY `cli_*` app ID, hijacking mentions
   intended for OTHER Feishu bots in group chats!
2) feishu-bridge.py:deliver_relay_plan() uploads attachments ONCE to plan[0]['project'] and reuses
   that single `pending['context']` (with project-A relative /uploads/... URL) for project-B issues!
3) A closed issue in a batch stays status='pending' with error='closed', leaving pending_intents
   permanently stuck and instructing the user to retry forever!
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env():
        fb = load_script("feishu-bridge.py")

        bridge = fb.Bridge.__new__(fb.Bridge)
        bridge.cfg = {"bot_open_id": "ou_our_bot_123"}
        bridge.project = "group/proj-a"
        bridge.host = "git.example.com"
        bridge.agent = "bot"
        bridge.state = {
            "posted_notes": [],
            "pending_intents": {"k1": {"reply_ids": []}},
        }
        bridge.persist = lambda: None
        bridge.take_pending_images = lambda _cid: []
        bridge.remember_target = lambda _s, _i: None
        bridge.issue_ref = lambda p, i: f"{p}#{i}"
        bridge.issue_url = lambda p, i: f"https://git.example.com/{p}/-/issues/{i}"
        bridge.reply = lambda *_a, **_kw: "msg_reply_1"

        # 1) is_bot_mention hijacks another bot's cli_* ID
        other_bot_mention = {"id": "cli_unrelated_other_bot", "name": "OtherBot", "key": "@_user_1"}
        hijacked = bridge.is_bot_mention(other_bot_mention)
        assert hijacked is True, "Expected is_bot_mention to hijack cli_unrelated_other_bot"

        # 2 & 3) deliver_relay_plan cross-project attachment reuse + closed issue stuck pending
        uploaded_projects: List[str] = []
        posted_bodies: List[Tuple[str, int, str]] = []

        def fake_message_context(source: dict, project: str, _imgs: list) -> str:
            uploaded_projects.append(project)
            return f"![img](/uploads/only-in-{project.replace('/', '-')}/pic.png)"

        bridge.message_context = fake_message_context

        def fake_api(path: str, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            if path.endswith("/issues/1"):
                return {"iid": 1, "state": "opened", "title": "A1"}
            if path.endswith("/issues/2"):
                return {"iid": 2, "state": "opened", "title": "B2"}
            if path.endswith("/issues/3"):
                return {"iid": 3, "state": "closed", "title": "B3 closed"}
            return {}

        bridge.api = fake_api

        def fake_note_as_user(project: str, iid: int, body: str) -> int:
            posted_bodies.append((project, iid, body))
            return 1000 + iid

        bridge.note_as_user = fake_note_as_user

        class DummySecretary:
            def relay_body(self, _src, text, *, mode, project, context):
                return f"{text}\n\n{context}"

            def auto_resume_patrol(self, _u, _t):
                return False

            def track(self, _u, _i, last_note=0):
                return {}

        bridge._secretary = DummySecretary()

        pending = bridge.state["pending_intents"]["k1"]
        source = {"message_id": "om_1", "chat_id": "oc_1"}
        actions = [
            {"project": "group/proj-a", "issue": 1, "text": "do A", "mode": "analyze"},
            {"project": "group/proj-b", "issue": 2, "text": "do B", "mode": "analyze"},
            {"project": "group/proj-b", "issue": 3, "text": "do closed", "mode": "analyze"},
        ]
        bridge.deliver_relay_plan("k1", source, actions, pending)

        # Verify (2): attachment uploaded ONLY to proj-a, yet proj-b#2 received proj-a's relative upload path!
        assert uploaded_projects == ["group/proj-a"], f"Expected single upload to proj-a, got {uploaded_projects}"
        proj_b_body = next(b for p, i, b in posted_bodies if p == "group/proj-b" and i == 2)
        assert "/uploads/only-in-group-proj-a/pic.png" in proj_b_body

        # Verify (3): closed issue #3 stayed status='pending', keeping pending_intents['k1'] stuck & saying retry!
        closed_item = next(it for it in pending["relay_plan"] if it["issue"] == 3)
        assert closed_item["status"] == "pending" and closed_item["error"] == "closed"
        assert "k1" in bridge.state["pending_intents"]
        assert "重试未完成项" in bridge.relay_summary

        return (
            "REPRODUCED [INV-BRIDGE-01]: "
            "(1) is_bot_mention('cli_unrelated_other_bot')==True; "
            "(2) proj-b#2 received proj-a's relative upload URL; "
            "(3) closed issue #3 remained status='pending', leaving pending_intents stuck"
        )


if __name__ == "__main__":
    print(reproduce())
