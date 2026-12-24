"""Aggregate property assessment changes into H3 cells in BigQuery."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid

from google.cloud import bigquery
import h3


log = logging.getLogger("aggregate-h3")

TABLE_PATTERN = re.compile(
    r"^[a-z][a-z0-9-]*\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+$"
)

SCHEMA = [
    bigquery.SchemaField("assessment_year", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("h3_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("h3_resolution", "INTEGER"),
    bigquery.SchemaField("median_total_delta_percent", "FLOAT", mode="REQUIRED"),
    bigquery.SchemaField("property_count", "INTEGER", mode="REQUIRED"),
]


def table_name(value: str) -> str:
    if not TABLE_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "Expected a BigQuery table in project.dataset.table format"
        )
    return value


def resolution_value(value: str) -> int:
    try:
        resolution = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Resolution must be an integer") from exc
    if not 0 <= resolution <= 15:
        raise argparse.ArgumentTypeError("Resolution must be between 0 and 15")
    return resolution


def read_properties(client, master_table: str, locations_table: str, year: str):
    query = f"""
        SELECT ST_Y(loc.centroid) AS latitude, ST_X(loc.centroid) AS longitude,
               ROUND(SAFE_DIVIDE(m.c_a_total - m.p_a_total, m.p_a_total) * 100, 1)
                   AS total_delta_percent
        FROM `{master_table}` AS m
        LEFT JOIN `{locations_table}` AS loc ON loc.taxkey = m.taxkey
        WHERE m.p_a_total > 0 AND m.c_a_total > 0
          AND m.yr_assmt = @year AND loc.centroid IS NOT NULL
    """
    config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("year", "STRING", year)]
    )
    return client.query(query, job_config=config).result(page_size=10000)


def write_medians(rows, resolution: int, year: str, db_path: str, output_path: str):
    """Write one JSON Lines record per occupied cell, returning input and cell counts."""
    property_count = 0
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("CREATE TABLE changes (h3_id TEXT NOT NULL, value REAL NOT NULL)")
        for row in rows:
            cell = h3.latlng_to_cell(row.latitude, row.longitude, resolution)
            connection.execute(
                "INSERT INTO changes (h3_id, value) VALUES (?, ?)",
                (cell, float(row.total_delta_percent)),
            )
            property_count += 1
        if not property_count:
            raise ValueError(f"No eligible properties found for assessment year {year}")

        connection.execute("CREATE INDEX changes_cell_value ON changes (h3_id, value)")
        medians = connection.execute(
            """
            WITH ranked AS (
                SELECT h3_id, value,
                       ROW_NUMBER() OVER (PARTITION BY h3_id ORDER BY value) AS position,
                       COUNT(*) OVER (PARTITION BY h3_id) AS n
                FROM changes
            )
            SELECT h3_id, AVG(value), MAX(n)
            FROM ranked
            WHERE position IN ((n + 1) / 2, (n + 2) / 2)
            GROUP BY h3_id
            ORDER BY h3_id
            """
        )
        cell_count = 0
        with open(output_path, "w", encoding="utf-8") as output:
            for cell, median, count in medians:
                record = {
                    "assessment_year": year,
                    "h3_id": cell,
                    "h3_resolution": resolution,
                    "median_total_delta_percent": median,
                    "property_count": count,
                }
                output.write(json.dumps(record, allow_nan=False) + "\n")
                cell_count += 1
    return property_count, cell_count


def publish_medians(client, destination: str, year: str, input_path: str) -> None:
    project, dataset, _ = destination.split(".")
    staging = f"{project}.{dataset}._h3_stage_{uuid.uuid4().hex}"
    stage_table = bigquery.Table(staging, schema=SCHEMA)
    stage_table.expires = datetime.now(timezone.utc) + timedelta(days=1)
    client.create_table(stage_table)
    try:
        config = bigquery.LoadJobConfig(
            schema=SCHEMA,
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        )
        with open(input_path, "rb") as source:
            client.load_table_from_file(source, staging, job_config=config).result()

        client.create_table(bigquery.Table(destination, schema=SCHEMA), exists_ok=True)
        query = f"""
            ALTER TABLE `{destination}` ADD COLUMN IF NOT EXISTS h3_resolution INT64;
            BEGIN TRANSACTION;
            DELETE FROM `{destination}` WHERE assessment_year = @year;
            INSERT INTO `{destination}`
                (assessment_year, h3_id, h3_resolution, median_total_delta_percent, property_count)
            SELECT assessment_year, h3_id, h3_resolution, median_total_delta_percent, property_count
            FROM `{staging}` WHERE assessment_year = @year;
            COMMIT TRANSACTION;
        """
        config = bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("year", "STRING", year)]
        )
        client.query(query, job_config=config).result()
    finally:
        client.delete_table(staging, not_found_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", required=True, help="Assessment year, e.g. 2026")
    parser.add_argument("--resolution", type=resolution_value, default=10)
    parser.add_argument(
        "--master-table", type=table_name, default="bkelly-portfolio.mke_rag_demo.mprop_master"
    )
    parser.add_argument(
        "--locations-table", type=table_name,
        default="bkelly-portfolio.mke_rag_demo.property_locations",
    )
    parser.add_argument(
        "--destination", type=table_name, default="bkelly-portfolio.mke_rag_demo.h3"
    )
    parser.add_argument("--temp-dir", help="Directory for SQLite and JSON Lines files")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = bigquery.Client(project=args.destination.split(".")[0])
    with tempfile.TemporaryDirectory(dir=args.temp_dir) as tmp:
        rows = read_properties(client, args.master_table, args.locations_table, args.year)
        output_path = os.path.join(tmp, "medians.jsonl")
        properties, cells = write_medians(
            rows, args.resolution, args.year, os.path.join(tmp, "changes.sqlite"), output_path
        )
        log.info("Aggregated %d properties into %d H3 cells", properties, cells)
        publish_medians(client, args.destination, args.year, output_path)
    log.info("Replaced assessment year %s in %s", args.year, args.destination)


if __name__ == "__main__":
    main()
