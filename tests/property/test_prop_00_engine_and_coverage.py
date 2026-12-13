"""PBT engine self-tests and programmatic 100% historical-bug coverage audit gate."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Set
import unittest
from unittest.mock import patch

TESTS_PROP_DIR = Path(__file__).resolve().parent
if str(TESTS_PROP_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_PROP_DIR))

import pbt
import _loader as L

# Explicit non-active dispositions for the 5 of 84 `fix:` commits that do NOT modify active runtime scripts:
DOC_ONLY_FIX_COMMITS: Set[str] = {
    "1a3a33e",  # protocol/review-testing.md, protocol/scheduling.md, skills/real-browser-acceptance/SKILL.md
    "150b434",  # protocol/*.md, skills/acceptance-test-cases/SKILL.md
    "27db12f",  # protocol/*.md, skills/scoped-code-review/SKILL.md
    "9dea797",  # protocol/review-testing.md, skills/real-browser-acceptance/SKILL.md
}
REMOVED_FIX_COMMITS: Dict[str, str] = {
    "a0476fa": "3162479",  # Feishu observe-group quote reply context; explicitly removed in 3162479
}
CI_AND_TEST_HARNESS_FIX_COMMITS: Set[str] = {
    "24beea8",  # .gitlab-ci.yml install git
    "30f2051",  # tests/test_herdr_runtime.py UTC timestamp
    "071250e",  # tests/test_agy_scheduler_guard.py isolate hc
}


def _load_all_property_modules() -> List[str]:
    loaded: List[str] = []
    for path in sorted(TESTS_PROP_DIR.glob("test_prop_*.py")):
        if path.name == Path(__file__).name:
            continue
        importlib.import_module(path.stem)
        loaded.append(path.stem)
    return loaded


class TestPBTEngineSelfTests(unittest.TestCase):
    def test_deterministic_seed_and_env_override(self) -> None:
        seen_a: List[int] = []
        seen_b: List[int] = []
        pbt.check_property(lambda x: seen_a.append(x), pbt.integers(0, 10_000), examples=40, seed=424242, name="det")
        pbt.check_property(lambda x: seen_b.append(x), pbt.integers(0, 10_000), examples=40, seed=424242, name="det")
        self.assertEqual(seen_a, seen_b)

        seen_env_1: List[int] = []
        seen_env_2: List[int] = []
        with patch.dict(os.environ, {"PBT_SEED": "777123"}):
            pbt.check_property(lambda x: seen_env_1.append(x), pbt.integers(0, 10_000), examples=30, seed=1, name="env1")
            pbt.check_property(lambda x: seen_env_2.append(x), pbt.integers(0, 10_000), examples=30, seed=999, name="env2")
        self.assertEqual(seen_env_1, seen_env_2)

    def test_shrinking_integers_and_unique_by_lists(self) -> None:
        # 1. Integer shrinking converges to exact boundary 17
        with self.assertRaises(pbt.PropertyFailure) as ctx:
            pbt.check_property(
                lambda n: self.assertLess(n, 17),
                pbt.integers(0, 1000),
                examples=100,
                seed=2026,
                name="shrink_int",
            )
        self.assertEqual(ctx.exception.shrunk_args, (17,))

        # 2. List with unique_by NEVER violates uniqueness during any shrink step!
        observed_unique_ok = True

        def check_list(xs: List[int]) -> None:
            nonlocal observed_unique_ok
            if len(set(xs)) != len(xs):
                observed_unique_ok = False
            self.assertLess(sum(xs), 40)

        with self.assertRaises(pbt.PropertyFailure) as ctx2:
            pbt.check_property(
                check_list,
                pbt.lists(pbt.integers(1, 50), min_size=1, max_size=10, unique_by=lambda v: v),
                examples=100,
                seed=2026,
                name="shrink_unique_list",
            )
        self.assertTrue(observed_unique_ok, "unique_by invariant violated during shrinking!")
        shrunk_xs = ctx2.exception.shrunk_args[0]
        self.assertEqual(len(set(shrunk_xs)), len(shrunk_xs))
        self.assertGreaterEqual(sum(shrunk_xs), 40)
        self.assertLessEqual(len(shrunk_xs), 2)

    def test_domain_generators_and_concurrency_helper(self) -> None:
        def check_domains(
            proj: str,
            url: str,
            ts: str,
            table_bundle: Any,
            corrupt: bytes,
            jsonl: str,
        ) -> None:
            self.assertIn("/", proj)
            self.assertRegex(url["url"], r"^https?://[^/]+/.+(?:/-)?/(?:issues|work_items)/\d+")
            self.assertRegex(url["canonical"], r"^https?://[^/]+/.+/-/issues/\d+$")
            ts_epoch, ts_str = ts
            self.assertIsInstance(ts_epoch, (int, float))
            self.assertRegex(ts_str, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
            self.assertIn("| 任务标识 | 简述 | 调度者 | 状态 |", table_bundle["text"])
            self.assertGreaterEqual(len(table_bundle["rows"]), 1)
            self.assertIsInstance(corrupt, bytes)
            self.assertIsInstance(jsonl, str)

        pbt.check_property(
            check_domains,
            pbt.gitlab_project_paths(),
            pbt.gitlab_issue_urls(),
            pbt.iso_timestamps(),
            pbt.markdown_index_tables(),
            pbt.corrupted_json_bytes(),
            pbt.jsonl_streams(pbt.dicts(pbt.identifier(min_size=2, max_size=8), pbt.integers(1, 99))),
            examples=60,
            seed=12345,
            name="domain_generators",
        )

        # Concurrency helper runs all callables and captures values & exceptions cleanly
        res = pbt.run_concurrent_tasks([lambda i=i: i * 2 for i in range(6)])
        self.assertEqual([val for val, err in res if err is None], [0, 2, 4, 6, 8, 10])


class TestHistoricalBugCoverageCompleteness(unittest.TestCase):
    def test_every_historical_fix_commit_is_covered_or_explicitly_accounted_for(self) -> None:
        modules = _load_all_property_modules()
        self.assertGreaterEqual(len(modules), 9)

        registered_commits: Set[str] = set()
        for rec in pbt.PROPERTY_REGISTRY:
            registered_commits.update(rec.commits)

        self.assertGreaterEqual(len(pbt.PROPERTY_REGISTRY), 90)

        # 1. Verify every registered commit SHA exists in git history (shallow clones only verify visible commits)
        is_shallow = (
            subprocess.check_output(
                ["git", "-C", str(L.REPO_ROOT), "rev-parse", "--is-shallow-repository"],
                text=True,
            ).strip()
            == "true"
        )
        if not is_shallow:
            for sha in sorted(registered_commits):
                rc = subprocess.run(
                    ["git", "-C", str(L.REPO_ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
                    capture_output=True,
                    check=False,
                ).returncode
                self.assertEqual(rc, 0, f"Registered commit SHA {sha} does not exist in git history")

        # 2. Verify every single non-merge `fix:` commit in the audited baseline history (up to a7d354b) is accounted for
        audit_tip = "a7d354bdda7ab0f8c18e5d4cf1145dc999d289a1"
        log_range = [audit_tip] if not is_shallow else []
        raw_log = subprocess.check_output(
            ["git", "-C", str(L.REPO_ROOT), "log", *log_range, "--format=%h|%P|%s"],
            text=True,
        ).splitlines()
        all_fix_commits: Set[str] = set()
        for line in raw_log:
            sha, parents, subj = line.split("|", 2)
            if len(parents.split()) > 1:
                continue
            if subj.lower().startswith("fix"):
                all_fix_commits.add(sha)

        accounted = registered_commits | DOC_ONLY_FIX_COMMITS | set(REMOVED_FIX_COMMITS.keys())
        missing = sorted(all_fix_commits - accounted)
        self.assertEqual(missing, [], f"Unaccounted historical fix: commits: {missing}")

        # 3. Verify DOC_ONLY_FIX_COMMITS truly modified NO runtime code under scripts/ or omp-extensions/
        for sha in sorted(DOC_ONLY_FIX_COMMITS):
            if is_shallow and subprocess.run(
                ["git", "-C", str(L.REPO_ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
                capture_output=True,
                check=False,
            ).returncode != 0:
                continue
            files = subprocess.check_output(
                ["git", "-C", str(L.REPO_ROOT), "diff-tree", "--no-commit-id", "--name-only", "-r", sha],
                text=True,
            ).splitlines()
            code_files = [f for f in files if f.startswith(("scripts/", "omp-extensions/"))]
            self.assertEqual(code_files, [], f"Commit {sha} marked DOC_ONLY actually touched code: {code_files}")

        # 4. Verify removal evidence commits exist
        for old_sha, removal_sha in REMOVED_FIX_COMMITS.items():
            rc = subprocess.run(
                ["git", "-C", str(L.REPO_ROOT), "cat-file", "-e", f"{removal_sha}^{{commit}}"],
                capture_output=True,
                check=False,
            ).returncode
            self.assertEqual(rc, 0, f"Removal commit {removal_sha} for {old_sha} does not exist")

        # 5. Verify traceability matrix covers every registered + accounted bug commit and all FOUND_BUG IDs
        matrix_path = L.REPO_ROOT / "docs/refactor-v2/bug-property-matrix.md"
        self.assertTrue(matrix_path.is_file(), f"Missing traceability matrix: {matrix_path}")
        matrix_text = matrix_path.read_text(encoding="utf-8")
        expected_matrix_shas = registered_commits | DOC_ONLY_FIX_COMMITS | set(REMOVED_FIX_COMMITS.keys()) | CI_AND_TEST_HARNESS_FIX_COMMITS
        missing_in_matrix = sorted(sha for sha in expected_matrix_shas if sha not in matrix_text)
        self.assertEqual(missing_in_matrix, [], f"Commits missing from bug-property-matrix.md: {missing_in_matrix}")

        # 6. Verify all 8 historical Phase-1 residual bugs (FOUND-BUG-01..08) are promoted to hard PASS
        #    (zero remaining XFAILs) AND remain documented in bug-property-matrix.md!
        remaining_xfails = [r.qualname for r in pbt.PROPERTY_REGISTRY if r.found_bug]
        self.assertEqual(remaining_xfails, [], f"Unexpected remaining @found_bug XFAILs: {remaining_xfails}")
        promoted_ids = {bid for r in pbt.PROPERTY_REGISTRY for bid in r.bug_ids if bid.startswith("FOUND-BUG-")}
        expected_found_ids = {f"FOUND-BUG-{i:02d}" for i in range(1, 9)}
        self.assertEqual(promoted_ids, expected_found_ids)
        for bid in sorted(expected_found_ids):
            self.assertIn(bid, matrix_text, f"{bid} missing from bug-property-matrix.md")


if __name__ == "__main__":
    unittest.main()
