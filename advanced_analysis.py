"""
advanced_analysis.py
--------------------
Per-cycle, per-sequence and cross-sequence growth/exposure/leak-rate metrics
for the Advanced Analysis page. Pure Python + NumPy; no Qt or Matplotlib.

The recipe always comes from the raw-data JSON header (via the pipeline's
``phased_seq``/``cyc_seq_map``). Inputs are the dict returned by
``ReactorPipeline.compute_cycle_metrics``. See
``docs/advanced-analysis-proposal.md`` for the definitions used here.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from ise_utils import map_ise_thickness_to_cycles
from recipe_timing_core import SLOT_LABELS

ROLE_ISE = "iSE anchor"
ROLE_PRECURSOR = "precursor"
ROLE_LEAK = "leak-rate hold"
ROLE_BASELINE = "baseline leak rate"
UNATTRIBUTED = "Unattributed"

FIT_NONE = "None"
FIT_SATURATION = "Saturation"
FIT_EXP_DECAY = "Exponential decay"
FIT_LINEAR = "Linear"
FIT_MODELS = (FIT_NONE, FIT_SATURATION, FIT_EXP_DECAY, FIT_LINEAR)

SIDECAR_SUFFIX = "_advanced_analysis.json"
SIDECAR_VERSION = 1

# Two-sided 95 % Student-t quantiles for 1..30 degrees of freedom.
_T975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)


def t_quantile_975(dof: int) -> float:
    """Two-sided 95 % Student-t critical value (table to 30 dof, expansion above)."""
    if dof < 1:
        return math.nan
    if dof <= len(_T975):
        return _T975[dof - 1]
    z = 1.959964
    return (
        z
        + (z**3 + z) / (4 * dof)
        + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * dof**2)
        + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * dof**3)
    )


# ---------------------------------------------------------------------------
#  Settings, annotations and result containers
# ---------------------------------------------------------------------------

@dataclass
class AnalysisSettings:
    skip_half_cycles: int = 1
    skip_pressure_cycles: int = 0
    outlier_mad: float = 3.5
    temperature_excursion_c: float = 2.0
    interval_tolerance: float = 0.25

    @classmethod
    def from_dict(cls, data: object) -> "AnalysisSettings":
        settings = cls()
        if not isinstance(data, dict):
            return settings
        for name, caster, minimum in (
            ("skip_half_cycles", int, 0),
            ("skip_pressure_cycles", int, 0),
            ("outlier_mad", float, 0.0),
            ("temperature_excursion_c", float, 0.0),
            ("interval_tolerance", float, 0.0),
        ):
            try:
                value = caster(data[name])
            except (KeyError, TypeError, ValueError):
                continue
            if value >= minimum:
                setattr(settings, name, value)
        return settings


@dataclass
class SequenceAnnotation:
    include: bool = True
    series: str = ""
    variable: str = ""
    value: float | None = None
    unit: str = ""


@dataclass
class AnnotationSet:
    sequences: dict[str, SequenceAnnotation] = field(default_factory=dict)
    series_models: dict[str, str] = field(default_factory=dict)
    recipe_signature: str = ""

    def series_names(self) -> list[str]:
        names: list[str] = []
        for annotation in self.sequences.values():
            if annotation.series and annotation.series not in names:
                names.append(annotation.series)
        return names

    def model_for(self, series: str) -> str:
        model = self.series_models.get(series, FIT_NONE)
        return model if model in FIT_MODELS else FIT_NONE


@dataclass(frozen=True)
class ValveRole:
    index: int
    valve: str
    timing: tuple[float, ...]
    role: str
    attributed_to: str | None = None


@dataclass
class SequenceLayout:
    key: str
    number: int
    cycles: int
    rows: list[ValveRole]
    precursors: list[str]
    slot_labels: list[str]
    slot_precursors: list[str | None]
    baseline_valves: list[str]
    leak_valves: list[str]
    data_cycles: list[int] = field(default_factory=list)

    @property
    def has_ise(self) -> bool:
        return bool(self.slot_labels)

    @property
    def structure(self) -> tuple[str, ...]:
        return tuple(row.valve for row in self.rows)

    @property
    def signature(self) -> tuple:
        return tuple((row.valve, row.timing) for row in self.rows)

    def recipe_text(self) -> str:
        parts = []
        for row in self.rows:
            slots = ", ".join(
                f"{SLOT_LABELS[i]} {value:g}" for i, value in enumerate(row.timing) if value
            )
            parts.append(f"{row.valve}: {slots or '-'}")
        return "; ".join(parts)


@dataclass
class Reading:
    cycle: int
    slot: int
    sequence: str
    label: str
    precursor: str | None
    position: int
    expected: bool
    file_index: int | None = None
    thickness: float | None = None
    time_min: float | None = None
    in_fit: bool = False


@dataclass
class GrowthFit:
    status: str
    gpc: float | None = None
    gpc_se: float | None = None
    gpc_ci95: float | None = None
    intercept: float | None = None
    offsets: dict[int, float] = field(default_factory=dict)
    r2: float | None = None
    resid_sd: float | None = None
    n_readings: int = 0
    n_cycles: int = 0
    half_cycles: dict[str, tuple[float | None, float | None]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.gpc is not None

    def predict(self, cycle: float, slot: int) -> float | None:
        if self.gpc is None or self.intercept is None or slot not in self.offsets:
            return None
        return self.intercept + self.gpc * cycle + self.offsets[slot]


@dataclass
class MetricStats:
    n: int
    mean: float | None
    sd: float | None
    sem: float | None
    cv_pct: float | None
    drift: float | None = None
    drift_se: float | None = None


@dataclass
class SequenceSummary:
    key: str
    number: int
    layout: SequenceLayout
    first_cycle: int | None
    last_cycle: int | None
    n_cycles: int
    growth: GrowthFit | None
    stats: dict[str, MetricStats]
    repeat_group: str = ""

    def values(self) -> dict[str, object]:
        row: dict[str, object] = {
            "Sequence": self.number,
            "Key": self.key,
            "Cycles": self.n_cycles,
            "FirstCycle": self.first_cycle,
            "LastCycle": self.last_cycle,
            "RepeatGroup": self.repeat_group,
            "Recipe": self.layout.recipe_text(),
        }
        growth = self.growth
        if growth is not None:
            row.update(
                {
                    "GPC": growth.gpc,
                    "GPC_SE": growth.gpc_se,
                    "GPC_CI95": growth.gpc_ci95,
                    "GPC_R2": growth.r2,
                    "GPC_ResidSD": growth.resid_sd,
                    "GPC_nReadings": growth.n_readings,
                    "GrowthStatus": growth.status,
                }
            )
            for label, (value, se) in growth.half_cycles.items():
                row[f"HalfGPC_{label}"] = value
                row[f"HalfGPC_{label}_SE"] = se
        for metric, stats in self.stats.items():
            row[f"{metric}_mean"] = stats.mean
            row[f"{metric}_sd"] = stats.sd
            row[f"{metric}_sem"] = stats.sem
            row[f"{metric}_n"] = stats.n
            if stats.drift is not None:
                row[f"{metric}_drift"] = stats.drift
        return row


@dataclass
class QualityIssue:
    severity: str
    message: str
    sequence: str = ""
    cycle: int | None = None

    def text(self) -> str:
        where = []
        if self.sequence:
            where.append(self.sequence)
        if self.cycle is not None:
            where.append(f"cycle {self.cycle}")
        prefix = f"[{self.severity}] " + (f"{', '.join(where)}: " if where else "")
        return prefix + self.message


@dataclass
class RepeatStat:
    group: str
    sequences: list[str]
    gpc_mean: float | None
    gpc_sd: float | None
    pooled_se: float | None


@dataclass
class SeriesFit:
    series: str
    target: str
    model: str
    status: str
    n: int = 0
    params: dict[str, tuple[float, float | None]] = field(default_factory=dict)
    derived: dict[str, tuple[float, float | None]] = field(default_factory=dict)
    r2: float | None = None
    x_min: float | None = None
    x_max: float | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok" or self.status.startswith("ok ")

    def predict(self, x) -> np.ndarray:
        x = np.asarray(x, dtype=float)
        p = {name: value for name, (value, _se) in self.params.items()}
        if self.model == FIT_LINEAR:
            return p["a"] + p["b"] * x
        if self.model == FIT_SATURATION:
            return p["y0"] + p["A"] * (1.0 - np.exp(-x / p["x0"]))
        if self.model == FIT_EXP_DECAY:
            return p["c"] + p["a"] * np.exp(-x / p["tau"])
        raise ValueError(f"Unknown fit model: {self.model}")

    def describe(self) -> str:
        if not self.ok:
            return f"{self.model}: {self.status}"
        items = list(self.params.items()) + list(self.derived.items())
        text = ", ".join(f"{name}={value:.4g}" for name, (value, _se) in items)
        r2 = f", R²={self.r2:.3f}" if self.r2 is not None else ""
        return f"{self.model}: {text}{r2}"


@dataclass
class AdvancedAnalysisResult:
    settings: AnalysisSettings
    stem: str
    layouts: dict[str, SequenceLayout]
    readings: list[Reading]
    cycle_columns: list[str]
    cycle_rows: list[dict]
    excluded: set[tuple[int, str]]
    summaries: list[SequenceSummary]
    quality: list[QualityIssue]
    repeat_stats: list[RepeatStat]
    precursors: list[str]
    slot_labels: list[str]
    zone_labels: dict[str, str]
    recipe_signature: str
    ise_file_path: str = ""
    ise_reading_count: int = 0

    def summary(self, key: str) -> SequenceSummary | None:
        return next((summary for summary in self.summaries if summary.key == key), None)

    def summary_rows(self) -> list[dict]:
        return [summary.values() for summary in self.summaries]

    def summary_columns(self) -> list[str]:
        columns: list[str] = []
        for row in self.summary_rows():
            for key in row:
                if key not in columns:
                    columns.append(key)
        return columns

    def numeric_summary_metrics(self) -> list[str]:
        """Summary columns that make sense on a per-sequence y axis."""
        skip_suffixes = ("_SE", "_sd", "_sem", "_n", "_nReadings")
        skip = {"Sequence", "Cycles", "FirstCycle", "LastCycle", "GPC_CI95", "GPC_ResidSD"}
        metrics = []
        for column in self.summary_columns():
            if column in skip or column.endswith(skip_suffixes):
                continue
            if any(isinstance(row.get(column), (int, float)) for row in self.summary_rows()):
                metrics.append(column)
        return metrics


# ---------------------------------------------------------------------------
#  Recipe layout and iSE attribution
# ---------------------------------------------------------------------------

def is_leak_rate_row(timing) -> bool:
    vals = [float(v) for v in timing]
    return (
        len(vals) >= 5
        and abs(vals[1]) <= 1e-12
        and abs(vals[2]) <= 1e-12
        and abs(vals[3]) <= 1e-12
        and abs(vals[4]) > 1e-12
    )


def _seq_number(key: str) -> int:
    text = str(key)
    return int(text[3:]) if text.startswith("seq") and text[3:].isdigit() else 0


def build_sequence_layouts(phased_seq: dict, cyc_seq_map: dict, ise_valve: str, cycles=None) -> dict[str, SequenceLayout]:
    """Assign valve roles and iSE-slot attribution for every header sequence."""
    target = str(ise_valve).strip()
    data_cycles = sorted(cycles) if cycles is not None else sorted(cyc_seq_map)
    layouts: dict[str, SequenceLayout] = {}
    for key in sorted(phased_seq, key=_seq_number):
        seq = phased_seq[key]
        raw_rows = [(str(valve), tuple(float(v) for v in timing)) for valve, timing in seq.get("valve_rows", [])]
        precursor_valves: list[str] = []
        for valve, timing in raw_rows:
            if valve != target and not is_leak_rate_row(timing) and valve not in precursor_valves:
                precursor_valves.append(valve)
        rows: list[ValveRole] = []
        slot_precursors: list[str | None] = []
        baseline: list[str] = []
        leak: list[str] = []
        last_precursor: str | None = None
        for index, (valve, timing) in enumerate(raw_rows):
            if valve == target:
                rows.append(ValveRole(index, valve, timing, ROLE_ISE, last_precursor))
                slot_precursors.append(last_precursor)
            elif is_leak_rate_row(timing):
                role = ROLE_LEAK if valve in precursor_valves else ROLE_BASELINE
                rows.append(ValveRole(index, valve, timing, role))
                (leak if role == ROLE_LEAK else baseline).append(valve)
            else:
                rows.append(ValveRole(index, valve, timing, ROLE_PRECURSOR))
                last_precursor = valve
        counts: dict[str, int] = {}
        labels: list[str] = []
        for precursor in slot_precursors:
            name = precursor or UNATTRIBUTED
            counts[name] = counts.get(name, 0) + 1
            labels.append(name if counts[name] == 1 else f"{name} ({counts[name]})")
        layouts[key] = SequenceLayout(
            key=key,
            number=_seq_number(key),
            cycles=int(seq.get("cycles", 0)),
            rows=rows,
            precursors=precursor_valves,
            slot_labels=labels,
            slot_precursors=slot_precursors,
            baseline_valves=baseline,
            leak_valves=leak,
            data_cycles=[cycle for cycle in data_cycles if cyc_seq_map.get(cycle) == key],
        )
    return layouts


def _anchor_offsets(layout: SequenceLayout) -> list[float]:
    """Seconds from cycle start to the end of each iSE-anchor row."""
    offsets = []
    elapsed = 0.0
    for row in layout.rows:
        elapsed += sum(row.timing)
        if row.role == ROLE_ISE:
            offsets.append(elapsed)
    return offsets


def map_readings(
    layouts: dict[str, SequenceLayout],
    cyc_seq_map: dict,
    phased_seq: dict,
    cycles: list[int],
    ise_valve: str,
    first_cycle: float,
    ise_readings: list[tuple[float | None, float]],
) -> list[Reading]:
    """Place every iSE slot of the run, filling it from the iSE file in order.

    Alignment reuses ``map_ise_thickness_to_cycles`` (fed with reading
    indices) so it is identical to the per-cycle plots and summaries.
    """
    index_map = map_ise_thickness_to_cycles(
        [float(i) for i in range(len(ise_readings))],
        cycles,
        cyc_seq_map,
        phased_seq,
        ise_valve,
        first_cycle,
    ) if ise_readings else {}
    start_cycle = int(math.floor(first_cycle))
    start_slot = 1 if first_cycle - start_cycle >= 0.5 else 0
    positions: dict[str, int] = {}
    readings: list[Reading] = []
    for cycle in cycles:
        key = cyc_seq_map.get(cycle)
        layout = layouts.get(key) if key else None
        if layout is None or not layout.has_ise:
            continue
        slots = index_map.get(cycle, {}).get("ThicknessNm", [])
        for slot, label in enumerate(layout.slot_labels):
            position = positions.get(layout.key, 0)
            positions[layout.key] = position + 1
            expected = cycle > start_cycle or (cycle == start_cycle and slot >= start_slot)
            reading = Reading(
                cycle=cycle,
                slot=slot,
                sequence=layout.key,
                label=label,
                precursor=layout.slot_precursors[slot],
                position=position,
                expected=expected,
            )
            file_index = slots[slot] if slot < len(slots) else None
            if expected and file_index is not None:
                reading.file_index = int(file_index)
                reading.time_min, reading.thickness = ise_readings[int(file_index)]
            readings.append(reading)
    return readings


# ---------------------------------------------------------------------------
#  Statistics helpers
# ---------------------------------------------------------------------------

def _finite(values) -> list[float]:
    out = []
    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out.append(number)
    return out


def describe(values, cycles=None) -> MetricStats:
    """n, mean, sample SD, SEM, CV % and (with *cycles*) the drift slope."""
    pairs = [
        (float(c) if cycles is not None else float(i), float(v))
        for i, (c, v) in enumerate(zip(cycles if cycles is not None else range(len(values)), values))
        if v is not None and math.isfinite(float(v))
    ]
    n = len(pairs)
    if n == 0:
        return MetricStats(0, None, None, None, None)
    ys = [v for _c, v in pairs]
    mean = statistics.fmean(ys)
    sd = statistics.stdev(ys) if n > 1 else None
    sem = sd / math.sqrt(n) if sd is not None else None
    cv = abs(sd / mean) * 100.0 if sd is not None and mean else None
    drift = drift_se = None
    if cycles is not None and n >= 3:
        xs = np.array([c for c, _v in pairs])
        if np.ptp(xs) > 0:
            slope, intercept, slope_se = _linear_fit(xs, np.array(ys))
            drift, drift_se = slope, slope_se
    return MetricStats(n, mean, sd, sem, cv, drift, drift_se)


def _linear_fit(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float | None]:
    n = len(x)
    xm = x.mean()
    sxx = float(((x - xm) ** 2).sum())
    slope = float(((x - xm) * (y - y.mean())).sum() / sxx)
    intercept = float(y.mean() - slope * xm)
    if n <= 2:
        return slope, intercept, None
    resid = y - (intercept + slope * x)
    s2 = float((resid**2).sum()) / (n - 2)
    return slope, intercept, math.sqrt(s2 / sxx)


def fit_sequence_growth(readings: list[Reading], slot_labels: list[str]) -> GrowthFit:
    """Joint OLS fit ``T(k, j) = b + GPC*k + o_j`` (``o_0 = 0``) over in-fit readings."""
    points = [r for r in readings if r.in_fit and r.thickness is not None]
    m = len(slot_labels)
    present = sorted({r.slot for r in points})
    n = len(points)
    n_cycles = len({r.cycle for r in points})
    if n_cycles < 2:
        return GrowthFit(status="needs readings from at least 2 cycles", n_readings=n, n_cycles=n_cycles)
    p = 2 + max(0, len(present) - 1)
    if n < p:
        return GrowthFit(status="too few readings for the fit", n_readings=n, n_cycles=n_cycles)
    reference = present[0]
    others = present[1:]
    X = np.zeros((n, p))
    y = np.zeros(n)
    for row, reading in enumerate(points):
        X[row, 0] = 1.0
        X[row, 1] = reading.cycle
        if reading.slot in others:
            X[row, 2 + others.index(reading.slot)] = 1.0
        y[row] = reading.thickness
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    ssr = float(resid @ resid)
    sst = float(((y - y.mean()) ** 2).sum())
    dof = n - p
    cov = None
    if dof > 0:
        try:
            cov = (ssr / dof) * np.linalg.inv(X.T @ X)
        except np.linalg.LinAlgError:
            cov = None

    def combo(vector: np.ndarray) -> tuple[float, float | None]:
        value = float(vector @ coef)
        se = math.sqrt(max(0.0, float(vector @ cov @ vector))) if cov is not None else None
        return value, se

    def unit(index: int) -> np.ndarray:
        vector = np.zeros(p)
        vector[index] = 1.0
        return vector

    def offset_vector(slot: int) -> np.ndarray | None:
        if slot == reference:
            return np.zeros(p)
        if slot in others:
            return unit(2 + others.index(slot))
        return None

    gpc, gpc_se = combo(unit(1))
    half: dict[str, tuple[float | None, float | None]] = {}
    for slot in range(m):
        # Growth of the half-cycle ending at *slot*: o_j - o_(j-1), or GPC + o_0 - o_(m-1) for slot 0.
        current = offset_vector(slot)
        previous = offset_vector(slot - 1 if slot else m - 1)
        vector = None
        if current is not None and previous is not None:
            vector = current - previous + (unit(1) if slot == 0 else 0.0)
        half[slot_labels[slot]] = combo(vector) if vector is not None else (None, None)
    offsets = {reference: 0.0}
    offsets.update({slot: float(coef[2 + i]) for i, slot in enumerate(others)})
    return GrowthFit(
        status="ok" if cov is not None else "ok (no SE: zero degrees of freedom)",
        gpc=gpc,
        gpc_se=gpc_se,
        gpc_ci95=gpc_se * t_quantile_975(dof) if gpc_se is not None else None,
        intercept=float(coef[0]),
        offsets=offsets,
        r2=1.0 - ssr / sst if sst > 0 else None,
        resid_sd=math.sqrt(ssr / dof) if dof > 0 else None,
        n_readings=n,
        n_cycles=n_cycles,
        half_cycles=half,
    )


# ---------------------------------------------------------------------------
#  Per-cycle table
# ---------------------------------------------------------------------------

def _col(name: str) -> str:
    return str(name).replace(" ", "_")


def _zone_key(zone) -> str:
    return f"Zone{zone}"


def _build_cycle_table(
    run: dict,
    layouts: dict[str, SequenceLayout],
    readings: list[Reading],
    settings: AnalysisSettings,
) -> tuple[list[str], list[dict], set[tuple[int, str]], list[str], list[str], dict[str, str]]:
    cycles: list[int] = list(run["cycles"])
    cyc_seq_map: dict = run["cyc_seq_map"]
    cycle_zero = min(cycles) if cycles else 0
    exposure_by_cycle = {row["cycle number"] + cycle_zero: row for row in run.get("exposure_rows") or []}
    temperature_by_cycle: dict = run.get("temperature_by_cycle") or {}
    zone_names: dict = run.get("zone_names") or {}

    precursors: list[str] = []
    slot_labels: list[str] = []
    for layout in layouts.values():
        for name in layout.precursors:
            if name not in precursors:
                precursors.append(name)
        for label in layout.slot_labels:
            if label not in slot_labels:
                slot_labels.append(label)
    zones: list[str] = []
    for cycle in cycles:
        for zone in temperature_by_cycle.get(cycle, {}) or {}:
            if str(zone) not in zones:
                zones.append(str(zone))
    zone_labels = {
        _zone_key(zone): str(zone_names.get(zone) or zone_names.get(str(zone)) or f"Zone {zone}") for zone in zones
    }

    by_cycle: dict[int, list[Reading]] = {}
    for reading in readings:
        by_cycle.setdefault(reading.cycle, []).append(reading)

    skip = max(0, int(settings.skip_half_cycles))
    excluded: set[tuple[int, str]] = set()
    rows: list[dict] = []
    previous_reading: Reading | None = None
    previous_cycle_last: dict[int, Reading] = {}
    baseline_carry: float | None = None
    seq_cycle_counter: dict[str, int] = {}

    for cycle in cycles:
        key = cyc_seq_map.get(cycle)
        layout = layouts.get(key) if key else None
        seq_cycle_counter[key] = seq_cycle_counter.get(key, 0) + 1
        row: dict[str, object] = {
            "Cycle": cycle,
            "Sequence": layout.number if layout else None,
            "SeqCycle": seq_cycle_counter[key],
        }
        flags: list[str] = []
        if seq_cycle_counter[key] == 1:
            flags.append("FirstCycleOfSequence")

        cycle_readings = by_cycle.get(cycle, [])
        for reading in cycle_readings:
            if reading.thickness is not None:
                row[f"Thickness_after_{reading.label}"] = reading.thickness
            half = None
            prev = previous_reading
            if (
                reading.thickness is not None
                and prev is not None
                and prev.thickness is not None
                and prev.cycle >= cycle - 1
            ):
                half = reading.thickness - prev.thickness
            if half is not None:
                column = f"HalfCycle_{reading.label}"
                row[column] = half
                if reading.position < skip:
                    excluded.add((cycle, column))
            previous_reading = reading
        if cycle_readings:
            if any(r.expected and r.thickness is None for r in cycle_readings):
                flags.append("MissingISE")
            last = cycle_readings[-1]
            prior = previous_cycle_last.get(cycle - 1)
            if last.thickness is not None:
                row["Thickness"] = last.thickness
            if last.thickness is not None and prior is not None and prior.thickness is not None:
                row["Layer"] = last.thickness - prior.thickness
                if cycle_readings[0].position < skip:
                    excluded.add((cycle, "Layer"))
            if last.time_min is not None and prior is not None and prior.time_min is not None:
                row["ISE_Interval_min"] = last.time_min - prior.time_min
            previous_cycle_last[cycle] = last

        exposure = exposure_by_cycle.get(cycle, {})
        if layout is not None:
            baselines = _finite(exposure.get(f"{_col(v)}_LR_leak_rate") for v in layout.baseline_valves)
            if baselines:
                baseline_carry = statistics.fmean(baselines)
            for precursor in layout.precursors:
                col = _col(precursor)
                for source, target in (("exposure", "Exposure"), ("mean_pressure", "MeanPressure")):
                    value = exposure.get(f"{col}_{source}")
                    if value is not None:
                        row[f"{precursor}_{target}"] = float(value)
                leak = exposure.get(f"{col}_LR_leak_rate")
                if leak is not None:
                    row[f"{precursor}_LeakRate"] = float(leak)
                    if baseline_carry is not None:
                        row[f"{precursor}_ExcessLeakRate"] = float(leak) - baseline_carry
                half = row.get(f"HalfCycle_{precursor}")
                exposure_value = row.get(f"{precursor}_Exposure")
                if isinstance(half, float) and isinstance(exposure_value, float) and exposure_value > 0:
                    row[f"{precursor}_GrowthPerExposure"] = half / exposure_value
                    if (cycle, f"HalfCycle_{precursor}") in excluded:
                        excluded.add((cycle, f"{precursor}_GrowthPerExposure"))
        if baseline_carry is not None:
            row["Baseline_LeakRate"] = baseline_carry

        for zone, bucket in (temperature_by_cycle.get(cycle, {}) or {}).items():
            temps = _finite(bucket.get("temps", []) if isinstance(bucket, dict) else [])
            if temps:
                row[f"{_zone_key(zone)}_TempMean"] = statistics.fmean(temps)
                row[f"{_zone_key(zone)}_TempSD"] = statistics.pstdev(temps) if len(temps) > 1 else 0.0
            elif isinstance(bucket, dict) and _finite([bucket.get("mean")]):
                # Saved runs carry per-cycle mean/SD instead of the raw samples.
                row[f"{_zone_key(zone)}_TempMean"] = float(bucket["mean"])
                row[f"{_zone_key(zone)}_TempSD"] = float(bucket.get("sd") or 0.0)

        row["Excluded"] = ", ".join(column for (c, column) in sorted(excluded) if c == cycle)
        row["Flags"] = ", ".join(flags)
        rows.append(row)

    columns = ["Cycle", "Sequence", "SeqCycle"]
    columns += [f"Thickness_after_{label}" for label in slot_labels]
    columns += ["Thickness"]
    columns += [f"HalfCycle_{label}" for label in slot_labels]
    columns += ["Layer"]
    for precursor in precursors:
        columns += [
            f"{precursor}_Exposure",
            f"{precursor}_MeanPressure",
            f"{precursor}_LeakRate",
            f"{precursor}_ExcessLeakRate",
            f"{precursor}_GrowthPerExposure",
        ]
    columns += ["Baseline_LeakRate"]
    for zone_key in zone_labels:
        columns += [f"{zone_key}_TempMean", f"{zone_key}_TempSD"]
    columns += ["ISE_Interval_min", "Excluded", "Flags"]
    used = {key for row in rows for key, value in row.items() if value not in (None, "")}
    columns = [c for c in columns if c in used or c in {"Cycle", "Sequence", "SeqCycle", "Excluded", "Flags"}]
    return columns, rows, excluded, precursors, slot_labels, zone_labels


_THICKNESS_PREFIXES = ("HalfCycle_", "Layer", "ISE_Interval_min")


def _is_thickness_metric(column: str) -> bool:
    return column.startswith(_THICKNESS_PREFIXES) or column.endswith("_GrowthPerExposure")


def _summary_metric_columns(columns: list[str]) -> list[str]:
    skip = {"Cycle", "Sequence", "SeqCycle", "Excluded", "Flags", "Thickness"}
    return [c for c in columns if c not in skip and not c.startswith("Thickness_after_")]


# ---------------------------------------------------------------------------
#  Quality checks
# ---------------------------------------------------------------------------

def _mad_outliers(values: list[tuple[int, float]], threshold: float) -> list[int]:
    if len(values) < 5 or threshold <= 0:
        return []
    ys = np.array([v for _c, v in values])
    median = float(np.median(ys))
    mad = float(np.median(np.abs(ys - median)))
    if mad <= 0:
        return []
    scale = 1.4826 * mad
    return [cycle for cycle, value in values if abs(value - median) / scale > threshold]


def _interval_check(
    readings: list[Reading],
    layouts: dict[str, SequenceLayout],
    cycle_start_map: dict,
    tolerance: float,
) -> list[QualityIssue]:
    timed = [r for r in readings if r.file_index is not None and r.time_min is not None]
    if len(timed) < 2 or tolerance <= 0:
        return []
    offsets = {key: _anchor_offsets(layout) for key, layout in layouts.items()}
    mismatches = []
    for previous, current in zip(timed, timed[1:]):
        if current.file_index != previous.file_index + 1:
            continue
        start_prev = cycle_start_map.get(previous.cycle)
        start_cur = cycle_start_map.get(current.cycle)
        if start_prev is None or start_cur is None:
            continue
        predicted = (start_cur + offsets[current.sequence][current.slot]) - (
            start_prev + offsets[previous.sequence][previous.slot]
        )
        actual = (current.time_min - previous.time_min) * 60.0
        if predicted > 0 and abs(actual - predicted) > tolerance * predicted:
            mismatches.append((current, actual, predicted))
    if not mismatches:
        return []
    first, actual, predicted = mismatches[0]
    return [
        QualityIssue(
            "warning",
            f"iSE reading #{first.file_index + 1} ({first.label}) arrives {actual / 60:.2f} min after the "
            f"previous reading, but the recipe predicts {predicted / 60:.2f} min - likely a missing or extra "
            f"reading near here ({len(mismatches)} interval mismatch(es) in total). Adjust the iSE first cycle "
            "or the iSE file.",
            first.sequence,
            first.cycle,
        )
    ]


def _quality_checks(
    run: dict,
    layouts: dict[str, SequenceLayout],
    readings: list[Reading],
    columns: list[str],
    rows: list[dict],
    excluded: set[tuple[int, str]],
    summaries: list[SequenceSummary],
    settings: AnalysisSettings,
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    supplied = len(run.get("ise_readings") or [])
    expected = sum(1 for r in readings if r.expected)
    if run.get("ise_file_path") or supplied:
        if supplied != expected:
            used = sum(1 for r in readings if r.file_index is not None)
            if supplied > expected:
                detail = f"{supplied - used} reading(s) at the end of the file were not used"
            else:
                detail = f"the last {expected - used} iSE slot(s) have no reading"
            issues.append(
                QualityIssue(
                    "warning",
                    f"iSE file has {supplied} readings but the recipe has {expected} iSE slots from the "
                    f"first iSE cycle {run.get('ise_first_cycle', 1):g}; {detail}.",
                )
            )
        issues.extend(_interval_check(readings, layouts, run.get("cycle_start_map") or {}, settings.interval_tolerance))
    elif any(layout.has_ise for layout in layouts.values()):
        issues.append(QualityIssue("info", "No iSE file selected; thickness and growth metrics are empty."))

    for layout in layouts.values():
        for valve in set(layout.leak_valves + layout.baseline_valves):
            if (layout.leak_valves + layout.baseline_valves).count(valve) > 1:
                issues.append(
                    QualityIssue(
                        "warning",
                        f"{valve} has more than one leak-rate hold per cycle; the pipeline merges them "
                        "into one leak-rate value.",
                        layout.key,
                    )
                )
        for valve in layout.baseline_valves:
            if any(valve in other.precursors for other in layouts.values()):
                issues.append(
                    QualityIssue(
                        "info",
                        f"{valve} has a hold but no dose row here, so it is treated as a baseline leak-rate "
                        "hold. If this is a zero-dose precursor step, give the dose row a nonzero slot.",
                        layout.key,
                    )
                )

    metric_columns = [
        c for c in columns
        if c == "Layer" or c.startswith("HalfCycle_") or c.endswith(("_LeakRate", "_Exposure"))
    ]
    for summary in summaries:
        seq_rows = [row for row in rows if row.get("Sequence") == summary.number]
        for column in metric_columns:
            values = [
                (row["Cycle"], float(row[column]))
                for row in seq_rows
                if isinstance(row.get(column), float)
                and (row["Cycle"], column) not in excluded
                and (_is_thickness_metric(column) or row["SeqCycle"] > settings.skip_pressure_cycles)
            ]
            outliers = _mad_outliers(values, settings.outlier_mad)
            if outliers:
                for row in seq_rows:
                    if row["Cycle"] in outliers:
                        row["Flags"] = ", ".join(filter(None, [row["Flags"], f"Outlier:{column}"]))
                issues.append(
                    QualityIssue(
                        "warning",
                        f"{column} outlier(s) at cycle(s) {', '.join(str(c) for c in outliers)} "
                        f"(> {settings.outlier_mad:g} robust SD from the sequence median).",
                        summary.key,
                    )
                )
        zone_columns = [c for c in columns if c.endswith("_TempMean")]
        for column in zone_columns:
            values = [(row["Cycle"], float(row[column])) for row in seq_rows if isinstance(row.get(column), float)]
            if len(values) < 2:
                continue
            median = statistics.median(v for _c, v in values)
            bad = [c for c, v in values if abs(v - median) > settings.temperature_excursion_c]
            if bad:
                for row in seq_rows:
                    if row["Cycle"] in bad:
                        row["Flags"] = ", ".join(filter(None, [row["Flags"], f"TempExcursion:{column[:-9]}"]))
                issues.append(
                    QualityIssue(
                        "warning",
                        f"{column[:-9]} mean is more than {settings.temperature_excursion_c:g} °C from the "
                        f"sequence median at cycle(s) {', '.join(str(c) for c in bad)}.",
                        summary.key,
                    )
                )
        growth = summary.growth
        if growth is not None and growth.ok:
            for label, (value, se) in growth.half_cycles.items():
                if value is not None and value < 0:
                    issues.append(
                        QualityIssue(
                            "info",
                            f"Negative half-cycle growth after {label} ({value:.4g} nm"
                            + (f" ± {se:.2g}" if se is not None else "")
                            + "): ligand removal, or the iSE readings are misaligned.",
                            summary.key,
                        )
                    )
        elif growth is not None and summary.layout.has_ise and run.get("ise_readings"):
            issues.append(QualityIssue("info", f"Growth fit not available: {growth.status}.", summary.key))
    return issues


# ---------------------------------------------------------------------------
#  Main entry point
# ---------------------------------------------------------------------------

def recipe_signature(seq_dict: dict) -> str:
    normalized = {
        str(key): {
            "cycles": int(value.get("cycles", 0)),
            "valve_rows": [[str(valve), [float(t) for t in timing]] for valve, timing in value.get("valve_rows", [])],
        }
        for key, value in seq_dict.items()
    }
    text = json.dumps(normalized, sort_keys=True)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def analyze(run: dict, settings: AnalysisSettings | None = None) -> AdvancedAnalysisResult:
    """Build every annotation-independent table from ``compute_cycle_metrics`` output."""
    settings = settings or AnalysisSettings()
    cycles = list(run["cycles"])
    layouts = build_sequence_layouts(run["phased_seq"], run["cyc_seq_map"], run["ise_valve"], cycles)
    readings = map_readings(
        layouts,
        run["cyc_seq_map"],
        run["phased_seq"],
        cycles,
        run["ise_valve"],
        float(run.get("ise_first_cycle", 1.0)),
        list(run.get("ise_readings") or []),
    )
    fit_start = max(0, int(settings.skip_half_cycles) - 1)
    for reading in readings:
        reading.in_fit = reading.thickness is not None and reading.position >= fit_start

    columns, rows, excluded, precursors, slot_labels, zone_labels = _build_cycle_table(run, layouts, readings, settings)
    metric_columns = _summary_metric_columns(columns)

    summaries: list[SequenceSummary] = []
    for layout in layouts.values():
        seq_rows = [row for row in rows if row.get("Sequence") == layout.number]
        growth = None
        if layout.has_ise:
            growth = fit_sequence_growth([r for r in readings if r.sequence == layout.key], layout.slot_labels)
        stats: dict[str, MetricStats] = {}
        for column in metric_columns:
            use = [
                row for row in seq_rows
                if isinstance(row.get(column), float)
                and (row["Cycle"], column) not in excluded
                and (_is_thickness_metric(column) or row["SeqCycle"] > settings.skip_pressure_cycles)
            ]
            if not use:
                continue
            with_drift = column == "Layer" or column.endswith(("_Exposure", "_LeakRate"))
            stats[column] = describe(
                [row[column] for row in use],
                [row["Cycle"] for row in use] if with_drift else None,
            )
        summaries.append(
            SequenceSummary(
                key=layout.key,
                number=layout.number,
                layout=layout,
                first_cycle=layout.data_cycles[0] if layout.data_cycles else None,
                last_cycle=layout.data_cycles[-1] if layout.data_cycles else None,
                n_cycles=len(layout.data_cycles),
                growth=growth,
                stats=stats,
            )
        )

    repeat_stats = _repeat_groups(summaries)
    issues = _quality_checks(run, layouts, readings, columns, rows, excluded, summaries, settings)
    for stat in repeat_stats:
        if stat.gpc_sd is not None and stat.pooled_se:
            issues.append(
                QualityIssue(
                    "info",
                    f"Repeat group {stat.group} ({', '.join(stat.sequences)}): GPC {stat.gpc_mean:.4g} nm, "
                    f"SD between repeats {stat.gpc_sd:.2g} vs pooled SE {stat.pooled_se:.2g} "
                    f"(ratio {stat.gpc_sd / stat.pooled_se:.1f}).",
                )
            )
    return AdvancedAnalysisResult(
        settings=settings,
        stem=str(run.get("stem", "")),
        layouts=layouts,
        readings=readings,
        cycle_columns=columns,
        cycle_rows=rows,
        excluded=excluded,
        summaries=summaries,
        quality=issues,
        repeat_stats=repeat_stats,
        precursors=precursors,
        slot_labels=slot_labels,
        zone_labels=zone_labels,
        recipe_signature=recipe_signature(run.get("seq_dict") or run["phased_seq"]),
        ise_file_path=str(run.get("ise_file_path", "")),
        ise_reading_count=len(run.get("ise_readings") or []),
    )


def _repeat_groups(summaries: list[SequenceSummary]) -> list[RepeatStat]:
    groups: dict[tuple, list[SequenceSummary]] = {}
    for summary in summaries:
        if summary.n_cycles:
            groups.setdefault(summary.layout.signature, []).append(summary)
    stats: list[RepeatStat] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        name = f"R{len(stats) + 1}"
        for member in members:
            member.repeat_group = name
        fits = [m.growth for m in members if m.growth is not None and m.growth.ok]
        gpcs = [g.gpc for g in fits if g.gpc is not None]
        ses = [g.gpc_se for g in fits if g.gpc_se is not None]
        stats.append(
            RepeatStat(
                group=name,
                sequences=[m.key for m in members],
                gpc_mean=statistics.fmean(gpcs) if gpcs else None,
                gpc_sd=statistics.stdev(gpcs) if len(gpcs) > 1 else None,
                pooled_se=math.sqrt(statistics.fmean(se * se for se in ses)) if ses else None,
            )
        )
    return stats


# ---------------------------------------------------------------------------
#  Independent-variable suggestion
# ---------------------------------------------------------------------------

def _timing_diffs(base: SequenceLayout, other: SequenceLayout) -> list[tuple[int, int]]:
    diffs = []
    for row_a, row_b in zip(base.rows, other.rows):
        for slot, (a, b) in enumerate(zip(row_a.timing, row_b.timing)):
            if abs(a - b) > 1e-9:
                diffs.append((row_a.index, slot))
    return diffs


def _variable_name(layout: SequenceLayout, row_index: int, slot: int) -> str:
    valve = layout.rows[row_index].valve
    name = f"{valve} {SLOT_LABELS[slot]}"
    if layout.rows[row_index].role in (ROLE_LEAK, ROLE_BASELINE) and SLOT_LABELS[slot] == "Hold":
        name = f"{valve} LeakRate Hold"
    same = [row for row in layout.rows if row.valve == valve and row.role == layout.rows[row_index].role]
    if len(same) > 1:
        name += f" (row {row_index + 1})"
    return name


def suggest_model(variable: str) -> str:
    text = variable.casefold()
    if "purge" in text:
        return FIT_EXP_DECAY
    if "dose" in text:
        return FIT_SATURATION
    return FIT_NONE


def suggest_annotations(result: AdvancedAnalysisResult) -> AnnotationSet:
    """Group consecutive same-structure sequences that vary one timing slot."""
    annotations = AnnotationSet(recipe_signature=result.recipe_signature)
    series: list[dict] = []
    current: dict | None = None
    for layout in result.layouts.values():
        if not layout.has_ise or not layout.data_cycles:
            annotations.sequences[layout.key] = SequenceAnnotation(include=False)
            continue
        if current is not None and current["base"].structure == layout.structure:
            diffs = _timing_diffs(current["base"], layout)
            if not diffs or (len(diffs) == 1 and current["slot"] in (None, diffs[0])):
                current["members"].append(layout)
                if diffs:
                    current["slot"] = diffs[0]
                continue
        current = {"base": layout, "slot": None, "members": [layout]}
        series.append(current)

    for number, entry in enumerate(series, start=1):
        slot = entry["slot"]
        if slot is not None:
            row_index, slot_index = slot
            variable = _variable_name(entry["base"], row_index, slot_index)
            unit = "s"
            name = f"S{number} {variable}"
        else:
            variable, unit, name = "Sequence", "", f"S{number}"
        for layout in entry["members"]:
            value = layout.rows[slot[0]].timing[slot[1]] if slot is not None else float(layout.number)
            annotations.sequences[layout.key] = SequenceAnnotation(
                include=True, series=name, variable=variable, value=float(value), unit=unit
            )
        annotations.series_models[name] = suggest_model(variable) if slot is not None else FIT_NONE
    return annotations


# ---------------------------------------------------------------------------
#  Cross-sequence fits
# ---------------------------------------------------------------------------

def _golden_min(fn, lo: float, hi: float, iterations: int = 80) -> float:
    ratio = (math.sqrt(5.0) - 1.0) / 2.0
    a, b = lo, hi
    c = b - ratio * (b - a)
    d = a + ratio * (b - a)
    fc, fd = fn(c), fn(d)
    for _ in range(iterations):
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - ratio * (b - a)
            fc = fn(c)
        else:
            a, c, fc = c, d, fd
            d = a + ratio * (b - a)
            fd = fn(d)
    return (a + b) / 2.0


def _separable_fit(x: np.ndarray, y: np.ndarray, basis, span: float):
    """Minimize SSR over one nonlinear scale (log-spaced grid + golden refine)."""

    def solve(scale: float):
        B = np.column_stack([np.ones_like(x), basis(x, scale)])
        coef, *_ = np.linalg.lstsq(B, y, rcond=None)
        resid = y - B @ coef
        return float(resid @ resid), coef

    lo, hi = math.log(span / 1000.0), math.log(span * 100.0)
    grid = np.linspace(lo, hi, 241)
    ssr = [solve(math.exp(g))[0] for g in grid]
    best = int(np.argmin(ssr))
    a = grid[max(0, best - 1)]
    b = grid[min(len(grid) - 1, best + 1)]
    log_scale = _golden_min(lambda g: solve(math.exp(g))[0], a, b) if b > a else grid[best]
    scale = math.exp(log_scale)
    at_bound = best in (0, len(grid) - 1)
    return scale, solve(scale)[1], at_bound


def fit_series(x, y, model: str) -> SeriesFit:
    """Fit *model* to finite (x, y) pairs; never raises for too-few points."""
    pairs = [(float(a), float(b)) for a, b in zip(x, y) if a is not None and b is not None
             and math.isfinite(float(a)) and math.isfinite(float(b))]
    fit = SeriesFit(series="", target="", model=model, status="", n=len(pairs))
    if model not in FIT_MODELS or model == FIT_NONE:
        fit.status = "no fit model selected"
        return fit
    needed = 3 if model == FIT_LINEAR else 4
    xs = np.array([p[0] for p in pairs])
    ys = np.array([p[1] for p in pairs])
    distinct = len(set(xs.tolist()))
    if len(pairs) < needed or distinct < (2 if model == FIT_LINEAR else 3):
        fit.status = f"needs at least {needed} points with {2 if model == FIT_LINEAR else 3} distinct x values (has {len(pairs)})"
        return fit
    fit.x_min, fit.x_max = float(xs.min()), float(xs.max())
    span = float(xs.max() - xs.min())
    note = ""
    if model == FIT_LINEAR:
        J = np.column_stack([np.ones_like(xs), xs])
        coef, *_ = np.linalg.lstsq(J, ys, rcond=None)
        names = ["a", "b"]
        values = [float(coef[0]), float(coef[1])]
    elif model == FIT_SATURATION:
        scale, coef, at_bound = _separable_fit(xs, ys, lambda v, s: 1.0 - np.exp(-v / s), max(span, float(np.abs(xs).max())))
        y0, amplitude = float(coef[0]), float(coef[1])
        e = np.exp(-xs / scale)
        J = np.column_stack([np.ones_like(xs), 1.0 - e, -amplitude * e * xs / scale**2])
        names = ["y0", "A", "x0"]
        values = [y0, amplitude, scale]
        note = " (x0 at search bound - poorly constrained)" if at_bound else ""
    else:
        scale, coef, at_bound = _separable_fit(xs, ys, lambda v, s: np.exp(-v / s), max(span, float(np.abs(xs).max())))
        c, a = float(coef[0]), float(coef[1])
        e = np.exp(-xs / scale)
        J = np.column_stack([np.ones_like(xs), e, a * e * xs / scale**2])
        names = ["c", "a", "tau"]
        values = [c, a, scale]
        note = " (tau at search bound - poorly constrained)" if at_bound else ""
    p = len(values)
    fit.params = {name: (value, None) for name, value in zip(names, values)}
    predicted = fit.predict(xs)
    resid = ys - predicted
    ssr = float(resid @ resid)
    sst = float(((ys - ys.mean()) ** 2).sum())
    fit.r2 = 1.0 - ssr / sst if sst > 0 else None
    cov = None
    if len(pairs) > p:
        try:
            cov = (ssr / (len(pairs) - p)) * np.linalg.inv(J.T @ J)
        except np.linalg.LinAlgError:
            cov = None
    if cov is not None:
        fit.params = {
            name: (value, math.sqrt(max(0.0, float(cov[i, i])))) for i, (name, value) in enumerate(zip(names, values))
        }
    if model == FIT_SATURATION:
        se_sat = math.sqrt(max(0.0, float(cov[0, 0] + cov[1, 1] + 2 * cov[0, 1]))) if cov is not None else None
        se_x0 = fit.params["x0"][1]
        fit.derived = {
            "y_sat": (values[0] + values[1], se_sat),
            "x90": (values[2] * math.log(10.0), se_x0 * math.log(10.0) if se_x0 is not None else None),
            "x95": (values[2] * math.log(20.0), se_x0 * math.log(20.0) if se_x0 is not None else None),
        }
    elif model == FIT_EXP_DECAY:
        c, a, tau = values
        se_tau = fit.params["tau"][1]
        fit.derived = {"x90": (tau * math.log(10.0), se_tau * math.log(10.0) if se_tau is not None else None)}
        if c != 0 and abs(a) > 0.1 * abs(c):
            fit.derived["x_within_10pct"] = (tau * math.log(abs(a) / (0.1 * abs(c))), None)
    fit.status = "ok" + note
    return fit


def error_column(target: str) -> str | None:
    if target == "GPC" or target.startswith("HalfGPC_"):
        return f"{target}_SE"
    if target.endswith("_mean"):
        return target[: -len("_mean")] + "_sd"
    return None


def series_points(
    result: AdvancedAnalysisResult,
    annotations: AnnotationSet,
    target: str,
    series: str | None = None,
    x_target: str | None = None,
) -> list[dict]:
    """Included sequences with ``x`` (annotation value or *x_target*) and ``y``."""
    points = []
    err = error_column(target)
    x_err = error_column(x_target) if x_target else None
    for summary in result.summaries:
        annotation = annotations.sequences.get(summary.key)
        if annotation is None or not annotation.include:
            continue
        if series is not None and annotation.series != series:
            continue
        values = summary.values()
        y = values.get(target)
        if not isinstance(y, (int, float)) or not math.isfinite(float(y)):
            continue
        if x_target:
            x = values.get(x_target)
        else:
            x = annotation.value if annotation.value is not None else float(summary.number)
        if not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            continue
        yerr = values.get(err) if err else None
        xerr = values.get(x_err) if x_err else None
        points.append(
            {
                "key": summary.key,
                "sequence": summary.number,
                "series": annotation.series or f"seq{summary.number}",
                "x": float(x),
                "y": float(y),
                "yerr": float(yerr) if isinstance(yerr, (int, float)) else None,
                "xerr": float(xerr) if isinstance(xerr, (int, float)) else None,
            }
        )
    return points


def default_fit_targets(result: AdvancedAnalysisResult) -> list[str]:
    targets = ["GPC"] + [f"HalfGPC_{label}" for label in result.slot_labels]
    for precursor in result.precursors:
        targets += [f"{precursor}_LeakRate_mean", f"{precursor}_ExcessLeakRate_mean"]
    available = set(result.summary_columns())
    return [t for t in targets if t in available]


def fit_all_series(
    result: AdvancedAnalysisResult,
    annotations: AnnotationSet,
    targets: list[str] | None = None,
) -> list[SeriesFit]:
    fits: list[SeriesFit] = []
    for series in annotations.series_names():
        model = annotations.model_for(series)
        if model == FIT_NONE:
            continue
        for target in targets or default_fit_targets(result):
            points = series_points(result, annotations, target, series)
            fit = fit_series([p["x"] for p in points], [p["y"] for p in points], model)
            fit.series, fit.target = series, target
            fits.append(fit)
    return fits


def fit_quality_issues(fits: list[SeriesFit]) -> list[QualityIssue]:
    issues = []
    for fit in fits:
        if not fit.ok and fit.target == "GPC":
            issues.append(QualityIssue("info", f"Series {fit.series!r}: {fit.model} fit of GPC {fit.status}."))
    return issues


ANNOTATION_COLUMNS = ("Include", "Series", "Variable", "Value", "Unit", "Fit")


def sequence_table(result: AdvancedAnalysisResult, annotations: AnnotationSet) -> tuple[list[str], list[dict]]:
    """Per-sequence rows: user-editable annotation columns first, then summary metrics."""
    rows = []
    for summary in result.summaries:
        annotation = annotations.sequences.get(summary.key, SequenceAnnotation(include=False))
        row: dict[str, object] = {
            "Include": annotation.include,
            "Series": annotation.series,
            "Variable": annotation.variable,
            "Value": annotation.value,
            "Unit": annotation.unit,
            "Fit": annotations.model_for(annotation.series) if annotation.series else FIT_NONE,
        }
        row.update(summary.values())
        rows.append(row)
    return list(ANNOTATION_COLUMNS) + result.summary_columns(), rows


def fit_rows(fits: list[SeriesFit]) -> tuple[list[str], list[dict]]:
    columns = ["Series", "Target", "Model", "Status", "N", "R2", "x_min", "x_max"]
    rows = []
    for fit in fits:
        row: dict[str, object] = {
            "Series": fit.series,
            "Target": fit.target,
            "Model": fit.model,
            "Status": fit.status,
            "N": fit.n,
            "R2": fit.r2,
            "x_min": fit.x_min,
            "x_max": fit.x_max,
        }
        for name, (value, se) in list(fit.params.items()) + list(fit.derived.items()):
            row[name] = value
            row[f"{name}_SE"] = se
            for column in (name, f"{name}_SE"):
                if column not in columns:
                    columns.append(column)
        rows.append(row)
    return columns, rows


# ---------------------------------------------------------------------------
#  Persistence
# ---------------------------------------------------------------------------

def sidecar_path(out_dir: str | Path, stem: str) -> Path:
    return Path(out_dir) / f"{stem}{SIDECAR_SUFFIX}"


def annotations_to_json(annotations: AnnotationSet, settings: AnalysisSettings) -> dict:
    return {
        "version": SIDECAR_VERSION,
        "recipe_signature": annotations.recipe_signature,
        "settings": asdict(settings),
        "series_models": dict(annotations.series_models),
        "sequences": {key: asdict(value) for key, value in annotations.sequences.items()},
    }


def annotations_from_json(data: object, result: AdvancedAnalysisResult) -> tuple[AnnotationSet | None, str]:
    """Return saved annotations for *result*, or ``(None, reason)`` if unusable."""
    if not isinstance(data, dict) or not isinstance(data.get("sequences"), dict):
        return None, "saved analysis file is not in the expected format"
    if data.get("recipe_signature") != result.recipe_signature:
        return None, "the header recipe changed since the entries were saved; suggestions were used instead"
    annotations = AnnotationSet(recipe_signature=result.recipe_signature)
    suggestions = suggest_annotations(result)
    for key in result.layouts:
        saved = data["sequences"].get(key)
        if not isinstance(saved, dict):
            annotations.sequences[key] = suggestions.sequences.get(key, SequenceAnnotation(include=False))
            continue
        value = saved.get("value")
        try:
            value = float(value) if value is not None else None
        except (TypeError, ValueError):
            value = None
        annotations.sequences[key] = SequenceAnnotation(
            include=bool(saved.get("include", True)),
            series=str(saved.get("series", "") or ""),
            variable=str(saved.get("variable", "") or ""),
            value=value if value is None or math.isfinite(value) else None,
            unit=str(saved.get("unit", "") or ""),
        )
    models = data.get("series_models") if isinstance(data.get("series_models"), dict) else {}
    annotations.series_models = {str(k): str(v) for k, v in models.items() if str(v) in FIT_MODELS}
    return annotations, ""


def load_sidecar(path: str | Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_sidecar(path: str | Path, annotations: AnnotationSet, settings: AnalysisSettings) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(annotations_to_json(annotations, settings), indent=2), encoding="utf-8")
    tmp.replace(path)
    return path
