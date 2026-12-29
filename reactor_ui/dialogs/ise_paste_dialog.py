"""Paste iSE thickness readings instead of choosing a file."""

from __future__ import annotations

from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from ise_utils import parse_ise_table


class IsePasteDialog(QDialog):
    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Paste iSE Data")
        self.resize(460, 520)
        layout = QVBoxLayout(self)
        hint = QLabel(
            "Paste the iSE output (or cells copied from Excel): time in minutes and thickness, "
            "or a single thickness column. Title lines and blank cells are ignored.", self)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.editor = QPlainTextEdit(self)
        self.editor.setFont(QFont("JetBrains Mono", 10))
        self.editor.setAccessibleName("Pasted iSE data")
        layout.addWidget(self.editor, 1)
        paste = QPushButton("Paste from Clipboard", self)
        paste.clicked.connect(lambda: self.editor.setPlainText(QGuiApplication.clipboard().text()))
        layout.addWidget(paste)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.editor.textChanged.connect(self._update)
        self.editor.setPlainText(text)
        self._update()

    def readings(self) -> tuple[list[float] | None, list[float]]:
        return parse_ise_table(self.editor.toPlainText())

    def _update(self) -> None:
        times, values = self.readings()
        empty = not self.editor.toPlainText().strip()
        if values:
            message = f"{len(values)} readings, {min(values):g} to {max(values):g}"
            if times:
                message += f"; time {times[0]:.1f} to {times[-1]:.1f} min"
            else:
                message += "; no time column"
        elif empty:
            message = "Empty: OK removes any pasted data."
        else:
            message = "No thickness values found."
        self.status.setText(message)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(values) or empty)
