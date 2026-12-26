import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import h3

import h3_pmtiles


class H3PMTilesTests(unittest.TestCase):
    def test_streamed_polygons_and_median_properties(self):
        cells = [h3.latlng_to_cell(lat, -87.91, 10) for lat in (43.04, 43.10)]
        rows = (
            SimpleNamespace(
                h3_id=cell, h3_resolution=10, median_assessed_value=190000,
                median_year_built=1990,
                median_total_delta_percent=2.5, property_count=4
            )
            for cell in cells
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "h3.json")
            self.assertEqual(h3_pmtiles.write_geojson(rows, "2026", path), 2)
            with open(path, encoding="utf-8") as source:
                data = json.load(source)
        self.assertEqual(data["type"], "FeatureCollection")
        for cell, feature in zip(cells, data["features"]):
            self.assertEqual(feature["geometry"]["type"], "Polygon")
            ring = feature["geometry"]["coordinates"][0]
            self.assertEqual(ring[0], ring[-1])
            self.assertEqual(ring[:-1], [[lon, lat] for lat, lon in h3.cell_to_boundary(cell)])
            self.assertEqual(feature["properties"], {
                "assessment_year": "2026",
                "h3_id": cell,
                "h3_resolution": 10,
                "median_assessed_value": 190000,
                "median_year_built": 1990,
                "median_total_delta_percent": 2.5,
                "intensity": 2.5,
                "property_count": 4,
            })

    def test_empty_and_mismatched_cells_fail(self):
        cell = h3.latlng_to_cell(43.04, -87.91, 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "h3.json")
            with self.assertRaisesRegex(ValueError, "No H3 cells"):
                h3_pmtiles.write_geojson(iter(()), "2026", path)
            with self.assertRaisesRegex(ValueError, "resolution does not match"):
                h3_pmtiles.write_geojson(
                    iter([SimpleNamespace(h3_id=cell, h3_resolution=7)]), "2026", path
                )

    def test_query_filters_year_and_resolution(self):
        client = Mock()
        h3_pmtiles.read_cells(client, "project.dataset.h3", "2026", 10)
        query = client.query.call_args.args[0]
        self.assertIn("assessment_year = @year AND h3_resolution = @resolution", query)
        self.assertIn("median_assessed_value", query)
        self.assertIn("median_year_built", query)
        parameters = client.query.call_args.kwargs["job_config"].query_parameters
        self.assertEqual([(p.name, p.value) for p in parameters], [("year", "2026"), ("resolution", 10)])

    def test_tippecanoe_failure_does_not_upload(self):
        with patch.dict(os.environ, {"DEST_BUCKET": "bucket"}), \
                patch("sys.argv", ["h3_pmtiles.py", "--year", "2026"]), \
                patch("h3_pmtiles.bigquery.Client"), \
                patch("h3_pmtiles.read_cells"), \
                patch("h3_pmtiles.write_geojson", return_value=1), \
                patch("h3_pmtiles.run_tippecanoe", side_effect=RuntimeError("conversion failed")), \
                patch("h3_pmtiles.upload_blob") as upload, \
                self.assertLogs("h3-to-pmtiles", level="ERROR"):
            self.assertEqual(h3_pmtiles.main(), 1)
        upload.assert_not_called()

    def test_job_converts_and_uploads_generated_geojson(self):
        cell = h3.latlng_to_cell(43.04, -87.91, 10)
        row = SimpleNamespace(
            h3_id=cell, h3_resolution=10, median_assessed_value=190000,
            median_year_built=1990,
            median_total_delta_percent=2.5, property_count=4
        )

        def convert(input_path, output_path):
            with open(input_path, encoding="utf-8") as source:
                feature = json.load(source)["features"][0]
            self.assertEqual(feature["properties"]["h3_id"], cell)
            with open(output_path, "wb") as output:
                output.write(b"test tiles")

        def upload(client, output_path, destination):
            self.assertEqual(destination, "gs://bucket/h3_2025.pmtiles")
            self.assertTrue(os.path.isfile(output_path))

        with patch.dict(os.environ, {"DEST_BUCKET": "bucket"}), \
                patch("sys.argv", ["h3_pmtiles.py", "--year", "2025"]), \
                patch("h3_pmtiles.bigquery.Client"), \
                patch("h3_pmtiles.storage.Client"), \
                patch("h3_pmtiles.read_cells", return_value=iter([row])), \
                patch("h3_pmtiles.run_tippecanoe", side_effect=convert) as conversion, \
                patch("h3_pmtiles.upload_blob", side_effect=upload) as publication:
            self.assertEqual(h3_pmtiles.main(), 0)
        conversion.assert_called_once()
        publication.assert_called_once()

    def test_missing_or_invalid_destination_bucket_fails_before_query(self):
        for env in ({}, {"DEST_BUCKET": "gs://bucket"}, {"DEST_BUCKET": "bucket/path"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch("sys.argv", ["h3_pmtiles.py", "--year", "2026"]), \
                    patch("h3_pmtiles.bigquery.Client") as client, \
                    self.assertLogs("h3-to-pmtiles", level="ERROR"):
                self.assertEqual(h3_pmtiles.main(), 1)
                client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
