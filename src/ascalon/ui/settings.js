// Where the tables are, and what this server runs with. Nothing can be changed here.

import { get } from "./api.js";
import { bytes, ErrorBox, number, plural, useLoad } from "./common.js";
import { html, useState } from "./vendor/preact-htm.js";

const NAMES = { ascalon: "Ascalon", lancedb: "LanceDB", pyarrow: "PyArrow", fastapi: "FastAPI", commit: "Commit", python: "Python" };

const Facts = ({ title, facts }) => html`
  <h2 class="section">${title}</h2>
  <div class="scroll">
    <table class="facts" aria-label=${title}>
      <tbody>
        ${facts.map(([name, value]) => html`<tr><th scope="row">${name}</th><td>${String(value)}</td></tr>`)}
      </tbody>
    </table>
  </div>
`;

function Space() {
  const [asked, setAsked] = useState(0);
  const { data, error, loading } = useLoad(() => get(asked ? "storage?refresh=true" : "storage"), [asked]);
  const age = Math.round(data?.age_seconds ?? 0);
  return html`
    <h2 class="section">Space used</h2>
    <${ErrorBox} error=${error} />
    <div class="bar">
      <span>
        ${data && html`<strong>${bytes(data.bytes)}</strong> in ${plural(data.files, "file")}`}
        <span class="muted">
          ${data && " · "}${loading ? "Measuring…" : data && (age < 2 ? "Measured just now" : `Measured ${age} s ago`)}
        </span>
      </span>
      <button disabled=${loading} onClick=${() => setAsked(asked + 1)}>Refresh</button>
    </div>
    ${data?.tables.length > 0 &&
    html`<div class="scroll">
        <table aria-label="Space used">
          <thead>
            <tr>
              <th>Table</th><th class="number">Total</th><th class="number">In use</th>
              <th class="number">Old versions and other</th><th class="number">Files</th>
            </tr>
          </thead>
          <tbody>
            ${data.tables.map(
              (table) => html`<tr key=${table.name}>
                <td><a href=${`#/tables/${encodeURIComponent(table.name)}/maintenance`}>${table.name}</a></td>
                <td class="number">${bytes(table.bytes)}</td>
                <td class="number">${bytes(table.used_bytes)}</td>
                <td class="number">${bytes(table.other_bytes)}</td>
                <td class="number">${number(table.files)}</td>
              </tr>`,
            )}
          </tbody>
        </table>
      </div>
      <p class="muted">
        In use: the current rows and indexes. The rest is mostly old versions, which cleaning
        deletes once they are old enough.
      </p>`}
  `;
}

export function Settings() {
  const { data, error } = useLoad(() => get("info"), []);
  return html`
    <div class="title"><h1>Settings</h1></div>
    <${ErrorBox} error=${error} />
    ${!data && !error && html`<p class="muted">Loading…</p>`}
    ${data &&
    html`
      <${Facts}
        title="Storage"
        facts=${[
          ["Bucket and path", data.storage.uri],
          ["Endpoint", data.storage.endpoint ?? "AWS"],
          ["Region", data.storage.region],
        ]}
      />
      <${Space} />
      <${Facts}
        title="Versions"
        facts=${Object.entries(data.versions).map(([name, version]) => [NAMES[name] ?? name, version])}
      />
      <${Facts} title="Server settings" facts=${Object.entries(data.settings)} />
      <p class="muted">
        These are environment variables, read when the server starts. The README explains each one.
      </p>
    `}
  `;
}
