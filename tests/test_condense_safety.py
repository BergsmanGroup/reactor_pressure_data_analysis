"""Condensation must not truncate an input through a file alias."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from _helpers import sha256_file
from _synthetic_run import write_synthetic_run
from analysis_workflow import zone_names_in_data
from data_parser import (
    _header_start_timestamp, collect_temperature_by_cycle, condense_log, condensed_path,
    is_condensed_file, read_header, stream_pressure,
)


class CondenseSafetyTests(unittest.TestCase):
    def test_hardlinked_destination_does_not_truncate_source(self):
        with tempfile.TemporaryDirectory(prefix="condense_alias_") as folder:
            source = write_synthetic_run(Path(folder) / "raw.json")
            destination = condensed_path(source)
            os.link(source, destination)
            before = sha256_file(source)
            condense_log(source, destination)
            self.assertEqual(sha256_file(source), before)
            self.assertTrue(is_condensed_file(destination))
            self.assertFalse(source.samefile(destination))


class CondensedFormatTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="condense_format_")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = write_synthetic_run(self.root / "raw.json")
        start = _header_start_timestamp(read_header(self.source))
        # Readings at t = 0..13 s; a temperature sample every 5 s.
        self.samples = [
            (start + seconds, {"1": {"TemperatureC": 20.0 + seconds, "SetPointC": 25.0}})
            for seconds in (0, 5, 10)
        ]
        config = {"zone_names": {"1": "Chamber"}}
        self.config = [(start, config)]

    def rows(self, path):
        return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]

    def test_flat_rows_without_guid_and_one_temperature_row_per_sample(self):
        target = self.root / "out.json"
        condense_log(self.source, target, temperature_samples=self.samples,
                     service_config_samples=self.config)
        # Relabelling must keep the temperature rows.
        condense_log(target, target, phase_lookup=lambda *_: "labelled")

        rows = self.rows(target)
        data = [row for row in rows if row["type"] == "data"]
        temperature = [row for row in rows if row["type"] == "temperature"]
        self.assertEqual(len(data), 14)
        self.assertEqual(set(data[0]),
                         {"type", "TimeElapsed", "CurrentCycle", "CurrentStep", "Pressure"})
        # Samples at 0 and 5 s, a repeat at the start of cycle 2, then 10 s.
        self.assertEqual([row["TimeElapsed"] for row in temperature], [0, 3000, 7000, 8000])
        self.assertEqual(["meta" in row for row in temperature], [True, False, False, False])
        self.assertEqual(collect_temperature_by_cycle(target)[2]["1"]["temps"], [25.0, 30.0])
        self.assertEqual(zone_names_in_data(target), {"1": "Chamber"})
        self.assertTrue(is_condensed_file(target))

    def test_older_condensed_rows_are_read_and_converted(self):
        old = self.root / "old_condensed.json"
        header = self.source.read_text(encoding="utf-8").splitlines()[0]
        zones = {"1": {"TemperatureC": 30.0, "SetPointC": 30.0}}
        payload = {"TimeElapsed": "0", "CurrentCycle": "1", "CurrentStep": "s",
                   "Pressure": "5", "GUID": "g", "TemperatureZones": zones}
        row = json.dumps({"type": "data", "meta": "", "payload": json.dumps(payload)})
        old.write_text("\n".join([header, row, row]) + "\n", encoding="utf-8")
        before = stream_pressure(old)

        self.assertEqual(collect_temperature_by_cycle(old)[1]["1"]["temps"], [30.0, 30.0])
        condense_log(old, old)

        self.assertEqual(stream_pressure(old), before)
        self.assertNotIn("GUID", "".join(map(json.dumps, self.rows(old)[1:])))
        self.assertEqual(collect_temperature_by_cycle(old)[1]["1"]["temps"], [30.0])


if __name__ == "__main__":
    unittest.main()
