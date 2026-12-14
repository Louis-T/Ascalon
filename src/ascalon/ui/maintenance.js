// What needs cleaning in a table, and the buttons that clean it.

import { del, get, post, tablePath } from "./api.js";
import { bytes, Confirm, ConfirmName, ErrorBox, jobActive, JobState, number, plural, Tile, useAction, useLoad, useReadOnly } from "./common.js";
import { html, useEffect, useState } from "./vendor/preact-htm.js";

const KEEP_SECONDS = 60;

export function Maintenance({ table }) {
  const readOnly = useReadOnly();
  const path = tablePath(table.name, "optimize");
  const { data: report, error, reload } = useLoad(
    () => get(tablePath(table.name, "maintenance")),
    [],
    (report) => (jobActive(report?.last_optimize) ? 1000 : 10_000),
  );
  const action = useAction();
  const counting = useAction();
  const [versions, setVersions] = useState(null);
  const count = () => counting.run(async () => setVersions((await get(tablePath(table.name, "versions"))).versions));
  const finished = report?.last_optimize?.finished_at;
  useEffect(() => setVersions(null), [finished]); // a run deletes versions
  const [dialog, setDialog] = useState(null);
  const close = () => setDialog(null);
  const start = async (body) => {
    await post(path, body);
    reload();
  };
  const drop = async () => {
    await del(tablePath(table.name));
    location.hash = "#/";
  };

  return html`
    <${ErrorBox} error=${error} />
    ${!report && !error && html`<p class="muted">Loading…</p>`}
    ${report &&
    html`
      <p>
        ${report.needs_cleaning
          ? html`<span class="flag">Needs cleaning</span>`
          : html`<span class="status good">Nothing needs cleaning</span>`}
      </p>
      <div class="tiles">
        <${Tile} label="Small files" value=${number(report.small_files)} note=${`of ${plural(report.files, "file")}`} />
        <${Tile} label="Deleted rows" value=${number(report.deleted_rows)} note="still taking space" />
        <${Tile} label="Rows not indexed" value=${number(report.unindexed_rows)} note="over all indexes" />
        <${Tile}
          label="Old versions" note="kept for running searches"
          value=${versions != null
            ? number(versions - 1)
            : html`<button disabled=${counting.busy} title="Can take a while on a table that changes often" onClick=${count}>
                ${counting.busy ? "Counting…" : "Count"}
              </button>`}
        />
        <${Tile} label="Size" value=${bytes(report.bytes)} note="without old versions" />
      </div>
      <${ErrorBox} error=${counting.error} />
      <${LastRun} job=${report.last_optimize} />
    `}
    ${!readOnly &&
    html`
      <section class="card">
        <h2>Clean</h2>
        <p>
          <strong>Optimize</strong> merges small files, adds new rows to the indexes, and deletes versions
          older than the configured retention, which is 24 hours by default. Ascalon also does this by itself.
        </p>
        <p>
          <strong>Free space now</strong> does the same, but deletes all versions older than a minute.
        </p>
        <p class="muted">Writes to this table wait meanwhile. Searches continue.</p>
        <${ErrorBox} error=${action.error} />
        <button class="primary" disabled=${action.busy} onClick=${() => action.run(() => start())}>Optimize</button>
        ${" "}
        <button onClick=${() => setDialog("free")}>Free space now</button>
      </section>
      <section class="card">
        <h2>Delete</h2>
        <button class="danger" onClick=${() => setDialog("drop")}>Delete table</button>
      </section>
    `}
    ${dialog === "free" &&
    html`<${Confirm}
      title="Free space now" label="Free space now" onClose=${close}
      onConfirm=${() => start({ keep_seconds: KEEP_SECONDS })}
    >
      <p>Searches that have been running for longer than a minute may fail. No current row is deleted.</p>
    <//>`}
    ${dialog === "drop" &&
    html`<${ConfirmName} title=${`Delete ${table.name}`} label="Delete table" name=${table.name} onClose=${close} onConfirm=${drop}>
      <p>This deletes the table and its ${number(table.rows)} rows. It cannot be undone.</p>
    <//>`}
  `;
}

const LastRun = ({ job }) => html`<section class="card" role="region" aria-label="Last run">
  <h2>Last run</h2>
  ${!job
    ? html`<span class="muted">None since the server started.</span>`
    : html`<${JobState} job=${job} />
        ${job.finished_at && html` <span class="muted">${new Date(job.finished_at).toLocaleString()}</span>`}
        ${job.result &&
        html`<div>
          ${plural(job.result.files_merged, "file")} merged,
          ${" "}${plural(job.result.versions_deleted, "old version")} deleted,
          ${" "}${bytes(job.result.bytes_freed)} freed
        </div>`}`}
</section>`;
