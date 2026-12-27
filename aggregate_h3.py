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
    bigquery.SchemaField("median_assessed_value", "FLOAT"),
    bigquery.SchemaField("median_year_built", "FLOAT"),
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
               m.c_a_total AS assessed_value,
               m.yr_built AS year_built,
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
        connection.execute(
            """
            CREATE TABLE changes (
                h3_id TEXT NOT NULL,
                delta_percent REAL NOT NULL,
                assessed_value REAL NOT NULL,
                year_built REAL
            )
            """
        )
        for row in rows:
            cell = h3.latlng_to_cell(row.latitude, row.longitude, resolution)
            connection.execute(
                """
                INSERT INTO changes (h3_id, delta_percent, assessed_value, year_built)
                VALUES (?, ?, ?, ?)
                """,
                (
                    cell,
                    float(row.total_delta_percent),
                    float(row.assessed_value),
                    None if row.year_built is None else float(row.year_built),
                ),
            )
            property_count += 1
        if not property_count:
            raise ValueError(f"No eligible properties found for assessment year {year}")

        connection.execute(
            "CREATE INDEX changes_cell_delta ON changes (h3_id, delta_percent)"
        )
        connection.execute(
            "CREATE INDEX changes_cell_assessed ON changes (h3_id, assessed_value)"
        )
        connection.execute(
            "CREATE INDEX changes_cell_year_built ON changes (h3_id, year_built)"
        )
        medians = connection.execute(
            """
            WITH ranked AS (
                SELECT h3_id, delta_percent, assessed_value,
                       ROW_NUMBER() OVER (
                           PARTITION BY h3_id ORDER BY delta_percent
                       ) AS delta_position,
                       ROW_NUMBER() OVER (
                           PARTITION BY h3_id ORDER BY assessed_value
                       ) AS assessed_position,
                       COUNT(*) OVER (PARTITION BY h3_id) AS n
                FROM changes
            ),
            cell_medians AS (
                SELECT h3_id,
                       AVG(CASE
                           WHEN delta_position IN ((n + 1) / 2, (n + 2) / 2)
                           THEN delta_percent
                       END) AS median_delta,
                       AVG(CASE
                           WHEN assessed_position IN ((n + 1) / 2, (n + 2) / 2)
                           THEN assessed_value
                       END) AS median_assessed_value,
                       MAX(n) AS property_count
                FROM ranked
                GROUP BY h3_id
            ),
            ranked_year_built AS (
                SELECT h3_id, year_built,
                       ROW_NUMBER() OVER (
                           PARTITION BY h3_id ORDER BY year_built
                       ) AS position,
                       COUNT(*) OVER (PARTITION BY h3_id) AS n
                FROM changes
                WHERE year_built IS NOT NULL AND year_built > 0
            ),
            year_built_medians AS (
                SELECT h3_id, AVG(year_built) AS median_year_built
                FROM ranked_year_built
                WHERE position IN ((n + 1) / 2, (n + 2) / 2)
                GROUP BY h3_id
            )
            SELECT cell_medians.h3_id, median_delta, median_assessed_value,
                   median_year_built, property_count
            FROM cell_medians
            LEFT JOIN year_built_medians USING (h3_id)
            ORDER BY cell_medians.h3_id
            """
        )
        cell_count = 0
        with open(output_path, "w", encoding="utf-8") as output:
            for cell, median_delta, median_assessed_value, median_year_built, count in medians:
                record = {
                    "assessment_year": year,
                    "h3_id": cell,
                    "h3_resolution": resolution,
                    "median_assessed_value": median_assessed_value,
                    "median_year_built": median_year_built,
                    "median_total_delta_percent": median_delta,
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

        query = f"""
            BEGIN TRANSACTION;
            DELETE FROM `{destination}` WHERE assessment_year = @year;
            INSERT INTO `{destination}`
                (assessment_year, h3_id, h3_resolution, median_assessed_value,
                 median_year_built,
                 median_total_delta_percent, property_count)
            SELECT assessment_year, h3_id, h3_resolution, median_assessed_value,
                   median_year_built, median_total_delta_percent, property_count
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
    parser.add_argument("--resolution", type=resolution_value, default=9)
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
