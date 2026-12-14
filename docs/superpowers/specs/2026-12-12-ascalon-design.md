# Ascalon design

Status: approved 2026-12-12, then updated with the results of the experiments
(LanceDB 0.42.1 against Garage 2.6.0). Nothing is built yet.

Markers: **[call]** = decided by the author, not by the owner. **[tested]** =
confirmed by an experiment. **[changed]** = differs from the approved text because
of an experiment or a gap found while planning.

## Intent

Ascalon is an API, and later a UI, over Lance tables stored on S3. It creates,
changes, fills, indexes and searches any number of tables, without knowing in
advance what they contain.

This is a new project. No code, API, configuration, dependency choice or test
from the app currently in this repository is reused or used as a reference.

Tables range from a few rows to tens of millions.

## Goals

- Any number of tables, created, changed and dropped while the server runs.
- A table has metadata columns and zero or more vectors.
- Vectors and columns can be added to a filled table; they start empty.
- Metadata and vector indexes can be added, changed and removed at any time.
- Ascalon builds and maintains the indexes itself.
- Writes are batched. Searches combine a vector with metadata filters.
- Extensive tests, with end-to-end tests against a Dockerized Garage.

## Non-goals

- Tables or indexes on local disk. Everything is on S3.
- Low search latency. It is a bonus.
- Compatibility with, or data migration from, the app currently in the repository.
- Surviving a shutdown mid-index: the build may be lost and started again.
- In this project: the UI (second project, same API), login, full-text and
  hybrid search, computing embeddings, more than one running instance. **[call]**

## What would make this a failure

- Rows acknowledged as saved, then lost.
- Code or configuration that knows about one particular dataset.
- An API that needs a manual for everyday use.

## Constraint: one writer

Lance commits by creating a manifest only if it does not exist yet. Garage
ignores that condition, and Lance's documentation says concurrent writers on
Garage can silently lose acknowledged data. Garage's fix is an open pull request
and is described as best-effort. **[tested]** With 8 concurrent inserts at a time,
120 were acknowledged and 15 were present, even through one shared connection. So:

- Ascalon is **one process, one Uvicorn worker, one instance per bucket/prefix**.
- Every change to a table (rows, schema, index, compaction, cleanup) holds that
  table's write lock. Different tables do not block each other.
- Searches and reads never take the lock.
- A change that has started is never cancelled, even if its caller disconnects:
  the lock is held until Lance answers.
- A schema change or a drop that cannot get the lock within the write timeout,
  because an index is building, returns 409 `table_busy`. **[changed]**
- Deployments stop the old instance before starting the new one. No rolling
  update. Nothing else may write to the same tables.

Consequence: **while an index is building, writes to that table wait.** Searches
continue. Index builds run in LanceDB's native threads inside the process, not
in a separate process, which would be a second writer.

Later option if waiting becomes a problem: Lance can build an index without
publishing it, so only the final commit would need the lock. Not in the first
version. **[call]**

## Architecture

All chosen fresh for this project: **[call]**

- **Python 3.13.** LanceDB has a complete async Python API and does its heavy
  work in native threads, so a faster language would gain little here.
- **LanceDB 0.42.1**, the current version, pinned.
- **FastAPI and Pydantic** for the API and its generated documentation.
- **uv** with `pyproject.toml` and a lock file; **ruff** for lint and format;
  **pyright** for types; **pytest** for tests.
- `src/ascalon/` for code, `tests/unit`, `tests/integration`, `tests/e2e`.
- A multi-stage Docker image that runs as a non-root user.

| Part | Job |
| --- | --- |
| API | Validates requests, returns results and errors |
| Table service | Creates and changes tables; owns one write lock per table |
| Registry | What Lance does not record: key, vector metrics, requested indexes |
| Batcher | One queue per table; groups rows into upserts |
| Indexer | Builds, refreshes and compacts; compares requested with actual |
| Search | Turns a request into a Lance query |

The registry holds the key, the metric of each vector and the requested indexes.
It is a small Lance table named `_ascalon` in the same bucket, hidden
from the API. Schema, row counts and existing indexes are always read from Lance
so there is one source of truth. **[call]**

A Lance table that Ascalon did not create is listed and searchable. Writes to it
are refused until its key is set with `PATCH /tables/{table}`. **[call]**

## Data model

- **Key:** one required `int64` or `string` column, unique, fixed at creation.
- **Column types:** `string`, `int32`, `int64`, `float32`, `float64`, `bool`,
  `timestamp`, `date`, and `list<...>` of string or integer. **[call]**
- **Vector:** name, dimension, metric (`cosine`, `l2`, `dot`). Stored as float32.
  Dimension and metric are fixed; to change them, drop the vector and add it
  again. **[call]**
- Everything except the key may be null.
- Rows with a null vector are stored, and never returned by a search on that
  vector. **[tested]**
- Vectors must have the right dimension and finite values. A zero vector is
  refused when the metric is cosine, which is undefined for it. **[changed]**
- Names match `[a-z][a-z0-9_]{0,62}`.

## API

The shape follows Qdrant: resources under a collection, named vectors, an upsert
that can wait, one query endpoint, batch search. Filters are Lance SQL strings
instead of a JSON filter language, so there is nothing to translate or learn.

| Method and path | Purpose |
| --- | --- |
| `GET /tables` | List tables with row counts |
| `POST /tables` | Create a table |
| `GET /tables/{table}` | Schema, row count, pending rows, index states |
| `PATCH /tables/{table}` | Set the key of a table Ascalon did not create |
| `DELETE /tables/{table}` | Drop a table |
| `PUT /tables/{table}/columns/{name}` | Add a column |
| `DELETE /tables/{table}/columns/{name}` | Drop a column |
| `PUT /tables/{table}/vectors/{name}` | Add a vector |
| `DELETE /tables/{table}/vectors/{name}` | Drop a vector |
| `PUT /tables/{table}/indexes/{column}` | Create, change or rebuild an index |
| `DELETE /tables/{table}/indexes/{column}` | Drop an index |
| `POST /tables/{table}/rows` | Upsert rows |
| `POST /tables/{table}/rows/delete` | Delete by keys or by filter |
| `POST /tables/{table}/search` | Search, or browse when no vector is given |
| `POST /tables/{table}/search/batch` | Several searches in one request |
| `POST /tables/{table}/count` | Count, optionally with a filter |
| `POST /tables/{table}/optimize` | Compact, refresh indexes, clean old versions |
| `GET /jobs`, `GET /jobs/{id}` | Follow index and optimize jobs |
| `GET /health`, `GET /metrics` | Liveness and Prometheus metrics |

Create a table:

```json
{
  "name": "artworks",
  "key": "id",
  "columns": {"id": "int64", "artist": "string", "year": "int32"},
  "vectors": {"image": {"dim": 512, "metric": "cosine"}},
  "indexes": {"artist": {"type": "btree"}}
}
```

Upsert rows:

```json
{"wait": true, "rows": [{"id": 1, "artist": "Monet", "image": [0.1, 0.2]}]}
```

Search:

```json
{
  "vector": "image",
  "query": [0.1, 0.2],
  "filter": "year > 1900",
  "select": ["id", "artist"],
  "limit": 10
}
```

- `"key": 42` in place of `"query"` searches with that row's own vector and
  leaves the row out of the results.
- With neither, the endpoint lists rows that match `filter`, with `limit` and
  `offset`.
- Optional tuning: `nprobes`, `refine_factor`, `exact` (skip the index).
- Vector results carry `_distance`. Vectors are returned only when selected.
- Filters apply before the vector search, so `limit` is honoured.
- Errors use one shape, `{"error": {"code", "message"}}`: 404 unknown table or
  column, 409 conflict, 422 invalid input, 429 queue full, 503 S3 unreachable.
- Dropping a column or vector also drops its index. The key cannot be dropped.

## Writes

1. Rows are validated against the table schema. One bad row rejects the request
   and names the row.
2. Rows join the table's queue. It is flushed when it reaches the batch size or
   the oldest row reaches the maximum wait.
3. A flush takes the write lock, merges rows that share a key, and upserts with
   one Lance commit per distinct set of fields. **[changed]**

- **Waiting:** by default the reply is sent after the commit (200). With
  `"wait": false` the reply is immediate (202) and the rows can be lost in a
  crash.
- **Timeout:** if a waiting request exceeds the write timeout, for example
  because an index is building, it gets 202 with `"status": "queued"`, never a
  false success. Resending is safe because writes are upserts.
- **Omitted fields:** for an existing key they keep their value; for a new key
  they are null. An explicit null clears the field. This is how a new vector is
  filled without resending the rest.
- **Order:** the last write wins for each key and field. A delete first flushes
  the rows queued before it.
- **Failure:** a failed flush is retried with backoff, then reported to waiting
  callers and counted in metrics. Failed rows are not kept forever.
- **Limits:** queues have a maximum size; past it, requests get 429.
- **Shutdown:** queues are flushed before exit, within a time limit.

Implementation notes:

- The key always gets a BTREE index, created automatically. Without one, an
  upsert can load the whole table into memory.
- Lance can upsert a subset of columns, including new keys. **[tested]**
- Its cost follows the number of fragments touched, not the number of rows. On
  1 million rows, filling a 512-dimension vector took 1.8 s for 1,000 random
  rows and 6.1 s for 100,000. Large fills should use large batches.
- Clearing a vector needs `on_bad_vectors="null"`. That option also hides bad
  vectors, so Ascalon validates them itself first. **[tested]**

## Indexes

- **Metadata:** `btree`, `bitmap`, `label_list` (for list columns).
- **Vector:** `ivf_pq` by default, or `ivf_flat`, `ivf_rq`, `ivf_hnsw_sq`.
  Parameters are optional and default to LanceDB's. The metric comes from the
  vector. **[call]**
- One index per column. **[call]**
- `PUT .../indexes/{column}` records the request, then returns 202 with a job.
  The same call with the same body rebuilds the index.
- Every vector is indexed automatically once it has enough non-null rows
  (default 100,000). Smaller ones are scanned. An explicit request overrides the
  threshold and builds at any size above zero non-null rows; until then it stays
  `pending`. **[changed]**
- A vector index trained on few rows becomes poor as the table grows. It is
  rebuilt once the column holds 4 times the rows it was trained on. **[changed]**
- Deleting the index of a vector also turns off automatic indexing for it, until
  an index is requested again. **[changed]**
- States: `pending`, `building`, `ready`, `failed` (with the error), plus the
  number of rows not yet covered.
- Rows not covered by an index are still found by searches, more slowly.
- One build runs at a time across all tables, to limit memory. **[call]**

A maintenance loop (default every 5 minutes) and every startup do the same thing:
compare requested indexes with those in Lance, build what is missing, refresh an
index with too many uncovered rows, compact after many commits, and remove
versions older than the retention period (default 1 day). A failed build is
retried at the next startup or on request, not in a loop.

Jobs are kept in memory only. After a restart the list is empty and the
comparison above recreates the work.

Index cache size is configurable. After startup and each build, Ascalon asks
LanceDB to preload vector indexes if `ASCALON_PREWARM` is on (the default).
**[tested]** It works in the open-source library: the first search took 0.10 s
instead of 0.21 s on 1 million rows against a local Garage.

Measured on 24 cores: an IVF_PQ build over 1 million 512-dimension vectors took
40 s, with a 7.6 GB memory peak that includes full-scan searches running at the
same time. Those searches took up to 5.9 s. The API stayed responsive.

## Configuration

Environment variables prefixed with `ASCALON_`; none describe a dataset.

| Group | Settings |
| --- | --- |
| S3 | URI (`s3://bucket/prefix`), endpoint, region, access key, secret, allow HTTP |
| Writes | batch size, maximum wait, write timeout, queue limit |
| Indexing | automatic threshold, uncovered rows limit, maintenance interval |
| Storage | version retention, index cache size, prewarm |

Any S3-compatible store should work; Garage is the one tested. Secrets are never
logged or returned.

## Tests

`docker compose` is enough to run everything, locally and in CI. No test uses a
local-disk table or a real S3 account.

- **Unit:** schema validation, batching (size, time, order, merging partial
  rows), index decisions, configuration. No S3.
- **Integration:** table service, batcher and indexer against Garage.
- **End to end:** the built Ascalon image and a pinned Garage image, driven only
  over HTTP.

End-to-end scenarios that must exist:

1. Create a table with zero, one and several vectors; use several tables at once.
2. Add a vector to a filled table, search it empty, fill part of it, search.
3. Add, change and drop metadata indexes; results stay the same throughout.
4. Upsert, partial upsert, explicit null, duplicate keys, deletes.
5. Filtered vector search, search by key, browsing, batch search.
6. An indexed search finds nearly the same rows as an exact one (recall
   threshold), including rows added after the build.
7. Many concurrent writers through the API: every acknowledged row is present.
   This protects against the Garage commit problem.
8. Writes sent during an index build are applied afterwards.
9. Kill the container after acknowledged writes: none are lost. Kill it during
   an index build: the table is readable and the build restarts.
10. Garage goes down and returns: clear errors, then recovery.
11. Every documented error code.

A separate load script, not run on each commit, fills a table with 10 million
512-dimension rows and reports write rate, build time, peak memory and search
time. This gives the memory requirement for production.

## Order of work

1. Experiments against Garage, outside the project. Done.
2. Empty the repository (its history stays in git), then set up the new project:
   packaging, lint, types, Docker image, compose file with Garage, CI.
3. Tables, columns and vectors.
4. Writes and batching.
5. Search.
6. Indexing and maintenance.
7. Load test and a new README.

## Left to the builder

Module layout, libraries not named here, default values not given
here, metric names, and how Garage is initialised in tests.
