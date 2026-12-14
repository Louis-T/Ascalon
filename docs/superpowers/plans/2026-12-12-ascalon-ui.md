# Ascalon UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A web UI, served by Ascalon, to browse and manage tables, clean them, and watch the server.

**Architecture:** Static Preact + `htm` modules in `src/ascalon/ui/` call the existing JSON API. Four read endpoints are added (`/overview`, `/tables/{table}/maintenance`, `/stats`, `/ui/config`); jobs gain a `result`. A sampler task keeps one hour of statistics in memory.

**Tech Stack:** FastAPI, LanceDB 0.42.1, htm 3.1.1 (its standalone file contains Preact and its hooks), uPlot 1.6.32, Playwright for Python (tests only).

**Spec:** `docs/superpowers/specs/2026-12-12-ascalon-ui-design.md`. Read it first; what each page shows lives there.

## Global Constraints

- Work on branch `ui`. Commit at the end of each task. Do not push.
- Every write to a Lance table goes through `Store.mutate`.
- No build step, no Node. The page requests nothing outside Ascalon.
- The UI uses relative addresses (`tables/x`, not `/tables/x`) and fragment routes.
- Table content is rendered as text. `dangerouslySetInnerHTML` is never used.
- UI responses carry `Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'`.
- Existing API calls keep their behaviour and shape; only additions.
- Typing the name confirms dropping a table, column or vector. A simple confirmation covers removing an index and "Free space now".
- LanceDB's `delete_unverified` is never used.

## Review Focus

- An `int64` key above 2^53 is shown and searched exactly (Task 4).
- Metadata containing HTML is shown as text (Task 4).
- A slow answer for an old page or filter arrives after a newer one: it is ignored (Task 4).
- A table is dropped elsewhere while its page is open: a clear message, no blank page (Task 5).
- S3 stops while the UI is open: Home says so within 10 seconds and recovers by itself (Task 6).

## File Structure

| File | Responsibility |
| --- | --- |
| `src/ascalon/indexer.py` (modify) | Job results, `keep_seconds`, maintenance report |
| `src/ascalon/stats.py` (create) | Sampler, one hour of points, LanceDB counters |
| `src/ascalon/metrics.py` (modify) | Search counter, LanceDB counters for Prometheus |
| `src/ascalon/api.py` (modify) | New endpoints, page and files of the UI |
| `src/ascalon/ui/index.html`, `style.css` | Page shell, styles (light and dark) |
| `src/ascalon/ui/app.js` | Fragment router, navigation, loads the configuration |
| `src/ascalon/ui/api.js` | `fetch` wrapper, exact integers, errors |
| `src/ascalon/ui/common.js` | `useLoad`, confirm dialogs, error box, formatting |
| `src/ascalon/ui/{home,create,browse,structure,maintenance,stats}.js` | One page or tab each |
| `src/ascalon/ui/vendor/` | Library copies with licences and a `README.md` giving versions |
| `tests/ui/` | Playwright tests |

---

### Task 1: Cleaning in the API

**Files:** Modify `src/ascalon/indexer.py`, `src/ascalon/api.py`. Test `tests/integration/test_indexes.py`, `tests/e2e/test_indexes.py`.

**Interfaces:**
- Produces: `Indexer.optimize(table: str, keep_seconds: float | None = None) -> Job`; `Job.keep_seconds: float | None`; `Job.result: dict[str, int] | None` with keys `files_merged`, `versions_deleted`, `bytes_freed`; `Indexer.maintenance(table: str) -> dict[str, Any]` with keys `bytes`, `files`, `small_files`, `deleted_rows`, `unindexed_rows`, `versions`, `needs_cleaning`, `last_optimize` (Job or null); `needs_cleaning(rows: int, deleted: int, small_files: int, unindexed: int, limit: int) -> bool`.

- [ ] **Step 1: Write the failing tests**
  - `test_needs_cleaning` (unit, `tests/unit/test_indexer.py`), limit 50: `(1000, 0, 19, 0)` false, `(1000, 0, 20, 0)` true, `(900, 100, 0, 0)` false, `(899, 101, 0, 0)` true, `(1000, 0, 0, 50)` false, `(1000, 0, 0, 51)` true, all zeros false.
  - `test_optimize_reports_its_result`: after 5 separate commits, `optimize("t")` ends `done` with `files_merged == 5`, `versions_deleted == 0`, `bytes_freed == 0`.
  - `test_free_space_deletes_old_versions`: patch the handle's `optimize` to record its arguments; `keep_seconds=60` passes `timedelta(seconds=60)`, none passes `version_retention`.
  - `test_jobs_with_other_retention_are_kept_apart`: two queued optimizes with and without `keep_seconds` have different ids; two identical ones share an id.
  - `test_maintenance_report`: after commits and a partial delete, the report has the exact `deleted_rows`, `versions > 1`, and `last_optimize` null, then the finished job.
  - e2e: `POST /optimize` without a body returns 202; `{"keep_seconds": 59}` returns 422; `{"keep_seconds": 60}` returns 202; `GET /maintenance` on an unknown table returns 404.
- [ ] **Step 2: Run them.** `uv run pytest -q tests/unit/test_indexer.py tests/integration/test_indexes.py`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** `unindexed_rows` sums `num_unindexed_rows` over the indexes. `_enqueue` compares `keep_seconds` too. `_optimize` returns the result from `OptimizeStats`.
- [ ] **Step 4: Run** the same command and `uv run pytest -q tests/e2e/test_indexes.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: cleaning report, job results and shorter retention on request`.

### Task 2: Statistics and overview

**Files:** Create `src/ascalon/stats.py`, `tests/unit/test_stats.py`, `tests/integration/test_stats.py`, `tests/e2e/test_stats.py`. Modify `metrics.py`, `api.py`, `search.py`, `store.py` (keep the LanceDB session as `Store.session`).

**Interfaces:**
- Produces: `metrics.SEARCHES` (`ascalon_searches_total`, one per search, a batch of n counts n); `Sampler(store: Store)` with `start()`, `close()`, `points() -> list[dict]`; `quantile(before: Sequence[float], after: Sequence[float], bounds: Sequence[float], q: float) -> float | None` over cumulative histogram buckets.
- `GET /stats` returns `{"interval": 5, "points": [...]}`. Point keys: `time`, `searches`, `rows_saved`, `errors`, `search_p50`, `search_p95`, `write_p50`, `write_p95`, `memory_bytes`, `cache_bytes`, `cache_hit_rate`, `s3_requests`, `s3_bytes`, `s3_errors`. Rates are per second; a value without data is null.
- `GET /overview` returns `{"storage": "ok" | "unavailable", "tables": [{"name", "key", "rows", "bytes", "pending_rows", "indexes": {"ready", "pending", "building", "failed"}, "needs_cleaning", "error"}]}`.

- [ ] **Step 1: Write the failing tests**
  - `test_quantile`: bounds `(1, 2, inf)`, before zeros; after `(10, 10, 10)` gives 0.5 for q 0.5; after `(0, 10, 10)` gives 1.5; no new observations gives None; everything in the last bucket gives 2.
  - `test_points_are_limited_to_one_hour`: 721 samples keep 720, the oldest gone.
  - `test_rates_use_real_elapsed_time`: 20 searches in 10 seconds is 2 per second.
  - `test_s3_and_cache_counters_move` (Garage): after a write and two searches, `s3_requests > 0`, `s3_bytes > 0` and `cache_hit_rate` is between 0 and 1.
  - e2e: a batch of 3 searches raises `ascalon_searches_total` by 3; `/metrics` contains `lance_object_store_requests_total`; `/overview` lists a table with its rows and size; `/stats` gets a point within 10 seconds.
  - `test_unreadable_table_does_not_hide_the_others`: one table raising on open has `error`, the other is complete.
  - `test_overview_without_storage` in `tests/e2e/test_failures.py`: with Garage stopped, 200 and `"storage": "unavailable"` within 8 seconds.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Register LanceDB's recorder with `lancedb._lancedb.register_lancedb_metrics_recorder()` before the first connection, read it with `snapshot_lancedb_metrics()`, and expose its counters and gauges through a Prometheus custom collector. Hit rate comes from `lance_cache_lookups_total` by `outcome`. Memory is `VmRSS` in `/proc/self/status`, null elsewhere. The 5-second limit on `/overview` abandons the wait and never cancels a Lance write.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: statistics and overview`.

### Task 3: Page shell and Home

**Files:** Create `src/ascalon/ui/{index.html,style.css,app.js,api.js,common.js,home.js}`, `src/ascalon/ui/vendor/`, `tests/ui/{conftest.py,test_home.py}`. Modify `api.py`, `config.py`, `pyproject.toml`, `tests/conftest.py`.

**Interfaces:**
- Produces, Python: `Settings.ui_read_only: bool = False`; `GET /`, `/ui/{file}`, `GET /ui/config` returning `{"read_only": bool}`.
- Produces, `api.js`: `get(path)`, `post(path, body)`, `put(path, body)`, `patch(path, body)`, `del(path)`; failures throw `ApiError` with `status`, `code`, `message`. `parse(text)` and `stringify(value)` keep integers beyond 2^53 as `BigInt`, using `JSON.parse` source access and `JSON.rawJSON`.
- Produces, `common.js`: `useLoad(load, deps, refreshMs) -> {data, error, loading, reload}`, which ignores answers to outdated calls; `ConfirmName({title, name, onConfirm, onClose})`; `Confirm({title, text, onConfirm, onClose})`; `ErrorBox({error})`; `bytes(n)`; `number(n)`.
- Produces, tests: marker `ui`; fixture `page` that fails the test on a console error, an uncaught exception, or a request to another host. Tests that provoke an HTTP error allow that status with `page.allowed`.

- [ ] **Step 1: Write the failing tests**
  - `test_page_headers`: `/` is HTML with the exact policy above; `/ui/app.js` is JavaScript; `/ui/../config.py` is 404.
  - `test_home_lists_tables`: name, rows and totals are visible; clicking opens `#/tables/{name}`.
  - `test_home_without_tables`: an explanation and the New table button.
  - `test_home_flags_cleaning`: 20 one-row commits show "needs cleaning".
- [ ] **Step 2: Run** `uv run playwright install chromium`, then `uv run pytest -q tests/ui`. Expected: FAIL.
- [ ] **Step 3: Implement.** Home refreshes every 5 seconds. Interactive controls are real buttons, links and labelled inputs; dialogs use `<dialog>`.
- [ ] **Step 4: Run** `uv run pytest -q tests/ui`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: web page with the list of tables`.

### Task 4: New table and Browse

**Files:** Create `src/ascalon/ui/{create,browse}.js`, `tests/ui/{test_create,test_browse}.py`.

**Interfaces:** Consumes `api.js` and `common.js` from Task 3. Routes `#/new` and `#/tables/{name}`.

- [ ] **Step 1: Write the failing tests**
  - `test_create_table_with_two_vectors`: the API describes exactly what was entered, and the new table's page opens.
  - `test_create_error_keeps_the_form`: an existing name shows the API's message and every input keeps its value.
  - `test_pages_and_filter`: 120 rows give 50, 50, 20; filter `year > 1900` shows the matching count and returns to the first page; a wrong filter shows the API's message.
  - `test_late_answer_is_ignored`: delay the first filter's response; the second filter's rows stay.
  - `test_row_details`: all metadata, long text complete, filled and empty vectors told apart.
  - `test_find_similar`: nearest first with distances, the row itself absent, the filter respected.
  - `test_search_by_pasted_vector`: correct order; a wrong length shows the API's message.
  - `test_large_key`: key `9007199254740993` is shown exactly and Find similar uses it, with `9007199254740992` also in the table.
  - `test_quoted_key`: key `O'Brien` opens and finds similar rows.
  - `test_html_is_text`: `<img src=x onerror=alert(1)>` is visible as text and creates no element.
  - `test_table_without_key`: made directly in Lance; browsing works, Find similar is absent.
- [ ] **Step 2: Run** `uv run pytest -q tests/ui`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Row details load with `POST /search`, a filter on the key and `select` of all columns and vectors. SQL text doubles `'`, and column names are quoted with backticks.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: create tables and browse rows in the UI`.

### Task 5: Structure, Maintenance and read-only mode

**Files:** Create `src/ascalon/ui/{structure,maintenance}.js`, `tests/ui/{test_structure,test_maintenance,test_read_only}.py`.

**Interfaces:** Consumes the job and maintenance shapes of Task 1. Routes `#/tables/{name}/structure` and `#/tables/{name}/maintenance`.

- [ ] **Step 1: Write the failing tests**
  - `test_add_and_drop_column`, `test_add_and_drop_vector`: the API agrees; the drop button stays disabled until the exact name is typed.
  - `test_index_until_ready`: add `btree` on `year`, reaches "ready" without reloading; change it to `bitmap`; rebuild; remove after confirming.
  - `test_only_suitable_indexes_are_offered`: `label_list` for a list, the four vector types for a vector, `btree` only for the key.
  - `test_failed_index_shows_the_reason`: `ivf_pq` with `num_sub_vectors` 3 on dimension 4.
  - `test_set_key`: offered only when the table has none.
  - `test_optimize` and `test_free_space`: the job reaches "done" and shows the space freed; the second asks for confirmation and sends `keep_seconds: 60`.
  - `test_drop_table`: name typed, then Home without the table.
  - `test_table_dropped_elsewhere`: "this table no longer exists" and a link to Home.
  - `test_read_only`: with `/ui/config` answering true, no page has a control that changes something; browsing and searching still work.
- [ ] **Step 2: Run** `uv run pytest -q tests/ui`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Active jobs are polled every second, only while one is active.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: manage and clean tables in the UI`.

### Task 6: Stats page, outage, documentation and CI

**Files:** Create `src/ascalon/ui/stats.js`, `tests/ui/{test_stats,test_outage}.py`. Modify `README.md`, `.gitlab-ci.yml`, `compose.yaml`.

**Interfaces:** Consumes `GET /stats` from Task 2 and `GET /jobs`.

- [ ] **Step 1: Write the failing tests**
  - `test_charts_show_activity`: after searches, every chart has a title, a unit and a latest value; searches/s is above 0.
  - `test_recent_jobs`: an optimize job appears with its table and status.
  - `test_outage`: Garage stopped, Home says S3 is unavailable within 10 seconds; started again, it recovers without reloading.
- [ ] **Step 2: Run** `uv run pytest -q tests/ui`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Load the `dataviz` skill before writing the charts. Null values are gaps, not zeros.
- [ ] **Step 4: Document and wire CI.** README: the pages, `ASCALON_UI_READ_ONLY` and what it does not protect, the new endpoints. CI: `uv run playwright install --with-deps chromium`, then `tests/ui` in `docker-tests`.
- [ ] **Step 5: Look at every page** in screenshots, light and dark, at 1400 and 800 pixels wide, with 0 rows and with 100,000 rows. Fix what is unreadable or overflows. Time `/overview` and `/maintenance` on the large table and record both in the README.
- [ ] **Step 6: Run** `uv run ruff check && uv run ruff format --check && uv run pyright && uv run pytest -q`. Expected: all clean, all PASS.
- [ ] **Step 7: Commit** `feat: statistics page; docs and CI for the UI`.
