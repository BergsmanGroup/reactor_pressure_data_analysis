"""
advanced_plots.py
-----------------
Matplotlib figures for the Advanced Analysis page and export. Builders only
use ``matplotlib.figure.Figure`` (no pyplot state), so they are safe on the
GUI thread and in worker threads.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from matplotlib.figure import Figure

import advanced_analysis as aa

ALL_SERIES = ""
MARKERS = ("o", "s", "^", "D", "v", "P", "X", "<", ">", "*")


@dataclass(frozen=True)
class FigureSpec:
    key: str
    title: str
    per_sequence: bool
    has_metric: bool = False


FIGURES: tuple[FigureSpec, ...] = (
    FigureSpec("thickness", "Thickness vs cycle", False),
    FigureSpec("half_cycle", "Half-cycle thickness vs cycle", False),
    FigureSpec("layer", "Layer thickness vs cycle", False),
    FigureSpec("exposure", "Exposure vs cycle", False),
    FigureSpec("leak_rate", "Leak rate vs cycle", False, True),
    FigureSpec("temperature", "Temperature vs cycle", False),
    FigureSpec("seq_gpc", "GPC vs variable", True),
    FigureSpec("seq_half", "Half-cycle growth vs variable", True),
    FigureSpec("seq_exposure", "Exposure vs variable", True),
    FigureSpec("seq_leak", "Leak rate vs variable", True, True),
    FigureSpec("seq_gpe", "Growth per exposure vs variable", True),
    FigureSpec("gpc_vs_leak", "GPC vs leak rate", True, True),
    FigureSpec("seq_metric", "Metric vs variable", True, True),
)
FIGURE_BY_KEY = {spec.key: spec for spec in FIGURES}

LEAK_OPTIONS = ("Leak rate", "Excess leak rate")


def metric_options(result: aa.AdvancedAnalysisResult, key: str) -> list[str]:
    if key in ("leak_rate", "seq_leak"):
        return list(LEAK_OPTIONS)
    if key == "gpc_vs_leak":
        options = []
        for precursor in result.precursors:
            for suffix in ("LeakRate", "ExcessLeakRate"):
                column = f"{precursor}_{suffix}_mean"
                if column in result.summary_columns():
                    options.append(column)
        return options
    if key == "seq_metric":
        metrics = result.numeric_summary_metrics()
        return sorted(metrics, key=lambda m: m != "GPC")
    return []


def _new_figure(fig: Figure | None) -> Figure:
    if fig is None:
        fig = Figure(figsize=(9.0, 5.2), layout="constrained")
    else:
        fig.clear()
    return fig


def _empty(fig: Figure, title: str, message: str) -> Figure:
    ax = fig.add_subplot(111)
    ax.set_title(title)
    ax.text(0.5, 0.5, message, ha="center", va="center", transform=ax.transAxes, color="0.4", wrap=True)
    ax.set_xticks([])
    ax.set_yticks([])
    fig.advanced_empty = True
    return fig


def _label_base(label: str) -> str:
    return label.split(" (")[0]


def _color_map(names) -> dict[str, str]:
    return {name: f"C{i % 10}" for i, name in enumerate(names)}


def _shade_sequences(ax, result: aa.AdvancedAnalysisResult, annotations: aa.AnnotationSet | None) -> None:
    for i, summary in enumerate(s for s in result.summaries if s.first_cycle is not None):
        lo, hi = summary.first_cycle - 0.5, summary.last_cycle + 0.5
        if i % 2 == 0:
            ax.axvspan(lo, hi, color="0.92", zorder=0, lw=0)
        annotation = annotations.sequences.get(summary.key) if annotations else None
        text = f"S{summary.number}"
        if annotation and annotation.value is not None and annotation.variable not in ("", "Sequence"):
            text += f"\n{annotation.value:g}{(' ' + annotation.unit) if annotation.unit else ''}"
        ax.text((lo + hi) / 2, 1.0, text, transform=ax.get_xaxis_transform(), ha="center", va="bottom", fontsize=7, color="0.35")


def _cycles_in_series(result, annotations, series) -> set[int] | None:
    if not series or annotations is None:
        return None
    keys = {k for k, a in annotations.sequences.items() if a.series == series}
    return {row["Cycle"] for row in result.cycle_rows if f"seq{row['Sequence']}" in keys}


def _scatter_column(ax, result, column, label, color, cycles_filter, marker="o"):
    xs, ys, hollow_x, hollow_y = [], [], [], []
    last_sequence = None
    for row in result.cycle_rows:
        value = row.get(column)
        if not isinstance(value, float) or (cycles_filter is not None and row["Cycle"] not in cycles_filter):
            continue
        if (row["Cycle"], column) in result.excluded:
            hollow_x.append(row["Cycle"])
            hollow_y.append(value)
        else:
            if last_sequence is not None and row["Sequence"] != last_sequence:
                xs.append(math.nan)
                ys.append(math.nan)
            xs.append(row["Cycle"])
            ys.append(value)
            last_sequence = row["Sequence"]
    if xs:
        ax.plot(xs, ys, marker=marker, ls="-", lw=0.8, ms=4, color=color, label=label)
    if hollow_x:
        ax.plot(hollow_x, hollow_y, marker=marker, ls="none", ms=5, mfc="none", color=color,
                label=f"{label} (excluded)" if not xs else None)
    return bool(xs or hollow_x)


def _cycle_figure(result, annotations, key, series, metric, fig) -> Figure:
    spec = FIGURE_BY_KEY[key]
    cycles_filter = _cycles_in_series(result, annotations, series)
    ax = fig.add_subplot(111)
    _shade_sequences(ax, result, annotations)
    plotted = False
    if key == "thickness":
        colors = _color_map(dict.fromkeys(_label_base(label) for label in result.slot_labels))
        for base, color in colors.items():
            points = [r for r in result.readings if r.thickness is not None and _label_base(r.label) == base
                      and (cycles_filter is None or r.cycle in cycles_filter)]
            m = {r.sequence: len(result.layouts[r.sequence].slot_labels) for r in points}
            fx = [r.cycle + r.slot / m[r.sequence] for r in points if r.in_fit]
            fy = [r.thickness for r in points if r.in_fit]
            hx = [r.cycle + r.slot / m[r.sequence] for r in points if not r.in_fit]
            hy = [r.thickness for r in points if not r.in_fit]
            if fx:
                ax.plot(fx, fy, "o", ms=4, color=color, label=f"after {base}")
            if hx:
                ax.plot(hx, hy, "o", ms=5, mfc="none", color=color, label=None if fx else f"after {base} (excluded)")
            plotted = plotted or bool(fx or hx)
        for summary in result.summaries:
            growth = summary.growth
            if growth is None or not growth.ok or (cycles_filter is not None and summary.first_cycle not in cycles_filter):
                continue
            m = len(summary.layout.slot_labels)
            for slot, label in enumerate(summary.layout.slot_labels):
                if slot not in growth.offsets:
                    continue
                cycles = np.array([summary.first_cycle, summary.last_cycle], dtype=float)
                ax.plot(cycles + slot / m, [growth.predict(c, slot) for c in cycles], "-", lw=1,
                        color=colors[_label_base(label)], alpha=0.8)
        ax.set_ylabel("Thickness (nm)")
    elif key == "half_cycle":
        colors = _color_map(result.slot_labels)
        for label in result.slot_labels:
            plotted |= _scatter_column(ax, result, f"HalfCycle_{label}", label, colors[label], cycles_filter)
        ax.axhline(0, color="0.5", lw=0.6)
        ax.set_ylabel("Half-cycle growth (nm)")
    elif key == "layer":
        plotted = _scatter_column(ax, result, "Layer", "Layer", "C0", cycles_filter)
        for summary in result.summaries:
            growth = summary.growth
            if growth is None or not growth.ok or (cycles_filter is not None and summary.first_cycle not in cycles_filter):
                continue
            lo, hi = summary.first_cycle - 0.4, summary.last_cycle + 0.4
            se = growth.gpc_se or 0.0
            ax.fill_between([lo, hi], growth.gpc - se, growth.gpc + se, color="C1", alpha=0.3, lw=0)
            ax.plot([lo, hi], [growth.gpc, growth.gpc], color="C1", lw=1.2,
                    label="Regression GPC ± SE" if summary is next(
                        s for s in result.summaries if s.growth is not None and s.growth.ok) else None)
        ax.set_ylabel("Layer thickness (nm/cycle)")
    elif key == "exposure":
        colors = _color_map(result.precursors)
        for precursor in result.precursors:
            plotted |= _scatter_column(ax, result, f"{precursor}_Exposure", precursor, colors[precursor], cycles_filter)
        ax.set_ylabel("Exposure (mTorr·s)")
    elif key == "leak_rate":
        excess = metric == LEAK_OPTIONS[1]
        colors = _color_map(result.precursors + ["Baseline"])
        suffix = "ExcessLeakRate" if excess else "LeakRate"
        for precursor in result.precursors:
            plotted |= _scatter_column(ax, result, f"{precursor}_{suffix}", precursor, colors[precursor], cycles_filter)
        if not excess:
            plotted |= _scatter_column(ax, result, "Baseline_LeakRate", "Baseline", colors["Baseline"], cycles_filter, "s")
        else:
            ax.axhline(0, color="0.5", lw=0.6)
        ax.set_ylabel(("Excess leak rate" if excess else "Leak rate") + " (mTorr/min)")
    elif key == "temperature":
        colors = _color_map(result.zone_labels)
        for zone_key, name in result.zone_labels.items():
            plotted |= _scatter_column(ax, result, f"{zone_key}_TempMean", name, colors[zone_key], cycles_filter)
        ax.set_ylabel("Temperature (°C)")
    if not plotted:
        fig.clear()
        return _empty(fig, spec.title, "No data for this figure. Check the iSE file, temperature source and recipe.")
    ax.set_xlabel("Cycle")
    ax.set_title(spec.title, pad=18)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, loc="best")
    fig.advanced_empty = False
    return fig


def _x_label(result, annotations, series) -> str:
    variables = {
        (a.variable, a.unit)
        for k, a in annotations.sequences.items()
        if a.include and (not series or a.series == series) and k in result.layouts
    }
    if len(variables) == 1:
        variable, unit = variables.pop()
        if variable:
            return f"{variable} ({unit})" if unit else variable
    return "Independent variable"


def _sequence_targets(result, key, metric) -> list[tuple[str, str]]:
    columns = set(result.summary_columns())
    if key == "seq_gpc":
        targets = [("GPC", "GPC")]
    elif key == "seq_half":
        targets = [(f"HalfGPC_{label}", label) for label in result.slot_labels]
    elif key == "seq_exposure":
        targets = [(f"{p}_Exposure_mean", p) for p in result.precursors]
    elif key == "seq_leak":
        suffix = "ExcessLeakRate" if metric == LEAK_OPTIONS[1] else "LeakRate"
        targets = [(f"{p}_{suffix}_mean", p) for p in result.precursors]
        if suffix == "LeakRate":
            targets.append(("Baseline_LeakRate_mean", "Baseline"))
    elif key == "seq_gpe":
        targets = [(f"{p}_GrowthPerExposure_mean", p) for p in result.precursors]
    elif key == "seq_metric":
        targets = [(metric, metric)] if metric else []
    else:
        targets = [("GPC", "GPC")]
    return [(column, label) for column, label in targets if column in columns]


def _y_label(key, metric) -> str:
    return {
        "seq_gpc": "GPC (nm/cycle)",
        "seq_half": "Half-cycle growth (nm)",
        "seq_exposure": "Exposure (mTorr·s)",
        "seq_leak": ("Excess leak rate" if metric == LEAK_OPTIONS[1] else "Leak rate") + " (mTorr/min)",
        "seq_gpe": "Growth per exposure (nm / mTorr·s)",
        "gpc_vs_leak": "GPC (nm/cycle)",
    }.get(key, metric or "")


def _sequence_figure(result, annotations, key, series, metric, fig) -> Figure:
    spec = FIGURE_BY_KEY[key]
    annotations = annotations or aa.suggest_annotations(result)
    x_target = metric if key == "gpc_vs_leak" else None
    targets = _sequence_targets(result, key, metric)
    ax = fig.add_subplot(111)
    colors = _color_map([label for _c, label in targets])
    series_names = annotations.series_names() or [""]
    plotted = False
    for column, label in targets:
        points = aa.series_points(result, annotations, column, series or None, x_target)
        groups: dict[str, list[dict]] = {}
        for point in points:
            groups.setdefault(point["series"], []).append(point)
        for g_index, (name, group) in enumerate(groups.items()):
            marker = MARKERS[(series_names.index(name) if name in series_names else g_index) % len(MARKERS)]
            show_series = len(groups) > 1 or (len(targets) == 1)
            legend = label if len(targets) > 1 else ""
            if show_series:
                legend = f"{legend} · {name}" if legend else name
            ax.errorbar(
                [p["x"] for p in group], [p["y"] for p in group],
                yerr=[p["yerr"] or 0.0 for p in group],
                xerr=[p["xerr"] or 0.0 for p in group] if x_target else None,
                fmt=marker, color=colors[label], ms=6, capsize=3, lw=1, label=legend or None,
            )
            for point in group:
                ax.annotate(f"S{point['sequence']}", (point["x"], point["y"]), textcoords="offset points",
                            xytext=(4, 4), fontsize=7, color="0.4")
            plotted = True
            model = annotations.model_for(name) if x_target is None else aa.FIT_NONE
            if model != aa.FIT_NONE:
                fit = aa.fit_series([p["x"] for p in group], [p["y"] for p in group], model)
                if fit.ok:
                    lo, hi = min(0.0, fit.x_min) if model == aa.FIT_SATURATION else fit.x_min, fit.x_max
                    grid = np.linspace(lo, hi + 0.05 * (hi - lo), 200)
                    ax.plot(grid, fit.predict(grid), "--", color=colors[label], lw=1, label=fit.describe())
    if not plotted:
        fig.clear()
        message = "No included sequences have data for this figure."
        if key == "gpc_vs_leak" and not metric:
            message = "No leak-rate data available."
        return _empty(fig, spec.title, message)
    ax.set_xlabel(_axis_name(x_target) if x_target else _x_label(result, annotations, series))
    ax.set_ylabel(_y_label(key, metric))
    ax.set_title(spec.title + (f" — {series}" if series else ""))
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, loc="best")
    fig.advanced_empty = False
    return fig


def _axis_name(column: str) -> str:
    name = column[:-5] if column.endswith("_mean") else column
    return name.replace("_", " ") + (" (mTorr/min)" if "LeakRate" in name else "")


def build_figure(
    result: aa.AdvancedAnalysisResult,
    annotations: aa.AnnotationSet | None,
    key: str,
    series: str = ALL_SERIES,
    metric: str | None = None,
    fig: Figure | None = None,
) -> Figure:
    """Draw figure *key* (see ``FIGURES``) into *fig* (new if omitted)."""
    fig = _new_figure(fig)
    spec = FIGURE_BY_KEY[key]
    options = metric_options(result, key)
    if spec.has_metric and metric not in options:
        metric = options[0] if options else None
    if spec.per_sequence:
        return _sequence_figure(result, annotations, key, series, metric, fig)
    return _cycle_figure(result, annotations, key, series, metric, fig)
