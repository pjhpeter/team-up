#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-03:
task-record.py:_is_debug_or_tiny_exempt() returns True on DEBUG_ONLY_MODE_RE (L926) BEFORE checking
_UPGRADED_TO_STANDARD_RE (L930) AND ignores allow_tiny=False (split plans). Moreover, its negation
lookbehind only checks 8 chars, so benign product text like '支持切换 debug 模式' or
'不走极简，但参考历史极简模式' silently exempts the task from all review/independence gates!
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
        tr = load_script("task-record.py")

        # Case 1: Upgraded to standard flow AND split plan (allow_tiny=False), yet historical debug text triggers True!
        c1 = tr._is_debug_or_tiny_exempt(
            "历史记录：曾开启 debug 模式排查\n最新结论：已升级常规流程，严格执行全量评审",
            "",
            allow_tiny=False,
        )
        # Case 2: Incidental product requirement phrase in delivery-done body
        c2 = tr._is_debug_or_tiny_exempt(
            "当前阶段：待交卷",
            "本次新增设置项：支持在前端页面切换 debug 模式以查看日志。",
            allow_tiny=False,
        )
        # Case 3: Negation farther than 8 chars before '极简模式'
        c3 = tr._is_debug_or_tiny_exempt(
            "说明：本次明确不走极简，但需要兼容历史极简模式配置项",
            "",
            allow_tiny=True,
        )
        assert c1 is True and c2 is True and c3 is True, f"Expected all 3 false exemptions, got {(c1, c2, c3)}"

        return (
            f"REPRODUCED [INV-GATE-03]: _is_debug_or_tiny_exempt returned True on "
            f"(1) upgraded+split-plan(allow_tiny=False)={c1}, "
            f"(2) product phrase '切换 debug 模式'={c2}, "
            f"(3) negated text >8 chars before '极简模式'={c3}"
        )


if __name__ == "__main__":
    print(reproduce())
