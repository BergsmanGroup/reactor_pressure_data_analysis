"""
analysis_package.py
-------------------
On-disk format of a self-contained, reloadable analysis package::

    <run>_analysis/
        manifest.json               what was processed, how, and checksums
        data/<run>_condensed.json   the working data used to redraw everything
        inputs/<ise file>           small inputs needed for re-processing
        results/                    figures, CSVs, and animation
        cold/raw.zip                raw log (rarely needed)
        cold/temperature_<n>.zip    temperature logs overlapping the run

The manifest is always written last and atomically. All paths stored in it
are relative to the package folder, so a package can be moved or shared.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

FORMAT = "reactor-analysis-package"
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
_CHUNK = 1024 * 1024


class PackageError(RuntimeError):
    """Raised when a package cannot be read or safely written."""


def output_stem(path: str | Path) -> str:
    stem = Path(path).stem
    return stem[: -len("_condensed")] if stem.endswith("_condensed") else stem


def default_package_path(source: str | Path) -> Path:
    source = Path(source)
    return source.parent / f"{output_stem(source)}_analysis"


def is_package_path(path: str | Path) -> bool:
    """True for a package folder or its manifest file."""
    path = Path(path)
    if path.is_dir():
        return is_package_path(path / MANIFEST_NAME)
    if path.name != MANIFEST_NAME or not path.is_file():
        return False
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("format") == FORMAT
    except (OSError, ValueError, AttributeError):
        return False


def package_root_for(path: str | Path) -> Path | None:
    """
    Return the package that *path* refers to: the folder itself, its
    manifest, or the packaged condensed data file.
    """
    path = Path(path)
    if is_package_path(path):
        return path if path.is_dir() else path.parent
    if path.parent.name == "data" and is_package_path(path.parent.parent):
        return path.parent.parent
    return None


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _temporary_sibling(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(handle)
    return Path(name)


def copy_file(source: str | Path, destination: str | Path) -> None:
    destination = Path(destination)
    temporary = _temporary_sibling(destination)
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def write_archive(files: list[tuple[Path, str]], destination: str | Path) -> list[dict]:
    """Compress ``(source, member name)`` pairs; return name/size/sha256 per member."""
    destination = Path(destination)
    temporary = _temporary_sibling(destination)
    members = []
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for source, name in files:
                digest = hashlib.sha256()
                size = 0
                with open(source, "rb") as reader, archive.open(name, "w", force_zip64=True) as writer:
                    for chunk in iter(lambda: reader.read(_CHUNK), b""):
                        digest.update(chunk)
                        size += len(chunk)
                        writer.write(chunk)
                members.append({"name": name, "size": size, "sha256": digest.hexdigest()})
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return members


def extract_archive(archive_path: str | Path, members: list[dict], destination: str | Path) -> list[Path]:
    """Extract the listed members into *destination*, verifying checksums."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    extracted = []
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for member in members:
                name = member["name"]
                if PurePosixPath(name).name != name or "\\" in name:
                    raise PackageError(f"Unsafe archive member name: {name}")
                target = destination / name
                digest = hashlib.sha256()
                with archive.open(name) as reader, target.open("wb") as writer:
                    for chunk in iter(lambda: reader.read(_CHUNK), b""):
                        digest.update(chunk)
                        writer.write(chunk)
                if digest.hexdigest() != member["sha256"]:
                    raise PackageError(f"Archived file is corrupted: {name} in {Path(archive_path).name}")
                extracted.append(target)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise PackageError(f"Could not read archive {Path(archive_path).name}: {exc}") from exc
    return extracted


class AnalysisPackage:
    """A package folder and its manifest."""

    def __init__(self, root: str | Path, manifest: dict) -> None:
        self.root = Path(root)
        self.manifest = manifest

    @classmethod
    def new(cls, root: str | Path, run: dict) -> "AnalysisPackage":
        return cls(root, {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "created": now_text(),
            "updated": now_text(),
            "run": run,
            "options": {},
            "valve_names": {},
            "zone_names": {},
            "inputs": {
                "raw": {"status": "none"},
                "temperature": {"status": "none"},
                "ise": {"status": "none"},
            },
            "data": {},
            "results": {},
            "fingerprints": {},
            "history": [],
        })

    @classmethod
    def open(cls, path: str | Path) -> "AnalysisPackage":
        root = package_root_for(path)
        if root is None:
            raise PackageError(f"Not an analysis package: {path}")
        try:
            manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PackageError(f"Could not read the package manifest: {exc}") from exc
        if not isinstance(manifest.get("format_version"), int):
            raise PackageError("The package manifest has no format version.")
        for key in ("run", "options", "valve_names", "zone_names", "inputs", "data",
                    "results", "fingerprints"):
            if not isinstance(manifest.get(key), dict):
                raise PackageError(f"The package manifest has no usable '{key}' section.")
        manifest.setdefault("history", [])
        return cls(root, manifest)

    @property
    def read_only(self) -> bool:
        """True when written by a newer format this version cannot safely edit."""
        return self.manifest["format_version"] > FORMAT_VERSION

    @property
    def stem(self) -> str:
        return self.manifest["run"]["stem"]

    @property
    def data_path(self) -> Path:
        return self.resolve(self.manifest["data"].get("file") or f"data/{self.stem}_condensed.json")

    @property
    def results_dir(self) -> Path:
        return self.root / "results"

    def resolve(self, relative: str) -> Path:
        parts = PurePosixPath(relative).parts
        if not parts or ".." in parts or PurePosixPath(relative).is_absolute() or ":" in parts[0]:
            raise PackageError(f"Unsafe path in the package manifest: {relative}")
        return self.root.joinpath(*parts)

    def input(self, name: str) -> dict:
        return self.manifest["inputs"].get(name) or {"status": "none"}

    def has_raw(self) -> bool:
        archive = self.input("raw").get("archive")
        return bool(archive) and self.resolve(archive).is_file()

    def has_temperature_archive(self) -> bool:
        archive = self.input("temperature").get("archive")
        return bool(archive) and self.resolve(archive).is_file()

    def ise_path(self) -> Path | None:
        location = self.input("ise").get("location")
        if not location:
            return None
        path = self.resolve(location)
        return path if path.is_file() else None

    def result_path(self, name: str) -> Path:
        return self.resolve(f"results/{name}")

    def edited_results(self, artifacts=None) -> list[str]:
        """Results whose content changed since the package wrote them."""
        edited = []
        for name, entry in sorted(self.manifest["results"].items()):
            if artifacts is not None and entry.get("artifact") not in artifacts:
                continue
            path = self.result_path(name)
            if path.is_file() and sha256_file(path) != entry.get("sha256"):
                edited.append(name)
        return edited

    def missing_results(self, artifact: str | None = None) -> list[str]:
        return sorted(
            name for name, entry in self.manifest["results"].items()
            if (artifact is None or entry.get("artifact") == artifact)
            and not self.result_path(name).is_file()
        )

    def verify(self) -> list[str]:
        """Check the files needed for viewing and re-processing."""
        warnings = []
        data = self.manifest["data"]
        if data.get("file"):
            if not self.data_path.is_file():
                warnings.append(f"Condensed data file is missing: {data['file']}")
            elif sha256_file(self.data_path) != data.get("sha256"):
                warnings.append(f"Condensed data file changed outside the program: {data['file']}")
        ise = self.input("ise")
        if ise.get("location"):
            path = self.ise_path()
            if path is None:
                warnings.append(f"iSE data file is missing: {ise['location']}")
            elif sha256_file(path) != ise.get("sha256"):
                warnings.append(f"iSE data file changed outside the program: {ise['location']}")
        missing = self.missing_results()
        if missing:
            warnings.append(f"{len(missing)} result file(s) are missing, e.g. {missing[0]}")
        edited = self.edited_results()
        if edited:
            warnings.append(f"{len(edited)} result file(s) were edited by hand, e.g. {edited[0]}")
        return warnings

    def add_history(self, action: str, detail: str = "") -> None:
        self.manifest["history"].append({"time": now_text(), "action": action, "detail": detail})

    def save(self) -> None:
        if self.read_only:
            raise PackageError("This package was made by a newer version and is read-only.")
        self.manifest["updated"] = now_text()
        target = self.root / MANIFEST_NAME
        temporary = _temporary_sibling(target)
        try:
            temporary.write_text(json.dumps(self.manifest, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def export_zip(root: str | Path, destination: str | Path, include_cold: bool) -> Path:
    """Write a package to a zip file, optionally without the cold archives."""
    root = Path(root).resolve()
    destination = Path(destination).resolve()
    if destination.is_relative_to(root):
        raise PackageError("Save the zip file outside the package folder.")
    package = AnalysisPackage.open(root)
    names = [MANIFEST_NAME]
    for folder in ("data", "inputs", "results") + (("cold",) if include_cold else ()):
        base = root / folder
        if base.is_dir():
            names.extend(
                path.relative_to(root).as_posix() for path in sorted(base.rglob("*"))
                if path.is_file() and not any(
                    part.startswith(".") for part in path.relative_to(root).parts
                )
            )
    temporary = _temporary_sibling(destination)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for name in names:
                # Cold archives are already compressed.
                method = zipfile.ZIP_STORED if name.startswith("cold/") else zipfile.ZIP_DEFLATED
                archive.write(root / name, f"{package.root.name}/{name}", compress_type=method)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def import_zip(zip_path: str | Path, parent: str | Path | None = None) -> Path:
    """Unpack an exported package next to the zip (or into *parent*)."""
    zip_path = Path(zip_path)
    parent = Path(parent) if parent else zip_path.parent
    try:
        with zipfile.ZipFile(zip_path) as archive:
            files = [info for info in archive.infolist() if not info.is_dir()]
            manifests = [
                info.filename for info in files
                if PurePosixPath(info.filename).name == MANIFEST_NAME
                and len(PurePosixPath(info.filename).parts) <= 2
            ]
            if len(manifests) != 1:
                raise PackageError("The zip file does not contain one analysis package.")
            prefix = PurePosixPath(manifests[0]).parts[:-1]
            name = prefix[0] if prefix else zip_path.stem
            if name in ("", ".", "..") or "\\" in name or ":" in name:
                raise PackageError("Unsafe folder name in the zip file.")
            target = parent / name
            if target.exists():
                raise PackageError(f"The folder already exists: {target}")
            members = []
            for info in files:
                parts = PurePosixPath(info.filename).parts
                if (parts[:len(prefix)] != prefix or PurePosixPath(info.filename).is_absolute()
                        or any(part == ".." or "\\" in part or ":" in part for part in parts)):
                    raise PackageError(f"Unsafe path in the zip file: {info.filename}")
                members.append((info, parts[len(prefix):]))
            staging = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=parent))
            try:
                for info, parts in members:
                    output = staging.joinpath(*parts)
                    output.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as reader, output.open("wb") as writer:
                        shutil.copyfileobj(reader, writer, _CHUNK)
                AnalysisPackage.open(staging)
                os.replace(staging, target)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
    except (OSError, zipfile.BadZipFile) as exc:
        raise PackageError(f"Could not import {zip_path.name}: {exc}") from exc
    return target
