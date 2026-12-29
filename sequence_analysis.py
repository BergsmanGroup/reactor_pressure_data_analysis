"""Sequence-level statistics from saved cycle summaries and the recipe."""

from __future__ import annotations

import json
import math
import statistics
from pathlib import Path

from recipe_timing_core import SLOT_LABELS
from sequence_utils import apply_valve_names, make_cycle_seq_map


def read_cycle_summaries(path: str | Path) -> list[dict]:
    """Read the cycle-summary block at the end of a condensed log."""
    summaries = []
    with Path(path).open("rb") as handle:
        handle.seek(0, 2)
        position = handle.tell()
        carry = b""
        found = False
        while position:
            size = min(position, 65536)
            position -= size
            handle.seek(position)
            lines = (handle.read(size) + carry).split(b"\n")
            carry = lines.pop(0)
            if position == 0:
                lines.insert(0, carry)
            for line in reversed(lines):
                if not line.strip():
                    continue
                obj = json.loads(line)
                kind = obj.get("type")
                if kind == "cycle_summary":
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid cycle summary in condensed data.")
                    summaries.append(payload)
                    found = True
                elif found:
                    return list(reversed(summaries))
                elif kind != "footer":
                    raise ValueError("No cycle summaries found. Process the package first.")
    if not summaries:
        raise ValueError("No cycle summaries found. Process the package first.")
    return list(reversed(summaries))


def _number(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def sequence_table(sequences: dict, valve_names: dict, ise_valve: str,
                   summaries: list[dict], skip_cycles: int = 1,
                   exposure_rows: list[dict] | None = None) -> list[dict]:
    """Average measurements within each sequence; never bridge sequence boundaries."""
    if skip_cycles < 0:
        raise ValueError("Cycles to skip cannot be negative.")
    named = apply_valve_names(sequences, valve_names)
    mapping = make_cycle_seq_map(named)
    by_cycle = {int(row["Cycle"]): row for row in summaries}
    first_cycle = min(by_cycle, default=1)
    exposure_by_cycle = {}
    for exposure in exposure_rows or []:
        try:
            cycle = int(exposure["cycle number"]) + first_cycle
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Invalid cycle number in exposure CSV.") from exc
        exposure_by_cycle[cycle] = exposure
    grouped = {key: [] for key in named}
    for cycle, key in mapping.items():
        grouped[key].append(cycle)

    output = []
    for key, sequence in named.items():
        valve_rows = sequence.get("valve_rows", [])
        planned = grouped[key]
        recorded = [cycle for cycle in planned if cycle in by_cycle]
        row = {
            "Sequence": key, "Cycles": sequence.get("cycles", 0),
            "First cycle": planned[0] if planned else None,
            "Last cycle": planned[-1] if planned else None,
            "Recorded cycles": len(recorded),
            "Analyzed cycles": sum(cycle in by_cycle for cycle in planned[skip_cycles:]),
        }
        if recorded:
            row["Sequence note"] = by_cycle[recorded[0]].get("SequenceNote", "")
        counts = {}
        for valve, timing in valve_rows:
            name = str(valve)
            counts[name] = counts.get(name, 0) + 1
            prefix = name if counts[name] == 1 else f"{name} #{counts[name]}"
            for label, duration in zip(SLOT_LABELS, timing):
                row[f"{prefix} {label} (s)"] = duration

        cycles = grouped[key][skip_cycles:]
        stats: dict[str, list[float]] = {}
        previous = None
        previous_cycle = None
        precursor_since_gate: set[str] = set()
        previous_last_gate = None
        for cycle in cycles:
            summary = by_cycle.get(cycle)
            if summary is None:
                previous = previous_cycle = previous_last_gate = None
                precursor_since_gate.clear()
                continue
            if previous_cycle is not None and cycle != previous_cycle + 1:
                previous = previous_last_gate = None
                precursor_since_gate.clear()
            for name, raw in exposure_by_cycle.get(cycle, {}).items():
                if raw in ("", None):
                    continue
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value):
                    field = f"CSV {name}" if name in ("cycle number", "sequence") else name
                    stats.setdefault(field, []).append(value)
            for name, fields in summary.get("Precursors", {}).items():
                for field in ("Exposure", "MeanPressure"):
                    value = _number(fields.get(field))
                    if value is not None:
                        stats.setdefault(f"{name} {field}", []).append(value)
                value = _number(fields.get("LeakRate", {}).get("LeakRateMTorrPerMin"))
                if value is not None:
                    stats.setdefault(f"{name} Leak rate", []).append(value)
            for zone, fields in summary.get("Temperature", {}).items():
                for field in ("MeanC", "StdDevC", "SetPointC"):
                    value = _number(fields.get(field))
                    if value is not None:
                        stats.setdefault(f"Zone {zone} temperature {field}", []).append(value)
            start = _number(summary.get("StartTime"))
            end = _number(summary.get("EndTime"))
            if start is not None and end is not None:
                stats.setdefault("Cycle duration (s)", []).append(end - start)
            measurements = summary.get("Thickness", {}).get("ThicknessNm", [])
            gate_index = 0
            last_gate = None
            all_gates_present = True
            for valve, timing in valve_rows:
                name = str(valve)
                if name == ise_valve:
                    value = _number(measurements[gate_index]) if gate_index < len(measurements) else None
                    gate_index += 1
                    if value is None:
                        all_gates_present = False
                    if value is not None and previous is not None and len(precursor_since_gate) == 1:
                        precursor = next(iter(precursor_since_gate))
                        stats.setdefault(f"{precursor} thickness (nm)", []).append(value - previous)
                    previous = value
                    last_gate = value
                    precursor_since_gate.clear()
                elif any(float(value) != 0 for value in timing[1:4]):
                    precursor_since_gate.add(name)
            if previous_last_gate is not None and last_gate is not None and all_gates_present:
                stats.setdefault("Cycle thickness (nm)", []).append(last_gate - previous_last_gate)
            previous_last_gate = last_gate if all_gates_present else None
            previous_cycle = cycle
        for name, values in stats.items():
            row[name] = statistics.fmean(values)
            row[f"{name} stdev"] = statistics.stdev(values) if len(values) > 1 else None
            row[f"{name} count"] = len(values)
        output.append(row)
    return output
