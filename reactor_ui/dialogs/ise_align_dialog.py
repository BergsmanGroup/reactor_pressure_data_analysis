"""Align iSE readings with gate-valve rows of the expanded recipe."""

from __future__ import annotations

import math

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class IseAlignDialog(QDialog):
    def __init__(
        self,
        rows: list[tuple[int, int]],
        cycle_sequence_map: dict[int, str],
        values: list[float],
        first_cycle: float = 1.0,
        valve: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Align iSE Data")
        self.resize(750, 650)
        self.rows = rows
        self.values = values
        self.valve = valve
        self.starts = [
            (cycle + 0.5 * instance, index)
            for index, (cycle, instance) in enumerate(rows)
            if instance < 2
        ]
        if not self.starts:
            raise ValueError("There are no gate-valve rows to align.")

        sequence_cycles: dict[int, int] = {}
        counts: dict[str, int] = {}
        for cycle, sequence in sorted(cycle_sequence_map.items()):
            counts[sequence] = counts.get(sequence, 0) + 1
            sequence_cycles[cycle] = counts[sequence]

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("First iSE reading start position", self))
        self.start_box = QSpinBox(self)
        self.start_box.setAccessibleName("First iSE reading start position")
        self.start_box.setRange(1, len(self.starts))
        controls.addWidget(self.start_box)
        self.start_label = QLabel(self)
        controls.addWidget(self.start_label)
        controls.addStretch()
        end_button = QPushButton("Match Last Reading to Last Planned Step", self)
        end_button.setToolTip("Use when the iSE stopped at the end of the planned recipe.")
        end_button.clicked.connect(self.align_end)
        controls.addWidget(end_button)
        layout.addLayout(controls)

        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        note = QLabel("Showing the planned recipe; an interrupted run may have fewer cycles.", self)
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QTableWidget(self)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Cycle", "Sequence", "Seq cycle", "iSE thickness"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Use This Start")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.table.setRowCount(len(rows) + len(values))
        for index, (cycle, _) in enumerate(rows):
            sequence = cycle_sequence_map.get(cycle, "")
            for column, text in enumerate((
                str(cycle), sequence, str(sequence_cycles.get(cycle, "")),
            )):
                self.table.setItem(index, column, QTableWidgetItem(text))
        current = math.floor(first_cycle) + (0.5 if first_cycle % 1 >= 0.5 else 0.0)
        index = next((i for i, (value, _) in enumerate(self.starts) if value >= current),
                     len(self.starts) - 1)
        self.start_box.setValue(index + 1)
        self.start_box.valueChanged.connect(self._update_table)
        self._update_table()

    def first_cycle(self) -> float:
        return self.starts[self.start_box.value() - 1][0]

    def align_end(self) -> None:
        target = max(0, len(self.rows) - len(self.values))
        index = min(range(len(self.starts)), key=lambda i: abs(self.starts[i][1] - target))
        self.start_box.setValue(index + 1)

    def _update_table(self, *_args) -> None:
        first = self.starts[self.start_box.value() - 1][1]
        self.table.setRowCount(max(len(self.rows), first + len(self.values)))
        for row in range(self.table.rowCount()):
            reading = row - first
            text = str(self.values[reading]) if 0 <= reading < len(self.values) else ""
            self.table.setItem(row, 3, QTableWidgetItem(text))
        available = len(self.rows) - first
        overflow = max(0, len(self.values) - available)
        self.start_label.setText(f"(cycle {self.first_cycle():g})")
        text = f"{self.valve or 'iSE valve'}: {len(self.values)} readings; {overflow} beyond the last gate-valve row."
        if any(instance >= 2 for _, instance in self.rows):
            text += " The first reading can start only at the first or second valve row of a cycle."
        self.summary.setText(text)
        self.table.selectRow(first)
        self.table.scrollToItem(self.table.item(first, 0))
