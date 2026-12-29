"""
advanced_export.py
------------------
Write Advanced Analysis tables (CSV + XLSX), figures (PNG) and the
annotation sidecar JSON into the run's output directory.
"""

from __future__ import annotations

import csv
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from matplotlib.figure import Figure

import advanced_analysis as aa
import advanced_plots as ap

FIGURE_DIR = "advanced_figures"


def _csv(path: Path, columns: list[str], rows: list[dict]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: _cell(row.get(c)) for c in columns})
    return path


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return value


def quality_rows(issues: list[aa.QualityIssue]) -> tuple[list[str], list[dict]]:
    columns = ["Severity", "Sequence", "Cycle", "Message"]
    rows = [
        {"Severity": i.severity, "Sequence": i.sequence, "Cycle": i.cycle, "Message": i.message}
        for i in issues
    ]
    return columns, rows


def _xlsx(path: Path, sheets: list[tuple[str, list[str], list[dict]]]) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, columns, rows in sheets:
        sheet = workbook.create_sheet(title)
        sheet.append(columns)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in rows:
            sheet.append([_xlsx_value(row.get(c)) for c in columns])
        sheet.freeze_panes = "B2"
        for index, column in enumerate(columns, start=1):
            letter = sheet.cell(row=1, column=index).column_letter
            sheet.column_dimensions[letter].width = min(48, max(10, len(str(column)) + 2))
    workbook.save(path)
    return path


def _xlsx_value(value):
    if value is None:
        return None
    if isinstance(value, float) and value != value:
        return None
    return value


def export_figures(
    result: aa.AdvancedAnalysisResult,
    annotations: aa.AnnotationSet,
    folder: Path,
    progress_cb: Callable[[float], None] | None = None,
) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.glob("*.png"):
        stale.unlink()
    paths = []
    jobs: list[tuple[ap.FigureSpec, str | None]] = []
    for spec in ap.FIGURES:
        options = ap.metric_options(result, spec.key)
        if spec.key == "seq_metric":
            options = []
        jobs.extend((spec, option) for option in (options or [None]))
    for number, (spec, metric) in enumerate(jobs, start=1):
        fig = ap.build_figure(result, annotations, spec.key, metric=metric, fig=Figure(figsize=(9.0, 5.2), layout="constrained"))
        if not getattr(fig, "advanced_empty", False):
            suffix = f"_{_slug(metric)}" if metric else ""
            path = folder / f"{number:02d}_{spec.key}{suffix}.png"
            fig.savefig(path, dpi=150)
            paths.append(path)
        if progress_cb:
            progress_cb(number / len(jobs))
    return paths


def _slug(text: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in text).strip("_").lower()


def export_advanced(
    result: aa.AdvancedAnalysisResult,
    annotations: aa.AnnotationSet,
    out_dir: str | Path,
    progress_cb: Callable[[float], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, object]:
    """Write every Advanced Analysis output; returns the written paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = result.stem or "run"
    log = log_cb or (lambda _msg: None)
    fits = aa.fit_all_series(result, annotations)
    issues = result.quality + aa.fit_quality_issues(fits)

    seq_columns, seq_rows = aa.sequence_table(result, annotations)
    fit_columns, fit_table = aa.fit_rows(fits)
    q_columns, q_rows = quality_rows(issues)
    settings = asdict(result.settings)
    settings_rows = [{"Setting": k, "Value": v} for k, v in settings.items()]
    settings_rows += [
        {"Setting": "iSE file", "Value": result.ise_file_path},
        {"Setting": "iSE readings", "Value": result.ise_reading_count},
        {"Setting": "Recipe signature", "Value": result.recipe_signature},
    ]

    paths: dict[str, object] = {
        "cycle_csv": _csv(out / f"{stem}_cycle_metrics.csv", result.cycle_columns, result.cycle_rows),
        "sequence_csv": _csv(out / f"{stem}_sequence_summary.csv", seq_columns, seq_rows),
        "fits_csv": _csv(out / f"{stem}_series_fits.csv", fit_columns, fit_table),
        "quality_csv": _csv(out / f"{stem}_quality_checks.csv", q_columns, q_rows),
    }
    log(f"Wrote Advanced Analysis CSV tables to {out}")
    if progress_cb:
        progress_cb(0.1)
    paths["xlsx"] = _xlsx(
        out / f"{stem}_advanced_analysis.xlsx",
        [
            ("Cycles", result.cycle_columns, result.cycle_rows),
            ("Sequences", seq_columns, seq_rows),
            ("Fits", fit_columns, fit_table),
            ("Quality", q_columns, q_rows),
            ("Settings", ["Setting", "Value"], settings_rows),
        ],
    )
    log(f"Wrote {Path(paths['xlsx']).name}")
    if progress_cb:
        progress_cb(0.2)
    paths["sidecar"] = aa.save_sidecar(aa.sidecar_path(out, stem), annotations, result.settings)
    paths["figures"] = export_figures(
        result,
        annotations,
        out / FIGURE_DIR,
        (lambda f: progress_cb(0.2 + 0.8 * f)) if progress_cb else None,
    )
    log(f"Wrote {len(paths['figures'])} Advanced Analysis figure(s) to {out / FIGURE_DIR}")
    return paths
