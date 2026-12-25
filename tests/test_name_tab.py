"""聚焦验证调度者 tab 命名：带 issue 编号，供 member-start.py 识别。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("name_tab", Path(__file__).resolve().parents[1] / "scripts/name-tab.py")
assert SPEC is not None and SPEC.loader is not None
NT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = NT
SPEC.loader.exec_module(NT)


class LabelTest(unittest.TestCase):
    def test_label(self) -> None:
        self.assertEqual(NT.label_for("#453", "水印开关"), "#453 调度 水印开关")
        self.assertEqual(NT.label_for("453", "  很长很长很长很长的标题超过十二个字  "), "#453 调度 很长很长很长很长的标题超")
        self.assertEqual(NT.label_for("-", ""), "待建issue 调度")
        with self.assertRaises(ValueError):
            NT.label_for("abc", "x")

    def test_issue_of(self) -> None:
        self.assertEqual(NT.issue_of("#453 调度 水印"), "#453")
        self.assertEqual(NT.issue_of("待建issue 调度"), "待建issue")
        for bad in ("hwf-agent", "#453 水印开关v2", "scheduler gpt low", ""):
            self.assertEqual(NT.issue_of(bad), "")

    def test_main_forwards_space_id_to_rename_tab(self) -> None:
        info = {"address": "t2qk", "tab_id": "tb-hwf-20ad99a1439b", "space_id": "sp20f87d"}
        with (
            mock.patch.object(NT.HR, "current_terminal_id", return_value="t2qk"),
            mock.patch.object(NT.HR, "get_terminal", return_value=info),
            mock.patch.object(NT.HR, "rename_tab") as mock_rename,
        ):
            rc = NT.main(["#80", "首页性能优化"])
        self.assertEqual(rc, 0)
        mock_rename.assert_called_once_with(
            "tb-hwf-20ad99a1439b", "#80 调度 首页性能优化",
            terminal_id="t2qk", issue_tag="#80", space_id="sp20f87d",
        )


if __name__ == "__main__":
    unittest.main()
