import argparse
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import h3

import aggregate_h3


class AggregateTests(unittest.TestCase):
    def test_exact_medians_and_counts_from_stream(self):
        rows = (
            SimpleNamespace(latitude=lat, longitude=lon, total_delta_percent=value)
            for lat, lon, value in [
                (43.04, -87.91, 2.0),
                (43.04, -87.91, -4.0),
                (43.04, -87.91, 9.0),
                (43.04, -87.91, 3.0),
                (43.10, -87.95, 10.0),
                (43.10, -87.95, 4.0),
                (43.10, -87.95, 6.0),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.jsonl")
            counts = aggregate_h3.write_medians(
                rows, 10, "2026", os.path.join(tmp, "changes.db"), output
            )
            with open(output, encoding="utf-8") as source:
                results = {record["h3_id"]: record for record in map(json.loads, source)}

        self.assertEqual(counts, (7, 2))
        first = results[h3.latlng_to_cell(43.04, -87.91, 10)]
        second = results[h3.latlng_to_cell(43.10, -87.95, 10)]
        self.assertEqual((first["median_total_delta_percent"], first["property_count"]), (2.5, 4))
        self.assertEqual((second["median_total_delta_percent"], second["property_count"]), (6, 3))
        self.assertEqual(first["assessment_year"], "2026")
        self.assertEqual(first["h3_resolution"], 10)

    def test_records_requested_resolution(self):
        row = SimpleNamespace(latitude=43.04, longitude=-87.91, total_delta_percent=2.0)
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.jsonl")
            aggregate_h3.write_medians(
                iter([row]), 7, "2026", os.path.join(tmp, "changes.db"), output
            )
            with open(output, encoding="utf-8") as source:
                record = json.load(source)
        self.assertEqual(record["h3_resolution"], 7)
        self.assertEqual(record["h3_id"], h3.latlng_to_cell(row.latitude, row.longitude, 7))

    def test_empty_input_fails_without_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.jsonl")
            with self.assertRaisesRegex(ValueError, "No eligible properties"):
                aggregate_h3.write_medians(
                    iter(()), 10, "2026", os.path.join(tmp, "changes.db"), output
                )
            self.assertFalse(os.path.exists(output))

    def test_invalid_resolution_and_table_are_rejected(self):
        for value in ("-1", "16", "abc"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                aggregate_h3.resolution_value(value)
        with self.assertRaises(argparse.ArgumentTypeError):
            aggregate_h3.table_name("project.dataset.table`; DELETE")

    def test_publication_is_year_scoped_and_cleans_up(self):
        client = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "records.jsonl")
            with open(path, "w", encoding="utf-8") as output:
                output.write("{}\n")
            aggregate_h3.publish_medians(client, "project.dataset.h3", "2026", path)
        query = client.query.call_args.args[0]
        self.assertIn(
            "ALTER TABLE `project.dataset.h3` ADD COLUMN IF NOT EXISTS h3_resolution INT64",
            query,
        )
        self.assertIn("BEGIN TRANSACTION", query)
        self.assertIn("DELETE FROM `project.dataset.h3` WHERE assessment_year = @year", query)
        self.assertIn("SELECT assessment_year, h3_id, h3_resolution,", query)
        self.assertIn("COMMIT TRANSACTION", query)
        self.assertEqual(client.query.call_args.kwargs["job_config"].query_parameters[0].value, "2026")
        staging = client.load_table_from_file.call_args.args[1]
        client.delete_table.assert_called_once_with(staging, not_found_ok=True)

    def test_load_failure_does_not_replace_destination(self):
        client = Mock()
        client.load_table_from_file.return_value.result.side_effect = RuntimeError("load failed")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "records.jsonl")
            with open(path, "w", encoding="utf-8") as output:
                output.write("{}\n")
            with self.assertRaisesRegex(RuntimeError, "load failed"):
                aggregate_h3.publish_medians(client, "project.dataset.h3", "2026", path)
        client.query.assert_not_called()
        client.delete_table.assert_called_once()


if __name__ == "__main__":
    unittest.main()
