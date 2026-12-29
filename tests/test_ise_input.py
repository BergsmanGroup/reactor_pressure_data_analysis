"""Pasted iSE readings and the gate-valve windows used to align them."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from _helpers import REPO_ROOT  # noqa: F401  (puts the repository on sys.path)

from ise_utils import format_ise_csv, gate_windows, parse_ise_table, parse_ise_thickness, read_ise_series
from pipeline import ProcessingOptions, ise_recipe_rows

# Direct iSE output: tab separated with a trailing blank column and blank rows.
ISE_OUTPUT = (
    "Parameters vs. Time\r\n"
    "Time (min.)\tThickness # 2\r\n"
    "3.718966\t63.751617\t\r\n"
    "25.745174\t63.915531\t\r\n"
    "\t\t\r\n"
    "   \r\n"
)


class IseInputTests(unittest.TestCase):
    def test_parses_direct_output_and_other_pasted_shapes(self):
        expected = ([3.718966, 25.745174], [63.751617, 63.915531])
        self.assertEqual(parse_ise_table(ISE_OUTPUT), expected)
        self.assertEqual(parse_ise_table("3.718966 63.751617\n25.745174 63.915531"), expected)
        self.assertEqual(parse_ise_table('"3.718966\t63.751617\t"\n"25.745174\t63.915531\t"'), expected)
        self.assertEqual(parse_ise_table("63.751617\n63.915531\n"), (None, expected[1]))
        self.assertEqual(
            parse_ise_table("Time (min.)\tMSE\tThickness\n1\t9\t5\n2\t9\t6"), ([1.0, 2.0], [5.0, 6.0]))
        self.assertEqual(parse_ise_table("Parameters vs. Time\nnothing here"), (None, []))

    def test_saved_paste_keeps_every_reading_and_time(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ise.csv"
            for times, values in (([1.5, 2.5], [3.0, 4.0]), (None, [3.0, 4.0])):
                path.write_text(format_ise_csv(times, values), encoding="utf-8")
                self.assertEqual(parse_ise_thickness(path), values)
                self.assertEqual(read_ise_series(path), (times, values))

    def test_gate_windows_span_each_valve_row(self):
        phased = {"seq1": {"valve_rows": [
            ("A", [0, 2, 0, 0, 0, 0, 0]),
            ("Gate", [0, 0, 0, 0, 3, 0, 1]),
            ("Gate", [0, 0, 0, 0, 5, 0, 0]),
        ]}}
        windows = gate_windows([2, 1], {1: 100.0, 2: 200.0}, phased, {1: "seq1", 2: "seq1"}, "Gate", 0.5)
        self.assertEqual(windows[:2], [(1, 0, 102.5, 107.5), (1, 1, 107.5, 113.0)])
        self.assertEqual(windows[2][:3], (2, 0, 202.5))

    def test_recipe_rows_expand_all_planned_cycles_and_resolve_valve_names(self):
        recipe = {
            "seq1": {"cycles": 2, "valve_rows": [(7, []), (5, []), (7, [])]},
            "seq2": {"cycles": 1, "valve_rows": [(5, [])]},
            "seq3": {"cycles": 2, "valve_rows": [(7, [])]},
        }
        options = ProcessingOptions(ise_valve="Valve7", valve_names={7: "Gate", 5: "Other"})
        rows, mapping = ise_recipe_rows(recipe, options)
        self.assertEqual(rows, [(1, 0), (1, 1), (2, 0), (2, 1), (4, 0), (5, 0)])
        self.assertEqual(mapping, {1: "seq1", 2: "seq1", 3: "seq2", 4: "seq3", 5: "seq3"})
        options.ise_valve = "Valve8"
        self.assertEqual(ise_recipe_rows(recipe, options)[0], [])


if __name__ == "__main__":
    unittest.main()
