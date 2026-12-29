"""Advanced Analysis figures and export files."""

from __future__ import annotations

import csv
import copy
import tempfile
import unittest
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import _helpers  # noqa: F401  (adds the repository root to sys.path)
import advanced_analysis as aa
import advanced_export as ae
import advanced_plots as ap
from _advanced_fixture import write_advanced_run
from openpyxl import load_workbook
from test_advanced_pipeline import make_pipeline


class AdvancedExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="advanced_export_")
        cls.root = Path(cls.folder.name)
        raw, ise = write_advanced_run(cls.root / "run")
        pipe = make_pipeline(raw, cls.root / "out", ise)
        try:
            pipe.condense()
            cls.metrics = pipe.compute_cycle_metrics()
        finally:
            pipe.cleanup()
        cls.result = aa.analyze(cls.metrics)
        cls.annotations = aa.suggest_annotations(cls.result)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_every_figure_and_metric_option_renders(self):
        series = self.annotations.sequences["seq2"].series
        for spec in ap.FIGURES:
            for metric in ap.metric_options(self.result, spec.key) or [None]:
                for chosen in (ap.ALL_SERIES, series):
                    fig = ap.build_figure(self.result, self.annotations, spec.key, chosen, metric)
                    expected_empty = spec.key == "temperature"
                    self.assertEqual(fig.advanced_empty, expected_empty, (spec.key, metric, chosen))

    def test_figures_without_ise_show_empty_state(self):
        no_ise = copy.copy(self.metrics)
        no_ise["ise_readings"] = []
        no_ise["ise_file_path"] = ""
        result = aa.analyze(no_ise)
        self.assertTrue(ap.build_figure(result, None, "thickness").advanced_empty)
        self.assertTrue(ap.build_figure(result, None, "seq_gpc").advanced_empty)
        self.assertFalse(ap.build_figure(result, None, "exposure").advanced_empty)

    def test_export_writes_tables_workbook_figures_and_sidecar(self):
        out = self.root / "export"
        paths = ae.export_advanced(self.result, self.annotations, out)
        stem = self.result.stem
        for suffix in ("_cycle_metrics.csv", "_sequence_summary.csv", "_series_fits.csv",
                       "_quality_checks.csv", "_advanced_analysis.xlsx", "_advanced_analysis.json"):
            self.assertTrue((out / f"{stem}{suffix}").is_file(), suffix)
        with open(paths["cycle_csv"], encoding="utf-8", newline="") as fh:
            cycle_rows = list(csv.DictReader(fh))
        self.assertEqual(len(cycle_rows), 18)
        self.assertIn("HalfCycle_TDIC", cycle_rows[0])
        with open(paths["sequence_csv"], encoding="utf-8", newline="") as fh:
            seq_rows = {row["Key"]: row for row in csv.DictReader(fh)}
        self.assertAlmostEqual(float(seq_rows["seq4"]["GPC"]), 0.8, places=9)
        self.assertEqual(seq_rows["seq4"]["Value"], "4.0")
        self.assertEqual(seq_rows["seq1"]["Include"], "FALSE")
        workbook = load_workbook(paths["xlsx"], read_only=True)
        self.assertEqual(workbook.sheetnames, ["Cycles", "Sequences", "Fits", "Quality", "Settings"])
        workbook.close()
        names = {p.name for p in paths["figures"]}
        self.assertIn("01_thickness.png", names)
        self.assertTrue(any(name.endswith("_seq_gpc.png") for name in names))
        self.assertFalse(any("temperature" in name for name in names))
        loaded, reason = aa.annotations_from_json(aa.load_sidecar(paths["sidecar"]), self.result)
        self.assertEqual(reason, "")
        self.assertEqual(loaded.sequences["seq4"].value, 4.0)


if __name__ == "__main__":
    unittest.main()
