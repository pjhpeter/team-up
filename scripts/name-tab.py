#!/usr/bin/env python3
"""给调度者所在的标签页起一个带 issue 编号的名字，方便在 Herdr Desktop 里一眼认出是哪个交付。

    python3 ~/.hwf/scripts/name-tab.py <issue 编号|-> <短标题>

结果形如 `#453 调度 水印开关`；还没有 issue 时编号传 `-`，得到 `待建issue 调度 <短标题>`。
调度者登记后、换了 issue（新建实现 issue、被复用接新需求）时都要调用；member-start.py 在标签未按此命名时拒绝领取成员。
同时更新 hc 标签 `hwf.tab_label`（无桌面窗口时也可靠生效）并通知 Herdr.app 刷新标签栏标题。
stdout = 新名字；exit 1 = 失败（原因写 stderr）。
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from typing import Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import herdr_runtime as HR

TITLE_MAX = 12  # 标题太长会把 tab 栏挤爆
NO_ISSUE = "待建issue"
LABEL_RE = re.compile(rf"^(#\d+|{NO_ISSUE}) 调度( |$)")


def _hc_bin() -> str:
    return os.environ.get("HERDR_DISCOVERY_BIN") or os.environ.get("HC_BIN") or "hc"


def label_for(issue: str, title: str) -> str:
    issue = issue.strip().lstrip("#")
    if issue == "-":
        head = NO_ISSUE
    elif issue.isdigit():
        head = f"#{issue}"
    else:
        raise ValueError(f"issue 编号只能是数字或 -：{issue}")
    title = " ".join(title.split())[:TITLE_MAX]
    return f"{head} 调度 {title}".rstrip()


def issue_of(label: str) -> str:
    """从调度者 tab 名取出编号部分（#453 / 待建issue）；不合规返回空串。"""
    match = LABEL_RE.match(label or "")
    return match.group(1) if match else ""


def current_terminal_info() -> dict[str, object]:
    tid = HR.current_terminal_id()
    if not tid:
        raise RuntimeError("不在 Herdr 终端里（没有 HC_TERMINAL_ID）")
    return HR.get_terminal(tid, binary=_hc_bin())


def main(argv: Sequence[str]) -> int:
    if len(argv) < 1:
        print("usage: name-tab.py <issue 编号|-> <短标题>", file=sys.stderr)
        return 1
    try:
        info = current_terminal_info()
        label = label_for(argv[0], " ".join(argv[1:]))
        issue_tag = issue_of(label)
        HR.rename_tab(
            str(info.get("tab_id") or ""),
            label,
            terminal_id=str(info.get("address") or ""),
            issue_tag="" if issue_tag == NO_ISSUE else issue_tag,
            binary=_hc_bin(),
        )
        print(label)
        return 0
    except (RuntimeError, ValueError, KeyError, OSError) as error:
        print(f"name-tab failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
