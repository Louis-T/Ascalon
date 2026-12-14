import { get } from "./api.js";
import { bytes, number, plural, Tile, useLoad, useReadOnly } from "./common.js";
import { html, useRef } from "./vendor/preact-htm.js";

const REFRESH = 3000;

const sum = (tables, field) => tables.reduce((total, table) => total + Number(table[field] ?? 0), 0);

const Status = ({ good, children }) => html`<span class="status ${good ? "good" : "bad"}">${children}</span>`;

function indexSummary(indexes) {
  const parts = Object.entries(indexes).filter(([, count]) => count > 0);
  return parts.map(([state, count]) => `${count} ${state}`).join(", ") || "none";
}

function Row({ table }) {
  const link = html`<a href=${`#/tables/${encodeURIComponent(table.name)}`}>${table.name}</a>`;
  if (table.error) {
    return html`<tr><td>${link}</td><td colspan="4" class="error-text">${table.error}</td></tr>`;
  }
  return html`<tr>
    <td>${link}</td>
    <td class="number">${number(table.rows)}</td>
    <td class="number">${bytes(table.bytes)}</td>
    <td class=${table.indexes.failed ? "error-text" : ""}>${indexSummary(table.indexes)}</td>
    <td>
      ${table.needs_cleaning &&
      html`<a class="flag" href=${`#/tables/${encodeURIComponent(table.name)}/maintenance`}>
        Needs cleaning
      </a>`}
    </td>
  </tr>`;
}

export function Home() {
  const readOnly = useReadOnly();
  const { data, error } = useLoad(() => get("overview"), [], REFRESH);
  // During an outage, the last known tables are more useful than none.
  const known = useRef(null);
  if (data?.storage === "ok") known.current = data.tables;
  const tables = known.current;
  const outdated = error || data?.storage === "unavailable";

  return html`
    <div class="title">
      <h1>Tables</h1>
      ${!readOnly && html`<a class="button primary" href="#/new">New table</a>`}
    </div>
    ${(data || error) &&
    html`<p class="statuses" role="status">
      ${error
        ? html`<${Status}>Ascalon is not answering<//>`
        : html`<${Status} good>Ascalon is running<//>
            ${data.storage === "ok"
              ? html`<${Status} good>S3 is available<//>`
              : html`<${Status}>S3 is unavailable<//>`}`}
    </p>`}
    ${!data && !error && html`<p class="muted">Loading…</p>`}
    ${tables?.length === 0 &&
    !outdated &&
    html`<p class="empty">
      No tables yet. ${readOnly ? "Create one with the API." : "Create one here, or with the API."}
    </p>`}
    ${tables?.length > 0 &&
    html`
      ${outdated && html`<p class="muted">Last known state of the tables:</p>`}
      <div class="tiles">
        <${Tile} label="Tables" value=${number(tables.length)} />
        <${Tile} label="Rows" value=${number(sum(tables, "rows"))} />
        <${Tile} label="Size" value=${bytes(sum(tables, "bytes"))} />
        <${Tile} label="Rows waiting to be saved" value=${number(sum(tables, "pending_rows"))} />
      </div>
      <div class="scroll">
        <table aria-label=${plural(tables.length, "table")}>
          <thead>
            <tr>
              <th>Name</th><th class="number">Rows</th><th class="number">Size</th>
              <th>Indexes</th><th></th>
            </tr>
          </thead>
          <tbody>${tables.map((table) => html`<${Row} key=${table.name} table=${table} />`)}</tbody>
        </table>
      </div>
    `}
  `;
}
