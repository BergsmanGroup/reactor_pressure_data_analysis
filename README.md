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
Ordinary analysis also warns before overwriting existing condensed files or
outputs, but does not make header-correction backups.

The interface uses solid, compact action buttons and color-coded sections:
blue for input/plot controls, green for temperature/valve data, purple for
recipe actions, and amber for file-ownership warnings. Numeric fields stay
compact while file paths remain expandable. On the Analyze page, the
Processing panel sits in the right column below Analysis and Plot Options;
its Run All action has checkboxes to attach temperature and iSE data. The
log spans the full page width below both columns and stays in view while
the columns scroll. Processing behavior and confirmation safeguards are
unchanged.

## Advanced Analysis

The **Advanced Analysis** page turns a condensed run and its iSE thickness file
into per-cycle and per-sequence growth, exposure and leak-rate metrics. It
takes the recipe from the raw-data JSON header only.

1. On **Analyze**, load the raw data. Set the valve names, the iSE file, the
   iSE valve and first cycle, and the temperature options as usual. Then run
   **Condense**.
2. On **Advanced Analysis**, choose **Compute Metrics**. No plots are rendered
   at this step.
3. Review the **Sequence Table**. Include, Series, Variable, Value, Unit and
   Fit are suggested from the header recipe, and you can edit them. Value is
   the independent variable used for the per-sequence figures and the
   saturation, exponential-decay or linear fits.
4. Choose **Export**. It writes the cycle, sequence, fit and quality CSV files,
   an `_advanced_analysis.xlsx` workbook, and PNG files in
   `advanced_figures/`. Your sequence entries are saved in
   `<stem>_advanced_analysis.json` and restored the next time you compute.

To continue from an earlier session without re-condensing, open the
`*_condensed.json` file on **Analyze**. Point the output directory at the
earlier cycle-plots folder, which holds `<stem>_exposure.csv` and
`<stem>_thickness.csv`. Then choose **Load Saved Results** on Advanced
Analysis.

This works when that session ran **Run All** or **Generate Outputs** with
**Write condensed data JSON** on. Those steps store per-cycle exposure, leak
rate, temperature and mapped thickness in the condensed file. Saved exposures
reflect the settings used at the time.

Growth per cycle (GPC) is the regression slope of thickness against cycle
within each sequence. The first N half-cycles of each sequence (default 1) are
left out, because they span the previous sequence's conditions. See
[docs/advanced-analysis.md](docs/advanced-analysis.md) for the definitions.

## Run tests

In PowerShell, use the existing virtual environment:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

For application details and data formats, see [WHITEPAPER.md](WHITEPAPER.md).
