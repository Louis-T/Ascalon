// Entry point: navigation by fragment, such as #/tables/artworks/structure.

import { get } from "./api.js";
import { ErrorBox, ReadOnly, useLoad } from "./common.js";
import { Create } from "./create.js";
import { Home } from "./home.js";
import { Settings } from "./settings.js";
import { Stats } from "./stats.js";
import { Table } from "./table.js";
import { html, render, useEffect, useErrorBoundary, useState } from "./vendor/preact-htm.js";

const segments = () => location.hash.replace(/^#\/?/, "").split("/").map(decodeSegment);

function decodeSegment(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
}

function usePath() {
  const [path, setPath] = useState(segments);
  useEffect(() => {
    const update = () => setPath(segments());
    addEventListener("hashchange", update);
    update(); // the address may have changed before this ran
    return () => removeEventListener("hashchange", update);
  }, []);
  return path;
}

function Page({ path }) {
  const [page, name, tab = ""] = path;
  if (page === "") return html`<${Home} />`;
  if (page === "settings") return html`<${Settings} />`;
  if (page === "stats") return html`<${Stats} />`;
  if (page === "new") return html`<${Create} />`;
  // The key gives each table a page of its own: nothing is carried over.
  if (page === "tables" && name) return html`<${Table} key=${name} name=${name} tab=${tab} />`;
  return html`<h1>This page does not exist</h1><p><a href="#/">Back to the tables</a></p>`;
}

// A mistake in one page must not leave a blank window.
function Guard({ children }) {
  const [error, reset] = useErrorBoundary();
  if (!error) return children;
  console.error(error);
  return html`<${ErrorBox} error=${new Error(`This page failed: ${error.message}`)} />
    <button onClick=${reset}>Try again</button>`;
}

function App() {
  const path = usePath();
  const { data: config, error } = useLoad(() => get("ui/config"), []);
  const link = (href, label, current) =>
    html`<a href=${href} aria-current=${current ? "page" : undefined}>${label}</a>`;
  return html`<${ReadOnly.Provider} value=${config?.read_only ?? true}>
    <header>
      <a class="brand" href="#/"><span class="logo" aria-hidden="true"></span>Ascalon</a>
      <nav>
        ${link("#/", "Tables", path[0] === "" || path[0] === "tables")}
        ${link("#/stats", "Stats", path[0] === "stats")}
        ${link("#/settings", "Settings", path[0] === "settings")}
      </nav>
      ${config?.read_only && html`<span class="muted">Read-only</span>`}
      <a href="docs" target="_blank" rel="noopener" aria-label="API (opens in a new tab)">
        API${" "}<svg class="new-tab" viewBox="0 0 12 12" aria-hidden="true">
          <path d="M4.5 2H2v8h8V7.5M7 1.5h3.5V5M10.5 1.5 5.5 6.5" />
        </svg>
      </a>
    </header>
    <main>
      <${ErrorBox} error=${error} />
      ${(config || error) && html`<${Guard}><${Page} path=${path} /><//>`}
    </main>
  <//>`;
}

render(html`<${App} />`, document.body);
