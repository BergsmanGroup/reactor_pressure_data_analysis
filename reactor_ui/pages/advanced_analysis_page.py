"""Advanced Analysis: per-cycle and per-sequence growth, exposure and leak-rate metrics."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

import advanced_analysis as aa
import advanced_export as ae
import advanced_plots as ap
from reactor_ui.models.analysis_state import AnalysisState
from reactor_ui.models.cycle_metrics_model import CycleMetricsModel
from reactor_ui.models.sequence_summary_model import FitDelegate, SequenceSummaryModel, tsv
from reactor_ui.widgets.card import Card
from reactor_ui.widgets.page_header import PageHeader
from saved_metrics import load_saved_cycle_metrics

if TYPE_CHECKING:
    from reactor_ui.pages.analyze_page import AnalyzePage

_IDLE_HINT = "Run Condense on Analyze and choose Compute Metrics, or choose Load Saved Results."


def _selection_tsv(view: QTableView) -> str:
    indexes = view.selectionModel().selectedIndexes() if view.selectionModel() else []
    if not indexes:
        return ""
    model = view.model()
    rows = sorted({i.row() for i in indexes})
    columns = sorted({i.column() for i in indexes})
    selected = {(i.row(), i.column()) for i in indexes}
    headers = [str(model.headerData(c, Qt.Orientation.Horizontal)) for c in columns]
    body = [
        [model.data(model.index(r, c)) if (r, c) in selected else "" for c in columns]
        for r in rows
    ]
    return tsv(headers, body)


class AdvancedAnalysisPage(QWidget):
    def __init__(self, state: AnalysisState, analyze: AnalyzePage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.analyze = analyze
        self.metrics: dict | None = None
        self.result: aa.AdvancedAnalysisResult | None = None
        self.annotations: aa.AnnotationSet | None = None
        self.notices: list[aa.QualityIssue] = []
        self._output_dir: Path | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        self.header = PageHeader(
            "Advanced Analysis",
            "Per-cycle and per-sequence growth, exposure and leak-rate metrics from the header recipe and iSE data.",
            self,
        )
        layout.addWidget(self.header)

        inputs = Card("Inputs & Settings", self, accent="info")
        self.inputs_label = QLabel(inputs)
        self.inputs_label.setWordWrap(True)
        self.inputs_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.inputs_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        inputs.add_widget(self.inputs_label)

        settings_widget = QWidget(inputs)
        self.settings_layout = QGridLayout(settings_widget)
        self.settings_layout.setContentsMargins(0, 0, 0, 0)
        self.skip_half_label = QLabel("Exclude leading half-cycles", settings_widget)
        self.skip_half = QSpinBox(settings_widget)
        self.skip_half.setRange(0, 50)
        self.skip_half.setValue(1)
        self.skip_half.setAccessibleName("Exclude leading half-cycles per sequence")
        self.skip_half.setToolTip(
            "Half-cycles at the start of each sequence excluded from statistics and the regression "
            "(contaminated by the previous sequence). 1 drops the first half-cycle and first layer."
        )
        self.skip_pressure_label = QLabel("Exclude leading cycles (pressure)", settings_widget)
        self.skip_pressure = QSpinBox(settings_widget)
        self.skip_pressure.setRange(0, 1000)
        self.skip_pressure.setAccessibleName("Exclude leading cycles from pressure statistics")
        self.outlier_label = QLabel("Outlier threshold (MAD)", settings_widget)
        self.outlier = QDoubleSpinBox(settings_widget)
        self.outlier.setRange(0.0, 50.0)
        self.outlier.setSingleStep(0.5)
        self.outlier.setValue(3.5)
        self.outlier.setAccessibleName("Outlier threshold in robust standard deviations; 0 disables")
        for label in (self.skip_half_label, self.skip_pressure_label, self.outlier_label):
            label.setWordWrap(True)
        for spin in (self.skip_half, self.skip_pressure, self.outlier):
            spin.setMaximumWidth(110)
            spin.valueChanged.connect(self._settings_changed)
        inputs.add_widget(settings_widget)

        buttons = QWidget(inputs)
        self.compute_button = QPushButton("Compute Metrics", buttons)
        self.compute_button.setObjectName("primaryButton")
        self.compute_button.clicked.connect(self.compute)
        self.load_saved_button = QPushButton("Load Saved Results", buttons)
        self.load_saved_button.setToolTip(
            "Skip Condense: read the cycle summaries saved in a condensed file (Run All / Generate Outputs with "
            "'Write condensed data JSON') plus the exposure/thickness CSVs in the Analyze output directory."
        )
        self.load_saved_button.clicked.connect(self.load_saved)
        self.export_button = QPushButton("Export", buttons)
        self.export_button.setProperty("actionTone", "success")
        self.export_button.clicked.connect(self.export)
        self.open_button = QPushButton("Open Output Directory", buttons)
        self.open_button.clicked.connect(self._open_directory)
        self._button_rows = [
            (
                QGridLayout(buttons),
                (self.compute_button, self.load_saved_button, self.export_button, self.open_button),
            )
        ]
        inputs.add_widget(buttons)
        self.status = QLabel(_IDLE_HINT, inputs)
        self.status.setObjectName("mutedText")
        self.status.setWordWrap(True)
        inputs.add_widget(self.status)
        layout.addWidget(inputs)

        sequences = Card("Sequence Table", self)
        seq_buttons = QWidget(sequences)
        self.autofill_button = QPushButton("Auto-fill Variables", seq_buttons)
        self.autofill_button.setToolTip("Replace Include/Series/Variable/Value/Unit/Fit with suggestions from the header recipe")
        self.autofill_button.clicked.connect(self._autofill)
        self.clear_button = QPushButton("Clear Variables", seq_buttons)
        self.clear_button.clicked.connect(self._clear_variables)
        self.copy_sequences_button = QPushButton("Copy Table", seq_buttons)
        self.copy_sequences_button.clicked.connect(lambda: self._copy(self.sequence_model.to_tsv()))
        self._button_rows.append(
            (QGridLayout(seq_buttons), (self.autofill_button, self.clear_button, self.copy_sequences_button))
        )
        sequences.add_widget(seq_buttons)
        hint = QLabel(
            "Include, Series, Variable, Value, Unit and Fit are editable. Value is the independent variable "
            "for the per-sequence figures and fits; Fit applies to the whole series.",
            sequences,
        )
        hint.setObjectName("mutedText")
        hint.setWordWrap(True)
        sequences.add_widget(hint)
        self.sequence_model = SequenceSummaryModel(self)
        self.sequence_model.annotations_changed.connect(self._annotations_changed)
        self.sequence_view = self._table(sequences, self.sequence_model, 240)
        self.sequence_view.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        self._fit_delegate = FitDelegate(self.sequence_view)
        sequences.add_widget(self.sequence_view, 1)
        self.fits_label = QLabel(sequences)
        self.fits_label.setWordWrap(True)
        self.fits_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.fits_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        sequences.add_widget(self.fits_label)
        layout.addWidget(sequences, 1)

        cycles = Card("Cycle Table", self)
        cycle_buttons = QWidget(cycles)
        cycle_row = QHBoxLayout(cycle_buttons)
        cycle_row.setContentsMargins(0, 0, 0, 0)
        self.toggle_cycles_button = QPushButton("Show Cycle Table", cycle_buttons)
        self.toggle_cycles_button.setCheckable(True)
        self.toggle_cycles_button.toggled.connect(self._toggle_cycles)
        self.copy_cycles_button = QPushButton("Copy Table", cycle_buttons)
        self.copy_cycles_button.clicked.connect(lambda: self._copy(self.cycle_model.to_tsv()))
        cycle_row.addWidget(self.toggle_cycles_button)
        cycle_row.addWidget(self.copy_cycles_button)
        cycle_row.addStretch(1)
        cycles.add_widget(cycle_buttons)
        self.cycle_model = CycleMetricsModel(self)
        self.cycle_view = self._table(cycles, self.cycle_model, 260)
        self.cycle_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.cycle_view.setVisible(False)
        cycles.add_widget(self.cycle_view, 1)
        layout.addWidget(cycles)

        figures = Card("Figures", self, accent="success")
        figure_controls = QWidget(figures)
        self.figure_layout = QGridLayout(figure_controls)
        self.figure_layout.setContentsMargins(0, 0, 0, 0)
        self.figure_combo = QComboBox(figure_controls)
        self.figure_combo.setAccessibleName("Figure")
        for spec in ap.FIGURES:
            self.figure_combo.addItem(spec.title, spec.key)
        self.series_combo = QComboBox(figure_controls)
        self.series_combo.setAccessibleName("Series filter")
        self.metric_combo = QComboBox(figure_controls)
        self.metric_combo.setAccessibleName("Figure metric")
        for combo in (self.figure_combo, self.series_combo, self.metric_combo):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(14)
        self.figure_combo.currentIndexChanged.connect(self._figure_changed)
        self.series_combo.currentIndexChanged.connect(self._redraw)
        self.metric_combo.currentIndexChanged.connect(self._redraw)
        self._figure_widgets = (
            QLabel("Figure", figure_controls), self.figure_combo,
            QLabel("Series", figure_controls), self.series_combo,
            QLabel("Metric", figure_controls), self.metric_combo,
        )
        figures.add_widget(figure_controls)
        self.figure = Figure(figsize=(9.0, 5.2), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(420)
        self.canvas.setAccessibleName("Advanced analysis figure")
        self.toolbar = NavigationToolbar2QT(self.canvas, figures)
        figures.add_widget(self.toolbar)
        figures.add_widget(self.canvas, 1)
        layout.addWidget(figures, 2)

        quality = Card("Quality Checks", self, accent="warning")
        self.quality_list = QListWidget(quality)
        self.quality_list.setWordWrap(True)
        self.quality_list.setMinimumHeight(110)
        self.quality_list.setAccessibleName("Quality checks")
        quality.add_widget(self.quality_list, 1)
        layout.addWidget(quality)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(800)
        self._save_timer.timeout.connect(self._save_sidecar)

        self.set_compact(False)
        self.state.changed.connect(self._state_changed)
        self.state.busy_changed.connect(lambda _busy: self._update_controls())
        self._show_result()

    # ------------------------------------------------------------------ layout

    def _table(self, parent: QWidget, model, height: int) -> QTableView:
        view = QTableView(parent)
        view.setModel(model)
        view.setMinimumHeight(height)
        view.setAlternatingRowColors(True)
        view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        view.horizontalHeader().setStretchLastSection(False)
        view.verticalHeader().setDefaultSectionSize(24)
        shortcut = QShortcut(QKeySequence.StandardKey.Copy, view)
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut.activated.connect(lambda v=view: self._copy(_selection_tsv(v)))
        return view

    def set_compact(self, compact: bool) -> None:
        self.header.set_compact(compact)
        settings = (
            self.skip_half_label, self.skip_half,
            self.skip_pressure_label, self.skip_pressure,
            self.outlier_label, self.outlier,
        )
        for widget in settings:
            self.settings_layout.removeWidget(widget)
        per_row = 2 if compact else 6
        for position, widget in enumerate(settings):
            self.settings_layout.addWidget(widget, position // per_row, position % per_row)
        for column in range(7):
            self.settings_layout.setColumnStretch(column, int(column == per_row))
        for widget in self._figure_widgets:
            self.figure_layout.removeWidget(widget)
        per_row = 2 if compact else 6
        for position, widget in enumerate(self._figure_widgets):
            self.figure_layout.addWidget(widget, position // per_row, position % per_row)
        for column in range(7):
            self.figure_layout.setColumnStretch(column, int(column == per_row))
        for grid, row_buttons in self._button_rows:
            grid.setContentsMargins(0, 0, 0, 0)
            for button in row_buttons:
                grid.removeWidget(button)
            per_row = 2 if compact else len(row_buttons)
            for position, button in enumerate(row_buttons):
                grid.addWidget(button, position // per_row, position % per_row)
            for column in range(len(row_buttons) + 1):
                grid.setColumnStretch(column, int(column == per_row))

    # ------------------------------------------------------------- operations

    def settings(self) -> aa.AnalysisSettings:
        return aa.AnalysisSettings(
            skip_half_cycles=self.skip_half.value(),
            skip_pressure_cycles=self.skip_pressure.value(),
            outlier_mad=self.outlier.value(),
        )

    def compute(self) -> None:
        pipeline = self.analyze.prepare_analysis_pipeline()
        if pipeline is None:
            self.status.setText("Could not compute metrics; see the Analyze log for details.")
            return
        output_dir = Path(pipeline.out_dir)

        def operation(progress, log):
            log("Computing advanced metrics (no plots are rendered)...")
            return pipeline.compute_cycle_metrics(progress_cb=progress, log_cb=log)

        def finished(metrics: object) -> None:
            if not isinstance(metrics, dict):
                raise TypeError("Advanced metrics did not return a dictionary.")
            self.metrics = metrics
            self._output_dir = output_dir
            self._analyze(restore=True)
            self.analyze.log("Advanced metrics computed.")

        self.status.setText("Computing metrics...")
        self.analyze.run_operation("Compute advanced metrics", operation, finished)

    def load_saved(self) -> None:
        prepared = self.analyze.prepare_saved_inputs()
        if prepared is None:
            self.status.setText("Could not load saved results; see the Analyze log for details.")
            return
        source, output_dir, options, recipe = prepared

        def operation(progress, log):
            return load_saved_cycle_metrics(source, output_dir, recipe, options, progress_cb=progress, log_cb=log)

        def finished(metrics: object) -> None:
            if not isinstance(metrics, dict):
                raise TypeError("Saved results did not return a dictionary.")
            self.metrics = metrics
            self._output_dir = output_dir
            self._analyze(restore=True)
            self.analyze.log("Saved results loaded into Advanced Analysis.")

        self.status.setText("Loading saved results...")
        self.analyze.run_operation("Load saved advanced inputs", operation, finished)

    def _analyze(self, restore: bool) -> None:
        if self.metrics is None:
            return
        settings = self.settings()
        sidecar = None
        if restore and self._output_dir is not None:
            sidecar = aa.load_sidecar(aa.sidecar_path(self._output_dir, str(self.metrics.get("stem", ""))))
            if sidecar is not None:
                saved = aa.AnalysisSettings.from_dict(sidecar.get("settings"))
                self._set_settings(saved)
                settings = saved
        self.result = aa.analyze(self.metrics, settings)
        self.notices = []
        if restore or self.annotations is None:
            annotations = None
            if sidecar is not None:
                annotations, reason = aa.annotations_from_json(sidecar, self.result)
                if annotations is None:
                    self.notices.append(aa.QualityIssue("info", f"Saved sequence entries were not restored: {reason}."))
                else:
                    self.notices.append(aa.QualityIssue("info", "Restored saved sequence entries."))
            self.annotations = annotations or aa.suggest_annotations(self.result)
        self.state.advanced_result = self.result
        self._show_result()

    def _set_settings(self, settings: aa.AnalysisSettings) -> None:
        for spin, value in (
            (self.skip_half, settings.skip_half_cycles),
            (self.skip_pressure, settings.skip_pressure_cycles),
            (self.outlier, settings.outlier_mad),
        ):
            spin.blockSignals(True)
            spin.setValue(value)
            spin.blockSignals(False)

    def _settings_changed(self, *_args) -> None:
        if self.metrics is not None and self.result is not None:
            self._analyze(restore=False)
            self._schedule_save()

    def export(self) -> None:
        if self.result is None or self.annotations is None or self._output_dir is None:
            self.status.setText("Compute metrics before exporting.")
            return
        result, annotations, out = self.result, copy.deepcopy(self.annotations), self._output_dir

        def operation(progress, log):
            return ae.export_advanced(result, annotations, out, lambda f: progress(100 * f), log)

        def finished(paths: object) -> None:
            figures = len(paths.get("figures", [])) if isinstance(paths, dict) else 0
            self.status.setText(f"Exported tables, workbook and {figures} figure(s) to {out}")

        self._save_timer.stop()
        self.analyze.run_operation("Export advanced analysis", operation, finished)

    # --------------------------------------------------------------- display

    def _show_result(self) -> None:
        self.sequence_model.set_analysis(self.result, self.annotations)
        self.cycle_model.set_result(self.result)
        if "Fit" in self.sequence_model.columns:
            self.sequence_view.setItemDelegateForColumn(self.sequence_model.columns.index("Fit"), self._fit_delegate)
        self.sequence_view.resizeColumnsToContents()
        self.cycle_view.resizeColumnsToContents()
        for view in (self.sequence_view, self.cycle_view):
            for column in range(view.model().columnCount()):
                view.setColumnWidth(column, min(view.columnWidth(column), 260))
        self._refresh_series_combo()
        self._figure_changed()
        self._refresh_quality()
        self._refresh_inputs()
        self._update_controls()
        if self.result is not None:
            ise = f"{self.result.ise_reading_count} iSE reading(s)" if self.result.ise_reading_count else "no iSE data"
            self.status.setText(
                f"{len(self.result.cycle_rows)} cycle(s), {len(self.result.summaries)} sequence(s), {ise}."
            )

    def _refresh_series_combo(self) -> None:
        current = self.series_combo.currentData()
        self.series_combo.blockSignals(True)
        self.series_combo.clear()
        self.series_combo.addItem("All series", ap.ALL_SERIES)
        for name in self.annotations.series_names() if self.annotations else []:
            self.series_combo.addItem(name, name)
        position = self.series_combo.findData(current)
        self.series_combo.setCurrentIndex(max(0, position))
        self.series_combo.blockSignals(False)

    def _figure_changed(self, *_args) -> None:
        key = self.figure_combo.currentData()
        current = self.metric_combo.currentText()
        options = ap.metric_options(self.result, key) if self.result is not None else []
        self.metric_combo.blockSignals(True)
        self.metric_combo.clear()
        self.metric_combo.addItems(options)
        if current in options:
            self.metric_combo.setCurrentText(current)
        self.metric_combo.blockSignals(False)
        self.metric_combo.setEnabled(bool(options) and not self.state.busy)
        self._redraw()

    def _redraw(self, *_args) -> None:
        if self.result is None:
            self.figure.clear()
            ax = self.figure.add_subplot(111)
            ax.text(0.5, 0.5, _IDLE_HINT, ha="center", va="center",
                    transform=ax.transAxes, color="0.4")
            ax.set_xticks([])
            ax.set_yticks([])
        else:
            ap.build_figure(
                self.result,
                self.annotations,
                self.figure_combo.currentData(),
                self.series_combo.currentData() or ap.ALL_SERIES,
                self.metric_combo.currentText() or None,
                fig=self.figure,
            )
        self.canvas.draw_idle()

    def _refresh_quality(self) -> None:
        self.quality_list.clear()
        if self.result is None:
            self._set_fits_text([])
            return
        fits = aa.fit_all_series(self.result, self.annotations or aa.AnnotationSet())
        issues = self.notices + self.result.quality + aa.fit_quality_issues(fits)
        if not issues:
            self.quality_list.addItem("No issues detected.")
        for issue in issues:
            self.quality_list.addItem(issue.text())
        self._set_fits_text(fits)

    def _set_fits_text(self, fits: list[aa.SeriesFit]) -> None:
        lines = [f"<b>{f.series}</b> · {f.target}: {f.describe()}" for f in fits if f.target == "GPC"]
        self.fits_label.setText("<br>".join(lines) if lines else "")
        self.fits_label.setVisible(bool(lines))

    def _refresh_inputs(self) -> None:
        pipeline = self.state.pipeline
        options = pipeline.options if pipeline is not None else None
        stage = pipeline.stage if pipeline is not None else "none"
        lines = [
            f"Source: {self.state.source_path or '(not loaded)'}",
            f"Condense stage: {stage}",
        ]
        if options is not None:
            ise = options.ise_file_path or "(none)"
            lines.append(f"iSE file: {ise} · valve {options.ise_valve} · first iSE cycle {options.ise_first_cycle:g}")
        lines.append(f"Output directory: {self.state.output_dir or '(not selected)'}")
        if self.metrics is not None and self.metrics.get("loaded_from_saved"):
            lines.append("Metrics source: saved results (cycle summaries / output CSVs), not recomputed.")
        lines.append(
            "Change these on the Analyze page; Compute Metrics uses the current Analyze inputs, "
            "Load Saved Results reuses an earlier session's condensed file and output directory."
        )
        self.inputs_label.setText("\n".join(lines))

    def _update_controls(self) -> None:
        busy = self.state.busy
        pipeline = self.state.pipeline
        ready = self.state.source_path is not None and pipeline is not None and pipeline.stage != "none"
        has_result = self.result is not None
        self.compute_button.setEnabled(ready and not busy)
        self.load_saved_button.setEnabled(self.state.source_path is not None and not busy)
        self.export_button.setEnabled(has_result and not busy)
        self.open_button.setEnabled(
            not busy and self.state.output_dir is not None and self.state.output_dir.is_dir()
        )
        for widget in (self.autofill_button, self.clear_button, self.copy_sequences_button, self.copy_cycles_button):
            widget.setEnabled(has_result and not busy)
        self.sequence_view.setEnabled(not busy)
        for widget in (self.skip_half, self.skip_pressure, self.outlier, self.figure_combo, self.series_combo):
            widget.setEnabled(not busy)
        self.toolbar.setEnabled(not busy)

    # --------------------------------------------------------------- actions

    def _annotations_changed(self) -> None:
        self._refresh_series_combo()
        self._redraw()
        self._refresh_quality()
        self._schedule_save()

    def _autofill(self) -> None:
        if self.result is None:
            return
        self.annotations = aa.suggest_annotations(self.result)
        self.sequence_model.set_analysis(self.result, self.annotations)
        self._annotations_changed()

    def _clear_variables(self) -> None:
        if self.result is None or self.annotations is None:
            return
        for annotation in self.annotations.sequences.values():
            annotation.series = annotation.variable = annotation.unit = ""
            annotation.value = None
        self.annotations.series_models = {}
        self.sequence_model.set_analysis(self.result, self.annotations)
        self._annotations_changed()

    def _schedule_save(self) -> None:
        if self._output_dir is not None and self._output_dir.is_dir():
            self._save_timer.start()

    def _save_sidecar(self) -> None:
        if self.result is None or self.annotations is None or self._output_dir is None:
            return
        try:
            aa.save_sidecar(aa.sidecar_path(self._output_dir, self.result.stem), self.annotations, self.result.settings)
        except OSError as exc:
            self.analyze.log(f"WARNING: could not save advanced-analysis entries: {exc}")

    def _copy(self, text: str) -> None:
        if text:
            QGuiApplication.clipboard().setText(text)
            self.status.setText("Copied to the clipboard (tab-separated).")

    def _toggle_cycles(self, shown: bool) -> None:
        self.cycle_view.setVisible(shown)
        self.toggle_cycles_button.setText("Hide Cycle Table" if shown else "Show Cycle Table")

    def _open_directory(self) -> None:
        path = self._output_dir or self.state.output_dir
        if path is None or not path.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status.setText(f"ERROR: could not open output directory: {path or '(not selected)'}")

    def _state_changed(self) -> None:
        if self.result is not None and self.state.advanced_result is not self.result:
            if self._save_timer.isActive():
                self._save_timer.stop()
                self._save_sidecar()
            self.metrics = None
            self.result = None
            self.annotations = None
            self.notices = []
            self._show_result()
            self.status.setText("Inputs changed; choose Compute Metrics or Load Saved Results again.")
        else:
            self._refresh_inputs()
            self._update_controls()
