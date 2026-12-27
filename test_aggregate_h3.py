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
            SimpleNamespace(
                latitude=lat, longitude=lon, total_delta_percent=value,
                assessed_value=assessed_value, year_built=year_built,
            )
            for lat, lon, value, assessed_value, year_built in [
                (43.04, -87.91, 2.0, 200000, 1900),
                (43.04, -87.91, -4.0, 120000, 1980),
                (43.04, -87.91, 9.0, 180000, 2000),
                (43.04, -87.91, 3.0, 220000, 2020),
                (43.10, -87.95, 10.0, 400000, 2000),
                (43.10, -87.95, 4.0, 100000, None),
                (43.10, -87.95, 6.0, 600000, 2020),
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
        self.assertEqual(first["median_assessed_value"], 190000)
        self.assertEqual(second["median_assessed_value"], 400000)
        self.assertEqual(first["median_year_built"], 1990)
        self.assertEqual(second["median_year_built"], 2010)
        self.assertEqual(first["assessment_year"], "2026")
        self.assertEqual(first["h3_resolution"], 10)

    def test_records_requested_resolution(self):
        row = SimpleNamespace(
            latitude=43.04, longitude=-87.91, total_delta_percent=2.0,
            assessed_value=150000, year_built=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.jsonl")
            aggregate_h3.write_medians(
                iter([row]), 7, "2026", os.path.join(tmp, "changes.db"), output
            )
            with open(output, encoding="utf-8") as source:
                record = json.load(source)
        self.assertEqual(record["h3_resolution"], 7)
        self.assertEqual(record["h3_id"], h3.latlng_to_cell(row.latitude, row.longitude, 7))
        self.assertEqual(record["median_assessed_value"], 150000)
        self.assertIsNone(record["median_year_built"])

    def test_nonpositive_year_built_values_are_excluded_from_median(self):
        rows = (
            SimpleNamespace(
                latitude=43.04, longitude=-87.91, total_delta_percent=value,
                assessed_value=assessed_value, year_built=year_built,
            )
            for value, assessed_value, year_built in [
                (1.0, 100000, 0),
                (2.0, 110000, -1),
                (3.0, 120000, 1900),
                (4.0, 130000, 2000),
                (5.0, 140000, 2020),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.jsonl")
            counts = aggregate_h3.write_medians(
                rows, 10, "2026", os.path.join(tmp, "changes.db"), output
            )
            with open(output, encoding="utf-8") as source:
                record = json.load(source)

        self.assertEqual(counts, (5, 1))
        self.assertEqual(record["property_count"], 5)
        self.assertEqual(record["median_year_built"], 2000)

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
        self.assertNotIn("ALTER TABLE", query)
        client.create_table.assert_called_once()
        self.assertIn("BEGIN TRANSACTION", query)
        self.assertIn("DELETE FROM `project.dataset.h3` WHERE assessment_year = @year", query)
        self.assertIn("SELECT assessment_year, h3_id, h3_resolution,", query)
        self.assertIn("median_assessed_value", query)
        self.assertIn("median_year_built", query)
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
