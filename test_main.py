import os
import unittest
from unittest.mock import patch

import main


class PropertyPMTilesTests(unittest.TestCase):
    def test_job_uses_year_for_source_and_destination(self):
        env = {"YEAR": "2025", "SOURCE_BUCKET": "source", "DEST_BUCKET": "destination"}
        with patch.dict(os.environ, env, clear=True), \
                patch("main.storage.Client") as client, \
                patch("main.download_blob") as download, \
                patch("main.run_tippecanoe") as convert, \
                patch("main.upload_blob") as upload:
            self.assertEqual(main.main(), 0)

        self.assertEqual(download.call_args.args[0], client.return_value)
        self.assertEqual(download.call_args.args[1], "gs://source/deltas_2025.json")
        self.assertEqual(convert.call_args.args[0], download.call_args.args[2])
        self.assertEqual(upload.call_args.args[0], client.return_value)
        self.assertEqual(upload.call_args.args[1], convert.call_args.args[1])
        self.assertEqual(upload.call_args.args[2], "gs://destination/mke_map_2025.pmtiles")

    def test_invalid_configuration_does_not_start_job(self):
        for env in (
            {"SOURCE_BUCKET": "source", "DEST_BUCKET": "destination"},
            {"YEAR": "2025/other", "SOURCE_BUCKET": "source", "DEST_BUCKET": "destination"},
            {"YEAR": "2025", "SOURCE_BUCKET": "gs://source", "DEST_BUCKET": "destination"},
            {"YEAR": "2025", "SOURCE_BUCKET": "source", "DEST_BUCKET": "destination/path"},
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch("main.storage.Client") as client, \
                    self.assertLogs("json-to-pmtiles", level="ERROR"):
                self.assertEqual(main.main(), 1)
                client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
