"""聚焦验证 stop-test-services.py 的 CLI 参数兼容（位置参数与 --repo / --worktree 别名）。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "stop_test_services", Path(__file__).resolve().parents[1] / "scripts/stop-test-services.py"
)
assert SPEC is not None and SPEC.loader is not None
STS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = STS
SPEC.loader.exec_module(STS)


class StopTestServicesCliTest(unittest.TestCase):
    def test_accepts_repo_flag_and_positional_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt1 = Path(tmp) / "wt1"
            wt2 = Path(tmp) / "wt2"
            wt1.mkdir()
            wt2.mkdir()
            captured_roots: list[list[str]] = []

            def fake_select(roots):
                captured_roots.append(list(roots))
                return {}, set(), {}

            with (
                patch.object(STS, "registered_port", return_value=None),
                patch.object(STS, "select", side_effect=fake_select),
                patch.object(STS, "listening", return_value={}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc1 = STS.main(["--repo", str(wt1), "--dry-run"])
                rc2 = STS.main([str(wt1), "--worktree", str(wt2), "--dry-run"])
            self.assertEqual((rc1, rc2), (0, 0))
            self.assertEqual(captured_roots[0], [str(wt1.resolve())])
            self.assertEqual(captured_roots[1], [str(wt1.resolve()), str(wt2.resolve())])

    def test_rejects_empty_targets(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            STS.main(["--dry-run"])
        self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
