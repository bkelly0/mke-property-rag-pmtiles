"""Cloud Run Job: convert BigQuery H3 assessment medians to PMTiles."""

import argparse
import json
import logging
import os
import sys
import tempfile

from google.cloud import bigquery, storage
import h3

from aggregate_h3 import resolution_value, table_name
from main import run_tippecanoe, upload_blob


log = logging.getLogger("h3-to-pmtiles")


def read_cells(client: bigquery.Client, table: str, year: str, resolution: int):
    query = f"""
        SELECT h3_id, h3_resolution, median_assessed_value, median_year_built,
               median_total_delta_percent, property_count
        FROM `{table}`
        WHERE assessment_year = @year AND h3_resolution = @resolution
    """
    config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("year", "STRING", year),
        bigquery.ScalarQueryParameter("resolution", "INT64", resolution),
    ])
    return client.query(query, job_config=config).result(page_size=10000)


def write_geojson(rows, year: str, output_path: str) -> int:
    count = 0
    with open(output_path, "w", encoding="utf-8") as output:
        output.write('{"type":"FeatureCollection","features":[')
        for row in rows:
            if h3.get_resolution(row.h3_id) != row.h3_resolution:
                raise ValueError(f"H3 resolution does not match cell {row.h3_id}")
            ring = [[lon, lat] for lat, lon in h3.cell_to_boundary(row.h3_id)]
            ring.append(ring[0])
            feature = {
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [ring]},
                "properties": {
                    "assessment_year": year,
                    "h3_id": row.h3_id,
                    "h3_resolution": row.h3_resolution,
                    "median_assessed_value": row.median_assessed_value,
                    "median_year_built": row.median_year_built,
                    "median_total_delta_percent": row.median_total_delta_percent,
                    "intensity": row.median_total_delta_percent,
                    "property_count": row.property_count,
                },
            }
            if count:
                output.write(",")
            output.write(json.dumps(feature, allow_nan=False))
            count += 1
        output.write("]}")
    if not count:
        raise ValueError(f"No H3 cells found for assessment year {year}")
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", required=True)
    parser.add_argument("--resolution", type=resolution_value, default=10)
    parser.add_argument("--table", type=table_name, default="bkelly-portfolio.mke_rag_demo.h3")
    args = parser.parse_args()
    dest_bucket = os.environ.get("DEST_BUCKET")
    if not dest_bucket:
        log.error("DEST_BUCKET environment variable is required")
        return 1
    if "/" in dest_bucket:
        log.error("DEST_BUCKET must be a bucket name, not a URI or path")
        return 1

    destination = f"gs://{dest_bucket}/h3_{args.year}.pmtiles"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            input_path = os.path.join(tmp, "h3.json")
            output_path = os.path.join(tmp, "h3.pmtiles")
            client = bigquery.Client(project=args.table.split(".")[0])
            rows = read_cells(client, args.table, args.year, args.resolution)
            count = write_geojson(rows, args.year, input_path)
            log.info("Converting %d H3 cells to PMTiles", count)
            run_tippecanoe(input_path, output_path)
            upload_blob(storage.Client(), output_path, destination)
        log.info("Done. Wrote %s", destination)
        return 0
    except Exception:
        log.exception("H3 PMTiles job failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
