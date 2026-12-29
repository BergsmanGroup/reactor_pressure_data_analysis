"""Qt Analyze page: open, process, update, and reopen analysis packages."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import matplotlib

matplotlib.use("Agg")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog

from _helpers import REPO_ROOT, sha256_file
from _synthetic_run import write_synthetic_run
from analysis_metadata import parse_experimental_details, sequence_note_text
from analysis_package import AnalysisPackage, export_zip
from analysis_workflow import run_analysis
from data_parser import read_header
from pipeline import ReactorPipeline
from reactor_ui.adapters.analysis_controller import build_processing_snapshot
from reactor_ui.dialogs.ise_align_dialog import IseAlignDialog
from reactor_ui.dialogs.ise_paste_dialog import IsePasteDialog
from reactor_ui.models.analysis_state import AnalysisState
from reactor_ui.pages.analyze_page import AnalyzePage
from reactor_ui.pages.figures_page import FiguresPage

ISE_EXAMPLE = REPO_ROOT / "Example_iSE_data.csv"


class AnalyzePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="qt_analyze_")
        self.root = Path(self.folder.name)
        self.local = self.root / "config_local.json"
        self.default = self.root / "config_default.json"
        self.default.write_text(json.dumps({
            "last_processing_settings": {},
            "last_valve_names": {"InSituReactor": {}},
            "reactors": ["InSituReactor"],
        }), encoding="utf-8")
        self.log = self.root / "valve_name_log.jsonl"
        self.source = write_synthetic_run(self.root / "260101_12h00m__InSituReactor_Test_Reactor1_Data.json")
        self.output = self.root / "package"
        self.state = AnalysisState()
        self.pages = []
        self.page = self.new_page(self.state)
        self.page.source_input.setText(str(self.source))
        self.page.output_input.setText(str(self.output))

    def new_page(self, state):
        page = AnalyzePage(state, settings_path=self.local, default_settings_path=self.default,
                           valve_log_path=self.log)
        self.pages.append(page)
        page.show()
        self.app.processEvents()
        return page

    def tearDown(self):
        for page in self.pages:
            if page.is_busy():
                self.wait(page)
            page.cleanup()
            page.close()
        self.folder.cleanup()

    def wait(self, page=None):
        page = page or self.page
        thread = page._thread
        if thread is not None:
            loop = QEventLoop()
            thread.finished.connect(loop.quit)
            QTimer.singleShot(60000, loop.quit)
            loop.exec()
            self.app.processEvents()
        self.assertFalse(page.is_busy(), "Analyze worker did not finish")
        page._update_plan()

    def load(self, page=None):
        page = page or self.page
        page._load_header()
        self.wait(page)
        self.assertIsNotNone(page.state.source_path, page.log_box.toPlainText())

    def process(self, page=None):
        page = page or self.page
        page._update_plan()
        self.assertTrue(page.process_button.isEnabled(), page.log_box.toPlainText())
        page.process_button.click()
        self.wait(page)
        self.assertIsNotNone(page._package, page.log_box.toPlainText())

    def write_temperature(self) -> Path:
        telemetry = self.root / "temperature.jsonl"
        telemetry.write_text("".join(
            json.dumps({"ts": f"2026-01-01T12:00:{index:02d}",
                        "telemetry": {"zones": {"1": {"pv_c": 25 + index, "sp_abs": 30}}}}) + "\n"
            for index in range(14)
        ), encoding="utf-8")
        return telemetry

    def choose_temperature(self, path: Path) -> None:
        self.page.temperature_mode.setCurrentIndex(1)
        self.page.temperature_files.setText(str(path))

    def results(self, root=None) -> Path:
        return (root or self.output) / "results"

    def test_layout_keeps_log_pinned_and_paths_inside_panel(self):
        self.page.resize(1670, 940)
        self.page.header_status.setText("Loaded: " + "LongRunName_" * 40)
        self.app.processEvents()
        self.assertEqual(self.page.input_column.horizontalScrollBar().maximum(), 0)
        self.assertLessEqual(self.page.options_column.width(), 420)
        self.assertTrue(self.page.options_column.isAncestorOf(self.page.process_button))
        self.assertFalse(self.page.input_column.isAncestorOf(self.page.log_box))
        self.assertFalse(self.page.options_column.isAncestorOf(self.page.log_box))
        self.assertGreaterEqual(self.page.log_card.width(), self.page.content_splitter.width())
        self.assertFalse(self.page.options_body.isVisible())
        self.page.options_toggle.click()
        self.app.processEvents()
        self.assertTrue(self.page.options_body.isVisible())
        self.assertEqual(self.page.options_column.horizontalScrollBar().maximum(), 0)

    def test_process_creates_package_without_touching_raw_data(self):
        before = sha256_file(self.source)
        self.load()
        self.assertEqual(self.page.process_button.text(), "Process")
        self.assertFalse(self.page.export_button.isEnabled())
        self.assertEqual(self.page._valve_fields[7].text(), "TestValve")
        self.assertTrue(self.page._valve_fields[7].isReadOnly())
        self.process()
        self.assertEqual(sha256_file(self.source), before)
        self.assertTrue((self.results() / "cycle_0001.png").is_file())
        self.assertTrue((self.output / "cold" / "raw.zip").is_file())
        self.assertTrue(self.local.is_file())
        self.assertTrue(self.log.is_file())
        self.assertEqual(self.state.output_dir, self.results().resolve())
        self.assertTrue(Path(self.state.last_result["animation"]).is_file())
        self.assertEqual(self.page.process_button.text(), "Up to date")
        self.assertFalse(self.page.process_button.isEnabled())
        self.assertTrue(self.page.export_button.isEnabled())
        self.assertIn("2 cycle plots", self.page.results_label.text())

    def test_figures_save_reopen_and_export_with_package(self):
        self.load()
        self.process()
        figures = FiguresPage(self.state)
        self.addCleanup(figures.close)
        figures.reload()
        self.assertTrue(figures.rows, figures.status.text())
        self.assertIn("TestValve Dose (s)", figures.rows[0])
        self.assertGreaterEqual(
            figures.x.view().minimumWidth(),
            max(figures.x.fontMetrics().horizontalAdvance(figures.x.itemText(i))
                for i in range(figures.x.count())),
        )
        figures.x.setCurrentText("TestValve Dose (s)")
        figures.y.setCurrentText("TestValve Purge (s)")
        figures.curve_label.setText("Test curve")
        figures.add_curve()
        figures.curve_label.setText("Second curve")
        figures.add_curve()
        figures.curve_sequences.setText("nope")
        figures.add_curve()
        self.assertEqual(len(figures.curves), 2)
        self.assertIn("Invalid sequence filter", figures.status.text())
        figures.curve_label.setText("First sequence only")
        figures.curve_sequences.setText("1")
        figures.add_curve()
        self.assertEqual(len(figures.figure.axes[0].lines[2].get_xdata()), 1)
        self.assertEqual(figures.splitter.count(), 3)
        self.assertFalse(figures.splitter.childrenCollapsible())
        figures.title.setText("Title")
        figures.xlabel.setText("Dose")
        figures.ylabel.setText("Purge")
        figures.legend_title.setText("Legend")
        with patch("reactor_ui.pages.figures_page.QInputDialog.getText",
                   return_value=("My figure", True)):
            figures.save_figure()
        self.assertTrue((self.output / "results" / "saved_figures.json").is_file())
        restored = FiguresPage(self.state)
        self.addCleanup(restored.close)
        restored.reload()
        restored.open_figure()
        self.assertEqual(restored.title.text(), "Title")
        self.assertEqual(restored.legend_title.text(), "Legend")
        self.assertEqual(restored.curves[0]["label"], "Test curve")
        self.assertEqual(restored.curves[1]["label"], "Second curve")
        self.assertEqual(restored.curves[2]["sequences"], "1")
        self.assertEqual(len(restored.figure.axes[0].lines[2].get_xdata()), 1)
        restored.rows[0]["TestValve Purge (s)"] = 123
        restored.draw()
        self.assertEqual(restored.figure.axes[0].lines[0].get_ydata()[0], 123)
        with patch("reactor_ui.pages.figures_page.QFileDialog.getSaveFileName",
                   return_value=(str(self.root / "figure.png"), "PNG (*.png)")):
            restored.export_figure()
        self.assertTrue((self.root / "figure.png").is_file())
        archive = export_zip(self.output, self.root / "export.zip", False)
        import zipfile
        with zipfile.ZipFile(archive) as zipped:
            self.assertTrue(any(name.endswith("/results/saved_figures.json") for name in zipped.namelist()))

    def test_pasted_ise_data_is_aligned_processed_and_kept_in_the_package(self):
        def paste(dialog):
            dialog.editor.setPlainText(
                "Parameters vs. Time\nTime (min.)\tThickness # 2\n1.0\t5.5\t\n\t\t\n")
            return QDialog.DialogCode.Accepted

        def later(dialog):
            dialog.start_box.setValue(dialog.start_box.value() + 1)
            return QDialog.DialogCode.Accepted

        self.load()
        with patch.object(IsePasteDialog, "exec", paste):
            self.page.paste_ise_button.click()
        self.assertEqual(self.page.ise_file.text(), "")
        self.assertIn("1 readings, pasted", self.page.ise_status.text())
        with patch.object(IseAlignDialog, "exec", later):
            self.page.align_ise_button.click()
            self.wait()
            self.app.processEvents()
        self.assertEqual(self.page.ise_first_cycle.text(), "2.0", self.page.log_box.toPlainText())

        self.process()
        entry = self.page._package.input("ise")
        self.assertEqual((entry["status"], entry["count"], entry["original_path"]), ("attached", 1, ""))
        self.assertTrue((self.output / "inputs" / "ise_pasted.csv").is_file())
        self.assertEqual(self.page.process_button.text(), "Up to date")
        self.assertNotIn("pasted", self.page.ise_status.text())

    def test_alignment_table_shifts_readings_and_shows_sequence_cycles(self):
        rows = [
            (2, 0), (2, 1),
            (3, 0), (4, 0),
        ]
        cycle_map = {1: "seq1", 2: "seq1", 3: "seq2", 4: "seq2"}
        dialog = IseAlignDialog(rows, cycle_map, [5.1, 5.2, 5.3], 2.5, "Valve7")
        self.addCleanup(dialog.close)

        def row(index):
            return [dialog.table.item(index, col).text()
                    if dialog.table.item(index, col) else ""
                    for col in range(4)]

        self.assertEqual(row(0), ["2", "seq1", "2", ""])
        self.assertEqual(row(1), ["2", "seq1", "2", "5.1"])
        self.assertEqual(row(2), ["3", "seq2", "1", "5.2"])
        self.assertEqual(row(3), ["4", "seq2", "2", "5.3"])
        self.assertEqual(dialog.first_cycle(), 2.5)

        dialog.start_box.setValue(4)
        self.assertEqual(row(2)[3], "")
        self.assertEqual(row(3)[3], "5.1")
        self.assertEqual(row(4)[3], "5.2")
        self.assertEqual(row(5)[3], "5.3")
        self.assertIn("2 beyond", dialog.summary.text())
        self.assertEqual(dialog.first_cycle(), 4.0)

        dialog.start_box.setValue(1)
        self.assertEqual(dialog.table.rowCount(), 4)
        self.assertEqual([row(i)[3] for i in range(4)], ["5.1", "5.2", "5.3", ""])
        dialog.align_end()
        self.assertEqual(dialog.first_cycle(), 2.5)

    def test_alignment_uses_recipe_without_reading_run_data(self):
        self.load()
        self.page._set_pasted_ise(None, [1.5, 2.5])
        self.state.sequences["seq1"]["cycles"] = 4
        seen = []

        def inspect(dialog):
            seen.extend(dialog.rows)
            dialog.start_box.setValue(4)
            return QDialog.DialogCode.Accepted

        with patch("pipeline.stream_pressure", side_effect=AssertionError("run data read")):
            with patch.object(IseAlignDialog, "exec", inspect):
                self.page.align_ise_button.click()
        self.assertEqual(seen, [(1, 0), (2, 0), (3, 0), (4, 0)])
        self.assertEqual(self.page.ise_first_cycle.text(), "4.0")
        self.assertFalse(self.page.is_busy())

    def test_cancel_button_stops_processing(self):
        def wait_for_cancel(request, progress, log, cancel):
            cancel.wait(30)
            return run_analysis(request, progress, log, cancel)

        self.load()
        self.assertFalse(self.page.cancel_button.isEnabled())
        with patch("reactor_ui.pages.analyze_page.run_analysis", wait_for_cancel):
            self.page._update_plan()
            self.page.process_button.click()
            self.assertTrue(self.page.cancel_button.isEnabled())
            self.page.cancel_button.click()
            self.wait()
        self.assertEqual(self.page.progress_label.text(), "Cancelled")
        self.assertIn("no package was created", self.page.log_box.toPlainText())
        self.assertFalse(self.output.exists())
        self.assertFalse(self.page.cancel_button.isEnabled())
        self.assertTrue(self.page.process_button.isEnabled())

    def test_temperature_and_ise_match_direct_pipeline(self):
        self.load()
        telemetry = self.write_temperature()
        self.choose_temperature(telemetry)
        self.page._detect_zones()
        self.wait()
        self.page.ise_file.setText(str(ISE_EXAMPLE))
        self.page.blank_rows.setText("1")

        direct_root = self.root / "direct"
        direct_root.mkdir()
        direct_source = write_synthetic_run(direct_root / self.source.name)
        snapshot = build_processing_snapshot(self.page._inputs(), self.state.header["experimentalDetails"])
        details = parse_experimental_details(self.state.header["experimentalDetails"])
        direct = ReactorPipeline(
            direct_source, str(direct_root / "output"), self.state.sequences, snapshot.to_options(),
            sequence_note_fn=lambda key, phased: sequence_note_text(key, phased, details),
        )
        try:
            expected = direct.run_all(attach_temperature=True, attach_ise=True)
            self.process()
            for name in ("exposure_csv", "thickness_csv"):
                actual = self.results() / Path(expected[name]).name
                self.assertEqual(actual.read_bytes(), Path(expected[name]).read_bytes())
        finally:
            direct.cleanup()

    def test_optional_data_can_be_added_later(self):
        self.load()
        self.process()
        stem = self.source.stem
        self.assertFalse((self.results() / f"{stem}_thickness.csv").exists())

        self.page.ise_file.setText(str(ISE_EXAMPLE))
        self.page._update_plan()
        self.assertEqual(self.page.process_button.text(), "Add iSE and update")
        self.process()
        self.assertTrue((self.results() / f"{stem}_thickness.csv").is_file())
        self.assertEqual(self.page.ise_file.text(), "")

        self.choose_temperature(self.write_temperature())
        self.page._update_plan()
        self.assertEqual(self.page.process_button.text(), "Add temperature and update")
        self.process()
        self.assertEqual(self.page._package.input("temperature")["status"], "attached")
        self.assertEqual(self.page.process_button.text(), "Up to date")
        self.assertEqual(list(self.page._plot_checks), ["1"])

    def test_moved_package_reopens_up_to_date_with_its_settings(self):
        self.load()
        self.page.fps.setText("7")
        self.page.grid_y.setChecked(False)
        self.choose_temperature(self.write_temperature())
        self.page.ise_file.setText(str(ISE_EXAMPLE))
        self.process()
        moved = self.root / "elsewhere" / "package"
        shutil.copytree(self.output, moved)

        other = self.new_page(AnalysisState())
        other.source_input.setText(str(moved))
        self.load(other)
        self.assertEqual(other.fps.text(), "7")
        self.assertFalse(other.grid_y.isChecked())
        self.assertEqual(other.output_input.text(), str(moved.resolve()))
        self.assertEqual(list(other._temperature_checks), ["1"])
        self.assertEqual(other.process_button.text(), "Up to date", other.plan_label.text())
        other.fps.setText("3")
        other._update_plan()
        self.assertEqual(other.process_button.text(), "Update results")
        self.assertTrue(other.process_button.isEnabled())

    def test_existing_package_is_not_overwritten_without_choosing(self):
        self.load()
        self.process()
        manifest = (self.output / "manifest.json").read_bytes()

        with patch.object(self.page, "_ask_existing_package", return_value=None):
            self.page.source_input.setText(str(self.source))
            self.page.output_input.setText(str(self.output))
            self.page._load_header()
        self.assertIsNone(self.state.source_path)
        self.assertEqual((self.output / "manifest.json").read_bytes(), manifest)

        with patch.object(self.page, "_ask_existing_package", return_value="open"):
            self.page._load_header()
            self.wait()
        self.assertIsNotNone(self.page._package)

    def test_hand_edited_results_need_confirmation_to_overwrite(self):
        self.load()
        self.process()
        exposure = self.results() / f"{self.source.stem}_exposure.csv"
        exposure.write_text("edited\n", encoding="utf-8")
        self.page.shift.setText("1")
        self.page._update_plan()
        with patch.object(self.page, "_confirm", return_value=False) as confirm:
            self.page.process()
        confirm.assert_called_once()
        self.assertFalse(self.page.is_busy())
        self.assertEqual(exposure.read_text(encoding="utf-8"), "edited\n")
        with patch.object(self.page, "_confirm", return_value=True):
            self.page.process()
        self.wait()
        self.assertNotEqual(exposure.read_text(encoding="utf-8"), "edited\n")

    def test_header_changes_stay_inside_the_package(self):
        self.load()
        self.process()
        before = sha256_file(self.source)
        header = read_header(self.page._package.data_path)
        header["username"] = "Corrected"
        self.page.process(header=header)
        self.wait()
        self.assertEqual(read_header(self.page._package.data_path)["username"], "Corrected")
        self.assertEqual(self.state.header["username"], "Corrected")
        self.assertEqual(sha256_file(self.source), before)

    def test_export_and_import_zip(self):
        self.load()
        self.process()
        archive = self.root / "export.zip"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(archive), "")):
            self.page._export(False)
        self.wait()
        self.assertTrue(archive.is_file(), self.page.log_box.toPlainText())

        destination = self.root / "imported"
        destination.mkdir()
        other = self.new_page(AnalysisState())
        other.source_input.setText(str(archive))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(destination)):
            self.load(other)
        self.assertEqual(other._package.root.resolve(), (destination / "package").resolve())
        # Results-only export drops raw data; rebuilding needs the original file.
        self.assertFalse(other._package.has_raw())
        self.assertTrue(other.rebuild_action.isEnabled())

    def test_temperature_zone_discovery_is_background_and_selectable(self):
        self.load()
        self.choose_temperature(self.write_temperature())
        self.page._detect_zones()
        self.wait()
        self.assertEqual(list(self.page._temperature_checks), ["1"])
        self.assertTrue(self.page._temperature_checks["1"].isChecked())
        self.assertTrue(self.page._plot_checks["1"].isChecked())
        self.assertIn("1 s", self.page.interval_label.text())


if __name__ == "__main__":
    unittest.main()
