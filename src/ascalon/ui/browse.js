// Rows of a table: pages, filter, details, and nearest neighbours.

import { parse, post, stringify, tablePath } from "./api.js";
import { Dialog, ErrorBox, number, plural, useAction, useLoad } from "./common.js";
import { Options } from "./create.js";
import { html, useState } from "./vendor/preact-htm.js";

const PAGE = 50;
const CUT = 100;

const quote = (name) => `\`${name.replaceAll("`", "``")}\``;
const literal = (value) =>
  typeof value === "string" ? `'${value.replaceAll("'", "''")}'` : String(value);

function text(value) {
  if (typeof value === "string") return value;
  if (value !== null && typeof value === "object") return stringify(value);
  return String(value);
}

function Value({ value, cut }) {
  if (value == null) return html`<span class="muted">null</span>`;
  const full = text(value);
  return cut && full.length > CUT ? `${full.slice(0, CUT)}…` : full;
}

const distance = (value) => (value == null ? "–" : String(Number(value.toPrecision(6))));

export function Browse({ table }) {
  const { name, key } = table;
  const [filter, setFilter] = useState("");
  const [offset, setOffset] = useState(0);
  const [nearest, setNearest] = useState(null); // { vector, key | query, exact }
  const [opened, setOpened] = useState(null);

  const condition = filter ? { filter } : {};
  // One more row than shown tells whether there is a next page.
  const request = nearest
    ? { ...condition, ...nearest, limit: PAGE }
    : { ...condition, limit: PAGE + 1, offset };
  const found = useLoad(() => post(tablePath(name, "search"), request), [stringify(request)]);
  const total = useLoad(() => post(tablePath(name, "count"), condition), [filter]);

  // Asks again even if the request is the same: rows may have changed, or S3 recovered.
  const refresh = () => {
    found.reload();
    total.reload();
  };
  const applyFilter = (value) => {
    setFilter(value);
    setOffset(0);
    refresh();
  };
  const showNearest = (search) => {
    setNearest(search);
    setOffset(0);
    setOpened(null);
    refresh();
  };

  const rows = found.error ? [] : (found.data?.rows ?? []);
  const shown = rows.slice(0, PAGE);
  const columns = Object.keys(table.columns);

  return html`
    <${Filter} onApply=${applyFilter} />
    ${Object.keys(table.vectors).length > 0 &&
    html`<${Nearest} table=${table} onSearch=${showNearest} />`}
    <${ErrorBox} error=${found.error} />
    <div class="bar">
      ${nearest
        ? html`<span>
              Nearest to ${nearest.key !== undefined ? html`row <strong>${text(nearest.key)}</strong>` : "the given vector"}
              ${" "}by <strong>${nearest.vector}</strong>
            </span>
            <span class="pager">
              <button onClick=${refresh}>Refresh</button>
              <button onClick=${() => showNearest(null)}>Back to all rows</button>
            </span>`
        : html`<span>
              ${total.loading
                ? "Counting…"
                : !total.error && plural(total.data.count, filter ? "matching row" : "row")}
              ${shown.length > 0 && html`<span class="muted"> · ${number(offset + 1)} to ${number(offset + shown.length)}</span>`}
            </span>
            <span class="pager">
              <button onClick=${refresh}>Refresh</button>
              <button disabled=${offset === 0 || found.loading} onClick=${() => setOffset(offset - PAGE)}>
                Previous
              </button>
              <button disabled=${rows.length <= PAGE || found.loading} onClick=${() => setOffset(offset + PAGE)}>
                Next
              </button>
            </span>`}
    </div>
    ${!found.data && found.loading && html`<p class="muted">Loading…</p>`}
    ${found.data && !found.error && !found.loading && shown.length === 0 &&
    html`<p class="empty">
      ${filter ? "No row matches this filter." : nearest ? "No row has this vector." : "This table is empty. Add rows with the API."}
    </p>`}
    ${shown.length > 0 &&
    html`<div class=${`scroll ${found.loading ? "loading" : ""}`}>
      <table aria-label="Rows">
        <thead>
          <tr>
            ${"_distance" in shown[0] && html`<th class="number">Distance</th>`}
            ${columns.map((column) => html`<th title=${table.columns[column]}>${column}</th>`)}
          </tr>
        </thead>
        <tbody>
          ${shown.map(
            (row) => html`<tr class="clickable" onClick=${() => setOpened(row)}>
              ${"_distance" in row && html`<td class="number">${distance(row._distance)}</td>`}
              ${columns.map((column) =>
                column === key
                  ? html`<td><button class="link">${text(row[column])}</button></td>`
                  : html`<td><${Value} value=${row[column]} cut /></td>`,
              )}
            </tr>`,
          )}
        </tbody>
      </table>
    </div>`}
    ${opened && html`<${Details} table=${table} row=${opened} onNearest=${showNearest} onClose=${() => setOpened(null)} />`}
  `;
}

function Filter({ onApply }) {
  const [value, setValue] = useState("");
  const submit = (event) => {
    event.preventDefault();
    onApply(value.trim());
  };
  const clear = () => {
    setValue("");
    onApply("");
  };
  return html`<form class="search" onSubmit=${submit}>
    <label class="wide">
      <span>Filter</span>
      <input
        value=${value} onInput=${(event) => setValue(event.target.value)}
        placeholder="For example: year > 1900 AND artist = 'Monet'" spellcheck=${false}
      />
    </label>
    <button>Apply</button>
    <button type="button" onClick=${clear}>Clear</button>
  </form>`;
}

function parseKey(value, type) {
  if (type === "string") return value;
  if (!/^-?\d+$/.test(value.trim())) throw new Error("The key of this table is a whole number");
  return parse(value.trim());
}

function parseVector(value) {
  let numbers;
  try {
    numbers = JSON.parse(value);
  } catch {
    numbers = null;
  }
  if (!Array.isArray(numbers) || !numbers.every((item) => typeof item === "number")) {
    throw new Error("The vector must be a list of numbers, such as [0.1, 0.2]");
  }
  return numbers;
}

function Nearest({ table, onSearch }) {
  const vectors = Object.keys(table.vectors);
  const [chosen, setVector] = useState(vectors[0]);
  const vector = vectors.includes(chosen) ? chosen : vectors[0];
  const [by, setBy] = useState(table.key ? "key" : "vector");
  const [value, setValue] = useState("");
  const [exact, setExact] = useState(false);
  const { error, run } = useAction();

  const submit = (event) => {
    event.preventDefault();
    run(async () => {
      const target =
        by === "key"
          ? { key: parseKey(value, table.columns[table.key]) }
          : { query: parseVector(value) };
      onSearch({ vector, ...target, exact });
    });
  };
  const onBy = (event) => {
    setBy(event.target.value);
    setValue("");
  };

  return html`<form class="search" onSubmit=${submit}>
      <label>
        <span>Nearest to</span>
        <select value=${by} onChange=${onBy}>
          ${table.key && html`<option value="key" selected=${by === "key"}>a row</option>`}
          <option value="vector" selected=${by === "vector"}>a vector</option>
        </select>
      </label>
      <label class="wide">
        <span>${by === "key" ? "Row key" : "Vector values"}</span>
        <input
          required value=${value} onInput=${(event) => setValue(event.target.value)}
          placeholder=${by === "key" ? "" : `[0.1, 0.2, …] (${table.vectors[vector].dim} numbers)`}
        />
      </label>
      <label>
        <span>Vector to search</span>
        <select value=${vector} onChange=${(event) => setVector(event.target.value)}>
          <${Options} values=${vectors} selected=${vector} />
        </select>
      </label>
      <label class="check">
        <input type="checkbox" checked=${exact} onChange=${(event) => setExact(event.target.checked)} />
        <span>Exact</span>
      </label>
      <button>Search</button>
    </form>
    ${exact && html`<p class="muted">An exact search reads the whole table, which is slow on a large one.</p>`}
    <${ErrorBox} error=${error} />`;
}

const Field = ({ name, type, children }) => html`<div class="field" role="group" aria-label=${name}>
  <div><strong>${name}</strong> <span class="muted">${type}</span></div>
  <div class="value">${children}</div>
</div>`;

function Details({ table, row, onNearest, onClose }) {
  const { name, key, columns, vectors } = table;
  // Without a key there is no way to ask for this very row again.
  const { data, error, loading } = useLoad(async () => {
    if (!key) return null;
    const { rows } = await post(tablePath(name, "search"), {
      filter: `${quote(key)} = ${literal(row[key])}`,
      select: [...Object.keys(columns), ...Object.keys(vectors)],
      limit: 1,
    });
    if (!rows.length) throw new Error("This row no longer exists.");
    return rows[0];
  }, []);
  const full = data ?? row;

  return html`<${Dialog} title=${key ? text(row[key]) : "Row"} onClose=${onClose}>
    <${ErrorBox} error=${error} />
    ${Object.entries(columns).map(
      ([column, type]) => html`<${Field} name=${column} type=${type}><${Value} value=${full[column]} /><//>`,
    )}
    ${key && loading && html`<p class="muted">Loading the vectors…</p>`}
    ${data &&
    Object.entries(vectors).map(([vector, { dim, metric }]) => {
      const values = data[vector];
      return html`<${Field} name=${vector} type=${`vector, ${metric}`}>
        ${values
          ? html`${number(dim)} values${" "}
              <button onClick=${() => onNearest({ vector, key: row[key], exact: false })}>Find similar</button>
              <details>
                <summary>Show values</summary>
                <textarea
                  readonly rows="6" aria-label=${`Values of ${vector}`}
                  onFocus=${(event) => event.target.select()} value=${stringify(values)}
                ></textarea>
              </details>`
          : html`<span class="muted">Empty</span>`}
      <//>`;
    })}
    <div class="actions"><button onClick=${onClose}>Close</button></div>
  <//>`;
}
