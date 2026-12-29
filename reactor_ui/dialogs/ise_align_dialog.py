"""Choose the iSE first cycle by lining readings up with the gate-valve steps."""

from __future__ import annotations

import math
import statistics

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

_MAX_LABELS = 30


class IseAlignDialog(QDialog):
    """
    ``windows`` are ``(cycle, instance, start_s, end_s)`` for each gate-valve
    step. Reading *i* belongs to window ``start + i``, matching how processing
    assigns readings from the first cycle onward.
    """

    def __init__(
        self,
        windows: list[tuple[int, int, float, float]],
        times_min: list[float] | None,
        values: list[float],
        first_cycle: float = 1.0,
        valve: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Align iSE Data")
        self.resize(1000, 650)
        self.windows = windows
        self.times = times_min
        self.values = values
        # Processing can start at a cycle (instance 0) or half-cycle (instance 1).
        self.starts = [(cycle + 0.5 * instance, index)
                       for index, (cycle, instance, _, _) in enumerate(windows) if instance < 2]

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("First reading is at cycle", self))
        self.start_box = QComboBox(self)
        self.start_box.setAccessibleName("First reading cycle")
        for value, _ in self.starts:
            self.start_box.addItem(f"{value:g}")
        controls.addWidget(self.start_box)
        for text, step in (("◀ Earlier", -1), ("Later ▶", 1)):
            button = QPushButton(text, self)
            button.clicked.connect(lambda _=False, step=step: self._step(step))
            controls.addWidget(button)
        end_button = QPushButton("Match Last Reading to Last Step", self)
        end_button.setToolTip("Use when the iSE was stopped at the end of the run.")
        end_button.clicked.connect(self.align_end)
        controls.addWidget(end_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.figure = Figure(layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        layout.addWidget(NavigationToolbar2QT(self.canvas, self))
        layout.addWidget(self.canvas, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Use This Start")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._build_plot(valve)
        current = math.floor(first_cycle) + (0.5 if first_cycle % 1 >= 0.5 else 0.0)
        index = next((i for i, (value, _) in enumerate(self.starts) if value >= current), 0)
        self.start_box.setCurrentIndex(index)
        self.start_box.currentIndexChanged.connect(self._update_plot)
        self._update_plot()

    def first_cycle(self) -> float:
        return self.starts[self.start_box.currentIndex()][0]

    def _step(self, step: int) -> None:
        index = self.start_box.currentIndex() + step
        self.start_box.setCurrentIndex(max(0, min(len(self.starts) - 1, index)))

    def align_end(self) -> None:
        target = max(0, len(self.windows) - len(self.values))
        self.start_box.setCurrentIndex(
            min(range(len(self.starts)), key=lambda i: abs(self.starts[i][1] - target)))

    def placement(self) -> tuple[list[float], list[float], list[float]]:
        """Times (min), values, and timing mismatch (min) of the readings shown."""
        first = self.starts[self.start_box.currentIndex()][1]
        mids = [(start + end) / 120.0 for _, _, start, end in self.windows[first:]]
        count = min(len(mids), len(self.values))
        if self.times is None:
            return mids[:count], self.values[:count], []
        offsets = [mids[i] - self.times[i] for i in range(count)]
        offset = statistics.median(offsets) if offsets else mids[0] - self.times[0]
        shown = [time + offset for time in self.times]
        return shown, self.values, [shown[i] - mids[i] for i in range(count)]

    def _build_plot(self, valve: str) -> None:
        rows = 2 if self.times is not None else 1
        axes = self.figure.subplots(rows, 1, sharex=True, squeeze=False,
                                    height_ratios=[3, 1][:rows])[:, 0]
        self.axis = axes[0]
        self.mismatch_axis = axes[1] if rows > 1 else None
        every = max(1, math.ceil(len(self.windows) / _MAX_LABELS))
        for index, (cycle, instance, start, end) in enumerate(self.windows):
            for axis in axes:
                axis.axvspan(start / 60.0, end / 60.0, color="#0072B2", alpha=0.18, lw=0)
            if index % every == 0:
                self.axis.text((start + end) / 120.0, 1.0, f"{cycle + 0.5 * instance:g}",
                               transform=self.axis.get_xaxis_transform(), rotation=90,
                               fontsize=8, va="bottom", ha="center")
        self.axis.set_ylabel("Thickness (nm)")
        title = f"Shaded: {valve or 'iSE valve'} steps, labelled by cycle"
        self.axis.set_title(title, fontsize=10, pad=22)
        axes[-1].set_xlabel("Run time (min)")
        self.points, = self.axis.plot([], [], "o", color="#D55E00", ms=4)
        if self.mismatch_axis is not None:
            self.mismatch_axis.axhline(0, color="#888888", lw=0.8)
            self.mismatch_axis.set_ylabel("Timing\nmismatch (min)")
            self.mismatches, = self.mismatch_axis.plot([], [], "o-", color="#D55E00", ms=3)

    def _update_plot(self, *_args) -> None:
        times, values, mismatch = self.placement()
        self.points.set_data(times, values)
        first = self.starts[self.start_box.currentIndex()][1]
        available = len(self.windows) - first
        count = min(available, len(self.values))
        last_cycle, last_instance = self.windows[first + count - 1][:2]
        text = (f"{len(self.values)} readings; reading 1 at cycle {self.first_cycle():g}, "
                f"reading {count} at cycle {last_cycle + 0.5 * last_instance:g}.")
        if len(self.values) > available:
            text += f" {len(self.values) - available} reading(s) fall after the run ends."
        elif available > len(self.values):
            text += f" {available - len(self.values)} later step(s) have no reading."
        if self.mismatch_axis is None:
            text += " No time column, so readings are placed on each step in order."
        else:
            self.mismatches.set_data(times[:len(mismatch)], mismatch)
            largest = max(map(abs, mismatch), default=0.0)
            limit = max(1.0, largest * 1.2)
            self.mismatch_axis.set_ylim(-limit, limit)
            text += (f" Largest timing mismatch: {largest:.1f} min (smaller fits better, but a regular "
                     "recipe can fit equally well a whole cycle earlier or later).")
        self.summary.setText(text)
        self.axis.relim()
        self.axis.autoscale_view(scalex=False)
        self.canvas.draw_idle()
