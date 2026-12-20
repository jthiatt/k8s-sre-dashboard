"use strict";
// SRE dashboard UI: hash router, `:` command line, k9s-style keys, one render function per view. No build step.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const view = $("#view");

// ---------- html templating: interpolations are escaped unless wrapped in raw() ----------
class Raw { constructor(s) { this.s = s; } }
const raw = (s) => new Raw(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const out = (v) => v instanceof Raw ? v.s : Array.isArray(v) ? v.map(out).join("") : v == null || v === false ? "" : esc(v);
const html = (strs, ...vals) => raw(strs.reduce((a, s, i) => a + s + (i < vals.length ? out(vals[i]) : ""), ""));
const draw = (el, h) => { el.innerHTML = h.s; };

// ---------- formatting ----------
const fmtCpu = (c) => c == null ? "–" : c < 1 ? `${Math.round(c * 1000)}m` : `${+c.toFixed(c < 10 ? 2 : 1)}`;
const fmtMem = (b) => b == null ? "–" : b < 2 ** 30 ? `${Math.round(b / 2 ** 20)}Mi` : `${+(b / 2 ** 30).toFixed(1)}Gi`;
const money = (n) => n == null ? "–" : n >= 1000 ? `$${Math.round(n).toLocaleString()}` : `$${n.toFixed(n < 10 ? 2 : 0)}`;
const dur = (s) => s == null ? "–" : s < 60 ? `${s}s` : s < 3600 ? `${Math.round(s / 60)}m` : s < 172800 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`;
const since = (iso) => iso ? dur(Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000))) : "–";
const pct = (f) => f == null ? "–" : `${Math.round(f * 100)}%`;
// CPU throttling: share of CFS periods a container was paused in. Same thresholds as dashboard/throttling.py.
const THROTTLE = { warn: 0.05, serious: 0.25 };
const thrPct = (f) => f > 0 && f < 0.01 ? `${(f * 100).toFixed(1)}%` : pct(f);
const throttleLevel = (f) => f >= THROTTLE.serious ? "CRITICAL" : f >= THROTTLE.warn ? "HIGH" : "";
const throttled = (w) => (w.throttle?.peak || 0) >= THROTTLE.warn;
function throttleCell(t, hasLimit, measured) {
  if (!measured) return html`<span class="muted" title="Needs Prometheus with cAdvisor metrics (PROMETHEUS_URL)">–</span>`;
  if (!hasLimit) return html`<span class="muted" title="No CPU limit, so it can't be throttled">no limit</span>`;
  if (!t?.peak) return html`<span class="muted">0%</span>`;
  const lv = throttleLevel(t.peak);
  return html`<span title="Paused in ${thrPct(t.peak)} of CPU periods (p95 over the last hour); ${thrPct(t.now)} in the last 5 minutes">${lv ? html`<span class="badge ${lv}">${thrPct(t.peak)}</span>` : thrPct(t.peak)}</span>
    <div class="sub">now ${thrPct(t.now)}${t.pod ? " · whole pod" : ""}</div>`;
}
const uptime = (u) => u == null ? "no data" : `${(Math.floor(u * 10000) / 100).toFixed(2).replace(/\.?0+$/, "")}%`;
const short = (sha) => sha ? sha.slice(0, 7) : "–";
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

// ---------- persisted per-viewer preferences ----------
const store = {
  get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};
const state = { cluster: store.get("cluster", ""), ns: store.get("ns", ""), filters: {}, sel: null };
const cache = { workloads: null, clusters: null };
let me = null;
const meReady = fetch("/api/me").then((r) => r.ok ? r.json() : null).catch(() => null).then((m) => (me = m));
const canAct = () => !!(me?.actions && me?.can_write);

let navCtrl = new AbortController();  // aborted on navigation, so a slow view can't draw over the next one
async function api(path) {
  const r = await fetch(path, { signal: navCtrl.signal });
  if (r.status === 401) throw Object.assign(new Error("not signed in"), { signIn: (await r.json().catch(() => ({}))).sign_in || "/oauth2/start" });
  if (!r.ok) throw new Error(`${r.status}: ${(await r.text()).replace(/<[^>]+>/g, " ").trim().slice(0, 300)}`);
  return r.json();
}
const scoped = (path) => state.cluster ? `${path}${path.includes("?") ? "&" : "?"}cluster=${encodeURIComponent(state.cluster)}` : path;
const inNs = (r) => !state.ns || r.namespace === state.ns;

function setContext(cluster, ns) {
  if (cluster !== undefined) { state.cluster = cluster; store.set("cluster", cluster); }
  if (ns !== undefined) { state.ns = ns; store.set("ns", ns); }
  $("#ctx-cluster").textContent = state.cluster || "all clusters";
  $("#ctx-ns").textContent = state.ns || "all namespaces";
}

async function loadWorkloads() {
  const d = await api("/api/workloads");
  cache.workloads = d.workloads;
  return d;
}

// ---------- shared marks ----------
const st = (s, label) => html`<span class="st ${s}">${label ?? s}</span>`;
const sev = (c) => html`<span class="sev" title="${c.CRITICAL} critical, ${c.HIGH} high, ${c.MEDIUM} medium, ${c.LOW} low">${
  [["c", "CRITICAL"], ["h", "HIGH"], ["m", "MEDIUM"], ["l", "LOW"]].map(([k, s]) => html`<span class="${c[s] ? k : "zero"}">${c[s]}</span>`)}</span>`;
function meter(used, req, fmt, hasMetrics = true) {
  if (!hasMetrics) return html`<span class="muted">no metrics</span>`;
  const f = req ? used / req : null;
  if (!req && !used) return html`<span class="muted">–</span>`;
  const label = req ? `${fmt(used)} / ${fmt(req)}` : `${fmt(used)} (no request)`;
  return html`<span class="meter ${f > 1 ? "over" : ""}" title="${label}${f != null ? ` · ${pct(f)} of request` : ""}">
    <span class="bar"><i style="width:${Math.min((f ?? 0) * 100, 100)}%"></i></span><span class="lbl">${label}</span></span>`;
}
const podOk = (p) => /^(Running|Completed|Succeeded)$/.test(p.status);  // finished batch pods are fine
const firstBadPod = (pods) => pods.find((p) => !podOk(p)) || pods.find((p) => p.status !== "Completed") || pods[0];
const isBatch = (w) => w.kind === "CronJob" || w.kind === "Job";
const readyText = (w) => isBatch(w) ? w.health_reason : `${w.ready}/${w.desired} ready`;
const reasonCls = (s) => /BackOff|Err|OOM|Error|Failed|Invalid/.test(s) ? "reason-bad" : /Running|Completed|Succeeded/.test(s) ? "" : "reason-warn";
const wlHref = (w, tab) => `#/w/${enc(w.cluster)}/${enc(w.namespace)}/${w.kind}/${enc(w.name)}${tab ? `?tab=${tab}` : ""}`;
const wlLogHref = (w) => `#/logs/${enc(w.cluster)}/${enc(w.namespace)}/${enc(w.kind)}/${enc(w.name)}`;
// A short tag for a pod in merged logs: the ReplicaSet pod suffix, or the whole name.
const podTag = (pod) => { const last = pod.split("-").pop(); return last.length >= 5 ? last : pod; };
const logHref = (cluster, ns, pod, container) => `#/logs/${enc(cluster)}/${enc(ns)}/${enc(pod)}${container ? `?container=${enc(container)}` : ""}`;
const enc = encodeURIComponent;
const errBanner = (errors) => Object.entries(errors || {}).map(([c, e]) => html`<div class="banner err"><strong>${c}</strong> is unreachable: <span class="mono">${e}</span></div>`);

// ---------- sortable, filterable, keyboard-navigable table ----------
function makeTable(el, cols, { filterKey, match, initialSort, empty = "Nothing here." } = {}) {
  let rows = [], sort = initialSort || null;
  const render = () => {
    const q = (state.filters[filterKey] || "").toLowerCase();
    let shown = q && match ? rows.filter((r) => match(r).toLowerCase().includes(q)) : rows;
    if (sort) {
      const c = cols.find((c) => c.id === sort.id);
      shown = [...shown].sort((a, b) => {
        const x = c.sort(a), y = c.sort(b);
        return (x > y ? 1 : x < y ? -1 : 0) * (sort.dir === "asc" ? 1 : -1);
      });
    }
    draw(el, html`<div class="table-wrap"><table>
      <thead><tr>${cols.map((c) => html`<th class="${c.cls || ""} ${c.opt ? "opt" : ""}" ${c.sort ? raw(`data-sort="${c.id}"`) : ""}
        ${sort?.id === c.id ? raw(`aria-sort="${sort.dir === "asc" ? "ascending" : "descending"}"`) : ""}>${c.label}</th>`)}</tr></thead>
      <tbody>${shown.length ? shown.map((r) => html`<tr ${r.href ? raw(`data-href="${esc(r.href)}"`) : ""} ${r.logs ? raw(`data-logs="${esc(r.logs)}"`) : ""}
        class="${r.href && r.href === state.sel ? "sel" : ""}">${cols.map((c) => html`<td class="${c.cls || ""} ${c.opt ? "opt" : ""}">${c.cell(r)}</td>`)}</tr>`)
        : html`<tr><td colspan="${cols.length}" class="empty">${q ? `No rows match “${q}”.` : empty}</td></tr>`}</tbody></table></div>`);
  };
  el.addEventListener("click", (e) => {
    const th = e.target.closest("th[data-sort]");
    if (!th) return;
    const id = th.dataset.sort;
    sort = { id, dir: sort?.id === id && sort.dir === "desc" ? "asc" : "desc" };
    render();
  });
  return { set(r) { rows = r; render(); }, render };
}

function filterBox(key, placeholder) {
  return html`<input class="filter" data-filter="${key}" type="search" placeholder="${placeholder}" value="${state.filters[key] || ""}" aria-label="${placeholder}">`;
}
view.addEventListener("input", (e) => {
  const key = e.target.dataset?.filter;
  if (key) { state.filters[key] = e.target.value; view.dispatchEvent(new CustomEvent("refilter")); }
});
view.addEventListener("click", (e) => {
  if (e.target.closest("a, button, input, select, label")) return;
  const tr = e.target.closest("tr[data-href]");
  if (tr) location.hash = tr.dataset.href;
});

// ---------- views ----------
const views = {};

views.overview = async () => {
  const [clusters, wl, status] = await Promise.all([
    api("/api/clusters"), loadWorkloads(), api("/api/status").catch((e) => ({ error: e.message })),
  ]);
  cache.clusters = clusters;
  const ws = wl.workloads.filter((w) => (!state.cluster || w.cluster === state.cluster) && inNs(w));
  const cs = clusters.filter((c) => !state.cluster || c.name === state.cluster);
  const problems = ws.filter((w) => w.health === "down" || w.health === "degraded")
    .sort((a, b) => (a.health === "down" ? 0 : 1) - (b.health === "down" ? 0 : 1) || b.restarts - a.restarts);
  const incidents = (status.incidents || []).filter((i) => i.active);
  const exposed = Object.values(ws.filter((w) => w.vulns.counts.CRITICAL).reduce((g, w) => {  // same image in several clusters: one row
    const k = `${w.namespace}/${w.name}`;
    (g[k] ??= { ...w, clusters: [] }).clusters.push(w.cluster);
    return g;
  }, {})).sort((a, b) => b.vulns.risk - a.vulns.risk);
  const sum = (k) => cs.reduce((a, c) => a + c[k], 0);
  const hot = ws.filter(throttled).sort((a, b) => b.throttle.peak - a.throttle.peak), measured = ws.some((w) => w.throttle != null);
  const gpuWs = ws.filter((w) => w.gpu_usage), wasted = gpuWs.filter((w) => w.gpu_usage.level).sort((a, b) => b.gpu_usage.idle_monthly - a.gpu_usage.idle_monthly);
  const emptyNodes = cs.flatMap((c) => (c.gpu_nodes || []).filter((n) => n.allocated < n.gpus).map((n) => ({ ...n, cluster: c.name }))).sort((a, b) => b.free_monthly - a.free_monthly);
  draw(view, html`
    <div class="head"><div><h1>${problems.length ? `${plural(problems.length, "workload")} need${problems.length === 1 ? "s" : ""} attention` : "All workloads healthy"}</h1>
      <p class="muted">${plural(cs.length, "cluster")} · ${plural(ws.length, "workload")} · ${plural(sum("pods"), "pod")}</p></div></div>
    ${errBanner(Object.fromEntries(clusters.filter((c) => c.error).map((c) => [c.name, c.error])))}
    <dl class="figures">
      <div><dt>Healthy workloads</dt><dd>${ws.filter((w) => w.health === "healthy").length}<small> of ${ws.length}</small></dd></div>
      <div><dt>Pod restarts</dt><dd>${ws.reduce((a, w) => a + w.restarts, 0)}</dd></div>
      <div><dt>CPU used of requested</dt><dd>${pct(sum("cpu") / sum("cpu_request"))}</dd></div>
      <div><dt>Est. monthly cost</dt><dd>${money(sum("monthly"))}</dd></div>
      <div><dt>Critical CVEs</dt><dd>${ws.reduce((a, w) => a + w.vulns.counts.CRITICAL, 0)}</dd></div>
    </dl>
    <div class="cols">
      <section class="panel"><h2>Needs attention</h2>
        ${problems.length || incidents.length ? html`<ul class="attention">
          ${incidents.map((i) => html`<li>${st("alert", "alert")}<span class="what"><a href="#/status">${i.rule || i.detector}</a>
            <span class="sub"> · ${i.severity}, since ${dur(Math.round((Date.now() - i.started_ms) / 1000))} ago</span></span></li>`)}
          ${problems.slice(0, 12).map((w) => {
            const bad = w.pods_brief.filter((p) => !podOk(p));
            return html`<li>${st(w.health)}<span class="what"><a class="name" href="${wlHref(w)}">${w.name}</a>
              <span class="sub"> ${w.cluster}/${w.namespace} · ${readyText(w)}${bad.length && !isBatch(w) ? ` · ${[...new Set(bad.map((p) => p.status))].join(", ")}` : ""}</span></span>
              ${bad[0] ? html`<a class="btn" href="${logHref(w.cluster, w.namespace, bad[0].name)}">Logs</a>` : ""}</li>`;
          })}</ul>` : html`<p class="muted">No degraded workloads or active incidents.</p>`}
      </section>
      <section class="panel"><h2>Critical vulnerabilities</h2>
        ${exposed.length ? html`<ul class="attention">${exposed.slice(0, 8).map((w) => html`<li>${sev(w.vulns.counts)}
          <span class="what"><a class="name" href="${wlHref(w, "security")}">${w.name}</a><span class="sub"> ${w.clusters.join(", ")} · ${w.vulns.fixable} fixable</span></span></li>`)}</ul>`
          : html`<p class="muted">No critical findings${ws.some((w) => w.vulns.scanned) ? "" : ". No Trivy reports found: is Trivy Operator installed?"}</p>`}
      </section>
      <section class="panel"><h2>CPU throttling</h2>
        ${hot.length ? html`<ul class="attention">${hot.slice(0, 8).map((w) => html`<li><span class="badge ${throttleLevel(w.throttle.peak)}">${thrPct(w.throttle.peak)}</span>
          <span class="what"><a class="name" href="${wlHref(w, "resources")}">${w.name}</a><span class="sub"> ${w.cluster}/${w.namespace} · now ${thrPct(w.throttle.now)}, ${w.throttle.secs.toFixed(2)} CPU-s lost/s</span></span></li>`)}</ul>
          ${hot.length > 8 ? html`<p><a href="#/workloads?throttled=1">All ${hot.length} throttled workloads</a></p>` : ""}`
          : html`<p class="muted">${measured ? "No workload is paused in 5% or more of its CPU periods." : "Not measured: throttling needs Prometheus with cAdvisor metrics (PROMETHEUS_URL)."}</p>`}
      </section>
      ${gpuWs.length || emptyNodes.length ? html`<section class="panel" id="idle-gpus"><h2>Idle GPUs</h2>
        ${wasted.length || emptyNodes.length ? html`<ul class="attention">
          ${wasted.slice(0, 6).map((w) => html`<li><span class="badge ${GPU_LEVEL[w.gpu_usage.level][0]}">${pct(w.gpu_usage.util_avg)}</span>
            <span class="what"><a class="name" href="${wlHref(w, "cost")}">${w.name}</a><span class="sub"> ${w.cluster}/${w.namespace} · ${w.gpu} × ${w.gpu_usage.model || "GPU"} · ${money(w.gpu_usage.idle_monthly)}/month idle</span></span></li>`)}
          ${emptyNodes.slice(0, 4).map((n) => html`<li><span class="badge CRITICAL">${n.gpus - n.allocated} free</span>
            <span class="what"><span class="mono">${n.name}</span><span class="sub"> ${n.cluster} · ${n.allocated} of ${n.gpus} ${n.model || "GPUs"} held · ${money(n.free_monthly)}/month unallocated</span></span></li>`)}</ul>
          <p><a href="#/gpu">All GPUs</a></p>`
          : html`<p class="muted">${gpuWs.some((w) => w.gpu_usage.util_avg != null) ? "Every GPU averaged 40% busy or more over 24 hours." : "Not measured: GPU utilization needs the DCGM exporter in Prometheus (PROMETHEUS_URL)."} <a href="#/gpu">All GPUs</a></p>`}
      </section>` : ""}
    </div>
    <section><h2>Clusters</h2><div id="clusters"></div></section>`);
  makeTable($("#clusters"), [
    { id: "name", label: "Cluster", sort: (c) => c.name, cell: (c) => html`<span class="name">${c.name}</span>${c.error ? html`<div class="sub reason-bad">unreachable</div>` : ""}` },
    { id: "health", label: "Workload health", sort: (c) => c.healthy / (c.workloads || 1), cell: (c) => html`
      <span class="split" title="${c.healthy} healthy, ${c.degraded} degraded, ${c.down} down">${["healthy", "degraded", "down"].map((k) => c[k] ? html`<i class="${k}" style="flex:${c[k]}"></i>` : "")}
      ${c.workloads - c.healthy - c.degraded - c.down > 0 ? html`<i class="other" style="flex:${c.workloads - c.healthy - c.degraded - c.down}"></i>` : ""}</span>
      <div class="sub">${c.healthy} healthy${c.degraded ? `, ${c.degraded} degraded` : ""}${c.down ? `, ${c.down} down` : ""}</div>` },
    { id: "pods", label: "Pods", cls: "num", sort: (c) => c.pods, cell: (c) => c.pods },
    { id: "restarts", label: "Restarts", cls: "num", opt: true, sort: (c) => c.restarts, cell: (c) => c.restarts },
    { id: "cpu", label: "CPU", opt: true, sort: (c) => c.cpu, cell: (c) => meter(c.cpu, c.cpu_request, fmtCpu) },
    { id: "mem", label: "Memory", opt: true, sort: (c) => c.memory, cell: (c) => meter(c.memory, c.mem_request, fmtMem) },
    { id: "cost", label: "Est. / month", cls: "num", sort: (c) => c.monthly, cell: (c) => money(c.monthly) },
    { id: "vulns", label: "Critical / high", opt: true, sort: (c) => c.critical * 100 + c.high, cell: (c) => html`<span class="sev"><span class="${c.critical ? "c" : "zero"}">${c.critical}</span><span class="${c.high ? "h" : "zero"}">${c.high}</span></span>` },
  ], { initialSort: { id: "cost", dir: "desc" } }).set(cs.map((c) => ({ ...c, href: `#/workloads?ctx=${enc(c.name)}` })));
  return { refresh: views.overview };
};

views.workloads = async (_, q) => {
  if (q.get("ctx")) { setContext(q.get("ctx")); history.replaceState(null, "", "#/workloads"); }
  if (q.get("filter") != null) state.filters.wl = q.get("filter");
  const problemsOnly = q.get("problems") === "1", throttledOnly = q.get("throttled") === "1";
  draw(view, html`<div class="head"><div><h1>Workloads</h1><p class="muted" id="wl-sub">Loading…</p></div>
    <div class="filters">${filterBox("wl", "Filter by name, namespace, image")}
      ${me?.create_workloads ? html`<button class="btn primary" type="button" id="wl-new">New workload…</button>` : ""}
      <span class="seg" role="group" aria-label="Show"><button type="button" data-show="all" aria-pressed="${!problemsOnly && !throttledOnly}">All</button><button type="button" data-show="problems" aria-pressed="${problemsOnly}">Problems</button><button type="button" data-show="throttled" aria-pressed="${throttledOnly}">CPU throttled</button></span></div></div>
    <div id="wl-err"></div><div id="wl"></div>`);
  $("#wl-new")?.addEventListener("click", () => newWorkload(null, 0));
  $$("[data-show]").forEach((b) => b.addEventListener("click", () => { location.hash = { problems: "#/workloads?problems=1", throttled: "#/workloads?throttled=1" }[b.dataset.show] || "#/workloads"; }));
  const multi = !state.cluster;
  const table = makeTable($("#wl"), [
    { id: "health", label: "Health", sort: (w) => ({ down: 0, degraded: 1, healthy: 3 })[w.health] ?? 2, cell: (w) => st(w.health) },
    { id: "name", label: "Name", sort: (w) => w.name, cell: (w) => html`<span class="name">${w.name}</span><div class="sub">${w.namespace}${multi ? ` · ${w.cluster}` : ""}</div>` },
    { id: "kind", label: "Kind", opt: true, sort: (w) => w.kind, cell: (w) => w.kind },
    { id: "ready", label: "Ready", cls: "num", sort: (w) => isBatch(w) ? -1 : w.ready / (w.desired || 1),
      cell: (w) => isBatch(w) ? html`<span class="sub">${w.health_reason}</span>` : html`${w.ready}/${w.desired}${w.hpa ? html`<div class="sub">HPA ${w.hpa.min}–${w.hpa.max}${w.hpa.at_max ? html` <span class="badge HIGH">at max</span>` : ""}</div>` : ""}` },
    { id: "restarts", label: "Restarts", cls: "num", sort: (w) => w.restarts, cell: (w) => w.restarts },
    { id: "cpu", label: "CPU", opt: true, sort: (w) => w.cpu, cell: (w) => meter(w.cpu, w.cpu_request, fmtCpu, w.has_metrics) },
    { id: "mem", label: "Memory", opt: true, sort: (w) => w.memory, cell: (w) => meter(w.memory, w.mem_request, fmtMem, w.has_metrics) },
    { id: "throttle", label: "CPU throttled", cls: "num", sort: (w) => w.throttle?.peak ?? (w.throttle ? 0 : -1), cell: (w) => throttleCell(w.throttle, w.cpu_limit, w.throttle != null) },
    { id: "cost", label: "Est. / month", cls: "num", opt: true, sort: (w) => w.cost.monthly, cell: (w) => money(w.cost.monthly) },
    { id: "vulns", label: "Vulnerabilities", sort: (w) => w.vulns.risk, cell: (w) => w.vulns.scanned ? sev(w.vulns.counts) : html`<span class="muted">not scanned</span>` },
    { id: "age", label: "Age", cls: "num", opt: true, sort: (w) => w.age, cell: (w) => dur(w.age) },
  ], { filterKey: "wl", match: (w) => `${w.name} ${w.namespace} ${w.cluster} ${w.kind} ${w.images.join(" ")}`, initialSort: throttledOnly ? { id: "throttle", dir: "desc" } : { id: "health", dir: "asc" },
    empty: throttledOnly ? "No workload is paused in 5% or more of its CPU periods." : "No workloads in this scope." });
  view.addEventListener("refilter", table.render);
  const refresh = async () => {
    const d = await loadWorkloads();
    const rows = d.workloads.filter((w) => (!state.cluster || w.cluster === state.cluster) && inNs(w) && (!problemsOnly || w.health === "down" || w.health === "degraded") && (!throttledOnly || throttled(w)))
      .map((w) => ({ ...w, href: wlHref(w), logs: w.pods_brief[0] ? logHref(w.cluster, w.namespace, firstBadPod(w.pods_brief).name) : null }));
    draw($("#wl-err"), html`${errBanner(d.errors)}`);
    $("#wl-sub").textContent = `${plural(rows.length, "workload")} in ${state.cluster || "all clusters"}${state.ns ? ` / ${state.ns}` : ""}`;
    table.set(rows);
  };
  await refresh();
  return { refresh, cleanup: () => view.removeEventListener("refilter", table.render) };
};

views.workload = async ([cluster, ns, kind, name], q) => {
  const w = await api(`/api/workloads/${enc(cluster)}/${enc(ns)}/${kind}/${enc(name)}`);
  const tab = q.get("tab") || (w.batch?.runs ? "runs" : "pods");
  const firstBad = w.pods.length ? firstBadPod(w.pods) : null;
  const vs = w.vuln_summary;
  const tabs = [...(w.batch?.runs ? [["runs", "Runs", w.batch.runs.length]] : []), ["pods", "Pods", w.pods.length], ["events", "Events", w.events.length], ...(w.resources ? [["resources", "Resources", w.resources.oom ? "!" : null]] : []), ["cost", "Cost"],
    ["security", "Security", vs.scanned || w.misconfig ? vs.counts.CRITICAL + vs.counts.HIGH + w.exposed_secrets.length + (w.misconfig?.counts.CRITICAL || 0) + (w.misconfig?.counts.HIGH || 0) : null], ["pipeline", "Pipeline"],
    ["runbooks", "Runbooks", w.runbooks.length], ...(w.apm ? [["slos", "SLOs"]] : []), ...(me?.traffic?.includes(cluster) ? [["traffic", "Traffic"]] : []), ["spec", "Spec"]];
  draw(view, html`
    <div class="crumbs"><a href="#/workloads?ctx=${enc(cluster)}">${cluster}</a> / ${ns} / ${kind}</div>
    <div class="head"><div><h1 class="name">${name}</h1><p>${st(w.health)} <span class="muted">· ${readyText(w)}${w.batch?.schedule ? html` · <code>${w.batch.schedule}</code> · last success ${w.batch.last_success ? `${since(w.batch.last_success)} ago` : "never"}` : ` · up ${dur(w.age)}`}${w.argo_app ? ` · Argo app ${w.argo_app}` : ""}</span></p></div>
      <div class="filters">${firstBad ? html`<a class="btn primary" href="${logHref(cluster, ns, firstBad.name)}">View logs</a>` : ""}
        ${w.pods.length > 1 ? html`<a class="btn" href="${wlLogHref({ cluster, namespace: ns, kind, name })}">All pods' logs</a>` : ""}
        ${canAct() && RESTARTABLE.includes(kind) ? actBtn("restart", { cluster, namespace: ns, kind, name }, "Restart", "r") : ""}
        ${canAct() && SCALABLE.includes(kind) ? actBtn("scale", { cluster, namespace: ns, kind, name, replicas: w.desired, hpa: w.resources?.hpa }, "Scale", "s") : ""}
        ${canAct() && RESTARTABLE.includes(kind) && w.argo_app ? actBtn("gitops-pr", { cluster, namespace: ns, kind, name, containers: w.containers }, "Open fix PR…") : ""}
        ${canAct() && RESTARTABLE.includes(kind) && !w.pipeline?.auto_sync ? actBtn("set-image", { cluster, namespace: ns, kind, name, containers: w.containers, cves: vs.scanned ? vs.counts : null }, "Update image…") : ""}
      ${me?.explain && ["degraded", "down"].includes(w.health) ? explainBtn({ cluster, namespace: ns, kind, name }) : ""}
      ${w.runbooks.slice(0, 2).map((r) => html`<a class="btn" href="#/runbooks/${r.slug}">Runbook: ${r.title}</a>`)}</div></div>
    ${w.gpu_usage?.level ? html`<div class="banner ${w.gpu_usage.level === "idle" ? "err" : ""}">${w.gpu_usage.text} <a href="#/gpu">All GPUs</a></div>` : ""}
    <dl class="figures">
      <div><dt>Restarts</dt><dd>${w.restarts}</dd></div>
      <div><dt>CPU used / requested</dt><dd>${fmtCpu(w.cpu)}<small> / ${fmtCpu(w.cpu_request)}</small></dd></div>
      <div><dt>Memory used / requested</dt><dd>${fmtMem(w.memory)}<small> / ${fmtMem(w.mem_request)}</small></dd></div>
      ${w.gpu_usage ? html`<div><dt>GPUs busy, 24h avg</dt><dd>${pct(w.gpu_usage.util_avg)}<small> of ${plural(w.gpu, "GPU")}</small></dd></div>` : ""}
      <div><dt>Est. monthly cost</dt><dd>${money(w.cost.monthly)}</dd></div>
      <div><dt>Critical / high CVEs</dt><dd>${vs.scanned ? `${vs.counts.CRITICAL} / ${vs.counts.HIGH}` : "–"}</dd></div>
    </dl>
    <div class="tabs" role="tablist">${tabs.map(([id, label, n]) => html`<button role="tab" data-tab="${id}" aria-selected="${id === tab}">${label}${n != null ? html`<span class="count">${n}</span>` : ""}</button>`)}</div>
    <div id="tab"></div>`);
  $$("[data-tab]").forEach((b) => b.addEventListener("click", () => history.replaceState(null, "", `${wlHref(w, b.dataset.tab)}`) || render()));
  const el = $("#tab");
  const tabResult = ({
    runs: () => makeTable(el, [
      { id: "name", label: "Job", sort: (r) => r.started || "", cell: (r) => html`<span class="name">${r.name}</span>` },
      { id: "state", label: "Result", sort: (r) => r.state, cell: (r) => html`${st({ Complete: "success", Failed: "failure", Running: "in_progress" }[r.state], r.state)}${r.reason ? html`<div class="sub reason-bad">${r.reason}</div>` : ""}` },
      { id: "started", label: "Started", cls: "num", sort: (r) => r.started || "", cell: (r) => r.started ? `${since(r.started)} ago` : "–" },
      { id: "took", label: "Took", cls: "num", sort: (r) => r.duration ?? -1, cell: (r) => dur(r.duration) },
      { id: "logs", label: "", cell: (r) => { const p = w.pods.find((p) => p.name.startsWith(r.name + "-")); return p ? html`<a class="btn" href="${logHref(cluster, ns, p.name)}">Logs</a>` : html`<span class="sub">pod removed</span>`; } },
    ], { initialSort: { id: "name", dir: "desc" }, empty: w.batch.suspended ? "Suspended: no runs are scheduled." : "No runs kept. Raise successfulJobsHistoryLimit to keep more." })
      .set(w.batch.runs.map((r) => { const p = w.pods.find((p) => p.name.startsWith(r.name + "-")); return { ...r, href: p ? logHref(cluster, ns, p.name) : null }; })),
    pods: () => makeTable(el, [
      { id: "name", label: "Pod", sort: (p) => p.name, cell: (p) => html`<span class="name">${p.name}</span>` },
      { id: "status", label: "Status", sort: (p) => p.status, cell: (p) => html`<span class="${reasonCls(p.status)}">${p.status}</span>` },
      { id: "ready", label: "Ready", sort: (p) => p.ready, cell: (p) => p.ready },
      { id: "restarts", label: "Restarts", cls: "num", sort: (p) => p.restarts, cell: (p) => html`${p.restarts}${p.last_termination ? html`<div class="sub reason-bad">last: ${p.last_termination}</div>` : ""}` },
      { id: "cpu", label: "CPU", cls: "num", sort: (p) => p.cpu, cell: (p) => fmtCpu(p.cpu) },
      { id: "mem", label: "Memory", cls: "num", sort: (p) => p.memory, cell: (p) => fmtMem(p.memory) },
      { id: "node", label: "Node", opt: true, sort: (p) => p.node, cell: (p) => html`<span class="mono sub">${p.node}</span>` },
      { id: "age", label: "Age", cls: "num", opt: true, sort: (p) => p.age, cell: (p) => dur(p.age) },
      { id: "logs", label: "", cell: (p) => html`<a class="btn" href="${logHref(cluster, ns, p.name)}">Logs</a>
        ${p.restarts ? html`<a class="btn" href="${logHref(cluster, ns, p.name)}${"?previous=1"}">Previous</a>` : ""}
        ${me?.explain && !["Running", "Completed"].includes(p.status) ? explainBtn({ cluster, namespace: ns, kind, name, pod: p.name }, "Explain") : ""}
        ${me?.terminal && p.status === "Running" ? html`<a class="btn" href="${termHref(cluster, ns, p.name)}" title="Open a shell in this pod (t)">Terminal</a>` : ""}
        ${canAct() ? actBtn("delete-pod", { cluster, namespace: ns, name: p.name }, "Delete", "d") : ""}` },
    ], { empty: "No pods." }).set(w.pods.map((p) => ({ ...p, href: logHref(cluster, ns, p.name), logs: logHref(cluster, ns, p.name) }))),
    events: () => makeTable(el, [
      { id: "type", label: "Type", sort: (e) => e.type, cell: (e) => html`<span class="${e.type === "Warning" ? "reason-warn" : "muted"}">${e.type}</span>` },
      { id: "reason", label: "Reason", sort: (e) => e.reason, cell: (e) => html`<strong>${e.reason}</strong>` },
      { id: "message", label: "Message", cls: "wrap", cell: (e) => html`${e.message}<div class="sub mono">${e.object}</div>` },
      { id: "count", label: "Count", cls: "num", sort: (e) => e.count, cell: (e) => e.count },
      { id: "last", label: "Last seen", cls: "num", sort: (e) => e.last, cell: (e) => `${since(e.last)} ago` },
    ], { empty: "No recent events. Kubernetes keeps events for about an hour." }).set(w.events),
    cost: () => draw(el, costPanel(w)),
    resources: () => draw(el, resourcesPanel(w, { cluster, namespace: ns, kind, name })),
    security: () => draw(el, html`${secretsAlert(w.exposed_secrets, false)}${securityPanel(w.vuln_reports)}${misconfigPanel(w.misconfig)}`),
    pipeline: () => draw(el, w.pipeline ? pipelinePanel(w.pipeline) : html`<p class="empty">No Argo CD Application manages this workload.
      Argo is matched by its tracking annotation, or the <code>app.kubernetes.io/instance</code> label.</p>`),
    slos: () => sloPanel(el, w).catch((e) => draw(el, html`<div class="banner err">${e.message}</div>`)),
    runbooks: () => draw(el, w.runbooks.length ? runbookList(w.runbooks) : html`<p class="empty">No runbook mentions ${name} or its pod states. <a href="#/runbooks">Browse runbooks</a>.</p>`),
    spec: () => draw(el, html`<dl class="kv">
      <dt>Images</dt><dd>${w.images.map((i) => html`<div class="mono">${i}</div>`)}</dd>
      <dt>Requests</dt><dd class="mono">cpu ${fmtCpu(w.cpu_request)}, memory ${fmtMem(w.mem_request)} (all replicas)</dd>
      <dt>Limits</dt><dd class="mono">cpu ${w.cpu_limit ? fmtCpu(w.cpu_limit) : "none"}, memory ${w.mem_limit ? fmtMem(w.mem_limit) : "none"}</dd>
      <dt>Labels</dt><dd>${Object.entries(w.labels).map(([k, v]) => html`<div class="mono sub">${k}=${v}</div>`)}</dd>
      <dt>Conditions</dt><dd>${w.conditions.length ? w.conditions.map((c) => html`<div>${st(c.status === "True" ? "healthy" : "degraded", c.type)} <span class="muted">${c.message}</span></div>`) : "–"}</dd></dl>`),
    traffic: () => trafficPanel(el, { cluster, namespace: ns, workload: name }),
  })[tab]?.();
  return { target: { cluster, namespace: ns, kind, name, replicas: w.desired }, cleanup: tabResult?.stop };
};

function costPanel(w) {
  const c = w.cost, r = w.recommendation;
  return html`<div class="cols"><div><dl class="kv">
      <dt>Estimated monthly</dt><dd><strong>${money(c.monthly)}</strong></dd>
      <dt>CPU</dt><dd>${money(c.cpu_monthly)} <span class="muted">· billed on ${fmtCpu(Math.max(w.cpu_request, w.cpu))} cores</span></dd>
      <dt>Memory</dt><dd>${money(c.mem_monthly)} <span class="muted">· billed on ${fmtMem(Math.max(w.mem_request, w.memory))}</span></dd>
      ${w.gpu_usage ? html`<dt>GPU</dt><dd>${money(c.gpu_monthly)} <span class="muted">· ${w.gpu} × ${w.gpu_usage.model || "GPU"} at $${w.gpu_usage.hourly}/hour, ${pct(w.gpu_usage.util_avg)} busy over 24h, GPU memory ${gpuMem(w.gpu_usage)}</span></dd>` : ""}
      <dt>Idle (requested, unused)</dt><dd>${money(c.idle_monthly)}</dd>
      <dt>CPU efficiency</dt><dd>${pct(c.cpu_efficiency)} of request in use</dd>
      <dt>Memory efficiency</dt><dd>${pct(c.mem_efficiency)} of request in use</dd></dl></div>
    <div>${r ? html`<div class="panel"><h2>${r.save_monthly ? `Save about ${money(r.save_monthly)} a month` : r.kind === "gpu" ? "Use the GPU or give it back" : "Set resource requests"}</h2><p>${r.text}</p></div>`
      : html`<p class="muted">Requests look in line with usage.</p>`}
      <p class="sub">Each resource is billed at the larger of request and current usage, the OpenCost allocation model. Current usage is a point-in-time sample from metrics-server.</p></div></div>`;
}

const SECRET_FIX = "Rotate the credential now: it is in every copy of the image, including registry caches. Then remove the file from the build (.dockerignore, multi-stage build), rebuild, and inject the secret at runtime from a Secret or your secret manager.";

function secretsAlert(found, showWorkload = true) {
  if (!found?.length) return "";
  return html`<div class="banner err secrets"><strong>${found.length} secret${found.length === 1 ? "" : "s"} baked into ${showWorkload ? "images" : "this image"}.</strong> ${SECRET_FIX}
    <ul>${found.map((s) => html`<li><span class="badge ${s.severity}">${s.severity}</span> <strong>${s.title}</strong> in <span class="mono">${s.target}</span>
      ${showWorkload ? html` · ${s.linked ? html`<a class="name" href="${wlHref(s, "security")}">${s.name}</a>` : html`<span class="name">${s.name}</span>`} <span class="sub">${s.namespace} · ${s.cluster}</span>` : ""}
      <div class="sub mono">${s.image} · ${s.match}</div></li>`)}</ul></div>`;
}

function misconfigPanel(a) {
  if (!a) return html`<section><h2>Configuration</h2><p class="empty">No config audit for this workload. Trivy Operator writes ConfigAuditReports when it scans the namespace.</p></section>`;
  return html`<section><div class="head"><div><h2>Configuration</h2><p class="muted">Kubernetes security checks this workload fails · scanned ${since(a.scanned)} ago</p></div>${sev(a.counts)}</div>
    ${a.checks.length ? html`<ol class="steps">${a.checks.map((c) => html`<li><span class="badge ${c.severity}">${c.severity}</span> <strong>${c.title}</strong> <span class="mono sub">${c.id}</span>
      ${c.messages.map((m) => html`<p class="sub">${m}</p>`)}<p>${c.remediation}</p></li>`)}</ol>` : html`<p class="muted">Passes every check.</p>`}</section>`;
}

function securityPanel(reports) {
  if (!reports.length) return html`<p class="empty">No vulnerability report for this workload's images. Reports come from Trivy Operator; check it's installed and has scanned this namespace.</p>`;
  return html`${reports.map((r) => html`<section>
    <div class="head"><div><h2 class="mono">${r.image}</h2><p class="muted">container ${r.container}${r.os ? ` · ${r.os}` : ""} · scanned ${since(r.scanned)} ago · ${r.fixable} of ${r.vulnerabilities.length} fixable</p></div>${sev(r.counts)}</div>
    ${r.remediation.length ? html`<div class="panel"><h2>How to fix</h2><ol class="steps">${r.remediation.map((s) => html`<li><strong>${s.title}</strong>
      <p>${s.detail}</p>${s.command ? html`<pre><code>RUN ${s.command}</code></pre>` : ""}
      ${Object.values(s.fixes).some(Boolean) ? html`<p>Clears ${sev(s.fixes)}</p>` : ""}</li>`)}</ol></div>` : ""}
    <h3 style="margin:1.25rem 0 .5rem">Findings</h3>
    <div class="table-wrap"><table><thead><tr><th>CVE</th><th>Severity</th><th>Package</th><th>Installed</th><th>Fixed in</th><th class="opt">Title</th></tr></thead><tbody>
    ${r.vulnerabilities.map((v) => html`<tr><td><a class="mono" href="${v.primaryLink || `https://nvd.nist.gov/vuln/detail/${v.vulnerabilityID}`}" target="_blank" rel="noopener">${v.vulnerabilityID}</a></td>
      <td><span class="badge ${v.severity}">${v.severity}</span></td><td class="mono">${v.resource}</td><td class="mono sub">${v.installedVersion}</td>
      <td class="mono">${v.fixedVersion || html`<span class="muted">no fix</span>`}</td><td class="wrap opt">${v.title}</td></tr>`)}</tbody></table></div></section>`)}`;
}

// ---------- resources: requests, limits, usage, recommendations, VPA (#31) ----------
const parseCpu = (v) => !v ? null : v.endsWith("m") ? parseFloat(v) / 1000 : parseFloat(v);
const parseMem = (v) => { if (!v) return null; const m = v.match(/^([\d.]+)(Ki|Mi|Gi|Ti|K|M|G|T)?$/); if (!m) return NaN;
  return parseFloat(m[1]) * ({ Ki: 2 ** 10, Mi: 2 ** 20, Gi: 2 ** 30, Ti: 2 ** 40, K: 1e3, M: 1e6, G: 1e9, T: 1e12 }[m[2]] || 1); };
const VPA_MODES = { Off: "Recommend only. Nothing restarts.", Initial: "Sets requests when pods are created (on the next rollout).",
  Recreate: "Evicts pods to apply new requests.", Auto: "Applies new requests, evicting pods when needed." };

function resourcesPanel(w, t0) {
  const r = w.resources, act = canAct() && !w.pipeline?.auto_sync;
  const rt = (c, prefill, label, primary) => actBtn("set-resources", { ...t0, container: c.name, current: c.set, prefill, used: { cpu: c.cpu_used, mem: c.mem_used },
    replicas: r.replicas, prices: r.prices }, label);
  const recCell = (c, rec, src) => rec ? html`<div class="rec"><span class="mono">${rec.cpu_request ? `cpu ${rec.cpu_request}` : ""}${rec.cpu_limit === "" ? " (no limit)" : ""}
    ${rec.mem_request ? ` · mem ${rec.mem_request}` : ""}</span> <span class="sub">${src}: ${rec.why.join("; ")}</span> ${act ? rt(c, rec, "Apply…") : ""}</div>` : "";
  return html`
    ${r.oom ? html`<div class="banner err">OOMKilled recently: the container needs more memory than its limit. Usage stops at the limit, so the real peak is higher.</div>` : ""}
    ${r.containers.filter((c) => (c.throttle?.peak || 0) >= THROTTLE.warn).map((c) => html`<div class="banner ${c.throttle.peak >= THROTTLE.serious ? "err" : ""}">
      ${c.name} is CPU throttled: paused in ${thrPct(c.throttle.peak)} of CPU periods (p95, last hour; ${thrPct(c.throttle.now)} now), losing ${c.throttle.secs.toFixed(2)} CPU-seconds per second.
      Its CPU limit (${c.set.limits.cpu}) is the bottleneck even if average use looks low: remove it, or raise it above peak use.
      ${act ? rt(c, { cpu_limit: "", cpu_request: c.set.requests.cpu || c.set.limits.cpu }, "Remove CPU limit…") : ""}</div>`)}
    ${r.throttle_risk ? html`<div class="banner">CPU is near its limit: the container is likely being throttled (an estimate; Prometheus would measure it).</div>` : ""}
    ${w.pipeline?.auto_sync && canAct() ? html`<div class="banner">Argo CD app ${w.argo_app} has auto-sync on: change requests and limits in Git, or it puts them back.</div>` : ""}
    <div class="table-wrap"><table><thead><tr><th>Container</th><th>CPU request / limit</th><th class="num">CPU peak</th><th class="num">CPU throttled</th><th>Memory request / limit</th><th class="num">Memory peak</th><th>Recommendation</th><th></th></tr></thead><tbody>
    ${r.containers.map((c) => html`<tr><td class="name">${c.name}</td>
      <td class="mono">${c.set.requests.cpu || html`<span class="muted">${c.cpu_request ? "= limit" : "none"}</span>`} / ${c.set.limits.cpu || html`<span class="muted">none</span>`}</td>
      <td class="num">${fmtCpu(c.cpu_used)}</td>
      <td class="num">${throttleCell(c.throttle, c.cpu_limit, r.throttle_measured)}</td>
      <td class="mono">${c.set.requests.memory || html`<span class="muted">${c.mem_request ? "= limit" : "none"}</span>`} / ${c.set.limits.memory || html`<span class="muted">none</span>`}</td>
      <td class="num">${fmtMem(c.mem_used)}${c.mem_limit && c.mem_used > 0.9 * c.mem_limit ? html` <span class="badge HIGH">near limit</span>` : ""}</td>
      <td class="wrap">${recCell(c, c.recommendation, "From usage")}${recCell(c, c.vpa, "VPA")}${!c.recommendation && !c.vpa ? html`<span class="muted">No usage data yet</span>` : ""}</td>
      <td>${act ? rt(c, {}, "Edit…") : ""}</td></tr>`)}</tbody></table></div>
    <h3 style="margin:1.25rem 0 .5rem">Horizontal Pod Autoscaler</h3>
    ${hpaSection(w, r, t0)}
    <h3 style="margin:1.25rem 0 .5rem">Vertical Pod Autoscaler</h3>
    ${!r.vpa_supported ? html`<p class="muted">VPA isn't installed in this cluster, so the recommendation above comes from the dashboard's own usage numbers. Install the <a href="https://github.com/kubernetes/autoscaler/tree/master/vertical-pod-autoscaler" target="_blank" rel="noopener">VPA</a> recommender for recommendations from longer history.</p>`
      : r.vpa ? html`<p>VPA <span class="mono">${r.vpa.name}</span> in <strong>${r.vpa.mode}</strong> mode: ${VPA_MODES[r.vpa.mode] || ""}
          ${r.vpa.conditions.filter((c) => c.status === "True").map((c) => html`<span class="sub"> · ${c.type}</span>`)}</p>
        ${canAct() ? html`<div class="filters">${actBtn("vpa", { ...t0, mode: r.vpa.mode }, "Change mode…")} ${actBtn("vpa", { ...t0, mode: "remove" }, "Remove VPA…")}</div>` : ""}`
      : html`<p class="muted">No VPA for this workload. One in Off mode gathers recommendations without changing anything.</p>
        ${canAct() ? actBtn("vpa", { ...t0, mode: "Off" }, "Create VPA…") : ""}`}`;
}

function hpaSection(w, r, t0) {
  const h = r.hpa, t = { ...t0, hpa: h, replicas: r.replicas, argo_app: w.argo_app };
  if (!["Deployment", "StatefulSet"].includes(t0.kind)) return html`<p class="muted">Only Deployments and StatefulSets can autoscale.</p>`;
  if (!h) return html`<p class="muted">No HPA: replicas stay at ${r.replicas} whatever the load.</p>${canAct() ? actBtn("autoscale", t, "Autoscale…") : ""}`;
  const limited = h.conditions.find((c) => c.type === "ScalingLimited" && c.status === "True");
  const bad = h.conditions.filter((c) => c.type !== "ScalingLimited" && c.status === "False");
  return html`
    ${h.at_max ? html`<div class="banner err">At its maximum of ${h.max} replicas${limited?.message ? `: ${limited.message}` : ""}. Raise the maximum, or give each pod more resources.</div>` : ""}
    ${bad.map((c) => html`<div class="banner err">${c.type}: ${c.reason} ${c.message}</div>`)}
    <p>HPA <span class="mono">${h.name}</span>: <strong>${h.current ?? "?"}</strong> replicas (min ${h.min}, max ${h.max})${h.desired != null && h.desired !== h.current ? `, scaling to ${h.desired}` : ""}</p>
    <ul class="plain" style="margin-bottom:.75rem">${h.metrics.map((m) => html`<li>${m.resource || m.type}: ${m.current != null ? `${m.current}%` : "–"} of requests, target ${m.target != null ? `${m.target}%` : "–"}</li>`)}</ul>
    ${canAct() ? html`<div class="filters">${actBtn("autoscale", t, "Change…")} ${actBtn("autoscale-off", t, "Stop autoscaling…")}</div>` : ""}`;
}

function pipelinePanel(p) {
  const latestMain = p.runs.find((r) => r.event === "push");
  return html`
    ${p.ci_error ? html`<div class="banner">${p.ci_error}</div>` : ""}
    <dl class="figures">
      <div><dt>Argo sync</dt><dd>${st(p.sync)}</dd></div>
      <div><dt>Argo health</dt><dd>${st(p.health)}</dd></div>
      <div><dt>Deploys, last 7 days</dt><dd>${p.dora.deploys_7d}</dd></div>
      <div><dt>CI success rate</dt><dd>${pct(p.dora.ci_success_rate)}</dd></div>
      <div><dt>Median CI time</dt><dd>${dur(p.dora.ci_median_seconds)}</dd></div>
    </dl>
    <div class="cols"><div><h2 style="margin-bottom:.75rem">Argo CD</h2><dl class="kv">
      <dt>Application</dt><dd class="mono">${p.name} <span class="muted">(${p.project})</span></dd>
      <dt>Cluster</dt><dd class="mono">${p.cluster} → ${p.destination}</dd>
      <dt>Source</dt><dd class="mono">${p.repo}<br>${p.path} @ ${p.target_revision}</dd>
      <dt>Synced revision</dt><dd class="mono">${short(p.revision)}</dd>
      <dt>Auto-sync</dt><dd>${p.auto_sync ? "on" : "off (manual sync)"}</dd>
      ${p.operation ? html`<dt>Last sync</dt><dd>${st(p.operation.phase === "Succeeded" ? "success" : p.operation.phase === "Running" ? "in_progress" : "failure", p.operation.phase)} <span class="muted">${since(p.operation.finished)} ago · ${p.operation.message}</span></dd>` : ""}
      <dt>Images</dt><dd>${p.images.map((i) => html`<div class="mono">${i}</div>`)}</dd></dl>
      ${canAct() ? html`<div class="filters" style="margin-top:1rem">${actBtn("argo-sync", { cluster: p.cluster, namespace: p.namespace, name: p.name }, `Sync to ${p.target_revision}`)}</div>` : ""}
      ${p.fix_prs?.length ? html`<h3 style="margin:1.25rem 0 .5rem">Fix pull requests</h3><ul class="plain">${p.fix_prs.map((x) => html`<li>
        <a href="${x.url}" target="_blank" rel="noopener">#${x.number}</a> ${x.title}
        <span class="sub">· ${x.deployed ? html`<strong style="color:var(--up)">deployed</strong>` : x.state === "merged" ? "merged, waiting for Argo CD to sync" : x.state} · ${since(x.created)} ago</span></li>`)}</ul>` : ""}
      <h3 style="margin:1.25rem 0 .5rem">Deploy history</h3>
      ${canAct() && p.auto_sync && p.history.length > 1 ? html`<p class="sub">Rollback is off while auto-sync is on: Argo CD would sync straight back to ${p.target_revision}. Revert in Git, or turn off auto-sync.</p>` : ""}
      <ol class="timeline">${p.history.map((h) => html`<li><span class="muted">${since(h.deployed)} ago</span><span class="mono">${short(h.revision)}${h.revision === p.revision ? html` <span class="muted">(current)</span>` : ""}</span>
        ${canAct() && !p.auto_sync && h.revision !== p.revision ? actBtn("argo-rollback", { cluster: p.cluster, namespace: p.namespace, name: p.name, history_id: h.id, revision: h.revision }, "Roll back") : ""}</li>`)}</ol></div>
    <div><h2 style="margin-bottom:.75rem">GitHub Actions${p.ci_repo ? html` · <a class="mono" href="https://github.com/${p.ci_repo}/actions" target="_blank" rel="noopener">${p.ci_repo}</a>` : ""}</h2>
      ${latestMain && latestMain.conclusion === "failure" && p.runs.find((r) => r.deployed) === latestMain ? html`<div class="banner err">The deployed build comes from a <strong>failed</strong> CI run. Check whether its image was ever pushed.</div>` : ""}
      ${p.runs.length ? html`<div class="table-wrap"><table><thead><tr><th>Run</th><th>Result</th><th class="opt">Branch</th><th class="num">Took</th><th class="num">When</th></tr></thead><tbody>
      ${p.runs.map((r) => html`<tr><td><a href="${r.url}" target="_blank" rel="noopener">${r.workflow}</a> <span class="mono sub">${short(r.sha)}</span>
        ${r.deployed ? html`<strong class="sub" style="color:var(--accent)">deployed</strong>` : ""}<div class="sub">${r.title} · ${r.actor}</div></td>
        <td>${st(r.conclusion || r.status, r.conclusion || r.status.replace("_", " "))}</td><td class="opt mono sub">${r.branch}</td>
        <td class="num">${dur(r.duration)}</td><td class="num">${since(r.started)} ago</td></tr>`)}</tbody></table></div>`
      : p.ci_error ? "" : html`<p class="muted">No workflow runs in ${p.ci_repo}. If CI lives in another repo, set the <code>sre-dashboard/ci-repo</code> annotation on the Application.</p>`}</div></div>`;
}

// A one-series trend: cost per step (hour or day), hover a point for its value.
function spark(values, steps, hourly) {
  if (!values || values.length < 2) return "";
  const W = 96, H = 22, max = Math.max(...values, 1e-9), x = (i) => 2 + i * (W - 4) / (values.length - 1), y = (v) => H - 2 - (v / max) * (H - 4);
  const label = (i) => steps?.[i] ? new Date(steps[i]).toLocaleString(undefined, hourly ? { hour: "numeric", day: "numeric", month: "short" } : { month: "short", day: "numeric" }) : `#${i + 1}`;
  return raw(`<svg class="spark" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="cost trend, ${esc(money(values[0]))} to ${esc(money(values.at(-1)))} per ${hourly ? "hour" : "day"}">
    <polyline points="${values.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ")}"/>
    ${values.map((v, i) => `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="5"><title>${esc(label(i))}: ${esc(money(v))}</title></circle>`).join("")}</svg>`);
}

views.cost = async (_, q) => {
  const window = q.get("window") || store.get("costWindow", "7d");
  const d = await api(scoped(`/api/cost?window=${enc(window)}`));
  const hist = Object.values(d.history || {}), sources = new Set(hist.map((h) => h.source));
  const hourly = d.window === "1d", stepsOf = (c) => d.history?.[c]?.steps;
  const both = hist.some((h) => h.source === "opencost" && h.usage_source === "prometheus");
  const basis = both ? `Allocated cost from OpenCost where it has attributed a workload, otherwise requests and average usage from Prometheus; rightsizing from p95. Over the last ${d.window}, as a monthly rate.`
    : sources.size === 1 && sources.has("opencost") ? `Allocated cost from OpenCost over the last ${d.window}, as a monthly rate.`
    : sources.size === 1 && sources.has("prometheus") ? `Requests and average usage over the last ${d.window} from Prometheus, at $${d.prices.cpu_core_hourly}/core-hour and $${d.prices.mem_gb_hourly}/GB-hour.`
    : sources.has("opencost") || sources.has("prometheus") ? `OpenCost or Prometheus history over the last ${d.window} where available; elsewhere one live sample.`
    : `Estimated from requests and live usage at $${d.prices.cpu_core_hourly}/core-hour and $${d.prices.mem_gb_hourly}/GB-hour.`;
  const sampled = hist.length === 0 || sources.has(null);
  const rows = d.workloads.filter(inNs);
  const savings = rows.reduce((a, r) => a + (r.recommendation?.save_monthly || 0), 0);
  const max = Math.max(...d.by_cluster.map((c) => c.monthly), 1);
  draw(view, html`<div class="head"><div><h1>Cost</h1><p class="muted">${basis}</p></div>
      <div class="filters">${sources.has("opencost") || sources.has("prometheus") ? html`<div class="seg" role="group" aria-label="Window">${d.windows.map((w) => html`<a href="#/cost?window=${w}" class="${w === d.window ? "on" : ""}" ${w === d.window ? raw('aria-current="true"') : ""}>${w}</a>`)}</div>` : ""}
      ${filterBox("cost", "Filter workloads")}</div></div>
    ${errBanner(d.errors)}
    ${hist.filter((h) => h.error).map((h) => html`<div class="banner err">Cost history unavailable, using one live sample instead: <span class="mono">${h.error}</span></div>`)}
    ${sampled ? html`<div class="banner">Usage is one metrics-server sample, so a quiet moment makes everything look over-provisioned. Set <code>OPENCOST_URL</code> or <code>PROMETHEUS_URL</code> for cost and usage over 1, 7 or 30 days.</div>` : ""}
    <dl class="figures">
      <div><dt>Est. monthly</dt><dd>${money(d.total_monthly)}</dd></div>
      <div><dt>Idle (requested, unused)</dt><dd>${money(d.idle_monthly)}<small> ${pct(d.idle_monthly / d.total_monthly)}</small></dd></div>
      ${d.gpu_monthly ? html`<div><dt>GPUs</dt><dd>${money(d.gpu_monthly)}<small> ${money(d.gpu_idle_monthly)} idle · <a href="#/gpu">details</a></small></dd></div>` : ""}
      <div><dt>Rightsizing could save</dt><dd>${money(savings)}<small> /month</small></dd></div>
      <div><dt>Workloads to rightsize</dt><dd>${rows.filter((r) => r.recommendation).length}</dd></div>
    </dl>
    <div class="cols">
      <section><h2>By cluster</h2><div class="hbar">${d.by_cluster.map((c) => html`<span class="mono">${c.cluster}</span>
        <span class="track" title="${c.cluster}: ${money(c.monthly)} a month, ${money(c.idle_monthly)} idle"><i style="width:${(c.monthly / max) * 100}%"></i></span><span class="v">${spark(c.trend, stepsOf(c.cluster), hourly)} ${money(c.monthly)}</span>`)}</div></section>
      <section><h2>Top namespaces</h2><div class="hbar">${d.by_namespace.filter(inNs).slice(0, 8).map((n) => html`<span class="mono">${n.namespace}<span class="sub"> ${n.cluster}</span></span>
        <span class="track" title="${money(n.monthly)} a month"><i style="width:${(n.monthly / max) * 100}%"></i></span><span class="v">${spark(n.trend, stepsOf(n.cluster), hourly)} ${money(n.monthly)}</span>`)}</div></section>
    </div>
    <section><h2>Workloads</h2><div id="cost-t"></div></section>`);
  const t = makeTable($("#cost-t"), [
    { id: "name", label: "Workload", sort: (r) => r.name, cell: (r) => html`<span class="name">${r.name}</span><div class="sub">${r.namespace} · ${r.cluster}</div>` },
    { id: "monthly", label: "Est. / month", cls: "num", sort: (r) => r.monthly, cell: (r) => money(r.monthly) },
    { id: "cpu", label: "CPU in use", cls: "num", opt: true, sort: (r) => r.cpu_efficiency ?? 9, cell: (r) => pct(r.cpu_efficiency) },
    { id: "mem", label: "Memory in use", cls: "num", opt: true, sort: (r) => r.mem_efficiency ?? 9, cell: (r) => pct(r.mem_efficiency) },
    { id: "idle", label: "Idle / month", cls: "num", sort: (r) => r.idle_monthly ?? 0, cell: (r) => money(r.idle_monthly) },
    { id: "rec", label: "Recommendation", cls: "wrap", sort: (r) => r.recommendation?.save_monthly ?? 0, cell: (r) => r.recommendation
      ? html`${r.recommendation.save_monthly ? html`<strong>Save ${money(r.recommendation.save_monthly)}</strong>: ` : ""}<span class="muted">${r.recommendation.text}</span>` : html`<span class="muted">–</span>` },
  ], { filterKey: "cost", match: (r) => `${r.name} ${r.namespace} ${r.cluster}`, initialSort: { id: "monthly", dir: "desc" } });
  view.addEventListener("refilter", t.render);
  t.set(rows.map((r) => ({ ...r, href: wlHref(r, "cost") })));
  if (q.get("window")) store.set("costWindow", window);
  return { cleanup: () => view.removeEventListener("refilter", t.render) };
};

// ---------- GPUs ----------
const GPU_LEVEL = { idle: ["CRITICAL", "Idle"], low: ["HIGH", "Underused"] };
const gpuBadge = (u) => u.util_avg == null ? html`<span class="muted" title="No DCGM series for its pods">not measured</span>`
  : html`${u.level ? html`<span class="badge ${GPU_LEVEL[u.level][0]}">${GPU_LEVEL[u.level][1]}</span> ` : ""}${pct(u.util_avg)}`;
const gpuMem = (u) => u.mem_total ? `${fmtMem(u.mem_used)} / ${fmtMem(u.mem_total)}` : "–";
const gpuCount = (u) => html`${u.gpus}<span class="sub"> × ${u.model || "GPU"}</span>`;

views.gpu = async () => {
  const d = await api(scoped("/api/gpu"));
  const rows = d.workloads.filter(inNs), nodes = (d.nodes || []).filter((n) => !state.cluster || n.cluster === state.cluster);
  const sum = (xs, f) => xs.reduce((a, x) => a + (f(x) || 0), 0);
  const free = sum(nodes, (n) => n.gpus - n.allocated), freeCost = sum(nodes, (n) => n.free_monthly);
  const unmeasured = Object.entries(d.sources || {}).filter(([c, s]) => !s.source && rows.some((r) => r.cluster === c));
  const prices = Object.entries(d.prices.by_model).map(([m, p]) => `${m.toUpperCase()} $${p}`).join(", ");
  draw(view, html`<div class="head"><div><h1>GPUs</h1><p class="muted">A pod holds its GPUs whole, busy or not. Busy is the share of time a kernel ran,
      from NVIDIA's DCGM exporter; the 24-hour average decides waste (under ${pct(d.thresholds.idle)} idle, under ${pct(d.thresholds.low)} underused).
      Priced at ${prices ? `${prices}, else ` : ""}$${d.prices.default} per GPU-hour.</p></div>
      <div class="filters">${me?.create_workloads ? html`<button class="btn primary" type="button" id="gpu-new">New workload…</button>` : ""}${filterBox("gpu", "Filter workloads")}</div></div>
    ${errBanner(d.errors)}
    ${Object.entries(d.sources || {}).filter(([, s]) => s.error).map(([c, s]) => html`<div class="banner err"><strong>${c}</strong>: <span class="mono">${s.error}</span></div>`)}
    ${unmeasured.length ? html`<div class="banner">Utilization isn't measured in ${unmeasured.map(([c]) => c).join(", ")}: it needs the DCGM exporter scraped by Prometheus (<code>PROMETHEUS_URL</code>). Cost still shows.</div>` : ""}
    ${free ? html`<div class="banner err">${plural(free, "GPU")} on GPU nodes ${free === 1 ? "isn't" : "aren't"} allocated to any pod: ${money(freeCost)} a month. Scale the GPU node pool down, or let the cluster autoscaler remove empty GPU nodes.</div>` : ""}
    <dl class="figures">
      <div><dt>GPUs in use</dt><dd>${sum(rows, (r) => r.gpus)}${d.nodes ? html`<small> / ${sum(nodes, (n) => n.gpus)} on nodes</small>` : ""}</dd></div>
      <div><dt>GPU cost / month</dt><dd>${money(sum(rows, (r) => r.monthly))}</dd></div>
      <div><dt>Idle GPU spend / month</dt><dd>${money(sum(rows, (r) => r.idle_monthly))}</dd></div>
      <div><dt>Idle or underused</dt><dd>${rows.filter((r) => r.level).length}<small> of ${rows.length} workloads</small></dd></div>
      ${d.nodes ? html`<div><dt>Unallocated / month</dt><dd>${money(freeCost)}<small> ${plural(free, "GPU")}</small></dd></div>` : ""}
    </dl>
    <section><h2>Workloads</h2><div id="gpu-t"></div></section>
    ${d.nodes ? html`<section><h2>GPU nodes</h2><div id="gpu-n"></div></section>` : ""}`);
  const t = makeTable($("#gpu-t"), [
    { id: "name", label: "Workload", sort: (r) => r.name, cell: (r) => html`<span class="name">${r.name}</span><div class="sub">${r.namespace} · ${r.cluster} · ${readyText(r)}</div>` },
    { id: "gpus", label: "GPUs", sort: (r) => r.gpus, cell: gpuCount },
    { id: "now", label: "Busy now", cls: "num", sort: (r) => r.util ?? -1, cell: (r) => pct(r.util) },
    { id: "avg", label: "Busy, 24h avg", cls: "num", sort: (r) => r.util_avg ?? 9, cell: gpuBadge },
    { id: "mem", label: "GPU memory", cls: "num", opt: true, sort: (r) => r.mem_used ?? -1, cell: gpuMem },
    { id: "monthly", label: "Per month", cls: "num", sort: (r) => r.monthly, cell: (r) => money(r.monthly) },
    { id: "idle", label: "Idle / month", cls: "num", sort: (r) => r.idle_monthly ?? -1, cell: (r) => money(r.idle_monthly) },
    { id: "text", label: "What to do", cls: "wrap", opt: true, cell: (r) => r.text ? html`<span class="muted">${r.text}</span>` : html`<span class="muted">–</span>` },
  ], { filterKey: "gpu", match: (r) => `${r.name} ${r.namespace} ${r.cluster} ${r.model}`, initialSort: { id: "idle", dir: "desc" },
    empty: "No workloads in this scope ask for a GPU." });
  view.addEventListener("refilter", t.render);
  t.set(rows.map((r) => ({ ...r, href: wlHref(r, "cost") })));
  if (d.nodes) makeTable($("#gpu-n"), [
    { id: "name", label: "Node", sort: (n) => n.name, cell: (n) => html`<span class="mono">${n.name}</span><div class="sub">${n.cluster}</div>` },
    { id: "model", label: "Model", sort: (n) => n.model || "", cell: (n) => n.model || "–" },
    { id: "alloc", label: "Allocated", cls: "num", sort: (n) => n.allocated / n.gpus, cell: (n) => html`${n.allocated} / ${n.gpus}` },
    { id: "free", label: "Unallocated / month", cls: "num", sort: (n) => n.free_monthly, cell: (n) => n.free_monthly ? html`<span class="reason-bad">${money(n.free_monthly)}</span>` : "–" },
  ], { initialSort: { id: "free", dir: "desc" }, empty: "No nodes with GPUs." }).set(nodes);
  $("#gpu-new")?.addEventListener("click", () => newWorkload(d, 1));
  return { refresh: views.gpu, cleanup: () => view.removeEventListener("refilter", t.render) };
};

// Create a Deployment or Job from an image or a Git repo (built only if it has unit tests and they pass), with or
// without GPUs: the cost before you click, and a time limit on Jobs.
async function newWorkload(g, defaultGpus = 0) {
  g = g || await api("/api/gpu");
  cache.clusters ||= await api("/api/clusters");
  const cl = cache.clusters.filter((c) => !c.error && (!state.cluster || c.name === state.cluster)).map((c) => c.name);
  const d = document.createElement("dialog");
  d.className = "confirm";
  draw(d, html`<form method="dialog">
    <h2>New workload</h2>
    <div class="grid2">
      <label class="field">Cluster <select id="nw-cluster">${cl.map((c) => html`<option>${c}</option>`)}</select></label>
      <label class="field">Namespace <input id="nw-ns" required autocomplete="off" spellcheck="false" value="${state.ns}" placeholder="ml"></label>
      <label class="field">Kind <select id="nw-kind"><option value="Job">Job: runs to completion (training, batch)</option><option value="Deployment">Deployment: keeps running (serving, notebook)</option></select></label>
      <label class="field">Name <input id="nw-name" required autocomplete="off" spellcheck="false" pattern="[a-z0-9]([\-a-z0-9]*[a-z0-9])?" maxlength="52" placeholder="train-recsys"></label></div>
    ${me.build_from_git ? html`<div class="seg" role="group" aria-label="Source"><button type="button" data-src="git" aria-pressed="true">Git repo</button><button type="button" data-src="image" aria-pressed="false">Image</button></div>` : ""}
    <div id="nw-git-f" ${me.build_from_git ? "" : raw("hidden")}>
      <label class="field">Repo <span class="sub">needs a Dockerfile or Containerfile with a <code>test</code> stage that runs the unit tests</span>
        <input id="nw-repo" autocomplete="off" spellcheck="false" placeholder="https://github.com/acme/app"></label>
      <div class="grid2"><label class="field">Branch or tag <input id="nw-ref" autocomplete="off" spellcheck="false" value="main"></label>
        <label class="field">Dockerfile <span class="sub">optional</span> <input id="nw-file" autocomplete="off" spellcheck="false" placeholder="Dockerfile or Containerfile"></label></div>
      <div id="nw-pre" class="sub"></div></div>
    <label class="field" id="nw-image-f" ${me.build_from_git ? raw("hidden") : ""}>Image <input id="nw-image" autocomplete="off" spellcheck="false" placeholder="nvcr.io/nvidia/pytorch:24.05-py3"></label>
    <label class="field">Command <span class="sub">optional, one argument per line; empty runs the image's own</span><textarea id="nw-cmd" rows="2" spellcheck="false" placeholder="python&#10;train.py"></textarea></label>
    <div class="grid2">
      <label class="field">GPUs per pod <input id="nw-gpus" type="number" min="0" max="${g.limits.max_gpus}" step="1" value="${defaultGpus}"></label>
      <label class="field">GPU model <select id="nw-model"></select></label>
      <label class="field">CPU <input id="nw-cpu" required autocomplete="off" value="4"></label>
      <label class="field">Memory <input id="nw-mem" required autocomplete="off" value="16Gi"></label>
      <label class="field" id="nw-rep-f" hidden>Replicas <input id="nw-rep" type="number" min="1" step="1" value="1"></label>
      <label class="field" id="nw-hours-f">Stop after (hours) <input id="nw-hours" type="number" min="1" max="${g.limits.max_job_hours}" step="1" value="24"></label></div>
    <div id="nw-summary" class="sub"></div>
    <label class="field" id="nw-typed-f" hidden><span id="nw-typed-l"></span> <input id="nw-typed" autocomplete="off" spellcheck="false"></label>
    <div class="actions"><button value="" formnovalidate class="ghost">Cancel</button><button value="ok" id="nw-ok">Create</button></div>
  </form>`);
  document.body.appendChild(d);
  const f = (id) => $(`#nw-${id}`, d), ok = f("ok");
  let src = me.build_from_git ? "git" : "image", pre = null, preSeq = 0, preTimer;
  const preflight = async () => {  // what the server will check before it builds: show it as they type
    const n = ++preSeq, repo = f("repo").value.trim();
    pre = null; update();
    if (!repo) { draw(f("pre"), html``); return; }
    draw(f("pre"), html`<p>Checking the repo…</p>`);
    const q = new URLSearchParams({ repo, ref: f("ref").value.trim() || "main", dockerfile: f("file").value.trim() });
    const r = await fetch(`/api/builds/preflight?${q}`), b = await r.json().catch(() => ({ error: `${r.status} ${r.statusText}` }));
    if (n !== preSeq) return;
    pre = r.ok ? b : { ok: false, error: b.error };
    draw(f("pre"), pre.error ? html`<div class="banner err">${pre.error}</div>` : !pre.checked ? html`<p>${pre.note}</p>`
      : html`<ul class="checks">${pre.checks.map((c) => html`<li class="${c.ok ? "ok" : "reason-bad"}">${c.ok ? "✓" : "✗"} <strong>${c.name}</strong> <span class="muted">${c.detail}</span></li>`)}</ul>
        ${pre.ok ? html`<p>The build runs the <code>test</code> stage first; the workload is created only if the tests pass.</p>` : ""}`);
    update();
  };
  $$("[data-src]", d).forEach((b) => b.addEventListener("click", () => {
    src = b.dataset.src;
    $$("[data-src]", d).forEach((x) => x.setAttribute("aria-pressed", x === b));
    f("git-f").hidden = src !== "git"; f("image-f").hidden = src !== "image";
    update();
  }));
  ["repo", "ref", "file"].forEach((id) => f(id)?.addEventListener("input", () => { clearTimeout(preTimer); preTimer = setTimeout(preflight, 500); }));
  const models = () => g.models[f("cluster").value] || [];
  const fillModels = () => draw(f("model"), html`<option value="">Any${models().length ? "" : " (no GPU nodes seen)"}</option>${models().map((m) => html`<option value="${m.model}">${m.model} · $${m.hourly}/h · ${m.free} free</option>`)}`);
  const update = () => {
    const job = f("kind").value === "Job", gpus = Number(f("gpus").value) || 0, reps = job ? 1 : Number(f("rep").value) || 1;
    f("rep-f").hidden = job; f("hours-f").hidden = !job;
    const m = models().find((x) => x.model === f("model").value), hourly = m ? m.hourly : g.prices.default, n = gpus * reps;
    const free = m ? m.free : models().reduce((a, x) => a + x.free, 0), warns = [];
    if (n > g.limits.max_gpus) warns.push(`${n} GPUs is more than the limit (${g.limits.max_gpus}).`);
    if (gpus && models().length && n > free) warns.push(`Only ${free} ${m ? m.model + " " : ""}GPUs are free: pods wait in Pending until some are, or the cluster autoscaler adds a node.`);
    if (gpus && m && gpus > m.max_per_node) warns.push(`No ${m.model} node has ${gpus} GPUs: a pod needs all of its GPUs on one node.`);
    if (!job && gpus) warns.push("A Deployment holds its GPUs until you scale it to 0. Idle GPUs show on the GPUs page and the Overview.");
    draw(f("summary"), html`<p>${gpus ? job ? html`Up to <strong>${money(n * hourly * (Number(f("hours").value) || 0))}</strong> in GPUs (${n} × $${hourly}/h for at most ${f("hours").value}h)`
      : html`About <strong>${money(n * hourly * 730)}</strong> a month for ${plural(n, "GPU")} at $${hourly}/h` : "No GPUs"}, plus CPU and memory.
      ${job ? "The Job is stopped at that limit and deleted an hour after it finishes." : ""}</p>${warns.map((x) => html`<p class="warn-text">${x}</p>`)}`);
    const typed = new RegExp(me.prod_pattern, "i").test(f("cluster").value);
    f("typed-f").hidden = !typed;
    f("typed-l").textContent = `${f("cluster").value} looks like production. Type the name (${f("name").value || "…"}) to confirm`;
    ok.textContent = src === "git" ? "Build and create" : "Create";
    ok.disabled = n > g.limits.max_gpus || (typed && f("typed").value !== f("name").value) || (src === "git" ? !pre?.ok : !f("image").value.trim());
  };
  f("cluster").addEventListener("change", () => { fillModels(); update(); });
  $$("input, select, textarea", d).forEach((i) => i.addEventListener("input", update));
  fillModels(); update();
  d.showModal();
  (f("ns").value ? f("name") : f("ns")).focus();
  d.addEventListener("close", async () => {
    const cluster = f("cluster").value, namespace = f("ns").value.trim(), kind = f("kind").value, name = f("name").value.trim();
    const cmd = f("cmd").value.split("\n").map((s) => s.trim()).filter(Boolean);
    const source = src === "git" ? { repo: f("repo").value.trim(), ref: f("ref").value.trim() || "main", dockerfile: f("file").value.trim() || undefined } : { image: f("image").value.trim() };
    const body = { cluster, namespace, kind, name, ...source, cpu: f("cpu").value.trim(), memory: f("mem").value.trim(),
      gpus: Number(f("gpus").value) || 0, gpu_model: f("model").value || undefined, confirm: f("typed").value, command: cmd.length ? cmd : undefined,
      ...(kind === "Job" ? { max_hours: Number(f("hours").value) } : { replicas: Number(f("rep").value) }) };
    const answered = d.returnValue === "ok";
    d.remove();
    if (!answered) return;
    const r = await fetch("/api/actions/create-workload", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const b = await r.json().catch(() => ({ message: `${r.status} ${r.statusText}` }));
    toast(b.message, r.ok ? "ok" : "err");
    const build = b.message?.match(/as Job [^/]+\/(\S+?):/)?.[1];  // a Git build: follow the build first
    if (r.ok) { cache.workloads = null; location.hash = wlHref({ cluster, namespace, kind: build ? "Job" : kind, name: build || name }); }
  });
}

views.security = async () => {
  const d = await api(scoped("/api/vulns"));
  const rows = d.workloads.filter(inNs);
  const configs = d.misconfig.filter(inNs);
  draw(view, html`<div class="head"><div><h1>Security</h1><p class="muted">Image vulnerabilities, Kubernetes misconfigurations and leaked secrets from Trivy Operator, worst first.</p></div>${filterBox("sec", "Filter by workload, image, CVE or check")}</div>
    ${errBanner(d.errors)}
    ${secretsAlert(d.exposed_secrets.filter(inNs))}
    ${rows.length ? "" : html`<div class="banner">No VulnerabilityReports found. Install <a href="https://aquasecurity.github.io/trivy-operator/" target="_blank" rel="noopener">Trivy Operator</a> and it will scan running workloads.</div>`}
    <dl class="figures">${["CRITICAL", "HIGH", "MEDIUM", "LOW"].map((s) => html`<div><dt><span class="badge ${s}">${s.toLowerCase()}</span></dt><dd>${d.totals[s]}</dd></div>`)}
      <div><dt>Fixable</dt><dd>${rows.reduce((a, r) => a + r.fixable, 0)}</dd></div></dl>
    <section><h2>Workloads by risk</h2><div id="sec-w"></div></section>
    <section><h2>Most widespread CVEs</h2><div id="sec-c"></div></section>
    <section><h2>Misconfigurations</h2><p class="muted">Failed Kubernetes security checks (ConfigAuditReports). Open a workload for each check's fix.</p><div id="sec-m"></div></section>`);
  const tw = makeTable($("#sec-w"), [
    { id: "name", label: "Workload", sort: (r) => r.name, cell: (r) => html`<span class="name">${r.name}</span><div class="sub">${r.linked ? "" : `${r.kind} · `}${r.namespace} · ${r.cluster}</div>` },
    { id: "risk", label: "Findings", sort: (r) => r.risk, cell: (r) => sev(r.counts) },
    { id: "fixable", label: "Fixable", cls: "num", sort: (r) => r.fixable, cell: (r) => r.fixable },
    { id: "fix", label: "Biggest fix", cls: "wrap", cell: (r) => html`${r.top_fix ? r.top_fix.title : html`<span class="muted">–</span>`}
      ${canAct() && RESTARTABLE.includes(r.kind) ? html`<div>${r.argo_app ? actBtn("gitops-pr", { cluster: r.cluster, namespace: r.namespace, kind: r.kind, name: r.name, images: r.images }, "Open fix PR…") : ""}
        ${r.auto_sync ? "" : actBtn("set-image", { cluster: r.cluster, namespace: r.namespace, kind: r.kind, name: r.name, images: r.images, cves: r.counts }, "Update image…")}</div>` : ""}` },
  ], { filterKey: "sec", match: (r) => `${r.name} ${r.namespace} ${r.cluster} ${r.images.join(" ")}`, initialSort: { id: "risk", dir: "desc" } });
  const tc = makeTable($("#sec-c"), [
    { id: "id", label: "CVE", sort: (v) => v.vulnerabilityID, cell: (v) => html`<a class="mono" href="${v.primaryLink}" target="_blank" rel="noopener">${v.vulnerabilityID}</a>` },
    { id: "sev", label: "Severity", sort: (v) => v.score ?? 0, cell: (v) => html`<span class="badge ${v.severity}">${v.severity}</span>` },
    { id: "pkg", label: "Package", sort: (v) => v.resource, cell: (v) => html`<span class="mono">${v.resource}</span><div class="sub">fixed in ${v.fixedVersion || "no release yet"}</div>` },
    { id: "n", label: "Workloads", cls: "num", sort: (v) => v.workloads.length, cell: (v) => html`<span title="${v.workloads.join("\n")}">${v.workloads.length}</span>` },
    { id: "title", label: "Title", cls: "wrap", opt: true, cell: (v) => v.title },
  ], { filterKey: "sec", match: (v) => `${v.vulnerabilityID} ${v.resource} ${v.title} ${v.workloads.join(" ")}`, initialSort: { id: "n", dir: "desc" } });
  const tm = makeTable($("#sec-m"), [
    { id: "name", label: "Workload", sort: (r) => r.name, cell: (r) => html`<span class="name">${r.name}</span><div class="sub">${r.linked ? "" : `${r.kind} · `}${r.namespace} · ${r.cluster}</div>` },
    { id: "risk", label: "Failed checks", sort: (r) => r.risk, cell: (r) => sev(r.counts) },
    { id: "checks", label: "Worst", cls: "wrap", opt: true, cell: (r) => html`${r.checks.slice(0, 3).map((c) => c.title).join(" · ")}${r.checks.length > 3 ? html`<span class="muted"> +${r.checks.length - 3}</span>` : ""}` },
  ], { filterKey: "sec", match: (r) => `${r.name} ${r.namespace} ${r.cluster} ${r.checks.map((c) => `${c.id} ${c.title}`).join(" ")}`, initialSort: { id: "risk", dir: "desc" },
       empty: "No ConfigAuditReports found, or every workload passes." });
  const refilter = () => { tw.render(); tc.render(); tm.render(); };
  view.addEventListener("refilter", refilter);
  tw.set(rows.map((r) => ({ ...r, href: r.linked ? wlHref(r, "security") : null })));
  tc.set(d.cves.filter((v) => !state.ns || v.workloads.some((w) => w.split("/")[1] === state.ns)));
  tm.set(configs.map((r) => ({ ...r, href: r.linked ? wlHref(r, "security") : null })));
  return { cleanup: () => view.removeEventListener("refilter", refilter) };
};

views.pipelines = async () => {
  const d = await api(scoped("/api/pipelines"));
  const rows = d.apps.filter((a) => !state.ns || a.destination === state.ns);
  draw(view, html`<div class="head"><div><h1>Pipelines</h1><p class="muted">Argo CD applications and the GitHub Actions runs that built them.</p></div>${filterBox("pipe", "Filter apps")}</div>
    ${errBanner(d.errors)}
    ${d.github_token ? "" : html`<div class="banner">Set <code>GITHUB_TOKEN</code> to see CI runs for private repos and avoid GitHub's 60 requests/hour anonymous limit.</div>`}
    ${rows.length ? "" : html`<div class="banner">No Argo CD Applications found in ${state.cluster || "any cluster"}.</div>`}
    <div id="pipe"></div>`);
  const latest = (a) => a.runs.find((r) => r.event === "push") || a.runs[0];
  const t = makeTable($("#pipe"), [
    { id: "name", label: "Application", sort: (a) => a.name, cell: (a) => html`<span class="name">${a.name}</span><div class="sub">${a.project} · ${a.cluster}</div>` },
    { id: "sync", label: "Sync", sort: (a) => a.sync, cell: (a) => st(a.sync) },
    { id: "health", label: "Health", sort: (a) => a.health, cell: (a) => st(a.health) },
    { id: "rev", label: "Deployed", opt: true, sort: (a) => a.history[0]?.deployed || "", cell: (a) => html`<span class="mono">${short(a.revision)}</span><div class="sub">${a.history[0] ? html`${since(a.history[0].deployed)} ago` : "never synced"}</div>` },
    { id: "ci", label: "Latest CI on main", sort: (a) => latest(a)?.conclusion || "", cell: (a) => { const r = latest(a); return r ? html`${st(r.conclusion || r.status, r.conclusion || r.status.replace("_", " "))}<div class="sub">${r.workflow} · ${since(r.started)} ago</div>` : html`<span class="muted">${a.ci_error ? "unavailable" : "–"}</span>`; } },
    { id: "deploys", label: "Deploys / 7d", cls: "num", opt: true, sort: (a) => a.dora.deploys_7d, cell: (a) => a.dora.deploys_7d },
    { id: "rate", label: "CI success", cls: "num", opt: true, sort: (a) => a.dora.ci_success_rate ?? -1, cell: (a) => pct(a.dora.ci_success_rate) },
  ], { filterKey: "pipe", match: (a) => `${a.name} ${a.project} ${a.cluster} ${a.repo}`, initialSort: { id: "health", dir: "asc" } });
  view.addEventListener("refilter", t.render);
  t.set(rows.map((a) => ({ ...a, href: `#/pipelines/${enc(a.cluster)}/${enc(a.name)}` })));
  return { refresh: views.pipelines, cleanup: () => view.removeEventListener("refilter", t.render) };
};

// One Argo CD app, as Argo CD's own UI shows it: what it manages and how each object is, why it's out of sync
// (the diff, with ARGOCD_URL), how the last sync went, and its events. So people don't need Argo CD accounts.
const WORKLOAD_KINDS = ["Deployment", "StatefulSet", "DaemonSet", "CronJob", "Job"];
const badRes = (r) => (r.sync !== "Synced" ? 2 : 0) + (r.health && !["Healthy", "Suspended"].includes(r.health) ? 1 : 0);

function argoResources(p) {
  const rows = [...p.resources].sort((a, b) => badRes(b) - badRes(a) || a.kind.localeCompare(b.kind) || a.name.localeCompare(b.name));
  const counts = (k) => Object.entries(rows.reduce((m, r) => (r[k] && (m[r[k]] = (m[r[k]] || 0) + 1), m), {}));
  return html`<section><h2>Resources <span class="sub">${plural(rows.length, "object")} · ${counts("sync").map(([s, n]) => html`${st(s, `${n} ${s}`)} `)}</span></h2>
    <p class="sub">What the app manages in the cluster. Problems first.</p>
    ${rows.length ? html`<div class="table-wrap"><table><thead><tr><th>Kind</th><th>Name</th><th class="opt">Namespace</th><th>Sync</th><th>Health</th></tr></thead><tbody>
    ${rows.map((r) => html`<tr><td class="mono sub">${r.kind}</td>
      <td>${WORKLOAD_KINDS.includes(r.kind) && r.namespace ? html`<a class="name" href="${wlHref({ ...r, cluster: p.cluster })}">${r.name}</a>` : html`<span class="name">${r.name}</span>`}
        ${r.hook ? html` <span class="sub">hook</span>` : ""}</td>
      <td class="opt mono sub">${r.namespace || "(cluster)"}</td>
      <td>${st(r.sync)}${r.prune ? html`<div class="sub warn-text">not in Git: deleted by a sync with prune</div>` : ""}</td>
      <td>${r.health ? st(r.health) : html`<span class="muted">–</span>`}${r.health_message ? html`<div class="sub">${r.health_message}</div>` : ""}</td></tr>`)}</tbody></table></div>`
    : html`<p class="muted">Argo CD hasn't reported any objects yet.</p>`}</section>`;
}

function argoLastSync(p) {
  const o = p.operation;
  if (!o) return html`<section><h2>Last sync</h2><p class="muted">Never synced.</p></section>`;
  const failed = o.resources.filter((r) => !["Synced", "Pruned"].includes(r.status));
  return html`<section><h2>Last sync</h2>
    <p>${st(o.phase === "Succeeded" ? "success" : o.phase === "Running" ? "in_progress" : "failure", o.phase)}
      <span class="muted">${o.finished ? `${since(o.finished)} ago` : o.started ? `started ${since(o.started)} ago` : ""}${o.by ? ` · by ${o.by}` : ""}${o.revision ? html` · <span class="mono">${short(o.revision)}</span>` : ""}</span></p>
    <p class="sub">${o.message}</p>
    ${o.resources.length ? html`<details ${failed.length ? raw("open") : ""}><summary>${plural(o.resources.length, "object")}${failed.length ? `, ${failed.length} failed` : ""}</summary>
      <ul class="plain">${[...failed, ...o.resources.filter((r) => !failed.includes(r))].map((r) => html`<li>${st(r.status === "Synced" || r.status === "Pruned" ? "success" : "failure", r.status)}
        <span class="mono">${r.kind}/${r.name}</span>${r.hook ? html` <span class="sub">hook ${r.hook}</span>` : ""}<div class="sub">${r.message}</div></li>`)}</ul></details>` : ""}</section>`;
}

function argoDiffs(p, live) {
  const head = html`<h2>Differences from Git</h2>`;
  if (!live) return html`<section>${head}<p class="muted">Loading…</p></section>`;
  if (!live.diff_configured) return p.sync === "Synced" ? "" : html`<section>${head}<p class="muted">Argo CD says it's out of sync. To see exactly what differs here, give the dashboard a read-only Argo CD token (<code>argocd.url</code> and <code>argocd.token</code>; see the README).</p></section>`;
  if (live.diff_error) return html`<section>${head}<div class="banner err">${live.diff_error}</div></section>`;
  if (!live.diffs.length) return p.sync === "Synced" ? "" : html`<section>${head}<p class="muted">Nothing differs that you can see.</p></section>`;
  const color = (text) => text.split("\n").map((l) => html`<span class="${l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : l.startsWith("@@") ? "sub" : ""}">${l}</span>\n`);
  return html`<section>${head}<p class="sub"><span class="del">−</span> what's running · <span class="add">+</span> what Git (as Argo CD renders it) wants. A sync makes the cluster match Git.</p>
    ${live.diffs.map((x) => html`<h3 style="margin:1rem 0 .4rem"><span class="mono">${x.kind}/${x.name}</span> <span class="sub">${x.namespace} · ${{ added: "not in the cluster yet", removed: "not in Git: a sync with prune deletes it", changed: "changed" }[x.change]}</span></h3>
      <pre class="diff">${color(x.diff)}</pre>`)}</section>`;
}

function argoEvents(live) {
  if (!live) return "";
  return html`<section><h2>Events</h2>${live.events.length ? html`<ul class="plain">${live.events.map((e) => html`<li>
    ${e.type === "Warning" ? st("degraded", e.reason) : html`<strong>${e.reason}</strong>`} <span class="sub">${since(e.last)} ago${e.count > 1 ? ` · ×${e.count}` : ""}</span><div class="sub">${e.message}</div></li>`)}</ul>`
    : html`<p class="muted">No recent events (Kubernetes keeps them for about an hour).</p>`}</section>`;
}

views.pipeline = async ([cluster, name]) => {
  const d = await api(`/api/pipelines?cluster=${enc(cluster)}`);
  const p = d.apps.find((a) => a.name === name);
  if (!p) throw new Error(`No Argo CD application ${name} in ${cluster}`);
  const t = { cluster: p.cluster, namespace: p.namespace, name: p.name, kind: "Application" };
  let live = null;
  const paint = () => draw(view, html`<div class="crumbs"><a href="#/pipelines">pipelines</a> / ${cluster}</div>
    <div class="head"><div><h1 class="name">${name}</h1>
      <p>${st(p.sync)} ${st(p.health)} <span class="muted">· ${p.project} · ${p.destination || "?"}${p.refreshed ? ` · compared with Git ${since(p.refreshed)} ago` : ""}</span></p></div>
      ${canAct() ? html`<div class="filters">${actBtn("argo-refresh", t, "Refresh")} ${actBtn("argo-refresh", { ...t, hard: true }, "Hard refresh")}
        ${actBtn("argo-sync", { ...t, auto_prune: p.auto_prune, prunable: p.resources.filter((r) => r.prune).length }, "Sync…")}</div>` : ""}</div>
    ${p.conditions.map((c) => html`<div class="banner ${/Error/.test(c.type) ? "err" : ""}"><strong>${c.type}</strong> <span class="sub">${since(c.time)} ago</span><div class="mono sub">${c.message}</div></div>`)}
    ${argoResources(p)}
    ${argoDiffs(p, live)}
    <div class="cols">${argoLastSync(p)}${argoEvents(live)}</div>
    <h2 style="margin:1.5rem 0 .75rem">Delivery</h2>${pipelinePanel(p)}`);
  paint();
  api(`/api/pipelines/${enc(cluster)}/${enc(name)}/live`).then((x) => { live = x; if (location.hash.startsWith(`#/pipelines/${enc(cluster)}/`)) paint(); })
    .catch((e) => { live = { events: [], diff_configured: true, diff_error: e.message }; paint(); });
  return { refresh: () => views.pipeline([cluster, name]) };
};

views.status = async () => {
  const s = await api("/api/status").catch((e) => ({ configured: true, error: e.message }));
  if (!s.configured) {
    draw(view, html`<h1>Status</h1><div class="banner" style="margin-top:1rem">The status page reads the k8s-health agents' <code>k8s.health.up</code> metric from Splunk Observability Cloud.
      Set <code>SPLUNK_REALM</code> and <code>SPLUNK_API_TOKEN</code> (an API token with read scope) to turn it on.</div>`);
    return {};
  }
  if (s.error) throw new Error(s.error);
  const clusters = Object.entries(s.clusters).filter(([c]) => !state.cluster || c === state.cluster).sort();
  const day = (ms) => new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  const bar = (u) => u == null ? "" : u >= 0.999 ? "up" : u >= 0.99 ? "partial" : "down";
  draw(view, html`
    <div class="overall ${s.overall}"><div><h1>${s.headline}</h1><p class="muted">From k8s-health checks every ${s.interval}s · updated ${new Date(s.generated_ms).toLocaleTimeString()}</p></div></div>
    <div class="cols">${clusters.map(([cluster, services]) => html`<section><h2 class="mono">${cluster}</h2>
      ${Object.entries(services).sort().map(([name, svc]) => html`<article class="svc">
        <div class="svc-head"><h3>${st(svc.state, name)}</h3><span class="muted">${uptime(svc.uptime)} over ${svc.history.length} days
          ${(svc.runbooks || []).length ? html` · <a href="#/runbooks/${svc.runbooks[0]}">runbook</a>` : ""}</span></div>
        <div class="days" role="img" aria-label="${name} daily uptime: ${uptime(svc.uptime)}">${svc.history.map((u, i) => html`<span class="${bar(u)}" title="${day(s.days[i])}: ${uptime(u)}"></span>`)}</div>
        ${svc.state !== "up" ? html`<ul class="issues">${svc.checks.filter((c) => c.state !== "up").map((c) => html`<li><code>${c.check}</code> ${c.state} · last seen ${c.last_ms ? dur(Math.round((Date.now() - c.last_ms) / 1000)) + " ago" : "never"}</li>`)}</ul>` : ""}
      </article>`)}</section>`)}</div>
    <section><h2>Recent incidents</h2>${s.incidents.length ? html`<ol class="timeline">${s.incidents.map((i) => html`<li>
      <span class="muted">${day(i.started_ms)}</span><span>${st(i.active ? "down" : "up", "")} <a href="${i.url}" target="_blank" rel="noopener">${i.rule || i.detector}</a>
      <span class="sub"> ${i.detector} · ${i.severity} · ${i.active ? `ongoing for ${dur(Math.round((Date.now() - i.started_ms) / 1000))}` : `resolved ${dur(Math.round((Date.now() - i.updated_ms) / 1000))} ago`}</span></span></li>`)}</ol>`
      : html`<p class="muted">No incidents recently.</p>`}</section>`);
  return { refresh: views.status };
};

// ---------- SLOs (#143) ----------
const SLO_KINDS = [["availability", "Availability"], ["success-rate", "Success rate"], ["latency", "Latency"]];
const SLO_STATE = { ok: ["up", "OK"], "at-risk": ["degraded", "At risk"], breached: ["down", "Budget spent"], "no-data": ["stale", "No data"] };
const sloState = (s) => st(...SLO_STATE[s || "no-data"]);
const sli = (f) => f == null ? "–" : `${(f * 100).toFixed(f >= 0.999 ? 3 : 2)}%`;
const sloUnits = (n, unit) => unit === "minutes" ? dur(Math.round(n * 60)) : `${Math.round(n).toLocaleString()} req`;
const latencyRule = (t) => `${t.value[0]} ≤ ${t.value[1] >= 1000 ? `${t.value[1] / 1000}s` : `${t.value[1]}ms`}`;
function budgetBar(b, label) {
  if (!b || b.sli == null) return html`<span class="budget"><span class="lbl">${label}: no traffic</span></span>`;
  const left = b.budget_left, cls = left < 0 ? "spent" : left < 0.25 ? "low" : "";
  const text = left < 0 ? `${sloUnits(-b.left, b.unit)} over budget` : `${pct(left)} left · ${sloUnits(b.left, b.unit)}`;
  return html`<span class="budget ${cls}" title="${label}: ${sli(b.sli)} · ${sloUnits(b.bad, b.unit)} bad of ${sloUnits(b.allowed, b.unit)} allowed">
    <span class="bar"><i style="width:${Math.max(0, Math.min(left, 1)) * 100}%"></i></span><span class="lbl">${label}: ${text}</span></span>`;
}
const sloWorst = (r) => Math.min(...SLO_KINDS.flatMap(([k]) => ["7d", "28d"].map((w) => r.slo?.slos?.[k]?.[w]?.budget_left ?? 9)));
function sloCell(r, kind) {
  const s = r.slo, o = s?.slos?.[kind], t = s?.targets?.[kind];
  if (!o) return html`<span class="muted">–</span>`;
  return html`<div class="slo-cell"><span><strong>${sli(o["28d"].sli)}</strong> <span class="muted">/ ${t.value}%${t.default ? " default" : ""}</span></span>
    ${budgetBar(o["7d"], "7d")}${budgetBar(o["28d"], "28d")}</div>`;
}
function sloHelp(defaults, downRate) {
  return html`<details class="slo-help"><summary>How these are measured, and how to set your targets</summary>
    <p><strong>Success rate</strong>: requests without an error ÷ all requests. <strong>Availability</strong>: minutes up ÷ minutes with traffic;
    a minute is down when ${pct(downRate)} or more of its requests failed. <strong>Latency</strong>: minutes whose percentile stayed under the
    threshold ÷ minutes with traffic. Minutes without traffic don't count. From Splunk APM's service metrics; current is the last hour,
    budgets are rolling 7 and 28 days.</p>
    <p>The team that owns a workload sets its targets with annotations in its manifest (defaults otherwise):</p>
    <pre>metadata:
  annotations:
    slo.sre-dashboard/availability: "${defaults.availability}"
    slo.sre-dashboard/success-rate: "${defaults["success-rate"]}"
    slo.sre-dashboard/latency: "${defaults.latency}"
    slo.sre-dashboard/latency-threshold: "${defaults["latency-threshold"]}"</pre>
    <p>The APM service comes from <code>OTEL_SERVICE_NAME</code>, <code>service.name</code> in <code>OTEL_RESOURCE_ATTRIBUTES</code>, an OpenTelemetry
    operator <code>instrumentation.opentelemetry.io/inject-*</code> annotation, or <code>slo.sre-dashboard/service</code> (and <code>slo.sre-dashboard/environment</code>).</p>
  </details>`;
}

views.slos = async () => {
  const d = await api(scoped("/api/slos"));
  const rows = d.workloads.filter(inNs);
  const n = (s) => rows.filter((r) => r.slo.state === s).length;
  draw(view, html`<div class="head"><div><h1>SLOs</h1><p class="muted">Workloads instrumented with Splunk APM: the SLI over 28 days against its target,
      and the error budget left over rolling 7 and 28 days. Refreshed from Splunk every 5 minutes.</p></div>
      <div class="filters">${filterBox("slos", "Filter workloads")}</div></div>
    ${errBanner(d.errors)}
    ${!d.configured ? html`<div class="banner">SLOs read Splunk Observability APM. Set <code>SPLUNK_REALM</code> and <code>SPLUNK_API_TOKEN</code> (an API token with read scope) to turn them on.</div>` : ""}
    <dl class="figures">
      <div><dt>Instrumented workloads</dt><dd>${rows.length}</dd></div>
      <div><dt>Budget spent</dt><dd class="${n("breached") ? "reason-bad" : ""}">${n("breached")}</dd></div>
      <div><dt>At risk</dt><dd>${n("at-risk")}<small> under 25% left</small></dd></div>
      <div><dt>OK</dt><dd>${n("ok")}</dd></div>
      <div><dt>No data</dt><dd>${n("no-data")}</dd></div>
    </dl>
    <div id="slo-t"></div>
    ${sloHelp(d.defaults, d.down_error_rate)}`);
  const t = makeTable($("#slo-t"), [
    { id: "name", label: "Workload", sort: (r) => r.name, cell: (r) => html`<span class="name">${r.name}</span>
      <div class="sub">${r.namespace} · ${r.cluster} · APM <code>${r.slo.service.service}</code>${r.slo.service.environment ? ` (${r.slo.service.environment})` : ""}</div>
      <div class="sub">${sloState(r.slo.state)}${r.slo.error ? html` <span class="reason-warn">${r.slo.error}</span>` : ""}${r.slo.errors.length ? html` <span class="reason-warn">${plural(r.slo.errors.length, "bad annotation")}</span>` : ""}</div>` },
    ...SLO_KINDS.map(([k, label]) => ({ id: k, label, sort: (r) => Math.min(r.slo?.slos?.[k]?.["7d"]?.budget_left ?? 9, r.slo?.slos?.[k]?.["28d"]?.budget_left ?? 9), cell: (r) => sloCell(r, k) })),
    { id: "worst", label: "Worst budget", cls: "num", sort: sloWorst, cell: (r) => { const x = sloWorst(r); return x === 9 ? "–" : x < 0 ? html`<span class="reason-bad">spent</span>` : pct(x); } },
  ], { filterKey: "slos", match: (r) => `${r.name} ${r.namespace} ${r.cluster} ${r.slo.service.service}`, initialSort: { id: "worst", dir: "asc" },
    empty: d.configured ? "No workloads in this scope are instrumented with APM." : "Not configured." });
  view.addEventListener("refilter", t.render);
  t.set(rows.map((r) => ({ ...r, href: wlHref(r, "slos") })));
  return { refresh: views.slos, cleanup: () => view.removeEventListener("refilter", t.render) };
};

async function sloPanel(el, w) {
  draw(el, html`<p class="loading">Reading Splunk APM…</p>`);
  const { slo: s } = await api(`/api/slos/${enc(w.cluster)}/${enc(w.namespace)}/${w.kind}/${enc(w.name)}`);
  draw(el, html`<p class="muted">APM service <code>${s.service.service}</code>${s.service.environment ? html` in <code>${s.service.environment}</code>` : ""}, from ${s.service.source}. ${sloState(s.state)}</p>
    ${s.error ? html`<div class="banner err">${s.error}</div>` : ""}
    ${s.errors.map((e) => html`<div class="banner err">Ignored, using the default: <span class="mono">${e}</span></div>`)}
    ${s.slos ? html`<div class="slo-cards">${SLO_KINDS.map(([k, label]) => {
      const o = s.slos[k], t = s.targets[k];
      return html`<article class="slo-card"><h3>${label}</h3>
        <p class="muted">Target ${t.value}%${t.default ? " (default)" : ""}${k === "latency" ? html` of minutes with ${latencyRule(s.targets["latency-threshold"])}${s.targets["latency-threshold"].default ? " (default)" : ""}` : ""}</p>
        <dl class="figures">
          <div><dt>Now (1h)</dt><dd>${sli(o["1h"].sli)}</dd></div>
          <div><dt>7 days</dt><dd>${sli(o["7d"].sli)}</dd></div>
          <div><dt>28 days</dt><dd>${sli(o["28d"].sli)}</dd></div>
        </dl>
        <p class="muted">Error budget</p>${budgetBar(o["7d"], "7 days")}${budgetBar(o["28d"], "28 days")}</article>`;
    })}</div>` : ""}
    ${sloHelp(Object.fromEntries(Object.entries(s.targets).map(([k, t]) => [k, k === "latency-threshold" ? `${t.value[0]} ${t.value[1]}ms` : t.value])), s.down_error_rate)}`);
}

const runbookList = (rbs) => html`<ul class="rb-list">${rbs.map((r) => html`<li><a href="#/runbooks/${r.slug}"><strong>${r.title}</strong></a>
  <span class="tags">${[...r.services, ...r.tags].slice(0, 6).map((t) => html`<span class="tag">${t}</span>`)}</span>${r.snippet ? html`<p>${r.snippet}</p>` : ""}</li>`)}</ul>`;

views.runbooks = async (_, q) => {
  const query = q.get("q") || "";
  draw(view, html`<div class="head"><div><h1>Runbooks</h1><p class="muted">Search by service, symptom or error message.</p></div>
    <input class="filter" id="rb-q" type="search" placeholder="e.g. dns timeout, OOMKilled, argocd" value="${query}" aria-label="Search runbooks"></div><div id="rb"></div>`);
  const run = async (text) => draw($("#rb"), runbookList(await api(`/api/runbooks?q=${enc(text)}`)) );
  let t;
  $("#rb-q").addEventListener("input", (e) => { clearTimeout(t); t = setTimeout(() => { history.replaceState(null, "", `#/runbooks${e.target.value ? `?q=${enc(e.target.value)}` : ""}`); run(e.target.value); }, 150); });
  await run(query);
  if (query) $("#rb-q").focus();
  return {};
};

// ---------- access (admins: roles, teams, orgs and who is bound to them) ----------
const csv = (a) => (a || []).join(", ");
const uncsv = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);
const B_LISTS = ["users", "groups", "teams", "orgs", "namespaces", "clusters"];

// the draft as the API wants it: empty lists and sections left out
function cleanPolicy(d) {
  const p = {};
  const roles = Object.fromEntries(d.roles.filter((r) => r.name.trim()).map((r) => [r.name.trim(), r.perms]));
  const teams = Object.fromEntries(d.teams.filter((t) => t.name.trim()).map((t) => [t.name.trim(), uncsv(t.namespaces)]));
  const orgs = Object.fromEntries(d.orgs.filter((o) => o.name.trim()).map((o) => [o.name.trim(), uncsv(o.teams)]));
  if (Object.keys(roles).length) p.roles = roles;
  if (Object.keys(teams).length) p.teams = teams;
  if (Object.keys(orgs).length) p.orgs = orgs;
  p.bindings = d.bindings.map((b) => Object.fromEntries([["role", b.role], ...B_LISTS.map((k) => [k, uncsv(b[k])]).filter(([, v]) => v.length)]));
  return p;
}
const draftOf = (p) => ({
  roles: Object.entries(p.roles || {}).map(([name, perms]) => ({ name, perms: [...perms] })),
  teams: Object.entries(p.teams || {}).map(([name, ns]) => ({ name, namespaces: csv(ns) })),
  orgs: Object.entries(p.orgs || {}).map(([name, ts]) => ({ name, teams: csv(ts) })),
  bindings: (p.bindings || []).map((b) => ({ role: b.role, ...Object.fromEntries(B_LISTS.map((k) => [k, csv(b[k])])) })),
});
const whereText = (w) => w === null ? "everywhere" : !w?.length ? "nowhere" : w.map((s) => s.replace(/^\*\//, "").replace(/\/\*$/, " (all namespaces)")).join(", ");

views.access = async () => {
  let page = await api("/api/access"), d = draftOf(page.policy), dirty = false;
  const ro = !page.editable;
  const roleNames = () => [...Object.keys(page.builtin_roles), ...d.roles.map((r) => r.name.trim()).filter(Boolean)];
  const inp = (path, value, ph, cls = "") => html`<input class="filter ${cls}" data-path="${path}" value="${value}" placeholder="${ph}"${ro ? raw(" disabled") : ""}>`;
  const del = (path) => ro ? "" : html`<button class="btn" type="button" data-del="${path}" title="Remove" aria-label="Remove">×</button>`;
  const add = (what, label) => ro ? "" : html`<button class="btn" type="button" data-add="${what}">${label}</button>`;
  const draw_ = () => {
    draw(view, html`
    <div class="head"><div><h1>Access</h1>
      <p class="muted">Who may do what. Stored in ${page.source || "nowhere (no ACCESS_POLICY)"}${ro ? " · read-only here" : ""}.
        ${page.ldap.enabled ? html`Groups also come from LDAP (<span class="mono">${page.ldap.url}</span>).` : ""}</p></div>
      <div class="filters">${ro ? "" : html`<span class="muted" id="ac-dirty">${dirty ? "Unsaved changes" : ""}</span>
        <button class="btn" type="button" id="ac-reset"${dirty ? "" : raw(" disabled")}>Discard</button>
        <button class="btn primary" type="button" id="ac-save"${dirty ? "" : raw(" disabled")}>Save</button>`}</div></div>
    ${page.error ? html`<div class="banner err"><strong>The stored policy has a problem; the last good one is in use.</strong> <span class="mono">${page.error}</span></div>` : ""}
    ${page.ldap.error ? html`<div class="banner err"><strong>LDAP isn't answering; recent groups are reused for up to an hour.</strong> <span class="mono">${page.ldap.error}</span></div>` : ""}
    ${ro ? html`<div class="banner">This policy can't be changed from here${page.source ? html` (<span class="mono">${page.source}</span> isn't writable)` : ""}. With the Helm chart, set <span class="mono">access.editable: true</span> to keep it in a ConfigMap admins edit here.</div>` : ""}
    <div id="ac-err"></div>

    <section class="panel"><h2>Bindings</h2>
      <p class="sub">Give a role to users and groups (from sign-in${page.ldap.enabled ? " or LDAP" : ""}), optionally limited to teams, orgs, namespaces and clusters (comma-separated; patterns like <span class="mono">prod-*</span> work). No limit means everywhere.</p>
      <table class="access"><thead><tr><th>Role</th><th>Users</th><th>Groups</th><th>Teams</th><th>Orgs</th><th>Namespaces</th><th>Clusters</th><th></th></tr></thead><tbody>
      ${d.bindings.map((b, i) => html`<tr>
        <td><select class="filter" data-path="bindings.${i}.role"${ro ? raw(" disabled") : ""}>${roleNames().map((r) => html`<option${r === b.role ? raw(" selected") : ""}>${r}</option>`)}</select></td>
        ${B_LISTS.map((k) => html`<td>${inp(`bindings.${i}.${k}`, b[k], k === "clusters" ? "all" : k === "users" || k === "groups" ? "" : "–")}</td>`)}
        <td>${del(`bindings.${i}`)}</td></tr>`)}
      </tbody></table>${add("bindings", "Add binding")}</section>

    <div class="cols" style="margin-top:1.5rem">
      <section class="panel"><h2>Teams</h2><p class="sub">A team's namespaces.${page.namespaces.length ? html` Known: <span class="mono">${page.namespaces.join(", ")}</span>` : ""}</p>
        <table class="access"><tbody>${d.teams.map((t, i) => html`<tr><td>${inp(`teams.${i}.name`, t.name, "team")}</td><td>${inp(`teams.${i}.namespaces`, t.namespaces, "namespaces", "wide")}</td><td>${del(`teams.${i}`)}</td></tr>`)}</tbody></table>
        ${add("teams", "Add team")}</section>
      <section class="panel"><h2>Orgs</h2><p class="sub">An org's teams. Bind a <span class="mono">lead</span> to an org for all of them.</p>
        <table class="access"><tbody>${d.orgs.map((o, i) => html`<tr><td>${inp(`orgs.${i}.name`, o.name, "org")}</td><td>${inp(`orgs.${i}.teams`, o.teams, "teams", "wide")}</td><td>${del(`orgs.${i}`)}</td></tr>`)}</tbody></table>
        ${add("orgs", "Add org")}</section>
    </div>

    <section class="panel" style="margin-top:1.5rem"><h2>Roles</h2>
      <p class="sub">A role is a set of permissions. <span class="mono">${page.cluster_wide.join(", ")}</span> are cluster-wide: a binding's limits don't apply to them.</p>
      <table class="access"><thead><tr><th>Role</th>${page.permissions.map((p) => html`<th>${p}</th>`)}<th></th></tr></thead><tbody>
      ${Object.entries(page.builtin_roles).filter(([n]) => !d.roles.some((r) => r.name.trim() === n)).map(([n, perms]) => html`<tr><td><strong>${n}</strong> <span class="sub">built in</span></td>
        ${page.permissions.map((p) => html`<td>${perms.includes("*") || perms.includes(p) ? "✓" : ""}</td>`)}<td></td></tr>`)}
      ${d.roles.map((r, i) => html`<tr><td>${inp(`roles.${i}.name`, r.name, "role")}${page.builtin_roles[r.name.trim()] ? html`<div class="sub">replaces the built-in</div>` : ""}</td>
        ${page.permissions.map((p) => html`<td><input type="checkbox" data-perm="${i}" value="${p}"${r.perms.includes(p) ? raw(" checked") : ""}${ro ? raw(" disabled") : ""} aria-label="${r.name} ${p}"></td>`)}<td>${del(`roles.${i}`)}</td></tr>`)}
      </tbody></table>${add("roles", "Add role")}</section>

    <div class="cols" style="margin-top:1.5rem">
      <section class="panel"><h2>Check access</h2><p class="sub">What someone would get${dirty ? " with your unsaved changes" : ""}.</p>
        <form id="ac-check" class="filters"><input class="filter" name="user" placeholder="user (email or name)" required aria-label="User">
          <input class="filter" name="groups" placeholder="groups, comma-separated" aria-label="Groups"><button class="btn">Check</button></form>
        <div id="ac-result"></div></section>
      <section class="panel"><h2>People seen</h2><p class="sub">Signed in since the dashboard started, with what they get now.</p>
        ${page.users.length ? html`<table class="access"><thead><tr><th>User</th><th>Roles</th><th>Sees</th><th>Last</th><th></th></tr></thead><tbody>
          ${page.users.map((u) => html`<tr><td>${u.user}<div class="sub">${csv(u.groups) || "no groups"}</div></td>
            <td>${u.roles.length ? csv(u.roles) : html`<span class="badge HIGH">no access</span>`}</td><td class="sub">${u.permissions.length ? whereText(u.where.view) : "–"}</td>
            <td class="sub">${since(u.last)}</td><td><button class="btn" type="button" data-try="${JSON.stringify({ user: u.user, groups: csv(u.groups) })}">Check</button></td></tr>`)}
          </tbody></table>` : html`<p class="muted">Nobody yet.</p>`}</section>
      <section class="panel"><h2>Recent changes</h2><p class="sub">Every change tried here, allowed or not, newest first (the last ${page.changes.length}). Your log pipeline keeps the full record.</p>
        ${page.changes.length ? html`<table class="access"><thead><tr><th>When</th><th>Who</th><th>What</th><th>On</th><th>Result</th></tr></thead><tbody>
          ${page.changes.map((c) => html`<tr><td class="sub" title="${c.ts}">${since(c.ts)} ago</td><td>${c.user || "–"}</td>
            <td>${c.action}${c.via ? html`<div class="sub">via ${c.via}</div>` : ""}</td>
            <td class="mono">${c.cluster ? [c.cluster, c.namespace, c.kind, c.name].filter(Boolean).join("/") : (c.name || "–")}</td>
            <td><span class="badge ${c.result === "ok" ? "LOW" : c.result === "denied" || c.result === "refused" ? "HIGH" : "MEDIUM"}">${c.result}</span>${c.message ? html`<div class="sub">${String(c.message).slice(0, 200)}</div>` : ""}</td></tr>`)}
          </tbody></table>` : html`<p class="muted">No changes yet.</p>`}</section>
    </div>`);
  };
  const touch = () => { if (!dirty) { dirty = true; for (const id of ["ac-save", "ac-reset"]) $(`#${id}`)?.removeAttribute("disabled"); const t = $("#ac-dirty"); if (t) t.textContent = "Unsaved changes"; } };
  const at = (path) => path.split(".").reduce((o, k) => o[k], d);
  const set = (path, v) => { const ks = path.split("."), last = ks.pop(); ks.reduce((o, k) => o[k], d)[last] = v; };
  const check = async (user, groups) => {
    const r = await fetch("/api/access/check", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user, groups: uncsv(groups), ...(dirty ? { policy: cleanPolicy(d) } : {}) }) });
    const x = await r.json();
    draw($("#ac-result"), r.ok ? html`<dl class="kv">
      <dt>Roles</dt><dd>${x.roles.length ? csv(x.roles) : html`<span class="badge HIGH">none: sees "No access"</span>`}</dd>
      ${x.ldap_groups?.length ? html`<dt>LDAP groups</dt><dd>${csv(x.ldap_groups)}</dd>` : ""}
      ${x.orgs.length ? html`<dt>Orgs</dt><dd>${csv(x.orgs)}</dd>` : ""}${x.teams.length ? html`<dt>Teams</dt><dd>${csv(x.teams)}</dd>` : ""}
      ${Object.entries(x.where).map(([p, w]) => html`<dt>${p}</dt><dd>${whereText(w)}</dd>`)}</dl>` : html`<div class="banner err">${x.error}</div>`);
  };
  draw_();
  const on = new AbortController(), opt = { signal: on.signal };  // #view outlives this page: drop these on the way out
  view.addEventListener("input", (e) => {
    const path = e.target.dataset.path;
    if (path) { set(path, e.target.value); touch(); }
    if (e.target.dataset.perm !== undefined) {
      const r = d.roles[+e.target.dataset.perm];
      r.perms = e.target.checked ? [...new Set([...r.perms, e.target.value])] : r.perms.filter((p) => p !== e.target.value);
      touch();
    }
  }, opt);
  view.addEventListener("change", (e) => { if (e.target.dataset.path?.endsWith(".name")) draw_(); }, opt);  // role names feed the role pickers
  view.addEventListener("click", async (e) => {
    const t = e.target.closest("button");
    if (!t) return;
    if (t.dataset.del) { const ks = t.dataset.del.split("."); at(ks[0]).splice(+ks[1], 1); dirty = true; draw_(); }
    else if (t.dataset.add) {
      d[t.dataset.add].push({ bindings: { role: "viewer", ...Object.fromEntries(B_LISTS.map((k) => [k, ""])) }, teams: { name: "", namespaces: "" },
        orgs: { name: "", teams: "" }, roles: { name: "", perms: ["view"] } }[t.dataset.add]);
      dirty = true; draw_();
      $$(`[data-path^="${t.dataset.add}.${d[t.dataset.add].length - 1}."]`)[t.dataset.add === "bindings" ? 1 : 0]?.focus();
    } else if (t.id === "ac-reset") { d = draftOf(page.policy); dirty = false; draw_(); }
    else if (t.id === "ac-save") {
      t.disabled = true;
      const r = await fetch("/api/access", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ policy: cleanPolicy(d), version: page.version }) });
      const x = await r.json().catch(() => ({ error: `${r.status}` }));
      if (!r.ok) { t.disabled = false; draw($("#ac-err"), html`<div class="banner err"><strong>Not saved.</strong> ${x.error}</div>`); $("#ac-err").scrollIntoView({ block: "nearest" }); return; }
      page = x; d = draftOf(page.policy); dirty = false; draw_(); toast("Access saved: it applies now.");
    } else if (t.dataset.try) { const v = JSON.parse(t.dataset.try); const f = $("#ac-check"); f.user.value = v.user; f.groups.value = v.groups; check(v.user, v.groups); }
  }, opt);
  view.addEventListener("submit", (e) => { if (e.target.id === "ac-check") { e.preventDefault(); check(e.target.user.value, e.target.groups.value); } }, opt);
  return { cleanup: () => on.abort() };
};

views.runbook = async ([slug]) => {
  const rb = await api(`/api/runbooks/${enc(slug)}`);
  draw(view, html`<div class="crumbs"><a href="#/runbooks">runbooks</a> / ${slug}</div><article class="doc">${raw(rb.html)}</article>`);
  return {};
};

views.logs = async ([cluster, ns, a, b], q) => {
  if (!cache.workloads) await loadWorkloads().catch(() => {});
  const merged = b !== undefined;  // #/logs/<cluster>/<ns>/<kind>/<name>: every pod of the workload
  const pod = merged ? b : a;
  const wl = (cache.workloads || []).find((w) => w.cluster === cluster && w.namespace === ns
    && (merged ? w.kind === a && w.name === b : w.pods_brief.some((p) => p.name === pod)));
  const containers = merged ? [] : wl?.pods_brief.find((p) => p.name === pod)?.containers || [];
  const multi = merged && (wl?.pods_brief || []).some((p) => p.containers.length > 1);
  const opts = { container: q.get("container") || containers[0] || "", tail: q.get("tail") || "500", previous: q.get("previous") === "1",
    follow: q.get("follow") !== "0", wrap: store.get("logwrap", innerWidth < 760 ? "1" : "0") === "1" };
  draw(view, html`<div class="crumbs"><a href="#/workloads?ctx=${enc(cluster)}">${cluster}</a> / ${ns}${wl ? html` / <a href="${wlHref(wl)}">${wl.name}</a>` : ""}</div>
    <div class="head"><div><h1 class="name">${pod}</h1>${merged ? html`<div class="sub">all pods${wl ? html` · ${wl.pods_brief.length} now` : ""}</div>` : ""}</div>
      <span class="logstat" id="logstat" aria-live="polite">Connecting…</span></div>
    <div class="logbar">
      ${containers.length > 1 ? html`<select class="filter" id="lg-c" aria-label="Container">${containers.map((c) => html`<option ${c === opts.container ? "selected" : ""}>${c}</option>`)}</select>` : ""}
      <input class="filter" id="lg-f" type="search" placeholder="Filter (regex)" aria-label="Filter log lines">
      <select class="filter" id="lg-t" aria-label="Lines of history">${["100", "500", "2000"].map((n) => html`<option value="${n}" ${n === opts.tail ? "selected" : ""}>last ${n}</option>`)}</select>
      <label><input type="checkbox" id="lg-follow" ${opts.follow ? "checked" : ""}> Follow</label>
      ${merged ? (wl ? html`<a class="btn" href="${logHref(cluster, ns, firstBadPod(wl.pods_brief)?.name || "")}">One pod</a>` : "")
        : html`<label><input type="checkbox" id="lg-prev" ${opts.previous ? "checked" : ""}> Previous container</label>
      ${wl && wl.pods_brief.length > 1 ? html`<a class="btn" href="${wlLogHref(wl)}">All pods</a>` : ""}`}
      <label><input type="checkbox" id="lg-wrap" ${opts.wrap ? "checked" : ""}> Wrap</label>
      <label><input type="checkbox" id="lg-err"> Errors only</label>
      <button class="btn" id="lg-dl" type="button">Download</button>
    </div>
    <div class="logs ${opts.wrap ? "wrap" : ""}" id="logs" tabindex="0" aria-label="Log output"></div>`);
  const box = $("#logs"), lines = [], MAX = 20000;
  let filter = null, errorsOnly = false, pending = [], frame = null;
  const isErr = /\b(ERROR|FATAL|CRITICAL|PANIC|Exception|Error:|panic:|level=error|"level":"error")|^\s+at /;
  const isWarn = /\b(WARN|WARNING|level=warn|"level":"warn")/;
  const hues = new Map(), PALETTE = [174, 38, 270, 120, 330, 205, 60, 15];  // distinct hues, in order of appearance
  const podHue = (pod) => { if (!hues.has(pod)) hues.set(pod, PALETTE[hues.size % PALETTE.length]); return hues.get(pod); };
  const tagOf = (o) => o.p ? (multi ? `${podTag(o.p)}/${o.c}` : podTag(o.p)) : "";
  const textOf = (o) => (o.p ? `[${tagOf(o)}] ` : "") + o.t;
  const shown = (o) => (!filter || filter.test(o.t) || (o.p && filter.test(o.p))) && (!errorsOnly || isErr.test(o.t));
  const lineEl = (o) => {
    const l = o.t;
    const d = document.createElement("div");
    const m = l.match(/^(\d{4}-\d\d-\d\dT[\d:.]+Z?)\s(.*)$/);
    const body = m ? m[2] : l;
    if (isErr.test(l)) d.className = "e"; else if (isWarn.test(l)) d.className = "w";
    let inner = esc(body);
    if (filter) inner = inner.replace(new RegExp(filter.source, filter.flags.includes("g") ? filter.flags : filter.flags + "g"), (x) => `<mark>${x}</mark>`);
    d.innerHTML = (m ? `<span class="ts">${esc(m[1].replace("T", " ").replace(/\.\d+Z?$/, ""))}</span>` : "")
      + (o.p ? `<span class="pt" style="--h:${podHue(o.p)}" title="${esc(o.p)}${o.c ? ` / ${esc(o.c)}` : ""}">${esc(tagOf(o))}</span>` : "") + inner;
    return d;
  };
  const atBottom = () => box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const flush = () => {
    frame = null;
    const stick = atBottom();
    const frag = document.createDocumentFragment();
    pending.filter(shown).forEach((l) => frag.appendChild(lineEl(l)));
    pending = [];
    box.appendChild(frag);
    while (box.childElementCount > MAX) box.firstChild.remove();
    if (stick) box.scrollTop = box.scrollHeight;
    $("#logstat").textContent = `${es ? "Streaming" : "Ended"} · ${lines.length.toLocaleString()} lines${filter || errorsOnly ? ` · ${box.childElementCount.toLocaleString()} shown` : ""}`;
  };
  const rerender = () => { box.textContent = ""; pending = [...lines]; flush(); box.scrollTop = box.scrollHeight; };
  const sys = (text) => { const d = document.createElement("div"); d.className = "sys"; d.textContent = text; box.appendChild(d); };
  let es = new EventSource(merged
    ? `/api/logs/${enc(cluster)}/${enc(ns)}/${enc(a)}/${enc(b)}?tail=${opts.tail}&follow=${opts.follow ? 1 : 0}`
    : `/api/logs/${enc(cluster)}/${enc(ns)}/${enc(pod)}?container=${enc(opts.container)}&tail=${opts.tail}&follow=${opts.follow && !opts.previous ? 1 : 0}&previous=${opts.previous ? 1 : 0}`);
  es.onmessage = (e) => {
    const d = JSON.parse(e.data);
    const l = merged ? { t: d.line, p: d.pod, c: d.container } : { t: d };
    lines.push(l);
    if (lines.length > MAX) lines.shift();
    pending.push(l);
    frame ??= requestAnimationFrame(flush);
  };
  const stop = () => { es?.close(); es = null; };
  es.addEventListener("sys", (e) => { flush(); sys(JSON.parse(e.data)); });
  es.addEventListener("end", () => { stop(); flush(); sys(lines.length ? "— end of log —" : "No log output."); });
  es.addEventListener("error", (e) => {
    if (e.data) sys(`Error: ${JSON.parse(e.data)}`);
    else if (es && es.readyState === EventSource.CLOSED) sys("Disconnected.");
    stop(); flush();
  });
  const reopen = (patch) => {
    const p = { container: opts.container, tail: opts.tail, previous: opts.previous ? "1" : "", follow: opts.follow ? "" : "0", ...patch };
    const qs = Object.entries(p).filter(([, v]) => v).map(([k, v]) => `${k}=${enc(v)}`).join("&");
    location.hash = `#/logs/${enc(cluster)}/${enc(ns)}/${merged ? `${enc(a)}/${enc(b)}` : enc(pod)}${qs ? `?${qs}` : ""}`;
  };
  $("#lg-c")?.addEventListener("change", (e) => reopen({ container: e.target.value }));
  $("#lg-t").addEventListener("change", (e) => reopen({ tail: e.target.value }));
  $("#lg-follow").addEventListener("change", (e) => reopen({ follow: e.target.checked ? "" : "0" }));
  $("#lg-prev")?.addEventListener("change", (e) => reopen({ previous: e.target.checked ? "1" : "" }));
  $("#lg-wrap").addEventListener("change", (e) => { box.classList.toggle("wrap", e.target.checked); store.set("logwrap", e.target.checked ? "1" : "0"); });
  $("#lg-err").addEventListener("change", (e) => { errorsOnly = e.target.checked; rerender(); });
  let ft;
  $("#lg-f").addEventListener("input", (e) => {
    clearTimeout(ft);
    ft = setTimeout(() => {
      try { filter = e.target.value ? new RegExp(e.target.value, "i") : null; e.target.setCustomValidity(""); }
      catch { filter = new RegExp(e.target.value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i"); }
      rerender();
    }, 120);
  });
  $("#lg-dl").addEventListener("click", () => {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([lines.map(textOf).join("\n") + "\n"], { type: "text/plain" }));
    link.download = `${pod}${merged ? "-all-pods" : opts.container ? `-${opts.container}` : ""}.log`;
    link.click();
    URL.revokeObjectURL(link.href);
  });
  return { cleanup: stop, filterEl: "#lg-f" };
};

// ---------- router ----------
// ---------- traffic: live Hubble flows (#35) ----------
const TWINDOW = 60, TMAX = 6000, COLW = 230, ROWH = 64, NODEW = 168, NODEH = 40;
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const rate = (n, secs) => n / Math.max(1, secs);
const fmtRate = (r) => r == null ? "–" : r >= 100 ? Math.round(r).toString() : r >= 10 ? r.toFixed(1) : r.toFixed(2);
const errPct = (x) => x == null ? "–" : `${(x * 100).toFixed(x < 0.1 ? 1 : 0)}%`;
const p95 = (xs) => { if (!xs.length) return null; const s = [...xs].sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.floor(s.length * 0.95))]; };

function trafficPanel(el, { cluster, namespace, workload }) {
  const nodeId = (e) => e.ns ? (e.ns === namespace ? e.name : `${e.ns}/${e.name}`) : e.name;
  const fullId = (e) => e.ns ? `${e.ns}/${e.name}` : e.name;  // matches the server's metric keys
  let flows = [], metrics = new Map(), paused = false, started = Date.now() / 1000, sig = "", es, ended = false;
  const ui = { verdict: "all", q: "", tab: "flows" };
  draw(el, html`
    <div class="traffic">
      <dl class="figures" id="t-figs"></dl>
      <div class="t-bar"><span id="t-live" class="t-live">Connecting to Hubble…</span>
        <span class="t-legend" aria-label="Legend"><span><svg width="26" height="8"><line x1="0" y1="4" x2="26" y2="4" class="t-ok"/></svg>Forwarded</span>
          <span><svg width="26" height="8"><line x1="0" y1="4" x2="26" y2="4" class="t-err"/></svg>HTTP 5xx ≥ 1%</span>
          <span><svg width="26" height="8"><line x1="0" y1="4" x2="26" y2="4" class="t-drop"/></svg>Dropped</span></span>
        <button type="button" class="btn" id="t-pause" aria-pressed="false">Pause</button></div>
      <div class="t-map" id="t-map"><p class="muted">Waiting for flows in the last ${TWINDOW}s…</p></div>
      <div class="tabs" role="tablist"><button role="tab" data-ttab="flows" aria-selected="true">Flows</button><button role="tab" data-ttab="conns" aria-selected="false">Connections</button></div>
      <div class="filters" id="t-filters">${html`<select id="t-verdict" aria-label="Show"><option value="all">All flows</option><option value="dropped">Dropped</option><option value="http-err">HTTP errors</option><option value="dns-err">DNS failures</option></select>`}
        <input class="filter" id="t-q" type="search" placeholder="Filter by workload, pod, IP, path" aria-label="Filter flows"></div>
      <div id="t-list"></div>
    </div>`);
  const map = $("#t-map", el), list = $("#t-list", el), live = $("#t-live", el);
  const tip = document.createElement("div"); tip.className = "t-tip"; tip.hidden = true;
  const conns = makeTable(list, [
    { id: "from", label: "From", sort: (r) => r.from, cell: (r) => html`<span class="name">${r.from}</span>` },
    { id: "to", label: "To", sort: (r) => r.to, cell: (r) => html`<span class="name">${r.to}</span><div class="sub">${r.ports.join(", ")}</div>` },
    { id: "rate", label: "Flows/s", cls: "num", sort: (r) => r.rate, cell: (r) => fmtRate(r.rate) },
    { id: "dropped", label: "Dropped", cls: "num", sort: (r) => r.dropped, cell: (r) => r.dropped ? html`<span class="badge CRITICAL">${r.dropped}</span> <span class="sub">${Object.keys(r.drops).join(", ")}</span>` : "0" },
    { id: "http", label: "HTTP 2xx / 4xx / 5xx", cls: "num", sort: (r) => r.http["5xx"] || 0, cell: (r) => `${r.http["2xx"] || 0} / ${r.http["4xx"] || 0} / ${r.http["5xx"] || 0}` },
    { id: "p95", label: "p95", cls: "num", sort: (r) => r.p95 ?? -1, cell: (r) => r.p95 == null ? "–" : `${Math.round(r.p95)} ms` },
    { id: "m", label: "5 min (Prometheus)", opt: true, sort: (r) => r.m?.rps ?? -1, cell: (r) => r.m && (r.m.rps || r.m.drops_ps) ? html`${fmtRate(r.m.rps)} req/s · ${errPct(r.m.rps ? r.m.errors_rps / r.m.rps : null)} 5xx${r.m.p95_ms != null ? ` · p95 ${Math.round(r.m.p95_ms)} ms` : ""}${r.m.drops_ps ? ` · ${fmtRate(r.m.drops_ps)} drops/s` : ""}` : html`<span class="muted">–</span>` },
  ], { initialSort: { id: "rate", dir: "desc" }, empty: "No connections in the last minute." });

  const edgesOf = (fs) => {
    const E = new Map(), N = new Map();
    for (const f of fs) {
      const [s, d] = f.reply ? [f.dst, f.src] : [f.src, f.dst];
      const a = nodeId(s), b = nodeId(d);
      if (a === b) continue;
      for (const [id, ep] of [[a, s], [b, d]]) {
        if (!N.has(id)) N.set(id, { id, ep, other: !!ep.ns && ep.ns !== namespace });
        else if (!N.get(id).ep.kind && ep.kind) N.get(id).ep = ep;  // proxied flows lack the workload kind
      }
      const k = `${a}→${b}`;
      const e = E.get(k) || E.set(k, { key: k, from: a, to: b, fromFull: fullId(s), toFull: fullId(d), n: 0, dropped: 0, drops: {}, http: {}, ms: [], ports: new Set(), replyPorts: new Set() }).get(k);
      e.n++;
      if (f.port) (f.reply ? e.replyPorts : e.ports).add(`${f.port}/${f.proto}`);  // replies after Service NAT carry the Service port
      if (f.verdict === "DROPPED") { e.dropped++; e.drops[f.drop] = (e.drops[f.drop] || 0) + 1; }
      if (f.http?.code) { const c = `${Math.floor(f.http.code / 100)}xx`; e.http[c] = (e.http[c] || 0) + 1; if (f.http.ms != null) e.ms.push(f.http.ms); }
    }
    const secs = Math.min(TWINDOW, Date.now() / 1000 - started);
    for (const e of E.values()) {
      const total = Object.values(e.http).reduce((a, b) => a + b, 0);
      e.rate = rate(e.n, secs); e.errRatio = total ? (e.http["5xx"] || 0) / total : 0; e.p95 = p95(e.ms); e.ports = [...(e.ports.size ? e.ports : e.replyPorts)].slice(0, 3);
      e.m = metrics.get(`${e.fromFull}→${e.toFull}`);
      if (e.m?.rps && e.m.errors_rps / e.m.rps > e.errRatio) e.errRatio = e.m.errors_rps / e.m.rps;
      e.cls = e.dropped ? "t-drop" : e.errRatio >= 0.01 ? "t-err" : "t-ok";
    }
    return { E: [...E.values()], N };
  };

  const layout = (N, E) => {
    const ids = [...N.keys()].sort(), inn = new Map(ids.map((i) => [i, []])), rank = new Map();
    E.forEach((e) => inn.get(e.to).push(e.from));
    const r = (id, path) => {  // longest path from a source; a cycle stops where it closes
      if (rank.has(id)) return rank.get(id);
      if (path.has(id)) return 0;
      path.add(id);
      const v = Math.max(-1, ...inn.get(id).map((p) => r(p, path))) + 1;
      path.delete(id); rank.set(id, v); return v;
    };
    ids.forEach((id) => r(id, new Set()));
    const cols = [];
    ids.forEach((id) => (cols[rank.get(id)] ||= []).push(id));
    const pos = new Map(), row = new Map();
    cols.forEach((c, x) => {  // order each column by where its callers sit (fewer crossings), then by name
      const bary = (id) => { const ys = inn.get(id).filter((p) => row.has(p)).map((p) => row.get(p)); return ys.length ? ys.reduce((a, b) => a + b, 0) / ys.length : Infinity; };
      c.sort((a, b) => bary(a) - bary(b) || (a < b ? -1 : 1)).forEach((id, y) => { row.set(id, y); pos.set(id, { x: 16 + x * COLW, y: 16 + y * ROWH }); });
    });
    return { pos, w: 16 + cols.length * COLW - (COLW - NODEW) + 16, h: 16 + Math.max(...cols.map((c) => c.length)) * ROWH };
  };
  const pathOf = (a, b) => {
    const x1 = a.x + NODEW, y1 = a.y + NODEH / 2, x2 = b.x, y2 = b.y + NODEH / 2;
    if (x2 > x1) { const dx = (x2 - x1) / 2; return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`; }
    const ax = a.x + NODEW / 2, bx = b.x + NODEW / 2, low = Math.max(a.y, b.y) + NODEH + 28;  // backwards: loop underneath
    return `M${ax},${a.y + NODEH} C${ax},${low} ${bx},${low} ${bx},${b.y + NODEH}`;
  };
  const width = (r) => 1.5 + Math.min(6, Math.log2(1 + r) * 1.5);
  const label = (e) => `${e.from} to ${e.to}: ${fmtRate(e.rate)} flows/s${e.dropped ? `, ${e.dropped} dropped (${Object.keys(e.drops).join(", ")})` : ""}${e.errRatio ? `, ${errPct(e.errRatio)} HTTP 5xx` : ""}`;
  let layoutState = null, edgeIdx = new Map();

  const tipFor = (e) => html`<div class="t-tip-v">${fmtRate(e.rate)} <small>flows/s</small></div>
    <div class="t-tip-h">${e.from} → ${e.to}${e.ports.length ? ` · ${e.ports.join(", ")}` : ""}</div>
    ${e.dropped ? html`<div><strong>${e.dropped}</strong> dropped: ${Object.entries(e.drops).map(([k, v]) => `${k} ×${v}`).join(", ")}</div>` : ""}
    ${Object.keys(e.http).length ? html`<div>HTTP ${["2xx", "3xx", "4xx", "5xx"].filter((c) => e.http[c]).map((c) => `${c} ${e.http[c]}`).join(" · ")}${e.p95 != null ? ` · p95 ${Math.round(e.p95)} ms` : ""}</div>` : ""}
    ${e.m && (e.m.rps || e.m.drops_ps) ? html`<div class="sub">Last 5 min: ${fmtRate(e.m.rps)} req/s, ${errPct(e.m.rps ? e.m.errors_rps / e.m.rps : 0)} 5xx${e.m.p95_ms != null ? `, p95 ${Math.round(e.m.p95_ms)} ms` : ""}${e.m.drops_ps ? `, ${fmtRate(e.m.drops_ps)} drops/s` : ""}</div>` : ""}`;
  const showTip = (target, content) => {
    draw(tip, content); tip.hidden = false;
    const m = map.getBoundingClientRect(), t = target.getBoundingClientRect();
    tip.style.left = `${Math.min(m.width - 280, Math.max(0, t.left - m.left + t.width / 2 - 140 + map.scrollLeft))}px`;
    tip.style.top = `${t.bottom - m.top + 6 + map.scrollTop}px`;
  };

  const drawMap = ({ E, N }) => {
    if (!E.length) { sig = ""; draw(map, html`<p class="muted">No flows in the last ${TWINDOW}s${workload ? ` to or from ${workload}` : ""}.</p>`); return; }
    const s = [...N.keys()].sort().join("|") + "#" + E.map((e) => e.key).sort().join("|");
    if (s !== sig) {
      sig = s; layoutState = layout(N, E);
      const { pos, w, h } = layoutState;
      draw(map, html`<svg class="t-svg" width="100%" style="max-width:${w}px" viewBox="0 0 ${w} ${h + 40}" role="group" aria-label="Service map: ${N.size} endpoints, ${E.length} connections">
        <defs>${["t-ok", "t-err", "t-drop"].map((c) => raw(`<marker id="m-${c}" viewBox="0 0 8 8" refX="7" refY="4" markerUnits="userSpaceOnUse" markerWidth="9" markerHeight="9" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" class="${c}-head"/></marker>`))}</defs>
        <g class="t-edges">${E.map((e) => { const d = pathOf(pos.get(e.from), pos.get(e.to)); return html`<g data-edge="${e.key}">
          <path class="t-line ${e.cls}" d="${d}" stroke-width="${width(e.rate)}" marker-end="url(#m-${e.cls})"/>
          <path class="t-hit" d="${d}" tabindex="0" role="img" aria-label="${label(e)}"/></g>`; })}</g>
        <g class="t-pulses"></g>
        <g class="t-nodes">${[...N.values()].map((n) => { const p = pos.get(n.id), ext = !n.ep.ns, focus = n.ep.ns === namespace && n.ep.name === workload;
          const sub = ext ? (n.ep.ext === "world" ? "outside the cluster" : "cluster") : n.other ? n.ep.ns : n.ep.kind || "";
          return html`<g class="t-node ${ext ? "ext" : ""} ${n.other ? "other" : ""} ${focus ? "focus" : ""}" data-node="${n.id}" transform="translate(${p.x},${p.y})" tabindex="0"
            role="${n.ep.ns ? "link" : "img"}" aria-label="${n.id}${sub ? `, ${sub}` : ""}">
            <rect width="${NODEW}" height="${NODEH}" rx="6"/><text x="10" y="17" class="t-name">${n.ep.name.length > 22 ? `${n.ep.name.slice(0, 21)}…` : n.ep.name}</text>
            <text x="10" y="31" class="t-sub">${sub}</text></g>`; })}</g></svg>`);
      map.appendChild(tip);
      edgeIdx = new Map(E.map((e) => [e.key, e]));
    } else {
      edgeIdx = new Map(E.map((e) => [e.key, e]));
      for (const e of E) {
        const g = map.querySelector(`[data-edge="${CSS.escape(e.key)}"]`), line = g.firstElementChild;
        line.setAttribute("class", `t-line ${e.cls}`); line.setAttribute("stroke-width", width(e.rate)); line.setAttribute("marker-end", `url(#m-${e.cls})`);
        g.lastElementChild.setAttribute("aria-label", label(e));
      }
    }
  };
  const pulse = (batch) => {
    if (reduceMotion.matches || !layoutState || paused) return;
    const g = map.querySelector(".t-pulses"); if (!g) return;
    for (const f of batch.filter((f) => !f.reply).slice(-40)) {
      const a = nodeId(f.src), b = nodeId(f.dst), e = edgeIdx.get(`${a}→${b}`);
      if (!e) continue;
      const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      c.setAttribute("r", "3"); c.setAttribute("class", `t-pulse ${f.verdict === "DROPPED" ? "t-drop" : f.http?.code >= 500 ? "t-err" : "t-ok"}`);
      c.style.offsetPath = `path("${map.querySelector(`[data-edge="${CSS.escape(e.key)}"] .t-line`).getAttribute("d")}")`;
      c.style.animationDelay = `${Math.random() * 0.8}s`;
      c.addEventListener("animationend", () => c.remove());
      g.appendChild(c);
    }
  };

  const shown = (f) => (ui.verdict === "all" || (ui.verdict === "dropped" && f.verdict === "DROPPED") || (ui.verdict === "http-err" && f.http?.code >= 400)
    || (ui.verdict === "dns-err" && f.dns?.rcode)) && (!ui.q || JSON.stringify([f.src, f.dst, f.summary]).toLowerCase().includes(ui.q));
  const who = (e) => e.ns ? html`<span class="name">${e.name}</span><div class="sub">${e.pod || ""}${e.ns !== namespace ? ` · ${e.ns}` : ""}</div>` : html`<span class="muted">${e.name}</span>${e.ip && e.ip !== e.name ? html`<div class="sub">${e.ip}</div>` : ""}`;
  const drawFlows = () => {
    const rows = flows.filter(shown).slice(-200).reverse();
    draw(list, html`<div class="table-wrap"><table class="t-flows"><thead><tr><th>Time</th><th>Source</th><th>Destination</th><th>Port</th><th>What</th><th>Verdict</th></tr></thead><tbody>
      ${rows.length ? rows.map((f) => html`<tr class="${f.verdict === "DROPPED" ? "t-row-drop" : f.http?.code >= 500 ? "t-row-err" : ""}">
        <td class="mono">${new Date(f.t * 1000).toLocaleTimeString([], { hour12: false })}</td><td>${who(f.src)}</td><td>${who(f.dst)}</td>
        <td class="mono">${f.port ? `${f.port}/${f.proto}` : f.proto}${f.reply ? html`<div class="sub">reply</div>` : ""}</td><td class="wrap mono">${f.summary}</td>
        <td>${f.verdict === "DROPPED" ? html`<span class="badge CRITICAL">dropped</span> <span class="sub">${f.drop}</span>` : f.http?.code >= 500 ? html`<span class="badge HIGH">${f.http.code}</span>` : html`<span class="muted">${f.verdict.toLowerCase()}</span>`}</td></tr>`)
        : html`<tr><td colspan="6" class="empty">${flows.length ? "No flows match." : "No flows yet."}</td></tr>`}</tbody></table></div>`);
  };
  const drawFigs = (fs) => {
    const secs = Math.min(TWINDOW, Date.now() / 1000 - started), resp = fs.filter((f) => f.http?.code), ms = resp.map((f) => f.http.ms).filter((x) => x != null);
    const drops = fs.filter((f) => f.verdict === "DROPPED").length, errs = resp.filter((f) => f.http.code >= 500).length;
    draw($("#t-figs", el), html`<div><dt>Flows/s</dt><dd>${fmtRate(rate(fs.length, secs))}</dd></div>
      <div><dt>Dropped/s</dt><dd>${drops ? html`<span class="down-text">${fmtRate(rate(drops, secs))}</span>` : "0"}</dd></div>
      <div><dt>HTTP 5xx</dt><dd>${resp.length ? errPct(errs / resp.length) : "–"}<small> of ${resp.length.toLocaleString()} responses</small></dd></div>
      <div><dt>HTTP p95 latency</dt><dd>${ms.length ? `${Math.round(p95(ms))}` : "–"}<small>${ms.length ? " ms" : ""}</small></dd></div>`);
  };
  const refresh = () => {
    const now = Date.now() / 1000;
    flows = flows.filter((f) => f.t > now - TWINDOW).slice(-TMAX);
    const g = edgesOf(flows);
    drawFigs(flows); drawMap(g);
    if (ui.tab === "flows") drawFlows();
    else conns.set(g.E.map((e) => ({ ...e })));
  };

  es = new EventSource(`/api/traffic/${enc(cluster)}/${enc(namespace)}${workload ? `?workload=${enc(workload)}` : ""}`);
  es.addEventListener("hello", (e) => { const d = JSON.parse(e.data); live.textContent = `Live · ${d.demo ? "demo flows" : "Hubble"} · ${namespace}${workload ? ` / ${workload}` : ""} · last ${TWINDOW}s`; live.classList.add("on"); });
  es.addEventListener("flows", (e) => {
    const batch = JSON.parse(e.data);
    flows.push(...batch);
    if (flows.length > TMAX * 1.5) flows = flows.slice(-TMAX);
    if (!paused) { refresh(); pulse(batch); }
    else $("#t-pause", el).textContent = `Resume (${flows.length.toLocaleString()} buffered)`;
  });
  es.addEventListener("metrics", (e) => { metrics = new Map((JSON.parse(e.data) || []).map((m) => [`${m.from}→${m.to}`, m])); });
  es.addEventListener("error", (e) => {
    if (ended) return;
    if (e.data) { ended = true; es.close(); live.classList.remove("on"); draw(live, html`<span class="err-text">Hubble: ${JSON.parse(e.data)}</span>`); }
    else if (es.readyState === EventSource.CONNECTING) { live.classList.remove("on"); live.textContent = "Reconnecting to Hubble…"; }
  });

  $("#t-pause", el).addEventListener("click", (e) => {
    paused = !paused; e.currentTarget.setAttribute("aria-pressed", String(paused)); e.currentTarget.textContent = paused ? "Resume" : "Pause";
    live.classList.toggle("on", !paused); if (!paused) refresh();
  });
  $("#t-verdict", el).addEventListener("change", (e) => { ui.verdict = e.target.value; refresh(); });
  $("#t-q", el).addEventListener("input", (e) => { ui.q = e.target.value.trim().toLowerCase(); if (ui.tab === "flows") drawFlows(); });
  $$("[data-ttab]", el).forEach((b) => b.addEventListener("click", () => {
    ui.tab = b.dataset.ttab; $$("[data-ttab]", el).forEach((x) => x.setAttribute("aria-selected", String(x === b)));
    $("#t-filters", el).hidden = ui.tab !== "flows"; refresh();
  }));
  const edgeOf = (t) => edgeIdx.get(t.closest("[data-edge]")?.dataset.edge);
  const onEnter = (ev) => {
    const hit = ev.target.closest?.(".t-hit"), nodeEl = ev.target.closest?.(".t-node");
    if (hit && edgeOf(hit)) { hit.previousElementSibling.classList.add("hover"); showTip(hit, tipFor(edgeOf(hit))); }
    else if (nodeEl) {
      const id = nodeEl.dataset.node, ins = [...edgeIdx.values()].filter((e) => e.to === id), outs = [...edgeIdx.values()].filter((e) => e.from === id);
      const sum = (es, k) => es.reduce((a, e) => a + e[k], 0);
      showTip(nodeEl, html`<div class="t-tip-v">${fmtRate(sum(ins, "rate"))} <small>in</small> · ${fmtRate(sum(outs, "rate"))} <small>out flows/s</small></div>
        <div class="t-tip-h">${id}</div>${sum(ins, "dropped") + sum(outs, "dropped") ? html`<div><strong>${sum(ins, "dropped") + sum(outs, "dropped")}</strong> dropped</div>` : ""}
        ${nodeEl.getAttribute("role") === "link" ? html`<div class="sub">Click or Enter to open its traffic</div>` : ""}`);
    }
  };
  const onLeave = (ev) => { ev.target.closest?.(".t-hit")?.previousElementSibling.classList.remove("hover"); tip.hidden = true; };
  map.addEventListener("pointerover", onEnter); map.addEventListener("focusin", onEnter);
  map.addEventListener("pointerout", onLeave); map.addEventListener("focusout", onLeave);
  const open = (ev) => {
    const n = ev.target.closest?.(".t-node[role=link]"); if (!n) return;
    const f = flows.find((f) => [f.src, f.dst].some((e) => nodeId(e) === n.dataset.node && e.ns));
    const ep = [f.src, f.dst].find((e) => nodeId(e) === n.dataset.node);
    go(ep.kind ? `${wlHref({ cluster, namespace: ep.ns, kind: ep.kind, name: ep.name }, "traffic")}` : `#/traffic?cluster=${enc(cluster)}&ns=${enc(ep.ns)}&workload=${enc(ep.name)}`);
  };
  map.addEventListener("click", open);
  map.addEventListener("keydown", (ev) => { if (ev.key === "Enter") open(ev); });
  const tick = setInterval(() => !paused && !document.hidden && flows.length && refresh(), 5000);  // ages out old flows when traffic stops
  return { stop: () => { ended = true; es.close(); clearInterval(tick); } };
}

views.traffic = async (_, q) => {
  const clusters = me?.traffic || [];
  if (!clusters.length) {
    draw(view, html`<div class="head"><div><h1>Traffic</h1></div></div><p class="empty">No Hubble Relay is configured. Set <code>HUBBLE_RELAY_URL</code> (e.g. after
      <code>kubectl port-forward -n kube-system svc/hubble-relay 4245:80</code>, <code>HUBBLE_RELAY_URL=localhost:4245</code>).</p>`);
    return;
  }
  const cluster = clusters.includes(q.get("cluster")) ? q.get("cluster") : clusters.includes(state.cluster) ? state.cluster : clusters[0];
  if (!cache.workloads) await loadWorkloads();
  const counts = {};
  cache.workloads.filter((w) => w.cluster === cluster).forEach((w) => { counts[w.namespace] = (counts[w.namespace] || 0) + 1; });
  const namespaces = Object.keys(counts).sort();
  const busiest = Object.entries(counts).filter(([n]) => !/^kube-|^cilium|^monitoring$/.test(n)).sort((a, b) => b[1] - a[1])[0]?.[0];
  const ns = q.get("ns") || (state.ns && counts[state.ns] ? state.ns : busiest || namespaces[0] || "default");
  const workload = q.get("workload") || "";
  const names = cache.workloads.filter((w) => w.cluster === cluster && w.namespace === ns).map((w) => w.name).sort();
  const nav = (patch) => go(`#/traffic?${new URLSearchParams({ cluster, ns, ...(workload ? { workload } : {}), ...patch })}`.replace(/&workload=(&|$)/, "$1"));
  draw(view, html`<div class="head"><div><h1>Traffic</h1><p class="muted">Live flows from Hubble: who talks to whom, what's dropped, and HTTP errors and latency.</p></div>
    <div class="filters">
      <select id="tv-cluster" aria-label="Cluster">${clusters.map((c) => html`<option ${c === cluster ? raw("selected") : ""}>${c}</option>`)}</select>
      <select id="tv-ns" aria-label="Namespace">${(namespaces.includes(ns) ? namespaces : [ns, ...namespaces]).map((n) => html`<option ${n === ns ? raw("selected") : ""}>${n}</option>`)}</select>
      <select id="tv-wl" aria-label="Workload"><option value="">All workloads</option>${names.map((n) => html`<option ${n === workload ? raw("selected") : ""}>${n}</option>`)}</select></div></div>
    <div id="tv"></div>`);
  $("#tv-cluster").addEventListener("change", (e) => go(`#/traffic?cluster=${enc(e.target.value)}`));
  $("#tv-ns").addEventListener("change", (e) => go(`#/traffic?cluster=${enc(cluster)}&ns=${enc(e.target.value)}`));
  $("#tv-wl").addEventListener("change", (e) => nav({ workload: e.target.value }));
  const p = trafficPanel($("#tv"), { cluster, namespace: ns, workload: workload || null });
  return { cleanup: p.stop };
};

// ---------- terminal: a shell in a running pod (#68, TERMINAL_ENABLED) ----------
const termHref = (cluster, ns, pod, container) => `#/term/${enc(cluster)}/${enc(ns)}/${enc(pod)}${container ? `?container=${enc(container)}` : ""}`;
let xtermReady = null;
const loadXterm = () => xtermReady ||= new Promise((ok, fail) => {  // ~0.5 MB: only when a terminal opens
  const css = document.createElement("link");
  css.rel = "stylesheet"; css.href = "/static/vendor/xterm/xterm.css"; document.head.append(css);
  const add = (src, next) => { const s = document.createElement("script"); s.src = src; s.onload = next;
    s.onerror = () => { xtermReady = null; fail(new Error(`couldn't load ${src}`)); }; document.head.append(s); };
  add("/static/vendor/xterm/xterm.js", () => add("/static/vendor/xterm/addon-fit.js", ok));
});

views.term = async ([cluster, ns, pod], q) => {
  if (!cache.workloads) await loadWorkloads().catch(() => {});
  const wl = (cache.workloads || []).find((w) => w.cluster === cluster && w.namespace === ns && w.pods_brief.some((p) => p.name === pod));
  const prod = new RegExp(me.prod_pattern, "i").test(cluster);
  draw(view, html`<div class="crumbs"><a href="#/workloads?ctx=${enc(cluster)}">${cluster}</a> / ${ns}${wl ? html` / <a href="${wlHref(wl)}">${wl.name}</a>` : ""}</div>
    <div class="head"><div><h1 class="name">${pod}</h1><div class="sub">Terminal</div></div>
      <span class="logstat" id="tm-stat" aria-live="polite"></span></div>
    <div class="logbar"><select class="filter" id="tm-c" aria-label="Container" hidden></select>
      ${prod ? html`<input class="filter" id="tm-confirm" placeholder="Type ${pod} to connect" aria-label="Type the pod name to confirm" autocomplete="off">` : ""}
      <button class="btn" id="tm-go" type="button">${prod ? "Connect" : "Reconnect"}</button>
      <a class="btn" href="${logHref(cluster, ns, pod)}">Logs</a></div>
    <div class="term" id="term"></div>`);
  const stat = (t, cls = "") => { const s = $("#tm-stat"); s.textContent = t; s.className = `logstat ${cls}`; };
  if (!me?.terminal) { stat(me?.permissions?.includes("terminal") ? "The terminal is turned off (TERMINAL_ENABLED)." : "You don't have permission to open a terminal.", "err-text"); $("#tm-go").hidden = true; return; }
  stat("Loading…");
  await loadXterm();
  const term = new Terminal({ cursorBlink: true, fontFamily: "'IBM Plex Mono', ui-monospace, monospace", fontSize: 13, scrollback: 5000, theme: { background: "#08131c" } });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit); term.open($("#term")); fit.fit();
  const ro = new ResizeObserver(() => fit.fit()); ro.observe($("#term"));
  let sid = null, ctrl = null, queue = "", sending = false, container = q.get("container") || "";
  const send = (body) => fetch(`/api/terminal/${sid}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const flush = async () => {  // keystrokes in order, batched while a request is in flight
    if (sending || !queue || !sid) return;
    sending = true; const data = queue; queue = "";
    try { await send({ data }); } catch { /* the stream reports the end */ } finally { sending = false; flush(); }
  };
  term.onData((d) => { queue += d; flush(); });
  term.onResize(({ cols, rows }) => sid && send({ cols, rows }).catch(() => {}));
  const connect = async () => {
    ctrl?.abort(); ctrl = new AbortController(); sid = null; queue = "";
    term.reset(); stat("Connecting…");
    try {
      const r = await fetch("/api/terminal", { method: "POST", headers: { "Content-Type": "application/json" }, signal: ctrl.signal,
        body: JSON.stringify({ cluster, namespace: ns, name: pod, container, confirm: $("#tm-confirm")?.value.trim(), cols: term.cols, rows: term.rows }) });
      if (!r.ok) { const j = await r.json().catch(() => ({})); stat(j.message || j.error || `HTTP ${r.status}`, "err-text"); return; }
      await readSSE(r, (ev, d) => {
        if (ev === "open") {
          sid = d.id; container = d.container; stat(`Connected · ${d.container}`, "on"); term.focus();
          const sel = $("#tm-c"); sel.hidden = d.containers.length < 2;
          draw(sel, html`${d.containers.map((c) => html`<option ${c === d.container ? "selected" : ""}>${c}</option>`)}`);
        } else if (ev === "out") term.write(Uint8Array.from(atob(d), (c) => c.charCodeAt(0)));
        else if (ev === "end") { sid = null; stat(d); term.write(`\r\n\x1b[2m[${d}]\x1b[0m\r\n`); }
      });
      if (sid) { sid = null; stat("Disconnected.", "err-text"); }
    } catch (e) { if (e.name !== "AbortError") stat(`Disconnected: ${e.message}`, "err-text"); }
  };
  $("#tm-go").addEventListener("click", connect);
  $("#tm-confirm")?.addEventListener("keydown", (e) => { if (e.key === "Enter") connect(); });
  $("#tm-c").addEventListener("change", (e) => { container = e.target.value; history.replaceState(null, "", termHref(cluster, ns, pod, container)); connect(); });
  if (prod) { stat(`${cluster} looks like production: type the pod's name to connect.`); $("#tm-confirm").focus(); } else connect();
  return { cleanup: () => { ctrl?.abort(); ro.disconnect(); term.dispose(); } };
};

const routes = [
  [/^\/?$/, "overview", "overview"], [/^\/workloads$/, "workloads", "workloads"],
  [/^\/w\/([^/]+)\/([^/]+)\/([^/]+)\/([^/]+)$/, "workload", "workloads"],
  [/^\/logs\/([^/]+)\/([^/]+)\/([^/]+)$/, "logs", "workloads"],
  [/^\/term\/([^/]+)\/([^/]+)\/([^/]+)$/, "term", "workloads"],
  [/^\/logs\/([^/]+)\/([^/]+)\/(Deployment|StatefulSet|DaemonSet|CronJob|Job)\/([^/]+)$/, "logs", "workloads"],
  [/^\/cost$/, "cost", "cost"], [/^\/security$/, "security", "security"],
  [/^\/pipelines$/, "pipelines", "pipelines"], [/^\/pipelines\/([^/]+)\/([^/]+)$/, "pipeline", "pipelines"],
  [/^\/traffic$/, "traffic", "traffic"], [/^\/status$/, "status", "status"], [/^\/slos$/, "slos", "slos"], [/^\/runbooks$/, "runbooks", "runbooks"], [/^\/runbooks\/([^/]+)$/, "runbook", "runbooks"],
  [/^\/access$/, "access", "access"], [/^\/gpu$/, "gpu", "gpu"],
];
let current = {}, timer = null, seq = 0;

async function render() {
  current.cleanup?.();
  clearInterval(timer);
  navCtrl.abort();
  navCtrl = new AbortController();
  current = {};
  await meReady;
  if (me && !me.permissions?.length) { draw(view, noAccessView()); return; }
  const [path, qs] = location.hash.slice(1).split("?");
  const q = new URLSearchParams(qs || "");
  const hit = routes.map(([re, name, nav]) => [path.match(re), name, nav]).find(([m]) => m);
  const [m, name, nav] = hit || [null, "overview", "overview"];
  if (me && !me.permissions.includes("view") && !["status", "runbooks", "runbook", "access"].includes(name)) {
    location.replace(me.permissions.includes("status") ? "#/status" : "#/runbooks"); return;
  }
  $$(".rail a").forEach((a) => a.dataset.nav === nav ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  const my = ++seq;
  if (!view.firstElementChild || view.dataset.route !== name) draw(view, html`<p class="loading">Loading…</p>`);
  view.dataset.route = name;
  state.sel = null;
  try {
    const r = await views[name]((m || []).slice(1).map(decodeURIComponent), q);
    if (my !== seq) { r?.cleanup?.(); return; }
    current = r || {};
    if (current.refresh) timer = setInterval(() => !document.hidden && current.refresh().catch(() => {}), 20000);
  } catch (e) {
    if (my === seq && e.signIn) draw(view, signInView(e.signIn));
    else if (my === seq && e.name !== "AbortError") draw(view, html`<div class="banner err" style="margin-top:1rem"><strong>Couldn't load this view.</strong> <span class="mono">${e.message}</span></div>`);
  }
  document.title = `${name[0].toUpperCase()}${name.slice(1)} · SRE Dashboard`;
}
window.addEventListener("hashchange", render);

// ---------- command line ----------
const input = $("#cmd-input"), suggest = $("#suggest");
const COMMANDS = [
  { name: "workloads", alias: ["wl", "w", "deploy", "pods"], hint: "Workloads, filtered by the rest", run: (a) => go(`#/workloads${a ? `?filter=${enc(a)}` : ""}`) },
  { name: "problems", alias: ["pr", "bad"], hint: "Degraded and down workloads", run: () => go("#/workloads?problems=1") },
  { name: "logs", alias: ["log", "l"], hint: "Open logs for a pod or workload", run: (a) => openLogs(a) },
  { name: "cost", alias: ["$", "spend"], hint: "Cost and rightsizing", run: () => go("#/cost") },
  { name: "gpu", alias: ["gpus", "nvidia"], hint: "GPU workloads: cost, utilization, idle GPUs", run: () => go("#/gpu") },
  { name: "security", alias: ["sec", "vulns", "cve"], hint: "Vulnerabilities", run: () => go("#/security") },
  { name: "pipelines", alias: ["pipe", "argo", "ci", "deploys"], hint: "Argo CD and GitHub Actions", run: () => go("#/pipelines") },
  { name: "traffic", alias: ["tr", "net", "hubble", "flows"], hint: "Live traffic from Hubble (the rest: a workload)", run: (a) => go(`#/traffic${a ? `?workload=${enc(a)}` : ""}`) },
  { name: "slos", alias: ["slo", "budget", "error-budget"], hint: "SLOs and error budgets for APM-instrumented workloads", run: () => go("#/slos") },
  { name: "status", alias: ["st", "health"], hint: "Service status and incidents", run: () => go("#/status") },
  { name: "runbook", alias: ["rb", "runbooks", "help-me"], hint: "Search runbooks", run: (a) => go(`#/runbooks${a ? `?q=${enc(a)}` : ""}`) },
  { name: "ctx", alias: ["context", "cluster"], hint: "Switch cluster (or all)", run: (a) => { setContext(!a || a === "all" ? "" : a); render(); } },
  { name: "ns", alias: ["namespace"], hint: "Switch namespace (or all)", run: (a) => { setContext(undefined, !a || a === "all" ? "" : a); render(); } },
  { name: "overview", alias: ["home", "0"], hint: "Overview", run: () => go("#/") },
  { name: "chat", alias: ["ask", "c"], hint: "Ask Claude to troubleshoot (the rest is your question)", run: (a) => openChat(a) },
];
const go = (h) => { if (location.hash === h) render(); else location.hash = h; };
const findCmd = (w) => COMMANDS.find((c) => c.name === w || c.alias.includes(w));

async function openLogs(text) {
  if (!cache.workloads) await loadWorkloads();
  const t = (text || "").toLowerCase();
  const pods = cache.workloads.flatMap((w) => w.pods_brief.map((p) => ({ ...p, w })));
  const here = (w) => !state.cluster || w.cluster === state.cluster;
  const exact = pods.find((p) => p.name.toLowerCase() === t);
  const wl = !exact && t && (cache.workloads.filter(here).find((w) => w.name.toLowerCase() === t)
    || cache.workloads.filter(here).find((w) => w.name.toLowerCase().includes(t)));
  const pod = exact || pods.filter((p) => p.name.toLowerCase().includes(t)).filter((p) => here(p.w)).sort((a, b) => podOk(a) - podOk(b))[0];
  if (wl && wl.pods_brief.length) go(wlLogHref(wl));
  else if (pod) go(logHref(pod.w.cluster, pod.w.namespace, pod.name));
  else go(`#/workloads?filter=${enc(text)}`);
}

function suggestions(text) {
  const [word = "", ...rest] = text.trim().split(/\s+/);
  const arg = rest.join(" ").toLowerCase();
  const cmd = findCmd(word.toLowerCase());
  const ws = (cache.workloads || []).filter((w) => !state.cluster || w.cluster === state.cluster);
  if (cmd?.name === "ctx" && text.includes(" ")) {
    return ["all", ...(cache.clusters || []).map((c) => c.name)].filter((c) => c.includes(arg)).map((c) => ({ label: `ctx ${c}`, hint: c === "all" ? "every cluster" : "cluster", run: () => cmd.run(c) }));
  }
  if (cmd?.name === "ns" && text.includes(" ")) {
    return ["all", ...new Set(ws.map((w) => w.namespace))].filter((n) => n.includes(arg)).map((n) => ({ label: `ns ${n}`, hint: "namespace", run: () => cmd.run(n) }));
  }
  if (cmd?.name === "logs" && text.includes(" ")) {
    const all = ws.filter((w) => w.pods_brief.length && w.name.includes(arg)).slice(0, 4)
      .map((w) => ({ label: `logs ${w.name}`, hint: `all ${w.pods_brief.length} pods · ${w.cluster}`, run: () => go(wlLogHref(w)) }));
    return [...all, ...ws.flatMap((w) => w.pods_brief.map((p) => ({ p, w }))).filter(({ p }) => p.name.includes(arg)).slice(0, 10 - all.length)
      .map(({ p, w }) => ({ label: `logs ${p.name}`, hint: `${w.cluster} · ${p.status}`, run: () => go(logHref(w.cluster, w.namespace, p.name)) }))];
  }
  if (cmd && text.includes(" ")) return [{ label: text.trim(), hint: cmd.hint, run: () => cmd.run(rest.join(" ")) }];
  const t = text.trim().toLowerCase();
  const cmds = COMMANDS.filter((c) => !t || c.name.startsWith(t) || c.alias.some((a) => a.startsWith(t)))
    .map((c) => ({ label: c.name, hint: c.hint, run: () => c.run("") }));
  const found = t.length > 1 ? ws.filter((w) => w.name.includes(t)).slice(0, 6).map((w) => ({ label: w.name, hint: `${w.kind} · ${w.cluster}/${w.namespace}`, run: () => go(wlHref(w)) })) : [];
  const rb = t.length > 2 ? [{ label: `runbook ${t}`, hint: "Search runbooks", run: () => go(`#/runbooks?q=${enc(t)}`) }] : [];
  return [...cmds, ...found, ...rb].slice(0, 10);
}

let sugg = [], sIdx = 0;
function showSuggest() {
  sugg = suggestions(input.value);
  sIdx = 0;
  suggest.hidden = !sugg.length || document.activeElement !== input;
  draw(suggest, html`${sugg.map((s, i) => html`<li role="option" data-i="${i}" aria-selected="${i === sIdx}"><span>${s.label}</span><span class="hint">${s.hint}</span></li>`)}`);
}
const markSuggest = () => $$("li", suggest).forEach((li, i) => li.setAttribute("aria-selected", i === sIdx));
input.addEventListener("input", showSuggest);
input.addEventListener("focus", () => { if (!cache.workloads) loadWorkloads().then(showSuggest).catch(() => {}); showSuggest(); });
input.addEventListener("blur", () => setTimeout(() => { suggest.hidden = true; }, 150));
input.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" || (e.key === "Tab" && !e.shiftKey && sugg.length)) { e.preventDefault(); sIdx = (sIdx + 1) % sugg.length; markSuggest(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); sIdx = (sIdx - 1 + sugg.length) % sugg.length; markSuggest(); }
  else if (e.key === "Escape") { input.value = ""; input.blur(); }
});
suggest.addEventListener("mousedown", (e) => {
  const li = e.target.closest("li");
  if (li) { e.preventDefault(); runSuggestion(sugg[+li.dataset.i]); }
});
function runSuggestion(s) { input.value = ""; input.blur(); suggest.hidden = true; s?.run(); }
$("#cmd").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text) return;
  const [word, ...rest] = text.split(/\s+/);
  const cmd = findCmd(word.toLowerCase());
  if (sugg[sIdx] && (!cmd || !rest.length || sugg[sIdx].label.startsWith(word))) return runSuggestion(sugg[sIdx]);
  runSuggestion({ run: () => cmd ? cmd.run(rest.join(" ")) : go(`#/workloads?filter=${enc(text)}`) });
});

// ---------- global keys ----------
document.addEventListener("keydown", (e) => {
  const typing = e.target.matches("input, select, textarea");
  if (e.metaKey || e.ctrlKey || e.altKey || document.querySelector("dialog[open]")) return;
  if (typing) {
    if (e.key === "Escape" && e.target !== input && !e.target.closest(".xterm")) e.target.blur();  // vi needs Escape
    return;
  }
  const rows = $$("tr[data-href]", view);
  const move = (d) => {
    if (!rows.length) return;
    let i = rows.findIndex((r) => r.classList.contains("sel"));
    i = Math.max(0, Math.min(rows.length - 1, i + d));
    rows.forEach((r) => r.classList.remove("sel"));
    rows[i].classList.add("sel");
    rows[i].scrollIntoView({ block: "nearest" });
    state.sel = rows[i].dataset.href;
  };
  const sel = rows.find((r) => r.classList.contains("sel"));
  const nav = { 0: "#/", 1: "#/workloads", 2: "#/cost", 3: "#/security", 4: "#/pipelines", 5: "#/status", 6: "#/runbooks", 7: "#/traffic", 8: "#/gpu", o: "#/slos", ...(me?.permissions?.includes("access") ? { 9: "#/access" } : {}) };
  if (e.key === ":") { e.preventDefault(); input.focus(); }
  else if (e.key === "/") { const f = $(current.filterEl || ".filter", view); if (f) { e.preventDefault(); f.focus(); f.select(); } }
  else if (e.key === "?") $("#help").showModal();
  else if (e.key === "c" && me?.chat) { e.preventDefault(); openChat(); }
  else if (nav[e.key]) location.hash = nav[e.key];
  else if (e.key === "j" || e.key === "ArrowDown" && rows.length) { e.preventDefault(); move(1); }
  else if (e.key === "k" || e.key === "ArrowUp" && rows.length) { e.preventDefault(); move(-1); }
  else if (e.key === "Enter" && sel) location.hash = sel.dataset.href;
  else if (e.key === "l" && sel?.dataset.logs) location.hash = sel.dataset.logs;
  else if ((e.key === "r" || e.key === "s") && canAct() && (rowWorkload(sel) || current.target)) act(e.key === "r" ? "restart" : "scale", rowWorkload(sel) || current.target);
  else if (e.key === "d" && canAct() && rowPod(sel)) act("delete-pod", rowPod(sel));
  else if (e.key === "t" && me?.terminal && rowPod(sel)) { const p = rowPod(sel); location.hash = termHref(p.cluster, p.namespace, p.name); }
  else if (e.key === "Escape" && location.hash.split("/").length > 2) history.back();
});

// ---------- actions (ACTIONS_ENABLED) ----------
const RESTARTABLE = ["Deployment", "StatefulSet", "DaemonSet"], SCALABLE = ["Deployment", "StatefulSet"];
const actBtn = (action, t, label, key) => html`<button class="btn${action === "delete-pod" ? " danger" : ""}" type="button" data-act="${action}" data-t="${JSON.stringify(t)}"${key ? html` title="${label} (${key})"` : ""}>${label}</button>`;
const decodeHash = (h, re) => (h || "").match(re)?.slice(1).map(decodeURIComponent);
const rowWorkload = (row) => { const m = decodeHash(row?.dataset.href, /^#\/w\/([^/]+)\/([^/]+)\/([^/]+)\/([^/?]+)$/); return m && { cluster: m[0], namespace: m[1], kind: m[2], name: m[3] }; };
const rowPod = (row) => { const m = decodeHash(row?.dataset.href, /^#\/logs\/([^/]+)\/([^/]+)\/([^/?]+)$/); return m && { cluster: m[0], namespace: m[1], name: m[2] }; };
view.addEventListener("click", (e) => { const b = e.target.closest("[data-act]"); if (b) { e.stopPropagation(); act(b.dataset.act, JSON.parse(b.dataset.t)); } });
view.addEventListener("click", (e) => { const b = e.target.closest("[data-explain]"); if (b) { e.stopPropagation(); explainWorkload(JSON.parse(b.dataset.explain)); } });

// Server-sent events from a POST (EventSource can only GET): calls onEvent(event, data) per message.
async function readSSE(r, onEvent) {
  const reader = r.body.getReader(), dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    for (let i; (i = buf.indexOf("\n\n")) >= 0;) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      onEvent(chunk.match(/^event: (.*)$/m)?.[1] || "message", JSON.parse(chunk.match(/^data: (.*)$/m)?.[1] || "null"));
    }
  }
}

// ---------- explain with Claude (ANTHROPIC_API_KEY) ----------
const explainBtn = (t, label = "Explain this") => html`<button class="btn" type="button" data-explain="${JSON.stringify(t)}" title="Ask Claude what's wrong, from the logs, events and last deploy">${label}</button>`;

async function explainWorkload(t) {
  let box = $("#explain", view);
  if (!box) { box = document.createElement("section"); box.id = "explain"; box.className = "panel explain"; $(".head", view).after(box); }
  draw(box, html`<h2>Claude's read${t.pod ? html` on <span class="mono">${t.pod}</span>` : ""}</h2>
    <div class="explain-body streaming" aria-live="polite"></div><p class="sub" id="explain-meta">Reading logs, events and the last deploy…</p>`);
  const body = $(".explain-body", box), meta = $("#explain-meta", box);
  box.scrollIntoView({ block: "nearest" });
  try {
    const r = await fetch("/api/explain", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(t), signal: navCtrl.signal });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `${r.status} ${r.statusText}`);
    let text = "";
    await readSSE(r, (ev, data) => {
      if (ev === "message") { text += data.text; body.textContent = text; }
      else if (ev === "done") {
        body.innerHTML = data.html;  // rendered server-side from Markdown with raw HTML disabled
        body.classList.remove("streaming");
        meta.textContent = `${data.cached ? "Saved answer, no new request" : "Answered"} · ${data.model}${data.truncated ? " · cut off" : ""} · check the evidence before acting`;
      } else if (ev === "error") throw new Error(data);
    });
  } catch (e) {
    if (e.name === "AbortError") return;
    body.classList.remove("streaming");
    meta.textContent = "";
    draw(body, html`<div class="banner err">${e.message}</div>`);
  }
}

function toast(text, kind = "ok") {
  const t = $("#toast");
  t.textContent = text;
  t.className = `toast ${kind}`;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, kind === "err" ? 12000 : 5000);
}

// Ask before acting, naming the cluster, namespace and object; prod-looking clusters need the name typed.
function confirmAction(action, t) {
  const [verb, noun] = { restart: ["Restart", t.kind], scale: ["Scale", t.kind], "delete-pod": ["Delete", "pod"],
    "argo-sync": ["Sync", "Argo CD app"], "argo-rollback": ["Roll back", "Argo CD app"], "argo-refresh": [t.hard ? "Hard refresh" : "Refresh", "Argo CD app"], "set-image": ["Update image", `of ${t.kind}`], "gitops-pr": ["Open pull request", `for ${t.kind}`],
    "set-resources": ["Resize", `${t.kind}`], autoscale: [t.hpa ? "Change autoscaler of" : "Autoscale", t.kind], "autoscale-off": ["Stop autoscaling", t.kind], vpa: [t.mode === "remove" ? "Remove VPA of" : "Set VPA for", t.kind] }[action];
  const cs = t.containers || [], oldImage = (cs.find((c) => c.name === t.container) || cs[0])?.image || t.old_image || t.images?.[0];
  const typed = action !== "argo-refresh" && new RegExp(me.prod_pattern, "i").test(t.cluster);
  const d = document.createElement("dialog");
  d.className = "confirm";
  draw(d, html`<form method="dialog">
    <h2>${verb} ${noun} ${t.name}?</h2>
    <dl><dt>Cluster</dt><dd class="mono">${t.cluster}</dd><dt>Namespace</dt><dd class="mono">${t.namespace}</dd><dt>${noun.replace(/^(of|for) /, "")}</dt><dd class="mono">${t.name}</dd>
      ${action === "argo-rollback" ? html`<dt>To revision</dt><dd class="mono">${short(t.revision)}</dd>` : ""}</dl>
    <p class="sub">${{ restart: "Every pod is replaced, a few at a time, as in a rollout.", "delete-pod": "Its controller creates a replacement.",
      "argo-sync": "Argo CD applies what's in Git now.", "argo-refresh": `Argo CD compares the app with Git now instead of at its next poll${t.hard ? ", rendering the manifests again (after a Helm chart or plugin change)" : ""}. Nothing in the cluster changes.`, "argo-rollback": "Argo CD deploys this earlier revision until the next sync.", scale: "" }[action]}</p>
    ${action === "set-resources" ? html`
      <p class="sub">Container <span class="mono">${t.container}</span> · peak use ${fmtCpu(t.used?.cpu)} CPU, ${fmtMem(t.used?.mem)} memory</p>
      <div class="grid2">${[["cpu_request", "CPU request", "requests", "cpu", "250m"], ["cpu_limit", "CPU limit", "limits", "cpu", "none"],
        ["mem_request", "Memory request", "requests", "memory", "256Mi"], ["mem_limit", "Memory limit", "limits", "memory", "none"]].map(([k, label, sec, res, ph]) => html`
        <label class="field">${label} <span class="sub">now ${t.current?.[sec]?.[res] || "none"}</span>
          <input id="cf-${k}" data-now="${t.current?.[sec]?.[res] || ""}" autocomplete="off" spellcheck="false" placeholder="${ph}" value="${t.prefill?.[k] ?? t.current?.[sec]?.[res] ?? ""}"></label>`)}</div>
      <div id="cf-res-summary" class="sub"></div>
      <p class="sub">Pods are replaced one at a time with the new sizes.</p>` : ""}
    ${action === "vpa" && t.mode !== "remove" ? html`<label class="field">Update mode <select id="cf-mode">${Object.entries(VPA_MODES).map(([m, d]) => html`<option value="${m}" ${m === t.mode ? raw("selected") : ""}>${m}: ${d}</option>`)}</select></label>
      <p class="sub">Don't use Auto or Recreate together with an HPA on CPU or memory: they fight each other.</p>` : ""}
    ${action === "vpa" && t.mode === "remove" ? html`<p class="sub">Requests stay as they are now; recommendations stop.</p>` : ""}
    ${action === "gitops-pr" ? html`
      ${cs.length > 1 ? html`<label class="field">Container <select id="cf-container">${cs.map((c) => html`<option value="${c.name}">${c.name} (${c.image})</option>`)}</select></label>` : ""}
      <label class="field">New image <input id="cf-image" required autocomplete="off" spellcheck="false" value="${t.image || ""}" placeholder="ghcr.io/acme/app:1.4.2"></label>
      <div id="cf-preview" class="preview sub">Type the new image to see the change.</div>
      <p class="sub">Opens a pull request in the Argo CD app's Git repo. Nothing changes in the cluster until it's merged and synced.</p>` : ""}
    ${action === "set-image" ? html`
      ${cs.length > 1 ? html`<label class="field">Container <select id="cf-container">${cs.map((c) => html`<option value="${c.name}" ${c.name === t.container ? raw("selected") : ""}>${c.name} (${c.image})</option>`)}</select></label>` : ""}
      <p class="sub">Now: <code id="cf-old">${oldImage || "unknown"}</code>${t.cves ? html` · ${sev(t.cves)}` : ""}</p>
      <label class="field">New image <input id="cf-image" required autocomplete="off" spellcheck="false" value="${t.image || ""}" placeholder="nginx:1.27-alpine"></label>
      <p class="sub warn-text" id="cf-tagwarn" hidden>No specific tag: you can't tell later what's running, and the next pull may change it.</p>
      <label class="check"><input type="checkbox" id="cf-nonroot" ${t.run_as_non_root ? raw("checked") : ""}> Require non-root (the image must support it)</label>
      <p class="sub">Pods are replaced one at a time. Trivy re-scans the new image on its own schedule.</p>` : ""}
    ${action === "scale" && t.hpa ? html`<p class="warn-text">An HPA manages replicas (${t.hpa.min}–${t.hpa.max}) and will change this back. Change the autoscaler on the Resources tab instead.</p>` : ""}
    ${action === "autoscale" ? html`<div class="grid2">
        <label class="field">Min replicas <input id="cf-min" type="number" min="1" step="1" required value="${(t.hpa_prefill || t.hpa)?.min ?? Math.max(2, t.replicas || 1)}"></label>
        <label class="field">Max replicas <input id="cf-max" type="number" min="1" step="1" required value="${(t.hpa_prefill || t.hpa)?.max ?? Math.max(4, (t.replicas || 1) * 3)}"></label>
        <label class="field">CPU target % <span class="sub">of the request</span> <input id="cf-cpu" type="number" min="10" max="500" step="1" placeholder="none" value="${(t.hpa_prefill || t.hpa) ? ((t.hpa_prefill || t.hpa).metrics.find((m) => m.resource === "cpu")?.target ?? "") : 70}"></label>
        <label class="field">Memory target % <span class="sub">optional</span> <input id="cf-memp" type="number" min="10" max="500" step="1" placeholder="none" value="${(t.hpa_prefill || t.hpa)?.metrics.find((m) => m.resource === "memory")?.target ?? ""}"></label></div>
      <p class="sub">Replicas are added when average use goes above the target and removed (slowly) when it falls below. Min 2 or more keeps it available during a rollout or node loss.</p>
      ${t.argo_app ? html`<p class="warn-text">Argo CD app ${t.argo_app} sets replicas too: remove spec.replicas from Git (or ignore it) so syncs don't fight the HPA.</p>` : ""}` : ""}
    ${action === "argo-sync" && !t.auto_prune ? html`<label class="check"><input type="checkbox" id="cf-prune"> Prune: delete objects that are no longer in Git${t.prunable ? html` <strong>(${plural(t.prunable, "object")})</strong>` : ""}</label>` : ""}
    ${action === "autoscale-off" ? html`<p class="sub">Replicas stay at the current count until you scale them.</p>` : ""}
    ${action === "scale" ? html`<label class="field">Replicas <input id="cf-replicas" type="number" min="0" step="1" required value="${t.replicas ?? 1}"></label>` : ""}
    ${typed ? html`<label class="field">${t.cluster} looks like production. Type <code>${t.name}</code> to confirm <input id="cf-name" autocomplete="off" spellcheck="false" required></label>` : ""}
    <div class="actions"><button value="" formnovalidate class="ghost">Cancel</button><button value="ok" id="cf-ok" class="${action === "delete-pod" ? "danger" : ""}">${verb}</button></div>
  </form>`);
  document.body.appendChild(d);
  const nameEl = $("#cf-name", d), okBtn = $("#cf-ok", d), imgEl = $("#cf-image", d);
  if (action === "set-resources") {  // live before -> after, cost change and risks
    const f = (k) => $(`#cf-${k}`, d), sum = $("#cf-res-summary", d);
    const update = () => {
      const cpuR = parseCpu(f("cpu_request").value || f("cpu_limit").value), memR = parseMem(f("mem_request").value || f("mem_limit").value);
      const cpuR0 = parseCpu(f("cpu_request").dataset.now || f("cpu_limit").dataset.now), memR0 = parseMem(f("mem_request").dataset.now || f("mem_limit").dataset.now);
      const p = t.prices || { cpu_hourly: 0, mem_gib_hourly: 0, hours: 0 }, delta = (((cpuR || 0) - (cpuR0 || 0)) * p.cpu_hourly + (((memR || 0) - (memR0 || 0)) / 2 ** 30) * p.mem_gib_hourly) * p.hours * t.replicas;
      const memL = parseMem(f("mem_limit").value), cpuL = parseCpu(f("cpu_limit").value), warns = [];
      if (Number.isNaN(memR) || Number.isNaN(memL)) warns.push("Memory needs a unit, like 256Mi or 1Gi.");
      if (memL && t.used?.mem && memL < t.used.mem) warns.push(`Memory limit is below peak use (${fmtMem(t.used.mem)}): it will be OOMKilled.`);
      if (memR && memL && memL < memR) warns.push("Memory limit is below the request.");
      if (cpuL && t.used?.cpu && cpuL < t.used.cpu * 1.2) warns.push(`CPU limit is close to peak use (${fmtCpu(t.used.cpu)}): it will be throttled.`);
      else if (cpuL) warns.push("A CPU limit throttles the container above it; many teams set none.");
      if (cpuR && t.used?.cpu && cpuR < t.used.cpu) warns.push(`CPU request is below peak use (${fmtCpu(t.used.cpu)}).`);
      draw(sum, html`${t.prices ? html`<p>Monthly cost ${delta >= 0 ? "+" : "−"}${money(Math.abs(delta))} for ${plural(t.replicas, "replica")}.</p>` : ""}${warns.map((x) => html`<p class="warn-text">${x}</p>`)}`);
    };
    $$("input", d).forEach((i) => i.addEventListener("input", update));
    update();
  }
  if (imgEl && action === "gitops-pr") {  // ask the server what the change would be; confirm only a change it can make
    okBtn.disabled = true;
    let tmr, seq = 0;
    const box = $("#cf-preview", d), check = async () => {
      const n = ++seq, q = new URLSearchParams({ cluster: t.cluster, namespace: t.namespace, kind: t.kind, name: t.name, image: imgEl.value.trim(), container: $("#cf-container", d)?.value || "" });
      okBtn.disabled = true;
      if (!imgEl.value.trim()) { box.textContent = "Type the new image to see the change."; return; }
      box.textContent = "Finding where the image is set…";
      const r = await fetch(`/api/gitops/preview?${q}`), p = await r.json().catch(() => ({ error: `${r.status} ${r.statusText}` }));
      if (n !== seq) return;
      if (!r.ok || p.error) { draw(box, html`<div class="banner err">${p.error}</div>`); return; }
      draw(box, html`<dl class="kv"><dt>Repo</dt><dd class="mono">${p.repo} @ ${p.base}</dd><dt>File</dt><dd class="mono">${p.file} <span class="muted">(${p.kind})</span></dd>
        <dt>Now</dt><dd class="mono">${p.old_image}</dd>${p.cves ? html`<dt>Fixes</dt><dd>${sev(p.cves)} <span class="muted">in the current image</span></dd>` : ""}</dl>
        <pre class="diff">${p.diff.map((x) => html`<span class="del">- ${x.line}: ${x.before.trim()}</span>\n<span class="add">+ ${x.line}: ${x.after.trim()}</span>\n`)}</pre>`);
      okBtn.disabled = !!nameEl && nameEl.value !== t.name;
      okBtn.dataset.previewed = "1";
    };
    imgEl.addEventListener("input", () => { delete okBtn.dataset.previewed; clearTimeout(tmr); tmr = setTimeout(check, 400); });
    $("#cf-container", d)?.addEventListener("change", check);
    if (imgEl.value) check();
  } else if (imgEl) {
    const warn = () => { const tag = imgEl.value.split("@")[0].split("/").pop().split(":")[1]; $("#cf-tagwarn", d).hidden = !imgEl.value || (tag && tag !== "latest") || imgEl.value.includes("@sha256:"); };
    imgEl.addEventListener("input", warn); warn();
    $("#cf-container", d)?.addEventListener("change", (e) => { $("#cf-old", d).textContent = cs.find((c) => c.name === e.target.value).image; });
  }
  if (nameEl) { okBtn.disabled = true; nameEl.addEventListener("input", () => { okBtn.disabled = nameEl.value !== t.name || (action === "gitops-pr" && !okBtn.dataset.previewed); }); }
  d.showModal();
  ($("#cf-replicas", d) || imgEl || nameEl || okBtn).focus();
  return new Promise((resolve) => d.addEventListener("close", () => {
    const ok = d.returnValue === "ok";
    resolve(ok ? { confirm: nameEl?.value, replicas: $("#cf-replicas", d) ? Number($("#cf-replicas", d).value) : undefined,
      ...(action === "set-resources" ? Object.fromEntries(["cpu_request", "cpu_limit", "mem_request", "mem_limit"].map((k) => {
        const el = $(`#cf-${k}`, d), v = el.value.trim();
        return [k, v === el.dataset.now ? null : v];  // unchanged: null leaves it; cleared: "" removes it
      })) : {}),
      ...(action === "vpa" ? { mode: $("#cf-mode", d)?.value || t.mode } : {}),
      ...(action === "argo-sync" ? { prune: !!$("#cf-prune", d)?.checked } : {}), ...(action === "argo-refresh" ? { hard: !!t.hard } : {}),
      ...(action === "autoscale" ? Object.fromEntries([["min_replicas", "min"], ["max_replicas", "max"], ["cpu_percent", "cpu"], ["memory_percent", "memp"]]
        .map(([k, id]) => [k, $(`#cf-${id}`, d).value === "" ? null : Number($(`#cf-${id}`, d).value)])) : {}),
      ...(imgEl ? { image: imgEl.value.trim(), container: $("#cf-container", d)?.value || cs[0]?.name, run_as_non_root: $("#cf-nonroot", d)?.checked, old_image: $("#cf-old", d)?.textContent } : {}) } : null);
    d.remove();
  }));
}

async function act(action, t) {
  if ((action === "restart" && !RESTARTABLE.includes(t.kind)) || (action === "scale" && !SCALABLE.includes(t.kind))) {
    toast(`A ${t.kind} can't be ${action === "restart" ? "restarted" : "scaled"}.`, "err");
    return;
  }
  const answer = await confirmAction(action, t);
  if (!answer) return;
  const r = await fetch(`/api/actions/${action}`, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cluster: t.cluster, namespace: t.namespace, kind: t.kind, name: t.name, history_id: t.history_id, container: t.container, mode: t.mode, ...answer, old_image: undefined }) });
  const b = await r.json().catch(() => ({ message: `${r.status} ${r.statusText}` }));
  toast(b.message, r.ok ? "ok" : "err");
  if (r.ok) {
    cache.workloads = null;
    await render();
    if (action === "set-image") {
      const { container, old_image, image } = answer;
      watchRollout(t, old_image && old_image !== "unknown" ? actBtn("set-image", { ...t, container, image: old_image, containers: undefined, images: undefined, cves: undefined, old_image: image }, `Roll back to ${old_image}`) : "");
    } else if (action === "set-resources") {
      const before = { cpu_request: t.current.requests.cpu || "", cpu_limit: t.current.limits.cpu || "", mem_request: t.current.requests.memory || "", mem_limit: t.current.limits.memory || "" };
      const now = { requests: { cpu: answer.cpu_request ?? before.cpu_request, memory: answer.mem_request ?? before.mem_request }, limits: { cpu: answer.cpu_limit ?? before.cpu_limit, memory: answer.mem_limit ?? before.mem_limit } };
      watchRollout(t, actBtn("set-resources", { ...t, current: now, prefill: before }, "Roll back the sizes"));
    }
  }
}

// After an image change: show the rollout until every replica is ready, with a way back to the old image.
async function watchRollout(t, back) {
  const url = `/api/workloads/${enc(t.cluster)}/${enc(t.namespace)}/${t.kind}/${enc(t.name)}`, here = location.hash, until = Date.now() + 5 * 60e3;
  const box = document.createElement("div");
  box.className = "banner rollout";
  ($(".head", view) || view.firstElementChild)?.after(box);
  for (let first = true; location.hash === here && box.isConnected; first = false) {
    const w = await api(url).catch(() => null);
    const done = w && !first && w.ready === w.desired && w.health === "healthy";
    draw(box, html`${done ? "Rolled out" : Date.now() > until ? "Still rolling out after 5 minutes: check the pods and events." : "Rolling out"}
      ${w ? html`· <strong>${w.ready}/${w.desired}</strong> ready` : ""} ${back}`);
    if (done || Date.now() > until) return;
    await new Promise((res) => setTimeout(res, 3000));
  }
}

// ---------- who's signed in ----------
const signInView = (url) => html`<div class="empty-state"><h1>Sign in to continue</h1>
  <p class="muted">This dashboard is behind your single sign-on, and your session has expired or hasn't started.</p>
  <a class="btn primary" href="${url}${url.includes("?") ? "&" : "?"}rd=${enc(location.pathname + location.hash)}">Sign in</a></div>`;
const noAccessView = () => html`<div class="empty-state"><h1>No access</h1>
  <p class="muted">You're signed in as <strong>${me.user}</strong>${me.groups.length ? html` (groups: ${me.groups.join(", ")})` : ""}, but no role here
    is bound to you or your groups. Ask an admin to add you to the dashboard's access policy.</p>
  ${me.sign_out ? html`<a class="btn" href="${me.sign_out}">Sign out</a>` : ""}</div>`;
meReady.then((me) => {
  if (!me?.user) return;
  const el = $("#user");
  el.textContent = me.user.replace(/^local:/, "");
  el.title = `${me.local ? "Local session (your kubeconfig)" : `Signed in as ${me.user}`}${me.groups.length ? `\nGroups: ${me.groups.map((x) => me.ldap_groups?.includes(x) ? `${x} (LDAP)` : x).join(", ")}` : ""}`
    + `${me.roles.length ? `\nRoles: ${me.roles.join(", ")}` : ""}`
    + `${me.orgs?.length ? `\nOrgs: ${me.orgs.join(", ")}` : ""}${me.teams?.length ? `\nTeams: ${me.teams.join(", ")}` : ""}`
    + `\nMay: ${me.permissions.join(", ") || "nothing"}`
    + `${me.scope ? `\nIn: ${me.scope.map((s) => s.replace(/^\*\//, "").replace(/\/\*$/, " (all namespaces)")).join(", ")}` : ""}`;
  el.hidden = false;
  if (me.sign_out) { const out = $("#sign-out"); out.href = me.sign_out; out.hidden = false; }
  // pages this person can't open: status and runbooks have their own permissions, the rest need view
  $$(".rail a").forEach((a) => { a.hidden = !me.permissions.includes(["status", "runbooks", "access"].includes(a.dataset.nav) ? a.dataset.nav : "view"); });
}).catch(() => {});

// ---------- theme ----------
const applyTheme = (t) => { if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme; };
applyTheme(store.get("theme", ""));
$("#theme").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : !matchMedia("(prefers-color-scheme: light)").matches;
  const t = dark ? "light" : "dark";
  store.set("theme", t);
  applyTheme(t);
});
$("#help-btn").addEventListener("click", () => $("#help").showModal());

setContext();
render();

// ---------- troubleshooting chat (#25) ----------
const chatEl = $("#chat"), chatLog = $("#chat-log"), chatForm = $("#chat-form"), chatText = $("#chat-text");
let chatId = null, chatBusy = false;

function chatContext() {
  const t = current.target;
  return t ? { cluster: t.cluster, namespace: t.namespace, kind: t.kind, name: t.name } : { cluster: state.cluster || "", namespace: state.ns || "" };
}

function openChat(question) {
  if (!me?.chat) { toast("Chat needs ANTHROPIC_API_KEY on the server, and you signed in.", "err"); return; }
  chatEl.hidden = false;
  const c = chatContext();
  $("#chat-ctx").textContent = c.name ? `${c.cluster} / ${c.namespace} / ${c.name}` : c.cluster ? `${c.cluster}${c.namespace ? ` / ${c.namespace}` : ""}` : "all clusters";
  if (question) { chatText.value = question; chatForm.requestSubmit(); } else chatText.focus();
}

function chatAdd(cls, content, before = null) {
  const el = document.createElement("div");
  el.className = `msg ${cls}`;
  if (typeof content === "string") el.textContent = content;
  else if (content !== undefined) draw(el, content);
  chatLog.insertBefore(el, before);  // before the "Thinking…" line while a reply streams
  chatLog.scrollTop = chatLog.scrollHeight;
  return el;
}

const TOOL_LABEL = { cluster_overview: "Checking cluster health", list_workloads: "Listing workloads", describe_workload: "Describing",
  pod_logs: "Reading logs of", recent_changes: "Looking at recent deploys", security_findings: "Checking security findings for",
  status_page: "Checking the status page", search_runbooks: "Searching runbooks for", read_runbook: "Reading runbook" };

async function chatStream(r) {
  chatBusy = true;
  let bubble = null, text = "";
  const status = chatAdd("status", "Thinking…");
  try {
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `${r.status} ${r.statusText}`);
    await readSSE(r, (ev, d) => {
      if (ev === "thinking") status.textContent = "Thinking…";
      else if (ev === "text") { bubble ||= chatAdd("bot streaming", undefined, status); text += d; bubble.textContent = text; chatLog.scrollTop = chatLog.scrollHeight; }
      else if (ev === "answer") { bubble ||= chatAdd("bot", undefined, status); bubble.innerHTML = d; bubble.classList.remove("streaming"); bubble = null; text = ""; }
      else if (ev === "tool") {
        const a = d.args || {};
        status.textContent = `${TOOL_LABEL[d.name] || d.name} ${a.name || a.pod || a.slug || a.query || a.cluster || ""}…`;
        chatAdd("tool", `${TOOL_LABEL[d.name] || d.name} ${a.name || a.pod || a.slug || a.query || ""}`.trim(), status);
      } else if (ev === "proposal") chatLog.insertBefore(proposalCard(d), status);
      else if (ev === "end") chatId = d.id;
      else if (ev === "error") throw new Error(d);
    });
  } catch (e) {
    chatAdd("error", e.message);
  } finally {
    status.remove();
    chatBusy = false;
  }
}

function proposalCard(p) {
  const el = document.createElement("div");
  el.className = "msg proposal";
  el.dataset.pid = p.id;
  const verb = { restart: "Restart", scale: `Scale to ${p.replicas}`, "delete-pod": "Delete pod", "argo-sync": p.prune ? "Sync (and prune)" : "Sync", "argo-refresh": p.hard ? "Hard refresh" : "Refresh", "argo-rollback": `Roll back to history ${p.history_id}`, "set-image": "Update image of", "gitops-pr": "Open a fix PR for", "set-resources": "Resize", autoscale: `Autoscale (${p.min_replicas}–${p.max_replicas}${p.cpu_percent ? `, CPU ${p.cpu_percent}%` : ""}${p.memory_percent ? `, memory ${p.memory_percent}%` : ""})`, "autoscale-off": "Stop autoscaling", vpa: p.mode === "remove" ? "Remove the VPA of" : `Set a VPA (${p.mode}) for` }[p.action] || p.action;
  draw(el, html`<h3>Proposed: ${verb} <span class="mono">${p.name}</span></h3>
    <p class="sub mono">${p.cluster} / ${p.namespace}</p>
    ${p.action === "set-resources" ? html`<p class="mono">${p.container || ""} ${["cpu_request", "cpu_limit", "mem_request", "mem_limit"].filter((k) => p[k] != null).map((k) => `${k.replace("_", " ").replace("mem", "memory")} ${p.current?.[k] || "none"} → ${p[k] || "none"}`).join(" · ")}</p>` : ""}
    ${["set-image", "gitops-pr"].includes(p.action) ? html`<p class="mono">${p.old_image || "?"} → ${p.image}${p.run_as_non_root ? " (non-root)" : ""}</p>${p.cves ? html`<p class="sub">Now: ${sev(p.cves)}</p>` : ""}` : ""}
    <dl><dt>Root cause</dt><dd>${p.root_cause}</dd><dt>Evidence</dt><dd>${p.evidence}</dd>
      ${p.runbook ? html`<dt>Runbook</dt><dd>${p.runbook}</dd>` : ""}<dt>Expected</dt><dd>${p.expected_effect}</dd><dt>Risk</dt><dd>${p.risk}</dd></dl>
    <div class="actions">${canAct() && p.status === "pending" ? html`<button class="btn primary" data-decide="approve">Approve…</button><button class="btn ghost" data-decide="reject">Reject</button>`
      : html`<span class="muted">${p.status === "invalid" ? "Not an action the dashboard can take." : "You can't approve changes."}</span>`}</div>`);
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-decide]");
    if (!b || chatBusy) return;
    let answer = {};
    if (b.dataset.decide === "approve") {
      const cur = p.current || {};
      answer = await confirmAction(p.action, p.action === "set-resources" ? { ...p,
        current: { requests: { cpu: cur.cpu_request, memory: cur.mem_request }, limits: { cpu: cur.cpu_limit, memory: cur.mem_limit } },
        prefill: Object.fromEntries(["cpu_request", "cpu_limit", "mem_request", "mem_limit"].filter((k) => p[k] != null).map((k) => [k, p[k]])) }
        : p.action === "autoscale" ? { ...p, hpa_prefill: { min: p.min_replicas, max: p.max_replicas, metrics: [
          ...(p.cpu_percent ? [{ resource: "cpu", target: p.cpu_percent }] : []), ...(p.memory_percent ? [{ resource: "memory", target: p.memory_percent }] : [])] } }
        : { ...p, revision: `#${p.history_id}` });
      if (!answer) return;
    }
    $(".actions", el).textContent = b.dataset.decide === "approve" ? "Approved" : "Rejected";
    const r = await fetch(`/api/chat/${chatId}/proposals/${p.id}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision: b.dataset.decide, ...answer }) });
    const res = JSON.parse(r.headers.get("X-Proposal") || "null");
    if (res) $(".actions", el).textContent = res.status === "done" ? `Done: ${res.result}` : res.status === "failed" ? `Didn't run: ${res.result}` : "Rejected";
    if (res?.status === "done") cache.workloads = null;
    await chatStream(r);
  });
  return el;
}

chatForm?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const message = chatText.value.trim();
  if (!message || chatBusy) return;
  chatText.value = "";
  chatAdd("me", message);
  await chatStream(await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ conversation: chatId, message, context: chatContext() }) }));
});
chatText?.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); chatForm.requestSubmit(); }
  else if (e.key === "Escape") { chatEl.hidden = true; }
});
$("#chat-close")?.addEventListener("click", () => { chatEl.hidden = true; });
$("#chat-clear")?.addEventListener("click", async () => {
  if (chatId) await fetch(`/api/chat/${chatId}`, { method: "DELETE" });
  chatId = null;
  chatLog.replaceChildren();
  chatText.focus();
});
