"""
saved_metrics.py
----------------
Rebuild the Advanced Analysis input (the dictionary normally returned by
``ReactorPipeline.compute_cycle_metrics``) from a previous session's outputs,
without re-condensing or re-reading the pressure data.

Sources, in order of preference:

* Cycle list, start times, exposure/leak-rate and temperature: the
  ``cycle_summary`` rows that Generate Outputs / Run All appends to a
  ``*_condensed.json`` file.
* Exposure/leak-rate and temperature fallback: ``<stem>_exposure.csv`` in the
  output (cycle plots) folder.
* Temperature fallback: ``TemperatureZones`` baked into the condensed data rows.
* iSE readings: the selected iSE file, else ``<stem>_thickness.csv`` in the
  output folder (both honour the current *iSE first cycle*), else the
  cycle-aligned thickness stored in the ``cycle_summary`` rows.

The recipe is always rebuilt from the file's header plus the current valve
names and shift, exactly as ``ReactorPipeline.label_phases`` does.
"""

from __future__ import annotations

import copy
import csv
import json
import math
import re
from pathlib import Path
from typing import Callable

from data_parser import collect_temperature_by_cycle
from ise_utils import parse_ise_readings
from sequence_utils import apply_valve_names, compute_phase_bins, make_cycle_seq_map

_EXPOSURE_SUFFIXES = {
    "NominalDuration": "_nominal_duration",
    "NominalDose": "_nominal_dose",
    "NominalHold": "_nominal_hold",
    "MeanPressure": "_mean_pressure",
    "LeakRateMTorrPerMin": "_leak_rate",
    "Exposure": "_exposure",
}
_TEMPERATURE_SUFFIXES = ("_temperature_mean_c", "_temperature_stdev_c", "_temperature_setpoint_c")


def saved_stem(source: str | Path) -> str:
    stem = Path(source).stem
    return stem[: -len("_condensed")] if stem.endswith("_condensed") else stem


def read_cycle_summaries(
    path: str | Path,
    progress_cb: Callable[[float], None] | None = None,
) -> list[dict]:
    """Return the ``cycle_summary`` payloads of a condensed file (cheap line scan)."""
    path = Path(path)
    total = max(path.stat().st_size, 1)
    summaries: list[dict] = []
    done = 0
    next_report = 0
    with path.open("rb") as fh:
        for raw in fh:
            done += len(raw)
            if progress_cb is not None and done >= next_report:
                progress_cb(done / total)
                next_report = done + total // 50
            if b'"cycle_summary"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(obj, dict) and obj.get("type") == "cycle_summary" and isinstance(obj.get("payload"), dict):
                summaries.append(obj["payload"])
    return summaries


def _number(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _exposure_from_summaries(summaries: list[dict], cycle_zero: int) -> list[dict]:
    rows = []
    for summary in summaries:
        row: dict = {"cycle number": int(summary["Cycle"]) - cycle_zero, "sequence": summary.get("Sequence")}
        for name, fields in (summary.get("Precursors") or {}).items():
            if not isinstance(fields, dict):
                continue
            for field, suffix in _EXPOSURE_SUFFIXES.items():
                if field in fields:
                    row[f"{name}{suffix}"] = _number(fields[field])
            leak = fields.get("LeakRate")
            if isinstance(leak, dict):
                for field, suffix in _EXPOSURE_SUFFIXES.items():
                    if field in leak:
                        row[f"{name}_LR{suffix}"] = _number(leak[field])
        rows.append(row)
    return rows


def read_exposure_csv(path: str | Path) -> list[dict]:
    rows = []
    with Path(path).open(encoding="utf-8", newline="") as fh:
        for raw in csv.DictReader(fh):
            try:
                cycle_number = int(float(raw.get("cycle number", "")))
            except ValueError:
                continue
            row: dict = {"cycle number": cycle_number, "sequence": raw.get("sequence") or None}
            for key, value in raw.items():
                if key not in ("cycle number", "sequence") and key is not None:
                    row[key] = _number(value)
            rows.append(row)
    return rows


def _temperature_from_summaries(summaries: list[dict]) -> tuple[dict, dict]:
    by_cycle: dict = {}
    names: dict = {}
    for summary in summaries:
        zones = summary.get("Temperature")
        if not isinstance(zones, dict):
            continue
        for zone, values in zones.items():
            if not isinstance(values, dict):
                continue
            mean = _number(values.get("MeanC"))
            if mean is None:
                continue
            by_cycle.setdefault(int(summary["Cycle"]), {})[str(zone)] = {
                "temps": [],
                "mean": mean,
                "sd": _number(values.get("StdDevC")) or 0.0,
                "setpoint": _number(values.get("SetPointC")),
            }
            if values.get("Name"):
                names[str(zone)] = str(values["Name"])
    return by_cycle, names


def _temperature_from_exposure(rows: list[dict], cycle_zero: int) -> dict:
    by_cycle: dict = {}
    for row in rows:
        for key, value in row.items():
            if not (isinstance(key, str) and key.startswith("zone_") and key.endswith("_temperature_mean_c")):
                continue
            if value is None:
                continue
            zone = key[len("zone_"): -len("_temperature_mean_c")]
            by_cycle.setdefault(row["cycle number"] + cycle_zero, {})[zone] = {
                "temps": [],
                "mean": value,
                "sd": row.get(f"zone_{zone}_temperature_stdev_c") or 0.0,
                "setpoint": row.get(f"zone_{zone}_temperature_setpoint_c"),
            }
    return by_cycle


def _ise_from_summaries(summaries: list[dict]) -> tuple[list[tuple[None, float]], float | None]:
    readings: list[tuple[None, float]] = []
    first: float | None = None
    for summary in summaries:
        thickness = summary.get("Thickness")
        if not isinstance(thickness, dict):
            continue
        for position, value in zip(thickness.get("Cycle") or [], thickness.get("ThicknessNm") or []):
            number = _number(value)
            if number is None:
                continue
            if first is None:
                first = float(position)
            readings.append((None, number))
    return readings, first


def load_saved_cycle_metrics(
    source: str | Path,
    out_dir: str | Path,
    seq_dict: dict,
    options,
    progress_cb: Callable[[float], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> dict:
    """Return a ``compute_cycle_metrics``-compatible dictionary from saved outputs.

    *options* is a ``ProcessingOptions`` (valve names, shift, iSE settings and
    temperature zones are taken from it). *progress_cb* receives percent.
    """
    log = log_cb or (lambda _message: None)
    progress = progress_cb or (lambda _value: None)
    source = Path(source)
    out_dir = Path(out_dir)
    stem = saved_stem(source)
    if not source.is_file():
        raise FileNotFoundError(f"Saved data file not found: {source}")

    named_seq = apply_valve_names(seq_dict, options.valve_names)
    phased_seq = compute_phase_bins(named_seq, shift=options.shift)
    cyc_seq_map = make_cycle_seq_map(phased_seq)

    log(f"Reading saved cycle summaries from {source.name}...")
    summaries = read_cycle_summaries(source, lambda fraction: progress(70 * fraction))
    summaries = [s for s in summaries if isinstance(s.get("Cycle"), (int, float))]
    summaries.sort(key=lambda s: int(s["Cycle"]))
    exposure_csv = out_dir / f"{stem}_exposure.csv"
    csv_rows = read_exposure_csv(exposure_csv) if exposure_csv.is_file() else []

    if summaries:
        cycles = [int(s["Cycle"]) for s in summaries]
        cycle_zero = cycles[0]
        cycle_start_map = {int(s["Cycle"]): float(s["StartTime"]) for s in summaries if _number(s.get("StartTime")) is not None}
        exposure_rows = _exposure_from_summaries(summaries, cycle_zero)
        log(f"  {len(cycles)} cycle summaries found.")
        if not any(len(row) > 2 for row in exposure_rows) and csv_rows:
            exposure_rows = csv_rows
            log(f"  Exposure and leak rates from {exposure_csv.name}.")
    elif csv_rows:
        raise ValueError(
            f"{source.name} has no saved cycle summaries, so cycle numbers cannot be recovered from "
            f"{exposure_csv.name} alone. Select the condensed file written by Run All / Generate Outputs, "
            "or run Condense and Compute Metrics."
        )
    else:
        raise ValueError(
            f"No saved cycle summaries in {source.name} and no {exposure_csv.name} in {out_dir}. "
            "Run Condense and Compute Metrics instead."
        )

    unknown = sorted(set(cycles) - set(cyc_seq_map))
    if unknown:
        log(f"  WARNING: {len(unknown)} saved cycle(s) are not in the header recipe (e.g. cycle {unknown[0]}).")
    mismatched = [
        s["Cycle"] for s in summaries
        if s.get("Sequence") and cyc_seq_map.get(int(s["Cycle"])) not in (None, s.get("Sequence"))
    ]
    if mismatched:
        log(f"  WARNING: saved sequence labels differ from the header recipe for {len(mismatched)} cycle(s).")

    saved_names = {
        key[: -len(suffix)]
        for row in exposure_rows for key in row
        for suffix in ("_exposure",) if isinstance(key, str) and key.endswith(suffix)
    }
    current_names = {
        str(valve) for seq in phased_seq.values() for valve, _timing in seq.get("valve_rows", [])
    }
    if saved_names and not saved_names & current_names:
        log(
            "  WARNING: saved exposure columns use valve names "
            f"{', '.join(sorted(saved_names))}, which do not match the current valve names; "
            "set the valve names on Analyze to match the earlier processing."
        )

    temperature_by_cycle, zone_names = _temperature_from_summaries(summaries)
    if not temperature_by_cycle and csv_rows:
        temperature_by_cycle = _temperature_from_exposure(csv_rows, cycle_zero)
    if not temperature_by_cycle:
        try:
            temperature_by_cycle = collect_temperature_by_cycle(source, options.selected_temperature_zones)
        except (OSError, ValueError) as exc:
            log(f"  WARNING: could not read temperature data: {exc}")
    elif options.selected_temperature_zones:
        selected = {str(zone) for zone in options.selected_temperature_zones}
        temperature_by_cycle = {
            cycle: {zone: bucket for zone, bucket in zones.items() if str(zone) in selected}
            for cycle, zones in temperature_by_cycle.items()
        }
    log(f"  Temperature: {len(temperature_by_cycle)} cycle(s) with data.")
    progress(85)

    ise_first_cycle = float(options.ise_first_cycle)
    ise_path = (options.ise_file_path or "").strip()
    thickness_csv = out_dir / f"{stem}_thickness.csv"
    ise_readings: list = []
    ise_source = ""
    if ise_path and Path(ise_path).is_file():
        ise_readings = parse_ise_readings(ise_path)
        ise_source = ise_path
    elif thickness_csv.is_file():
        ise_readings = parse_ise_readings(thickness_csv)
        ise_source = str(thickness_csv)
    else:
        ise_readings, first = _ise_from_summaries(summaries)
        if ise_readings and first is not None:
            ise_first_cycle = first
            ise_source = f"{source.name} (saved cycle summaries)"
    if ise_readings:
        log(f"  Read {len(ise_readings):,} iSE readings from {Path(ise_source).name if Path(ise_source).exists() else ise_source}")
    else:
        log("  No iSE data found; thickness metrics will be empty.")

    target = str(options.ise_valve).strip()
    match = re.fullmatch(r"valve\s*(\d+)", target, flags=re.IGNORECASE)
    if match:
        number = int(match.group(1))
        target = str(options.valve_names.get(number, options.valve_names.get(str(number), target)))

    progress(100)
    return {
        "stem": stem,
        "seq_dict": copy.deepcopy(seq_dict),
        "phased_seq": phased_seq,
        "cyc_seq_map": dict(cyc_seq_map),
        "cycles": cycles,
        "cycle_start_map": cycle_start_map,
        "exposure_rows": exposure_rows,
        "temperature_by_cycle": temperature_by_cycle,
        "zone_names": zone_names,
        "ise_valve": target,
        "ise_first_cycle": ise_first_cycle,
        "ise_readings": ise_readings,
        "ise_file_path": ise_source,
        "valve_names": dict(options.valve_names),
        "loaded_from_saved": True,
    }
