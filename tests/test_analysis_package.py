"""Analysis package creation, incremental updates, and re-opening."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

from _helpers import REPO_ROOT  # noqa: F401  (puts the repository on sys.path)
from _synthetic_run import write_synthetic_run

from analysis_package import AnalysisPackage, PackageError, export_zip, import_zip, sha256_file
from analysis_workflow import (
    AnalysisRequest,
    OperationCancelled,
    plan_update,
    preview_pipeline,
    run_analysis,
)
from data_parser import collect_temperature_by_cycle, read_header
from pipeline import ProcessingOptions

STEM = "260101_12h00m__InSituReactor_Test_Reactor1_Data"


def write_temperature(path: Path, offset: float = 25.0, minute: int = 0, day: int = 1) -> Path:
    path.write_text("".join(
        json.dumps({"ts": f"2026-01-{day:02d}T12:{minute:02d}:{second:02d}", "telemetry": {"zones": {
            "1": {"pv_c": offset + second, "sp_abs": 30},
            "2": {"pv_c": offset, "sp_abs": 30}}}}) + "\n"
        for second in range(14)
    ), encoding="utf-8")
    return path


class AnalysisWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = write_synthetic_run(self.root / f"{STEM}.json")
        self.ise = Path(shutil.copy(REPO_ROOT / "Example_iSE_data.csv", self.root / "ise.csv"))
        self.temperature = write_temperature(self.root / "temperature.jsonl")
        self.options = ProcessingOptions(valve_names={7: "TestValve"}, fps=2)

    def run_in(self, name: str, **changes) -> dict:
        values = {"package_dir": self.root / name, "options": self.options, "reactor": "Reactor1"}
        values.update(changes)
        return run_analysis(AnalysisRequest(**values))

    def results(self, name: str) -> dict:
        return {
            path.name: sha256_file(path)
            for path in sorted((self.root / name / "results").iterdir())
        }

    def test_cancel_leaves_no_new_package_and_an_old_one_unchanged(self) -> None:
        def cancel_at(message: str, name: str, **changes) -> None:
            cancel = threading.Event()

            def log(text: str) -> None:
                if message in text:
                    cancel.set()

            values = {"package_dir": self.root / name, "options": self.options, "reactor": "Reactor1"}
            values.update(changes)
            with self.assertRaises(OperationCancelled):
                run_analysis(AnalysisRequest(**values), log=log, cancel=cancel)

        def snapshot() -> dict:
            root = self.root / "package"
            return {path.relative_to(root).as_posix(): path.is_file() and sha256_file(path)
                    for path in root.rglob("*")}

        cancel_at("Generating plots", "new", source=self.source)
        self.assertFalse((self.root / "new").exists())

        self.run_in("package", source=self.source)
        before = snapshot()
        for message in ("Generating plots", "Assembling cycle summaries"):
            cancel_at(message, "package", options=replace(self.options, xlim=5.0),
                      ise_path=str(self.ise), temperature_source=[str(self.temperature)])
            self.assertEqual(snapshot(), before)

    def test_create_without_optional_data_leaves_source_untouched(self) -> None:
        before = sha256_file(self.source)
        summary = self.run_in("package", source=self.source)

        self.assertEqual(sha256_file(self.source), before)
        self.assertEqual((summary["temperature"], summary["ise"]), ("none", "none"))
        package = AnalysisPackage.open(self.root / "package" / "manifest.json")
        self.assertEqual(package.verify(), [])
        self.assertTrue(package.has_raw())
        self.assertIn(f"{STEM}_exposure.csv", package.manifest["results"])
        self.assertNotIn(f"{STEM}_thickness.csv", package.manifest["results"])
        self.assertEqual(
            sorted(path.name for path in (self.root / "package").iterdir()),
            ["cold", "data", "manifest.json", "results"],
        )

    def test_appending_data_later_matches_processing_all_at_once(self) -> None:
        self.run_in("together", source=self.source, ise_path=str(self.ise),
                    temperature_source=[str(self.temperature)])
        self.run_in("later", source=self.source)
        package = AnalysisPackage.open(self.root / "later")
        request = AnalysisRequest(self.root / "later", self.options, ise_path=str(self.ise),
                                  temperature_source=[str(self.temperature)])
        self.assertEqual(plan_update(package, request)["label"], "Add data and update")

        run_analysis(request)

        self.assertEqual(self.results("later"), self.results("together"))
        self.assertIn(f"{STEM}_thickness.csv", self.results("later"))
        self.assertEqual(
            sha256_file(self.root / "later" / "data" / f"{STEM}_condensed.json"),
            sha256_file(self.root / "together" / "data" / f"{STEM}_condensed.json"),
        )

    def test_only_affected_results_are_regenerated(self) -> None:
        self.run_in("package", source=self.source, ise_path=str(self.ise))
        package = AnalysisPackage.open(self.root / "package")
        request = AnalysisRequest(self.root / "package", self.options)
        self.assertEqual(plan_update(package, request)["label"], "Up to date")
        self.assertEqual(run_analysis(request)["regenerated"], [])

        request = replace(request, options=replace(self.options, thickness_blank_rows=2))
        self.assertEqual(plan_update(package, request)["stale"], ["thickness"])
        self.assertEqual(run_analysis(request)["regenerated"], ["thickness"])

        request = replace(request, options=replace(request.options, fps=4))
        self.assertEqual(run_analysis(request)["regenerated"], ["animation"])

    def test_incremental_update_matches_full_rebuild_from_cold_storage(self) -> None:
        self.run_in("package", source=self.source, temperature_source=[str(self.temperature)])
        self.source.unlink()
        self.temperature.unlink()
        changed = replace(self.options, shift=0.5, selected_temperature_zones=["2"])
        self.run_in("package", options=changed, ise_path=str(self.ise))
        incremental = self.results("package")
        data = self.root / "package" / "data" / f"{STEM}_condensed.json"
        zones = {zone for bucket in collect_temperature_by_cycle(data).values() for zone in bucket}
        self.assertEqual(zones, {"2"})

        summary = self.run_in("package", options=changed, rebuild=True)

        self.assertEqual(summary["temperature"], "attached")
        self.assertEqual(self.results("package"), incremental)

    def test_unrelated_temperature_logs_are_ignored(self) -> None:
        other = write_temperature(self.root / "other_day.jsonl", day=9)
        summary = self.run_in("package", source=self.source, temperature_source=[str(other)])

        self.assertEqual(summary["temperature"], "ignored")
        self.assertTrue(any("ignored" in warning for warning in summary["warnings"]))
        self.assertFalse(list((self.root / "package" / "cold").glob("temperature_*")))

        # A failed replacement keeps the temperature data already attached.
        self.run_in("package", temperature_source=[str(self.temperature)])
        summary = self.run_in("package", temperature_source=[str(other)])
        self.assertEqual(summary["temperature"], "attached")

    def test_hand_edited_results_need_confirmation(self) -> None:
        self.run_in("package", source=self.source)
        exposure = self.root / "package" / "results" / f"{STEM}_exposure.csv"
        exposure.write_text("edited", encoding="utf-8")
        changed = replace(self.options, leakrate_phase_reduction=0.1)

        with self.assertRaisesRegex(PackageError, "edited by hand"):
            self.run_in("package", options=changed)
        self.assertEqual(exposure.read_text(encoding="utf-8"), "edited")

        self.run_in("package", options=changed, overwrite_edited=True)
        self.assertNotEqual(exposure.read_text(encoding="utf-8"), "edited")

    def test_corrected_header_survives_rebuild(self) -> None:
        self.run_in("package", source=self.source)
        data = self.root / "package" / "data" / f"{STEM}_condensed.json"
        header = dict(read_header(data), username="Corrected", startTime="changed")
        self.run_in("package", header=header)
        self.run_in("package", rebuild=True)

        updated = read_header(data)
        self.assertEqual(updated["username"], "Corrected")
        self.assertEqual(updated["startTime"], read_header(self.source)["startTime"])

    def test_failed_processing_leaves_no_package(self) -> None:
        with self.assertRaises(PackageError):
            self.run_in("package", source=self.source, ise_path=str(self.root / "missing.csv"))
        self.assertFalse((self.root / "package").exists())

    def test_export_and_import_move_the_package(self) -> None:
        self.run_in("package", source=self.source, ise_path=str(self.ise))
        archive = export_zip(self.root / "package", self.root / "shared.zip", include_cold=False)
        target = self.root / "elsewhere"
        target.mkdir()

        package = AnalysisPackage.open(import_zip(archive, target))

        self.assertEqual(package.verify(), [])
        self.assertFalse(package.has_raw())
        pipeline = preview_pipeline(package, self.options, str(package.results_dir))
        self.assertEqual(len(pipeline.cycle_points), 2)

    def test_preview_uses_the_same_baseline_and_axes_as_saved_plots(self) -> None:
        self.run_in("package", source=self.source)
        package = AnalysisPackage.open(self.root / "package")
        pipeline = preview_pipeline(package, self.options, str(package.results_dir))

        for cycle, points in pipeline.cycle_points.items():
            axes = pipeline.preview_cycle(cycle).axes[0]
            plotted = [y for line in axes.lines for y in line.get_ydata()]
            self.assertEqual(max(plotted), max(p for _, p in points))
            self.assertEqual(axes.get_ylim()[1], pipeline.ylim_val)

    def test_import_rejects_paths_outside_the_package(self) -> None:
        archive = self.root / "bad.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("package/manifest.json", "{}")
            handle.writestr("package/../escaped.txt", "x")

        with self.assertRaisesRegex(PackageError, "Unsafe path"):
            import_zip(archive)
        self.assertFalse((self.root / "escaped.txt").exists())


if __name__ == "__main__":
    unittest.main()
