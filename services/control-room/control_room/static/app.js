// PMIMS Control Room - renders /api/state every few seconds. Plain DOM, no framework, no
// network access beyond this server (works offline at a venue). Text from the API is always
// inserted with textContent, never as HTML.
"use strict";

const STATE_EVERY_MS = 3000;
const HISTORY_EVERY_MS = 15000;
const STATUS_WORDS = { healthy: "Healthy", at_risk: "At risk", failing: "Failed", unknown: "No data" };
const SCENARIO_ICONS = { disk_fill: "💾", memory_leak: "🧠", cpu_spike: "🔥", service_crash: "💥" };
const SCENARIO_WHAT = {
  disk_fill: "A runaway log file slowly fills the disk.",
  memory_leak: "The app keeps eating memory and never gives it back.",
  cpu_spike: "A heavy job pushes the processor towards 100 %.",
  service_crash: "The app slowly gets slower and more error-prone, then stops.",
};

const $ = (sel, root = document) => root.querySelector(sel);
const instruments = new Map(); // host id -> article element
let history = {};
let seenEvents = new Set();
let selectedTarget = "target-1";
let demoOptions = null;

function pct(v) { return v == null ? "--" : Math.round(v * 100); }
function clock(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
}
function minutesText(min) {
  if (min < 1) return "under a minute";
  if (min < 90) return `${Math.round(min)} min`;
  return `${(min / 60).toFixed(1)} hours`;
}

async function getJSON(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    let detail = `${res.status}`;
    try { detail = (await res.json()).detail || detail; } catch (_) { /* not JSON */ }
    throw new Error(detail);
  }
  return res.json();
}

// ---------- server instruments ----------
function instrumentFor(host) {
  if (instruments.has(host.id)) return instruments.get(host.id);
  const node = $("#server-template").content.firstElementChild.cloneNode(true);
  node.dataset.host = host.id;
  $(".instrument__name", node).textContent = host.name;
  for (const p of node.querySelectorAll(".dial path")) p.setAttribute("pathLength", "100");
  $("#servers").appendChild(node);
  instruments.set(host.id, node);
  return node;
}

function renderInstrument(h) {
  const el = instrumentFor(h);
  el.dataset.status = h.status;
  $(".instrument__word", el).textContent = STATUS_WORDS[h.status] || h.status;
  $(".instrument__reason", el).textContent = h.reason;

  const risk = h.risk == null ? 0 : Math.max(0, Math.min(1, h.risk));
  $(".dial__value", el).style.strokeDasharray = `${(risk * 100).toFixed(1)} 100`;
  $(".dial__pct", el).textContent = pct(h.risk);
  $(".dial", el).setAttribute("aria-label", `${pct(h.risk)} percent chance of failure in the next 30 minutes`);

  // countdown: the soonest resource to run out (disk or memory), if within a day
  const cd = $(".countdown", el);
  const options = [["Disk", h.tte_disk_min], ["Memory", h.tte_memory_min]].filter(([, m]) => m != null);
  options.sort((a, b) => a[1] - b[1]);
  cd.className = "countdown";
  if (h.status === "failing") {
    cd.classList.add("countdown--warn");
    $(".countdown__what", cd).textContent = "Right now";
    $(".countdown__time", cd).textContent = h.reason;
  } else if (options.length) {
    const [what, min] = options[0];
    cd.classList.add(min < 60 ? "countdown--warn" : "countdown--calm");
    $(".countdown__what", cd).textContent = `${what} full in`;
    $(".countdown__time", cd).textContent = minutesText(min);
  } else {
    cd.classList.add("countdown--calm");
    $(".countdown__what", cd).textContent = "Forecast";
    $(".countdown__time", cd).textContent = "Nothing is running out";
  }

  const likely = $(".likely", el);
  likely.replaceChildren();
  if (h.likely_text && (h.risk || 0) >= 0.3) {
    likely.append("Most likely problem: ");
    const b = document.createElement("strong");
    b.textContent = h.likely_text;
    likely.append(b);
  }

  for (const key of ["cpu", "memory", "disk"]) {
    const g = el.querySelector(`.gauge[data-key="${key}"]`);
    const v = h[key];
    $(".gauge__bar span", g).style.width = `${v == null ? 0 : Math.min(100, v * 100)}%`;
    $(".gauge__val", g).textContent = v == null ? "--" : `${Math.round(v * 100)}%`;
    g.classList.toggle("gauge--high", v != null && v >= 0.8 && v < 0.95);
    g.classList.toggle("gauge--critical", v != null && v >= 0.95);
  }

  const chip = $(".fixchip", el);
  chip.hidden = !h.last_fix;
  if (h.last_fix) {
    const ago = Math.max(0, Math.round((Date.now() / 1000 - h.last_fix.ts) / 60));
    const when = ago < 1 ? "just now" : `${ago} min ago`;
    chip.classList.toggle("fixchip--test", !h.last_fix.live);
    $(".fixchip__text", chip).textContent = h.last_fix.live
      ? `Auto-fix ${when}: ${h.last_fix.text}`
      : `Auto-fix ${when} (test mode, nothing changed): would have ${h.last_fix.text}`;
  }

  const app = h.app_up === 1 ? `answering ${h.req_rate != null ? h.req_rate.toFixed(1) : "?"} requests/s` : "not answering";
  const fits = h.drift == null ? "" : (h.drift > 4
    ? " The AI was not trained for data like this server's - its warnings are paused here."
    : " The data matches what the AI learnt.");
  $(".instrument__foot", el).textContent = `The app is ${app}.${fits}`;
  renderSpark(el, h.id);
}

function renderSpark(el, hostId) {
  const series = (history.risk || {})[hostId];
  const line = $(".spark__line", el);
  if (!series || series.length < 2) { line.setAttribute("points", ""); return; }
  const t0 = series[0][0], t1 = series[series.length - 1][0] || t0 + 1;
  const points = series.map(([t, v]) => `${((t - t0) / (t1 - t0 || 1)) * 300},${60 - v * 60}`);
  line.setAttribute("points", points.join(" "));
}

// ---------- header, steps, feed, demo ----------
function renderHeader(s) {
  const verdict = $("#verdict");
  verdict.dataset.status = s.system.status;
  $("#verdict-text").textContent = s.system.text;
  const model = s.model.loaded ? `AI model: version ${(s.model.source || "").split("/").pop() || s.model.version}` : "AI model: not loaded";
  $("#chip-model").textContent = model;
  const mode = $("#chip-mode");
  if (!s.remediation.reachable) {
    mode.textContent = "Auto-fix: offline";
    mode.classList.remove("chip--live");
  } else if (s.remediation.dry_run) {
    mode.textContent = "Auto-fix: safe test mode";
    mode.title = "The auto-fix only writes down what it would do; nothing is changed.";
    mode.classList.remove("chip--live");
  } else {
    mode.textContent = "Auto-fix: live";
    mode.title = "The auto-fix really applies its pre-approved fixes.";
    mode.classList.add("chip--live");
  }
}

function renderSteps(stage) {
  for (const li of document.querySelectorAll(".step")) {
    const n = Number(li.dataset.step);
    li.classList.toggle("step--done", n < stage);
    li.classList.toggle("step--now", n === stage);
    li.toggleAttribute("aria-current", n === stage);
  }
}

function renderEvents(events) {
  const list = $("#events");
  $("#events-empty").hidden = events.length > 0;
  const first = seenEvents.size === 0;
  list.replaceChildren();
  for (const e of events) {
    const key = `${e.ts}|${e.text}`;
    const li = document.createElement("li");
    li.className = `event event--${e.level}`;
    if (!first && !seenEvents.has(key)) li.classList.add("event--new");
    seenEvents.add(key);
    const time = document.createElement("span");
    time.className = "event__time";
    time.textContent = clock(e.ts);
    const icon = document.createElement("span");
    icon.className = "event__icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = e.icon;
    const text = document.createElement("span");
    text.className = "event__text";
    text.textContent = e.text;
    li.append(time, icon, text);
    list.append(li);
  }
}

function spanText(seconds) {
  const s = Math.max(0, seconds);
  if (s < 90) return `${Math.round(s)} s`;
  return `${(s / 60).toFixed(1)} min`;
}

function renderIncident(inc, now) {
  const box = $("#incident");
  box.hidden = !inc;
  if (!inc) return;
  box.dataset.outcome = inc.outcome;
  $("#incident-headline").textContent = inc.headline;
  $("#incident-detail").textContent = inc.detail;
  $("#incident-classic").textContent = inc.classic || "";
  const server = inc.host === "target-1" ? "Server 1" : inc.host === "target-2" ? "Server 2" : inc.host;
  const day = new Date(inc.start * 1000).toLocaleDateString([], { day: "numeric", month: "short" });
  $("#incident-meta").textContent = `${server}, started by ${inc.source}, ${day} at ${clock(inc.start)}`;

  const marks = [...inc.milestones];
  if (inc.running) marks.push({ key: "pending", label: "Watching...", ts: now });
  const track = $("#incident-track");
  track.replaceChildren();
  marks.forEach((m, i) => {
    const li = document.createElement("li");
    li.className = `mark mark--${m.key}`;
    const dot = document.createElement("span");
    dot.className = "mark__dot";
    dot.setAttribute("aria-hidden", "true");
    li.append(dot);
    if (i > 0 && m.key !== "pending") {
      const gap = document.createElement("span");
      gap.className = "mark__gap";
      gap.textContent = `+${spanText(m.ts - marks[i - 1].ts)}`;
      li.append(gap);
    }
    const label = document.createElement("span");
    label.className = "mark__label";
    label.textContent = m.label;
    const time = document.createElement("span");
    time.className = "mark__time";
    time.textContent = m.key === "pending" ? "now" : clock(m.ts);
    li.append(label, time);
    track.append(li);
  });
}

const OUTCOME_WORDS = {
  prevented: "Failure prevented",
  failed_warned: "Failed, warned in advance",
  failed: "Failed, no warning",
  no_failure: "No failure",
  running: "In progress",
  unknown: "Record incomplete",
};
const PROBLEM_WORDS = {
  disk_fill: "Disk filling up", memory_leak: "Memory leak", cpu_spike: "CPU overload", service_crash: "App crash",
};

function cell(text, cls) {
  const td = document.createElement("td");
  if (cls) {
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = text;
    td.append(span);
  } else {
    td.textContent = text;
  }
  return td;
}

function renderHistory(list) {
  const box = $("#history");
  box.hidden = !list || list.length === 0;
  if (box.hidden) return;
  const body = $("#history-rows");
  body.replaceChildren();
  for (const inc of list) {
    const tr = document.createElement("tr");
    const when = new Date(inc.start * 1000).toLocaleString([], {
      day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    const server = inc.host === "target-1" ? "Server 1" : inc.host === "target-2" ? "Server 2" : inc.host;
    let warning = "none";
    if (inc.lead_s != null) warning = `${spanText(inc.lead_s)} before the failure`;
    else if (inc.warned_after_s != null) warning = `${spanText(inc.warned_after_s)} after the start`;
    const classic = inc.milestones.find((m) => m.key === "classic");
    const failure = inc.milestones.find((m) => m.key === "failure");
    let old = "never rang";
    if (classic && failure) old = `${spanText(classic.ts - failure.ts)} after the failure`;
    else if (classic) old = "rang";
    tr.append(
      cell(when),
      cell(server),
      cell(PROBLEM_WORDS[inc.scenario] || inc.scenario),
      cell(OUTCOME_WORDS[inc.outcome] || inc.outcome, `badge badge--${inc.outcome}`),
      cell(warning),
      cell(old),
    );
    body.append(tr);
  }
}

let modelVersion = null;
async function refreshModel(version, source) {
  if (!version || version === modelVersion) return;
  modelVersion = version;
  try {
    const { card } = await getJSON("/api/model");
    const box = $("#brain");
    box.hidden = !card;
    if (!card) return;
    const registry = (source || "").split("/").pop();
    const name = registry && registry !== source ? `version ${registry}` : `run ${card.version}`;
    $("#brain-intro").textContent =
      `The AI running now is ${name}, trained on ${card.trained} (run ${card.version}). ` +
      "It learnt from failures we caused on purpose, then was tested on recordings it had never seen.";
    const facts = $("#brain-facts");
    facts.replaceChildren();
    for (const f of card.facts) {
      const row = document.createElement("div");
      const dt = document.createElement("dt");
      dt.textContent = f.value;
      const dd = document.createElement("dd");
      dd.textContent = f.label;
      row.append(dt, dd);
      facts.append(row);
    }
    const list = $("#brain-features");
    list.replaceChildren();
    for (const f of card.features) {
      const li = document.createElement("li");
      li.className = "signal";
      const name = document.createElement("span");
      name.textContent = f.plain;
      name.title = f.name;
      const bar = document.createElement("span");
      bar.className = "signal__bar";
      const fill = document.createElement("span");
      fill.style.width = `${Math.round(f.weight * 100)}%`;
      bar.append(fill);
      li.append(name, bar);
      list.append(li);
    }
    $("#brain-src").textContent = `Source: ${card.source}`;
  } catch (_) {
    modelVersion = null; // try again on the next refresh
  }
}

function renderBanner(demo) {
  const banner = $("#demo-banner");
  const running = Boolean(demo && demo.running);
  banner.hidden = !running;
  if (!running) return;
  const server = demoOptions ? demoOptions.targets[demo.target] : demo.target;
  const minutes = Math.floor(demo.elapsed_s / 60);
  $("#banner-text").textContent =
    `Demo running: ${demo.title.toLowerCase()} on ${server}, minute ${minutes} of ${demo.ramp_minutes}. ` +
    `Watch ${server}'s dial.`;
  $("#banner-bar").style.width = `${Math.round((demo.progress || 0) * 100)}%`;
}

function renderDemo(demo) {
  const running = Boolean(demo && demo.running);
  renderBanner(demo);
  $("#running").hidden = !running;
  for (const b of document.querySelectorAll(".scenario")) b.disabled = running || !demo.enabled;
  if (running) {
    const minutes = Math.floor(demo.elapsed_s / 60);
    $("#running-text").textContent =
      `Simulating ${demo.title.toLowerCase()} on ${demoOptions ? demoOptions.targets[demo.target] : demo.target}: ` +
      `${minutes} of ${demo.ramp_minutes} minutes`;
    const p = Math.round((demo.progress || 0) * 100);
    $("#progress-bar").style.width = `${p}%`;
    $("#progress").setAttribute("aria-valuenow", String(p));
  }
}

function buildDemoControls(opts) {
  demoOptions = opts;
  const targets = $("#targets");
  for (const [id, name] of Object.entries(opts.targets)) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "target";
    b.textContent = name;
    b.setAttribute("aria-pressed", String(id === selectedTarget));
    b.addEventListener("click", () => {
      selectedTarget = id;
      for (const other of targets.querySelectorAll(".target")) other.setAttribute("aria-pressed", String(other === b));
    });
    targets.append(b);
  }
  const box = $("#scenarios");
  for (const [id, title] of Object.entries(opts.scenarios)) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "scenario";
    const icon = document.createElement("span");
    icon.className = "scenario__icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = SCENARIO_ICONS[id] || "🧪";
    const name = document.createElement("span");
    name.className = "scenario__name";
    name.textContent = title;
    const what = document.createElement("span");
    what.className = "scenario__what";
    what.textContent = SCENARIO_WHAT[id] || "";
    b.append(icon, name, what);
    b.addEventListener("click", () => startDemo(id));
    box.append(b);
  }
  if (!opts.enabled) {
    $("#demo-notice").textContent = "Demos are switched off here. They only run on the local lab system.";
  }
}

async function startDemo(scenario) {
  const notice = $("#demo-notice");
  notice.textContent = "";
  try {
    await getJSON("/api/demo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scenario, target: selectedTarget }),
    });
    notice.textContent = `Demo started on ${demoOptions.targets[selectedTarget]}.`;
    refreshState();
  } catch (err) {
    notice.textContent = `Could not start the demo: ${err.message}`;
  }
}

$("#stop").addEventListener("click", async () => {
  try {
    await getJSON("/api/demo/stop", { method: "POST" });
    $("#demo-notice").textContent = "Stopping the demo: the fault is being removed.";
  } catch (err) {
    $("#demo-notice").textContent = `Could not stop the demo: ${err.message}`;
  }
});

// ---------- measured results ----------
function renderResults(r) {
  $("#results-lead").textContent =
    `On real cloud servers the AI warned before all ${r.headline.predicted.split("/")[1].trim()} failures, ` +
    `a median ${r.headline.lead_min} minutes early. ${r.headline.classic_text}.`;
  const rows = $("#lead-rows");
  const maxBefore = Math.max(...r.lead_by_failure.rows.map((x) => x.ai_min));
  const maxAfter = Math.max(1, ...r.lead_by_failure.rows.map((x) => Math.abs(x.classic_min || 0)));
  for (const row of r.lead_by_failure.rows) {
    const div = document.createElement("div");
    div.className = "lead-row";
    const name = document.createElement("span");
    name.className = "lead-row__name";
    name.textContent = row.failure;
    const before = document.createElement("span");
    before.className = "lead-row__before";
    const aiLabel = document.createElement("span");
    aiLabel.className = "bar__label";
    aiLabel.textContent = `${row.ai_min} min early`;
    const aiBar = document.createElement("span");
    aiBar.className = "bar bar--ai";
    aiBar.style.width = "0%";
    before.append(aiLabel, aiBar);
    const line = document.createElement("span");
    line.className = "lead-row__line";
    const after = document.createElement("span");
    after.className = "lead-row__after";
    const clBar = document.createElement("span");
    clBar.className = "bar bar--classic";
    clBar.style.width = "0%";
    const clLabel = document.createElement("span");
    clLabel.className = "bar__label";
    clLabel.textContent = row.classic_min == null ? row.classic_note : `${Math.abs(row.classic_min)} min late`;
    after.append(clBar, clLabel);
    div.append(name, before, line, after);
    rows.append(div);
    // one orchestrated moment: the bars grow from the failure line when the chart appears
    requestAnimationFrame(() => {
      aiBar.style.width = `${(row.ai_min / maxBefore) * 78}%`;
      clBar.style.width = row.classic_min == null ? "0%" : `${(Math.abs(row.classic_min) / maxAfter) * 55}%`;
    });
  }
  $("#lead-src").textContent = `Source: ${r.lead_by_failure.source.split(",")[0]}`;

  const figs = $("#figures");
  for (const c of r.cards) {
    const wrap = document.createElement("div");
    wrap.className = "figure";
    const dt = document.createElement("dt");
    dt.textContent = c.value;
    const dd = document.createElement("dd");
    dd.textContent = c.label;
    wrap.append(dt, dd);
    figs.append(wrap);
  }
  const tests = $("#tests");
  for (const t of r.tests) {
    const li = document.createElement("li");
    const b = document.createElement("strong");
    b.textContent = t.name;
    li.append(b, `: ${t.result}`);
    tests.append(li);
  }
}

// ---------- polling ----------
async function refreshState() {
  try {
    const s = await getJSON("/api/state");
    if (!s.ready) return;
    renderHeader(s);
    for (const h of s.hosts) renderInstrument(h);
    renderSteps(s.stage);
    renderIncident(s.incident, s.time);
    renderHistory(s.history);
    renderEvents(s.events);
    refreshModel(s.model.version, s.model.source);
    renderDemo(s.demo);
    $("#updated").textContent = `Live: updated ${clock(s.time)}`;
  } catch (err) {
    $("#verdict").dataset.status = "unknown";
    $("#verdict-text").textContent = "Cannot reach the Control Room service";
  }
}

async function refreshHistory() {
  try {
    history = await getJSON("/api/history");
    for (const [id, el] of instruments) renderSpark(el, id);
  } catch (_) { /* keep the old chart */ }
}

async function init() {
  try { buildDemoControls(await getJSON("/api/demo/options")); } catch (_) { /* shown via notice */ }
  try { renderResults(await getJSON("/api/results")); } catch (_) { /* section stays empty */ }
  await refreshHistory();
  await refreshState();
  setInterval(refreshState, STATE_EVERY_MS);
  setInterval(refreshHistory, HISTORY_EVERY_MS);
}

init();
