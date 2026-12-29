"""Sequence statistics and legacy cycle-summary reading."""

import json
import tempfile
import unittest
from pathlib import Path

from _helpers import REPO_ROOT  # noqa: F401
from sequence_analysis import read_cycle_summaries, sequence_table


class SequenceAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.recipe = {
            "seq1": {"cycles": 3, "valve_rows": [
                (5, [1, 0, 0, 2, 0, 0, 3]), (7, [0] * 7),
                (8, [1, 0, 0, 4, 0, 0, 5]), (7, [0] * 7),
            ]},
            "seq2": {"cycles": 1, "valve_rows": [(5, [1, 0, 0, 2, 0, 0, 3]), (7, [0] * 7)]},
        }
        self.names = {5: "A", 8: "B", 7: "Gate"}
        self.summaries = [
            {"Cycle": cycle, "Thickness": {"ThicknessNm": values}}
            for cycle, values in ((1, [1, 3]), (2, [4, 6]), (3, [7, 9]), (4, [20]))
        ]

    def test_growth_skip_sequence_boundaries_and_all_csv_fields(self):
        exposure = [
            {"cycle number": str(i), "sequence": "1", "A_exposure": str(i * 10),
             "zone_1_temperature_mean_c": str(30 + i)}
            for i in range(4)
        ]
        rows = sequence_table(self.recipe, self.names, "Gate", self.summaries, 1, exposure)
        first, second = rows
        self.assertEqual(first["A Dose (s)"], 2)
        self.assertEqual(first["B Purge (s)"], 5)
        self.assertEqual(first["A thickness (nm)"], 1)
        self.assertEqual(first["A thickness (nm) count"], 1)
        self.assertEqual(first["B thickness (nm)"], 2)
        self.assertEqual(first["B thickness (nm) count"], 2)
        self.assertEqual(first["Cycle thickness (nm)"], 3)
        self.assertEqual(first["A_exposure"], 15)
        self.assertEqual(first["CSV cycle number"], 1.5)
        self.assertEqual(first["CSV sequence"], 1)
        self.assertEqual(first["zone_1_temperature_mean_c"], 31.5)
        self.assertNotIn("A thickness (nm)", second)

    def test_missing_measurements_do_not_bridge(self):
        self.summaries[1]["Thickness"]["ThicknessNm"] = [4, None]
        first = sequence_table(self.recipe, self.names, "Gate", self.summaries, 0)[0]
        self.assertEqual(first["A thickness (nm) count"], 1)
        self.assertNotIn("Cycle thickness (nm)", first)

    def test_ambiguous_precursor_interval_has_no_attribution(self):
        self.recipe["seq1"]["valve_rows"].insert(2, (6, [0, 0, 0, 3, 0, 0, 0]))
        self.names[6] = "C"
        row = sequence_table(self.recipe, self.names, "Gate", self.summaries, 0)[0]
        self.assertNotIn("B thickness (nm)", row)
        self.assertNotIn("C thickness (nm)", row)
        self.assertIn("Cycle thickness (nm)", row)

    def test_read_summary_block_at_end(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data.json"
            rows = [{"type": "header"}, {"type": "data"}]
            rows += [{"type": "cycle_summary", "payload": item} for item in self.summaries]
            rows.append({"type": "footer"})
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            self.assertEqual(read_cycle_summaries(path), self.summaries)


if __name__ == "__main__":
    unittest.main()
