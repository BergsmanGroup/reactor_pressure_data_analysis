# Reactor Pressure Data Analyzer — Technical Whitepaper

**Version:** 1.0  
**Date:** August 2026  

---

## Abstract

The Reactor Pressure Data Analyzer is a desktop application for post-processing and visualizing time-series pressure data collected from automated chemical vapor deposition (ALD/CVD-class) reactor experiments. It ingests newline-delimited JSON (NDJSON) log files produced by the reactor controller, reconstructs per-cycle phase timelines from valve-sequence metadata, generates phase-colored pressure plots, computes trapezoidal exposure integrals with leak-rate detection, and optionally assembles cycle animations. A second subsystem edits CSV or Excel recipe sheets in memory and exports validated JSON payloads for the reactor controller. Both are exposed through a PySide6 desktop interface with persistent processing settings.

---

## Table of Contents

1. [System Architecture](#1-system-architecture)
2. [Data Formats](#2-data-formats)
3. [Module Reference](#3-module-reference)
4. [Processing Pipeline — Reactor Plots](#4-processing-pipeline--reactor-plots)
5. [Processing Pipeline — Recipe Conversion](#5-processing-pipeline--recipe-conversion)
6. [Algorithms](#6-algorithms)
7. [Output Files](#7-output-files)
8. [Installation and Launch](#8-installation-and-launch)
9. [Dependencies](#9-dependencies)

---

## 1. System Architecture

The application starts at `reactor_plotter.py` and uses PySide6/Qt Widgets for its window, pages, dialogs, and model/view tables. Analyze operations run in a Qt worker thread with signals carrying progress and results to the interface. Batch plots use Matplotlib Agg and the embedded preview uses QtAgg. Processing defaults and valve names are persisted to local `config_local.json`; recipe drafts remain in memory until exported.

```
reactor_plotter.py            Entry point; starts reactor_ui.app.main()
├── reactor_ui               Analyze, Recipe Editor, Plots, Settings, Help
│     ├── workers            Background processing and progress signals
│     ├── dialogs/adapters   Guarded header correction
│     └── models/widgets     Recipe editing and proportional timeline
└── Backend modules
      ├── analysis_workflow.py  Plans and applies package updates
      ├── analysis_package.py   Package format, checksums, zip export/import
      ├── pipeline.py        Staged processing orchestration
      ├── data_parser.py     NDJSON streaming and condensing
      ├── sequence_utils.py  Valve sequence → phase-bin timeline
      ├── plot_utils.py      Matplotlib figures and exposure math
      ├── ise_utils.py       In-situ ellipsometer CSV parsing
      └── convert_to_json.py Recipe sheet → controller payload
```

### Analyze and Plots

Loads a raw or condensed NDJSON data file, or a saved analysis package, and produces or updates a package (see [Section 4](#4-processing-pipeline--reactor-plots)). The page is a stepped form: Open, Optional data (temperature logs, iSE), Options, Process, Results. One Process button runs whatever is needed; stages that are not affected by a change are skipped. Temperature and iSE are optional and can be added to a package later. Any single cycle can be previewed on the Plots page.

### Recipe Editor

Loads a CSV or Excel recipe sheet, allows in-memory edits and undo/redo, and exports a controller JSON payload without writing to the source sheet. The timeline shows sequence and phase estimates. Wait time is separate from the run timeline and is included in the predicted end time. Durations use the existing serial calculation and are **provisional** until controller scheduling/overlap is confirmed.

Settings exposes the existing processing defaults and per-reactor valve names; Help links to local documentation.

---

## 2. Data Formats

### 2.1 NDJSON Reactor Log (Input)

Each line is a self-contained JSON object. Four record types appear in order:

| Type | Role |
|------|------|
| `header` | One per file; contains experiment metadata and the full valve-sequence array |
| `step` | Context record emitted when the controller advances to a new phase/step |
| `pressure` | One per sensor sample; carries `TimeElapsed` (ms), `CurrentCycle`, and `Pressure` (mTorr) |
| `footer` | Sentinel marking end of file |

**Header payload (key fields):**

```json
{
  "Info": "ED Saturation experiment",
  "WaitTime": 3600,
  "EDR": true,
  "DID": [117, 119],
  "valveSequence": [
    [1,  7, 0, 15, 0,   0,   0, 0,  10],
    [5,  5, 4,  0, 0, 300,   0, 0, 300],
    [0,  6, 4,  0, 0,   1, 299, 0, 1800]
  ],
  "ValvePrecursor": [7, 5, 6],
  "Name": ["iSE", "TDIC", "ED"],
  "TempC": [25, 25, 25]
}
```

Each row of `valveSequence` encodes: `[cycles, valve_number, prepump, dosen2, dosepump, dose, hold, prepurge, purge]`. A blank or `0` `cycles` value appends the valve row to the current sequence rather than starting a new one.

**Pressure record:**

```json
{"type":"pressure","payload":{"TimeElapsed":500,"CurrentCycle":1,"Pressure":145.2}}
```

### 2.2 Condensed Log (Intermediate)

After first processing, the application can write a condensed NDJSON file where every record is of type `data` and already carries the merged step context (`CurrentStep`). Re-loading this file skips the expensive merge pass and reduces startup time for re-analysis.

```json
{"type":"data","payload":{"TimeElapsed":500,"CurrentCycle":1,"CurrentStep":"seq1_7_dosepump","Pressure":145.2}}
```

### 2.3 CSV Recipe Sheet (Input)

A structured spreadsheet with two logical sections:

**Header section (rows 1–8):**

| Row | Column A | Column B | Columns C–J |
|-----|----------|----------|-------------|
| 1 | — | Username | — |
| 2 | "Info" | Experiment description | — |
| 3 | "Wait" | Wait time (s) | — |
| 4 | "EDR" | True/False | DID device IDs |
| 5 | "Valve/precursor" | "nan" (Chamber reserved) | Valve numbers |
| 6 | "Name" | "Chamber" | Valve display names |
| 7 | "Temperature (C)" | Chamber temp | Per-valve temps (°C) |

**Recipe section (from the "Cycles" marker row onward):**

```
Cycles  Valve  PrePump   N2Dose    PumpDose  Dose  Hold  PrePurge  Purge
1       7      0         15        0       0     0     0         10
5       5      4         0         0       300   0     0         300
        6      4         0         0       1     299   0         1800
```

An empty `Cycles` cell appends a valve row to the current sequence.

### 2.4 iSE Ellipsometer Data (Input)

A two-column CSV (time, thickness) with a two-row text header, optionally using quoted tab-delimited values. The parser extracts the thickness column by index. Time is in minutes since the iSE started.

The Analyze page also accepts pasted text (`parse_ise_table`): tab-, comma-, semicolon-, or space-separated time and thickness, or a single thickness column; title, header, blank lines, and trailing blank columns are ignored. Pasted data is saved in the package as `inputs\ise_pasted.csv`.

---

## 3. Module Reference

### 3.1 `data_parser.py`

Responsible for all file I/O against NDJSON logs.

**`read_header(path) → dict`**  
Reads only the first line and returns its `payload`. No full file scan required.

**`stream_pressure(path, wait_time, progress_cb) → (cycle_points, cycle_start_map)`**  
Iterates the file line by line, maintaining a rolling step-context buffer. Discards records where `TimeElapsed / 1000 < wait_time`. Returns:
- `cycle_points`: `{cycle_id: [(t_s, pressure_mTorr), ...]}`
- `cycle_start_map`: `{cycle_id: absolute_t0_s}` for relative timing

Calls `progress_cb(fraction)` every ~4 MB to drive the GUI progress bar.

**`condense_log(input_path, output_path, phase_lookup, temperature_samples, service_config_samples)`**  
Converts raw NDJSON into the condensed format, merging each `step` record's context into the following `pressure` record(s). All arguments beyond `input_path`/`output_path` are optional and independent, and the function is safe to call repeatedly on its own output (e.g. condense, then a later pass to bake in phase labels, then a later pass to bake in temperature data) — fields written by an earlier pass that aren't recomputed by a later pass are carried forward rather than dropped. `pipeline.py` relies on this re-entrant behavior to implement its staged workflow.

Condensed rows are flat objects with no per-row GUID (it stays in the header). Temperature is stored in its own rows, one each time a new temperature sample applies (every 15 s with the default sample interval, every telemetry sample if the interval is blank) and one at the start of each cycle; `meta` holds the connection details and zone names when they change.

```json
{"type":"temperature","TimeElapsed":"15000","CurrentCycle":"1","TemperatureZones":{"1":{"TemperatureC":35.0,"SetPointC":35.0}}}
{"type":"data","TimeElapsed":"15000","CurrentCycle":"1","CurrentStep":"seq1_TDIC_Dose","Pressure":"1265.960720"}
```

Older condensed files (fields nested in a `payload` string, temperature on every row) are still read, and are converted when rewritten. Use **Rebuild all from raw data** to shrink an existing package.

**`is_condensed_file(path) → bool`**  
Peeks at the first non-empty line; returns `True` if it has `"type":"data"`.

---

### 3.2 `pipeline.py`

Stateful, GUI-independent orchestration for the staged processing workflow. The Qt Analyze page builds a `ReactorPipeline` from validated form values and runs its methods in a worker thread; scripts and tests can also call it directly.

**`ProcessingOptions`** — a dataclass holding every user-adjustable knob (valve names, axis limits, grid settings, shift, wait time, leak-rate trim, condensed-JSON/temperature toggles, iSE thickness settings, animation FPS).

**`ReactorPipeline(raw_path, out_dir, seq_dict, options, sequence_note_fn, save_fn)`**

- **`condense(progress_cb, log_cb) → stats`** — Stage 1. Merges the raw file into a small working file (the conventional `_condensed.json` path, or a throwaway temp file when "Write condensed data JSON" is off) and caches the parsed `cycle_points`/`cycle_start_map`/baseline so every later stage reads the small working file instead of the original raw file.
- **`label_phases(log_cb)`** — Stage 2. Computes phase bins/names from the header valve sequence (fast, in-memory) and, when a condensed JSON artifact is being kept, bakes per-row phase labels into the working file.
- **`attach_temperature(progress_cb, log_cb) → stats | None`** — Stage 3 (optional). Bakes temperature and service-config metadata into the working file for plot summaries, exposure exports, and cycle summaries.
- **`attach_ise(progress_cb, log_cb) → dict`** — Stage 4 (optional). Reads thickness values and aligns them with cycles using the configured iSE valve and first cycle.
- **`load_working(path, ...)`** — Uses existing condensed data (such as a package's) as the working file without rewriting it.
- **`preview_cycle(cycle, progress_cb, log_cb) → Figure`** — Stage 5. Renders one cycle, always recomputing the phase structure from the live shift/valve-name options so tweaking those never requires re-running Condense. With loaded data it uses the same run-wide baseline and axis limits as the saved plots.
- **`generate_outputs(progress_cb, log_cb) → dict`** — Stage 6. Batch-renders every cycle PNG, the exposure CSV, the iSE thickness CSV, and the animation GIF.
- **`run_all(progress_cb, log_cb) → dict`** — Convenience method for scripts, chaining condense → label phases → optional temperature and iSE attachment → generate outputs.

Aligned iSE values can appear in plot and cycle summaries. `generate_outputs()` can also export the thickness values as a separate CSV.

### 3.2.1 `analysis_workflow.py` and `analysis_package.py`

`run_analysis(AnalysisRequest)` creates or updates a package. `plan_update(package, request)` reports which results are out of date, which were edited by hand, and whether a needed input is unavailable. Work is staged in a temporary folder and `manifest.json` is written last, so a failed run does not leave a partial new package. Hand-edited results are only overwritten after confirmation.

Setting the `cancel` event passed to `run_analysis` raises `OperationCancelled` at the next progress or log message. The last check is immediately before the package is modified, so cancelling leaves an existing package unchanged and removes a new one.

A package folder holds `manifest.json` (options, inputs, per-result checksums and fingerprints, history), `data\` (condensed data), `inputs\` (iSE CSV), `results\`, and `cold\` (compressed raw data, header text and temperature logs). Stored paths are relative, so the folder can be moved. `export_zip` writes a results-only or complete zip; `import_zip` rejects unsafe paths.

### 3.2.2 Sequence analysis and Figures

`sequence_analysis.py` builds one row per planned sequence from cycle summaries,
recipe timings and the cycle exposure CSV. Numeric exposure and temperature
columns include means, sample standard deviations and counts. The configurable
initial-cycle skip defaults to one. Within a sequence, iSE thickness is treated
as cumulative: differences between successive readings are attributed to a
precursor only when exactly one precursor was dosed in the interval. Missing
or ambiguous intervals are omitted, and skipped cycles cannot supply a
baseline. Full-cycle growth uses the last gate reading of consecutive complete
cycles.

The Figures page displays and exports the table, plots multiple selected
columns, and saves named figure definitions in `results/saved_figures.json`.
Definitions contain column choices, labels and the skip count rather than
pickled figures; reopening redraws them using current package results. The
definitions are included in both package zip export modes.

---

### 3.3 `sequence_utils.py`

Converts the raw valve-sequence array from the header into named, time-indexed phase bins.

**Phase slot order (fixed):**

```
Index:  0         1          2       3      4      5          6
Name:   prepump   dosepump   dosen2  dose   hold   prepurge   purge
```

**`convert_sequence(valve_sequence) → dict`**  
Parses the nested list from the header into a structured dict keyed by `"seq1"`, `"seq2"`, etc. Each key maps to a sub-dict containing `"cycles"` and one entry per valve.

**`apply_valve_names(seq_dict, name_map) → dict`**  
Renames valve keys from numeric (`"valve7"`) to display names (`"valveTDIC"`) using the user-supplied mapping from the GUI.

**`compute_phase_bins(seq_dict, shift) → dict`**  
For each sequence, iterates all valve timing rows and builds:
- `phase_bins`: sorted list of cumulative time breakpoints (seconds)
- `phase_names`: parallel list of label strings (e.g., `"seq1_7_dose"`)

Zero-valued slots are skipped. The `shift` parameter (GUI setting) adds a uniform offset to each breakpoint to account for systematic timing lag.

**`make_cycle_seq_map(seq_dict) → dict`**  
Returns `{cycle_id: "seqN"}` by accumulating the `cycles` count across sequences.

**`assign_phase(cycle_time_s, phase_bins, phase_names) → str | None`**  
Binary searches `phase_bins` for `cycle_time_s` and returns the associated phase name, or `None` if the time falls before the first bin.

**`build_phase_color_map(all_phase_names) → dict`**  
Generates a stable `{phase_name: (R, G, B, A)}` mapping. Colors are derived from a SHA-1 hash of the canonical phase name (with the `seqN_` prefix stripped), ensuring the same valve/phase combination receives the same color regardless of sequence number or the total number of phases present.

---

### 3.4 `plot_utils.py`

All matplotlib logic. Operates on the Agg backend (no display required) so plots can be saved from a background thread.

**`build_segments(cycle, cycle_points, cycle_start_map, seq_dict, cyc_seq_map, assign_phase_fn) → dict`**  
Walks the `(t, P)` pairs for one cycle and groups them by phase name. Adjacent points that straddle a phase boundary are duplicated into both segments to produce clean line joins with no gaps.

**`draw_cycle_figure(cycle, filename, segments, phase_color_map, xlim, ylim, seq_note) → Figure`**  
Renders a single `Figure` with:
- Phase-colored line segments, each with its own legend entry
- Gray line for unassigned (pre-first-bin) points
- Grid, axis labels, title
- Optional sequence note in a wrapped text box

**`save_cycle_figure(fig, cycle, out_dir)`**  
Saves as `cycle_NNNN.png` at 130 DPI.

**`compute_exposure_table(cycles, cycle_points, ...) → list[dict]`**  
For each cycle, integrates only the `dose` and `hold` phase points using the trapezoidal rule. Returns a list of row dicts, one per cycle per valve. See [Section 6.2](#62-exposure-integration) for the full algorithm.

**`build_animation(cycles, out_dir, fps, dpi) → str`**  
Stitches the saved cycle PNGs into an animated GIF using Pillow. Returns the output path.

---

### 3.5 `ise_utils.py`

**`parse_ise_thickness(ise_csv_path) → list[float]`**  
Reads iSE data, auto-detects quoted tab-delimited format, and returns the thickness column as a list of floats.

**`save_ise_thickness_csv(ise_csv_path, output_csv_path, blank_rows)`**  
Writes the thickness values to a single-column CSV, inserting `blank_rows` empty rows between each value (used for aligning with manual measurement logs).

**`gate_windows(cycles, cycle_start_map, phased_seq, cyc_seq_map, valve, shift)`**  
Returns the time window of every step of the iSE valve. For the alignment dialog, `ise_recipe_rows` in `pipeline.py` instead expands the planned recipe without reading the pressure data. The dialog lists valve rows with cycle and sequence information and shifts readings alongside them, in the same order processing assigns them; planned cycles can extend beyond an interrupted run.

---

### 3.6 Qt header editor and safety adapter

The Analyze page opens a modal Qt header editor for metadata, valve names, and sequence rows. For an open package, edits change only the packaged data and regenerate the affected results. For a run that is not yet packaged, a separate change-plan dialog lists the affected files, possible renames, and backup paths and requires explicit confirmation. Existing files are backed up before mutation and writes are staged. If an operation partially fails, the report identifies completed changes and backup paths for **manual** recovery; automatic rollback is not promised.

---

### 3.7 `convert_to_json.py`

**`load_table(path) → DataFrame`**

Reads a recipe CSV or Excel workbook with pandas, preserving recipe cells including blanks.

**`validate_recipe_sheet(df) → list[str]`**  
Checks structural requirements and returns a list of human-readable error strings. An empty list indicates a valid sheet. Checks include:
- Presence of the "Cycles" row marker
- Chamber valve slot reserved (`nan` in row 5, col B)
- "Chamber" literal in row 6, col B
- Numeric temperature in row 7, col B
- All recipe valve numbers declared in the header valve table
- No zero or NaN valve numbers in recipe rows

**`build_payload(df, valve_names, details) → dict`**  
Assembles the output JSON: a `"recipe"` array (list of string-encoded rows) and an `"experimentalDetails"` object containing metadata, valve declarations, and per-sequence notes.

**`build_output_filename_report(df) → str`**  
Formats a filename stem encoding the key experimental identifiers:  
`{username}_{EDR}{value}_{DID}{values}_{valve}{temp}_...`

---

### 3.8 `reactor_ui`

**`MainWindow`** — the Qt root window with Analyze, Recipe Editor, Plots & Animation, Settings, and Help pages.

**State management:**  
On startup, processing settings are read from `config_local.json` when present, otherwise from the tracked `config_default.json`. Reactor header filenames identify the configured reactor type, and valve names are saved separately for each reactor type when processing starts. Recipe edits are not saved as a persistent draft.

**Configurable parameters exposed in the GUI:**

| Parameter | Default | Effect |
|-----------|---------|--------|
| X-axis limit | `config_default.json` | Crop or expand time axis |
| Y-axis limit | `config_default.json` | Crop or expand pressure axis |
| Phase shift | `config_default.json` | Offset applied to all phase breakpoints |
| Wait time | `config_default.json` | Discard data before this elapsed time |
| Animation FPS | `config_default.json` | Frame rate of output GIF |
| Leak-rate trim | `config_default.json` | Seconds dropped from edge of hold phase for regression |
| iSE blank rows | `config_default.json` | Blank-row spacing in ellipsometer output CSV |

**Threading:**  
Each pipeline stage is dispatched to a `QThread` worker, which reports progress, log messages, results, and errors through Qt signals. Only one pipeline operation is active at a time.

---

## 4. Processing Pipeline — Reactor Plots

```
User opens an NDJSON file or a package, then clicks "Process" / "Update results"
        │
        │   analysis_workflow.run_analysis() drives the stages below on a
        │   staged copy and writes results into <run>_analysis\results\
        │
        ▼
data_parser.read_header()
  → valveSequence, Info, WaitTime, DID, etc.
        │
        ▼
sequence_utils.convert_sequence()
  → seq_dict: {seqN: {cycles, valve_N: [t0..t6]}}
        │
        ├── [optional] Qt header editor and confirmed change plan
        │     → backups and staged in-place correction
        │
        ▼
The workflow builds a pipeline.ReactorPipeline(raw_path, out_dir, seq_dict, options)
        │
        ▼
Stage 1  pipeline.condense()
  → merges raw NDJSON into a small working file (temp file, or the
    conventional _condensed.json path) via data_parser.condense_log();
    re-parses the small working file with data_parser.stream_pressure()
    and caches cycle_points / cycle_start_map / baseline
        │
        ▼
Stage 2  pipeline.label_phases()
  → sequence_utils.compute_phase_bins(seq_dict, shift) + make_cycle_seq_map()
    (fast, in-memory); optionally bakes phase labels into the working file
        │
        ▼ [optional]
Stage 3  pipeline.attach_temperature()
  → bakes temperature + service-config metadata into the working file
    for downstream summaries and exports
        │
        ├── [optional] Stage 4 -- align iSE thickness readings with cycles
        │
        ▼ [optional, any time after Stage 1]
Stage 5  pipeline.preview_cycle(cycle)
  → plot_utils.build_segments() + draw_cycle_figure() for one cycle,
    shown in an interactive Toplevel window
        │
        ▼
Stage 6  pipeline.generate_outputs()
  For each cycle:
    plot_utils.build_segments(...)      → {phase_name: [(t, P), ...]}
    plot_utils.draw_cycle_figure(...)   → matplotlib Figure
    plot_utils.save_cycle_figure(...)   → cycle_NNNN.png
        │
        ▼
  plot_utils.compute_exposure_table(all_cycles, ...)
    → list of per-cycle metric rows
        │
        ▼
  plot_utils.save_exposure_csv(rows, out_dir, stem)
    → {stem}_exposure.csv
        │
        ▼ [optional]
  ise_utils.save_ise_thickness_csv(...)
    → {stem}_thickness.csv
        │
        ▼
  plot_utils.build_animation(cycles, out_dir, fps, dpi)
  → {stem}_animation.gif
```

---

## 5. Processing Pipeline — Recipe Conversion

```
User selects CSV recipe sheet
        │
        ▼
convert_to_json.load_table(csv_path)
  → pandas DataFrame
        │
        ▼
convert_to_json.validate_recipe_sheet(df)
  → list of error strings (displayed in GUI; empty = valid)
        │
        ▼
convert_to_json.extract_header_details(df)
  → username, {Info, WaitTime, EDR, DID, ValvePrecursor, ...}
        │
        ▼
convert_to_json.build_payload(df, valve_names, details)
  → {"recipe": [...], "experimentalDetails": {...}}
        │
        ▼
convert_to_json.build_output_filename_report(df)
  → filename stem string
        │
        ▼
convert_to_json.save_payload(payload, output_path)
  → {filename}.json
```

---

## 6. Algorithms

### 6.1 Phase Binning

Given a valve-sequence table (each row: `[cycles, valve, t0, t1, t2, t3, t4, t5, t6]`), the phase-bin algorithm proceeds as follows:

1. Group rows into sequences by accumulating `cycles` counts. A row with `cycles == 0` extends the current sequence.
2. For each sequence, iterate every valve and every of its 7 phase-slot durations.
3. Skip any slot where the duration is zero.
4. For non-zero slots, advance a running cursor: `cursor += duration + shift`.
5. Record `(cursor, "{seqN}_{valve}_{phase_name}")` as a boundary.
6. Sort all boundaries by time to form `phase_bins` and `phase_names`.

At query time, `assign_phase(t)` calls `numpy.searchsorted(phase_bins, t)` for O(log n) lookup.

**Effect of the shift parameter:** A positive `shift` moves every phase boundary later in time, compensating for a known lag between the controller issuing a valve command and the pressure sensor responding. A negative shift moves boundaries earlier.

### 6.2 Exposure Integration

For each cycle, pressure points are labeled by phase. Only points in `dose` and `hold` slots contribute to the exposure calculation.

**Exposure (mTorr · s):**

$$E = \sum_{i=1}^{n} \frac{P_i + P_{i-1}}{2} \cdot (t_i - t_{i-1})$$

**Mean pressure (mTorr):**

$$\bar{P} = \frac{E}{\Delta t_\text{total}}$$

**Leak-rate detection:**  
When a valve's dose phase has effectively zero integrated exposure (i.e., the valve was never opened for dosing) but a hold phase is present, the chamber is likely measuring background leak. In this case, the algorithm:

1. Collects all `(t, P)` pairs in the hold phase.
2. Trims `leakrate_phase_reduction` seconds from both the leading and trailing edges.
3. Fits a least-squares line to the trimmed data.
4. Reports the slope as the leak rate in mTorr/s.

### 6.3 Phase Color Stability

To ensure that the same chemical process (e.g., TDIC dose) always renders in the same color regardless of where it appears in the sequence list:

1. Strip the sequence prefix from the phase name: `"seq3_7_dose"` → `"7_dose"`.
2. Compute `SHA1("7_dose")`.
3. Map the first three bytes of the digest to hue, saturation, and value in HSV space.
4. Convert HSV → RGB.

This guarantees that adding, removing, or reordering sequences never changes the color of an existing phase.

---

## 7. Output Files

Analysis outputs are written to the `results\` folder of the run's analysis package (`<run>_analysis` beside the data file unless the user chooses another location). The condensed file is stored in the package's `data\` folder.

| File | Format | Description |
|------|--------|-------------|
| `cycle_NNNN.png` | PNG (130 DPI) | Pressure vs. time for one cycle, phase-colored |
| `{stem}_exposure.csv` | CSV | Per-cycle exposure integrals and leak rates |
| `{stem}_condensed.json` | NDJSON | Merged/condensed version of raw log for fast re-runs |
| `{stem}_animation.gif` | GIF | Animated cycle sequence |
| `{filename}.json` | JSON | Recipe payload for reactor controller |
| `{stem}_thickness.csv` | CSV | Ellipsometer thickness column, optionally spaced |

### Exposure CSV Column Schema

For each declared valve `V`, the following columns appear:

| Column | Units | Description |
|--------|-------|-------------|
| `sequence` | — | Sequence label (seq1, seq2, …) |
| `V_nominal_dose` | s | Programmed dose duration |
| `V_nominal_hold` | s | Programmed hold duration |
| `V_nominal_duration` | s | Total programmed cycle duration |
| `V_exposure` | mTorr · s | Trapezoidal integral over dose + hold |
| `V_mean_pressure` | mTorr | Exposure / duration |
| `V_leak_rate` | mTorr/s | Least-squares slope (blank-dose cycles only) |

---

## 8. Installation and Launch

**First-time setup:**

```bat
setup.bat
```

Creates a `.venv` virtual environment in the project directory and installs all requirements.

**Subsequent launches:**

```bat
run_gui.bat
```

Uses `.venv` and starts the Qt application. Run `run_gui.bat --setup` to install or update dependencies explicitly. Alternatively, use the virtual environment directly:

```bat
.venv\Scripts\python.exe reactor_plotter.py
```

**Settings** are saved to the ignored local `config_local.json` when processing or saving Settings and restored on next launch. `setup.bat` copies the tracked `config_default.json` only if the local file is missing. Each processing run appends valve and run information to the ignored local `valve_name_log.jsonl`.

The recipe source sheet is never overwritten by export. Header correction of source files is an explicitly confirmed, backed-up operation. Analysis never modifies source files, and asks before overwriting a result that was edited by hand. See the [README](README.md) for the test command.

---

## 9. Dependencies

| Package | Minimum Version | Role |
|---------|-----------------|------|
| `matplotlib` | 3.8 | Figure rendering, Agg backend |
| `numpy` | 1.26 | Phase bin binary search, least-squares regression |
| `pandas` | 2.2 | CSV recipe sheet parsing |
| `Pillow` | 10.0 | GIF animation assembly |
| `openpyxl` | 3.1 | pandas optional Excel engine |
| `PySide6` | 6.7 | Qt Widgets interface and QtAgg preview |

Other standard-library modules support file handling, concurrency, and serialization.

---

*End of Whitepaper*
