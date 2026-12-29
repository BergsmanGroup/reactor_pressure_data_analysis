"""Stepped Analyze workflow: open data or a package, process, and update results."""

from __future__ import annotations

import copy
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QThread, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from analysis_metadata import (
    append_valve_name_log,
    details_valve_names,
    parse_experimental_details,
    predicted_header_text_path,
    reactor_type_from_filename,
    sequence_note_text,
)
from analysis_package import (
    AnalysisPackage,
    PackageError,
    default_package_path,
    export_zip,
    import_zip,
    is_package_path,
    package_root_for,
)
from analysis_workflow import (
    AnalysisRequest,
    plan_update,
    preview_pipeline,
    run_analysis,
    sequences_for,
)
from data_parser import detect_temperature_zones_fast, is_condensed_file, read_header
from header_text import associated_header_artifacts, compare_header_payloads, parse_header_text
from pipeline import ReactorPipeline
from reactor_ui.adapters.analysis_controller import (
    AnalysisInputs,
    ProcessingSnapshot,
    build_processing_snapshot,
    settings_after_processing,
)
from reactor_ui.adapters.header_changes import (
    HeaderChangeResult,
    build_header_change_plan,
    execute_header_change,
    inspect_header_artifacts,
    inspect_path,
    validate_header_change_plan,
)
from reactor_ui.dialogs.header_editor_dialog import HeaderEditorDialog
from reactor_ui.dialogs.header_plan_dialog import HeaderPlanDialog
from reactor_ui.models.analysis_state import AnalysisState
from reactor_ui.models.recipe_timing import compute_run_timing
from reactor_ui.widgets.analyze.common import button_row, path_row
from reactor_ui.widgets.analyze.compare_headers import show_header_comparison
from reactor_ui.widgets.analyze.data_step import DataStepMixin
from reactor_ui.widgets.card import Card
from reactor_ui.widgets.page_header import PageHeader
from reactor_ui.workers.pipeline_worker import OperationWorker
from sequence_utils import convert_sequence
from settings_store import load_settings_state, save_settings_state


class AnalyzePage(DataStepMixin, QWidget):
    preview_requested = Signal()

    def __init__(
        self,
        state: AnalysisState,
        parent: QWidget | None = None,
        *,
        settings_path: Path | None = None,
        default_settings_path: Path | None = None,
        valve_log_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        root = Path(__file__).resolve().parents[2]
        self.state = state
        self.settings_path = settings_path or root / "config_local.json"
        self.default_settings_path = default_settings_path or root / "config_default.json"
        self.valve_log_path = valve_log_path or root / "valve_name_log.jsonl"
        self._settings_error = ""
        try:
            self.settings = load_settings_state(self.settings_path, self.default_settings_path, create_local=False)
        except (OSError, ValueError) as exc:
            self._settings_error = str(exc)
            self.settings = {"last_processing_settings": {}, "last_valve_names": {}, "reactors": []}
        self._thread: QThread | None = None
        self._worker: OperationWorker | None = None
        self._disabled_during_work: list[tuple[QWidget, bool]] = []
        self._result_handler: Callable[[object], None] | None = None
        self._failure_handler: Callable[[str], None] | None = None
        self._cancel_handler: Callable[[], None] | None = None
        self._after_work: Callable[[], None] | None = None
        self._ise_pasted: Path | None = None
        self._ise_temp = None
        self._reload_after_work = False
        self._reactor: str | None = None
        self._package: AnalysisPackage | None = None
        self._loaded_path: Path | None = None
        self._auto_output = ""
        self._rebuild_from_source = False
        self._preview_key: tuple | None = None
        self._valve_fields: dict[int, QLineEdit] = {}
        self._temperature_checks: dict[str, QCheckBox] = {}
        self._plot_checks: dict[str, QCheckBox] = {}
        self._plan_timer = QTimer(self)
        self._plan_timer.setSingleShot(True)
        self._plan_timer.setInterval(250)
        self._plan_timer.timeout.connect(self._update_plan)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        self.header = PageHeader("Analyze", "Process a run into a reloadable analysis package.", self)
        layout.addWidget(self.header)
        self.content_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.content_splitter.setChildrenCollapsible(False)
        self.input_column = self._build_left()
        self.content_splitter.addWidget(self.input_column)
        self.options_column = self._build_right()
        self.options_column.setMaximumWidth(420)
        self.content_splitter.addWidget(self.options_column)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.setSizes([950, 380])
        # The log sits outside the scrolling columns so it is always visible.
        self.page_splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.page_splitter.setChildrenCollapsible(False)
        self.page_splitter.addWidget(self.content_splitter)
        self.log_card = self._build_log()
        self.page_splitter.addWidget(self.log_card)
        self.page_splitter.setStretchFactor(0, 1)
        self.page_splitter.setStretchFactor(1, 0)
        self.page_splitter.setSizes([760, 130])
        layout.addWidget(self.page_splitter, 1)

        self._restore_settings()
        self.state.settings_changed.connect(self._settings_changed)
        self.source_input.textChanged.connect(self._source_changed)
        self.output_input.textChanged.connect(self._output_changed)
        self.temperature_directory.textChanged.connect(self._temperature_source_changed)
        self.temperature_files.textChanged.connect(self._temperature_source_changed)
        self.temperature_mode.currentIndexChanged.connect(self._temperature_source_changed)
        self.ise_file.textChanged.connect(self._ise_file_edited)
        for field in (self.xlim, self.ylim, self.shift, self.wait, self.fps, self.leakrate_reduction,
                      self.blank_rows, self.grid_x_spacing, self.grid_y_spacing,
                      self.temperature_interval, self.ise_valve, self.ise_first_cycle):
            field.textChanged.connect(self._schedule_plan)
        for box in (self.grid_x, self.grid_y, self.cold_storage):
            box.toggled.connect(self._schedule_plan)
        if self._settings_error:
            self._log(f"ERROR loading settings ({self.settings_path}): {self._settings_error}")
        self._refresh_buttons()
        self._update_plan()
        self._show_results()

    def set_compact(self, compact: bool) -> None:
        self.header.set_compact(compact)
        self.input_column.setMinimumHeight(160 if compact else 0)
        self.options_column.setMinimumHeight(160 if compact else 0)
        self.options_column.setMaximumWidth(16777215 if compact else 420)
        self.content_splitter.setOrientation(Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal)
        self.content_splitter.setSizes([500, 350] if compact else [950, 380])

    # -- layout --------------------------------------------------------------

    @staticmethod
    def _scroll_column(parent: QWidget) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
        scroll = QScrollArea(parent)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        contents = QWidget(scroll)
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        scroll.setWidget(contents)
        return scroll, contents, layout

    def _button(self, parent: QWidget, text: str, action: Callable[[], None], tone: str = "") -> QPushButton:
        button = QPushButton(text, parent)
        if tone:
            button.setProperty("actionTone", tone)
        button.clicked.connect(lambda _=False: action())
        return button

    def _build_left(self) -> QScrollArea:
        scroll, contents, layout = self._scroll_column(self)
        card = Card("1 · Open", contents, accent="info")
        form_widget = QWidget(card)
        form = QFormLayout(form_widget)
        form.setContentsMargins(0, 0, 0, 0)
        source_row, self.source_input = path_row(card, "Browse...", self._browse_source)
        self.source_input.setAccessibleName("Reactor data file or analysis package")
        self.source_input.setPlaceholderText("Raw data, condensed data, package folder, or package zip")
        form.addRow("Data", source_row)
        header_row, self.header_text_input = path_row(card, "Browse...", self._browse_header_text)
        self.header_text_input.setAccessibleName("Header text file")
        self.header_text_input.setPlaceholderText("Optional header text file")
        form.addRow("Header text", header_row)
        output_row, self.output_input = path_row(card, "Browse...", self._browse_output)
        self.output_input.setAccessibleName("Analysis package folder")
        self.output_input.setPlaceholderText("Created beside the data file")
        form.addRow("Package", output_row)
        card.add_widget(form_widget)
        self.load_header_button = self._button(card, "Open", self._load_header, "info")
        self.open_package_button = self._button(card, "Open Package Folder...", self._browse_package)
        card.add_widget(button_row(card, self.load_header_button, self.open_package_button))
        self.header_status = QLabel("Nothing loaded.", card)
        self.header_status.setWordWrap(True)
        self.header_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        card.add_widget(self.header_status)
        self.compare_button = self._button(card, "Compare Headers", self._compare_headers)
        self.edit_header_button = self._button(card, "View/Edit Header...", self._edit_header, "warning")
        card.add_widget(button_row(card, self.compare_button, self.edit_header_button))
        self.use_header_text_button = self._button(
            card, "Use Header Text as Data Header...", self._use_header_text, "warning")
        card.add_widget(self.use_header_text_button)
        layout.addWidget(card)
        layout.addWidget(self._build_data_step(contents))
        layout.addStretch(1)
        return scroll

    def _build_options_step(self, parent: QWidget) -> Card:
        card = Card("3 · Options", parent, accent="info")
        self.options_toggle = QPushButton("Show options", card)
        self.options_toggle.setCheckable(True)
        self.options_toggle.toggled.connect(self._toggle_options)
        card.add_widget(self.options_toggle)
        self.options_body = QWidget(card)
        body = QVBoxLayout(self.options_body)
        body.setContentsMargins(0, 0, 0, 0)
        form_widget = QWidget(self.options_body)
        form = QFormLayout(form_widget)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(12)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.xlim = QLineEdit("auto", form_widget)
        self.ylim = QLineEdit("auto", form_widget)
        self.shift = QLineEdit("0", form_widget)
        self.wait = QLineEdit("0", form_widget)
        self.fps = QLineEdit("5", form_widget)
        self.leakrate_reduction = QLineEdit("0", form_widget)
        self.blank_rows = QLineEdit("0", form_widget)
        self.grid_x_spacing = QLineEdit(form_widget)
        self.grid_y_spacing = QLineEdit(form_widget)
        for label, field in (
            ("X maximum (s; auto)", self.xlim),
            ("Y maximum (mTorr; auto)", self.ylim),
            ("Phase shift (s)", self.shift),
            ("Wait time (s)", self.wait),
            ("Animation FPS", self.fps),
            ("LeakRate phase reduction (s)", self.leakrate_reduction),
            ("Thickness blank rows", self.blank_rows),
            ("X grid spacing", self.grid_x_spacing),
            ("Y grid spacing", self.grid_y_spacing),
        ):
            field.setAccessibleName(label)
            field.setMaximumWidth(128)
            form.addRow(label, field)
        self.grid_x = QCheckBox("X gridlines", form_widget)
        self.grid_y = QCheckBox("Y gridlines", form_widget)
        form.addRow(button_row(form_widget, self.grid_x, self.grid_y))
        body.addWidget(form_widget)
        self.plot_zone_label = QLabel("Summary box temperature zones", self.options_body)
        self.plot_zone_label.setWordWrap(True)
        self.plot_zone_label.hide()
        body.addWidget(self.plot_zone_label)
        self.plot_zone_widget = QWidget(self.options_body)
        self.plot_zone_layout = QGridLayout(self.plot_zone_widget)
        self.plot_zone_layout.setContentsMargins(0, 0, 0, 0)
        self.plot_zone_layout.setColumnStretch(3, 1)
        body.addWidget(self.plot_zone_widget)
        self.options_body.hide()
        card.add_widget(self.options_body)

        card.add_widget(QLabel("Valve names", card))
        self.valve_widget = QWidget(card)
        self.valve_layout = QFormLayout(self.valve_widget)
        self.valve_layout.setContentsMargins(0, 0, 0, 0)
        card.add_widget(self.valve_widget)
        self.valve_hint = QLabel("Open data to display valve names.", card)
        self.valve_hint.setObjectName("mutedText")
        self.valve_hint.setWordWrap(True)
        card.add_widget(self.valve_hint)
        return card

    def _toggle_options(self, shown: bool) -> None:
        self.options_body.setVisible(shown)
        self.options_toggle.setText("Hide options" if shown else "Show options")

    def _build_process_step(self, parent: QWidget) -> Card:
        card = Card("4 · Process", parent, accent="success")
        self.process_button = self._button(card, "Process", self.process)
        self.process_button.setObjectName("primaryButton")
        self.cancel_button = QPushButton("Cancel", card)
        self.cancel_button.setEnabled(False)
        self.cancel_button.setToolTip("Stop processing; the package is left as it was.")
        self.cancel_button.clicked.connect(self._cancel_processing)
        self.more_button = QPushButton("More", card)
        menu = QMenu(self.more_button)
        self.rebuild_action = menu.addAction("Rebuild all from raw data")
        self.rebuild_action.triggered.connect(lambda _=False: self.process(rebuild=True))
        self.more_button.setMenu(menu)
        card.add_widget(button_row(card, self.process_button, self.cancel_button, self.more_button))
        self.plan_label = QLabel(card)
        self.plan_label.setObjectName("mutedText")
        self.plan_label.setWordWrap(True)
        card.add_widget(self.plan_label)
        self.progress = QProgressBar(card)
        self.progress.setRange(0, 100)
        card.add_widget(self.progress)
        self.progress_label = QLabel("Idle", card)
        card.add_widget(self.progress_label)
        return card

    def _build_results_step(self, parent: QWidget) -> Card:
        card = Card("5 · Results", parent, accent="warning")
        self.results_label = QLabel(card)
        self.results_label.setWordWrap(True)
        card.add_widget(self.results_label)
        self.open_folder_button = self._button(card, "Open Folder", self._open_package_folder)
        self.preview_button = self._button(card, "Preview", self.preview_requested.emit)
        card.add_widget(button_row(card, self.open_folder_button, self.preview_button))
        self.export_button = QPushButton("Export Zip", card)
        menu = QMenu(self.export_button)
        menu.addAction("Results only...").triggered.connect(lambda _=False: self._export(False))
        menu.addAction("Complete (with raw data and logs)...").triggered.connect(
            lambda _=False: self._export(True))
        self.export_button.setMenu(menu)
        card.add_widget(self.export_button)
        return card

    def _build_right(self) -> QScrollArea:
        scroll, contents, layout = self._scroll_column(self)
        layout.addWidget(self._build_options_step(contents))
        layout.addWidget(self._build_process_step(contents))
        layout.addWidget(self._build_results_step(contents))
        layout.addStretch(1)
        return scroll

    def _build_log(self) -> Card:
        log_card = Card("Log", self, accent="info")
        log_row = QWidget(log_card)
        log_layout = QHBoxLayout(log_row)
        log_layout.setContentsMargins(0, 0, 0, 0)
        self.log_box = QPlainTextEdit(log_row)
        self.log_box.setReadOnly(True)
        self.log_box.setTabChangesFocus(True)
        self.log_box.setMaximumBlockCount(1000)
        self.log_box.setMinimumHeight(64)
        self.log_box.setFont(QFont("JetBrains Mono", 10))
        self.log_box.setStyleSheet("QPlainTextEdit { background-color: #000000; color: #F4F7FF; }")
        self.log_box.setAccessibleName("Processing log")
        log_layout.addWidget(self.log_box, 1)
        clear = QPushButton("Clear Log", log_row)
        clear.clicked.connect(self.log_box.clear)
        log_layout.addWidget(clear, 0, Qt.AlignmentFlag.AlignTop)
        log_card.add_widget(log_row)
        return log_card

    # -- settings and form state --------------------------------------------

    def _restore_values(self, last: dict) -> None:
        values = (
            (self.xlim, "xlim", "auto"),
            (self.ylim, "ylim", "auto"),
            (self.shift, "shift", "0"),
            (self.wait, "wait_time", "0"),
            (self.fps, "fps", "5"),
            (self.leakrate_reduction, "leakrate_phase_reduction", "0"),
            (self.blank_rows, "thickness_blank_rows", "0"),
            (self.grid_x_spacing, "grid_x_spacing", last.get("grid_spacing", "")),
            (self.grid_y_spacing, "grid_y_spacing", last.get("grid_spacing", "")),
            (self.ise_valve, "ise_valve", "Valve7"),
            (self.ise_first_cycle, "ise_first_cycle", "1.0"),
            (self.temperature_interval, "temperature_sample_interval_s", "15"),
        )
        for field, key, default in values:
            field.setText(str(last.get(key, default)))
        self.grid_x.setChecked(bool(last.get("grid_x", True)))
        self.grid_y.setChecked(bool(last.get("grid_y", True)))

    def _restore_settings(self) -> None:
        last = self.settings.get("last_processing_settings", {})
        self._restore_values(last)
        self.temperature_directory.setText(str(last.get("temperature_directory", "")))
        files = last.get("temperature_file", "")
        self.temperature_files.setText("; ".join(str(item) for item in files) if isinstance(files, list) else str(files))
        self.temperature_mode.setCurrentIndex(1 if last.get("temperature_source_mode") == "file" else 0)
        self._temperature_source_changed()

    def _settings_changed(self, settings: object, origin: str) -> None:
        if origin != "settings":
            return
        if not isinstance(settings, dict):
            self._log("ERROR: received invalid settings.")
            return
        self.settings = copy.deepcopy(settings)
        self._settings_error = ""
        if self._package is not None:
            return  # An open package keeps its own settings.
        self._restore_settings()
        if self.state.source_path is not None:
            self._reactor = reactor_type_from_filename(self.state.source_path, self.settings.get("reactors", []))
            if self._reactor is None:
                self.state.clear()
                self.header_status.setText("The selected file's reactor type is no longer configured.")
                self._log("ERROR: update reactor types and reload the data header before processing.")
            else:
                details = parse_experimental_details(self.state.header.get("experimentalDetails", ""))
                self._populate_valves(details)
                self._apply_header_wait(details)
        self._refresh_buttons()

    def _apply_header_wait(self, details: object) -> None:
        if isinstance(details, dict) and "WaitTime" in details:
            self.wait.setText(str(details["WaitTime"]))
            self.wait.setReadOnly(True)
        else:
            self.wait.setReadOnly(False)

    def is_busy(self) -> bool:
        return self._thread is not None

    def _log(self, message: str) -> None:
        self.log_box.appendPlainText(message)
        self.state.log_message.emit(message)

    def _reset_loaded(self) -> None:
        was_package = self._package is not None
        self._package = None
        self._loaded_path = None
        self._reactor = None
        self._rebuild_from_source = False
        self._preview_key = None
        self.state.clear()
        self.header_status.setText("Not opened yet.")
        self.wait.setReadOnly(False)
        self.output_input.setReadOnly(False)
        if was_package:
            self.output_input.clear()
            self._clear_ise()
            self.cold_storage.setChecked(True)
            self._restore_settings()
        self._populate_valves({})
        self._output_changed()
        self._show_results()

    def _source_changed(self) -> None:
        text = self.source_input.text().strip()
        if self.state.source_path is not None and (not text or Path(text).resolve() != self._loaded_path):
            self._reset_loaded()
        predicted = predicted_header_text_path(text) if text else None
        self.header_text_input.setText(str(predicted) if predicted is not None else "")
        self._refresh_buttons()

    def _package_dir(self) -> Path | None:
        text = self.output_input.text().strip()
        return Path(text).resolve() if text else None

    def _output_changed(self, *_args) -> None:
        if self._package is not None:
            output = self._package.results_dir
        else:
            root = self._package_dir()
            output = root / "results" if root else None
        if output != self.state.output_dir:
            self.state.output_dir = output
            self.state.last_result = None
            self.state.changed.emit()
        self._schedule_plan()

    def _refresh_buttons(self, *_args) -> None:
        busy = self.is_busy()
        loaded = self.state.source_path is not None
        has_temperature_source = self._temperature_source() is not None
        self.load_header_button.setEnabled(not busy)
        self.open_package_button.setEnabled(not busy)
        self.compare_button.setEnabled(not busy and loaded)
        self.edit_header_button.setEnabled(not busy and loaded)
        self.use_header_text_button.setEnabled(not busy and loaded)
        self.detect_zones_button.setEnabled(not busy and has_temperature_source)
        self.thorough_zones_button.setEnabled(not busy and has_temperature_source)
        package = self._package
        can_rebuild, reason = False, ""
        if package is not None:
            original = package.input("raw").get("original_path") or ""
            can_rebuild = package.has_raw() or bool(original and Path(original).is_file())
            if not can_rebuild:
                reason = " (raw data is not stored in this package)"
        self.more_button.setEnabled(not busy and package is not None)
        self.rebuild_action.setEnabled(can_rebuild and not package.read_only)
        self.rebuild_action.setText("Rebuild all from raw data" + reason)
        for button in (self.open_folder_button, self.export_button, self.preview_button):
            button.setEnabled(not busy and package is not None)
        self.source_input.setEnabled(not busy)
        self.output_input.setEnabled(not busy)
        self._refresh_data_status()
        self.align_ise_button.setEnabled(
            not busy and loaded and bool(self.state.sequences))
        self._schedule_plan()

    def _schedule_plan(self, *_args) -> None:
        if hasattr(self, "process_button"):
            self._plan_timer.start()

    def _update_plan(self) -> None:
        self._plan_timer.stop()
        if self.is_busy():
            return
        usable = self.state.source_path is not None and bool(self.state.sequences)
        label, enabled, note = "Process", usable, ""
        if self._package is not None:
            label = "Update results"
            if usable:
                try:
                    _snapshot, request = self._build_request()
                    plan = plan_update(self._package, request)
                except (OSError, ValueError, PackageError) as exc:
                    note = str(exc)
                else:
                    label = plan["label"]
                    enabled = label != "Up to date" and not plan["blocked"]
                    note = plan["blocked"] or (
                        "Will regenerate: " + ", ".join(plan["stale"]) if plan["stale"] else "")
        elif usable:
            note = "Creates the package and all results."
        self.process_button.setText(label)
        self.process_button.setEnabled(enabled)
        self.plan_label.setText(note)

    # -- opening -------------------------------------------------------------

    def _browse_source(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Reactor Data or Package", "", "Reactor data or package (*.json *.zip);;All files (*)")
        if path:
            self.source_input.setText(path)
            self._load_header()

    def _browse_package(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Open Analysis Package Folder")
        if path:
            self.source_input.setText(path)
            self._load_header()

    def _browse_header_text(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select Header Text", "", "Header files (*.txt *.json);;All files (*)")
        if path:
            self.header_text_input.setText(path)

    def _browse_output(self) -> None:
        if self._package is not None:
            self._log("The package folder is fixed while a package is open.")
            return
        path = QFileDialog.getExistingDirectory(self, "Select an Empty Package Folder")
        if path:
            self.output_input.setText(path)

    def _ask_existing_package(self, root: Path) -> str | None:
        box = QMessageBox(self)
        box.setWindowTitle("Analysis package exists")
        box.setText(f"An analysis package already exists:\n{root}")
        box.setInformativeText("Open it, or rebuild its data and results from the selected data file?")
        open_button = box.addButton("Open existing", QMessageBox.ButtonRole.AcceptRole)
        rebuild_button = box.addButton("Rebuild from this file", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(open_button)
        box.exec()
        if box.clickedButton() is open_button:
            return "open"
        return "rebuild" if box.clickedButton() is rebuild_button else None

    def _confirm(self, title: str, message: str) -> bool:
        return QMessageBox.question(
            self, title, message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _load_header(self) -> None:
        if self.is_busy():
            return
        text = self.source_input.text().strip()
        path = Path(text).resolve() if text else None
        if path is not None and path.suffix.lower() == ".zip" and path.is_file():
            self._import_package(path)
            return
        package_root = package_root_for(path) if path is not None and path.exists() else None
        if package_root is not None:
            self._open_package(package_root)
            return
        if path is None or not path.is_file():
            self._log("ERROR: select an existing reactor data file or analysis package.")
            return
        reactor = reactor_type_from_filename(path, self.settings.get("reactors", []))
        if reactor is None:
            self._log("ERROR: filename must contain a configured reactor type and match the reactor data naming format.")
            return

        if self._package is not None:
            self._reset_loaded()
        output = self.output_input.text().strip()
        if not output or output == self._auto_output:
            self._auto_output = str(default_package_path(path))
            self.output_input.setText(self._auto_output)
        root = self._package_dir()
        rebuild = False
        if is_package_path(root):
            choice = self._ask_existing_package(root)
            if choice == "open":
                self._open_package(root)
                return
            if choice != "rebuild":
                return
            rebuild = True

        temperature = self._temperature_source()
        sources = temperature if isinstance(temperature, tuple) else (temperature,) if temperature else ()
        detect = bool(sources) and all(Path(item).exists() for item in sources)

        def operation(_progress, log):
            log(f"Reading header: {path}")
            header = read_header(path)
            raw_sequence = header.get("valveSequence")
            if not isinstance(raw_sequence, list):
                log("WARNING: header has no valveSequence list; edit the header before processing.")
                sequences = {}
            else:
                try:
                    sequences = convert_sequence(raw_sequence)
                except (IndexError, KeyError, TypeError, ValueError) as exc:
                    log(f"WARNING: header sequence cannot be processed: {exc}")
                    sequences = {}
            if not sequences:
                log("WARNING: header has no usable sequence; processing is disabled until it is corrected.")
            zones = None
            if detect:
                try:
                    zones = detect_temperature_zones_fast(
                        list(sources) if isinstance(temperature, tuple) else temperature)
                except (OSError, ValueError) as exc:
                    log(f"WARNING: could not check the temperature logs: {exc}")
            return header, sequences, is_condensed_file(path), zones

        def loaded(result: object) -> None:
            header, sequences, condensed, zones = result
            self.state.clear()
            self._loaded_path = Path(self.source_input.text().strip()).resolve()
            self._rebuild_from_source = rebuild
            self.state.source_path = path
            self.state.header = header
            self.state.sequences = sequences
            self.state.input_is_condensed = condensed
            self._reactor = reactor
            self._output_changed()
            self._clear_ise()
            details = parse_experimental_details(header.get("experimentalDetails", ""))
            self._populate_valves(details)
            self._apply_header_wait(details)
            if zones is not None and temperature == self._temperature_source():
                self._zones_detected(temperature, zones)
            self.header_status.setText(f"Loaded: {header.get('username', '')} ({len(sequences)} sequences)")
            self.header_status.setToolTip(self.header_status.text())
            self._log(f"Header loaded; {'condensed' if condensed else 'raw'} input.")
            self.state.changed.emit()

        self._start_worker(OperationWorker("Load header", operation), loaded)

    @staticmethod
    def _read_package(root: Path) -> dict:
        package = AnalysisPackage.open(root)
        header = read_header(package.data_path)
        try:
            sequences = sequences_for(header)
        except PackageError:
            sequences = {}
        return {"package": package, "header": header, "sequences": sequences, "warnings": package.verify()}

    def _open_package(self, root: Path) -> None:
        def operation(_progress, log):
            log(f"Opening analysis package: {root}")
            return self._read_package(root)

        def opened(info: object) -> None:
            self._apply_package(info)
            for warning in info["warnings"]:
                self._log(f"WARNING: {warning}")
            if info["package"].read_only:
                self._log("WARNING: this package was made by a newer version and is read-only.")

        self._start_worker(OperationWorker("Open package", operation), opened)

    def _apply_package(self, info: dict) -> None:
        package: AnalysisPackage = info["package"]
        manifest = package.manifest
        root = package.root.resolve()
        header = info["header"]
        self._package = None
        self.state.clear()
        self.source_input.setText(str(root))
        self._loaded_path = root
        self._package = package
        self._rebuild_from_source = False
        self._preview_key = None
        self._reactor = manifest["run"].get("reactor") or None
        self.state.source_path = package.data_path.resolve()
        self.state.header = header
        self.state.sequences = info["sequences"]
        self.state.input_is_condensed = True
        self.state.package_dir = root
        self.output_input.setText(str(root))
        self.output_input.setReadOnly(True)
        self._auto_output = ""
        self._output_changed()
        original = manifest["inputs"].get("raw", {}).get("original_path")
        predicted = predicted_header_text_path(original) if original else None
        self.header_text_input.setText(str(predicted) if predicted and Path(predicted).is_file() else "")

        self._restore_values(manifest["options"])
        self.cold_storage.setChecked(manifest["inputs"].get("raw", {}).get("status") != "referenced")
        self.temperature_directory.clear()
        self.temperature_files.clear()
        self._clear_ise()
        self._temperature_source_changed()
        details = parse_experimental_details(header.get("experimentalDetails", ""))
        self._populate_valves(details, manifest["valve_names"])
        self._apply_header_wait(details)

        animation = next((package.results_dir / name for name, item in manifest["results"].items()
                          if item.get("artifact") == "animation"), None)
        self.state.last_result = {"animation": str(animation)} if animation else None
        self.header_status.setText(f"Package: {header.get('username', '')} ({len(info['sequences'])} sequences)")
        self.header_status.setToolTip(str(root))
        self._show_results()
        self._refresh_buttons()
        self.state.changed.emit()

    def _import_package(self, zip_path: Path) -> None:
        parent = QFileDialog.getExistingDirectory(self, "Extract Package Into", str(zip_path.parent))
        if not parent:
            return

        def operation(_progress, log):
            log(f"Extracting {zip_path.name}...")
            return self._read_package(import_zip(zip_path, parent))

        self._start_worker(OperationWorker("Import package", operation), self._apply_package)

    def _show_results(self) -> None:
        package = self._package
        if package is None:
            self.results_label.setText("Results appear here after processing.")
            return
        cycles = sum(1 for item in package.manifest["results"].values() if item.get("artifact") == "plots")
        temperature = package.input("temperature").get("status")
        ise = package.input("ise").get("status")
        self.results_label.setText(
            f"{cycles} cycle plots · temperature: "
            f"{'included' if temperature in ('attached', 'in data') else 'not included'}"
            f" · iSE: {'included' if ise == 'attached' else 'not included'}"
        )

    def _open_package_folder(self) -> None:
        if self._package is None or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._package.root))):
            self._log("ERROR: could not open the package folder.")

    def _export(self, include_cold: bool) -> None:
        if self._package is None or self.is_busy():
            return
        root = self._package.root.resolve()
        suggestion = root.parent / f"{root.name}{'' if include_cold else '_results'}.zip"
        path, _ = QFileDialog.getSaveFileName(self, "Export Package", str(suggestion), "Zip files (*.zip)")
        if not path:
            return

        def operation(_progress, log):
            log(f"Writing {path}...")
            return export_zip(root, path, include_cold)

        self._start_worker(
            OperationWorker("Export package", operation),
            lambda result: self._log(f"Package exported: {result}"),
        )

    # -- valves and headers ------------------------------------------------

    def _populate_valves(self, details: object, packaged: dict | None = None) -> None:
        while self.valve_layout.count():
            item = self.valve_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._valve_fields.clear()
        numbers = sorted({number for seq in self.state.sequences.values() for number, _ in seq.get("valve_rows", [])})
        if packaged is None:
            saved = self.settings.get("last_valve_names", {})
            if isinstance(saved, dict):
                by_reactor = saved.get(self._reactor, {})
                if not isinstance(by_reactor, dict):
                    by_reactor = {}
                if all(not isinstance(value, dict) for value in saved.values()):
                    by_reactor = saved
            else:
                by_reactor = {}
        else:
            by_reactor = packaged
        from_header = details_valve_names(details)
        for number in numbers:
            value = from_header.get(number, str(by_reactor.get(str(number), number)))
            entry = QLineEdit(value, self.valve_widget)
            entry.setAccessibleName(f"Valve {number} name")
            entry.setReadOnly(number in from_header)
            entry.textChanged.connect(self._schedule_plan)
            self.valve_layout.addRow(f"Valve {number}", entry)
            self._valve_fields[number] = entry
        self.valve_hint.setText(
            "Names from the header are read-only; other names are saved per reactor."
            if numbers else "Open data to display valve names."
        )

    def _compare_headers(self) -> None:
        source = self.state.source_path
        header_path = Path(self.header_text_input.text().strip())
        if source is None or not header_path.is_file():
            self._log("ERROR: select an existing header text file and load the data header.")
            return

        def operation(_progress, _log):
            raw = read_header(source)
            text = parse_header_text(header_path)
            return raw, text, compare_header_payloads(raw, text)

        def compared(result: object) -> None:
            raw, text, differences = result
            status = "valveSequence differs" if differences else "valveSequence matches"
            self._log(f"Header comparison: {status}. No files were written.")
            show_header_comparison(self, raw, text)

        self._start_worker(OperationWorker("Compare headers", operation), compared)

    def _edit_header(self) -> None:
        source = self.state.source_path
        if self.is_busy() or source is None:
            self._log("ERROR: load a data header before editing.")
            return
        package_mode = self._package is not None
        text = self.header_text_input.text().strip()
        header_path = Path(text).absolute() if text and not package_mode else None
        if header_path is None and not package_mode:
            artifacts = associated_header_artifacts(source, str(self.state.header.get("username", "")))
            if artifacts:
                header_path = Path(artifacts["header_text"]["current"]).absolute()
        try:
            dialog = HeaderEditorDialog(
                self.state.header, source, header_path, self, package_mode=package_mode)
        except ValueError as exc:
            QMessageBox.warning(self, "Edit Data Header", str(exc))
            return
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.result_edit is not None:
            edit = dialog.result_edit
            if package_mode:
                self.process(header=edit.payload)
                return
            self._prepare_header_change(
                edit.payload, edit.save_header_text, edit.align_names,
                header_path=edit.header_path if edit.save_header_text else None,
            )

    def _use_header_text(self) -> None:
        source = self.state.source_path
        text = self.header_text_input.text().strip()
        if self.is_busy() or source is None or not text:
            self._log("ERROR: load a data header and select a header text file first.")
            return
        header_path = Path(text).absolute()
        try:
            before = inspect_path(header_path)
            if before.kind != "file":
                raise ValueError("The header text must be an existing regular, non-symlink file.")
            payload = parse_header_text(header_path)
            if inspect_path(header_path) != before:
                raise RuntimeError("The header text changed while it was read; try again.")
            sequence = payload.get("valveSequence")
            if not isinstance(sequence, list) or not sequence:
                raise ValueError("The header text must contain a nonempty valveSequence.")
            compute_run_timing(sequence)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            self._log(f"ERROR: could not read header text: {exc}")
            QMessageBox.warning(self, "Use Header Text", str(exc))
            return
        if self._package is not None:
            if self._confirm("Use Header Text", "Replace the packaged data header and update the results?"):
                self.process(header=payload)
            return
        self._prepare_header_change(payload, False, False, read_only_header=True, header_snapshot=before)

    def _prepare_header_change(
        self,
        payload: dict,
        save_text: bool,
        align_names: bool,
        *,
        read_only_header: bool = False,
        header_snapshot=None,
        header_path: Path | None = None,
    ) -> None:
        source = self.state.source_path
        if source is None or self.is_busy():
            self._log("ERROR: load a data header and wait for processing to finish.")
            return
        if header_path is None:
            header_text = self.header_text_input.text().strip()
            header_path = Path(header_text).absolute() if header_text else None
        try:
            inventory = inspect_header_artifacts(source, str(payload.get("username", "")), header_path)
            current = read_header(source)
            if inspect_path(source) != inventory[source]:
                raise RuntimeError("The data file changed while its header was read; reload it first.")
            if json.dumps(current, sort_keys=True) != json.dumps(self.state.header, sort_keys=True):
                raise RuntimeError("The data header changed since it was loaded; reload it before editing.")
            if header_snapshot is not None and (header_path is None or inventory[header_path] != header_snapshot):
                raise RuntimeError("The header text changed while preparing the plan; try again.")
            plan = build_header_change_plan(
                source, str(payload.get("username", "")), header_path,
                save_header_text=save_text,
                align_names=align_names,
                inventory=inventory,
                timestamp=datetime.now().strftime("%Y%m%d-%H%M%S"),
                token=uuid.uuid4().hex[:12],
                read_only_header=read_only_header,
            )
            validate_header_change_plan(plan)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            self._log(f"ERROR preparing header change: {exc}")
            QMessageBox.warning(self, "Header Change Plan", str(exc))
            return
        if HeaderPlanDialog(plan, self).exec() != QDialog.DialogCode.Accepted:
            self._log("Header change cancelled; no files were changed.")
            return
        self._start_worker(
            OperationWorker(
                "Apply header changes",
                lambda progress, log: execute_header_change(plan, payload, progress=progress, log=log),
            ),
            self._header_change_finished,
            failure_handler=self._header_change_failed,
        )

    def _header_change_finished(self, result: object) -> None:
        if not isinstance(result, HeaderChangeResult):
            raise TypeError("Header operation returned an invalid result.")
        self._reset_loaded()
        self.source_input.setText(str(result.selected_path))
        if result.header_path is not None:
            self.header_text_input.setText(str(result.header_path))
        self._log("Header correction completed. Backups:\n" + "\n".join(str(path) for path in result.backups))
        self._reload_after_work = True

    def _header_change_failed(self, message: str) -> None:
        self._reset_loaded()
        self.header_status.setText("Header operation failed; review the report and reload the affected file.")
        QMessageBox.critical(self, "Header Change Failed", message)

    # -- processing ----------------------------------------------------------

    def _inputs(self) -> AnalysisInputs:
        source = self._temperature_source()
        ise = self._ise_source()
        attach_zones, plot_zones = self._zone_selection()
        return AnalysisInputs(
            valve_names=tuple((number, field.text()) for number, field in self._valve_fields.items()),
            xlim=self.xlim.text(),
            ylim=self.ylim.text(),
            grid_x=self.grid_x.isChecked(),
            grid_y=self.grid_y.isChecked(),
            grid_x_spacing=self.grid_x_spacing.text(),
            grid_y_spacing=self.grid_y_spacing.text(),
            shift=self.shift.text(),
            wait_time=self.wait.text(),
            leakrate_phase_reduction=self.leakrate_reduction.text(),
            write_condensed_json=True,
            add_temperature=source is not None,
            add_ise=bool(ise),
            temperature_source=source,
            temperature_directory=self.temperature_directory.text(),
            temperature_files=tuple(part.strip() for part in self.temperature_files.text().split(";") if part.strip()),
            temperature_source_mode="file" if self.temperature_mode.currentIndex() == 1 else "directory",
            selected_temperature_zones=attach_zones,
            temperature_sample_interval_s=self.temperature_interval.text(),
            plot_temperature_zones=plot_zones,
            ise_file_path=ise,
            ise_valve=self.ise_valve.text(),
            ise_first_cycle=self.ise_first_cycle.text(),
            thickness_blank_rows=self.blank_rows.text(),
            fps=self.fps.text(),
        )

    def _snapshot(self, header: dict | None = None) -> tuple[AnalysisInputs, ProcessingSnapshot]:
        inputs = self._inputs()
        details = (header or self.state.header).get("experimentalDetails", "")
        return inputs, build_processing_snapshot(inputs, details)

    def _build_request(self, header: dict | None = None) -> tuple[ProcessingSnapshot, AnalysisRequest]:
        root = self._package_dir()
        if root is None:
            raise ValueError("Choose a package folder.")
        inputs, snapshot = self._snapshot(header)
        form = settings_after_processing(
            {"last_valve_names": {}}, inputs, self._reactor or "", snapshot)["last_processing_settings"]
        for key in ("temperature_directory", "temperature_file", "temperature_source_mode",
                    "write_condensed_json", "add_temperature"):
            form.pop(key, None)
        form["ise_first_cycle"] = inputs.ise_first_cycle.strip()
        form["plot_zones"] = None if inputs.plot_temperature_zones is None else list(inputs.plot_temperature_zones)
        if header is None and self._rebuild_from_source:
            header = self.state.header
        options = snapshot.to_options()
        request = AnalysisRequest(
            package_dir=root,
            options=options,
            form=form,
            reactor=self._reactor or "",
            source=None if self._package is not None else self.state.source_path,
            temperature_source=options.temperature_source,
            ise_path=snapshot.ise_file_path,
            ise_pasted=self._ise_pasted is not None and snapshot.ise_file_path == str(self._ise_pasted),
            include_cold=self.cold_storage.isChecked(),
            header=header,
        )
        return snapshot, request

    def process(self, *, header: dict | None = None, rebuild: bool = False) -> None:
        """Create the package, or update whatever changed in the open one."""
        if self.is_busy() or self.state.source_path is None or not (self.state.sequences or header):
            self._log("ERROR: open data with a usable header before processing.")
            return
        new_run = self._package is None
        if new_run and (self._reactor is None or self._settings_error):
            self._log("ERROR: settings could not be loaded; repair the configuration before processing."
                      if self._settings_error else "ERROR: load a header before processing.")
            return
        try:
            if header is not None:
                sequences_for(header)
            snapshot, request = self._build_request(header)
        except (OSError, ValueError, PackageError) as exc:
            self._log(f"ERROR: {exc}")
            return
        request.rebuild = rebuild
        root = request.package_dir
        if new_run and is_package_path(root) and not self._rebuild_from_source:
            choice = self._ask_existing_package(root)
            if choice == "open":
                self._open_package(root)
            if choice != "rebuild":
                return
            self._rebuild_from_source = True
            request.header = self.state.header

        if is_package_path(root):
            try:
                package = AnalysisPackage.open(root)
                if new_run or rebuild:
                    edited = package.edited_results()
                else:
                    plan = plan_update(package, request)
                    if plan["blocked"]:
                        self._log(f"ERROR: {plan['blocked']}")
                        return
                    if plan["label"] == "Up to date" and header is None:
                        self._log("Everything is already up to date.")
                        return
                    edited = plan["edited"]
            except (OSError, ValueError, PackageError) as exc:
                self._log(f"ERROR: {exc}")
                return
            if edited:
                if not self._confirm(
                    "Overwrite edited results?",
                    "These results were edited by hand and will be overwritten:\n" + "\n".join(edited[:10]),
                ):
                    self._log("Cancelled; no files were changed.")
                    return
                request.overwrite_edited = True

        if new_run and not self._save_run_settings(snapshot):
            return

        cancel_event = threading.Event()

        def operation(progress, log):
            summary = run_analysis(request, progress, log, cancel=cancel_event)
            return summary, self._read_package(Path(summary["package"]))

        previous_result = self.state.last_result
        self.state.last_result = None

        def cancelled() -> None:
            self.state.last_result = previous_result
            if new_run:
                self._rebuild_from_source = False
            self._log("Processing cancelled; " + (
                "no package was created." if not is_package_path(root)
                else "the package and its results were not changed."))

        self._log(f"Processing: {self.state.source_path}")
        self._start_worker(
            OperationWorker("Process", operation, cancel_event), self._processed, cancel_handler=cancelled)

    def _cancel_processing(self) -> None:
        if self._worker is None or self._worker.cancel_event is None:
            return
        self._worker.cancel()
        self.cancel_button.setEnabled(False)
        self.progress_label.setText("Cancelling...")
        self._log("Cancelling after the current step...")

    def _save_run_settings(self, snapshot: ProcessingSnapshot) -> bool:
        """Remember a new run's choices as defaults for the next one."""
        inputs = self._inputs()
        source = self.state.source_path
        try:
            updated = settings_after_processing(self.settings, inputs, self._reactor, snapshot)
            save_settings_state(self.settings_path, updated)
        except (OSError, TypeError, ValueError) as exc:
            self._log(f"ERROR saving processing settings: {exc}")
            return False
        self.settings = updated
        self.state.settings_changed.emit(copy.deepcopy(updated), "analyze")
        try:
            append_valve_name_log(
                self.valve_log_path, source, self.state.header.get("GUID", ""),
                self._reactor, dict(snapshot.valve_names),
            )
        except (OSError, TypeError, ValueError) as exc:
            self._log(f"WARNING: could not append valve-name log: {exc}")
        return True

    def _processed(self, result: object) -> None:
        summary, info = result
        self._apply_package(info)
        self.state.last_result = {**(self.state.last_result or {}), **summary}
        message = f"Package saved: {summary['package']}"
        if summary["failed"]:
            message += " (some files could not be replaced; close them and update again)"
        self._log(message)
        self.state.changed.emit()

    # -- previews ------------------------------------------------------------

    def start_preview(self, cycle: int, handler: Callable[[object], None]) -> None:
        if self.is_busy() or self.state.source_path is None or not self.state.sequences:
            self._log("ERROR: load a header and wait for processing to finish before previewing.")
            return
        if self.state.output_dir is None:
            self._log("ERROR: choose a package folder before previewing.")
            return
        try:
            _inputs, snapshot = self._snapshot()
        except ValueError as exc:
            self._log(f"ERROR: {exc}")
            return
        options = snapshot.to_options()
        output = str(self.state.output_dir)
        package = self._package
        pipeline = self.state.pipeline
        key = None
        if package is not None:
            key = (repr(options), package.manifest.get("updated"))
            if key != self._preview_key:
                pipeline = None
        else:
            details = copy.deepcopy(parse_experimental_details(self.state.header.get("experimentalDetails", "")))
            pipeline = ReactorPipeline(
                self.state.source_path, output, self.state.sequences, options,
                sequence_note_fn=lambda name, phased: sequence_note_text(name, phased, details),
            )

        def preview(progress, log):
            active = pipeline or preview_pipeline(package, options, output)
            return active, active.preview_cycle(cycle, progress_cb=progress, log_cb=log)

        def previewed(result: object) -> None:
            active, figure = result
            if self.state.pipeline is not None and self.state.pipeline is not active:
                self.state.pipeline.cleanup()
            self.state.pipeline = active
            self._preview_key = key
            handler(figure)

        self._start_worker(OperationWorker(f"Preview cycle {cycle}", preview), previewed)

    def generate_outputs(self) -> None:
        self.process()

    # -- worker --------------------------------------------------------------

    def _start_worker(
        self,
        worker: OperationWorker,
        handler: Callable[[object], None],
        *,
        failure_handler: Callable[[str], None] | None = None,
        cancel_handler: Callable[[], None] | None = None,
    ) -> None:
        if self.is_busy():
            self._log("ERROR: another operation is already running.")
            return
        thread = QThread(self)
        self._thread = thread
        self._worker = worker
        self._result_handler = handler
        self._failure_handler = failure_handler
        self._cancel_handler = cancel_handler
        self.state.set_busy(True)
        self._disabled_during_work = []
        dynamic_containers = (self.valve_widget, self.temperature_zone_widget, self.plot_zone_widget)
        for widget_type in (QLineEdit, QComboBox, QCheckBox, QPushButton):
            for widget in self.findChildren(widget_type):
                if any(container.isAncestorOf(widget) for container in dynamic_containers):
                    continue
                self._disabled_during_work.append((widget, widget.isEnabled()))
                widget.setEnabled(False)
        for container in dynamic_containers:
            self._disabled_during_work.append((container, container.isEnabled()))
            container.setEnabled(False)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._progress_changed)
        worker.log.connect(self._log)
        worker.finished.connect(self._operation_finished)
        worker.failed.connect(self._operation_failed)
        worker.cancelled.connect(self._operation_cancelled)
        worker.done.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._thread_finished)
        thread.finished.connect(thread.deleteLater)
        self.progress.setValue(0)
        self.progress_label.setText(worker.label)
        self._refresh_buttons()
        self.cancel_button.setEnabled(worker.cancel_event is not None)
        thread.start()

    @Slot(int, str)
    def _progress_changed(self, value: int, label: str) -> None:
        if self._worker is not None and self._worker.cancel_requested:
            return
        self.progress.setValue(value)
        self.progress_label.setText(f"{label}: {value}%")

    @Slot()
    def _operation_cancelled(self) -> None:
        self.progress.setValue(0)
        self.progress_label.setText("Cancelled")
        if self._cancel_handler is not None:
            self._cancel_handler()

    @Slot(object)
    def _operation_finished(self, result: object) -> None:
        try:
            if self._worker is not None and self._worker.cancel_requested:
                self._log("Cancel came too late: saving had already started, so it was finished.")
            if self._result_handler is not None:
                self._result_handler(result)
        except Exception as exc:
            self._operation_failed(f"Could not display operation result: {type(exc).__name__}: {exc}")

    @Slot(str)
    def _operation_failed(self, message: str) -> None:
        self.progress_label.setText("Failed")
        self._log(f"ERROR: {message}")
        if self._failure_handler is not None:
            self._failure_handler(message)

    @Slot()
    def _thread_finished(self) -> None:
        thread = self._thread
        if thread is not None:
            thread.wait()
        self._thread = None
        self._worker = None
        self._result_handler = None
        self._failure_handler = None
        self._cancel_handler = None
        self.cancel_button.setEnabled(False)
        for widget, was_enabled in self._disabled_during_work:
            widget.setEnabled(was_enabled)
        self._disabled_during_work = []
        self._refresh_buttons()
        self._update_plan()
        self.state.set_busy(False)
        if self._after_work is not None:
            after, self._after_work = self._after_work, None
            QTimer.singleShot(0, after)
        if self._reload_after_work:
            self._reload_after_work = False
            self._load_header()

    def cleanup(self) -> None:
        self._plan_timer.stop()
        self.state.clear()
        if self._ise_temp is not None:
            self._ise_temp.cleanup()
            self._ise_temp = None
