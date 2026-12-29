"""Synthetic two-precursor saturation-curve run with a matching timed iSE file.

Recipe (one conditioning sequence, then four TDIC/BAPMA sequences)::

    seq1  2 x  LeakRate(12) hold
    seq2-5 4 x TDIC(5) dose D -> TDIC hold (leak rate) -> GV(7) N2
               BAPMA(8) dose  -> BAPMA hold (leak rate) -> GV(7) N2

with TDIC dose ``D`` = 1, 2, 4, 2 s (seq5 repeats seq3). Pressures are
piecewise constant during doses and rise linearly during leak-rate holds, so
exposures and leak rates are known exactly. iSE thickness readings are taken at
the end of each GV N2 dose with a known growth per sequence and an extra jump in
the first half-cycle of every sequence (the transient that must be excluded).
"""

from __future__ import annotations

import json
from pathlib import Path

VALVE_NAMES = {5: "TDIC", 7: "GV", 8: "BAPMA", 12: "LeakRate"}
TDIC_DOSES = (1, 2, 4, 2)
CYCLES_PER_SEQUENCE = 4
CONDITIONING_CYCLES = 2
# Leak rates in mTorr/min during each valve's leak-rate hold.
LEAK_RATES = {5: 6.0, 8: 12.0, 12: 3.0}
DOSE_PRESSURE = {5: 20.0, 8: 30.0}
N2_PRESSURE = 100.0
BASE_PRESSURE = 1.0
SAMPLE_DT = 0.25
# Half-cycle growth (nm) by TDIC dose, and the extra first-half-cycle jump.
TDIC_GROWTH = {1: 0.30, 2: 0.45, 4: 0.60}
BAPMA_GROWTH = 0.20
TRANSIENT_JUMP = 0.50
START_THICKNESS = 1.0


def valve_sequence() -> list[list[float]]:
    rows: list[list[float]] = [[CONDITIONING_CYCLES, 12, 1, 0, 0, 0, 4, 0, 1]]
    for dose in TDIC_DOSES:
        rows.extend(
            [
                [CYCLES_PER_SEQUENCE, 5, 1, 0, 0, dose, 0, 0, 3],
                [0, 5, 0, 0, 0, 0, 4, 0, 1],
                [0, 7, 0, 2, 0, 0, 0, 0, 1],
                [0, 8, 1, 0, 0, 2, 0, 0, 3],
                [0, 8, 0, 0, 0, 0, 4, 0, 1],
                [0, 7, 0, 2, 0, 0, 0, 0, 1],
            ]
        )
    return rows


def _sequences() -> list[tuple[int, list[list[float]]]]:
    out: list[tuple[int, list[list[float]]]] = []
    current: list[list[float]] | None = None
    for row in valve_sequence():
        if row[0]:
            current = []
            out.append((int(row[0]), current))
        assert current is not None
        current.append(row)
    return out


def _cycle_slots(rows: list[list[float]]) -> list[tuple[int, int, float]]:
    """``(valve, slot_index, duration)`` for every nonzero timing slot."""
    slots = []
    for row in rows:
        for index, duration in enumerate(row[2:9]):
            if duration:
                slots.append((int(row[1]), index, float(duration)))
    return slots


def _pressure(valve: int, slot: int, elapsed: float) -> float:
    if slot == 1:  # N2Dose
        return N2_PRESSURE
    if slot == 3:  # Dose
        return DOSE_PRESSURE.get(valve, BASE_PRESSURE)
    if slot == 4:  # Hold (every hold in this recipe is a leak-rate hold)
        return BASE_PRESSURE + LEAK_RATES.get(valve, 0.0) / 60.0 * elapsed
    return BASE_PRESSURE


def expected_ise() -> list[tuple[float, float]]:
    """``(time_min, thickness)`` for every GV occurrence, in run order."""
    readings: list[tuple[float, float]] = []
    thickness = START_THICKNESS
    clock = 0.0
    seq_index = -1
    for cycles, rows in _sequences():
        has_gv = any(int(row[1]) == 7 for row in rows)
        if has_gv:
            seq_index += 1
            dose = TDIC_DOSES[seq_index]
        slots = _cycle_slots(rows)
        duration = sum(slot[2] for slot in slots)
        for cycle_in_seq in range(cycles):
            offset = 0.0
            last_precursor = None
            for valve, slot, length in slots:
                offset += length
                if slot == 3:
                    last_precursor = valve
                if valve == 7 and slot == 1:
                    growth = TDIC_GROWTH[dose] if last_precursor == 5 else BAPMA_GROWTH
                    if cycle_in_seq == 0 and last_precursor == 5:
                        growth += TRANSIENT_JUMP
                    thickness += growth
                    readings.append(((clock + offset) / 60.0, round(thickness, 6)))
            clock += duration
    return readings


def write_advanced_run(folder: Path, stem: str = "261201_10h00m__InSituReactor_SatCurve_Reactor1_Data") -> tuple[Path, Path]:
    """Write the raw NDJSON run and a tab-delimited iSE export into *folder*."""
    folder.mkdir(parents=True, exist_ok=True)
    details = {
        "ValvePrecursor": [None, 7, 5, 8, 12],
        "Name": ["Chamber", "GV", "TDIC", "BAPMA", "LeakRate"],
        "TempC": [100, 50, 35, 21, None],
        "WaitTime": 0,
    }
    header = {
        "GUID": "advanced-synthetic",
        "username": "Synthetic",
        "experimentalDetails": json.dumps(details),
        "valveSequence": valve_sequence(),
        "startTime": "2026-12-01T10:00:00",
    }
    records = [{"type": "header", "payload": header}, {"type": "step", "payload": {"CurrentStep": "run"}}]
    clock = 0.0
    cycle = 0
    for cycles, rows in _sequences():
        slots = _cycle_slots(rows)
        for _ in range(cycles):
            cycle += 1
            start = 0.0
            for valve, slot, length in slots:
                steps = int(round(length / SAMPLE_DT))
                for step in range(steps):
                    elapsed = step * SAMPLE_DT
                    records.append(
                        {
                            "type": "pressure",
                            "payload": {
                                "TimeElapsed": round((clock + start + elapsed) * 1000),
                                "CurrentCycle": cycle,
                                "Pressure": round(_pressure(valve, slot, elapsed), 6),
                                "GUID": "advanced-synthetic",
                            },
                        }
                    )
                start += length
            clock += start
    records.append({"type": "footer", "payload": {}})
    raw = folder / f"{stem}.json"
    raw.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    ise = folder / f"{stem}_iSE.csv"
    lines = ["Parameters vs. Time", '"Time (min.)\tThickness # 2"']
    lines.extend(f'"{time:.6f}\t{value:.6f}\t"' for time, value in expected_ise())
    lines.append('"\t\t"')
    ise.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return raw, ise
