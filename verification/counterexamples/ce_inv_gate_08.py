#!/usr/bin/env python3
"""Real-code counterexample for INV-GATE-08:
semantic-lint.py:parse_diff_files() splits `diff --git` lines on ` b/` (L155). Under git's default
`core.quotePath=true`, non-ASCII filenames (e.g. Chinese docs/code) are emitted as
`diff --git "a/docs/\\344..." "b/docs/\\344..."` (contains `"b/`, NOT ` b/`!).
Result: every non-ASCII file gets DiffFile.path == "", causing:
  - is_doc_file("") == False (Markdown docs treated as production code!)
  - Multiple non-ASCII files collide on key "" in rendered_map!
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from verification.loader import init_git_repo, isolated_env, load_script, run_git


def reproduce() -> str:
    with isolated_env() as env:
        repo = env["repo"]
        init_git_repo(repo)
        # Ensure standard git default core.quotePath=true
        run_git(repo, "config", "core.quotePath", "true")

        (repo / "docs").mkdir()
        (repo / "docs/设计文档.md").write_text("# 设计\n初版\n", encoding="utf-8")
        (repo / "docs/测试方案.md").write_text("# 方案\n初版\n", encoding="utf-8")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "docs: add zh docs")

        (repo / "docs/设计文档.md").write_text("# 设计\n更新内容\n", encoding="utf-8")
        (repo / "docs/测试方案.md").write_text("# 方案\n更新内容\n", encoding="utf-8")
        raw_diff = run_git(repo, "diff")

        sl = load_script("semantic-lint.py")
        parsed = sl.parse_diff_files(raw_diff)
        paths = [df.path for df in parsed]
        assert len(parsed) == 2 and paths == ["", ""], f"Expected both Chinese paths collapsed to '', got {paths}"

        # Both Markdown docs fail is_doc_file("") and pass matches_scope(df, "prod_code")!
        assert all(not sl.is_doc_file(df.path) for df in parsed)
        assert all(sl.matches_scope(df, "prod_code") for df in parsed)

        return (
            f"REPRODUCED [INV-GATE-08]: real `git diff` (core.quotePath=true) on 2 Chinese .md files "
            f"parsed into paths={paths}; both collapsed to '' and matched scope='prod_code' (is_doc_file=False)"
        )


if __name__ == "__main__":
    print(reproduce())
