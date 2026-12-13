#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-05:
1) dev-review-loop.py:parse_review_result() does not skip fenced code blocks and takes the LAST
   verdict match, flipping '常规评审需修改' to verdict='pass' when a code example contains '通过'!
2) _NEGATED_ESCALATE_RE skips the entire line even when the line explicitly declares
   '是否需要升级架构师：是（此前误判不需要升级架构师，现已越界）', dropping escalate=True -> False!
3) _validate_user_ruling_url() accepts fabricated URLs without checking GitLab API and treats
   'issues/123' vs 'issues/123/' as distinct URLs (trailing-slash dedup bypass).
4) --require-test-evidence is prompt-only (run_loop never inspects any test-evidence run.json).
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
        drl = load_script("dev-review-loop.py")

        # 1) Fenced code block flips needs_fix -> pass
        review_md = (
            "常规评审需修改\n\n"
            "问题：枚举渲染缺少「通过」分支，示例预期输出如下：\n"
            "```\n"
            "通过\n"
            "```\n"
        )
        res1 = drl.parse_review_result(review_md)
        assert res1["verdict"] == "pass", f"Expected verdict hijack to 'pass', got {res1}"

        # 2) Negated substring on same line drops genuine escalate=True
        esc_md = (
            "常规评审需修改\n"
            "是否需要升级架构师：是（上一轮误以为不需要升级架构师，但本次改动触及核心协议越界）\n"
        )
        res2 = drl.parse_review_result(esc_md)
        assert res2["escalate"] is False, f"Expected escalate dropped to False, got {res2}"

        # 3) _validate_user_ruling_url accepts fabricated non-existent URL & trailing-slash variant
        u1 = drl._validate_user_ruling_url("https://nonexistent.invalid/a/b/-/issues/99999")
        u2 = drl._validate_user_ruling_url("https://nonexistent.invalid/a/b/-/issues/99999/")
        assert u1 and u2 and u1 != u2, f"Expected distinct raw URLs accepted offline: {u1!r} vs {u2!r}"

        # 4) Verify --require-test-evidence has zero enforcement check in dev-review-loop.py
        src = (REPO_ROOT / "scripts/dev-review-loop.py").read_text(encoding="utf-8")
        assert "test-evidence" in src
        # No code reads or validates any test-evidence run.json / evidence.json before returning EXIT_OK
        assert "run.json" not in src and "source_unchanged" not in src

        return (
            f"REPRODUCED [INV-GATE-05]: "
            f"(1) fenced '通过' flipped needs_fix -> verdict={res1['verdict']!r}; "
            f"(2) negation substring dropped escalate -> {res2['escalate']}; "
            f"(3) _validate_user_ruling_url accepted fabricated URLs as distinct ({u1!r} != {u2!r}); "
            f"(4) --require-test-evidence has zero run.json/source_unchanged verification in dev-review-loop.py"
        )


if __name__ == "__main__":
    print(reproduce())
