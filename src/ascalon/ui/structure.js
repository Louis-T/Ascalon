// Columns, vectors, indexes and the key of a table.

import { del, patch, put, tablePath } from "./api.js";
import { bytes, Confirm, ConfirmName, Dialog, ErrorBox, number, useAction, useReadOnly } from "./common.js";
import { COLUMN_TYPES, NameInput, Options, VectorFields } from "./create.js";
import { html, useState } from "./vendor/preact-htm.js";

const VECTOR_INDEXES = ["ivf_pq", "ivf_hnsw_sq", "ivf_flat", "ivf_rq"];
const PARAMS = {
  ivf_pq: ["num_partitions", "num_sub_vectors"],
  ivf_flat: ["num_partitions"],
  ivf_rq: ["num_partitions"],
  ivf_hnsw_sq: ["num_partitions", "m", "ef_construction"],
};
const ABOUT = {
  btree: "For ranges and for columns with many different values.",
  bitmap: "For columns with few different values.",
  label_list: "For finding rows by the items of a list.",
  ivf_pq: "The smallest one. Raise refine_factor in searches for better results.",
  ivf_hnsw_sq: "Fast and accurate, but larger, and needs more memory to build.",
  ivf_flat: "Accurate and quick to build, but as large as the vectors.",
  ivf_rq: "Compact, more accurate than ivf_pq. The dimension must be a multiple of 8.",
};
// Bytes per row of a vector index once searches have loaded it, as measured with Lance.
// Lance's defaults: dim / 16 sub-vectors of 8 bits, HNSW with m = 20.
const PER_ROW = {
  ivf_pq: (dim, params) => (params.num_sub_vectors ?? Math.max(1, dim % 16 ? dim / 8 : dim / 16)) + 8,
  ivf_hnsw_sq: (dim, params) => dim + 8 * (params.m ?? 20) + 16,
  ivf_flat: (dim) => dim * 6,
  ivf_rq: (dim) => dim * 0.75,
};

/** About how much memory a vector index takes once loaded, if every row has a vector. */
export function indexMemory(type, dim, rows, params = {}) {
  const perRow = PER_ROW[type];
  return perRow ? Math.round(rows * perRow(dim, params)) : null;
}

const STATES = { ready: "Ready", pending: "Pending", building: "Building", failed: "Failed" };

function suitable(table, column) {
  if (column === table.key) return ["btree"];
  if (column in table.vectors) return VECTOR_INDEXES;
  const type = table.columns[column];
  if (type.startsWith("list<")) return ["label_list"];
  return COLUMN_TYPES.includes(type) ? ["btree", "bitmap"] : [];
}

export function Structure({ table, reload }) {
  const readOnly = useReadOnly();
  const names = [...Object.keys(table.columns), ...Object.keys(table.vectors)];
  return html`
    ${!readOnly && !table.key && html`<${SetKey} table=${table} reload=${reload} />`}
    <div class="scroll">
      <table aria-label="Structure">
        <thead>
          <tr><th>Name</th><th>Type</th><th>Index</th><th>State of the index</th>${!readOnly && html`<th></th>`}</tr>
        </thead>
        <tbody>
          ${names.map((name) => html`<${Item} key=${name} table=${table} name=${name} reload=${reload} />`)}
        </tbody>
      </table>
    </div>
    ${!readOnly &&
    html`<div class="columns">
      <${AddColumn} table=${table} reload=${reload} />
      <${AddVector} table=${table} reload=${reload} />
    </div>`}
  `;
}

function Item({ table, name, reload }) {
  const readOnly = useReadOnly();
  const [dialog, setDialog] = useState(null);
  const { busy, error, run } = useAction();
  const vector = table.vectors[name];
  const index = table.indexes[name];
  const isKey = name === table.key;
  const path = tablePath(table.name, "indexes", name);
  const close = () => setDialog(null);
  const then = (action) => async () => {
    await action();
    reload();
  };
  const rebuild = () => run(then(() => put(path, { type: index.type, params: index.params })));
  const params = Object.entries(index?.params ?? {}).map(([key, value]) => `${key}: ${value}`);
  const types = suitable(table, name);
  const memory = vector && index && indexMemory(index.type, vector.dim, table.rows, index.params);

  return html`<tr>
    <td>${name} ${isKey && html`<span class="badge">key</span>`}</td>
    <td>${vector ? `vector of ${vector.dim}, ${vector.metric}` : table.columns[name]}</td>
    <td>
      ${index ? html`${index.type} <div class="muted">${params.join(", ")}</div>` : html`<span class="muted">none</span>`}
      ${memory != null && html`<div class="muted">about ${bytes(memory)} in memory</div>`}
    </td>
    <td>
      ${index && html`<span class=${`state ${index.state}`}>${STATES[index.state]}</span>`}
      ${index?.state === "pending" && vector && html` <span class="muted">until a build starts and the vector has rows</span>`}
      ${index?.error && html`<div class="error-text">${index.error}</div>`}
      ${index?.unindexed_rows > 0 && html`<div class="muted">${number(index.unindexed_rows)} rows not covered yet</div>`}
      <${ErrorBox} error=${error} />
    </td>
    ${!readOnly &&
    html`<td class="buttons">
      ${!index && types.length > 0 && html`<button onClick=${() => setDialog("index")}>Add index</button>`}
      ${index && !isKey && html`<button onClick=${() => setDialog("index")}>Change</button>`}
      ${index && types.includes(index.type) && html`<button disabled=${busy} onClick=${rebuild}>Rebuild</button>`}
      ${index && !isKey && html`<button onClick=${() => setDialog("remove")}>Remove</button>`}
      ${!isKey && html`<button class="danger" onClick=${() => setDialog("drop")}>Drop</button>`}
      ${dialog === "index" &&
      html`<${IndexDialog}
        name=${name} types=${types} index=${index} vector=${vector} rows=${table.rows} onClose=${close}
        onBuild=${(body) => then(() => put(path, body))()}
      />`}
      ${dialog === "remove" &&
      html`<${Confirm} title=${`Remove the index of ${name}`} label="Remove" onClose=${close} onConfirm=${then(() => del(path))}>
        <p>Searches will read every row instead.</p>
      <//>`}
      ${dialog === "drop" &&
      html`<${ConfirmName}
        title=${`Drop ${name}`} label="Drop" name=${name} onClose=${close}
        onConfirm=${then(() => del(tablePath(table.name, vector ? "vectors" : "columns", name)))}
      >
        <p>This deletes its values in all ${number(table.rows)} rows. It cannot be undone.</p>
      <//>`}
    </td>`}
  </tr>`;
}

function IndexDialog({ name, types, index, vector, rows, onBuild, onClose }) {
  const [type, setType] = useState(types.includes(index?.type) ? index.type : types[0]);
  const [params, setParams] = useState(index?.params ?? {});
  const given = Object.fromEntries(Object.entries(params).filter(([, v]) => v).map(([k, v]) => [k, Number(v)]));
  const memory = vector && indexMemory(type, vector.dim, rows, given);
  const { busy, error, run } = useAction();
  const submit = (event) => {
    event.preventDefault();
    const given = (PARAMS[type] ?? []).filter((param) => params[param]);
    run(async () => {
      await onBuild({ type, params: Object.fromEntries(given.map((p) => [p, Number(params[p])])) });
      onClose();
    });
  };
  return html`<${Dialog} title=${`Index of ${name}`} onClose=${onClose}>
    <form onSubmit=${submit}>
      <label>
        <span>Type</span>
        <select value=${type} onChange=${(event) => setType(event.target.value)}>
          <${Options} values=${types} selected=${type} />
        </select>
      </label>
      <p class="muted">${ABOUT[type]}</p>
      ${(PARAMS[type] ?? []).map(
        (param) => html`<label key=${param}>
          <span>${param}</span>
          <input
            type="number" min="1" placeholder="automatic" value=${params[param] ?? ""}
            onInput=${(event) => setParams({ ...params, [param]: event.target.value })}
          />
        </label>`,
      )}
      ${memory != null &&
      html`<p class="muted" data-testid="memory">
        About ${bytes(memory)} in memory once built, for ${number(rows)} rows. Building takes more
        for a while: the Stats page shows how much.
      </p>`}
      <p class="muted">Writes to this table wait during the build. Searches continue.</p>
      <${ErrorBox} error=${error} />
      <div class="actions">
        <button type="button" onClick=${onClose}>Cancel</button>
        <button class="primary" disabled=${busy}>Build index</button>
      </div>
    </form>
  <//>`;
}

function AddForm({ title, label, onSubmit, children }) {
  const { busy, error, run } = useAction();
  const submit = (event) => {
    event.preventDefault();
    run(onSubmit);
  };
  return html`<form class="card" aria-label=${title} onSubmit=${submit}>
    <h2>${title}</h2>
    <div class="fields">${children}<button disabled=${busy}>${label}</button></div>
    <${ErrorBox} error=${error} />
  </form>`;
}

function AddColumn({ table, reload }) {
  const [name, setName] = useState("");
  const [type, setType] = useState("string");
  const add = async () => {
    await put(tablePath(table.name, "columns", name), { type });
    setName("");
    reload();
  };
  return html`<${AddForm} title="Add a column" label="Add" onSubmit=${add}>
    <label><span>Name</span><${NameInput} value=${name} onInput=${setName} /></label>
    <label>
      <span>Type</span>
      <select value=${type} onChange=${(event) => setType(event.target.value)}>
        <${Options} values=${COLUMN_TYPES} selected=${type} />
      </select>
    </label>
  <//>`;
}

function AddVector({ table, reload }) {
  const empty = { dim: "", metric: "cosine" };
  const [name, setName] = useState("");
  const [vector, setVector] = useState(empty);
  const add = async () => {
    const body = { dim: Number(vector.dim), metric: vector.metric };
    await put(tablePath(table.name, "vectors", name), body);
    setName("");
    setVector(empty);
    reload();
  };
  return html`<${AddForm} title="Add a vector" label="Add" onSubmit=${add}>
    <label><span>Name</span><${NameInput} value=${name} onInput=${setName} /></label>
    <${VectorFields} ...${vector} onChange=${(values) => setVector({ ...vector, ...values })} />
  <//>`;
}

function SetKey({ table, reload }) {
  const candidates = Object.keys(table.columns).filter((name) =>
    ["int64", "string"].includes(table.columns[name]),
  );
  const [column, setColumn] = useState("");
  const [confirming, setConfirming] = useState(false);
  const set = async () => {
    await patch(tablePath(table.name), { key: column });
    reload();
  };
  if (!candidates.length) {
    return html`<p class="muted">This table has no key, and no int64 or string column to use as one.</p>`;
  }
  return html`<${AddForm} title="Set the key" label="Set key" onSubmit=${async () => setConfirming(true)}>
    <label>
      <span>Column</span>
      <select required value=${column} onChange=${(event) => setColumn(event.target.value)}>
        <option value="" selected=${!column}>Choose a column</option>
        <${Options} values=${candidates} selected=${column} />
      </select>
    </label>
    <p class="muted">
      This table was made outside Ascalon. It needs a key before rows can be saved. The values must be
      unique and never null, and the key cannot be changed later.
    </p>
  <//>
  ${confirming &&
  html`<${Confirm}
    title="Set the key" label=${`Use ${column} as the key`}
    onClose=${() => setConfirming(false)} onConfirm=${set}
  >
    <p>
      From now on, saving a row whose <strong>${column}</strong> already exists replaces the values of
      that row. The key cannot be changed later.
    </p>
  <//>`}`;
}
