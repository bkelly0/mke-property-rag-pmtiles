# json-to-pmtiles Cloud Run Job

A Cloud Run Job that downloads a GeoJSON `FeatureCollection` (e.g. MapLibre-format)
JSON file from Cloud Storage, converts it to [PMTiles](https://github.com/protomaps/PMTiles)
using [tippecanoe](https://github.com/felt/tippecanoe), and uploads the resulting
`.pmtiles` file back to Cloud Storage.

## Files

- [Dockerfile](Dockerfile) — builds tippecanoe from source and packages it with the Python job.
- [main.py](main.py) — downloads input, runs tippecanoe, uploads output.
- [requirements.txt](requirements.txt) — Python dependencies.
- [cloudbuild.yaml](cloudbuild.yaml) — builds the image and deploys all three Cloud Run Jobs with Cloud Build.

## Configuration

The job reads these environment variables at runtime:

| Variable | Required | Description |
|---|---|---|
| `YEAR` | yes | Four-digit assessment year used in the input and output filenames |
| `SOURCE_BUCKET` | yes | Source bucket name (without `gs://` or a path); reads `deltas_{YEAR}.json` |
| `DEST_BUCKET` | yes | Destination bucket name (without `gs://` or a path); writes `mke_map_{YEAR}.pmtiles` |
| `LAYER_NAME` | no | Tileset layer name (default: `data`) |
| `MIN_ZOOM` | no | Passed to tippecanoe as `-z` |
| `MAX_ZOOM` | no | Passed to tippecanoe as `-Z` |
| `TIPPECANOE_EXTRA_ARGS` | no | Extra space-separated tippecanoe flags, e.g. `--drop-densest-as-needed` |

## Deploy

Requires the [gcloud CLI](https://cloud.google.com/sdk/gcloud) authenticated against your project,
with the Cloud Build, Artifact Registry, and Cloud Run APIs enabled, and an Artifact Registry
docker repository already created:

```bash
gcloud artifacts repositories create cloud-run-jobs \
  --project my-project --location us-central1 --repository-format=docker
```

Then build and deploy with Cloud Build:

```bash
gcloud builds submit --config cloudbuild.yaml --project my-project .
```

Override the region, repo, or job name via substitutions:

```bash
gcloud builds submit --config cloudbuild.yaml --project my-project \
  --substitutions=_REGION=us-central1,_REPO=cloud-run-jobs,_JOB_NAME=json-to-pmtiles .
```

This builds the container, pushes it to Artifact Registry, and creates (or updates) a Cloud Run
Job named `json-to-pmtiles`, plus a separate H3 aggregation job named
`mke-property-h3`, and an H3 PMTiles job named `mke-property-h3-pmtiles`.
Deploying does not execute the jobs.
Set the property job's deployment defaults with the `_YEAR`, `_SOURCE_BUCKET`,
and `_DEST_BUCKET` substitutions, or provide them when executing the job.

## Run

```bash
gcloud run jobs execute json-to-pmtiles \
  --project my-project --region us-central1 \
  --update-env-vars=YEAR=2026,SOURCE_BUCKET=my-src-bucket,DEST_BUCKET=my-dest-bucket
```

## Permissions

The Cloud Run Job's runtime service account needs:

- `roles/storage.objectViewer` (or equivalent) on the source bucket
- `roles/storage.objectCreator` (or equivalent) on the destination bucket

## Local testing

```bash
docker build -t json-to-pmtiles .
docker run --rm \
  -e YEAR=2026 \
  -e SOURCE_BUCKET=my-src-bucket \
  -e DEST_BUCKET=my-dest-bucket \
  -v $HOME/.config/gcloud:/root/.config/gcloud:ro \
  json-to-pmtiles
```

## Aggregate property changes into H3 cells

`aggregate_h3.py` is a separate job that reads the assessment and location
tables directly from BigQuery. It assigns each property centroid to one H3 cell
and writes the median assessed value and the exact median of the individually
rounded `total_delta_percent` values, matching the calculation in the property
export. It does not create PMTiles or modify the existing property-tiles job.

Cloud Build deploys this as `mke-property-h3` using the same image and runtime
service account as the PMTiles job, with `python` as the command and
`aggregate_h3.py --year 2026 --resolution 10` as the arguments. It uses 1 GiB
of memory, one CPU, and a one-hour timeout. Override the job name, assessment
year, or resolution with `_H3_JOB_NAME`, `_H3_YEAR`, and `_H3_RESOLUTION`
Cloud Build substitutions.

After deploying, execute it with:

```bash
gcloud run jobs execute mke-property-h3 \
  --project my-project --region us-central1 --wait
```

To override the year and resolution for one execution:

```bash
gcloud run jobs execute mke-property-h3 \
  --project my-project --region us-central1 \
  --args=aggregate_h3.py,--year,2027,--resolution,10 --wait
```

The runtime service account must have the BigQuery permissions described below;
Cloud Build does not grant those permissions.

Install the requirements and authenticate with
[Application Default Credentials](https://cloud.google.com/docs/authentication/provide-credentials-adc),
then run:

```bash
python aggregate_h3.py --year 2026 --resolution 10
```

By default, the source tables are `bkelly-portfolio.mke_rag_demo.mprop_master`
and `bkelly-portfolio.mke_rag_demo.property_locations`; the destination is
`bkelly-portfolio.mke_rag_demo.h3`. Override them with `--master-table`,
`--locations-table`, and `--destination`, each in `project.dataset.table`
format. The BigQuery job and all tables must be in compatible locations.

The destination contains `assessment_year` (STRING), `h3_id` (STRING),
`h3_resolution` (INT64), `median_assessed_value` (FLOAT64),
`median_year_built` (FLOAT64), `median_total_delta_percent` (FLOAT64), and
`property_count` (INT64).
`median_assessed_value` is the median current total assessed value
(`m.c_a_total`) for properties in the cell. The H3 resolution is also encoded
in the cell ID. The destination table is managed externally (for example, by
Terraform) and must have this schema before the job runs; the script does not
create or alter the destination table. Existing rows for other years remain
unchanged, and may have NULL in `median_assessed_value` until those years are
rerun.
`median_year_built` is the median of non-NULL `m.yr_built` values; cells with
no known build years have NULL. As with other medians, an even number of known
years produces the average of the two middle values.
Each run atomically **replaces all rows
for the selected year**, including results from any previous resolution, and
preserves other years. An empty source result fails without deleting existing
rows. For an even number of properties, the median is the average of the two
middle values.

The script streams query results into SQLite and uses temporary SQLite and JSON
Lines files rather than keeping all property values in Python memory. Use
`--temp-dir` to choose a location with sufficient disk space. Cloud Run's
default writable filesystem is memory-backed, so running this there does not
by itself avoid memory pressure; use suitable disk-backed storage or provision
enough memory. The image includes the script, but its normal entrypoint remains
the PMTiles job.

The runtime identity needs permission to run BigQuery jobs, read both source
tables, and create, load, update, and delete tables in the destination dataset.
The script uses a temporary staging table with a one-day expiration and deletes
it after the run.

## Create H3 PMTiles

`h3_pmtiles.py` reads the H3 table for the selected assessment year and resolution,
streams cell boundaries into GeoJSON polygons, runs Tippecanoe, and uploads the
second PMTiles file. Run the aggregation job first; the jobs are not automatically
chained. Rows with NULL `h3_resolution` must be regenerated by the aggregation job.

Cloud Build deploys `mke-property-h3-pmtiles` using the same image and service
account, with layer name `h3`. It uses `_H3_YEAR` and `_H3_RESOLUTION` and accepts
`_H3_PMTILES_JOB_NAME` and `_DEST_BUCKET` substitutions. The destination bucket
defaults to empty because no bucket is assumed; set it at build time or execution time:

```bash
gcloud run jobs execute mke-property-h3-pmtiles \
  --project my-project --region us-central1 \
  --update-env-vars=DEST_BUCKET=my-dest-bucket --wait
```

`DEST_BUCKET` is required and must be a bucket name without `gs://` or a path.
The output is named `h3_{year}.pmtiles` using the `--year` argument.
`LAYER_NAME`, `MIN_ZOOM`, `MAX_ZOOM`, and
`TIPPECANOE_EXTRA_ARGS` use the existing converter's settings. H3 resolution is
not a map zoom level. Override `--year`, `--resolution`, or `--table` by supplying
the full argument list with `gcloud run jobs execute --args`.

Each polygon carries `assessment_year`, `h3_id`, `h3_resolution`,
`median_assessed_value`, `median_year_built`, `median_total_delta_percent`,
`property_count`, and `intensity` (the median,
for compatibility with the property layer's styling). Empty results and failed
conversions fail the job without uploading a replacement. The job needs BigQuery
job and table-read permissions plus permission to write the destination object
(including overwrite permissions when replacing an existing file).

GeoJSON is streamed rather than held in Python memory, but Cloud Run's temporary
filesystem is memory-backed and Tippecanoe also uses memory. The job starts with
1 GiB; adjust resources for the size of your tileset.
