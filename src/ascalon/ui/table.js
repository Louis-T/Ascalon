// One table: its title, its tabs, and what to show once it is gone.

import { get, tablePath } from "./api.js";
import { Browse } from "./browse.js";
import { ErrorBox, number, plural, useLoad } from "./common.js";
import { Maintenance } from "./maintenance.js";
import { Structure } from "./structure.js";
import { html } from "./vendor/preact-htm.js";

const TABS = {
  "": ["Browse", Browse],
  structure: ["Structure", Structure],
  maintenance: ["Maintenance", Maintenance],
};

// Look more often while an index is on its way.
const refresh = (table) =>
  Object.values(table?.indexes ?? {}).some(({ state }) => state === "building" || state === "pending")
    ? 2000
    : 5000;

export function Table({ name, tab }) {
  const { data: table, error, reload } = useLoad(() => get(tablePath(name)), [], refresh);
  if (error?.code === "table_not_found") {
    return html`<h1>${name}</h1>
      <p>This table no longer exists, or never did. <a href="#/">Back to the tables</a></p>`;
  }
  const Tab = TABS[tab]?.[1];
  return html`
    <div class="title"><h1>${name}</h1></div>
    <${ErrorBox} error=${error} />
    ${!table && !error && html`<p class="muted">Loading…</p>`}
    ${table &&
    html`
      <p class="muted">
        ${number(table.rows)} rows · key: ${table.key ?? "none"}
        ${table.pending_rows > 0 && ` · ${plural(table.pending_rows, "row")} waiting to be saved`}
      </p>
      <nav class="tabs">
        ${Object.entries(TABS).map(
          ([path, [label]]) => html`<a
            href=${`#/${tablePath(name, ...(path ? [path] : []))}`}
            aria-current=${path === tab ? "page" : undefined}
          >${label}</a>`,
        )}
      </nav>
      ${Tab ? html`<${Tab} table=${table} reload=${reload} />` : html`<p>This page does not exist.</p>`}
    `}
  `;
}
