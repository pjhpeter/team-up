#!/usr/bin/env python3
"""Real-code counterexample for INV-CFG-02:
test-account.py:update_account_tags(add_tags=['free', 'paid']) violates plan-tag mutual exclusion:
line 171 puts 'free' in `removed`, then line 182 computes `all_removed = (prev_removed | removed) - added`,
subtracting 'free' back out, so BOTH 'free' and 'paid' persist simultaneously on the same account!
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import isolated_env, load_script


def reproduce() -> str:
    with isolated_env() as env:
        ta = load_script("test-account.py")
        meta_path = env["state_dir"] / "test-accounts-meta.json"
        tags = ta.update_account_tags(
            "demo@example.com",
            add_tags=["free", "paid"],
            meta_path=meta_path,
        )
        assert "free" in tags and "paid" in tags, f"Expected both 'free' and 'paid' in tags, got {tags}"
        return f"REPRODUCED [INV-CFG-02]: update_account_tags(add_tags=['free', 'paid']) persisted tags={tags} (mutex violated!)"


if __name__ == "__main__":
    print(reproduce())
