"""Render-free metric computation used by the Advanced Analysis page."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import _helpers  # noqa: F401  (adds the repository root to sys.path)
from _advanced_fixture import VALVE_NAMES, expected_ise, write_advanced_run
from data_parser import read_header
from pipeline import ProcessingOptions, ReactorPipeline
from sequence_utils import convert_sequence


def make_pipeline(raw: Path, out: Path, ise: Path | None = None) -> ReactorPipeline:
    header = read_header(raw)
    options = ProcessingOptions(
        valve_names=dict(VALVE_NAMES),
        write_condensed_json=False,
        ise_file_path=str(ise) if ise else "",
        fps=20,
    )
    return ReactorPipeline(raw, str(out), convert_sequence(header["valveSequence"]), options)


class ComputeCycleMetricsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="advanced_pipeline_")
        self.root = Path(self.folder.name)
        self.raw, self.ise = write_advanced_run(self.root / "run")

    def tearDown(self):
        self.folder.cleanup()

    def test_metrics_are_render_free_and_match_generate_outputs(self):
        out = self.root / "out"
        pipe = make_pipeline(self.raw, out, self.ise)
        try:
            pipe.condense()
            data = pipe.compute_cycle_metrics()
            self.assertFalse(out.exists(), "compute_cycle_metrics must not write outputs")
            self.assertEqual(data["cycles"], list(range(1, 19)))
            self.assertEqual(data["ise_valve"], "GV")
            self.assertEqual(data["ise_readings"], [(round(t, 6), v) for t, v in expected_ise()])
            self.assertEqual(pipe.ise_thickness_by_cycle, {})
            metric_rows = [dict(row) for row in data["exposure_rows"]]

            result = pipe.generate_outputs()
            with open(result["exposure_csv"], encoding="utf-8", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
        finally:
            pipe.cleanup()
        self.assertEqual(len(csv_rows), len(metric_rows))
        for written, computed in zip(csv_rows, metric_rows):
            for key, value in written.items():
                if value != "":
                    self.assertAlmostEqual(float(value), float(computed[key]), places=6, msg=key)


if __name__ == "__main__":
    unittest.main()
