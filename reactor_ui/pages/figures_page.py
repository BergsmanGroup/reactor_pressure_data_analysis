"""Sequence analysis and reusable figures for an analysis package."""

from __future__ import annotations

import csv
import json
import os
import tempfile
from pathlib import Path

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton, QSpinBox, QSplitter, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from analysis_package import AnalysisPackage, PackageError
from pipeline import ProcessingOptions, ReactorPipeline
from sequence_analysis import read_cycle_summaries, sequence_table


class FiguresPage(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.package = None
        self.rows = []
        self.curves = []
        self.saved = {}
        self._root = None
        outer = QVBoxLayout(self)
        outer.addWidget(QLabel("Sequence analysis and figures", self))
        self.splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.splitter.setChildrenCollapsible(False)
        outer.addWidget(self.splitter, 1)
        table_panel = QWidget(self.splitter)
        layout = QVBoxLayout(table_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Cycles to skip at start of each sequence", self))
        self.skip = QSpinBox(self)
        self.skip.setRange(0, 1000000)
        self.skip.setValue(1)
        self.skip.valueChanged.connect(self.refresh_table)
        controls.addWidget(self.skip)
        self.csv_button = QPushButton("Export table CSV...", self)
        self.csv_button.clicked.connect(self.export_table)
        controls.addWidget(self.csv_button)
        controls.addStretch()
        layout.addLayout(controls)
        self.status = QLabel("Open a processed analysis package.", self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(self)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(80)
        layout.addWidget(self.table, 1)

        curve_panel = QWidget(self.splitter)
        layout = QVBoxLayout(curve_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        curve_controls = QHBoxLayout()
        self.x = QComboBox(self)
        self.y = QComboBox(self)
        for selector in (self.x, self.y):
            selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            selector.setMinimumContentsLength(25)
        self.curve_label = QLineEdit(self)
        self.curve_label.setPlaceholderText("Curve legend label")
        for label, widget in (("X", self.x), ("Y", self.y)):
            curve_controls.addWidget(QLabel(label, self))
            curve_controls.addWidget(widget)
        curve_controls.addStretch()
        layout.addLayout(curve_controls)
        curve_options = QHBoxLayout()
        self.curve_sequences = QLineEdit(self)
        self.curve_sequences.setPlaceholderText("All sequences (e.g. 1-3, 5 or sequence names)")
        self.curve_sequences.setToolTip(
            "Sequences to plot for this curve. Use 1-based table row numbers, ranges such as 2-4, "
            "or exact sequence names, separated by commas. Leave blank to use every sequence."
        )
        for label, widget in (("Legend", self.curve_label), ("Sequences", self.curve_sequences)):
            curve_options.addWidget(QLabel(label, self))
            curve_options.addWidget(widget, 1)
        add = QPushButton("Add curve", self)
        add.clicked.connect(self.add_curve)
        curve_options.addWidget(add)
        remove = QPushButton("Remove curve", self)
        remove.clicked.connect(self.remove_curve)
        curve_options.addWidget(remove)
        layout.addLayout(curve_options)
        self.curve_list = QListWidget(self)
        self.curve_list.setMinimumHeight(40)
        layout.addWidget(self.curve_list, 1)
        form = QFormLayout()
        self.title = QLineEdit(self)
        self.xlabel = QLineEdit(self)
        self.ylabel = QLineEdit(self)
        self.legend_title = QLineEdit(self)
        for label, widget in (("Figure title", self.title), ("X axis", self.xlabel),
                              ("Y axis", self.ylabel), ("Legend title", self.legend_title)):
            form.addRow(label, widget)
            widget.textChanged.connect(self.draw)
        layout.addLayout(form)
        saved_controls = QHBoxLayout()
        self.saved_box = QComboBox(self)
        saved_controls.addWidget(self.saved_box)
        for title, slot in (("Open figure", self.open_figure), ("Save figure...", self.save_figure),
                            ("Export image...", self.export_figure)):
            button = QPushButton(title, self)
            button.clicked.connect(slot)
            saved_controls.addWidget(button)
        layout.addLayout(saved_controls)

        plot_panel = QWidget(self.splitter)
        layout = QVBoxLayout(plot_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        self.figure = Figure(layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(150)
        layout.addWidget(NavigationToolbar2QT(self.canvas, self))
        layout.addWidget(self.canvas, 1)
        for index, stretch in enumerate((2, 1, 3)):
            self.splitter.setStretchFactor(index, stretch)
        self.state.changed.connect(self.reload)
        self.state.busy_changed.connect(lambda _busy: self._update_enabled())
        self._update_enabled()

    def _update_enabled(self):
        enabled = self.package is not None and not self.state.busy
        self.csv_button.setEnabled(enabled and bool(self.rows))
        self.skip.setEnabled(enabled)

    def reload(self):
        root = self.state.package_dir
        if root is None:
            self.package = None
            self.rows = []
            self._root = None
            self.saved = {}
            self.saved_box.clear()
            self.curves = []
            self.curve_list.clear()
            self.status.setText("Open a processed analysis package.")
            self.refresh_table()
            return
        try:
            package = AnalysisPackage.open(root)
            summaries = read_cycle_summaries(package.data_path)
            exposure_rows = []
            exposure_files = [name for name, entry in package.manifest["results"].items()
                              if entry.get("artifact") == "exposure"]
            if exposure_files:
                with package.result_path(exposure_files[0]).open(encoding="utf-8-sig", newline="") as handle:
                    exposure_rows = list(csv.DictReader(handle))
            if Path(root) != self._root:
                self.saved = self._load_saved(package)
                self.saved_box.clear()
                self.saved_box.addItems(sorted(self.saved))
                self.curves = []
                self.curve_list.clear()
                self._root = Path(root)
            self.package = package
            self.summaries = summaries
            self.exposure_rows = exposure_rows
            self.refresh_table()
        except (OSError, ValueError, KeyError, PackageError) as exc:
            self.package = None
            self.rows = []
            self.table.clear()
            self.table.setRowCount(0)
            self.draw()
            self.status.setText(f"Could not load sequence analysis: {exc}")
            self._update_enabled()

    def refresh_table(self, *_args):
        if self.package is None:
            self.table.clear()
            self.table.setRowCount(0)
            self.draw()
            self._update_enabled()
            return
        try:
            names = {int(k): v for k, v in self.package.manifest["valve_names"].items()}
            entry = self.package.input("ise")
            options = ProcessingOptions(valve_names=names, ise_valve=entry.get("valve", "Valve7"))
            valve = ReactorPipeline("", "", self.state.sequences, options)._resolved_ise_valve()
            self.rows = sequence_table(
                self.state.sequences, names, valve, self.summaries,
                self.skip.value(), self.exposure_rows,
            )
        except (ValueError, KeyError, TypeError) as exc:
            self.rows = []
            self.status.setText(f"Could not calculate sequence analysis: {exc}")
            self._update_enabled()
            return
        columns = list(dict.fromkeys(key for row in self.rows for key in row))
        self.table.clear()
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        self.table.setRowCount(len(self.rows))
        for i, row in enumerate(self.rows):
            for j, key in enumerate(columns):
                value = row.get(key)
                text = "" if value is None else f"{value:.6g}" if isinstance(value, float) else str(value)
                self.table.setItem(i, j, QTableWidgetItem(text))
        numeric = [key for key in columns if any(isinstance(row.get(key), (int, float)) for row in self.rows)]
        for combo in (self.x, self.y):
            old = combo.currentText()
            combo.clear()
            choices = (["Sequence"] if combo is self.x and "Sequence" in columns else []) + numeric
            combo.addItems(choices)
            width = max((combo.fontMetrics().horizontalAdvance(item) for item in choices), default=0) + 60
            combo.view().setMinimumWidth(width)
            if old in numeric:
                combo.setCurrentText(old)
        message = (
            "Skipped cycles are excluded from statistics and baselines. "
            "Thickness is the difference between consecutive iSE readings; ambiguous intervals are omitted."
        )
        if self.package.input("ise").get("status") != "attached":
            message += " No iSE data is attached."
        self.status.setText(message)
        self.draw()
        self._update_enabled()

    def _selected_rows(self, spec):
        """Return table rows chosen by a curve's sequence filter; blank selects all."""
        spec = (spec or "").strip()
        if not spec:
            return list(self.rows)
        names = [str(row.get("Sequence")) for row in self.rows]
        chosen = set()
        for token in (part.strip() for part in spec.split(",")):
            if not token:
                continue
            if token in names:
                chosen.add(names.index(token))
                continue
            start, dash, end = token.partition("-")
            try:
                first = int(start)
                last = int(end) if dash else first
            except ValueError:
                raise ValueError(f"Unknown sequence '{token}'.") from None
            if first > last:
                first, last = last, first
            if first < 1 or last > len(self.rows):
                raise ValueError(f"Sequence '{token}' is outside 1-{len(self.rows)}.")
            chosen.update(range(first - 1, last))
        return [row for index, row in enumerate(self.rows) if index in chosen]

    @staticmethod
    def _curve_text(curve):
        text = f"{curve['label']}: {curve['y']} vs {curve['x']}"
        return text + (f"  [sequences: {curve['sequences']}]" if curve.get("sequences") else "")

    def add_curve(self):
        if not self.x.currentText() or not self.y.currentText():
            self.status.setText("Select numeric X and Y columns first.")
            return
        sequences = self.curve_sequences.text().strip()
        try:
            self._selected_rows(sequences)
        except ValueError as exc:
            self.status.setText(f"Invalid sequence filter: {exc}")
            return
        curve = {"x": self.x.currentText(), "y": self.y.currentText(),
                 "label": self.curve_label.text().strip() or self.y.currentText(),
                 "sequences": sequences}
        self.curves.append(curve)
        self.curve_list.addItem(self._curve_text(curve))
        self.draw()

    def remove_curve(self):
        index = self.curve_list.currentRow()
        if index >= 0:
            self.curve_list.takeItem(index)
            self.curves.pop(index)
            self.draw()

    def draw(self, *_args):
        self.figure.clear()
        axis = self.figure.subplots()
        for curve in self.curves:
            try:
                rows = self._selected_rows(curve.get("sequences", ""))
            except ValueError:
                rows = []
            points = [(row.get(curve["x"]), row.get(curve["y"])) for row in rows]
            points = [(x, y) for x, y in points
                      if isinstance(x, (int, float, str)) and isinstance(y, (int, float))]
            axis.plot([x for x, _ in points], [y for _, y in points], marker="o", label=curve["label"])
        axis.set_title(self.title.text())
        axis.set_xlabel(self.xlabel.text())
        axis.set_ylabel(self.ylabel.text())
        if self.curves:
            axis.legend(title=self.legend_title.text() or None)
        self.canvas.draw_idle()

    def _load_saved(self, package):
        path = package.results_dir / "saved_figures.json"
        if not path.exists():
            return {}
        obj = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("Invalid saved figure definitions.")
        return obj

    def save_figure(self):
        if self.package is None or self.state.busy or self.package.read_only:
            self.status.setText("Open a writable package before saving a figure.")
            return
        if not self.curves:
            self.status.setText("Add a curve before saving.")
            return
        name, ok = QInputDialog.getText(self, "Save figure", "Figure name:")
        name = name.strip()
        if not ok or not name:
            return
        if name in self.saved and QMessageBox.question(
            self, "Replace figure", f"Replace the saved figure '{name}'?"
        ) != QMessageBox.StandardButton.Yes:
            return
        saved = dict(self.saved)
        saved[name] = {"skip": self.skip.value(), "curves": [dict(curve) for curve in self.curves],
                       "title": self.title.text(), "xlabel": self.xlabel.text(),
                       "ylabel": self.ylabel.text(), "legend_title": self.legend_title.text()}
        target = self.package.results_dir / "saved_figures.json"
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".figures-", suffix=".tmp", dir=target.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(saved, handle, indent=2, ensure_ascii=False)
            os.replace(temporary, target)
        except OSError as exc:
            self.status.setText(f"Could not save figure: {exc}")
            return
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
        self.saved = saved
        self.saved_box.clear()
        self.saved_box.addItems(sorted(saved))
        self.saved_box.setCurrentText(name)
        self.status.setText(f"Saved figure '{name}' in the package.")

    def open_figure(self):
        name = self.saved_box.currentText()
        if not name:
            self.status.setText("No saved figure selected.")
            return
        try:
            definition = self.saved[name]
            curves = definition["curves"]
            if not isinstance(curves, list) or not all(
                isinstance(curve, dict) and all(isinstance(curve.get(k), str) for k in ("x", "y", "label"))
                and isinstance(curve.get("sequences", ""), str)
                for curve in curves
            ):
                raise ValueError("Invalid curve definition.")
            self.skip.setValue(int(definition["skip"]))
            self.curves = [dict(curve) for curve in curves]
            self.curve_list.clear()
            for curve in self.curves:
                self.curve_list.addItem(self._curve_text(curve))
            for key, widget in (("title", self.title), ("xlabel", self.xlabel),
                                ("ylabel", self.ylabel), ("legend_title", self.legend_title)):
                widget.setText(definition.get(key, ""))
            self.draw()
        except (ValueError, TypeError, KeyError) as exc:
            self.status.setText(f"Could not open figure '{name}': {exc}")

    def export_table(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export sequence table", "", "CSV files (*.csv)")
        if not path or not self.rows:
            return
        columns = list(dict.fromkeys(key for row in self.rows for key in row))
        try:
            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=columns)
                writer.writeheader()
                writer.writerows(self.rows)
        except OSError as exc:
            self.status.setText(f"Could not export table: {exc}")

    def export_figure(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export figure", "", "PNG (*.png);;PDF (*.pdf);;SVG (*.svg)")
        if path:
            try:
                self.figure.savefig(path)
            except (OSError, ValueError) as exc:
                self.status.setText(f"Could not export figure: {exc}")
