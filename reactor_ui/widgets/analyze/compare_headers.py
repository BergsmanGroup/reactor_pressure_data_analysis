"""Side-by-side comparison of the data header and a header text file."""

from __future__ import annotations

import difflib

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor, QTextFormat
from PySide6.QtWidgets import QDialog, QPlainTextEdit, QPushButton, QSplitter, QTextEdit, QVBoxLayout, QWidget

from header_text import format_human_json


def show_header_comparison(parent: QWidget, data_header: dict, text_header: dict) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Compare Headers")
    dialog.resize(1100, 700)
    layout = QVBoxLayout(dialog)
    panes = QSplitter(Qt.Orientation.Horizontal, dialog)
    views = []
    rendered = [format_human_json(data_header), format_human_json(text_header)]
    for value in rendered:
        view = QPlainTextEdit(panes)
        view.setReadOnly(True)
        view.setTabChangesFocus(True)
        view.setFont(QFont("JetBrains Mono", 10))
        view.setStyleSheet("QPlainTextEdit { background-color: #000000; color: #F4F7FF; }")
        view.setPlainText(value)
        panes.addWidget(view)
        views.append(view)
    _highlight_diff(views[0], views[1], rendered[0], rendered[1])
    _synchronize_scrolling(views[0], views[1])
    layout.addWidget(panes)
    close = QPushButton("Close", dialog)
    close.clicked.connect(dialog.accept)
    layout.addWidget(close)
    dialog.exec()


def _highlight_diff(left: QPlainTextEdit, right: QPlainTextEdit, left_text: str, right_text: str) -> None:
    colors = (QColor("#7A263A"), QColor("#1D6B4F"))
    selections: tuple[list, list] = ([], [])
    lines = (left_text.splitlines(), right_text.splitlines())
    matcher = difflib.SequenceMatcher(a=lines[0], b=lines[1], autojunk=False)
    for tag, left_start, left_end, right_start, right_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag in {"replace", "delete"}:
            _add_line_selections(selections[0], left.document(), left_start, left_end, colors[0])
        if tag in {"replace", "insert"}:
            _add_line_selections(selections[1], right.document(), right_start, right_end, colors[1])
    left.setExtraSelections(selections[0])
    right.setExtraSelections(selections[1])


def _add_line_selections(selections: list, document, start: int, end: int, color: QColor) -> None:
    for line_number in range(start, end):
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        cursor.movePosition(QTextCursor.MoveOperation.Down, QTextCursor.MoveMode.MoveAnchor, line_number)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfLine, QTextCursor.MoveMode.KeepAnchor)
        selection = QTextEdit.ExtraSelection()
        selection.cursor = cursor
        selection.format = QTextCharFormat()
        selection.format.setBackground(color)
        selection.format.setForeground(QColor("#FFFFFF"))
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selections.append(selection)


def _synchronize_scrolling(left: QPlainTextEdit, right: QPlainTextEdit) -> None:
    syncing = False

    def sync(target, value: int) -> None:
        nonlocal syncing
        if syncing:
            return
        syncing = True
        target.setValue(value)
        syncing = False

    for source, target in ((left, right), (right, left)):
        source.verticalScrollBar().valueChanged.connect(
            lambda value, bar=target.verticalScrollBar(): sync(bar, value)
        )
        source.horizontalScrollBar().valueChanged.connect(
            lambda value, bar=target.horizontalScrollBar(): sync(bar, value)
        )
