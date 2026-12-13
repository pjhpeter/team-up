"""Formal verification models across all 6 team-up subsystems."""
from __future__ import annotations

from typing import List

from verification.engine import VerificationRecord
from verification.models.mod_concurrency import run_all as run_concurrency
from verification.models.mod_gates import run_all as run_gates
from verification.models.mod_inbox_bridge import run_all as run_inbox_bridge
from verification.models.mod_lifecycle import run_all as run_lifecycle
from verification.models.mod_parse_cleanup_cfg import run_all as run_parse_cleanup_cfg


def run_all_models() -> List[VerificationRecord]:
    records: List[VerificationRecord] = []
    records.extend(run_lifecycle())
    records.extend(run_concurrency())
    records.extend(run_inbox_bridge())
    records.extend(run_gates())
    records.extend(run_parse_cleanup_cfg())
    return records
