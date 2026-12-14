// Pieces shared by the pages.

import { createContext, html, useContext, useEffect, useRef, useState } from "./vendor/preact-htm.js";

export const ReadOnly = createContext(true);
export const useReadOnly = () => useContext(ReadOnly);

export const number = (value) => (value == null ? "–" : value.toLocaleString("en-US"));

export function bytes(value) {
  if (value == null) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  return `${unit && value < 100 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

export const plural = (count, one, many = `${one}s`) =>
  `${number(count)} ${count === 1 ? one : many}`;

// Loads now, again when `deps` change, and some time after each answer: `refreshMs`,
// which may be a function of the data.
// Answers to calls made before the last change are ignored.
export function useLoad(load, deps, refreshMs) {
  const [state, setState] = useState({ data: null, error: null, loading: true });
  const [round, setRound] = useState(0);
  useEffect(() => {
    let current = true;
    let timer;
    const run = async () => {
      let data;
      try {
        data = await load();
        if (current) setState({ data, error: null, loading: false });
      } catch (error) {
        if (current) setState((old) => ({ data: old.data, error, loading: false }));
      }
      const wait = typeof refreshMs === "function" ? refreshMs(data) : refreshMs;
      if (current && wait) timer = setTimeout(run, wait);
    };
    setState((old) => ({ ...old, loading: true }));
    run();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [...deps, round]);
  return { ...state, reload: () => setRound((n) => n + 1) };
}

// Runs one action at a time and keeps its error.
export function useAction() {
  const [state, setState] = useState({ busy: false, error: null });
  const run = async (action) => {
    setState({ busy: true, error: null });
    try {
      await action();
      setState({ busy: false, error: null });
    } catch (error) {
      setState({ busy: false, error });
    }
  };
  return { ...state, run };
}

export const Tile = ({ label, value, note }) => html`<div class="tile" role="group" aria-label=${label}>
  <span>${label}</span><strong>${value}</strong>${note && html`<span>${note}</span>`}
</div>`;

export const jobActive = (job) => job?.status === "queued" || job?.status === "running";

const JOB_STATES = { queued: "Queued", running: "Running", done: "Done", failed: "Failed" };

export const JobState = ({ job }) => html`<span class=${`state ${job.status}`}>${JOB_STATES[job.status]}</span>
  ${job.error && html`<div class="error-text">${job.error}</div>`}`;

export const ErrorBox = ({ error }) =>
  error && html`<p class="error" role="alert">${error.message}</p>`;

export function Dialog({ title, onClose, children }) {
  const dialog = useRef();
  useEffect(() => dialog.current.showModal(), []);
  return html`<dialog ref=${dialog} onClose=${onClose} aria-label=${title}>
    <h2>${title}</h2>
    ${children}
  </dialog>`;
}

// `onConfirm` may fail: the dialog then stays open and shows why.
export function Confirm({ title, children, label, name, onConfirm, onClose }) {
  const [typed, setTyped] = useState("");
  const { busy, error, run } = useAction();
  const submit = (event) => {
    event.preventDefault();
    run(async () => {
      await onConfirm();
      onClose();
    });
  };
  return html`<${Dialog} title=${title} onClose=${onClose}>
    <form onSubmit=${submit}>
      ${children}
      ${name !== undefined &&
      html`<label>
        <span>Type <strong>${name}</strong> to confirm</span>
        <input value=${typed} onInput=${(e) => setTyped(e.target.value)} autocomplete="off" />
      </label>`}
      <${ErrorBox} error=${error} />
      <div class="actions">
        <button type="button" onClick=${onClose}>Cancel</button>
        <button class="danger" disabled=${busy || (name !== undefined && typed !== name)}>
          ${label}
        </button>
      </div>
    </form>
  <//>`;
}

// Asks to type `name`, for what cannot be undone.
export const ConfirmName = (props) => html`<${Confirm} ...${props} />`;
