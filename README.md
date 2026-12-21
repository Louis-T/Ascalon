<img src="docs/images/ai-seal-small.svg" alt="Made with AI" width="120" height="120" align="right">

# Ascalon

[![CI](https://github.com/louis-t/ascalon/actions/workflows/ci.yml/badge.svg)](https://github.com/louis-t/ascalon/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Image](https://img.shields.io/badge/image-ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/louis-t/ascalon/pkgs/container/ascalon)

An HTTP API and a web page to create, fill, index and search [Lance](https://www.lancedb.com/)
tables stored on S3. One container, and nothing to keep but a bucket: AWS S3, or an
S3-compatible server such as [Garage](https://garagehq.deuxfleurs.fr).

![The rows of a table, with a filter](docs/screenshots/browse.png)

## Features

- **Tables that change while the server runs**: a key, any number of metadata columns, and
  zero or more vectors, which can be added later.
- **Search**: the rows nearest to a vector or to another row, with SQL filters, one by one
  or in batches.
- **Writes**: add or update rows by key, changing only the fields you send. Small writes
  are grouped into one commit.
- **Reads**: rows by their keys, or a whole table page by page, as it was at the first page.
- **Indexes**: built in the background and kept up to date. Large vectors are indexed
  without asking.
- **Cleaning**: small files and old versions are cleaned automatically, or on demand.
- **Web page**: browse and filter rows, find similar ones, change the structure, follow the
  activity and the space used on S3. It loads nothing from the internet.
- **Monitoring**: Prometheus metrics at `/metrics`, API reference at `/docs`.

| | |
|---|---|
| ![All tables and the state of the server](docs/screenshots/tables.png) | ![Columns, vectors and indexes](docs/screenshots/structure.png) |
| ![The last hour of activity](docs/screenshots/stats.png) | ![Settings and space used](docs/screenshots/settings.png) |

## Quick start

To try it, with a local Garage for storage:

```bash
git clone https://github.com/louis-t/ascalon.git && cd ascalon
docker compose up --build
```

With a bucket you already have:

```bash
docker run -d --name ascalon -p 127.0.0.1:8000:8000 \
  --restart unless-stopped --stop-timeout 90 \
  -e ASCALON_S3_URI=s3://my-bucket/tables \
  -e ASCALON_S3_REGION=eu-west-3 \
  -e ASCALON_S3_ACCESS_KEY=... \
  -e ASCALON_S3_SECRET_KEY=... \
  ghcr.io/louis-t/ascalon:latest
```

For another server than AWS, add `-e ASCALON_S3_ENDPOINT=https://s3.example.com`, and
`-e ASCALON_S3_ALLOW_HTTP=true` if it has no TLS.

Open <http://localhost:8000>. The API reference is at <http://localhost:8000/docs>.

## Before you deploy it

- **There is no login.** Anyone who reaches the server can read, change and drop every
  table. Keep it on a private network or behind an authenticating reverse proxy.
- **`ASCALON_UI_READ_ONLY=true` guards against accidents, it is not access control.** It
  hides what changes something from the web page. The API stays open.
- **Run exactly one instance per S3 prefix, and stop the old one before starting the new
  one**: no rolling update. Not every S3 server enforces the condition Lance relies on when
  two programs save at the same time (Garage does not), so rows reported as saved would be
  lost without an error. For the same reason, nothing else may write to these tables.
- **Give the container 90 seconds to stop**, as above: queued rows are saved first.

## Use

Create a table:

```bash
curl -X POST localhost:8000/tables -H 'content-type: application/json' -d '{
  "name": "artworks",
  "key": "id",
  "columns": {"id": "int64", "artist": "string", "year": "int32"},
  "vectors": {"image": {"dim": 3, "metric": "cosine"}}
}'
```

Column types: `string`, `int32`, `int64`, `float32`, `float64`, `bool`, `timestamp`,
`date`, `list<string>`, `list<int32>`, `list<int64>`. Metrics: `cosine`, `l2`, `dot`.

Add or change rows:

```bash
curl -X POST localhost:8000/tables/artworks/rows -H 'content-type: application/json' -d '{
  "rows": [{"id": 1, "artist": "Monet", "year": 1872, "image": [0.1, 0.2, 0.3]}]
}'
```

- `saved` (200) means the rows are on S3. `queued` (202) means they are still in
  memory, and lost if the server crashes. You get `queued` when you send
  `"wait": false`, or when saving takes longer than the write timeout.
- Rows are matched by key. Fields you leave out keep their value; `null` clears them.
- For large loads, send `ASCALON_BATCH_SIZE` rows (10,000) per request: smaller
  requests wait up to a second for others to share the commit.

Search. Filters are SQL conditions:

```bash
curl -X POST localhost:8000/tables/artworks/search -H 'content-type: application/json' -d '{
  "vector": "image", "query": [0.1, 0.2, 0.3], "filter": "year > 1800", "limit": 10
}'
```

Use `"key": 1` instead of `"query"` to find rows similar to row 1, or neither to
list rows. `search/batch` runs several searches at once.

Get rows by their keys, up to 10,000 at a time. There is one result per key, in the same
order, and it is `null` for a key that no row has:

```bash
curl localhost:8000/tables/artworks/rows/get -H 'content-type: application/json' -d '{"keys": [1, 2], "select": ["id", "artist"]}'
```

Change the table, at any time:

```bash
curl -X PUT localhost:8000/tables/artworks/vectors/text    -H 'content-type: application/json' -d '{"dim": 3}'
curl -X PUT localhost:8000/tables/artworks/columns/country -H 'content-type: application/json' -d '{"type": "string"}'
curl -X PUT localhost:8000/tables/artworks/indexes/artist  -H 'content-type: application/json' -d '{"type": "bitmap"}'
```

Delete rows with `rows/delete` and either `{"keys": [1]}` or `{"filter": "year < 1800"}`.

## Read a whole table

`scroll` returns every row, up to 10,000 at a time. Start with the columns and the page
size you want, both optional:

```bash
curl localhost:8000/tables/artworks/scroll -H 'content-type: application/json' -d '{"select": ["id", "artist"], "limit": 5000}'
```

Then send the `cursor` of each answer, alone, until it is `null`:

```bash
curl localhost:8000/tables/artworks/scroll -H 'content-type: application/json' -d '{"cursor": "eyJ0YWJsZSI6..."}'
```

- Every page shows the table as it was at the first one, even if it changes meanwhile.
- A cursor still works after a restart, and can be sent again if an answer was lost.
- There is no filter and no sorting. To filter, use `search`.
- A scroll expires when no page is asked for during `ASCALON_VERSION_RETENTION` (24 hours).
  The answer is then 410 `cursor_expired`: start again. A restart of Ascalon, or an
  `optimize` with `keep_seconds`, can make it expire earlier.

## Indexes

| Columns | Types |
| --- | --- |
| Metadata | `btree`, `bitmap` (few distinct values), `label_list` (lists) |
| Vectors | `ivf_pq` (small, default), `ivf_rq`, `ivf_hnsw_sq`, `ivf_flat` (exact distances, large) |

- A vector is indexed only when you ask, with `PUT .../indexes/{vector}`. Until
  then a search compares every row: fine for small tables, slow for large ones.
  A search that takes over a second this way logs a warning that says so.
- Building runs in the background: follow it with `GET /jobs/{id}`.
- **Writes to a table wait while one of its indexes is built.** Searches continue.
- `ivf_pq` compresses vectors, so results are approximate. If they are not good
  enough, raise `refine_factor` (say 10 to 50) and `nprobes` in the search, build
  with more `num_sub_vectors`, or use `ivf_hnsw_sq`. `"exact": true` skips the
  index, which lets you compare.

## Cleaning

Lance keeps old versions of a table, and small files pile up with small writes.
Ascalon cleans by itself: after `ASCALON_COMPACT_AFTER_COMMITS` commits, or when too
many rows are not indexed yet. To do it now:

```bash
curl localhost:8000/tables/artworks/maintenance       # what there is to clean
curl -X POST localhost:8000/tables/artworks/optimize  # clean
```

- This keeps the versions of the last 24 hours (`ASCALON_VERSION_RETENTION`), so it can
  use more space at first. With the body `{"keep_seconds": 60}` only the last minute is
  kept, which frees space at once but can break a search that runs for longer, and
  expires the scrolls in progress.
- It is a job, like an index build: writes to the table wait, searches continue, and
  `GET /jobs/{id}` ends with the number of bytes freed.
- A cleaning merges small files into files of half to all of `ASCALON_FILE_BYTES`, and
  leaves larger ones alone. It rewrites at most 16 such files at a time, 2 GB by
  default, so it neither keeps S3 busy nor takes much memory for long: the next one goes
  on. Smaller files spare an S3 server that slows down on large objects, as
  [Garage](https://garagehq.deuxfleurs.fr/documentation/reference-manual/known-issues/)
  does. Do not raise the setting on a table already cleaned: every file made until then
  would be merged again.
- When an automatic cleaning fails, the next one waits twice the maintenance interval,
  then twice as long at each new failure, up to an hour. A cleaning asked for runs
  at once, and a success ends the wait.

## Running notes

- The bucket must exist: Ascalon does not create it. The path inside it needs no
  preparation, it appears when Ascalon first starts.
- At startup, Ascalon waits up to a minute for S3 to answer. It stops at once, saying
  why in its last log line, if the bucket is missing or S3 refuses the credentials.
- It listens on port 8000 and runs as UID 10001. `/health` answers as long as the server
  runs, whatever the state of S3, which `/overview` tells.
- Nothing permanent is kept on the machine, but index builds need temporary disk
  space in `/tmp`.
- Memory: indexes are kept up to `ASCALON_INDEX_CACHE_BYTES`, and building one takes more:
  see [Measurements](#measurements).
- Images: `:latest` and `:X.Y.Z` for releases, `:main` for the main branch, on amd64 and
  arm64.

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `ASCALON_S3_URI` | required | `s3://bucket/prefix`, in a bucket that exists |
| `ASCALON_S3_ACCESS_KEY`, `ASCALON_S3_SECRET_KEY` | required | Credentials |
| `ASCALON_S3_ENDPOINT` | AWS | Address of an S3-compatible server |
| `ASCALON_S3_REGION` | `us-east-1` | Region |
| `ASCALON_S3_ALLOW_HTTP` | `false` | Accept an endpoint without TLS |
| `ASCALON_BATCH_SIZE` | `10000` | Rows that trigger a commit |
| `ASCALON_BATCH_MAX_WAIT` | `1` | Seconds before a smaller batch is saved |
| `ASCALON_WRITE_TIMEOUT` | `30` | Seconds before a waiting write answers `queued` |
| `ASCALON_QUEUE_LIMIT` | `100000` | Rows that may wait per table; beyond, 429 |
| `ASCALON_SHUTDOWN_TIMEOUT` | `60` | Seconds to save queued rows when stopping |
| `ASCALON_UNINDEXED_ROWS_LIMIT` | `50000` | Uncovered rows that trigger an index refresh |
| `ASCALON_COMPACT_AFTER_COMMITS` | `100` | Commits that trigger a compaction |
| `ASCALON_MAINTENANCE_INTERVAL` | `300` | Seconds between maintenance checks |
| `ASCALON_FILE_BYTES` | 128 MiB | Largest file a cleaning makes, at least 1 MiB |
| `ASCALON_VERSION_RETENTION` | `86400` | Seconds old versions are kept on S3 |
| `ASCALON_INDEX_CACHE_BYTES` | 4 GiB | Memory for indexes |
| `ASCALON_PREWARM` | `true` | Load vector indexes into memory ahead of searches |
| `ASCALON_UI_READ_ONLY` | `false` | Hide what changes something from the web page |

LanceDB reads up to 64 parts of a file from S3 at once, and gives each 30 seconds. On a
slow S3 server, such as Garage on spinning disks, a cleaning or an index build then
fails with `Failed to download range ... TimedOut` in the logs: set `LANCE_IO_THREADS`
lower, 8 for instance, so each part gets more of the bandwidth. `/info` shows its value.

Metrics for Prometheus are at `/metrics`, with LanceDB's own (`lance_...`) for S3
requests and caches. Watch `ascalon_rows_lost_total`: it counts rows given up after S3
failed repeatedly. `/overview` and `/stats` are what the web page shows, as JSON.

## Development

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
uv run playwright install chromium   # for the tests of the web page
uv run ruff check && uv run pyright
uv run pytest tests/unit          # no Docker
uv run pytest                     # everything, against Garage in Docker
```

The designs are in [docs/superpowers/specs](docs/superpowers/specs). The web page is plain
JavaScript with Preact, in `src/ascalon/ui`, without a build step.

To release, set the version and push its tag. The tests run, then the image is published:

```bash
uv version 0.2.0
git commit -am "Release 0.2.0" && git tag v0.2.0 && git push origin main v0.2.0
```

### Measurements

With 100,000 rows in 20 files, `/overview` and `/maintenance` answer in about 5 ms.
`/versions` reads one file per version, so it is slow on a table that changes often.
`/storage` lists every file: 0.5 s for 20,000 files. Its answer is kept for a minute.

From `tests/load/load.py` on 12 December 2026: 1 million synthetic vectors of 512
dimensions, 24 CPU cores, Garage on the same machine, 10 results per search. Recall is
the share of the exact results that the index found, over 10 searches.

- Writing: 11,400 rows per second in requests of 10,000, 1.4 GiB of memory at peak.

| Index | Build | Memory peak | `refine_factor` | Median search | Recall |
| --- | --- | --- | --- | --- | --- |
| `ivf_pq` | 55 s | 3.0 GiB | 1 | 19 ms | 0.50 |
| | | | 10 | 83 ms | 0.87 |
| | | | 50 | 349 ms | 0.99 |
| `ivf_hnsw_sq` | 57 s | 5.5 GiB | 1 | 19 ms | 0.99 |
| `ivf_flat` | 17 s | 6.0 GiB | 1 | 21 ms | 1.00 |

Real embeddings will give other recall values, so measure yours with `"exact": true`.
10 million rows have not been tested: the machine lacked the disk space.

```bash
uv run python tests/load/load.py --rows 1000000 --index ivf_pq ivf_hnsw_sq \
  --container ascalon-ascalon-1
```

## License

[Apache-2.0](LICENSE). Bundles [Preact](https://preactjs.com) (MIT),
[htm](https://github.com/developit/htm) (Apache-2.0) and
[uPlot](https://github.com/leeoniya/uPlot) (MIT).
