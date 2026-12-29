# Reactor Pressure Data Analyzer

## Run on Windows

From the project directory, set up the virtual environment and dependencies:

```bat
setup.bat
run_gui.bat
```

For later launches, use `run_gui.bat`. To install or update dependencies
explicitly, use `run_gui.bat --setup`. The equivalent Python entry point is
`.venv\Scripts\python.exe reactor_plotter.py`.

The Recipe Editor keeps changes in memory and exports a separate controller
JSON; it does not overwrite the source CSV or workbook. Timing is a provisional
serial estimate, with wait time included separately in the predicted end time.
Header corrections list affected files and require confirmation and backups.

The interface uses solid, compact action buttons and color-coded sections:
blue for input/plot controls, green for temperature/valve data, purple for
recipe actions, and amber for file-ownership warnings.

## Analyze a run

The Analyze page is read top to bottom:

1. **Open** a raw data file, condensed file, analysis package folder, or
   package zip.
2. **Optional data:** choose temperature logs and/or an iSE thickness CSV,
   or use **Paste Data...** to paste the iSE output (time and thickness; blank
   columns and rows are ignored). Both may be left empty. **Align iSE Data...**
   lists gate-valve rows beside the readings. Change the first-reading position
   spinner to shift the readings and set the first cycle for a late iSE start.
   The table shows planned cycles, including any not reached in an interrupted
   run. Check the chosen cycle against what you know about the run.
3. **Options:** plot and analysis settings (collapsed by default).
4. **Process.** The button says what it will do, for example
   *Add iSE and update* or *Up to date*. **Cancel** stops at the next step: an
   existing package is left unchanged and a new one is not created. Once the
   final save has started it is finished.
5. **Results:** open the folder, preview cycles, or export a zip.

The results form an **analysis package**, by default `<run>_analysis` beside
the data file:

```
<run>_analysis\
  manifest.json   settings, provenance, checksums
  data\           condensed data used to redraw everything
  inputs\         iSE CSV
  results\        cycle PNGs, CSVs, animation
  cold\           compressed raw data and temperature logs
```

Reopen the folder (or its `manifest.json`) to view it, change options, or add
temperature or iSE data later; only the affected results are regenerated. The
original files are never modified. Raw data and logs in `cold\` are read only
when rebuilding or changing temperature settings. If you clear *Save raw data
and temperature logs inside the package*, those changes need the original
files again. **Export Zip** offers *Results only* or *Complete*.

## Run tests

In PowerShell, use the existing virtual environment:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

For application details and data formats, see [WHITEPAPER.md](WHITEPAPER.md).
