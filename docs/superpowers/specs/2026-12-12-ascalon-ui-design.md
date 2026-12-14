# Ascalon UI design

Status: approved 2026-12-12 and built.

Markers: **[call]** = decided by the author, not by the owner. **[tested]** =
confirmed by an experiment with LanceDB 0.42.1.

## Intent

A web page to look inside the tables Ascalon manages, find the neighbours of a
row, manage tables and their indexes, do the housekeeping, and see how the server
is doing. Today all of this needs hand-written API calls.

"Keep it simple" is the owner's first requirement.

## Goals

- Browse the metadata of any table and search by row or by vector.
- Create tables; change their columns, vectors and indexes; drop them.
- See what needs cleaning, and start the cleaning.
- See activity, memory and S3 traffic over the last hour.

## Non-goals

- Adding, editing or deleting rows. That stays in the API.
- Login and user accounts.
- History beyond one hour or across restarts. Prometheus can read `/metrics`.
- Anything the API cannot do, such as renaming a table or changing a dimension.

## What would make this a failure

- Data deleted by a stray click.
- A page that is slow or wrong on a table of tens of millions of rows.
- A UI that knows about one particular dataset.
- A separate application to build, deploy or update.

## How it is made

- **Preact with `htm`**, agreed with the owner: components in plain `.js` files,
  no build step, no Node.
- **uPlot** for the charts. **[call]**
- Both libraries are copied into the repository, with their version and licence.
  The page loads nothing from the internet.
- Files live in `src/ascalon/ui/`. Ascalon serves the page at `/` and its files
  under `/ui/`. Page addresses use the fragment (`/#/tables/artworks`), so they
  never clash with API routes, and can be bookmarked. **[call]**
- The UI calls the same API as everyone else, with relative addresses, so it also
  works behind a proxy that adds a path prefix. **[call]**
- Responses for the page carry a content security policy that allows only
  Ascalon's own files and forbids framing. Table content is always shown as
  text, never as HTML. **[call]**

## Pages

### Home

- Whether the server answers and whether S3 does.
- Totals: tables, rows, size, rows waiting to be saved.
- The tables: name, rows, size, state of the indexes, and a "needs cleaning" flag.
- A **New table** button.

### New table

Name; columns with their types; the key, chosen among the `int64` and `string`
columns; zero or more vectors with dimension and metric. Errors from the API appear
in the form, and nothing typed is lost. Indexes are added afterwards, in Structure.

### Table: Browse

- 50 rows at a time with previous and next, without vectors. Rows come in Lance's
  order; the API has no sorting.
- A filter box taking the API's SQL filters (`year > 1900`), with the number of
  matching rows. A wrong filter shows the API's message.
- Clicking a row opens all its metadata and, for each vector, whether it is filled,
  with its values available to copy.
- **Find similar** on a row, per filled vector. Also search by key or by pasting a
  vector as a JSON list. Results show the distance and respect the filter. "Exact"
  can be ticked, with a warning that it reads the whole table.
- A table without a key can be browsed and searched by pasted vector. Opening a
  row then shows only the metadata already loaded.

### Table: Structure

- Columns and vectors with type, dimension and metric. Add and drop them. A new one
  starts empty.
- Indexes with type, parameters, state (ready, pending, building, failed with the
  reason) and rows not yet covered. Add, change, rebuild, remove. Only types that
  suit the column are offered.
- The key. If the table has none, because it was made outside Ascalon, it can be set.

### Table: Maintenance

- Small files, deleted rows still taking space, rows not indexed, size, and the last
  optimize job with its result. Old versions are counted only on request, because it
  reads one file per version and a busy table has tens of thousands. **[call]**
- **Optimize**: merge files, update indexes, delete versions older than the
  configured retention (24 hours by default).
- **Free space now**: the same, deleting versions older than 60 seconds. Asks for
  confirmation, because a search running for longer than that could fail.
- **Delete table**.

Jobs show their progress as queued, running, done or failed, then the space freed.
LanceDB gives no percentage. The page says that writes to the table wait meanwhile.

Leftovers of interrupted writes stay until Lance's 7-day safety delay has passed.
Forcing their removal can corrupt a table in use, so it is not offered.

### Stats

Last hour, one point every 5 seconds: **[call]**

| Shown | Source |
| --- | --- |
| Searches/s, rows saved/s, errors/s | Ascalon |
| Search and write time, median and 95th percentile | Ascalon, estimated from histograms |
| Memory of the process | Operating system |
| Cache size and hit rate | LanceDB **[tested]** |
| S3 requests/s, bytes/s, errors/s | LanceDB **[tested on local files]** |
| Recent index and optimize jobs | Ascalon |

A batch of 20 searches counts as 20 searches. The UI's own searches count too.

## Protection against mistakes

- Dropping a table, column or vector requires typing its name.
- Removing an index and "Free space now" ask for a simple confirmation.
- A button is disabled while its request is running.
- `ASCALON_UI_READ_ONLY=true` hides every control that changes something. It guards
  against accidents only: the API stays open. The README says so, and advises a
  private network or a proxy with a login.

## Changes to the API

- `GET /overview`: what Home shows. Separate from `GET /tables`, which stays cheap.
  A table that cannot be read is listed with its error instead of failing the page.
  S3 counts as unavailable after 5 seconds without an answer. **[call]**
- `GET /tables/{table}/maintenance`: what the Maintenance tab shows.
- `GET /tables/{table}/versions`: the number of versions kept.
- `POST /tables/{table}/optimize` accepts an optional body
  `{"keep_seconds": 60}`, at least 60. Without it, nothing changes. Two waiting
  jobs with different values are different jobs.
- Jobs get a `result`: files merged, versions deleted, bytes freed.
- `GET /stats`: the last hour of samples, kept in memory.
- `GET /ui/config`: whether the UI is read-only.
- `/metrics` also exposes LanceDB's S3 and cache counters.

"Needs cleaning" means at least 20 small files, or deleted rows above 10% of the
table, or more uncovered rows than `ASCALON_UNINDEXED_ROWS_LIMIT`. **[call]**

## Details that would otherwise bite

- JavaScript rounds integers above 2^53. `int64` keys must be shown and sent back
  exactly, or "Find similar" would use the wrong row.
- Keys and column names containing quotes or capitals must work in row lookups.
- A table dropped by someone else while its page is open shows "this table no
  longer exists", with a link to Home.
- Long text is cut in the table view and complete in the row view.
- Counting and version listing may be slow on large tables: they load separately and
  never hold back the rest of the page.

## Tests

- API additions: integration and end-to-end tests against Garage, like the rest.
- The UI: Playwright in a real browser against the Dockerized service. Every page,
  creating a table and dropping it, find similar, a large `int64` key, HTML inside
  metadata, a wrong filter, index build to ready, both cleaning buttons, read-only
  mode, and S3 stopped.
- Tests fail if the browser console reports an error or the page requests anything
  outside Ascalon.

Playwright and its browser are development dependencies; the Docker image does not
contain them.
