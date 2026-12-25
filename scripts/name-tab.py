#!/usr/bin/env python3
"""给调度者所在标签页命名（`#453 调度 短标题` / `待建issue 调度 短标题`）。"""

from __future__ import annotations

import re, sys
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr_runtime as HR

NO_ISSUE = "待建issue"
LABEL_RE = re.compile(rf"^(#\d+|{NO_ISSUE}) 调度( |$)")


def label_for(issue: str, title: str) -> str:
    raw = issue.strip().lstrip("#")
    if raw != "-" and not raw.isdigit():
        raise ValueError(f"issue 编号只能是数字或 -：{raw}")
    return f"{NO_ISSUE if raw == '-' else f'#{raw}'} 调度 {' '.join(title.split())[:12]}".rstrip()


issue_of = lambda label: m.group(1) if (m := LABEL_RE.match(label or "")) else ""


def main(argv: Sequence[str]) -> int:
    if not argv:
        print("usage: name-tab.py <issue 编号|-> <短标题>", file=sys.stderr)
        return 1
    try:
        if not (tid := HR.current_terminal_id()):
            raise RuntimeError("不在 Herdr 终端里（没有 HC_TERMINAL_ID）")
        info, label = HR.get_terminal(tid), label_for(argv[0], " ".join(argv[1:]))
        tag = issue_of(label)
        HR.rename_tab(
            str(info.get("tab_id") or ""), label,
            terminal_id=str(info.get("address") or ""),
            issue_tag="" if tag == NO_ISSUE else tag,
            space_id=str(info.get("space_id") or ""),
        )
        print(label)
        return 0
    except (RuntimeError, ValueError, KeyError, OSError) as err:
        print(f"name-tab failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
