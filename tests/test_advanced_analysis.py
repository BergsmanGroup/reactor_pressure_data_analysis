"""Advanced Analysis core: attribution, exclusion, regression GPC, fits, QA."""

from __future__ import annotations

import copy
import math
import tempfile
import types
import unittest
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")

import _helpers  # noqa: F401  (adds the repository root to sys.path)
import advanced_analysis as aa
from _advanced_fixture import write_advanced_run
from test_advanced_pipeline import make_pipeline

PRECURSOR = (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 5.0)
LEAK = (0.0, 0.0, 0.0, 0.0, 10.0, 0.0, 0.0)
GV = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0)


class LayoutTests(unittest.TestCase):
    def test_roles_and_slot_attribution_for_three_precursors(self):
        phased = {
            "seq1": {"cycles": 2, "valve_rows": [("Bkg", LEAK)]},
            "seq2": {
                "cycles": 3,
                "valve_rows": [
                    ("GV", GV),
                    ("A", PRECURSOR), ("A", LEAK), ("GV", GV),
                    ("B", PRECURSOR), ("GV", GV),
                    ("C", PRECURSOR), ("B", PRECURSOR), ("GV", GV),
                    ("A", PRECURSOR), ("GV", GV),
                ],
            },
        }
        cyc_map = {1: "seq1", 2: "seq1", 3: "seq2", 4: "seq2", 5: "seq2"}
        layouts = aa.build_sequence_layouts(phased, cyc_map, "GV")
        self.assertFalse(layouts["seq1"].has_ise)
        self.assertEqual(layouts["seq1"].baseline_valves, ["Bkg"])
        seq2 = layouts["seq2"]
        self.assertEqual(seq2.precursors, ["A", "B", "C"])
        self.assertEqual(seq2.leak_valves, ["A"])
        self.assertEqual(seq2.slot_labels, ["Unattributed", "A", "B", "B (2)", "A (2)"])
        self.assertEqual(seq2.data_cycles, [3, 4, 5])

    def test_suggestion_splits_dose_and_purge_series_and_skips_conditioning(self):
        def recipe(dose, purge):
            return [("A", (0, 0, 0, dose, 0, 0, purge)), ("GV", GV), ("B", PRECURSOR), ("GV", GV)]

        timings = {2: (1, 5), 3: (2, 5), 4: (4, 5), 5: (2, 10), 6: (2, 20), 7: (2, 40)}
        phased = {"seq1": {"cycles": 2, "valve_rows": [("Bkg", LEAK)]}}
        phased.update({f"seq{n}": {"cycles": 3, "valve_rows": recipe(*t)} for n, t in timings.items()})
        cyc_map = {c: f"seq{(c - 1) // 3 + 1}" for c in range(1, 22)}
        result = types.SimpleNamespace(
            layouts=aa.build_sequence_layouts(phased, cyc_map, "GV"), recipe_signature="sig"
        )
        annotations = aa.suggest_annotations(result)
        self.assertFalse(annotations.sequences["seq1"].include)
        dose = [annotations.sequences[f"seq{n}"] for n in (2, 3, 4)]
        purge = [annotations.sequences[f"seq{n}"] for n in (5, 6, 7)]
        self.assertEqual({a.variable for a in dose}, {"A Dose"})
        self.assertEqual([a.value for a in dose], [1.0, 2.0, 4.0])
        self.assertEqual({a.variable for a in purge}, {"A Purge"})
        self.assertEqual([a.value for a in purge], [10.0, 20.0, 40.0])
        self.assertEqual(annotations.model_for(dose[0].series), aa.FIT_SATURATION)
        self.assertEqual(annotations.model_for(purge[0].series), aa.FIT_EXP_DECAY)


def _reading(cycle, slot, position, thickness, label="A"):
    return aa.Reading(cycle, slot, "seq1", label, label, position, True, thickness=thickness, in_fit=True)


class GrowthFitTests(unittest.TestCase):
    def test_single_slot_fit_matches_simple_regression(self):
        rng = np.random.default_rng(3)
        cycles = np.arange(10, 30)
        thickness = 2.0 + 0.11 * cycles + rng.normal(0, 0.01, cycles.size)
        fit = aa.fit_sequence_growth(
            [_reading(int(c), 0, i, float(t)) for i, (c, t) in enumerate(zip(cycles, thickness))], ["A"]
        )
        slope, intercept, slope_se = aa._linear_fit(cycles.astype(float), thickness)
        self.assertAlmostEqual(fit.gpc, slope, places=12)
        self.assertAlmostEqual(fit.gpc_se, slope_se, places=12)
        self.assertAlmostEqual(fit.half_cycles["A"][0], slope, places=12)
        self.assertAlmostEqual(fit.gpc_ci95, slope_se * 2.101, places=12)

    def test_half_cycles_sum_to_gpc_and_slope_differs_from_mean_layer(self):
        rng = np.random.default_rng(7)
        readings = []
        position = 0
        layers = []
        thickness = 5.0
        previous_full = None
        for cycle in range(1, 13):
            for slot, growth in enumerate((0.3, 0.15, -0.05)):
                thickness += growth
                measured = thickness + rng.normal(0, 0.02)
                readings.append(
                    aa.Reading(cycle, slot, "seq1", "ABC"[slot], "ABC"[slot], position, True, thickness=measured, in_fit=True)
                )
                position += 1
            if previous_full is not None:
                layers.append(measured - previous_full)
            previous_full = measured
        fit = aa.fit_sequence_growth(readings, ["A", "B", "C"])
        halves = [fit.half_cycles[label][0] for label in "ABC"]
        self.assertAlmostEqual(sum(halves), fit.gpc, places=12)
        self.assertAlmostEqual(fit.gpc, 0.40, delta=0.02)
        self.assertLess(fit.gpc_se, np.std(layers, ddof=1))
        self.assertTrue(all(fit.half_cycles[label][1] > 0 for label in "ABC"))
        self.assertAlmostEqual(fit.predict(4, 1), fit.intercept + 4 * fit.gpc + fit.offsets[1])

    def test_fit_needs_two_cycles(self):
        fit = aa.fit_sequence_growth([_reading(1, 0, 0, 1.0)], ["A"])
        self.assertFalse(fit.ok)
        self.assertIn("2 cycles", fit.status)

    def test_perturbed_end_reading_moves_mean_layer_more_than_regression(self):
        thickness = [1.0 + 0.1 * c for c in range(12)]
        thickness[-1] += 0.3
        readings = [_reading(c, 0, c, t) for c, t in enumerate(thickness)]
        fit = aa.fit_sequence_growth(readings, ["A"])
        mean_layer = (thickness[-1] - thickness[0]) / (len(thickness) - 1)
        self.assertGreater(abs(mean_layer - 0.1), abs(fit.gpc - 0.1))

    def test_t_quantile(self):
        self.assertEqual(aa.t_quantile_975(1), 12.706)
        self.assertAlmostEqual(aa.t_quantile_975(60), 2.000, delta=0.002)
        self.assertAlmostEqual(aa.t_quantile_975(1000), 1.962, delta=0.002)


class SeriesFitTests(unittest.TestCase):
    def test_saturation_recovers_parameters(self):
        x = np.array([0.25, 0.5, 1, 2, 4, 8])
        y = 0.1 + 0.6 * (1 - np.exp(-x / 1.5))
        fit = aa.fit_series(x, y, aa.FIT_SATURATION)
        self.assertTrue(fit.ok, fit.status)
        self.assertAlmostEqual(fit.params["y0"][0], 0.1, places=4)
        self.assertAlmostEqual(fit.params["A"][0], 0.6, places=4)
        self.assertAlmostEqual(fit.params["x0"][0], 1.5, places=3)
        self.assertAlmostEqual(fit.derived["x90"][0], 1.5 * math.log(10), places=3)
        np.testing.assert_allclose(fit.predict(x), y, atol=1e-5)

    def test_exponential_decay_recovers_parameters_with_noise(self):
        rng = np.random.default_rng(1)
        x = np.array([2, 5, 10, 20, 40, 80, 120], dtype=float)
        y = 0.5 + 1.2 * np.exp(-x / 15.0) + rng.normal(0, 0.005, x.size)
        fit = aa.fit_series(x, y, aa.FIT_EXP_DECAY)
        self.assertTrue(fit.ok, fit.status)
        self.assertAlmostEqual(fit.params["tau"][0], 15.0, delta=1.0)
        self.assertAlmostEqual(fit.params["c"][0], 0.5, delta=0.02)
        self.assertGreater(fit.params["tau"][1], 0)
        self.assertIn("x_within_10pct", fit.derived)

    def test_too_few_points_and_linear(self):
        self.assertFalse(aa.fit_series([1, 2, 3], [1, 2, 3], aa.FIT_SATURATION).ok)
        linear = aa.fit_series([1, 2, 3, 4], [1.0, 3.1, 4.9, 7.0], aa.FIT_LINEAR)
        self.assertTrue(linear.ok)
        self.assertAlmostEqual(linear.params["b"][0], 1.98, places=6)


class FixtureAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="advanced_analysis_")
        root = Path(cls.folder.name)
        raw, ise = write_advanced_run(root / "run")
        pipe = make_pipeline(raw, root / "out", ise)
        try:
            pipe.condense()
            cls.metrics = pipe.compute_cycle_metrics()
        finally:
            pipe.cleanup()
        cls.result = aa.analyze(cls.metrics)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_regression_gpc_and_half_cycles_by_sequence(self):
        gpc = {s.key: s.growth.gpc for s in self.result.summaries if s.growth is not None}
        for key, expected in {"seq2": 0.5, "seq3": 0.65, "seq4": 0.8, "seq5": 0.65}.items():
            self.assertAlmostEqual(gpc[key], expected, places=9)
            half = self.result.summary(key).growth.half_cycles
            self.assertAlmostEqual(half["BAPMA"][0], 0.2, places=9)
            self.assertAlmostEqual(half["TDIC"][0], expected - 0.2, places=9)
        self.assertIsNone(self.result.summary("seq1").growth)
        self.assertEqual([r.group for r in self.result.repeat_stats], ["R1"])
        self.assertEqual(self.result.repeat_stats[0].sequences, ["seq3", "seq5"])

    def test_first_half_cycle_and_layer_are_excluded_from_statistics(self):
        rows = {row["Cycle"]: row for row in self.result.cycle_rows}
        self.assertAlmostEqual(rows[7]["HalfCycle_TDIC"], 0.95, places=9)
        self.assertIn((7, "HalfCycle_TDIC"), self.result.excluded)
        self.assertIn((7, "Layer"), self.result.excluded)
        self.assertNotIn((7, "HalfCycle_BAPMA"), self.result.excluded)
        stats = self.result.summary("seq3").stats
        self.assertEqual(stats["HalfCycle_TDIC"].n, 3)
        self.assertAlmostEqual(stats["HalfCycle_TDIC"].mean, 0.45, places=9)
        self.assertAlmostEqual(stats["Layer"].mean, 0.65, places=9)
        self.assertEqual(stats["HalfCycle_BAPMA"].n, 4)

    def test_skip_two_half_cycles_moves_regression_start(self):
        result = aa.analyze(self.metrics, aa.AnalysisSettings(skip_half_cycles=2))
        self.assertIn((7, "HalfCycle_BAPMA"), result.excluded)
        self.assertNotIn((8, "Layer"), result.excluded)
        in_fit = [r for r in result.readings if r.sequence == "seq3" and r.in_fit]
        self.assertEqual(in_fit[0].position, 1)
        self.assertAlmostEqual(result.summary("seq3").growth.gpc, 0.65, places=9)

    def test_cycle_table_carries_exposure_and_leak_rates(self):
        row = next(r for r in self.result.cycle_rows if r["Cycle"] == 4)
        exposure = next(e for e in self.metrics["exposure_rows"] if e["cycle number"] == 3)
        self.assertEqual(row["TDIC_Exposure"], exposure["TDIC_exposure"])
        self.assertEqual(row["BAPMA_LeakRate"], exposure["BAPMA_LR_leak_rate"])
        self.assertAlmostEqual(row["Baseline_LeakRate"], exposure_baseline(self.metrics), places=9)
        self.assertAlmostEqual(row["TDIC_ExcessLeakRate"], row["TDIC_LeakRate"] - row["Baseline_LeakRate"])
        self.assertAlmostEqual(row["TDIC_GrowthPerExposure"], row["HalfCycle_TDIC"] / row["TDIC_Exposure"])

    def test_suggestion_finds_dose_series_and_saturation_fit(self):
        annotations = aa.suggest_annotations(self.result)
        self.assertFalse(annotations.sequences["seq1"].include)
        values = [annotations.sequences[k].value for k in ("seq2", "seq3", "seq4", "seq5")]
        self.assertEqual(values, [1.0, 2.0, 4.0, 2.0])
        self.assertEqual(annotations.sequences["seq2"].variable, "TDIC Dose")
        series = annotations.sequences["seq2"].series
        self.assertEqual(annotations.model_for(series), aa.FIT_SATURATION)
        fits = {f.target: f for f in aa.fit_all_series(self.result, annotations)}
        self.assertTrue(fits["GPC"].ok, fits["GPC"].status)
        self.assertEqual(fits["GPC"].n, 4)
        np.testing.assert_allclose(fits["GPC"].predict([1, 2, 4]), [0.5, 0.65, 0.8], atol=1e-6)

    def test_quality_checks_detect_missing_and_extra_readings(self):
        self.assertFalse([q for q in self.result.quality if q.severity == "warning"])
        dropped = copy.copy(self.metrics)
        readings = list(self.metrics["ise_readings"])
        dropped["ise_readings"] = readings[:10] + readings[11:]
        messages = [q.message for q in aa.analyze(dropped).quality]
        self.assertTrue(any("31 readings but the recipe has 32" in m for m in messages), messages)
        self.assertTrue(any("likely a missing or extra reading" in m for m in messages), messages)
        extra = copy.copy(self.metrics)
        extra["ise_readings"] = readings + [(None, 12.0)]
        messages = [q.message for q in aa.analyze(extra).quality]
        self.assertTrue(any("1 reading(s) at the end of the file were not used" in m for m in messages), messages)

    def test_mad_outlier_detection(self):
        values = [(c, 0.45 + 0.01 * (c % 3)) for c in range(1, 9)] + [(9, 0.75)]
        self.assertEqual(aa._mad_outliers(values, 3.5), [9])
        self.assertEqual(aa._mad_outliers(values[:4], 3.5), [])

    def test_sidecar_round_trip_and_stale_signature(self):
        annotations = aa.suggest_annotations(self.result)
        annotations.sequences["seq3"].value = 2.5
        annotations.sequences["seq5"].include = False
        settings = aa.AnalysisSettings(skip_half_cycles=2)
        with tempfile.TemporaryDirectory() as folder:
            path = aa.save_sidecar(aa.sidecar_path(folder, "run"), annotations, settings)
            data = aa.load_sidecar(path)
        loaded, reason = aa.annotations_from_json(data, self.result)
        self.assertEqual(reason, "")
        self.assertEqual(loaded.sequences["seq3"].value, 2.5)
        self.assertFalse(loaded.sequences["seq5"].include)
        self.assertEqual(loaded.series_models, annotations.series_models)
        self.assertEqual(aa.AnalysisSettings.from_dict(data["settings"]).skip_half_cycles, 2)
        data["recipe_signature"] = "other"
        stale, reason = aa.annotations_from_json(data, self.result)
        self.assertIsNone(stale)
        self.assertIn("recipe changed", reason)


def exposure_baseline(run):
    return next(e for e in run["exposure_rows"] if "LeakRate_LR_leak_rate" in e)["LeakRate_LR_leak_rate"]


if __name__ == "__main__":
    unittest.main()
