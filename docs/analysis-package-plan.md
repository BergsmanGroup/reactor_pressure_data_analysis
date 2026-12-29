# Analysis Package: Implementation Plan

Status: **implemented** with the §9 defaults · Date: 2026-12-29 · Base: commit `95b40fc` ("pre analysis upgrade")

Differences from this proposal:

- The iSE reading count against the expected count is shown after processing, not before.
- Temperature coverage of the run is not shown before processing; logs that do not overlap the run
  are reported and ignored during processing.
- Not yet verified on a real run (step 5 of §8), and the `DID000141` golden test is still missing
  its fixture.

## 1. Goal

Processing a run produces one self-contained **analysis package** that can be reopened, viewed,
edited, and extended with temperature or iSE data later. The package replaces the current Analyze
workflow (loose condensed file beside the raw data, plus a `cycle_plots_*` folder) without adding
steps.

Acceptance criteria:

1. Common case is **Open → Process**. No separate save step.
2. Temperature and iSE are optional. Their absence is shown as a normal state, not an error.
3. Either can be added later without the raw data file.
4. A package opens and previews on another computer with no access to the original paths.
5. Raw data and logs are stored in the package but never read during normal viewing.
6. Original source files are never modified.

Out of scope: the advanced analysis redo (GPC, fits, series). It should later read the package and
write under `results\`, so nothing here should block that.

## 2. Package format

A **folder**, not a single zip. Editing a zip means rewriting it, including the cold data; a folder
lets each update touch only what changed. A zip is offered for sharing only (§7).

```text
<run stem>_analysis\
  manifest.json                    settings, provenance, status, checksums
  data\<run stem>_condensed.json   header + pressure rows (+ temperature once attached)
  inputs\<ise file>.csv            small, kept uncompressed
  results\                         cycle_0001.png ..., <stem>_exposure.csv,
                                   <stem>_thickness.csv, <stem>_animation.gif
  cold\raw.zip                     raw reactor data, header text
  cold\temperature_<n>.zip         temperature/service logs (added whenever supplied)
```

- File names keep the run stem. Output names, reactor detection and timestamp parsing depend on it.
- `results\` stays flat, matching what `ReactorPipeline.generate_outputs` already writes.
- Cold archives are written once and never rewritten. Adding logs adds a new archive.
- Paths in the manifest are relative. Original absolute paths are recorded as provenance only.

### 2.1 Manifest

| Key | Content |
|---|---|
| `format`, `format_version`, `app_commit` | Identification and future migration |
| `run` | Stem, reactor type, GUID, start time |
| `options` | Validated processing values (from `ProcessingSnapshot`), no absolute paths |
| `valve_names`, `zone_names`, `zone_selection` | So reopening does not depend on local config or on the logs |
| `inputs` | Per input: status, original path, size, SHA-256, location in package |
| `results` | Per file: SHA-256 and the fingerprint of the inputs/options that produced it |
| `history` | Timestamped actions (created, iSE added, header edited, ...) |

Written last, via temporary file and `os.replace`. An interrupted run therefore leaves results marked
out of date rather than silently wrong.

## 3. User workflow (replaces the Analyze page layout)

The page reads top to bottom as numbered steps. Each data row shows a status chip:
`Missing` · `Not provided` · `Ready` · `In package` · `Out of date`.

### Step 1: Open (required)

One **Open** button accepts a raw data file, a condensed file, or a package (`manifest.json`, or its
folder). Loading is automatic:

| Item | How it is located | If it fails |
|---|---|---|
| Header and `valveSequence` | First line of the data file | Block processing; offer View/Edit Header or Use Header Text |
| Reactor type | Filename | Block; point to Settings |
| Header text file | Existing `predicted_header_text_path` | Optional; Browse |
| Package location | Beside today's default output folder | Browse |
| Existing package for this run | Look at the package location | Offer **Open existing** (default) or **Rebuild** |
| Valve names | Header, then saved names per reactor | Editable fields |

### Step 2: Optional data

Both rows may stay empty. One line of helper text says: *"You can add this later by reopening the
package."*

| Item | How it is located | Check shown before processing |
|---|---|---|
| Temperature logs | Remembered directory, pre-filled; else Browse directory or files | Zones found; fraction of the run's time window covered |
| iSE thickness CSV | Browse, starting in the last-used iSE folder | Reading count against the count expected from the recipe |

- Providing a source turns it on. This removes the three current temperature/iSE checkboxes.
- A temperature source that does not overlap the run is reported and ignored, not attached.
- A short iSE file is allowed; missing readings stay blank (current `None` behaviour).
- Zone detection runs automatically, as it does now on Browse. Thorough scan stays as a link.
- iSE valve and first cycle appear only once an iSE file is chosen.

### Step 3: Options

Today's plot and analysis options, collapsed by default, pre-filled from the last run.
"Write condensed data JSON" is removed: a package always contains the data.

### Step 4: Process

One primary button whose label states what it will do:

| State | Button | Work done |
|---|---|---|
| New run | **Process** | Everything available |
| Package open, data added | **Add iSE and update** / **Add temperature and update** | Only affected stages (§4) |
| Package open, settings changed | **Update results** | Only affected stages |
| Package open, nothing changed | **Up to date** (disabled) | Nothing |

The numbered stage buttons are removed; the dependency check replaces them. **Rebuild all** stays
available in a secondary menu.

### Step 5: Results

Summary line (cycles, what is and is not included), plus **Open package folder**, **Preview cycles**
(Plots page), and **Export zip**.

## 4. What each change recomputes

| Change | Relabel data | PNGs | Exposure CSV | Thickness CSV | GIF | Cycle summaries |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| Add/replace iSE, iSE valve, first cycle | | yes | | yes | | yes |
| Thickness blank rows | | | | yes | | |
| Add/replace temperature, zones, interval | | yes | yes | | | yes |
| Plotted temperature zones, grid | | yes | | | | |
| Axis limits | | yes | | | yes | |
| FPS | | | | | yes | |
| LeakRate phase reduction | | | yes | | | yes |
| Valve names, header, phase shift, wait time | yes | yes | yes | yes | yes | yes |

Before implementing, confirm each row against `pipeline.py` with a test that compares an incremental
update with a full rebuild. That comparison is the main correctness guard.

## 5. Code changes

### 5.1 New `analysis_package.py` (no Qt)

`create`, `open`, `verify`, `add_input`, `stale_stages(manifest, options)`, `record_results`,
`export_zip`, `import_zip`. Raw data and logs are streamed into the archives, never loaded whole.

### 5.2 `pipeline.py` / `data_parser.py`

- `ReactorPipeline.load_working(path)`: load existing condensed data without rewriting it.
  `condense()` currently rewrites a condensed input in place, so it cannot be used to open.
- `update(stages)`: run only the listed stages. `generate_outputs` is split into per-artifact methods
  and still calls all of them, so its output is unchanged.
- Replacing temperature must first strip existing `TemperatureZones`. `condense_log` keeps old values
  on rows the new logs do not cover.
- `_phase_bake_signature` covers only shift and valve names; include the sequence structure so a
  header edit relabels.
- `_load_cycle_annotations` prefers cached iSE values; clear the cache when iSE inputs change.
- Zone names come from the manifest when the logs are not present.
- Ensure the packaged header has `startTime` at creation, so temperature can be attached later.

### 5.3 Temperature logs: what goes into cold storage

Only the files overlapping the run window, plus the most recent earlier file holding a service-config
record (zone names and setpoints can predate the run). If that cannot be determined reliably, copy
every selected file.

### 5.4 Qt

- `analyze_page.py`: rebuild as the stepped layout. It is already over 1400 lines, so move each step
  into its own widget under `reactor_ui\widgets\analyze\`. Keep the worker thread, busy locking,
  close protection and log.
- `analysis_state.py`: hold the open package and per-input status.
- `plots_page.py`: preview works as soon as a package opens; Generate becomes the same Update action.
- `header_editor_dialog.py`: in package mode, edits apply to the packaged data only. The original
  header stays in `cold\raw.zip`. The existing edit-source-files flow remains for runs not yet packaged.
- `help_page.py`, `README.md`, `WHITEPAPER.md`: describe the new workflow.

## 6. Safety and edge cases

- Opening a package never changes `config_local.json`; processing one does not overwrite the saved
  defaults used for new runs.
- Keep the existing check that outputs do not alias protected inputs.
- Results are generated in a staging folder, then moved in. A file locked by Excel is reported and
  left marked out of date.
- A result edited by hand (checksum mismatch) triggers a warning before it is overwritten.
- Data and inputs are checksum-verified on open; cold archives only when used.
- A newer `format_version` opens read-only.
- Rebuild from raw extracts `cold\raw.zip` to a temporary folder and deletes it afterwards.
- Missing cold data (results-only zip) disables Rebuild and log-dependent changes, with the reason.

## 7. Sharing

**Export zip** offers *Results only* (default) or *Complete* (with `cold\`). Opening a zip extracts it
to a chosen folder and opens that package.

## 8. Implementation order

Each phase ends with tests passing and a commit.

1. `analysis_package.py`: format, manifest, create/open/verify, cold archives. Unit tests.
2. Pipeline: `load_working`, stage splitting, the fixes in §5.2. Incremental-equals-rebuild tests,
   including "process without iSE/temperature, add later" equals "process with both".
3. Analyze page: Open, checklist, Process. The old controls are removed in the same phase.
4. Plots page, header editing in package mode, zip export/import.
5. Docs, then an end-to-end check on a real run, including reopening from a different folder.

Test command: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`
(set `QT_QPA_PLATFORM=offscreen`).

Before phase 1: the `DID000141` fixture folder is absent, so one golden pipeline test and two recipe
tests currently fail. Restore it; phase 2 needs that golden test to protect existing outputs.

## 9. Decisions for the owner (default used unless changed)

| # | Question | Default |
|---|---|---|
| 1 | Folder package with optional zip export, rather than one zip file? | Folder |
| 2 | Include raw data and temperature logs in every package? | Yes, with a checkbox to skip |
| 3 | Stop writing `_condensed.json` beside the raw file? Anything else that reads it would break. | Stop |
| 4 | Remove the individual stage buttons? | Remove |
| 5 | Package folder name and location | `<run stem>_analysis` beside today's `cycle_plots_*` default |
| 6 | Is there a naming or folder convention for iSE files that would allow auto-locating them? | None assumed |
| 7 | Does "edit" need free-text run notes stored in the package? | No |
