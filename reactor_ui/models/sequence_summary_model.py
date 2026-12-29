"""Editable per-sequence table for the Advanced Analysis page."""

from __future__ import annotations

import math

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import QComboBox, QStyledItemDelegate, QWidget

import advanced_analysis as aa

EDITABLE = {"Series", "Variable", "Value", "Unit", "Fit"}


def format_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return "" if not math.isfinite(value) else f"{value:.4g}"
    return str(value)


def tsv(headers: list[str], rows: list[list[object]]) -> str:
    def clean(value: object) -> str:
        if isinstance(value, float):
            return "" if not math.isfinite(value) else repr(value)
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        return "" if value is None else str(value).replace("\t", " ").replace("\n", " ")

    lines = ["\t".join(headers)]
    lines += ["\t".join(clean(value) for value in row) for row in rows]
    return "\n".join(lines)


class SequenceSummaryModel(QAbstractTableModel):
    """Annotation columns (Include … Fit) are editable; metric columns are read-only."""

    annotations_changed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.result: aa.AdvancedAnalysisResult | None = None
        self.annotations = aa.AnnotationSet()
        self.columns: list[str] = []
        self.rows: list[dict] = []

    def set_analysis(self, result: aa.AdvancedAnalysisResult | None, annotations: aa.AnnotationSet | None) -> None:
        self.beginResetModel()
        self.result = result
        self.annotations = annotations or aa.AnnotationSet()
        self._rebuild()
        self.endResetModel()

    def _rebuild(self) -> None:
        if self.result is None:
            self.columns, self.rows = [], []
        else:
            self.columns, self.rows = aa.sequence_table(self.result, self.annotations)

    def _refresh_all(self) -> None:
        old_columns = self.columns
        self._rebuild()
        if self.columns != old_columns:
            self.beginResetModel()
            self.endResetModel()
        elif self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, len(self.columns) - 1))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.columns)

    def key(self, row: int) -> str:
        return str(self.rows[row]["Key"])

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        column = self.columns[index.column()]
        value = self.rows[index.row()].get(column)
        if column == "Include":
            if role == Qt.ItemDataRole.CheckStateRole:
                return Qt.CheckState.Checked if value else Qt.CheckState.Unchecked
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return format_cell(value)
        if role == Qt.ItemDataRole.EditRole:
            return "" if value is None else (f"{value:g}" if isinstance(value, float) else str(value))
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == "Recipe":
                return str(value)
            if isinstance(value, float):
                return repr(value)
        if role == Qt.ItemDataRole.TextAlignmentRole and isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        flags = super().flags(index)
        if not index.isValid():
            return flags
        column = self.columns[index.column()]
        if column == "Include":
            return flags | Qt.ItemFlag.ItemIsUserCheckable
        if column in EDITABLE:
            if column == "Fit" and not self.rows[index.row()].get("Series"):
                return flags
            return flags | Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index: QModelIndex, value: object, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if not index.isValid():
            return False
        column = self.columns[index.column()]
        key = self.key(index.row())
        annotation = self.annotations.sequences.setdefault(key, aa.SequenceAnnotation(include=False))
        if column == "Include" and role == Qt.ItemDataRole.CheckStateRole:
            annotation.include = Qt.CheckState(value) == Qt.CheckState.Checked
        elif role != Qt.ItemDataRole.EditRole or column not in EDITABLE:
            return False
        elif column == "Value":
            text = str(value).strip()
            if not text:
                annotation.value = None
            else:
                try:
                    number = float(text)
                except ValueError:
                    return False
                if not math.isfinite(number):
                    return False
                annotation.value = number
        elif column == "Fit":
            model = next((m for m in aa.FIT_MODELS if m.casefold() == str(value).strip().casefold()), None)
            if model is None or not annotation.series:
                return False
            self.annotations.series_models[annotation.series] = model
        elif column == "Series":
            annotation.series = str(value).strip()
            if annotation.series and annotation.series not in self.annotations.series_models:
                self.annotations.series_models[annotation.series] = aa.suggest_model(annotation.variable)
        elif column == "Variable":
            annotation.variable = str(value).strip()
        elif column == "Unit":
            annotation.unit = str(value).strip()
        self._refresh_all()
        self.annotations_changed.emit()
        return True

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            if orientation == Qt.Orientation.Horizontal:
                return self.columns[section] if 0 <= section < len(self.columns) else None
            return section + 1
        if role == Qt.ItemDataRole.ToolTipRole and orientation == Qt.Orientation.Horizontal:
            column = self.columns[section]
            if column in EDITABLE or column == "Include":
                return "Editable: double-click to change. Fit applies to every sequence in the series."
            if column == "GPC":
                return "Regression growth per cycle (nm/cycle), transient readings excluded"
        return None

    def to_tsv(self) -> str:
        return tsv(self.columns, [[row.get(c) for c in self.columns] for row in self.rows])


class FitDelegate(QStyledItemDelegate):
    """Combo-box editor for the Fit column."""

    def createEditor(self, parent: QWidget, option, index: QModelIndex) -> QWidget:
        combo = QComboBox(parent)
        combo.addItems(list(aa.FIT_MODELS))
        return combo

    def setEditorData(self, editor: QWidget, index: QModelIndex) -> None:
        position = editor.findText(str(index.data(Qt.ItemDataRole.EditRole)))
        editor.setCurrentIndex(max(0, position))

    def setModelData(self, editor: QWidget, model, index: QModelIndex) -> None:
        model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)
