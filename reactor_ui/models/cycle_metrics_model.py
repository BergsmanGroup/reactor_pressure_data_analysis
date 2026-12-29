"""Read-only per-cycle table for the Advanced Analysis page."""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor, QFont

import advanced_analysis as aa
from reactor_ui.models.sequence_summary_model import format_cell, tsv


class CycleMetricsModel(QAbstractTableModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.result: aa.AdvancedAnalysisResult | None = None
        self.columns: list[str] = []

    def set_result(self, result: aa.AdvancedAnalysisResult | None) -> None:
        self.beginResetModel()
        self.result = result
        self.columns = list(result.cycle_columns) if result is not None else []
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() or self.result is None else len(self.result.cycle_rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.columns)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.result is None:
            return None
        row = self.result.cycle_rows[index.row()]
        column = self.columns[index.column()]
        value = row.get(column)
        excluded = (row["Cycle"], column) in self.result.excluded
        if role == Qt.ItemDataRole.DisplayRole:
            return format_cell(value)
        if role == Qt.ItemDataRole.ToolTipRole:
            if excluded:
                return "Excluded from sequence statistics (start-of-sequence transient)"
            return repr(value) if isinstance(value, float) else None
        if role == Qt.ItemDataRole.ForegroundRole and excluded:
            return QColor(140, 140, 140)
        if role == Qt.ItemDataRole.FontRole and excluded:
            font = QFont()
            font.setItalic(True)
            return font
        if role == Qt.ItemDataRole.TextAlignmentRole and isinstance(value, (int, float)):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self.columns[section] if 0 <= section < len(self.columns) else None
        return section + 1

    def to_tsv(self) -> str:
        rows = self.result.cycle_rows if self.result is not None else []
        return tsv(self.columns, [[row.get(c) for c in self.columns] for row in rows])
