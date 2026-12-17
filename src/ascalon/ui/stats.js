// The last hour of activity, as small charts sharing one time axis and one cursor.

import { get } from "./api.js";
import { bytes, ErrorBox, JobState, number, plural, useLoad } from "./common.js";
import { html, useEffect, useRef, useState } from "./vendor/preact-htm.js";
import UPlot from "./vendor/uplot.js";

const REFRESH = 5000;
const HOUR = 3600;
const SHORTEST = 300; // the time axis grows from this to an hour after a restart
const HEIGHT = 150;
const TABLE_POINTS = 24;
const JOBS = 20;

const rate = (value) => number(value >= 100 ? Math.round(value) : Number(value.toPrecision(3)));
const duration = (seconds) =>
  seconds < 1 ? `${Number((seconds * 1000).toPrecision(3))} ms` : `${Number(seconds.toPrecision(3))} s`;
const percent = (value) => `${Math.round(value * 100)}%`;

const CHARTS = [
  { title: "Searches", unit: "per second", format: rate, series: [["searches"]] },
  { title: "Rows saved", unit: "per second", format: rate, series: [["rows_saved"]] },
  { title: "Errors", unit: "answers per second", format: rate, series: [["errors"]] },
  { title: "Search time", unit: "estimated", format: duration, series: [["search_p50", "median"], ["search_p95", "95th percentile"]] },
  { title: "Write time", unit: "estimated", format: duration, series: [["write_p50", "median"], ["write_p95", "95th percentile"]] },
  { title: "Memory", unit: "", format: bytes, series: [["memory_bytes", "process"], ["cache_bytes", "LanceDB cache"]] },
  { title: "Cache hits", unit: "of lookups", format: percent, max: 1, series: [["cache_hit_rate"]] },
  { title: "S3 requests", unit: "per second", format: rate, series: [["s3_requests"]] },
  { title: "S3 traffic", unit: "per second", format: bytes, series: [["s3_bytes"]] },
  { title: "S3 errors", unit: "per second", format: rate, series: [["s3_errors"]] },
];

const show = (format, value) => (value == null ? "–" : format(value));
const clock = (seconds) => new Date(seconds * 1000).toLocaleTimeString();

function options({ format, max, series }, width, onMove) {
  const css = getComputedStyle(document.documentElement);
  const color = (name) => css.getPropertyValue(name).trim();
  const axis = {
    stroke: color("--muted"),
    font: "12px system-ui, sans-serif",
    ticks: { show: false },
    grid: { stroke: color("--line"), width: 1 },
  };
  return {
    width,
    height: HEIGHT,
    legend: { show: false },
    cursor: { sync: { key: "stats" }, drag: { x: false, y: false }, y: false },
    scales: {
      x: { range: (_, first, last) => [Math.max(last - HOUR, Math.min(first, last - SHORTEST)), last] },
      y: { range: (_, low, high) => [0, max ?? (high > 0 ? high * 1.1 : 1)] },
    },
    axes: [
      { ...axis, grid: { show: false }, size: 26, space: 70, values: (_, times) => times.map((t) => clock(t).replace(/:\d\d(?=$| )/, "")) },
      { ...axis, size: 62, space: 40, values: (_, values) => values.map((value) => show(format, value)) },
    ],
    series: [
      {},
      ...series.map((_, i) => ({ stroke: color(`--series-${i + 1}`), width: 2, points: { size: 5 } })),
    ],
    hooks: { setCursor: [(plot) => onMove(plot.cursor.idx)] },
  };
}

function Chart({ chart, points }) {
  const { title, unit, format, series } = chart;
  const box = useRef();
  const plot = useRef();
  const [index, setIndex] = useState(null);
  const data = [points.map((p) => p.time), ...series.map(([field]) => points.map((p) => p[field] ?? null))];
  const latest = useRef();
  latest.current = data;

  useEffect(() => {
    const draw = () => {
      plot.current?.destroy();
      plot.current = new UPlot(options(chart, box.current.clientWidth, setIndex), latest.current, box.current);
    };
    draw();
    const resize = new ResizeObserver(() => {
      plot.current.setSize({ width: box.current.clientWidth, height: HEIGHT });
    });
    resize.observe(box.current);
    const scheme = matchMedia("(prefers-color-scheme: dark)"); // a canvas does not follow CSS
    scheme.addEventListener("change", draw);
    return () => {
      scheme.removeEventListener("change", draw);
      resize.disconnect();
      plot.current.destroy();
    };
  }, []);
  useEffect(() => plot.current.setData(data), [points]);

  const point = points[index ?? points.length - 1] ?? points.at(-1);
  return html`<div class="card chart" role="group" aria-label=${title}>
    <h2>${title} <span class="muted">${unit}</span></h2>
    <div class="readout">
      ${series.map(
        ([field, label], i) => html`<span>
          ${label && html`<i class=${`key series-${i + 1}`}></i>`}
          <strong data-testid="value">${show(format, point[field])}</strong>
          ${label && html` <span class="muted">${label}</span>`}
        </span>`,
      )}
      ${index != null && html`<span class="muted">at ${clock(point.time)}</span>`}
    </div>
    <div ref=${box}></div>
  </div>`;
}

function Values({ points }) {
  const columns = CHARTS.flatMap(({ title, format, series }) =>
    series.map(([field, label]) => ({ field, format, title: label ? `${title}, ${label}` : title })),
  );
  return html`<details class="values">
    <summary>Show as a table</summary>
    <div class="scroll">
      <table aria-label="Latest values">
        <thead>
          <tr><th>Time</th>${columns.map(({ title }) => html`<th class="number">${title}</th>`)}</tr>
        </thead>
        <tbody>
          ${points.slice(-TABLE_POINTS).reverse().map(
            (point) => html`<tr>
              <td>${clock(point.time)}</td>
              ${columns.map(({ field, format }) => html`<td class="number">${show(format, point[field])}</td>`)}
            </tr>`,
          )}
        </tbody>
      </table>
    </div>
  </details>`;
}

// The most memory the process used while a job ran, from the points of the last hour.
function peak({ started_at: from, finished_at: to }, points, interval) {
  if (!from) return null;
  const start = new Date(from) / 1000;
  const end = to ? new Date(to) / 1000 + interval : Infinity; // the sample after catches a short job
  const during = points.filter((p) => p.time >= start && p.time <= end && p.memory_bytes != null);
  return during.length ? Math.max(...during.map((p) => p.memory_bytes)) : null;
}

function Jobs({ points, interval }) {
  const { data, error } = useLoad(() => get("jobs"), [], REFRESH);
  const jobs = data?.jobs.slice(-JOBS).reverse() ?? [];
  const took = ({ started_at: from, finished_at: to }) =>
    from && to ? duration((new Date(to) - new Date(from)) / 1000) : "–";
  return html`
    <h2 class="section">Recent jobs</h2>
    <${ErrorBox} error=${error} />
    ${data && !jobs.length && html`<p class="muted">None since the server started.</p>`}
    ${jobs.length > 0 &&
    html`<div class="scroll">
      <table aria-label="Recent jobs">
        <thead>
          <tr><th>Table</th><th>Job</th><th>State</th><th>Asked at</th><th class="number">Took</th><th class="number" title="Of the whole process, while the job ran">Peak memory</th><th class="number">Freed</th></tr>
        </thead>
        <tbody>
          ${jobs.map(
            (job) => html`<tr key=${job.id}>
              <td><a href=${`#/tables/${encodeURIComponent(job.table)}`}>${job.table}</a></td>
              <td>${job.kind}${job.column && ` of ${job.column}`}</td>
              <td><${JobState} job=${job} /></td>
              <td>${new Date(job.created_at).toLocaleTimeString()}</td>
              <td class="number">${took(job)}</td>
              <td class="number">${bytes(peak(job, points, interval))}</td>
              <td class="number">${job.result ? bytes(job.result.bytes_freed) : "–"}</td>
            </tr>`,
          )}
        </tbody>
      </table>
    </div>`}
  `;
}

export function Stats() {
  const { data, error } = useLoad(() => get("stats"), [], REFRESH);
  const points = data?.points ?? [];
  return html`
    <div class="title">
      <h1>Stats</h1>
      <span class="muted">
        Last hour, ${data ? `one point every ${plural(data.interval, "second")}` : ""}. Lost when the server restarts.
      </span>
    </div>
    <${ErrorBox} error=${error} />
    ${data && !points.length && html`<p class="empty">The first values appear a few seconds after the server starts.</p>`}
    ${points.length > 0 &&
    html`<div class="charts">
        ${CHARTS.map((chart) => html`<${Chart} key=${chart.title} chart=${chart} points=${points} />`)}
      </div>
      <${Values} points=${points} />`}
    <${Jobs} points=${points} interval=${data?.interval ?? 5} />
  `;
}
