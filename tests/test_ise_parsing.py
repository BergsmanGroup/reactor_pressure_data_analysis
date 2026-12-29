"""iSE export parsing: thickness values and optional time column."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _helpers  # noqa: F401  (adds the repository root to sys.path)
from ise_utils import parse_ise_readings, parse_ise_thickness


class IseReadingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="ise_parse_")
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_tab_delimited_export_returns_time_and_thickness(self):
        path = self.write(
            "tab.csv",
            'Parameters vs. Time\n"Time (min.)\tThickness # 2"\n"5.5\t0.17\t"\n"26.25\t4.75\t"\n"\t\t"\n',
        )
        self.assertEqual(parse_ise_readings(path), [(5.5, 0.17), (26.25, 4.75)])
        self.assertEqual(parse_ise_thickness(path), [0.17, 4.75])

    def test_csv_header_columns_and_missing_time(self):
        with_time = self.write("time.csv", "info\nTime (min),Thickness (nm)\n1.0,2.5\nbad,x\n3,4\n")
        self.assertEqual(parse_ise_readings(with_time), [(1.0, 2.5), (3.0, 4.0)])
        without_time = self.write("plain.csv", "a\nThickness\n2.5\n3.5\n")
        self.assertEqual(parse_ise_readings(without_time), [(None, 2.5), (None, 3.5)])
        self.assertEqual(parse_ise_thickness(without_time), [2.5, 3.5])


if __name__ == "__main__":
    unittest.main()
