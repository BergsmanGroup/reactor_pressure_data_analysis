"""Advanced Analysis page: compute, edit annotations, figures, export."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import matplotlib

matplotlib.use("Agg")

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import QApplication

import _helpers  # noqa: F401  (adds the repository root to sys.path)
from _advanced_fixture import VALVE_NAMES, write_advanced_run
from data_parser import read_header
from pipeline import ProcessingOptions, ReactorPipeline
from reactor_ui.models.analysis_state import AnalysisState
from reactor_ui.pages.advanced_analysis_page import AdvancedAnalysisPage
from reactor_ui.pages.analyze_page import AnalyzePage
from sequence_utils import convert_sequence


class AdvancedAnalysisPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="qt_advanced_")
        self.root = Path(self.folder.name)
        default = self.root / "default.json"
        default.write_text(
            json.dumps(
                {
                    "last_processing_settings": {"write_condensed_json": False, "add_temperature": False},
                    "last_valve_names": {},
                    "reactors": ["InSituReactor"],
                }
            ),
            encoding="utf-8",
        )
        self.raw, self.ise = write_advanced_run(self.root / "run")
        self.output = self.root / "output"
        self.state = AnalysisState()
        self.analyze = AnalyzePage(
            self.state,
            settings_path=self.root / "local.json",
            default_settings_path=default,
            valve_log_path=self.root / "valves.jsonl",
        )
        self.page = AdvancedAnalysisPage(self.state, self.analyze)
        self.page.resize(1300, 1600)
        self.page.show()
        self.analyze.source_input.setText(str(self.raw))
        self.analyze.output_input.setText(str(self.output))
        self.analyze._load_header()
        self.wait_for_worker()
        self.analyze.ise_file.setText(str(self.ise))

    def tearDown(self):
        self.wait_for_worker()
        self.analyze.cleanup()
        self.page.close()
        self.analyze.close()
        self.folder.cleanup()

    def wait_for_worker(self):
        thread = self.analyze._thread
        if thread is not None:
            loop = QEventLoop()
            thread.finished.connect(loop.quit)
            QTimer.singleShot(60000, loop.quit)
            loop.exec()
            self.app.processEvents()
            self.assertFalse(self.state.busy)

    def condense(self):
        self.analyze._run_action("condense")
        self.wait_for_worker()
        self.app.processEvents()

    def compute(self):
        self.assertTrue(self.page.compute_button.isEnabled(), self.analyze.log_box.toPlainText())
        self.page.compute_button.click()
        self.assertTrue(self.state.busy)
        self.assertFalse(self.page.compute_button.isEnabled())
        self.assertFalse(self.page.export_button.isEnabled())
        self.wait_for_worker()
        self.assertIsNotNone(self.page.result, self.analyze.log_box.toPlainText())

    def cell(self, key: str, column: str):
        model = self.page.sequence_model
        row = next(r for r in range(model.rowCount()) if model.key(r) == key)
        return model.index(row, model.columns.index(column))

    def test_compute_requires_condense(self):
        self.assertFalse(self.page.compute_button.isEnabled())
        self.page.compute()
        self.assertIsNone(self.page.result)
        self.assertIn("run Condense", self.analyze.log_box.toPlainText())

    def test_load_saved_results_without_condense(self):
        seq = convert_sequence(read_header(self.raw)["valveSequence"])
        options = ProcessingOptions(
            valve_names=dict(VALVE_NAMES), write_condensed_json=True, add_ise=True,
            ise_file_path=str(self.ise), fps=20,
        )
        pipe = ReactorPipeline(self.raw, str(self.output), seq, options)
        try:
            pipe.run_all()
        finally:
            pipe.cleanup()
        condensed = self.raw.with_name(f"{self.raw.stem}_condensed.json")
        self.analyze.source_input.setText(str(condensed))
        self.analyze._load_header()
        self.wait_for_worker()
        self.analyze.ise_file.setText("")
        self.app.processEvents()

        self.assertFalse(self.page.compute_button.isEnabled())
        self.assertTrue(self.page.load_saved_button.isEnabled())
        self.page.load_saved_button.click()
        self.wait_for_worker()
        self.assertIsNotNone(self.page.result, self.analyze.log_box.toPlainText())
        self.assertEqual(self.page.cycle_model.rowCount(), 18)
        self.assertEqual(self.state.pipeline.stage if self.state.pipeline else "none", "none")
        self.assertIn("saved results", self.page.inputs_label.text())
        self.assertTrue(any(s.growth for s in self.page.result.summaries))

    def test_compute_edit_figure_export_and_restore(self):
        self.condense()
        self.compute()
        self.assertIs(self.state.advanced_result, self.page.result)
        self.assertEqual(self.page.cycle_model.rowCount(), 18)
        self.assertEqual(self.page.sequence_model.rowCount(), 5)
        gpc = float(self.page.sequence_model.rows[3]["GPC"])
        self.assertAlmostEqual(gpc, 0.8, places=9)
        self.assertEqual(self.cell("seq4", "Value").data(), "4")
        self.assertEqual(self.cell("seq4", "Fit").data(), "Saturation")

        model = self.page.sequence_model
        self.assertFalse(model.setData(self.cell("seq4", "Value"), "abc"))
        self.assertTrue(model.setData(self.cell("seq4", "Value"), "5"))
        self.assertEqual(self.page.annotations.sequences["seq4"].value, 5.0)
        self.assertTrue(model.setData(self.cell("seq5", "Include"), Qt.CheckState.Unchecked.value, Qt.ItemDataRole.CheckStateRole))
        self.assertFalse(self.page.annotations.sequences["seq5"].include)

        self.page.figure_combo.setCurrentIndex(self.page.figure_combo.findData("seq_gpc"))
        self.app.processEvents()
        ax = self.page.figure.axes[0]
        xs = sorted({round(float(x), 6) for line in ax.lines for x in line.get_xdata() if line.get_marker() == "o"})
        self.assertEqual(xs, [1.0, 2.0, 5.0])

        self.page.skip_half.setValue(2)
        self.assertEqual(self.page.result.settings.skip_half_cycles, 2)
        self.assertEqual(self.page.annotations.sequences["seq4"].value, 5.0)

        self.page.export_button.click()
        self.wait_for_worker()
        stem = self.raw.stem
        for name in (f"{stem}_cycle_metrics.csv", f"{stem}_advanced_analysis.xlsx", f"{stem}_advanced_analysis.json"):
            self.assertTrue((self.output / name).is_file(), name)
        self.assertTrue(any((self.output / "advanced_figures").glob("*.png")))
        self.assertIn("Exported", self.page.status.text())

        self.page.skip_half.setValue(1)
        self.page._save_sidecar()
        self.page.annotations.sequences["seq4"].value = 9.0
        self.compute()
        self.assertEqual(self.page.annotations.sequences["seq4"].value, 5.0)
        self.assertFalse(self.page.annotations.sequences["seq5"].include)
        self.assertTrue(any("Restored" in self.page.quality_list.item(i).text() for i in range(self.page.quality_list.count())))

        self.condense()
        self.assertIsNone(self.page.result)
        self.assertIsNone(self.state.advanced_result)
        self.assertEqual(self.page.sequence_model.rowCount(), 0)


if __name__ == "__main__":
    unittest.main()
