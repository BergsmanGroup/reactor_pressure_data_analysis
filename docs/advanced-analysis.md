# Advanced Analysis Tab — Design and As-Built Notes

Branch: `Analysis_Upgrade` · Status: **implemented** (approved proposal, updated as built) · Date: 2026-12-29

## 0. As-built summary

The design below was implemented as proposed, with these differences:

- **Module layout.** Core analysis, variable suggestion, series fits and sidecar persistence all live
  in `advanced_analysis.py`, with `analyze(run, settings)` as the entry point. `run` is the dictionary
  returned by `ReactorPipeline.compute_cycle_metrics`. Figures are in `advanced_plots.py` (13 figures,
  `build_figure(result, annotations, key, series, metric)`), and exports are in `advanced_export.py`
  (`export_advanced`). Function names in §6.3 are indicative only.
- **Threading.** *Compute Metrics* runs `compute_cycle_metrics` on the Analyze page's worker thread,
  through the new `AnalyzePage.run_operation`. `analyze()`, annotation edits, fits and figures are fast,
  so they run on the GUI thread. Changing a setting re-analyses immediately and keeps the user's
  sequence entries. *Export* runs on the worker.
- **Shared pipeline helper.** `ReactorPipeline._compute_exposure_rows` is shared by `generate_outputs`
  and `compute_cycle_metrics`, and the golden DID000141 test is unchanged. `compute_cycle_metrics`
  writes no PNG or GIF files.
- **Preconditions.** *Compute Metrics* requires a completed Condense whose wait time, limits and
  condensed-output settings still match the Analyze page. It uses the current Analyze-page valve names,
  iSE file, iSE valve, iSE first cycle and temperature options. A new Condense or Run All clears the
  result.
- **Sidecar.** `<stem>_advanced_analysis.json` is saved automatically, 0.8 s after any edit or setting
  change, and also on Export. It is restored on the next *Compute Metrics* for the same output
  directory. If the header recipe has changed, the saved entries are ignored and a note appears under
  Quality Checks.
- **Figures.** Lines break between sequences, excluded points are drawn hollow, and sequences are
  shaded and labelled. Fit curves and parameters are drawn for every series that has a fit model.
  The leak-rate figures use the *Metric* box to switch between leak rate and excess leak rate.
- **Help.** The Help page links to this document as *Advanced Analysis Guide*.
- **Load Saved Results (no Condense).** `saved_metrics.load_saved_cycle_metrics` rebuilds the
  `compute_cycle_metrics` dictionary from an earlier session, so a long run never has to be
  re-condensed. Select the `*_condensed.json` file on Analyze, set the output directory to the earlier
  cycle-plots folder, then choose *Load Saved Results*. The file is only read, never rewritten.
  - The recipe always comes from the header, combined with the current valve names and shift.
  - Cycles, start times, exposures, mean pressures and leak rates come from the `cycle_summary`
    rows that Generate Outputs / Run All appends when *Write condensed data JSON* is on. If those rows
    have no exposure fields, the loader falls back to `<stem>_exposure.csv`. Without any
    `cycle_summary` rows the loader stops and asks for Condense and Compute Metrics instead.
  - Temperature is read from the summaries' mean, SD and set point. If they are missing, it comes
    from the zone columns in `<stem>_exposure.csv`, then from `TemperatureZones` in the data rows.
  - iSE readings come from the currently selected iSE file. If none is selected, they come from
    `<stem>_thickness.csv` and both honour the current *iSE first cycle*. Otherwise the loader uses
    the thickness already mapped into the summaries, with the first cycle used at that time.
  - **Caveats.** Exposures and leak rates reflect the settings used when the outputs were generated
    (valve names, shift, wait time, leak-rate phase reduction). A warning is logged if the saved
    valve names do not match the current ones. A `cycle_summary` row only holds temperature and
    thickness if they were attached when it was written; otherwise `Temperature` is null and
    `ThicknessNm` entries are null, and those metrics stay empty unless another source above
    supplies them. Loaded results match a fresh *Compute Metrics* only when they draw on the same
    sources (for example the same iSE file). The thickness CSV has no timestamps, so
    `ISE_Interval_min` and the iSE-interval check are absent when it is used.

Known pipeline behaviour inherited by the analysis: `plot_utils.build_segments` appends the first point
of the next phase to each segment. With sparse sampling this biases the `_LR` hold regression slopes
low (in the synthetic test fixture, 4.12 instead of 6 mTorr/min). This was left unchanged because the
golden outputs depend on it.

## 1. Goal

Replace the manual Excel post-processing (e.g. `261221_TDIC_BAPMA_New_SatCurve_RecipeSheet(3).xlsx`,
cells N43 onward) with an **Advanced Analysis** page in the PySide6 GUI that:

1. Takes the recipe **only from the raw-data JSON header** (`valveSequence` + `experimentalDetails`),
   never from a user-supplied recipe sheet.
2. Uses the iSE thickness file and optional temperature data already selected on the Analyze page,
   including the existing *iSE first cycle* alignment (the "adjustment to the first iSE measurement").
3. Produces per-cycle arrays, per-sequence statistics, cross-sequence fits, quality checks, figures,
   and Excel/CSV exports.
4. Lets the user key in (or accept an auto-suggested) independent variable per sequence, grouped into
   series, so per-sequence results can be plotted against dose time, purge time, temperature, etc.

The design is written so the implementation can proceed end to end without further owner input; every
open choice has a stated default in §10.

## 2. Inputs already available in the code base

| Need | Existing source |
|---|---|
| Recipe structure per sequence | `sequence_utils.convert_sequence` → `AnalysisState.sequences`; `compute_phase_bins`, `make_cycle_seq_map` |
| Valve display names | `analysis_metadata.effective_valve_names` (header `ValvePrecursor`/`Name` + Analyze-page names) |
| Per-cycle exposure, mean pressure, leak rate | `plot_utils.compute_exposure_table` (keys `<valve>_exposure`, `<valve>_LR_leak_rate`, …) |
| Per-cycle temperature mean/stdev per zone | `pipeline._load_cycle_annotations` / `collect_temperature_by_cycle` |
| iSE readings aligned to iSE-valve occurrences | `ise_utils.map_ise_thickness_to_cycles` (half-cycle slots, honours `ise_first_cycle`) |
| One record per cycle combining the above | `ReactorPipeline.generate_cycle_summaries` |

Gap: these are only produced inside `generate_outputs()`, which also renders every PNG and the GIF.
The new page needs them without that cost (see §6.1).

## 3. Definitions

### 3.1 Valve roles (derived per sequence from the header recipe)

Each valve row in a sequence gets one role:

| Role | Rule |
|---|---|
| **iSE anchor** | Valve equals the Analyze-page *iSE valve* (default `Valve7`, the gate-valve N2 dose). Each occurrence is one iSE reading slot. |
| **Leak-rate hold** | Existing rule: `N2Dose = PumpDose = Dose = 0` and `Hold > 0` (the `_LR` rows). |
| **Precursor** | Any other non-iSE-valve row. Zero-dose rows are still precursors (the 0 s point of a saturation curve). |
| **Baseline leak rate** | A leak-rate hold whose valve has no precursor row in the sequence (e.g. valve 12 "LeakRate"). |

Precursors are named with the effective valve names, so A/B/C… become e.g. `TDIC`, `BAPMA`.

### 3.2 Attribution of iSE readings

Every iSE reading slot is attributed to the **last precursor row that precedes that iSE-anchor row**
in the sequence. For the TDIC/BAPMA recipe (`LeakRate, TDIC, TDIC_LR, GV, BAPMA, BAPMA_LR, GV`) slot 0
follows TDIC and slot 1 follows BAPMA. Any number of precursors/slots per cycle is supported. An
iSE slot with no preceding precursor is labelled `Unattributed` and excluded from half-cycle metrics.
Sequences with no iSE-anchor rows (conditioning blocks) receive pressure metrics only.

### 3.3 Per-cycle thickness arrays

With readings `T(k, j)` (cycle `k`, slot `j = 0…m−1`, in time order) and `T_prev` the reading immediately
before `T(k, j)` in the run:

- `Thickness_after_<P>(k)` = `T(k, j_P)`
- `HalfCycle_<P>(k)` = `T(k, j_P) − T_prev`
- `Layer(k)` = `T(k, m−1) − T(k−1, m−1)` (full-cycle thickness, "layer thickness")

### 3.4 Excluding the transient at the start of each sequence

Owner instruction: drop the first half-cycle and first full-layer values of every sequence, because
they span the previous sequence's conditions.

Setting **"Exclude leading half-cycles" = N** (default **1**):

- A per-cycle value is *excluded* if its difference spans any of the first N half-cycle steps of the
  sequence. With N = 1 that is exactly `HalfCycle_<first precursor>(k0)` and `Layer(k0)` — the two
  values that reference the previous sequence's last reading.
- The regression uses the sequence's readings starting at reading index `N − 1`. With N = 1 the
  regression uses only readings from inside the sequence, so nothing from the previous sequence
  enters the fit.
- N = 2 (for two precursors) reproduces the spreadsheet's "skip the first full cycle".

Excluded points stay in the tables (flag `Excluded=True`) and are drawn hollow in figures.

Separate setting **"Exclude leading cycles from pressure statistics"** (default **0**, matching the
spreadsheet, which averaged all 10 leak-rate/exposure cycles).

### 3.5 Growth per cycle by regression (primary metric)

Within each sequence, fit all included readings jointly with one common slope and a step offset per
iSE slot:

```
T(k, j) = b + GPC · k + o_j        (o_0 = 0)
```

- `GPC` (layer thickness per cycle) and its standard error come from the OLS covariance matrix.
- Half-cycle growth per precursor from the same fit: `h_j = o_j − o_{j−1}` for `j ≥ 1` and
  `h_0 = GPC − o_{m−1}`; standard errors by linear propagation of the covariance matrix. The
  per-precursor half-cycle values then add up exactly to GPC.
- With one reading per cycle (`m = 1`) this reduces to the ordinary slope of thickness vs cycle.
- Reported: GPC, SE, 95 % CI (t-distribution), R², residual SD, n readings, n cycles.

Note on the owner's observation: the mean of the per-cycle `Layer` values telescopes to
`(T_last − T_first) / n`, so it depends only on the two end readings. The regression slope uses
every reading, so the two estimates can differ. They agree whenever the readings lie on a straight
line, but they can also agree on non-linear data: with three evenly spaced readings the slope is
exactly `(T_last − T_first) / 2` whatever the middle reading is. In practice they are usually
close, but one noisy end reading moves the mean much more than the slope. Both are reported:

- **Layer mean ± SD** — SD describes cycle-to-cycle scatter (including about √2 × the iSE noise).
- **GPC ± SE** — SE describes how well the sequence's growth rate is known, and shrinks roughly as n^−1.5.

The SD is expected to be much larger than the SE, as observed. The regression GPC is the headline value.

### 3.6 Additional per-cycle metrics

| Metric | Definition |
|---|---|
| `<P>_Exposure`, `<P>_MeanPressure` | From `compute_exposure_table` (dose + hold integration) |
| `<P>_LeakRate` | From the precursor's `_LR` hold (mTorr/min) |
| `Baseline_LeakRate` | From baseline leak-rate rows in the same cycle |
| `<P>_ExcessLeakRate` | `<P>_LeakRate − Baseline_LeakRate` (outgassing attributable to the precursor) |
| `<P>_GrowthPerExposure` | `HalfCycle_<P> / <P>_Exposure` |
| `Zone<n>_TempMean/SD` | Existing per-cycle temperature aggregates |
| `ISE_Interval_min` | Time between consecutive iSE readings (when the iSE file has a time column) |
| Flags | `Excluded`, `MissingISE`, `Outlier`, `TempExcursion`, `FirstCycleOfSequence` |

### 3.7 Per-sequence summary

For each sequence: recipe description (valve rows and timings), cycle count, role map, the regression
results from §3.5, and for every per-cycle metric: n, mean, SD, SEM, CV %, plus drift (slope of the
metric vs cycle within the sequence) for Layer, exposure and leak rate. Sequences with an identical
recipe are grouped as `RepeatGroup`. Repeat groups give a between-sequence reproducibility figure (SD of
GPC across repeats vs pooled SE).

### 3.8 Independent variable and series (user-editable, auto-suggested)

Editable columns per sequence: **Include**, **Series**, **Variable**, **Value**, **Unit**, **Fit model**
(on the series).

Auto-suggestion:

1. Sequences are compared to their neighbours with the same row structure (same valve order).
2. A series is a maximal run of consecutive same-structure sequences that differ from the series' first
   sequence in at most one timing slot.
3. That slot becomes the variable, e.g. `TDIC Dose` with unit `s` and the slot value as Value.
4. Conditioning sequences (no iSE anchor) start a new series and are unchecked in Include.
5. A slot whose label contains *Dose* suggests the **Saturation** fit; one containing *Purge* suggests the
   **Exponential decay** fit; otherwise **None**.

If no single varying slot is found, Value defaults to the sequence number and Variable to `Sequence`.
All suggestions can be overwritten; **Auto-fill** re-runs the suggestion and **Clear** blanks the columns.

### 3.9 Cross-sequence fits (per series, ≥ 3 included points; ≥ 4 for 3-parameter models)

Implemented with NumPy only (no SciPy dependency). Uses separable least squares: a bounded 1-D search
on the nonlinear parameter, an exact linear solve for the rest, and SEs from the Jacobian at the
optimum.

| Model | Equation | Reported |
|---|---|---|
| Saturation | `y = y0 + A·(1 − exp(−x/x0))` | `y_sat = y0 + A`, `x0`, `x90 = x0·ln 10`, `x95 = x0·ln 20`, R² |
| Exponential decay | `y = c + a·exp(−x/τ)` | `c` (floor), `a`, `τ`, `x` where `y` is within 10 % of `c`, R² |
| Linear | `y = a + b·x` | `a`, `b`, R² |

The fit target defaults to GPC, and can be set to any per-sequence metric through the figure's y-axis
selector. Points are weighted equally (weighted fits are out of scope; see §11).

### 3.10 Quality checks (shown in a list and written to the export)

- Expected vs supplied iSE reading count (from recipe slots × cycles from the first iSE cycle).
- When the iSE file has time stamps: compare each iSE interval with the recipe-predicted interval
  between iSE-anchor rows. The first index where they disagree by more than 25 % is reported as a likely
  missing or extra reading.
- Outliers: |value − median| > 3.5 × 1.4826 × MAD within a sequence (Layer, half-cycles, leak rate,
  exposure).
- Temperature excursions: a zone's cycle mean more than 2 °C from the sequence median.
- Series with too few points for the selected fit model.
- Negative half-cycle growth (informational — ligand removal or mis-alignment).

## 4. User workflow

1. **Analyze** page (unchanged): load raw data, set valve names, iSE file + valve + first cycle,
   optional temperature source, run Condense (+ temperature/iSE attachment).
2. **Advanced Analysis** page → **Compute Metrics**. This runs a background worker that ensures the
   phases are labelled, computes exposures, leak rates, temperatures and iSE alignment **without
   rendering PNGs/GIF**, and builds the tables.
3. Review the **Sequence table**; accept or edit Series/Variable/Value/Unit/Include/Fit.
   Edits re-compute summaries and fits instantly (pure Python, no worker).
4. Browse **Figures** (selector + series filter), with a Matplotlib navigation toolbar.
5. **Export** → CSV, XLSX and PNG files in the output directory. User entries are saved to a sidecar JSON
   and restored automatically the next time the same run is analysed.

## 5. Page layout (`reactor_ui/pages/advanced_analysis_page.py`)

Follows the existing card/page-header styling and the compact-mode convention.

- **Header**: "Advanced Analysis — Per-cycle and per-sequence growth, exposure and leak-rate metrics."
- **Card "Inputs & Settings"**
  - Read-only summary of what the Analyze page supplies: source file, condense stage, iSE file + valve +
    first cycle, temperature on/off, output directory (with "change on Analyze" hint).
  - Exclude leading half-cycles (spin, default 1) · Exclude leading cycles from pressure statistics
    (spin, default 0) · Outlier threshold (MAD multiple, default 3.5).
  - Buttons: **Compute Metrics**, **Load Saved Results** (see §0), **Export**, **Open Output Directory**.
- **Card "Sequence Table"**: `QTableView` over a `SequenceSummaryModel`. Editable columns first, then
  read-only metrics; horizontal scroll. Buttons: **Auto-fill variables**, **Clear variables**,
  **Copy table** (TSV, pastes cleanly into Excel). Ctrl+C copies the selection.
- **Card "Cycle Table"** (collapsible): read-only `QTableView` of the per-cycle array, with copy support.
- **Card "Figures"**: figure combobox, series combobox ("All series" / each series), y-metric combobox
  where relevant, canvas + `NavigationToolbar2QT`.
- **Card "Quality Checks"**: list widget of warnings; empty state "No issues detected."

Long operations reuse `AnalyzePage`'s single worker thread (new public `run_operation(label, fn,
handler)`) so busy-state locking, logging, and close-protection stay consistent with the other pages.

## 6. Code changes

### 6.1 `pipeline.py`

- New `ReactorPipeline.compute_cycle_metrics(progress_cb, log_cb) -> list[dict]`. It runs
  `label_phases`, `_load_cycle_annotations`, `compute_exposure_table` + temperature columns and
  `generate_cycle_summaries`, and stores `exposure_rows`, `cycle_summaries`, `ise_thickness_by_cycle`.
- `generate_outputs` calls the shared helper for the exposure/temperature part so its output stays
  byte-identical (guarded by the existing `pipeline_did141` golden test).
- New read-only accessors used by the analysis module: `phased_seq`, `cyc_seq_map` (already
  attributes), plus `ise_reading_times` (minutes, or `None`).

### 6.2 `ise_utils.py`

- New `parse_ise_readings(path) -> list[tuple[float | None, float]]` returning `(time_min, thickness)`.
  `parse_ise_thickness` becomes a thin wrapper, so existing behaviour is unchanged.

### 6.3 New pure module `advanced_analysis.py` (no Qt, fully unit-tested)

- Dataclasses: `ValveRole`, `SequenceLayout`, `CycleMetrics`, `GrowthFit`, `MetricStats`,
  `SequenceSummary`, `SeriesFit`, `QualityIssue`, `AnalysisSettings`, `SequenceAnnotation`
  (user-editable fields), `AdvancedAnalysisResult`.
- Functions:
  - `build_sequence_layouts(phased_seq, valve_names, ise_valve)`
  - `build_cycle_metrics(cycle_summaries, exposure_rows, thickness_by_cycle, layouts, cyc_seq_map, settings, ise_times)`
  - `fit_sequence_growth(readings, slot_names, skip_half_cycles)`
  - `summarize_sequences(...)`, `detect_repeat_groups(...)`
  - `suggest_annotations(seq_dict, layouts, valve_names)`
  - `fit_series(x, y, model)` for the saturation, exponential-decay and linear models
  - `run_quality_checks(...)`
  - `analyze(pipeline_like, settings, annotations) -> AdvancedAnalysisResult` (single entry point)
  - `annotations_to_json` / `annotations_from_json`, with a recipe signature hash so stale entries are
    ignored (and reported) if the header recipe changes.

### 6.4 New module `advanced_plots.py`

Figure builders that return `matplotlib.figure.Figure` objects without using pyplot global state, so
they are safe on the GUI thread and in the export worker.

### 6.5 New module `advanced_export.py`

Writes, in the output directory:

- `<stem>_cycle_metrics.csv` (wide, one row per cycle)
- `<stem>_sequence_summary.csv`
- `<stem>_series_fits.csv`
- `<stem>_quality_checks.csv`
- `<stem>_advanced_analysis.xlsx` (sheets: Cycles, Sequences, Fits, Quality, Settings), via openpyxl,
  which is already a dependency
- `advanced_figures/<nn>_<figure>.png` for every figure, all series
- `<stem>_advanced_analysis.json` — settings + annotations (the sidecar that is reloaded)

### 6.6 Qt

- `reactor_ui/models/sequence_summary_model.py` — editable `QAbstractTableModel` with validation
  (Value must be numeric or blank; Unit/Series/Variable free text) and a `annotations_changed` signal.
- `reactor_ui/models/cycle_metrics_model.py` — read-only table model.
- `reactor_ui/pages/advanced_analysis_page.py` — as in §5.
- `reactor_ui/models/analysis_state.py` — adds `advanced_result`, cleared on `clear()` and whenever the
  source or header changes.
- `reactor_ui/main_window.py` — new nav entry `("advanced", "Advanced Analysis")` after
  "Plots & Animation" (compact label "Advanced"); included in compact-mode handling.
- `reactor_ui/pages/analyze_page.py` — public `run_operation(...)`; invalidate `advanced_result`
  when inputs that affect it change.
- `reactor_ui/pages/help_page.py` — short section describing the tab and the definitions in §3.

### 6.7 Documentation

README "Advanced Analysis" section; this proposal is updated to an as-built note when the work is done.

## 7. Figures

Per-cycle figures (x = global cycle; sequences shaded alternately and labelled with the series value;
excluded points drawn hollow):

1. **Thickness vs cycle** — every reading, coloured by the precursor it follows, with each sequence's
   regression line drawn over it.
2. **Half-cycle thickness vs cycle** — one series per precursor.
3. **Layer thickness vs cycle** — per-cycle `Layer`, with each sequence's GPC ± SE band.
4. **Exposure vs cycle** — per precursor.
5. **Leak rate vs cycle** — per precursor + baseline (excess leak rate as a toggle via y-metric).
6. **Temperature vs cycle** — per zone (when available).

Per-sequence figures (x = Value of the independent variable; falls back to sequence number; one marker
style per series; error bars = SE for regression values, SD for averages; fit curve + parameters in the
legend when a fit model is set):

7. **GPC vs variable**
8. **Half-cycle growth vs variable** — per precursor
9. **Exposure vs variable** — per precursor
10. **Leak rate vs variable** — per precursor (+ excess leak rate)
11. **Growth per exposure vs variable**
12. **GPC vs leak rate** — cross-plot to check whether leftover precursor contributes CVD-like growth
13. **Generic metric vs variable** — any summary column chosen in the y-metric box

## 8. Testing (stdlib `unittest`, offscreen Qt — matches the repository convention)

- `tests/test_advanced_analysis.py`
  - Role/attribution for 2- and 3-precursor recipes, conditioning blocks and zero-dose rows.
  - Synthetic readings with known GPC/half-cycles + noise: the regression recovers them, SE matches the
    analytic value, and half-cycles sum to GPC.
  - Transient exclusion: a large step at the sequence boundary does not change GPC when N = 1; N = 2
    drops the first full cycle.
  - Mean-of-Layer vs regression differ when an end reading is perturbed.
  - Variable suggestion on a recipe modelled on the TDIC/BAPMA sat-curve (two series + conditioning).
  - Fits recover known parameters for the saturation, exponential-decay and linear models; too few
    points gives a clear status instead of an exception.
  - Quality checks: count mismatch, interval mismatch, outliers.
  - Annotation JSON round-trip and stale-signature handling.
- `tests/test_ise_parsing` additions for `parse_ise_readings` with and without a time column.
- `tests/test_pipeline_baseline.py` keeps passing unchanged (guards the `generate_outputs` refactor),
  plus a test that `compute_cycle_metrics` writes no PNG/GIF and matches the `generate_outputs` exposure
  rows.
- `tests/test_qt_advanced_page.py`: page builds; Compute on the synthetic run fills both tables; editing
  Value updates the figure data; Export writes the expected files; the navigation entry exists; busy
  state disables the buttons.
- Full suite: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`.

## 9. Implementation order (each stage ends with the test suite green and a commit)

1. `ise_utils.parse_ise_readings` + `pipeline.compute_cycle_metrics` refactor (golden test unchanged).
2. `advanced_analysis.py` core: layouts, cycle metrics, regression, summaries, quality checks, tests.
3. Variable suggestion, series fits, annotation persistence, tests.
4. `advanced_plots.py` + `advanced_export.py`, tests.
5. Qt models + page + navigation + AnalyzePage hooks, Qt tests.
6. Help/README text, end-to-end check on the real sample data
   (`json details raw data.json` / `Example_iSE_data.csv`, if they form a consistent pair), cleanup.

## 10. Defaults chosen so implementation can proceed without check-ins

| Decision | Default |
|---|---|
| Transient exclusion for thickness | 1 half-cycle (drops first half-cycle + first Layer of each sequence); configurable |
| Transient exclusion for pressure metrics | 0 cycles; configurable |
| Headline growth metric | Regression GPC ± SE; Layer mean ± SD also reported |
| Half-cycle values in summary | From the joint regression (± SE); simple mean ± SD of per-cycle values also reported |
| Cycle table shape | Wide (one row per cycle), Excel-friendly |
| Fit implementation | NumPy only, no new dependencies |
| Independent variable | Auto-suggested, always user-editable, persisted in a sidecar JSON |
| Precursor naming | Effective valve names from the header + Analyze page; no separate naming UI |
| iSE alignment | Existing Analyze-page iSE valve + iSE first cycle; no duplicate inputs on the new page |
| Thickness units | nm, as written by iSE |
| Leak-rate units | mTorr/min (existing) |
| Exposure units | mTorr·s (existing integration) |
| Navigation position | After "Plots & Animation" |
| Existing outputs | Unchanged; Advanced Analysis only adds files |

## 11. Out of scope / known limitations

- Weighted fits and global multi-series fitting.
- Absolute-time alignment of iSE to the pressure log (the iSE time column is relative); time is used
  only for the interval QA check.
- If a valve has two separate `_LR` holds in one sequence, `compute_exposure_table` merges them under
  one key. The analysis inherits this and reports it as a quality issue.
- A zero-dose precursor row that keeps a nonzero Hold is classified as a leak-rate hold by the existing
  rule. This is reported as a quality issue rather than reclassified silently.
- Editing the recipe itself remains on the Recipe Editor page; the Advanced page never writes the header.
