# Scroll design

Status: approved 2026-12-14. Built.

Markers as in the main design: **[call]** = decided by the author, not by the
owner. **[tested]** = confirmed by an experiment. **[changed]** = differs from the
approved text because of an experiment.

## Intent

Read every row of a table through the API. Tables can have millions of rows, so one
response cannot carry them all: the client reads bounded pages and can resume.

## Goals

- Each row of the table, as it was at the first page, is returned exactly once, even
  if the table is written to or optimized meanwhile.
- The cost of a page does not grow with its depth.
- A scroll survives a restart of Ascalon, and any page can be asked for again.

## Non-goals

- Filters. **[changed]** See Measurements. A filter sent to this endpoint is refused,
  not ignored. `search` keeps its filters.
- Sorting: LanceDB 0.42.1 has no `order_by`. Rows come in storage order. **[tested]**
- Streaming a whole table in one response.
- A change to the UI. **[call]**

## API

`POST /tables/{table}/scroll`

First page: `{"select": ["id", "title"], "limit": 1000}`. Both are optional. `limit` is
1 to 10,000, 1,000 by default **[call]**. `select` means the same as in `search`:
without it, every column except the vectors.

Next pages: `{"cursor": "..."}` and nothing else; the cursor carries the rest.

Answer: `{"rows": [...], "cursor": "..."}`. `cursor` is null on the last page.

| Case | Answer |
| --- | --- |
| The version was cleaned, or the table was dropped and made again | 410 `cursor_expired` |
| The cursor cannot be decoded, or belongs to another table | 422 `invalid_cursor` |
| `cursor` sent with `select` or `limit` | 422 `invalid_request` |
| Unknown table | 404 `table_not_found` |

## How it works

- The cursor is URL-safe base64 of JSON: table, version, timestamp of that version,
  offset, columns, limit. It is opaque to clients but not signed: it gives access to
  nothing the API does not already give, and every field is validated. **[call]**
- A page is `limit` and `offset` on a handle checked out at the version. One row more
  than `limit` is read, to know whether there is a next page. **[call]**
- The pinned handle is never the one `Store` shares: checking that one out would pin
  every other request.
- Versions restart at 1 when a table is dropped and made again. The timestamp tells the
  two apart. Reading it lists every version, so it is checked when a pinned handle is
  opened, not on every page. **[changed]**
- `Store` keeps a few pinned handles, the least recently used going first, and forgets
  those of a table when it is dropped. They are only a cache. **[call]**
- A read that fails on a kept handle may mean that its version was cleaned. The version
  is then checked out afresh: if it is gone the answer is 410, otherwise the original
  error stands. An S3 outage must stay a 503.

Lance counts the age of a version from its commit, so on a table unchanged for long the
version a scroll starts on may already be past `ASCALON_VERSION_RETENTION` (24 hours by
default). `Store` therefore remembers the versions read within that time, and the
automatic cleaning keeps them. **[changed]** This is in memory: after a restart, a version
is protected again from its next page on. An `optimize` with `keep_seconds` does what it
is told and can expire a scroll in progress. The docs say so.

## Measurements

Dev Garage, 1.8 M rows, 10 inserts, 10 % of the rows deleted, pages of 1,000. **[tested]**

| Page | Start | Middle | End |
| --- | --- | --- | --- |
| No filter | 8 ms | 9 ms | 5 ms |
| `cat = 7` (1 % of the rows) | 508 ms | 539 ms | 563 ms |

- The whole table, in pages of 10,000: 1.7 s.
- `list_versions` with 111 versions: 42 ms.
- On local disk, deleting rows and compacting during a scroll lost and repeated nothing.

## Approaches

- **Version and offset (chosen).** No state to keep, and the fastest.
- **Version and last `_rowid`.** Lance scans from the start to apply the condition: 69 ms
  against 1.3 ms near the end of 5 M rows on local disk.
- **Last key.** Needs sorted results, which LanceDB 0.42.1 does not offer.
- **Scroll sessions on the server.** Use memory and are lost on restart.

## Tests

- Unit: cursor round trip; damaged and altered cursors; request validation.
- Integration, on Garage: every row once while rows are added, deleted and compacted;
  a cleaned version, with and without a kept handle; a table made again under the same
  name; other requests still see live data during a scroll.
- End to end: a full scroll over HTTP, a restart in the middle, and each error.
