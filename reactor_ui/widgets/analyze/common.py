"""Small layout helpers shared by the Analyze steps."""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLineEdit, QPushButton, QWidget


def path_row(parent: QWidget, button_text: str, action: Callable[[], None]) -> tuple[QWidget, QLineEdit]:
    row = QWidget(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    entry = QLineEdit(row)
    button = QPushButton(button_text, row)
    button.clicked.connect(action)
    layout.addWidget(entry, 1)
    layout.addWidget(button)
    return row, entry


def button_row(parent: QWidget, *buttons: QPushButton) -> QWidget:
    row = QWidget(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    for button in buttons:
        layout.addWidget(button)
    layout.addStretch(1)
    return row


def clear_layout(layout: QGridLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item.widget() is not None:
            item.widget().hide()
            item.widget().deleteLater()
