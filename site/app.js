/* ENC QC dashboard. Reads data/*.json written by `enc-qc export-web`; no build step.
   Data strings reach the page through textContent only, never innerHTML. */
"use strict";

const SEVERITIES = ["error", "warning", "info"];
const SEV_RANK = { error: 0, warning: 1, info: 2 };
const SEV_LABEL = { error: "Errors", warning: "Warnings", info: "Info" };
const SEV_ICON = { error: "i-fail", warning: "i-warn", info: "i-info" };
const RESULT_ICON = { FAIL: "i-fail", WARN: "i-warn", PASS: "i-pass" };
const RESULT_CLASS = { FAIL: "error", WARN: "warning", PASS: "pass" };
const MAX_ROWS = 150;

const theme = new URLSearchParams(location.search).get("theme");
if (theme === "dark" || theme === "light") document.documentElement.dataset.theme = theme;

const state = { band: "all", show: { error: true, warning: true, info: true } };
let DATA = null;
let map = null;
let renderer = null;
let cellLayer = null;
let findingLayer = null;
let shoalLayer = null;
const layerOf = new Map(); // finding feature -> Leaflet layer

// --------------------------------------------------------------------------- helpers

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const sevColour = (s) => css(`--${s}`);
const nf = new Intl.NumberFormat("en-US");
const fmt = (n) => nf.format(n);
const noun = (n, word) => (n === 1 || word === "info" ? word : `${word}s`);
const plural = (n, word) => `${fmt(n)} ${noun(n, word)}`;

function fmtDate(iso, withTime = false) {
  const d = new Date(iso);
  const date = d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
  if (!withTime) return date;
  const time = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" });
  return `${date}, ${time} UTC`;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  setAttrs(node, attrs);
  append(node, children);
  return node;
}

const SVG_NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  setAttrs(node, attrs);
  append(node, children);
  return node;
}

function setAttrs(node, attrs) {
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k === "className" ? "class" : k, v === true ? "" : String(v));
  }
}

function append(node, children) {
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

function icon(id, cls = "") {
  return svg("svg", { class: `icon ${cls}`, "aria-hidden": "true" }, svg("use", { href: `#${id}` }));
}

function resultBadge(result) {
  return el("span", { class: "result" }, icon(RESULT_ICON[result], RESULT_CLASS[result]), result);
}

function severityBadge(sev) {
  return el("span", { class: "result" }, icon(SEV_ICON[sev], sev), sev);
}

function niceMax(v) {
  const exp = 10 ** Math.floor(Math.log10(v));
  const f = v / exp;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * exp;
}

function bandName(band) {
  return DATA.summary.usage_bands[String(band)] || "";
}

const bandOk = (band) => state.band === "all" || band === state.band;

function filteredFindings({ severity = true } = {}) {
  return DATA.findings.features.filter((f) =>
    bandOk(f.properties.band) && (!severity || state.show[f.properties.severity]));
}

// --------------------------------------------------------------------------- tooltip

const tip = document.getElementById("tooltip");

function tipRow(value, label, colour) {
  return el("div", {},
    colour ? el("span", { class: "key", style: `background:${colour}` }) : null,
    el("strong", {}, value), " ", el("span", { class: "muted" }, label));
}

function showTip(x, y, rows) {
  tip.replaceChildren(...rows);
  tip.hidden = false;
  const w = tip.offsetWidth;
  const h = tip.offsetHeight;
  const left = x + 14 + w > window.innerWidth - 8 ? x - w - 14 : x + 14;
  const top = y + 14 + h > window.innerHeight - 8 ? y - h - 14 : y + 14;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, top)}px`;
}

function hideTip() {
  tip.hidden = true;
}

function hoverable(node, rows) {
  node.setAttribute("tabindex", "0");
  node.addEventListener("pointermove", (e) => showTip(e.clientX, e.clientY, rows()));
  node.addEventListener("pointerleave", hideTip);
  node.addEventListener("focus", () => {
    const r = node.getBoundingClientRect();
    showTip(r.right, r.top, rows());
  });
  node.addEventListener("blur", hideTip);
}

// --------------------------------------------------------------------------- header and tiles

function header() {
  const s = DATA.summary;
  const title = s.area ? `ENC QC · ${s.area}` : "ENC QC";
  document.getElementById("title").textContent = title;
  document.title = `${title} dashboard`;
  const sub = document.getElementById("subtitle");
  sub.replaceChildren();
  append(sub, [
    `Automated quality checks of ${s.cells.total} NOAA S-57 electronic navigational charts, refreshed weekly. `,
    `Last run ${fmtDate(s.generated, true)} · enc-qc ${s.enc_qc_version}`,
    s.repository ? [" · ", el("a", { href: s.repository }, "Source on GitHub")] : null,
  ]);
}

function tile(label, value, ...detail) {
  return el("div", { class: "tile" },
    el("div", { class: "label" }, label),
    el("div", { class: "value" }, value),
    detail.length ? el("div", { class: "detail" }, detail) : null);
}

function tiles() {
  const s = DATA.summary;
  const rows = s.cell_rows;
  const failing = rows.filter((r) => r.error > 0).map((r) => r.cell);
  const notRead = rows.filter((r) => !r.read);
  const out = [];

  out.push(tile("Release gate",
    [icon(s.gate === "PASS" ? "i-pass" : "i-fail", s.gate === "PASS" ? "pass" : "error"), s.gate],
    s.gate === "PASS"
      ? "No errors: every checked cell can be released."
      : `${plural(s.counts.error, "error")} in ${failing.length} cells: ${failing.join(", ")}`));

  out.push(tile("Cells checked", `${s.cells.checked} of ${s.cells.total}`,
    notRead.length
      ? `Not read: ${notRead.map((r) => `${r.cell} (${r.status || "unknown"})`).join(", ")}`
      : "Every cell in the area was read."));

  const results = tile("Result per cell",
    ["FAIL", "WARN", "PASS"].map((r) =>
      el("span", { class: "result" }, icon(RESULT_ICON[r], RESULT_CLASS[r]), `${s.cells[r]} ${r}`)));
  results.querySelector(".value").classList.add("results");
  out.push(results);

  const generated = Date.parse(s.generated);
  const recent = rows.filter((r) => r.issue_date && generated - Date.parse(r.issue_date) <= 30 * 864e5);
  const recentLine = recent.length
    ? `${recent.length} cells issued in the 30 days before this run: ${recent.map((r) => r.cell).join(", ")}.`
    : "No cell was issued in the 30 days before this run.";
  if (s.previous_run == null) {
    out.push(tile("Updated since last run", "First run",
      "Edition and update changes show from the next run. ", recentLine));
  } else {
    const changes = s.updates.slice(0, 4).map((u) =>
      el("li", {}, `${u.cell}: ${u.change}${u.from && u.to && u.from !== u.to ? ` ${u.from} → ${u.to}` : ""}`));
    out.push(tile("Updated since last run", fmt(s.updates.length),
      `Since ${fmtDate(s.previous_run)}. `, recentLine,
      changes.length ? el("ul", {}, changes) : null,
      s.updates.length > 4 ? `…and ${s.updates.length - 4} more.` : null));
  }

  const total = SEVERITIES.reduce((a, k) => a + s.counts[k], 0);
  out.push(tile("Findings", fmt(total),
    SEVERITIES.map((k) => plural(s.counts[k], k === "info" ? "info" : k)).join(" · ")));

  document.getElementById("tiles").replaceChildren(...out);
}

// --------------------------------------------------------------------------- trend

function trend() {
  const runs = [...DATA.history].sort((a, b) => Date.parse(a.run) - Date.parse(b.run));
  const panels = SEVERITIES.map((sev) => el("div", { class: "panel" }, el("h3", {}, SEV_LABEL[sev])));
  document.getElementById("trend").replaceChildren(...panels); // in the page first, to measure
  for (const [i, sev] of SEVERITIES.entries()) {
    const panel = panels[i];
    panel.append(lineChart(panel.clientWidth, runs, sev));
    if (runs.length === 1) panel.append(el("div", { class: "first" }, "First run: the line builds up weekly."));
  }

  const table = el("table", {},
    el("thead", {}, el("tr", {},
      ["Run", "Gate", "Errors", "Warnings", "Info", "Cells checked", "Updated"].map((h, i) =>
        el("th", { class: i > 1 ? "num" : null }, h)))),
    el("tbody", {}, [...runs].reverse().map((r) => el("tr", {},
      el("td", {}, fmtDate(r.run, true)), el("td", {}, r.gate),
      [r.error, r.warning, r.info, r.cells_checked, r.updated].map((v) => el("td", { class: "num" }, fmt(v ?? 0)))))));
  document.getElementById("trend-table").replaceChildren(el("div", { class: "table-wrap" }, table));
}

function lineChart(width, runs, key) {
  const W = Math.max(220, width);
  const H = 132;
  const m = { l: 36, r: 36, t: 12, b: 24 };
  const colour = sevColour(key);
  const values = runs.map((r) => r[key] ?? 0);
  const yMax = niceMax(Math.max(1, ...values));
  const t = runs.map((r) => Date.parse(r.run));
  const span = t[t.length - 1] - t[0];
  const x = (i) => (span ? m.l + ((t[i] - t[0]) / span) * (W - m.l - m.r) : (m.l + W - m.r) / 2);
  const y = (v) => H - m.b - (v / yMax) * (H - m.t - m.b);
  const last = values.length - 1;
  const chart = svg("svg", {
    class: "chart", viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": `${SEV_LABEL[key]}: ${fmt(values[last])} in the latest run, over ${runs.length} runs.`,
  });

  for (const v of Number.isInteger(yMax / 2) ? [0, yMax / 2, yMax] : [0, yMax]) { // counts: whole ticks
    chart.append(
      svg("line", { class: v === 0 ? "axis" : "grid", x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }),
      svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end" }, fmt(v)));
  }
  const short = (i) => new Date(t[i]).toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
  if (span) {
    chart.append(svg("text", { x: x(0), y: H - 6, "text-anchor": "start" }, short(0)),
      svg("text", { x: x(last), y: H - 6, "text-anchor": "end" }, short(last)));
  } else {
    chart.append(svg("text", { x: x(0), y: H - 6, "text-anchor": "middle" }, short(0)));
  }

  if (runs.length > 1) {
    const d = values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
    chart.append(svg("path", { d, fill: "none", stroke: colour, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  }
  chart.append(
    svg("circle", { cx: x(last), cy: y(values[last]), r: 4, fill: colour, stroke: css("--surface"), "stroke-width": 2 }),
    svg("text", { class: "value", x: x(last) + 9, y: y(values[last]) + 4 }, fmt(values[last])));

  // crosshair: snaps to the nearest run
  const cross = svg("line", { class: "crosshair", y1: m.t, y2: H - m.b, visibility: "hidden" });
  const focus = svg("circle", { r: 4, fill: colour, stroke: css("--surface"), "stroke-width": 2, visibility: "hidden" });
  const hit = svg("rect", { x: m.l - 12, y: 0, width: W - m.l - m.r + 24, height: H, fill: "transparent" });
  chart.append(cross, focus, hit);
  const pick = (clientX) => {
    const box = chart.getBoundingClientRect();
    const px = ((clientX - box.left) / box.width) * W;
    let best = 0;
    for (let i = 1; i < t.length; i++) if (Math.abs(x(i) - px) < Math.abs(x(best) - px)) best = i;
    return best;
  };
  hit.addEventListener("pointermove", (e) => {
    const i = pick(e.clientX);
    for (const a of ["x1", "x2"]) cross.setAttribute(a, x(i));
    focus.setAttribute("cx", x(i));
    focus.setAttribute("cy", y(values[i]));
    cross.setAttribute("visibility", "visible");
    focus.setAttribute("visibility", "visible");
    showTip(e.clientX, e.clientY, [tipRow(fmt(values[i]), noun(values[i], key), colour),
      el("div", { class: "muted" }, fmtDate(runs[i].run, true))]);
  });
  hit.addEventListener("pointerleave", () => {
    cross.setAttribute("visibility", "hidden");
    focus.setAttribute("visibility", "hidden");
    hideTip();
  });
  return chart;
}

// --------------------------------------------------------------------------- filters

function filters() {
  const bands = [...new Set(DATA.summary.cell_rows.map((r) => r.band))].sort();
  const options = ["all", ...bands];
  const buttons = options.map((b) => el("button", {
    type: "button", "aria-pressed": String(b === state.band),
    onclick: () => {
      state.band = b;
      buttons.forEach((btn, i) => btn.setAttribute("aria-pressed", String(options[i] === b)));
      render(true);
    },
  }, b === "all" ? "All" : `${b} ${bandName(b)}`));
  document.getElementById("band-filter").replaceChildren(...buttons);

  document.getElementById("severity-filter").replaceChildren(...SEVERITIES.map((sev) =>
    el("label", {},
      el("input", {
        type: "checkbox", checked: state.show[sev],
        onchange: (e) => { state.show[sev] = e.target.checked; render(false); },
      }),
      el("span", { class: "dot", style: `background:${sevColour(sev)}` }),
      SEV_LABEL[sev])));
}

// --------------------------------------------------------------------------- map

function isDark() {
  const forced = document.documentElement.dataset.theme;
  return forced ? forced === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function initMap() {
  map = L.map("map", { preferCanvas: true, zoomSnap: 0.25, scrollWheelZoom: true });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    className: "basemap", // desaturated (and inverted in dark mode) in style.css
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
      + ' · Chart data: NOAA',
  }).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);
  renderer = L.canvas({ tolerance: 8 }); // hit area bigger than the small markers

  const swatch = (cls, colour) => el("span", { class: `swatch ${cls}`, style: `border-color:${colour};background:${cls ? "transparent" : colour}` });
  document.getElementById("map-legend").replaceChildren(
    el("span", {}, swatch("outline", css("--error")), "FAIL cell"),
    el("span", {}, swatch("outline", css("--warning")), "WARN cell"),
    el("span", {}, swatch("outline", css("--pass-line")), "PASS cell"),
    ...SEVERITIES.map((s) => el("span", {}, el("span", { class: "dot", style: `background:${sevColour(s)}` }), `${s} finding`)),
    DATA.s102.features.length ? el("span", {}, swatch("", css("--shoal")), "S-102 shallower than chart (C8)") : null);
}

function cellStyle(feature) {
  const r = feature.properties.result;
  if (r === "PASS") return { renderer, color: css("--pass-line"), weight: 1, opacity: 0.9, fill: true, fillOpacity: 0 };
  const colour = r === "FAIL" ? css("--error") : css("--warning");
  return { renderer, color: colour, weight: r === "FAIL" ? 2.5 : 2, opacity: 1, fillColor: colour, fillOpacity: 0.1 };
}

function dl(pairs) {
  return el("dl", {}, pairs.filter(([, v]) => v != null && v !== "").map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
}

function cellPopup(p) {
  const counts = SEVERITIES.map((s) => plural(p[s], s)).join(", ");
  return el("div", { class: "popup" },
    el("h3", {}, p.cell, " ", resultBadge(p.result)),
    p.title ? el("div", {}, p.title) : null,
    dl([
      ["Usage band", `${p.band} ${bandName(p.band)}`],
      ["Edition", p.edition != null ? `${p.edition}.${p.update ?? 0}` : "—"],
      ["Issued", p.issue_date],
      ["Status", p.status],
      ["Findings", counts],
    ]),
    p.updated ? el("p", {}, "Updated since the last run.") : null);
}

function findingPopup(p) {
  const ref = p.feature_ref && p.object_class !== "DSID" ? ` · LNAM ${p.feature_ref}` : "";
  return el("div", { class: "popup" },
    el("h3", {}, `${p.check_id} ${DATA.summary.checks[p.check_id] || ""}`),
    severityBadge(p.severity),
    dl([["Cell", p.cell], ["Object", `${p.object_class || ""}${ref}`], ["Position", p.position]]),
    el("p", {}, p.message));
}

function renderMap(fit) {
  if (cellLayer) cellLayer.remove();
  if (findingLayer) findingLayer.remove();
  if (shoalLayer) shoalLayer.remove();
  layerOf.clear();
  const cells = DATA.coverage.features
    .filter((f) => f.geometry && bandOk(f.properties.band))
    .sort((a, b) => a.properties.band - b.properties.band); // most detailed band drawn last, on top
  cellLayer = L.geoJSON({ type: "FeatureCollection", features: cells }, {
    style: cellStyle,
    onEachFeature: (f, layer) => layer.bindPopup(() => cellPopup(f.properties)),
  }).addTo(map);

  // C8 shoal areas: between the cells and the finding markers
  const shoals = DATA.s102.features.filter((f) =>
    f.geometry && bandOk(f.properties.band) && state.show[f.properties.severity]);
  shoalLayer = L.geoJSON({ type: "FeatureCollection", features: shoals }, {
    style: () => ({ renderer, color: css("--shoal"), weight: 1.5, opacity: 1, fillColor: css("--shoal"), fillOpacity: 0.35 }),
    onEachFeature: (f, layer) => layer.bindPopup(() => findingPopup(f.properties)),
  }).addTo(map);

  const points = filteredFindings()
    .filter((f) => f.geometry)
    .sort((a, b) => SEV_RANK[b.properties.severity] - SEV_RANK[a.properties.severity]); // errors on top
  const radius = { error: 7, warning: 6, info: 3.5 };
  findingLayer = L.geoJSON({ type: "FeatureCollection", features: points }, {
    pointToLayer: (f, latlng) => L.circleMarker(latlng, {
      renderer, radius: radius[f.properties.severity], fillColor: sevColour(f.properties.severity),
      fillOpacity: 1, color: css("--surface"), weight: 2,
    }),
    onEachFeature: (f, layer) => {
      layerOf.set(f, layer);
      layer.bindPopup(() => findingPopup(f.properties));
    },
  }).addTo(map);

  if (fit) {
    const bands = cells.map((f) => f.properties.band);
    const target = state.band === "all" ? Math.max(...bands) : state.band;
    const focus = L.geoJSON({ type: "FeatureCollection", features: cells.filter((f) => f.properties.band === target) });
    if (focus.getLayers().length) map.fitBounds(focus.getBounds(), { padding: [12, 12] });
  }
}

function focusCell(cell) {
  cellLayer.eachLayer((layer) => {
    if (layer.feature.properties.cell !== cell) return;
    document.getElementById("map").scrollIntoView({ behavior: "smooth", block: "center" });
    map.fitBounds(layer.getBounds(), { padding: [24, 24], maxZoom: 13 });
    layer.openPopup(layer.getBounds().getCenter());
  });
}

function focusFinding(feature) {
  const layer = layerOf.get(feature);
  if (!layer) return;
  document.getElementById("map").scrollIntoView({ behavior: "smooth", block: "center" });
  map.setView(layer.getLatLng(), Math.max(map.getZoom(), 13));
  layer.openPopup();
}

// --------------------------------------------------------------------------- per-check bars

function checksChart() {
  const shown = SEVERITIES.filter((s) => state.show[s]);
  const rows = Object.entries(DATA.summary.checks).map(([id, title]) => ({ id, title, n: { error: 0, warning: 0, info: 0 } }));
  const byId = Object.fromEntries(rows.map((r) => [r.id, r]));
  for (const f of filteredFindings({ severity: false })) {
    const row = byId[f.properties.check_id];
    if (row) row.n[f.properties.severity] += 1;
  }
  const totals = rows.map((r) => shown.reduce((a, s) => a + r.n[s], 0));
  const box = document.getElementById("checks-chart");
  const W = Math.max(260, box.clientWidth);
  const rowH = 46;
  const barH = 14;
  const valueW = 48;
  const max = Math.max(1, ...totals);
  const scale = (W - valueW - 8) / max;
  const H = rows.length * rowH;
  const chart = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": `Findings per check: ${rows.map((r, i) => `${r.id} ${totals[i]}`).join(", ")}.` });

  rows.forEach((r, i) => {
    const y0 = i * rowH;
    const by = y0 + 22;
    chart.append(svg("text", { class: "primary", x: 0, y: y0 + 14 }, `${r.id} ${r.title}`));
    let x = 1;
    const segs = shown.filter((s) => r.n[s] > 0);
    segs.forEach((s, j) => {
      if (j) x += 2; // surface gap between segments
      const w = Math.max(3, r.n[s] * scale);
      const last = j === segs.length - 1;
      const rr = last ? Math.min(4, w / 2) : 0;
      const d = `M${x},${by}h${w - rr}${rr ? `a${rr},${rr} 0 0 1 ${rr},${rr}v${barH - 2 * rr}a${rr},${rr} 0 0 1 ${-rr},${rr}` : `v${barH}`}h${-(w - rr)}z`;
      const seg = svg("path", { class: "seg", d, fill: sevColour(s), "aria-label": `${r.id}: ${plural(r.n[s], s)}` });
      hoverable(seg, () => [tipRow(fmt(r.n[s]), noun(r.n[s], s), sevColour(s)), el("div", { class: "muted" }, `${r.id} ${r.title}`)]);
      chart.append(seg);
      x += w;
    });
    chart.append(svg("text", { class: "value", x: x + 6, y: by + barH - 2 }, fmt(totals[i])));
  });
  chart.append(svg("line", { class: "axis", x1: 0.5, x2: 0.5, y1: 18, y2: H - 6 }));
  box.replaceChildren(chart);

  document.getElementById("checks-legend").replaceChildren(...shown.map((s) =>
    el("span", {}, el("span", { class: "swatch", style: `background:${sevColour(s)}` }), s)));
  const scope = state.band === "all" ? "all usage bands" : `usage band ${state.band} ${bandName(state.band)}`;
  document.getElementById("checks-note").textContent =
    `${shown.length ? shown.map((s) => SEV_LABEL[s].toLowerCase()).join(", ") : "no severities"} in ${scope}.`;

  document.getElementById("checks-table").replaceChildren(el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, el("th", {}, "Check"), el("th", {}, "Title"),
      SEVERITIES.map((s) => el("th", { class: "num" }, SEV_LABEL[s])))),
    el("tbody", {}, rows.map((r) => el("tr", {}, el("td", {}, r.id), el("td", {}, r.title),
      SEVERITIES.map((s) => el("td", { class: "num" }, fmt(r.n[s])))))))));
}

// --------------------------------------------------------------------------- S-102 (C8)

const pct = (v, digits = 1) => (v == null ? "—" : `${v.toFixed(digits)}%`);
const signed = (v) => (v == null ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(2)}`);

function s102Tip(r) {
  if (!r.compared) return [el("strong", {}, r.cell), el("div", { class: "muted" }, r.note || "not compared")];
  return [
    el("div", {}, el("strong", {}, r.cell), " ", el("span", { class: "muted" }, `S-102 issued ${r.issue_date || "?"}`)),
    tipRow(pct(r.within_pct), "within the charted range"),
    tipRow(pct(r.shoaler_pct, 2), "S-102 shallower", css("--shoal")),
    tipRow(pct(r.deeper_pct), "S-102 deeper", css("--deep")),
    el("div", { class: "muted" }, `${plural(r.shoal_areas, "shoal area")} (${r.shoal_km2} km²) · soundings Δ ${signed(r.sounding_median_diff_m)} m`),
  ];
}

function s102Chart(rows) {
  const box = document.getElementById("s102-chart");
  if (!rows.length) {
    box.replaceChildren(el("p", { class: "empty" }, "No S-102 comparison in this usage band."));
    return;
  }
  const W = Math.max(300, box.clientWidth);
  const labelW = 84;
  const valueW = 64;
  const headH = 22;
  const rowH = 24;
  const barH = 12;
  const compared = rows.filter((r) => r.compared);
  // One scale for both arms; the zero line sits where the two maxima meet.
  const top = (v) => (v >= 1 ? Math.ceil(v) : Math.ceil(v * 10) / 10); // whole percents
  const maxS = top(Math.max(0.1, ...compared.map((r) => r.shoaler_pct || 0)));
  const maxD = top(Math.max(0.1, ...compared.map((r) => r.deeper_pct || 0)));
  const scale = (W - labelW - valueW) / (maxS + maxD);
  const x0 = labelW + maxS * scale;
  const H = headH + rows.length * rowH + 20;
  const chart = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": `Share of S-102 grid cells shallower and deeper than the chart, per cell: ${compared.map((r) => `${r.cell} ${pct(r.shoaler_pct, 2)} shallower, ${pct(r.deeper_pct)} deeper`).join("; ")}.` });

  chart.append(
    svg("text", { x: x0 - 8, y: 12, "text-anchor": "end" }, "← S-102 shallower"),
    svg("text", { x: x0 + 8, y: 12 }, "S-102 deeper →"),
    svg("text", { x: W, y: 12, "text-anchor": "end" }, "within"));

  rows.forEach((r, i) => {
    const y0 = headH + i * rowH;
    const by = y0 + (rowH - barH) / 2;
    const hit = svg("rect", { class: "row-hit", x: 0, y: y0, width: W, height: rowH, rx: 4 });
    hoverable(hit, () => s102Tip(r));
    hit.addEventListener("click", () => focusCell(r.cell));
    chart.append(hit, svg("text", { class: "primary", x: 0, y: by + barH - 1 }, r.cell));
    if (!r.compared) {
      chart.append(svg("text", { x: x0 + 8, y: by + barH - 1 }, "not compared"));
      return;
    }
    const ws = r.shoaler_pct > 0 ? Math.max(2, r.shoaler_pct * scale) : 0;
    const wd = r.deeper_pct > 0 ? Math.max(2, r.deeper_pct * scale) : 0;
    if (ws) { // rounded data end on the left, anchored at the zero line
      const rr = Math.min(4, ws / 2);
      chart.append(svg("path", { class: "seg", fill: css("--shoal"), "pointer-events": "none",
        d: `M${x0 - 1},${by}h${-(ws - rr)}a${rr},${rr} 0 0 0 ${-rr},${rr}v${barH - 2 * rr}a${rr},${rr} 0 0 0 ${rr},${rr}h${ws - rr}z` }));
    }
    if (wd) { // rounded data end on the right
      const rr = Math.min(4, wd / 2);
      chart.append(svg("path", { class: "seg", fill: css("--deep"), "pointer-events": "none",
        d: `M${x0 + 1},${by}h${wd - rr}a${rr},${rr} 0 0 1 ${rr},${rr}v${barH - 2 * rr}a${rr},${rr} 0 0 1 ${-rr},${rr}h${-(wd - rr)}z` }));
    }
    chart.append(svg("text", { x: W, y: by + barH - 1, "text-anchor": "end" }, pct(r.within_pct)));
  });

  const yAxis = H - 16;
  chart.append(
    svg("line", { class: "axis", x1: Math.round(x0) + 0.5, x2: Math.round(x0) + 0.5, y1: headH - 2, y2: yAxis }),
    svg("text", { x: labelW, y: H - 2 }, `${maxS}%`),
    svg("text", { x: x0, y: H - 2, "text-anchor": "middle" }, "0"),
    svg("text", { x: x0 + maxD * scale, y: H - 2, "text-anchor": "end" }, `${maxD}%`));
  box.replaceChildren(chart);
}

function s102Section() {
  const s = DATA.summary.s102;
  const card = document.getElementById("s102-card");
  card.hidden = !s;
  if (!s) return;
  const rows = s.cells.filter((r) => bandOk(r.band)).sort((a, b) =>
    (b.shoaler_pct ?? -1) - (a.shoaler_pct ?? -1) || (b.deeper_pct ?? -1) - (a.deeper_pct ?? -1)
    || a.cell.localeCompare(b.cell));
  const ha = s.min_area_m2 / 10000;
  document.getElementById("s102-note").textContent =
    "Each cell against the NOAA S-102 bathymetry tile of the same name (test and evaluation data, not for navigation): "
    + "the share of S-102 grid cells whose depth falls outside the charted depth area's range (DRVAL1 to DRVAL2) "
    + `by more than ${s.tolerance_m} m plus the grid cell's own uncertainty. Shallower than the chart is the case that matters; `
    + "deeper is expected, since charts are shoal-biased. "
    + `Areas of at least ${fmt(ha)} ha where S-102 is shallower are C8 findings and are drawn on the map. Click a row to find the cell.`;
  document.getElementById("s102-legend").replaceChildren(
    el("span", {}, el("span", { class: "swatch", style: `background:${css("--shoal")}` }), "S-102 shallower than chart"),
    el("span", {}, el("span", { class: "swatch", style: `background:${css("--deep")}` }), "S-102 deeper than chart"));
  s102Chart(rows);

  const trs = rows.map((r) => el("tr", {},
    el("td", {}, el("button", { class: "linkish mono", type: "button", onclick: () => focusCell(r.cell) }, r.cell)),
    el("td", { class: "mono" }, r.tile || ""),
    el("td", {}, r.issue_date || "—"),
    el("td", { class: "num" }, r.pixel_m ?? "—"),
    el("td", { class: "num" }, pct(r.within_pct)),
    el("td", { class: "num" }, pct(r.shoaler_pct, 2)),
    el("td", { class: "num" }, pct(r.deeper_pct)),
    el("td", { class: "num" }, r.compared ? `${fmt(r.shoal_areas)} (${r.shoal_km2} km²)` : "—"),
    el("td", { class: "num" }, fmt(r.soundings ?? 0)),
    el("td", { class: "num" }, signed(r.sounding_median_diff_m)),
    el("td", {}, r.note || "")));
  document.getElementById("s102-table").replaceChildren(trs.length
    ? table(["Cell", "S-102 tile", "Issued", "Grid m", "Within", "Shallower", "Deeper", "Shoal areas", "Soundings", "Soundings Δ m", "Note"],
      trs, [3, 4, 5, 6, 7, 8, 9])
    : el("p", { class: "empty" }, "No S-102 comparison in this usage band."));
}

// --------------------------------------------------------------------------- tables

function table(headers, rows, numeric = []) {
  return el("table", {},
    el("thead", {}, el("tr", {}, headers.map((h, i) => el("th", { class: numeric.includes(i) ? "num" : null }, h)))),
    el("tbody", {}, rows));
}

function cellsTable() {
  const updated = new Set(DATA.summary.updates.map((u) => u.cell));
  const hasGeom = new Set(DATA.coverage.features.filter((f) => f.geometry).map((f) => f.properties.cell));
  const rows = DATA.summary.cell_rows.filter((r) => bandOk(r.band)).map((r) => el("tr", {},
    el("td", {},
      hasGeom.has(r.cell)
        ? el("button", { class: "linkish mono", type: "button", onclick: () => focusCell(r.cell) }, r.cell)
        : el("span", { class: "mono" }, r.cell),
      updated.has(r.cell) ? el("span", { class: "badge" }, "updated") : null,
      !r.read ? el("span", { class: "badge" }, r.status || "not read") : null),
    el("td", {}, r.title || ""),
    el("td", { class: "num" }, r.band),
    el("td", { class: "num" }, r.edition != null ? `${r.edition}.${r.update ?? 0}` : "—"),
    el("td", {}, r.issue_date || "—"),
    el("td", {}, resultBadge(r.result)),
    el("td", { class: "num" }, fmt(r.error)),
    el("td", { class: "num" }, fmt(r.warning)),
    el("td", { class: "num" }, fmt(r.info))));
  document.getElementById("cells-table").replaceChildren(rows.length
    ? table(["Cell", "Title", "Band", "Edition", "Issued", "Result", "Errors", "Warnings", "Info"], rows, [2, 3, 6, 7, 8])
    : el("p", { class: "empty" }, "No cells in this usage band."));
}

function findingsTable() {
  const all = filteredFindings().sort((a, b) =>
    SEV_RANK[a.properties.severity] - SEV_RANK[b.properties.severity]
    || a.properties.check_id.localeCompare(b.properties.check_id)
    || String(a.properties.cell).localeCompare(String(b.properties.cell)));
  const shown = all.slice(0, MAX_ROWS);
  const rows = shown.map((f) => {
    const p = f.properties;
    const ref = p.feature_ref && p.object_class !== "DSID" ? p.feature_ref : "";
    return el("tr", {
      class: f.geometry ? "clickable" : null,
      onclick: f.geometry ? () => focusFinding(f) : null,
    },
    el("td", {}, severityBadge(p.severity)),
    el("td", {}, p.check_id),
    el("td", { class: "mono" }, p.cell || ""),
    el("td", {}, p.object_class || "", ref ? [" ", el("span", { class: "mono" }, ref)] : null),
    el("td", { class: "mono" }, p.position),
    el("td", {}, p.message));
  });
  document.getElementById("findings-note").textContent = all.length > MAX_ROWS
    ? `Showing the first ${MAX_ROWS} of ${fmt(all.length)}, errors first. All of them are in data/findings.geojson. Click a row to find it on the map.`
    : `${plural(all.length, "finding")}, errors first. Click a row to find it on the map.`;
  document.getElementById("findings-table").replaceChildren(rows.length
    ? table(["Severity", "Check", "Cell", "Object", "Position", "Message"], rows)
    : el("p", { class: "empty" }, "No findings with the current filters."));
}

function bandsTable() {
  const rows = DATA.summary.bands.filter((b) => bandOk(b.band)).map((b) => el("tr", {},
    el("td", { class: "num" }, b.band), el("td", {}, b.name), el("td", { class: "num" }, b.cells),
    el("td", { class: "num" }, b.coverage_km2.toLocaleString("en-US", { maximumFractionDigits: 1 })),
    el("td", { class: "num" }, b.overlap_km2.toLocaleString("en-US", { maximumFractionDigits: 3 }))));
  document.getElementById("bands-table").replaceChildren(rows.length
    ? table(["Band", "Name", "Cells", "Covered km²", "Overlap km²"], rows, [0, 2, 3, 4])
    : el("p", { class: "empty" }, "No coverage in this usage band."));
}

function footer() {
  const s = DATA.summary;
  const files = ["summary.json", "coverage.geojson", "findings.geojson", "history.json"];
  if (DATA.s102.features.length) files.push("s102.geojson");
  document.getElementById("footer-links").replaceChildren(
    "Data: ", files.map((f, i) => [i ? " · " : "", el("a", { href: `data/${f}` }, f)]),
    ` · generated by enc-qc ${s.enc_qc_version}`,
    s.repository ? [" · ", el("a", { href: s.repository }, "source and method")] : null);
}

// --------------------------------------------------------------------------- main

function render(fit) {
  renderMap(fit);
  checksChart();
  s102Section();
  cellsTable();
  findingsTable();
  bandsTable();
}

async function load() {
  const get = (name) => fetch(`data/${name}`, { cache: "no-cache" }).then((r) => {
    if (!r.ok) throw new Error(`data/${name}: HTTP ${r.status}`);
    return r.json();
  });
  const empty = { type: "FeatureCollection", features: [] };
  try {
    const [summary, coverage, findings, history, s102] = await Promise.all([
      ...["summary.json", "coverage.geojson", "findings.geojson", "history.json"].map(get),
      get("s102.geojson").catch(() => empty), // optional S-102 step
    ]);
    DATA = { summary, coverage, findings, history, s102 };
  } catch (err) {
    document.getElementById("subtitle").textContent =
      `No data to show (${err.message}). Run \`enc-qc export-web\`, then serve the site folder, e.g. python -m http.server -d site.`;
    return;
  }
  header();
  tiles();
  trend();
  filters();
  initMap();
  render(true);
  footer();
  let timer = null;
  window.addEventListener("resize", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { trend(); checksChart(); s102Section(); }, 150);
  });
}

load();
