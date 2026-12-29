"""
analysis_workflow.py
--------------------
Create, update, and rebuild analysis packages with ``ReactorPipeline``.

Every run works on staging copies inside the package and only then replaces
the packaged files, so a failure leaves the previous results intact. Only the
artifacts whose inputs changed are regenerated.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from analysis_metadata import parse_experimental_details, sequence_note_text
from analysis_package import (
    AnalysisPackage,
    PackageError,
    copy_file,
    extract_archive,
    fingerprint,
    is_package_path,
    output_stem,
    sha256_file,
    write_archive,
)
from data_parser import (
    _header_start_timestamp,
    _parse_payload,
    _tail_temperature_samples,
    _temperature_record,
    _temperature_source_paths,
    collect_temperature_by_cycle,
    detect_temperature_zones_fast,
    is_condensed_file,
    load_service_config_data,
    read_header,
    temperature_zones,
)
from ise_utils import parse_ise_thickness
from pipeline import ProcessingOptions, ReactorPipeline
from sequence_utils import convert_sequence

_CONFIG_SUFFIX = "_service_config_log.jsonl"
_WINDOW_MARGIN_S = 600.0


class OperationCancelled(BaseException):
    """The user cancelled a run. Not an ``Exception``, so error handlers pass it on."""


@dataclass
class AnalysisRequest:
    package_dir: Path
    options: ProcessingOptions            # plot and processing settings
    form: dict = field(default_factory=dict)  # form values restored on reopen
    reactor: str = ""
    source: Path | None = None            # log to (re)build from
    temperature_source: str | list[str] | None = None  # temperature logs to add
    ise_path: str = ""                    # iSE export to add
    ise_pasted: bool = False              # ise_path holds pasted data, not a user file
    include_cold: bool = True
    header: dict | None = None            # corrected header
    rebuild: bool = False
    overwrite_edited: bool = False


def _noop(_value) -> None:
    pass


def _span(progress: Callable | None, low: float, high: float):
    if progress is None:
        return None
    return lambda value: progress(low + (high - low) * value / 100.0)


def sequences_for(header: dict) -> dict:
    sequence = header.get("valveSequence")
    if not isinstance(sequence, list) or not sequence:
        raise PackageError("The data header has no valveSequence; correct the header first.")
    try:
        return convert_sequence(sequence)
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise PackageError(f"The header sequence cannot be processed: {exc}") from exc


def _note_function(header: dict):
    details = parse_experimental_details(header.get("experimentalDetails", ""))
    return lambda key, phased: sequence_note_text(key, phased, details)


def rewrite_header(path: str | Path, payload: dict) -> None:
    """Replace the header line, keeping the run's recorded startTime and GUID."""
    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix=f"{path.stem}.", suffix=".tmp", dir=path.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        with path.open(encoding="utf-8") as source, temporary.open("w", encoding="utf-8") as target:
            first = json.loads(source.readline())
            if first.get("type") != "header":
                raise PackageError("The data file does not start with a header.")
            old = _parse_payload(first.get("payload", {}))
            updated = dict(payload)
            for key in ("startTime", "GUID"):
                if old.get(key):
                    updated[key] = old[key]
            first["payload"] = updated
            target.write(json.dumps(first, ensure_ascii=False, separators=(",", ":")) + "\n")
            shutil.copyfileobj(source, target)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def zone_names_in_data(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if '"zone_names"' not in line:
                continue
            try:
                meta = json.loads(line).get("meta")
                names = meta["temperature"]["zone_names"]
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if names:
                return {str(key): value for key, value in names.items()}
    return {}


def data_zones(path: str | Path) -> list[str]:
    """Temperature zones present in condensed data."""
    return temperature_zones([(0, bucket) for bucket in collect_temperature_by_cycle(path).values()])


def _first_timestamp(path: Path) -> float | None:
    with path.open(encoding="utf-8", errors="ignore") as handle:
        for index, line in enumerate(handle):
            try:
                record = _temperature_record(json.loads(line))
            except (ValueError, TypeError):
                record = None
            if record:
                return record[0]
            if index > 200:
                break
    return None


def select_temperature_files(
    source: str | list[str], window: tuple[float, float] | None,
) -> list[tuple[Path, str]]:
    """Return ``(path, archive name)`` for the logs relevant to this run."""
    paths = _temperature_source_paths(source)
    if not isinstance(source, (list, tuple)) and Path(source).is_dir():
        root = Path(source)
        paths = [path for path in paths if not path.name.endswith(_CONFIG_SUFFIX)
                 or path.parent == root]
    selected = []
    for path in paths:
        if window and not path.name.endswith(_CONFIG_SUFFIX):
            first = _first_timestamp(path)
            tail = _tail_temperature_samples(path)
            if first is not None and tail:
                if tail[-1][0] < window[0] - _WINDOW_MARGIN_S or first > window[1] + _WINDOW_MARGIN_S:
                    continue
        selected.append(path)
    names: set[str] = set()
    result = []
    for index, path in enumerate(selected):
        name = path.name if path.name not in names else f"{index}_{path.name}"
        names.add(name)
        result.append((path, name))
    return result


def _run_window(header: dict, pipeline: ReactorPipeline) -> tuple[float, float] | None:
    start = _header_start_timestamp(header)
    if start is None:
        return None
    end = max((t for points in pipeline.cycle_points.values() for t, _ in points), default=0.0)
    return start, start + end


def _ise_count(pipeline: ReactorPipeline) -> int:
    """Number of readings the recipe expects from the selected iSE valve."""
    valve = pipeline._resolved_ise_valve()
    total = 0
    for cycle in pipeline.cycle_points:
        if cycle < int(pipeline.options.ise_first_cycle):
            continue
        rows = pipeline.phased_seq.get(pipeline.cyc_seq_map.get(cycle), {}).get("valve_rows", [])
        total += sum(1 for number, _ in rows if str(number) == valve)
    return total


def _dependencies(manifest: dict, header: dict, options: ProcessingOptions) -> dict:
    """Fingerprint of everything each artifact is computed from."""
    inputs = manifest["inputs"]
    common = [
        manifest["run"].get("data_id"),
        header.get("valveSequence"),
        header.get("experimentalDetails"),
        {str(key): value for key, value in options.valve_names.items()},
        options.shift,
        options.wait_time,
    ]
    temperature = inputs.get("temperature", {})
    temp = (
        [temperature.get("id"), temperature.get("zones_selected"), temperature.get("interval"),
         _selected(options)]
        if temperature.get("status") in ("attached", "in data") else None
    )
    ise = inputs.get("ise", {})
    ise_key = (
        [ise.get("sha256"), options.ise_valve, options.ise_first_cycle]
        if ise.get("status") == "attached" else None
    )
    plots = [
        common, options.xlim, options.ylim, options.grid_x, options.grid_y,
        options.grid_x_spacing, options.grid_y_spacing, temp,
        options.plot_temperature_zones, ise_key, manifest.get("zone_names"),
    ]
    values = {
        "labels": common,
        "plots": plots,
        "exposure": [common, options.leakrate_phase_reduction, temp],
        "animation": [plots, int(options.fps)],
        "summaries": [common, options.leakrate_phase_reduction, temp, ise_key,
                      manifest.get("zone_names")],
    }
    if ise_key:
        values["thickness"] = [ise.get("sha256"), options.thickness_blank_rows]
    return {key: fingerprint(value) for key, value in values.items()}


def _selected(options: ProcessingOptions) -> list | None:
    return sorted(options.selected_temperature_zones) if options.selected_temperature_zones else None


def _temperature_reattach_needed(manifest: dict, options: ProcessingOptions) -> bool:
    entry = manifest["inputs"].get("temperature", {})
    return entry.get("status") == "attached" and (
        entry.get("zones_selected") != _selected(options)
        or entry.get("interval") != options.temperature_sample_interval_s
    )


def plan_update(package: AnalysisPackage, request: AnalysisRequest) -> dict:
    """Describe what ``run_analysis`` would do for an existing package."""
    manifest = json.loads(json.dumps(package.manifest))
    header = request.header or read_header(package.data_path)
    options = replace(request.options,
                      selected_temperature_zones=_selected(request.options))
    adding = []
    if request.ise_path:
        path = Path(request.ise_path)
        if path.is_file() and sha256_file(path) != manifest["inputs"].get("ise", {}).get("sha256"):
            manifest["inputs"]["ise"] = {"status": "attached", "sha256": sha256_file(path)}
            adding.append("iSE")
    if request.temperature_source:
        adding.append("temperature")
        manifest["inputs"]["temperature"] = {"status": "attached", "id": "pending"}
    reattach = not request.temperature_source and _temperature_reattach_needed(manifest, options)
    if reattach:
        manifest["inputs"]["temperature"]["zones_selected"] = _selected(options)
        manifest["inputs"]["temperature"]["interval"] = options.temperature_sample_interval_s
    wanted = _dependencies(manifest, header, options)
    wanted.pop("labels")
    stale = sorted(
        key for key, value in wanted.items()
        if package.manifest["fingerprints"].get(key) != value or package.missing_results(key)
    )
    if len(adding) > 1:
        label = "Add data and update"
    elif adding:
        label = f"Add {adding[0]} and update"
    elif stale or request.header:
        label = "Update results"
    else:
        label = "Up to date"
    blocked = ""
    if package.read_only:
        blocked = "This package was made by a newer version and is read-only."
    elif reattach and not package.has_temperature_archive():
        blocked = ("The temperature logs were not saved in this package; select them again "
                   "to change zones or the sample interval.")
    return {
        "label": label,
        "stale": stale,
        "edited": package.edited_results(stale),
        "blocked": blocked,
    }


class _Run:
    def __init__(self, request: AnalysisRequest, progress, log, cancel=None) -> None:
        self.request = request
        self._progress = progress
        self._log = log
        self.cancel = cancel
        self.root = Path(request.package_dir).resolve()
        self.warnings: list[str] = []
        self.failed: list[str] = []
        self.superseded: list[Path] = []
        self.pending_moves: list[tuple[Path, Path]] = []

    def checkpoint(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise OperationCancelled()

    # Every progress or log message is also a chance to stop.
    def progress(self, percent: float) -> None:
        self.checkpoint()
        if self._progress:
            self._progress(percent)

    def log(self, message: str) -> None:
        self.checkpoint()
        self._log(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        self.log(f"WARNING: {message}")

    # -- setup -------------------------------------------------------------

    def open_package(self) -> None:
        request = self.request
        if is_package_path(self.root):
            self.package = AnalysisPackage.open(self.root)
            self.is_new = False
            if self.package.read_only:
                raise PackageError("This package was made by a newer version and is read-only.")
            return
        if request.source is None:
            raise PackageError(f"No analysis package found at {self.root}")
        if self.root.exists() and any(self.root.iterdir()):
            raise PackageError(f"Choose an empty or new folder for the package: {self.root}")
        header = read_header(request.source)
        self.package = AnalysisPackage.new(self.root, {
            "stem": output_stem(request.source),
            "source_name": Path(request.source).name,
            "reactor": request.reactor,
            "GUID": header.get("GUID", ""),
            "startTime": header.get("startTime", ""),
        })
        self.is_new = True

    def build_source(self) -> Path | None:
        """The log to condense from, or None to reuse the packaged data."""
        request, package = self.request, self.package
        if request.source is not None:
            source = Path(request.source).resolve()
            if not source.is_file():
                raise PackageError(f"Data file does not exist: {source}")
            if not self.is_new:
                header = read_header(source)
                recorded = package.manifest["run"].get("GUID")
                if recorded and header.get("GUID") and header["GUID"] != recorded:
                    raise PackageError("The data file belongs to a different run than this package.")
            return source
        if not request.rebuild and package.data_path.is_file():
            return None
        raw = package.input("raw")
        if package.has_raw():
            self.log("Restoring the raw log from cold storage...")
            extracted = extract_archive(
                package.resolve(raw["archive"]),
                [{"name": raw["member"], "sha256": raw["sha256"]}],
                self.staging / "raw",
            )
            return extracted[0]
        original = Path(raw.get("original_path") or "")
        if raw.get("sha256") and original.is_file() and sha256_file(original) == raw["sha256"]:
            return original
        raise PackageError("The raw log is not stored in this package; select it to rebuild.")

    def archive_raw(self, source: Path) -> None:
        manifest = self.package.manifest
        if is_condensed_file(source):
            manifest["run"].setdefault("data_id", sha256_file(source))
            return
        if self.request.source is None:
            return
        self.log("Saving the raw log to cold storage..." if self.request.include_cold
                 else "Recording the raw log checksum...")
        previous = self.package.input("raw")
        if self.request.include_cold:
            staged = self.staging / "raw.zip"
            member = write_archive([(source, source.name)], staged)[0]
            entry = {"status": "archived", "archive": "cold/raw.zip", "member": member["name"],
                     "size": member["size"], "sha256": member["sha256"]}
            self.pending_moves.append((staged, self.root / "cold" / "raw.zip"))
        else:
            entry = {"status": "referenced", "size": source.stat().st_size,
                     "sha256": sha256_file(source)}
            if previous.get("archive") and previous.get("sha256") == entry["sha256"]:
                entry = previous
        entry["original_path"] = str(source)
        manifest["inputs"]["raw"] = entry
        manifest["run"]["data_id"] = entry["sha256"]

    # -- temperature -------------------------------------------------------

    def attach(self, files: list[Path]) -> int:
        """Attach temperature on a copy; keep it only if any row matched."""
        pipeline = self.pipeline
        data = pipeline.working_path
        trial = self.staging / "trial_condensed.json"
        shutil.copyfile(data, trial)
        pipeline.working_path = trial
        pipeline.options = replace(
            pipeline.options, add_temperature=True,
            temperature_source=[str(path) for path in files],
        )
        try:
            stats = pipeline.attach_temperature(progress_cb=_span(self.progress, 35, 45),
                                                log_cb=self.log) if files else None
        finally:
            pipeline.working_path = data
        attached = (stats or {}).get("temperature_rows_attached", 0)
        if attached:
            os.replace(trial, data)
        else:
            trial.unlink(missing_ok=True)
        return attached

    def add_temperature(self, header: dict) -> None:
        source = self.request.temperature_source
        entry = self.package.input("temperature")
        options = self.pipeline.options
        files = select_temperature_files(source, _run_window(header, self.pipeline))
        config = load_service_config_data([str(path) for path, _ in files]) if files else []
        names = config[-1][1].get("zone_names", {}) if config else {}
        previous_names = self.package.manifest["zone_names"]
        rows = self.attach([path for path, _ in files])
        if not rows:
            self.warn("The temperature logs have no data for this run; they were ignored.")
            if entry.get("status") not in ("attached", "in data"):
                self.package.manifest["inputs"]["temperature"] = {"status": "ignored"}
            return
        originals = [str(path) for path in source] if isinstance(source, (list, tuple)) else [str(source)]
        updated = {
            "status": "attached",
            "original": originals,
            "zones_selected": _selected(options),
            "interval": options.temperature_sample_interval_s,
            "rows": rows,
            "zones": data_zones(self.pipeline.working_path),
        }
        detected = detect_temperature_zones_fast([str(path) for path, _ in files])[0]
        updated["available_zones"] = sorted(set(detected) | set(updated["zones"]))
        if self.request.include_cold:
            number = 1
            while (self.root / "cold" / f"temperature_{number}.zip").exists():
                number += 1
            staged = self.staging / "temperature.zip"
            updated["members"] = write_archive(files, staged)
            updated["archive"] = f"cold/temperature_{number}.zip"
            self.pending_moves.append((staged, self.package.resolve(updated["archive"])))
        else:
            updated["members"] = [{"name": name, "sha256": sha256_file(path)} for path, name in files]
        updated["id"] = fingerprint([member["sha256"] for member in updated["members"]])
        if entry.get("archive"):
            self.superseded.append(self.package.resolve(entry["archive"]))
        self.package.manifest["inputs"]["temperature"] = updated
        self.package.manifest["zone_names"] = {str(k): v for k, v in (names or previous_names).items()}

    def reattach_temperature(self) -> None:
        """Re-apply the saved temperature logs (after a rebuild or zone change)."""
        entry = self.package.input("temperature")
        files: list[Path] = []
        if self.package.has_temperature_archive():
            self.log("Restoring temperature logs from cold storage...")
            files = extract_archive(self.package.resolve(entry["archive"]), entry["members"],
                                    self.staging / "temperature")
        else:
            originals = [Path(item) for item in entry.get("original", [])]
            if originals and all(path.exists() for path in originals):
                source = str(originals[0]) if len(originals) == 1 and originals[0].is_dir() else (
                    [str(path) for path in originals])
                header = read_header(self.pipeline.working_path)
                files = [path for path, _ in
                         select_temperature_files(source, _run_window(header, self.pipeline))]
        if not files or not self.attach(files):
            raise PackageError(
                "The temperature logs for this package are not available; select them again."
            )
        entry["zones_selected"] = _selected(self.pipeline.options)
        entry["interval"] = self.pipeline.options.temperature_sample_interval_s
        entry["zones"] = data_zones(self.pipeline.working_path)
        self.package.manifest["inputs"]["temperature"] = entry

    # -- iSE ---------------------------------------------------------------

    def resolve_ise(self) -> Path | None:
        package = self.package
        current = package.ise_path()
        new_text = self.request.ise_path.strip()
        if new_text:
            source = Path(new_text)
            if not source.is_file():
                raise PackageError(f"iSE data file does not exist: {source}")
            if not parse_ise_thickness(source):
                self.warn(f"{source.name} contains no usable thickness values; it was ignored.")
            else:
                digest = sha256_file(source)
                if current is not None and digest == package.input("ise").get("sha256"):
                    return current
                staged = self.staging / "inputs" / source.name
                copy_file(source, staged)
                location = f"inputs/{source.name}"
                if current is not None and current != package.resolve(location):
                    self.superseded.append(current)
                package.manifest["inputs"]["ise"] = {
                    "status": "attached", "location": location, "sha256": digest,
                    "original_path": "" if self.request.ise_pasted else str(source.resolve()),
                    "size": source.stat().st_size,
                }
                self.pending_moves.append((staged, package.resolve(location)))
                return staged
        if package.input("ise").get("status") == "attached":
            if current is None:
                raise PackageError("The packaged iSE file is missing; select the iSE data again.")
            return current
        return None

    # -- main --------------------------------------------------------------

    def execute(self) -> dict:
        request = self.request
        self.open_package()
        created_root = not self.root.exists()
        self.root.mkdir(parents=True, exist_ok=True)
        self.staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
        try:
            return self._process()
        except BaseException:
            if self.is_new and created_root:
                shutil.rmtree(self.root, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(self.staging, ignore_errors=True)

    def _process(self) -> dict:
        request, package = self.request, self.package
        manifest = package.manifest
        source = self.build_source()
        data = self.staging / f"{package.stem}_condensed.json"

        current_header = None
        if not self.is_new and package.data_path.is_file():
            current_header = read_header(package.data_path)
        header = request.header or current_header or read_header(source)
        sequences = sequences_for(header)

        options = replace(
            request.options,
            write_condensed_json=True, add_temperature=False, temperature_source=None,
            add_ise=False, ise_file_path="",
            selected_temperature_zones=_selected(request.options),
        )
        results = self.staging / "results"
        results.mkdir()
        self.pipeline = pipeline = ReactorPipeline(
            source or data, str(results), sequences, options,
            sequence_note_fn=_note_function(header),
        )
        pipeline.filename = package.stem

        if source is not None:
            self.archive_raw(source)
            pipeline.working_target = data
            pipeline.condense(progress_cb=_span(self.progress, 0, 30), log_cb=self.log)
        else:
            shutil.copyfile(package.data_path, data)
        if request.header is not None or (source is not None and current_header is not None):
            rewrite_header(data, header)
        if source is None:
            labels = _dependencies(manifest, header, options)["labels"]
            pipeline.load_working(data, progress_cb=_span(self.progress, 0, 30), log_cb=self.log,
                                  labels_current=manifest["fingerprints"].get("labels") == labels)
        pipeline.label_phases(log_cb=self.log, progress_cb=_span(self.progress, 30, 35))

        entry = package.input("temperature")
        if entry.get("status") == "in data" and source is not None and not is_condensed_file(source):
            self.warn("The raw log has no temperature data; add the temperature logs again.")
            entry = manifest["inputs"]["temperature"] = {"status": "none"}
        if source is not None and is_condensed_file(source) and self.is_new:
            zones = data_zones(data)
            if zones:
                manifest["inputs"]["temperature"] = {
                    "status": "in data", "id": manifest["run"].get("data_id"), "zones": zones,
                }
                manifest["zone_names"] = zone_names_in_data(data)
        if request.temperature_source:
            self.add_temperature(header)
        elif entry.get("status") == "attached" and (
            source is not None or _temperature_reattach_needed(manifest, options)
        ):
            self.reattach_temperature()

        ise_path = self.resolve_ise()
        ise_entry = package.input("ise")
        temperature_entry = package.input("temperature")
        pipeline.options = replace(
            pipeline.options,
            add_temperature=False, temperature_source=None,
            add_ise=ise_path is not None, ise_file_path=str(ise_path or ""),
            zone_names=dict(manifest["zone_names"]),
        )
        if ise_path is not None:
            ise_entry["valve"] = options.ise_valve
            ise_entry["first_cycle"] = options.ise_first_cycle
            ise_entry["count"] = len(parse_ise_thickness(ise_path))
            ise_entry["expected"] = _ise_count(pipeline)
            if ise_entry["count"] != ise_entry["expected"]:
                self.warn(f"The iSE file has {ise_entry['count']} readings; the recipe has "
                          f"{ise_entry['expected']} {options.ise_valve} steps.")

        fingerprints = _dependencies(manifest, header, pipeline.options)
        wanted = {
            key for key, value in fingerprints.items()
            if key != "labels" and (
                request.rebuild or source is not None
                or manifest["fingerprints"].get(key) != value or package.missing_results(key)
            )
        }
        if not request.overwrite_edited:
            edited = package.edited_results(wanted)
            if edited:
                raise PackageError(
                    "These results were edited by hand and would be overwritten: "
                    + ", ".join(edited)
                )
        if "animation" in wanted and "plots" not in wanted:
            for name, item in manifest["results"].items():
                if item.get("artifact") == "plots":
                    shutil.copyfile(package.result_path(name), results / name)
        copied = {path.name for path in results.iterdir()}

        if wanted:
            pipeline.generate_outputs(progress_cb=_span(self.progress, 45, 95), log_cb=self.log,
                                      artifacts=wanted)
        else:
            self.log("All results are already up to date.")
        produced = {}
        for path in results.iterdir():
            if path.name not in copied:
                produced[path.name] = _artifact_of(path.name)

        # Last chance to cancel: the package is modified from here on.
        self.checkpoint()
        self.cancel = None
        self._commit(data, produced, wanted, fingerprints)
        self.progress(100)
        temperature_entry = package.input("temperature")
        return {
            "package": str(self.root),
            "cycles": len(pipeline.cycle_points),
            "regenerated": sorted(wanted),
            "temperature": temperature_entry.get("status", "none"),
            "ise": package.input("ise").get("status", "none"),
            "warnings": self.warnings,
            "failed": self.failed,
        }

    def _commit(self, data: Path, produced: dict, wanted: set, fingerprints: dict) -> None:
        package = self.package
        manifest = package.manifest
        old_results = manifest["results"]
        stale = {name for name, item in old_results.items() if item.get("artifact") in wanted}
        if not self.is_new:
            # Mark affected results out of date first, so an interruption
            # leads to regeneration instead of a mismatched package.
            on_disk = AnalysisPackage.open(self.root)
            for key in wanted | {"labels"}:
                on_disk.manifest["fingerprints"].pop(key, None)
            on_disk.save()

        target = self.root / "data" / f"{package.stem}_condensed.json"
        target.parent.mkdir(exist_ok=True)
        try:
            os.replace(data, target)
        except OSError as exc:
            raise PackageError(f"Could not update {target.name}; close programs using it: {exc}") from exc
        for staged, destination in self.pending_moves:
            destination.parent.mkdir(exist_ok=True)
            os.replace(staged, destination)

        package.results_dir.mkdir(exist_ok=True)
        results = {name: item for name, item in old_results.items() if name not in stale}
        blocked: set[str] = set()
        for name, artifact in produced.items():
            staged = self.staging / "results" / name
            try:
                os.replace(staged, package.result_path(name))
            except OSError as exc:
                self.failed.append(name)
                blocked.add(artifact)
                self.warn(f"Could not replace {name}; close it and update again ({exc}).")
                if name in old_results:
                    results[name] = old_results[name]
                continue
            results[name] = {"artifact": artifact, "sha256": sha256_file(package.result_path(name))}
        for name in stale - set(produced):
            try:
                package.result_path(name).unlink(missing_ok=True)
            except OSError as exc:
                self.warn(f"Could not remove outdated result {name}: {exc}")
        for path in self.superseded:
            if path not in [destination for _, destination in self.pending_moves]:
                path.unlink(missing_ok=True)

        manifest["results"] = dict(sorted(results.items()))
        manifest["fingerprints"] = {
            key: value for key, value in fingerprints.items() if key not in blocked
        }
        manifest["data"] = {"file": f"data/{target.name}", "sha256": sha256_file(target)}
        manifest["options"] = dict(self.request.form)
        manifest["valve_names"] = {
            str(key): value for key, value in self.pipeline.options.valve_names.items()
        }
        action = "create" if self.is_new else "rebuild" if self.request.rebuild else "update"
        package.add_history(action, ", ".join(sorted(wanted)))
        package.save()


def _artifact_of(name: str) -> str:
    if name.endswith(".png"):
        return "plots"
    if name.endswith("_exposure.csv"):
        return "exposure"
    if name.endswith("_thickness.csv"):
        return "thickness"
    return "animation"


def run_analysis(request: AnalysisRequest, progress=None, log=None, cancel=None) -> dict:
    """
    Create or update the package described by *request*.

    Setting the *cancel* event raises ``OperationCancelled`` at the next step,
    leaving any existing package unchanged.
    """
    return _Run(request, progress, log or _noop, cancel).execute()


def preview_pipeline(package: AnalysisPackage, options: ProcessingOptions, out_dir: str) -> ReactorPipeline:
    """A read-only pipeline over the packaged data for single-cycle previews."""
    header = read_header(package.data_path)
    ise = package.ise_path() if package.input("ise").get("status") == "attached" else None
    options = replace(
        options, write_condensed_json=True, add_temperature=False, temperature_source=None,
        add_ise=ise is not None, ise_file_path=str(ise or ""),
        selected_temperature_zones=_selected(options),
        zone_names=dict(package.manifest["zone_names"]),
    )
    pipeline = ReactorPipeline(package.data_path, out_dir, sequences_for(header), options,
                               sequence_note_fn=_note_function(header))
    pipeline.filename = package.stem
    pipeline.load_working(package.data_path)
    return pipeline
