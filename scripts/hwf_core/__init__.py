"""team-up 共享底层正交底座（Python 3.9+ 标准库零依赖）。"""

from __future__ import annotations

from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent.parent


def ensure_scripts_on_path() -> Path:
    if (raw := str(SCRIPTS_DIR)) not in sys.path:
        sys.path.insert(0, raw)
    return SCRIPTS_DIR


__all__ = ["SCRIPTS_DIR", "ensure_scripts_on_path"]
