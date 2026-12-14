import { post, tablePath } from "./api.js";
import { ErrorBox, useAction, useReadOnly } from "./common.js";
import { html, useState } from "./vendor/preact-htm.js";

export const COLUMN_TYPES = [
  "string", "int32", "int64", "float32", "float64", "bool", "timestamp", "date",
  "list<string>", "list<int32>", "list<int64>",
];
export const METRICS = ["cosine", "l2", "dot"];
const KEY_TYPES = ["int64", "string"];

export const Options = ({ values, selected }) =>
  values.map((value) => html`<option value=${value} selected=${value === selected}>${value}</option>`);

// Names follow the API's rule; the browser explains it when it is broken.
export const NameInput = ({ value, onInput }) => html`<input
  value=${value}
  onInput=${(event) => onInput(event.target.value)}
  required
  pattern="[a-z][a-z0-9_]{0,62}"
  title="Small letters, digits and _, starting with a letter"
  autocomplete="off"
  spellcheck=${false}
/>`;

export const VectorFields = ({ dim, metric, onChange }) => html`
  <label>
    <span>Dimension</span>
    <input
      type="number" min="1" max="8192" required
      value=${dim} onInput=${(event) => onChange({ dim: event.target.value })}
    />
  </label>
  <label>
    <span>Metric</span>
    <select value=${metric} onChange=${(event) => onChange({ metric: event.target.value })}>
      <${Options} values=${METRICS} selected=${metric} />
    </select>
  </label>
`;

let lastId = 0;
const withId = (field) => ({ id: ++lastId, name: "", ...field });

// A list of fields in the form's state, changed by id.
function useFields(initial) {
  const [fields, setFields] = useState(() => initial.map(withId));
  return {
    fields,
    add: (field) => setFields((all) => [...all, withId(field)]),
    change: (id, values) =>
      setFields((all) => all.map((field) => (field.id === id ? { ...field, ...values } : field))),
    remove: (id) => setFields((all) => all.filter((field) => field.id !== id)),
  };
}

function definition(name, key, columns, vectors) {
  const seen = new Set();
  for (const field of [...columns, ...vectors]) {
    if (seen.has(field.name)) throw new Error(`The name '${field.name}' is used twice`);
    seen.add(field.name);
  }
  return {
    name,
    key: key.name,
    columns: Object.fromEntries(columns.map((c) => [c.name, c.type])),
    vectors: Object.fromEntries(
      vectors.map((v) => [v.name, { dim: Number(v.dim), metric: v.metric }]),
    ),
  };
}

export function Create() {
  const [name, setName] = useState("");
  const columns = useFields([{ name: "id", type: "int64" }]);
  const vectors = useFields([]);
  const [keyId, setKeyId] = useState(columns.fields[0].id);
  const { busy, error, run } = useAction();
  if (useReadOnly()) return html`<p>This page is read-only. Tables can be created with the API.</p>`;

  const candidates = columns.fields.filter((column) => KEY_TYPES.includes(column.type));
  const key = candidates.find((column) => column.id === keyId);

  const submit = (event) => {
    event.preventDefault();
    run(async () => {
      await post("tables", definition(name, key, columns.fields, vectors.fields));
      location.hash = `#/${tablePath(name)}`;
    });
  };

  return html`
    <div class="title"><h1>New table</h1></div>
    <form class="card" onSubmit=${submit}>
      <label><span>Table name</span><${NameInput} value=${name} onInput=${setName} /></label>

      <h2>Columns</h2>
      ${columns.fields.map(
        (column, i) => html`<div class="fields" role="group" aria-label=${`Column ${i + 1}`} key=${column.id}>
          <label>
            <span>Name</span>
            <${NameInput} value=${column.name} onInput=${(name) => columns.change(column.id, { name })} />
          </label>
          <label>
            <span>Type</span>
            <select
              value=${column.type}
              onChange=${(event) => columns.change(column.id, { type: event.target.value })}
            >
              <${Options} values=${COLUMN_TYPES} selected=${column.type} />
            </select>
          </label>
          <button
            type="button" aria-label=${`Remove column ${i + 1}`}
            disabled=${columns.fields.length === 1}
            onClick=${() => columns.remove(column.id)}
          >Remove</button>
        </div>`,
      )}
      <button type="button" onClick=${() => columns.add({ type: "string" })}>Add column</button>

      <label class="key-choice">
        <span>Key</span>
        <select
          required value=${key?.id ?? ""}
          onChange=${(event) => setKeyId(Number(event.target.value))}
        >
          ${!key && html`<option value="" selected>Choose a column</option>`}
          ${candidates.map(
            (column) => html`<option value=${column.id} selected=${column.id === key?.id}>
              ${column.name}
            </option>`,
          )}
        </select>
      </label>
      <p class="muted">
        The key identifies a row: saving a row with a known key updates it. It is an int64 or string
        column, and cannot be changed later.
      </p>

      <h2>Vectors</h2>
      ${vectors.fields.map(
        (vector, i) => html`<div class="fields" role="group" aria-label=${`Vector ${i + 1}`} key=${vector.id}>
          <label>
            <span>Name</span>
            <${NameInput} value=${vector.name} onInput=${(name) => vectors.change(vector.id, { name })} />
          </label>
          <${VectorFields} ...${vector} onChange=${(values) => vectors.change(vector.id, values)} />
          <button
            type="button" aria-label=${`Remove vector ${i + 1}`}
            onClick=${() => vectors.remove(vector.id)}
          >Remove</button>
        </div>`,
      )}
      <button type="button" onClick=${() => vectors.add({ dim: "", metric: "cosine" })}>
        Add vector
      </button>
      <p class="muted">Columns, vectors and indexes can also be added once the table exists.</p>

      <${ErrorBox} error=${error} />
      <div class="actions">
        <a class="button" href="#/">Cancel</a>
        <button class="primary" disabled=${busy}>Create table</button>
      </div>
    </form>
  `;
}
