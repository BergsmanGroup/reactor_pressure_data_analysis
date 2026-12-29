"""Step 2 of the Analyze page: optional temperature and iSE data."""

from __future__ import annotations

from pathlib import Path
import tempfile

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
    QPushButton,
    QWidget,
)

from data_parser import (
    detect_sample_interval_s,
    detect_temperature_zones_fast,
    load_service_config_data,
    load_temperature_data,
    temperature_zones,
)
from ise_utils import format_ise_csv, parse_ise_thickness, read_ise_series
from pipeline import ise_gate_windows
from reactor_ui.dialogs.ise_align_dialog import IseAlignDialog
from reactor_ui.dialogs.ise_paste_dialog import IsePasteDialog
from reactor_ui.theme import COLORS
from reactor_ui.widgets.analyze.common import button_row, clear_layout, path_row
from reactor_ui.widgets.card import Card
from reactor_ui.workers.pipeline_worker import OperationWorker


class DataStepMixin:
    """Expects the page to provide ``_package``, ``_log``, and ``_start_worker``."""

    def _build_data_step(self, parent: QWidget) -> Card:
        card = Card("2 · Optional data", parent, accent="success")
        hint = QLabel("Both are optional; you can add them later by reopening the package.", card)
        hint.setObjectName("mutedText")
        hint.setWordWrap(True)
        card.add_widget(hint)

        self.temperature_status = self._status_label(card, "Temperature logs", "Not provided")
        card.add_widget(self.temperature_status)
        self.temperature_mode = QComboBox(card)
        self.temperature_mode.addItems(["Log directory", "Specific log files"])
        self.temperature_mode.setAccessibleName("Temperature source type")
        mode_row = QWidget(card)
        mode_layout = QHBoxLayout(mode_row)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.addWidget(QLabel("Source type:", mode_row))
        mode_layout.addWidget(self.temperature_mode)
        mode_layout.addStretch(1)
        card.add_widget(mode_row)
        paths = QWidget(card)
        form = QFormLayout(paths)
        form.setContentsMargins(0, 0, 0, 0)
        self.temperature_directory_row, self.temperature_directory = path_row(
            card, "Browse...", self._browse_temperature_directory)
        self.temperature_directory.setAccessibleName("Temperature log directory")
        form.addRow("Directory", self.temperature_directory_row)
        self.temperature_files_row, self.temperature_files = path_row(
            card, "Choose files...", self._browse_temperature_files)
        self.temperature_files.setAccessibleName("Temperature log files separated by semicolons")
        form.addRow("Log files", self.temperature_files_row)
        self.temperature_form = form
        card.add_widget(paths)
        self.detect_zones_button = QPushButton("Detect Zones", card)
        self.detect_zones_button.setProperty("actionTone", "success")
        self.detect_zones_button.clicked.connect(self._detect_zones)
        self.thorough_zones_button = QPushButton("Thorough Scan", card)
        self.thorough_zones_button.clicked.connect(self._detect_zones_thorough)
        card.add_widget(button_row(card, self.detect_zones_button, self.thorough_zones_button))
        self.interval_label = QLabel("Zones not detected.", card)
        self.interval_label.setObjectName("mutedText")
        self.interval_label.setWordWrap(True)
        card.add_widget(self.interval_label)
        self.temperature_warning = QLabel(card)
        self.temperature_warning.setWordWrap(True)
        self.temperature_warning.setStyleSheet(f"color: {COLORS['warning']};")
        self.temperature_warning.hide()
        card.add_widget(self.temperature_warning)
        self.temperature_zone_widget = QWidget(card)
        self.temperature_zone_layout = QGridLayout(self.temperature_zone_widget)
        self.temperature_zone_layout.setContentsMargins(0, 0, 0, 0)
        self.temperature_zone_layout.setColumnStretch(3, 1)
        card.add_widget(self.temperature_zone_widget)
        interval_row = QWidget(card)
        interval_form = QFormLayout(interval_row)
        interval_form.setContentsMargins(0, 0, 0, 0)
        self.temperature_interval = QLineEdit("15", interval_row)
        self.temperature_interval.setMaximumWidth(128)
        self.temperature_interval.setAccessibleName("Temperature sample interval in seconds")
        interval_form.addRow("Sample interval (s; blank = all)", self.temperature_interval)
        card.add_widget(interval_row)

        self.ise_status = self._status_label(card, "iSE thickness", "Not provided")
        card.add_widget(self.ise_status)
        ise_row, self.ise_file = path_row(card, "Browse...", self._browse_ise)
        self.ise_file.setAccessibleName("iSE thickness CSV")
        card.add_widget(ise_row)
        self.paste_ise_button = QPushButton("Paste Data...", card)
        self.paste_ise_button.clicked.connect(self._paste_ise)
        self.align_ise_button = QPushButton("Align iSE Data...", card)
        self.align_ise_button.setToolTip("Line readings up with the gate-valve steps to set the first cycle.")
        self.align_ise_button.clicked.connect(self._align_ise)
        card.add_widget(button_row(card, self.paste_ise_button, self.align_ise_button))
        self.ise_options = QWidget(card)
        ise_layout = QGridLayout(self.ise_options)
        ise_layout.setContentsMargins(0, 0, 0, 0)
        self.ise_valve = QLineEdit("Valve7", self.ise_options)
        self.ise_valve.setMaximumWidth(128)
        self.ise_valve.setAccessibleName("iSE valve")
        self.ise_first_cycle = QLineEdit("1.0", self.ise_options)
        self.ise_first_cycle.setMaximumWidth(100)
        self.ise_first_cycle.setAccessibleName("iSE first cycle or half-cycle")
        ise_layout.addWidget(QLabel("Valve", self.ise_options), 0, 0)
        ise_layout.addWidget(self.ise_valve, 0, 1)
        ise_layout.addWidget(QLabel("First cycle / half-cycle", self.ise_options), 0, 2)
        ise_layout.addWidget(self.ise_first_cycle, 0, 3)
        ise_layout.setColumnStretch(4, 1)
        card.add_widget(self.ise_options)

        self.cold_storage = QCheckBox("Save raw data and temperature logs inside the package", card)
        self.cold_storage.setChecked(True)
        self.cold_storage.setToolTip(
            "Stored compressed in the package's cold folder; only read when rebuilding."
        )
        card.add_widget(self.cold_storage)
        return card

    @staticmethod
    def _status_label(parent: QWidget, title: str, status: str) -> QLabel:
        label = QLabel(f"<b>{title}</b> — {status}", parent)
        label.setProperty("title", title)
        label.setWordWrap(True)
        return label

    @staticmethod
    def _set_status(label: QLabel, status: str) -> None:
        label.setText(f"<b>{label.property('title')}</b> — {status}")

    def _refresh_data_status(self) -> None:
        package = self._package
        temperature = package.input("temperature") if package else {}
        state = temperature.get("status")
        if self._temperature_source() is not None:
            text = "Ready" + (" (replaces the packaged data)" if state in ("attached", "in data") else "")
        elif state == "attached":
            text = f"In package ({temperature.get('rows', 0)} rows)"
        elif state == "in data":
            text = "In package (from the data file)"
        elif state == "ignored":
            text = "Not provided (the supplied logs did not cover this run)"
        else:
            text = "Not provided"
        self._set_status(self.temperature_status, text)

        ise = package.input("ise") if package else {}
        ise_text = self._ise_source()
        if ise_text:
            path = Path(ise_text)
            if not path.is_file():
                text = "Missing file"
            else:
                try:
                    pasted = ", pasted" if path == self._ise_pasted else ""
                    text = f"Ready ({len(parse_ise_thickness(path))} readings{pasted})"
                except (OSError, ValueError) as exc:
                    text = f"Could not be read: {exc}"
        elif ise.get("status") == "attached":
            text = f"In package ({ise.get('count', '?')} of {ise.get('expected', '?')} expected readings)"
        else:
            text = "Not provided"
        self._set_status(self.ise_status, text)
        has_ise = bool(ise_text) or ise.get("status") == "attached"
        self.ise_options.setVisible(has_ise)
        self.align_ise_button.setVisible(has_ise)

    def _ise_source(self) -> str:
        """The iSE file to add: the chosen path, or the stored pasted data."""
        return self.ise_file.text().strip() or str(self._ise_pasted or "")

    def _set_pasted_ise(self, times: list[float] | None, values: list[float]) -> None:
        if not values:
            self._ise_pasted = None
            self.ise_file.setPlaceholderText("")
        else:
            if self._ise_temp is None:
                self._ise_temp = tempfile.TemporaryDirectory(prefix="ise_pasted_")
            path = Path(self._ise_temp.name) / "ise_pasted.csv"
            path.write_text(format_ise_csv(times, values), encoding="utf-8")
            self.ise_file.clear()
            self._ise_pasted = path
            self.ise_file.setPlaceholderText(f"Pasted data ({len(values)} readings)")
        self._refresh_buttons()

    def _clear_ise(self) -> None:
        self.ise_file.clear()
        self._set_pasted_ise(None, [])

    def _ise_file_edited(self, text: str) -> None:
        if text.strip() and self._ise_pasted is not None:
            self._set_pasted_ise(None, [])
        else:
            self._refresh_buttons()

    def _paste_ise(self) -> None:
        current = ""
        if self._ise_pasted is not None:
            current = self._ise_pasted.read_text(encoding="utf-8")
        dialog = IsePasteDialog(current, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            times, values = dialog.readings()
            if values:
                self._set_pasted_ise(times, values)
                self._log(f"Using {len(values)} pasted iSE readings.")
            elif self._ise_pasted is not None:
                self._set_pasted_ise(None, [])

    def _align_ise(self) -> None:
        package = self._package
        path = self._ise_source()
        if not path and package is not None and package.input("ise").get("status") == "attached":
            path = str(package.ise_path() or "")
        if self.is_busy() or self.state.source_path is None or not self.state.sequences:
            self._log("ERROR: open data with a usable header before aligning iSE data.")
            return
        try:
            _inputs, snapshot = self._snapshot()
            times, values = read_ise_series(path) if path else (None, [])
        except (OSError, ValueError) as exc:
            self._log(f"ERROR: {exc}")
            return
        if not values:
            self._log("ERROR: provide an iSE file or paste iSE data with thickness values first.")
            return
        options = snapshot.to_options()
        data = package.data_path if package is not None else self.state.source_path
        sequences = self.state.sequences

        def operation(progress, log):
            log("Reading run timing for iSE alignment...")
            return ise_gate_windows(data, sequences, options, progress)

        def ready(windows: object) -> None:
            if not windows:
                self._log(f"ERROR: the recipe has no {options.ise_valve} steps to align with.")
                return
            self._after_work = lambda: self._show_alignment(windows, times, values, options)

        self._start_worker(OperationWorker("Prepare iSE alignment", operation), ready)

    def _show_alignment(self, windows, times, values, options) -> None:
        dialog = IseAlignDialog(
            windows, times, values, options.ise_first_cycle, options.ise_valve, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.ise_first_cycle.setText(f"{dialog.first_cycle():.1f}")
            self._schedule_plan()
            self._log(f"iSE first cycle set to {dialog.first_cycle():g}.")

    def _browse_ise(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select iSE Data", "", "CSV files (*.csv);;All files (*)")
        if path:
            self.ise_file.setText(path)

    def _browse_temperature_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select Temperature Log Directory")
        if path:
            self.temperature_mode.setCurrentIndex(0)
            self.temperature_directory.setText(path)
            self._detect_zones()

    def _browse_temperature_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Temperature Logs", "", "Log files (*.jsonl *.log *.json);;All files (*)")
        if paths:
            self.temperature_mode.setCurrentIndex(1)
            self.temperature_files.setText("; ".join(paths))
            self._detect_zones()

    def _temperature_source(self) -> str | tuple[str, ...] | None:
        if self.temperature_mode.currentIndex() == 1:
            files = tuple(part.strip() for part in self.temperature_files.text().split(";") if part.strip())
            return files or None
        return self.temperature_directory.text().strip() or None

    def _temperature_source_changed(self, *_args) -> None:
        file_mode = self.temperature_mode.currentIndex() == 1
        for row, visible in ((self.temperature_directory_row, not file_mode),
                             (self.temperature_files_row, file_mode)):
            row.setVisible(visible)
            self.temperature_form.labelForField(row).setVisible(visible)
        self.temperature_directory.setEnabled(not file_mode)
        self.temperature_files.setEnabled(file_mode)
        self._set_temperature_warning(None)
        if self._temperature_source() is None and self._package is not None:
            self._show_packaged_zones()
        else:
            self._set_zones([], None)
        self._refresh_buttons()

    def _set_zones(
        self,
        zones: list[str],
        interval: float | None,
        names: dict[str, str] | None = None,
        *,
        checked: list[str] | None = None,
        plot_zones: list[str] | None = None,
        plot_checked: list[str] | None = None,
        message: str = "",
    ) -> None:
        clear_layout(self.temperature_zone_layout)
        clear_layout(self.plot_zone_layout)
        self._temperature_checks.clear()
        self._plot_checks.clear()
        names = names or {}
        groups = (
            (zones, checked, self._temperature_checks, self.temperature_zone_widget, self.temperature_zone_layout),
            (zones if plot_zones is None else plot_zones, plot_checked, self._plot_checks,
             self.plot_zone_widget, self.plot_zone_layout),
        )
        for group, selected, checks, widget, layout in groups:
            for index, zone in enumerate(group):
                label = f"Zone {zone}" + (f": {names[zone]}" if names.get(zone) else "")
                box = QCheckBox(label, widget)
                box.setChecked(selected is None or zone in selected)
                box.toggled.connect(self._schedule_plan)
                layout.addWidget(box, index // 3, index % 3)
                checks[zone] = box
        self.plot_zone_label.setVisible(bool(self._plot_checks))
        self.interval_label.setText(message or (
            f"Detected sample interval: {interval:g} s" if interval is not None else "Zones not detected."))

    def _show_packaged_zones(self) -> None:
        entry = self._package.input("temperature")
        names = self._package.manifest["zone_names"]
        status = entry.get("status")
        if status not in ("attached", "in data"):
            self._set_zones([], None, message="")
            return
        stored = entry.get("zones") or sorted(names)
        available = (entry.get("available_zones") or stored) if status == "attached" else []
        plot_checked = self._package.manifest["options"].get("plot_zones")
        self._set_zones(
            available, None, names, checked=entry.get("zones_selected"),
            plot_zones=stored, plot_checked=plot_checked, message="Zones stored in the package.",
        )

    def _zone_selection(self) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
        """Selected zones to attach (empty = all) and to plot (None = all)."""
        attach = tuple(zone for zone, box in self._temperature_checks.items() if box.isChecked())
        if self._temperature_checks and not attach:
            raise ValueError("Select at least one temperature zone.")
        if len(attach) == len(self._temperature_checks):
            attach = ()
        plot = tuple(zone for zone, box in self._plot_checks.items() if box.isChecked())
        return attach, None if len(plot) == len(self._plot_checks) else plot

    def _detect_zones(self) -> None:
        source = self._temperature_source()
        if source is None:
            self._log("ERROR: select a temperature directory or log files first.")
            return

        def operation(_progress, log):
            result = detect_temperature_zones_fast(list(source) if isinstance(source, tuple) else source)
            log(f"Detected {len(result[0])} temperature zones from recent configuration and telemetry data.")
            if result[3]:
                log(result[3])
            return result

        self._start_worker(
            OperationWorker("Detect temperature zones", operation),
            lambda result: self._zones_detected(source, result),
        )

    def _detect_zones_thorough(self) -> None:
        source = self._temperature_source()
        if source is None:
            self._log("ERROR: select a temperature directory or log files first.")
            return

        def operation(_progress, log):
            paths = list(source) if isinstance(source, tuple) else source
            samples = load_temperature_data(paths)
            names = next(
                (dict(config.get("zone_names", {})) for _, config in reversed(load_service_config_data(paths))
                 if config.get("zone_names")),
                {},
            )
            zones = temperature_zones(samples)
            warning = (
                "WARNING: configured temperature zones do not match the zones "
                "found during the thorough telemetry scan."
                if names and set(names) != set(zones) else None
            )
            log(f"Read {len(samples)} temperature samples in the thorough zone scan.")
            return zones, names, detect_sample_interval_s(samples), warning

        self._start_worker(
            OperationWorker("Thorough temperature zone scan", operation),
            lambda result: self._zones_detected(source, result),
        )

    def _zones_detected(self, source, result) -> None:
        if source != self._temperature_source():
            self._log("Temperature source changed; discarded the earlier zone scan.")
            return
        zones, names, interval, warning = result
        self._set_zones(zones, interval, names,
                        message="" if zones else "No temperature zones found.")
        self._set_temperature_warning(warning)
        self._log("Detected temperature zones: " + (", ".join(zones) if zones else "none"))

    def _set_temperature_warning(self, warning: str | None) -> None:
        self.temperature_warning.setText(warning or "")
        self.temperature_warning.setVisible(bool(warning))
