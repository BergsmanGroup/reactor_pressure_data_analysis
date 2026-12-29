"""Render-free metric computation used by the Advanced Analysis page."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import _helpers  # noqa: F401  (adds the repository root to sys.path)
import advanced_analysis as aa
from _advanced_fixture import VALVE_NAMES, expected_ise, write_advanced_run
from data_parser import read_header
from pipeline import ProcessingOptions, ReactorPipeline
from saved_metrics import load_saved_cycle_metrics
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


class SavedResultsTests(unittest.TestCase):
    """Advanced inputs rebuilt from a previous session without re-condensing."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="advanced_saved_")
        root = Path(cls.folder.name)
        raw, cls.ise = write_advanced_run(root / "run")
        cls.out = root / "out"
        cls.seq = convert_sequence(read_header(raw)["valveSequence"])
        cls.options = ProcessingOptions(
            valve_names=dict(VALVE_NAMES), write_condensed_json=True, add_ise=True,
            ise_file_path=str(cls.ise), fps=20,
        )
        pipe = ReactorPipeline(raw, str(cls.out), cls.seq, cls.options)
        try:
            pipe.condense()
            cls.fresh = pipe.compute_cycle_metrics()
            pipe.generate_outputs()
        finally:
            pipe.cleanup()
        cls.condensed = raw.with_name(f"{raw.stem}_condensed.json")
        cls.expected = aa.analyze(cls.fresh, aa.AnalysisSettings())

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_cycle_summaries_reproduce_fresh_metrics(self):
        before = self.condensed.stat().st_mtime_ns
        saved = load_saved_cycle_metrics(self.condensed, self.out, self.seq, self.options)
        self.assertEqual(self.condensed.stat().st_mtime_ns, before, "loading must not rewrite the file")
        self.assertEqual(saved["stem"], self.fresh["stem"])
        self.assertEqual(saved["cycles"], self.fresh["cycles"])
        result = aa.analyze(saved, aa.AnalysisSettings())
        self.assertEqual(result.summaries, self.expected.summaries)
        self.assertEqual(result.cycle_rows, self.expected.cycle_rows)

    def test_thickness_csv_used_without_ise_file(self):
        options = ProcessingOptions(valve_names=dict(VALVE_NAMES), fps=20)
        saved = load_saved_cycle_metrics(self.condensed, self.out, self.seq, options)
        self.assertTrue(saved["ise_file_path"].endswith("_thickness.csv"))
        self.assertEqual([v for _t, v in saved["ise_readings"]], [v for _t, v in self.fresh["ise_readings"]])
        result = aa.analyze(saved, aa.AnalysisSettings())
        self.assertEqual(
            [s.growth for s in result.summaries], [s.growth for s in self.expected.summaries]
        )

    def test_saved_temperature_mean_is_used(self):
        metrics = dict(self.fresh)
        metrics["temperature_by_cycle"] = {
            cycle: {"1": {"temps": [], "mean": 150.0 + cycle, "sd": 0.2, "setpoint": 150.0}}
            for cycle in self.fresh["cycles"]
        }
        rows = aa.analyze(metrics, aa.AnalysisSettings()).cycle_rows
        temp_columns = [key for key in rows[0] if key.endswith("_TempMean")]
        self.assertEqual(len(temp_columns), 1)
        self.assertEqual(rows[2][temp_columns[0]], 150.0 + rows[2]["Cycle"])

    def test_missing_outputs_are_reported(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(ValueError, "Condense"):
                load_saved_cycle_metrics(self.ise, Path(empty), self.seq, self.options)


if __name__ == "__main__":
    unittest.main()
