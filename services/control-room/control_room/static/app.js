// PMIMS Mission Control - renders /api/state every few seconds. Plain DOM, no framework, no
// network access beyond this server (works offline at a venue). Text from the API is always
// inserted with textContent, never as HTML.
"use strict";

const STATE_EVERY_MS = 3000;
const HISTORY_EVERY_MS = 15000;
const STATUS_WORDS = { healthy: "Clear", at_risk: "Storm warning", failing: "Down", unknown: "No data" };
// Each test is drawn as the waveform it causes (44 x 26 box): a leak climbs in steps, an
// overload pins the line at the top, a crash drops to the floor, an outage just stops.
const SCENARIO_WAVES = {
  memory_leak: { color: "var(--ch-memory)", d: "M1 22H8V19H15V16H22V12H29V9H36V5H43" },
  cpu_spike: { color: "var(--ch-cpu)", d: "M1 19L4 16L7 20L10 15L13 4L17 6L21 3L25 5L29 3L33 5L37 3L43 4" },
  slow_database: { color: "var(--ch-risk)", d: "M1 20L6 19L11 20L16 18L21 17L26 14L31 12L36 8L40 6L43 4" },
  service_crash: { color: "var(--alarm)", d: "M1 12L4 9L7 14L10 10L13 13L16 9L19 12L20 23H43" },
  web_down: { color: "var(--caution)", d: "M1 12L4 9L7 14L10 10L13 13L16 9L19 12L21 11" },
};
const CHANNELS = ["risk", "cpu", "memory", "disk"];
const WINDOW_S = 1800; // the monitors show the last 30 minutes
const SCENARIO_WHAT = {
  memory_leak: "The API never gives memory back",
  cpu_spike: "A heavy job maxes both processors",
  slow_database: "Heavy queries slow every answer down",
  service_crash: "The API stops, suddenly",
  web_down: "The web server stops; the API keeps running",
};
const OUTCOME_WORDS = {
  prevented: "Failure prevented",
  failed_warned: "Failed, warned in advance",
  failed_fixed: "Sudden failure, auto-repaired",
  failed: "Failed, no warning",
  no_failure: "No failure",
  running: "In progress",
  unknown: "Record incomplete",
};
const PROBLEM_WORDS = {
  disk_fill: "Disk filling up", memory_leak: "Memory leak", cpu_spike: "CPU overload",
  slow_database: "Slow database", service_crash: "API crash", web_down: "Website down",
};

const $ = (sel, root = document) => root.querySelector(sel);
const boards = new Map(); // host id -> article element
const latest = new Map(); // host id -> the newest host state (for the "now" dots)
const countdowns = new Map(); // host id -> {deadline (ms), el}
let history = {};
let seenEvents = new Set();
let suddenScenarios = new Set();
let selectedTarget = "cliens-local"; // the only target the server accepts

const HOST_NAMES = { cliens: "CLIENS website", "cliens-local": "CLIENS test copy" };
const HOST_CODES = { cliens: "LIVE", "cliens-local": "COPY" };
const hostName = (id) => HOST_NAMES[id] || id;
const hostCode = (id) => HOST_CODES[id] || id.toUpperCase();
function pct(v) { return v == null ? "--" : String(Math.round(v * 100)); }
function clock(ts, opts = {}) {
  return new Date(ts * 1000).toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23", ...opts,
  });
}
function mmss(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}
function tplus(seconds) { return `T+${mmss(seconds)}`; }
function spanText(seconds) {
  const s = Math.max(0, seconds);
  return s < 90 ? `${Math.round(s)} s` : `${(s / 60).toFixed(1)} min`;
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

// ---------- server status boards ----------
function boardFor(host) {
  if (boards.has(host.id)) return boards.get(host.id);
  const node = $("#server-template").content.firstElementChild.cloneNode(true);
  node.id = `srv-${host.id}`;
  node.dataset.host = host.id;
  $(".srv__id", node).textContent = hostCode(host.id);
  $(".srv__name", node).textContent = host.name;
  $("#pipeline").before(node); // monitors first in reading order
  boards.set(host.id, node);
  node.style.gridArea = `s${boards.size}`; // s1, s2, s3 in the order the hosts arrive
  $("#panel-live").classList.toggle("live-grid--3", boards.size >= 3);
  return node;
}

function renderBoard(h) {
  const el = boardFor(h);
  el.dataset.status = h.status;
  $(".pill__word", el).textContent = STATUS_WORDS[h.status] || h.status;

  // "Open website": the address comes from the server (http/https only, checked there too)
  const visit = $(".visit", el);
  const url = typeof h.url === "string" && /^https?:\/\//.test(h.url) ? h.url : null;
  visit.hidden = !url;
  if (url && visit.getAttribute("href") !== url) {
    visit.href = url;
    visit.title = `${url} (opens in a new tab)`;
    visit.setAttribute("aria-label", `Open the ${hostName(h.id)} in a new tab`);
  }
  $(".srv__reason", el).textContent = h.reason;

  // A host the AI never learnt (e.g. a newly added website): its risk is not trusted yet,
  // so it is not shown - the same alerts are held back by Alertmanager.
  const learning = h.trained === false;
  el.classList.toggle("srv--learning", learning);
  $(".risk__num", el).textContent = learning ? "--" : pct(h.risk);
  $(".risk", el).setAttribute("aria-label", learning
    ? "No risk shown: the AI is still learning this site"
    : `${pct(h.risk)} percent chance of failure in the next 30 minutes`);

  // forecast: the soonest resource to run out (disk or memory), if within a day
  const options = [["Disk", h.tte_disk_min], ["Memory", h.tte_memory_min]].filter(([, m]) => m != null);
  options.sort((a, b) => a[1] - b[1]);
  const value = $(".clock__value", el);
  value.className = "clock__value";
  countdowns.delete(h.id);
  if (h.status === "failing") {
    $(".clock__label", el).textContent = "Right now:";
    value.classList.add("clock__value--fail");
    value.textContent = h.reason;
  } else if (options.length && options[0][1] < 60) {
    const [what, min] = options[0];
    $(".clock__label", el).textContent = `${what} full in`;
    value.classList.add("clock__value--soon");
    countdowns.set(h.id, { deadline: Date.now() + min * 60000, el: value });
    value.textContent = mmss(min * 60);
  } else if (options.length) {
    const [what, min] = options[0];
    $(".clock__label", el).textContent = `${what} full in`;
    value.textContent = min < 90 ? `${Math.round(min)} min` : `${(min / 60).toFixed(1)} h`;
  } else {
    $(".clock__label", el).textContent = "Forecast:";
    value.classList.add("clock__value--calm");
    value.textContent = "nothing is running out";
  }

  const likely = $(".likely", el);
  likely.replaceChildren();
  if (!learning && h.likely_text && (h.risk || 0) >= 0.3) {
    likely.append("Most likely problem: ");
    const b = document.createElement("strong");
    b.textContent = h.likely_text;
    likely.append(b);
  }

  for (const key of ["cpu", "memory", "disk"]) {
    const row = el.querySelector(`.ch[data-ch="${key}"]`);
    const v = h[key];
    $(".ch__num", row).textContent = v == null ? "--" : String(Math.round(v * 100));
    row.classList.toggle("ch--high", v != null && v >= 0.8 && v < 0.95);
    row.classList.toggle("ch--critical", v != null && v >= 0.95);
  }

  const chip = $(".fixchip", el);
  chip.hidden = !h.last_fix;
  if (h.last_fix) {
    const ago = Math.max(0, Math.round((Date.now() / 1000 - h.last_fix.ts) / 60));
    const when = ago < 1 ? "just now" : `${ago} min ago`;
    chip.classList.toggle("fixchip--test", !h.last_fix.live);
    $(".fixchip__text", chip).textContent = h.last_fix.live
      ? `Auto-fix ${when}: ${h.last_fix.text}`
      : `Auto-fix ${when} (test mode): would have ${h.last_fix.text}`;
  }

  const app = h.app_up === 1
    ? `API answering, ${h.req_rate != null ? h.req_rate.toFixed(1) : "?"} requests/s`
    : "API not answering";
  // A host still being learnt already says so in its reason line; no second warning here.
  const untrained = !learning && h.drift != null && h.drift > 4;
  $(".srv__app", el).textContent = untrained
    ? `${app}. The AI was not trained for this site's data: its warnings are paused here.`
    : app;
  $(".srv__app", el).classList.toggle("srv__app--warn", untrained);
  latest.set(h.id, h);
  renderTraces(el, h.id);
}

// The four waveforms of one monitor: the last 30 minutes, newest at the right edge.
function renderTraces(el, hostId) {
  const h = latest.get(hostId) || {};
  const series = Object.fromEntries(CHANNELS.map((k) => [k, (history[k] || {})[hostId] || []]));
  const t1 = Math.max(Date.now() / 1000 - 60, ...CHANNELS.map((k) => (series[k].length ? series[k].at(-1)[0] : 0)));
  const t0 = t1 - WINDOW_S;
  const learning = h.trained === false;
  for (const key of CHANNELS) {
    const row = el.querySelector(`.ch[data-ch="${key}"]`);
    const pts = series[key]
      .filter(([t]) => t >= t0)
      .map(([t, v]) => [((t - t0) / WINDOW_S) * 300, 100 - Math.max(0, Math.min(1, v)) * 100]);
    const shown = key === "risk" && learning ? [] : pts;
    $(".ch__line", row).setAttribute("points", shown.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" "));
    const area = $(".ch__area", row);
    if (area) {
      area.setAttribute("d", shown.length > 1
        ? `M${shown[0][0].toFixed(1)},100 ${shown.map(([x, y]) => `L${x.toFixed(1)},${y.toFixed(1)}`).join(" ")} L${shown.at(-1)[0].toFixed(1)},100Z`
        : "");
    }
    // the live value as a glowing dot on the right edge (like the newest beat on a monitor)
    const now = $(".ch__now", row);
    const v = key === "risk" && learning ? null : h[key];
    if (v == null) now.removeAttribute("style");
    else now.style.top = `${(1 - Math.max(0, Math.min(1, v))) * 100}%`;
  }
}

function tickCountdowns() {
  for (const { deadline, el } of countdowns.values()) el.textContent = mmss((deadline - Date.now()) / 1000);
}

// ---------- header ----------
function renderHeader(s) {
  $("#verdict").dataset.status = s.system.status;
  $("#verdict-text").textContent = s.system.text;
  const registry = (s.model.source || "").split("/").pop();
  $("#chip-model").textContent = s.model.loaded ? `AI model: version ${registry || s.model.version}` : "AI model: not loaded";
  const mode = $("#chip-mode");
  mode.classList.toggle("chip--live", s.remediation.reachable && !s.remediation.dry_run);
  if (!s.remediation.reachable) mode.textContent = "Auto-fix: offline";
  else if (s.remediation.dry_run && (s.remediation.live_hosts || []).length) {
    // Safe test mode by default; owner-approved hosts (CLIENS_LIVE_HOSTS in .env) get real fixes.
    // the fix service lists the sites by name: show their short codes (LIVE + COPY)
    const idOf = (name) => Object.keys(HOST_NAMES).find((id) => HOST_NAMES[id] === name) || name;
    const live = s.remediation.live_hosts.map((n) => hostCode(idOf(n))).join(" + ");
    mode.classList.add("chip--live");
    mode.textContent = `Auto-fix live on ${live}`;
    mode.title = `Real, pre-approved fixes for ${live}; everything else only writes down what it would do.`;
  } else if (s.remediation.dry_run) {
    mode.textContent = "Auto-fix: safe test mode";
    mode.title = "The auto-fix only writes down what it would do; nothing is changed.";
  } else {
    mode.textContent = "Auto-fix live";
    mode.title = "The auto-fix really applies its pre-approved fixes.";
  }
}

function renderClocks() {
  const now = Date.now() / 1000;
  $("#clock-utc").textContent = clock(now, { timeZone: "UTC" });
  $("#clock-local").textContent = clock(now);
}

function renderSteps(stage) {
  for (const li of document.querySelectorAll(".step")) {
    const n = Number(li.dataset.step);
    li.classList.toggle("step--done", n < stage);
    li.classList.toggle("step--now", n === stage);
    li.toggleAttribute("aria-current", n === stage);
  }
}

// ---------- mission log ----------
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
    const text = document.createElement("span");
    text.textContent = e.text;
    li.append(time, text);
    list.append(li);
  }
}

// ---------- fixes waiting for approval (the live site) ----------
// A real fix on the live website is never applied on its own: it waits here (and Slack is
// told) until someone approves or rejects it, or it expires after 15 minutes.
const deciding = new Set(); // approval ids with a click in flight
function renderApprovals(list) {
  const box = $("#approvals");
  box.hidden = !list.length;
  const ids = new Set(list.map((a) => a.id));
  for (const old of [...box.children]) if (!ids.has(old.dataset.id)) old.remove();
  for (const a of list) {
    let card = box.querySelector(`[data-id="${a.id}"]`);
    if (!card) {
      card = document.createElement("article");
      card.className = "approval";
      card.dataset.id = a.id;
      const title = document.createElement("p");
      title.className = "approval__title";
      const why = document.createElement("p");
      why.className = "approval__why";
      const row = document.createElement("div");
      row.className = "approval__row";
      const left = document.createElement("span");
      left.className = "approval__left";
      const approve = document.createElement("button");
      approve.type = "button";
      approve.className = "approval__yes";
      const reject = document.createElement("button");
      reject.type = "button";
      reject.className = "approval__no";
      reject.textContent = "Reject";
      approve.addEventListener("click", () => decideApproval(a.id, "approve", card));
      reject.addEventListener("click", () => decideApproval(a.id, "reject", card));
      row.append(left, reject, approve);
      card.append(title, why, row);
      box.append(card);
    }
    const ask = a.ask.charAt(0).toUpperCase() + a.ask.slice(1);
    card.querySelector(".approval__title").textContent = `${ask} on the ${a.host_name}?`;
    const sure = a.confidence ? ` (${a.confidence} sure)` : "";
    card.querySelector(".approval__why").textContent = `Why: ${a.why}${sure}. The live website is only changed with your approval.`;
    card.querySelector(".approval__yes").textContent = ask;
    const left = Math.max(0, Math.round(a.expires - Date.now() / 1000));
    card.querySelector(".approval__left").textContent = `Expires in ${mmss(left)}`;
    for (const b of card.querySelectorAll("button")) b.disabled = deciding.has(a.id);
  }
}
async function decideApproval(id, decision, card) {
  if (deciding.has(id)) return;
  deciding.add(id);
  for (const b of card.querySelectorAll("button")) b.disabled = true;
  card.querySelector(".approval__left").textContent = decision === "approve" ? "Applying the fix..." : "Rejecting...";
  try {
    await getJSON(`/api/approvals/${id}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision }),
    });
    card.remove();
    $("#approvals").hidden = !$("#approvals").children.length;
  } catch (err) {
    card.querySelector(".approval__left").textContent = `Could not ${decision}: ${err.message}`;
  } finally {
    deciding.delete(id);
  }
}

// ---------- latest incident (T+ timeline) ----------
function renderIncident(inc, now) {
  const box = $("#incident");
  if (!inc) {
    box.dataset.outcome = "none";
    $("#incident-headline").textContent = "No incident yet";
    $("#incident-detail").textContent = "Start a test in the console to see one.";
    $("#incident-classic").hidden = true;
    $("#incident-meta").textContent = "";
    $("#incident-track").replaceChildren();
    return;
  }
  box.dataset.outcome = inc.outcome;
  $("#incident-headline").textContent = inc.headline;
  $("#incident-detail").textContent = inc.detail;
  $("#incident-classic").hidden = !inc.classic;
  $("#incident-classic").textContent = inc.classic || "";
  const day = new Date(inc.start * 1000).toLocaleDateString([], { day: "numeric", month: "short" });
  $("#incident-meta").textContent = `${hostName(inc.host)}, started by ${inc.source}, ${day} at ${clock(inc.start)}`;

  const marks = [...inc.milestones];
  if (inc.running) marks.push({ key: "pending", label: "Watching", ts: now });
  const track = $("#incident-track");
  track.replaceChildren();
  for (const m of marks) {
    const li = document.createElement("li");
    li.className = `mark mark--${m.key}`;
    const dot = document.createElement("span");
    dot.className = "mark__dot";
    dot.setAttribute("aria-hidden", "true");
    const t = document.createElement("span");
    t.className = "mark__t";
    t.textContent = tplus(m.ts - inc.start);
    const label = document.createElement("span");
    label.className = "mark__label";
    label.textContent = m.label;
    const time = document.createElement("span");
    time.className = "mark__time";
    time.textContent = m.key === "pending" ? "now" : clock(m.ts);
    li.append(dot, t, label, time);
    track.append(li);
  }
}

// ---------- incident history ----------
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

// a weather symbol for each outcome in the incident history (the words stay next to it)
const OUTCOME_ICONS = {
  prevented: '<circle cx="8.5" cy="8" r="3"/><path d="M8.5 2.5v1.2M3 8h1.2M4.6 4.1l.9.9M12.4 4.1l-.9.9"/><path d="M9 19h8.5a3.5 3.5 0 0 0 .3-7 5 5 0 0 0-9.6 1.2A2.9 2.9 0 0 0 9 19z"/>',
  failed_warned: '<path d="M7 15h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 15z"/><path d="M9 18l-1 2.5M13 18l-1 2.5M17 18l-1 2.5"/>',
  failed_fixed: '<path d="M7 14h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 14z"/><path d="M12.5 13.5 10 18h3l-2 4"/>',
  failed: '<path d="M7 14h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 14z"/><path d="M12.5 13.5 10 18h3l-2 4"/>',
  no_failure: '<circle cx="12" cy="12" r="4.5"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6"/>',
  running: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4"/><path d="M12 12l6-5"/>',
};
function outcomeCell(outcome) {
  const td = cell(OUTCOME_WORDS[outcome] || outcome, `badge badge--${outcome}`);
  if (OUTCOME_ICONS[outcome]) td.firstChild.insertAdjacentHTML("afterbegin", `<svg class="badge__icon" viewBox="0 0 24 24" aria-hidden="true">${OUTCOME_ICONS[outcome]}</svg>`);
  return td;
}

function renderHistory(list) {
  const body = $("#history-rows");
  body.replaceChildren();
  $("#history-empty").hidden = Boolean(list && list.length);
  for (const inc of list || []) {
    const tr = document.createElement("tr");
    const when = new Date(inc.start * 1000).toLocaleString([], {
      day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    let warning = "none";
    if (inc.lead_s != null) warning = `${spanText(inc.lead_s)} before the failure`;
    else if (inc.warned_after_s != null) warning = `${spanText(inc.warned_after_s)} after the start`;
    const classic = inc.milestones.find((m) => m.key === "classic");
    const failure = inc.milestones.find((m) => m.key === "failure");
    let old = "never rang";
    if (classic && failure) old = `${spanText(classic.ts - failure.ts)} after the failure`;
    else if (classic) old = "rang";
    tr.append(
      cell(when), cell(hostName(inc.host)), cell(PROBLEM_WORDS[inc.scenario] || inc.scenario),
      outcomeCell(inc.outcome), cell(warning), cell(old),
    );
    body.append(tr);
  }
}

// ---------- the AI ----------
let modelVersion = null;
async function refreshModel(version, source) {
  if (!version || version === modelVersion) return;
  modelVersion = version;
  try {
    const { card } = await getJSON("/api/model");
    if (!card) { $("#brain-intro").textContent = "No report found for the running model."; return; }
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
      const label = document.createElement("span");
      label.textContent = f.plain;
      label.title = f.name;
      const bar = document.createElement("span");
      bar.className = "signal__bar";
      const fill = document.createElement("span");
      fill.style.width = `${Math.round(f.weight * 100)}%`;
      bar.append(fill);
      li.append(label, bar);
      list.append(li);
    }
    $("#brain-src").textContent = `Source: ${card.source}`;
  } catch (_) {
    modelVersion = null; // try again on the next refresh
  }
}

// ---------- measured results ----------
function renderResults(r) {
  $("#results-lead").textContent = r.headline.sentence;
  const rows = $("#lead-rows");
  const maxBefore = Math.max(1, ...r.lead_by_failure.rows.map((x) => x.ai_min || 0));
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
    aiLabel.textContent = row.ai_min == null ? row.ai_note : `${row.ai_min} min early`;
    const aiBar = document.createElement("span");
    aiBar.className = "bar bar--ai";
    aiBar.style.width = `${((row.ai_min || 0) / maxBefore) * 72}%`;
    before.append(aiLabel, aiBar);
    const line = document.createElement("span");
    line.className = "lead-row__line";
    const after = document.createElement("span");
    after.className = "lead-row__after";
    const clBar = document.createElement("span");
    clBar.className = "bar bar--classic";
    clBar.style.width = row.classic_min == null ? "0%" : `${(Math.abs(row.classic_min) / maxAfter) * 50}%`;
    const clLabel = document.createElement("span");
    clLabel.className = "bar__label";
    clLabel.textContent = row.classic_min == null ? row.classic_note : `${Math.abs(row.classic_min)} min late`;
    after.append(clBar, clLabel);
    div.append(name, before, line, after);
    rows.append(div);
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

// ---------- test console (demo) ----------
function renderDemo(demo) {
  const running = Boolean(demo && demo.running);
  $("#running").hidden = !running;
  $("#console-idle").hidden = running;
  for (const b of document.querySelectorAll(".scenario")) b.disabled = running || !demo.enabled;
  if (running) {
    const minutes = Math.floor(demo.elapsed_s / 60);
    const what = `Test running: ${demo.title.toLowerCase()} on the ${hostName(demo.target)}`;
    const hitsIn = demo.ramp_minutes * 60 - demo.elapsed_s;
    $("#running-text").textContent = !demo.sudden
      ? `${what}, minute ${minutes} of ${demo.ramp_minutes}`
      : hitsIn > 0 ? `${what}: it happens in ${mmss(hitsIn)}` : `${what}: it is down now (minute ${minutes})`;
    $("#running-hint").textContent = demo.sudden
      ? "Nothing builds up before a sudden failure: watch the alarm and the automatic repair."
      : "Watch the test copy's monitor: its risk line should climb within a few minutes.";
    const p = Math.round((demo.progress || 0) * 100);
    $("#progress-bar").style.width = `${p}%`;
    $("#progress").setAttribute("aria-valuenow", String(p));
  }
}

function buildDemoControls(opts) {
  const targets = $("#targets");
  for (const id of Object.keys(opts.targets)) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "target";
    b.textContent = hostCode(id);
    b.title = hostName(id);
    b.setAttribute("aria-label", hostName(id));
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
    const wave = SCENARIO_WAVES[id] || { color: "var(--muted)", d: "M1 13H43" };
    b.style.setProperty("--sc", wave.color);
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("class", "scenario__icon");
    icon.setAttribute("viewBox", "0 0 44 26");
    icon.setAttribute("aria-hidden", "true");
    for (const [cls, d] of [["base", "M1 23H43"], ["", wave.d]]) {
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      if (cls) path.setAttribute("class", cls);
      path.setAttribute("d", d);
      icon.append(path);
    }
    const name = document.createElement("span");
    name.className = "scenario__name";
    name.textContent = title;
    const what = document.createElement("span");
    what.className = "scenario__what";
    what.textContent = SCENARIO_WHAT[id] || "";
    b.title = SCENARIO_WHAT[id] || title; // also shown when the layout hides the description
    b.append(icon, name, what);
    b.addEventListener("click", () => startDemo(id));
    box.append(b);
  }
  if (!opts.enabled) $("#demo-notice").textContent = "Tests are switched off here.";
  suddenScenarios = new Set(opts.sudden || []);
}

async function startDemo(scenario) {
  try {
    await getJSON("/api/demo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scenario, target: selectedTarget }),
    });
    toast(suddenScenarios.has(scenario)
      ? `Test started on ${hostName(selectedTarget)}: it fails suddenly in 1 minute - watch the auto-fix.`
      : `Test started on ${hostName(selectedTarget)}. The AI should react within a few minutes.`);
    refreshState();
  } catch (err) {
    toast(`Could not start the test: ${err.message}`, "error");
  }
}

async function stopDemo() {
  try {
    await getJSON("/api/demo/stop", { method: "POST" });
    toast("Stopping the test: the fault is being removed.", "warn");
    refreshState();
  } catch (err) {
    toast(`Could not stop the test: ${err.message}`, "error");
  }
}

// ---------- toasts ----------
function toast(message, kind = "ok") {
  const node = document.createElement("div");
  node.className = `toast${kind === "ok" ? "" : ` toast--${kind}`}`;
  node.textContent = message;
  $("#toasts").append(node);
  setTimeout(() => node.remove(), kind === "error" ? 9000 : 5000);
}

// ---------- tabs ----------
const TABS = ["live", "results", "history", "ai"];
function showTab(name, focus = false) {
  if (!TABS.includes(name)) name = "live";
  for (const t of TABS) {
    const tab = $(`#tab-${t}`);
    const on = t === name;
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    $(`#panel-${t}`).hidden = !on;
    if (on && focus) tab.focus();
  }
  closeTip();
  try { window.history.replaceState(null, "", name === "live" ? location.pathname : `#${name}`); } catch (_) { /* ignore */ }
}
function setupTabs() {
  for (const t of TABS) $(`#tab-${t}`).addEventListener("click", () => showTab(t));
  $(".tabs").addEventListener("keydown", (e) => {
    const i = TABS.findIndex((t) => $(`#tab-${t}`).getAttribute("aria-selected") === "true");
    if (e.key === "ArrowRight") showTab(TABS[(i + 1) % TABS.length], true);
    if (e.key === "ArrowLeft") showTab(TABS[(i - 1 + TABS.length) % TABS.length], true);
  });
  showTab(location.hash.slice(1) || "live");
  // links such as /#results and the browser's back button switch tabs too
  window.addEventListener("hashchange", () => showTab(location.hash.slice(1) || "live"));
}

// ---------- display: theme + text size (remembered in this browser only) ----------
function remember(key, value) {
  try { localStorage.setItem(key, value); } catch (_) { /* private mode: just not remembered */ }
}
function syncDisplayControls() {
  const root = document.documentElement;
  const day = root.dataset.theme === "day";
  $("#theme-toggle").setAttribute("aria-pressed", String(day));
  $("#theme-label").textContent = day ? "Night mode" : "Day mode";
  $("#theme-toggle").title = day ? "Switch to the map at night" : "Switch to the daylight map (better on projectors)";
  $("#size-toggle").setAttribute("aria-pressed", String(root.dataset.size === "large"));
  // 3D view: only offered when the computer can draw it (scene3d.js sets data-scene="ready")
  const canDo3d = root.dataset.webgl !== "no";
  $("#view-toggle").hidden = !canDo3d;
  $("#view-toggle").setAttribute("aria-pressed", String(root.dataset.view === "3d"));
}
function is3d() {
  const root = document.documentElement;
  return root.dataset.view === "3d" && root.dataset.scene === "ready";
}
function setupDisplay() {
  const root = document.documentElement;
  $("#theme-toggle").addEventListener("click", () => {
    root.dataset.theme = root.dataset.theme === "day" ? "night" : "day";
    remember("pmims-theme", root.dataset.theme);
    syncDisplayControls();
  });
  $("#view-toggle").addEventListener("click", () => {
    root.dataset.view = root.dataset.view === "3d" ? "flat" : "3d";
    remember("pmims-view", root.dataset.view);
    syncDisplayControls();
    if (tour.open) placeTour();
  });
  document.addEventListener("pmims:view", syncDisplayControls);
  $("#size-toggle").addEventListener("click", () => {
    if (root.dataset.size === "large") delete root.dataset.size;
    else root.dataset.size = "large";
    remember("pmims-size", root.dataset.size || "");
    syncDisplayControls();
    if (tour.open) placeTour();
  });
  syncDisplayControls();
}

// ---------- live indicator ----------
let lastUpdate = 0;
let failures = 0;
function renderLive() {
  const live = $("#live");
  const age = lastUpdate ? (Date.now() - lastUpdate) / 1000 : Infinity;
  if (age < 10) {
    live.dataset.state = "ok";
    $("#live-text").textContent = "Live";
  } else if (age < 60) {
    live.dataset.state = "stale";
    $("#live-text").textContent = "Reconnecting";
  } else {
    live.dataset.state = "offline";
    $("#live-text").textContent = lastUpdate ? "Offline" : "Connecting";
  }
}

// ---------- "?" explanations: one shared popover ----------
let openTip = null;
function closeTip() {
  if (!openTip) return;
  openTip.button.setAttribute("aria-expanded", "false");
  openTip.pop.remove();
  openTip = null;
}
function showTip(button) {
  closeTip();
  const pop = document.createElement("div");
  pop.className = "tip-pop";
  pop.id = "tip-pop";
  pop.setAttribute("role", "tooltip");
  pop.textContent = button.dataset.tip;
  document.body.append(pop);
  const r = button.getBoundingClientRect();
  const width = pop.offsetWidth;
  const left = Math.min(Math.max(12, r.left + r.width / 2 - width / 2), window.innerWidth - width - 12);
  const below = r.bottom + 8;
  const top = below + pop.offsetHeight < window.innerHeight ? below : r.top - pop.offsetHeight - 8;
  pop.style.left = `${left + window.scrollX}px`;
  pop.style.top = `${Math.max(8, top) + window.scrollY}px`;
  button.setAttribute("aria-expanded", "true");
  button.setAttribute("aria-describedby", "tip-pop");
  openTip = { button, pop };
}
function setupTips() {
  document.addEventListener("click", (e) => {
    const button = e.target.closest(".tip");
    if (button) {
      e.stopPropagation();
      if (openTip && openTip.button === button) closeTip();
      else showTip(button);
    } else if (!e.target.closest(".tip-pop")) {
      closeTip();
    }
  });
  window.addEventListener("resize", closeTip);
}

// ---------- guided tour ----------
const TOUR = [
  { tab: "live", target: "#srv-cliens", title: "The live website",
    text: "PMIMS works like a weather service for websites: a failure is a storm. On the map, LIVE is the real CLIENS website on AWS. The big number on its card is the AI's chance that it fails in the next 30 minutes; the line under it is that chance over the last half hour. As the chance rises, a cloud builds over the city; a warning brings rain; when the site is down there is lightning and the city goes dark. Open website opens the real site. It is only watched, never tested." },
  { tab: "live", target: "#srv-cliens-local", title: "The test copy and the AI",
    text: "COPY is a production copy of the same site on this PC; every failure test runs here, so the live site is never at risk. In the middle stands the AI as a radar: its sweep lights up each site's radar echo in the risk colour (green, yellow, orange, red). The 3D view button at the bottom right switches to flat monitors." },
  { tab: "live", target: "#pipeline", title: "The pipeline",
    text: "How the system works in five steps, from measuring to fixing. The lit step shows where the system is right now." },
  { tab: "live", target: "#log", title: "The mission log",
    text: "Every warning and every fix, written as a sentence the moment it happens." },
  { tab: "live", target: "#incident", title: "The latest incident",
    text: "What happened, with T+ times since the problem began: when the AI warned, when the fix ran, how it ended. The red note says what an old-style alarm would have done." },
  { tab: "live", target: "#console", title: "Try it yourself",
    text: "Pick a problem for the test copy. A leak or an overload builds up slowly and the AI should warn within a few minutes; a crash or an outage happens suddenly and the auto-fix repairs it. Stop removes it at any time." },
  { tab: "results", target: "#panel-results .panel", title: "The measured results",
    text: "Measured on the CLIENS test copy and the live site: how early the AI warned, what the auto-fix did, and how quiet it stays on the real site." },
];
const tour = { open: false, index: 0, returnFocus: null };

function tourTarget(step) {
  return is3d() && step.target.startsWith("#srv-") ? "#scene" : step.target;
}
function placeTour() {
  const step = TOUR[tour.index];
  const el = $(tourTarget(step));
  if (!el) return;
  const r = el.getBoundingClientRect();
  const pad = 8;
  const h = Math.min(r.height, window.innerHeight * 0.75);
  const spot = $("#tour-spot");
  spot.style.top = `${r.top - pad}px`;
  spot.style.left = `${r.left - pad}px`;
  spot.style.width = `${r.width + pad * 2}px`;
  spot.style.height = `${h + pad * 2}px`;
  // below the highlight, else above, else beside it, else in the opposite bottom corner
  const card = $("#tour-card");
  const cardH = card.offsetHeight || 200;
  const cardW = card.offsetWidth || 400;
  const spotBottom = r.top + h + pad;
  let top;
  let left = Math.max(12, Math.min(r.left, window.innerWidth - cardW - 12));
  if (spotBottom + 12 + cardH < window.innerHeight - 12) top = spotBottom + 12;
  else if (r.top - pad - 12 - cardH > 12) top = r.top - pad - 12 - cardH;
  else if (r.right + 16 + cardW < window.innerWidth) { top = Math.max(12, r.top); left = r.right + 16; }
  else if (r.left - 16 - cardW > 0) { top = Math.max(12, r.top); left = r.left - 16 - cardW; }
  else {
    top = window.innerHeight - cardH - 16;
    left = r.left + r.width / 2 > window.innerWidth * 0.6 ? 16 : window.innerWidth - cardW - 16;
  }
  card.style.top = `${Math.max(12, Math.min(top, window.innerHeight - cardH - 12))}px`;
  card.style.left = `${Math.max(12, left)}px`;
}

function showTourStep(i) {
  tour.index = i;
  const step = TOUR[i];
  showTab(step.tab);
  $("#tour-step").textContent = `Step ${i + 1} of ${TOUR.length}`;
  $("#tour-title").textContent = step.title;
  $("#tour-text").textContent = step.text;
  $("#tour-back").disabled = i === 0;
  $("#tour-next").textContent = i === TOUR.length - 1 ? "Done" : "Next";
  const el = $(tourTarget(step));
  if (el && el.getBoundingClientRect().bottom > window.innerHeight) el.scrollIntoView({ block: "start" });
  requestAnimationFrame(placeTour);
  $("#tour-next").focus();
}
function openTour() {
  closeTip();
  tour.open = true;
  tour.returnFocus = document.activeElement;
  $("#tour").hidden = false;
  showTourStep(0);
}
function closeTour() {
  tour.open = false;
  $("#tour").hidden = true;
  showTab("live");
  if (tour.returnFocus) tour.returnFocus.focus();
}
function setupTour() {
  $("#tour-start").addEventListener("click", openTour);
  $("#tour-close").addEventListener("click", closeTour);
  $("#tour-back").addEventListener("click", () => tour.index > 0 && showTourStep(tour.index - 1));
  $("#tour-next").addEventListener("click", () => {
    if (tour.index < TOUR.length - 1) showTourStep(tour.index + 1);
    else closeTour();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeTip(); if (tour.open) closeTour(); }
    if (!tour.open) return;
    if (e.key === "ArrowRight") $("#tour-next").click();
    if (e.key === "ArrowLeft") $("#tour-back").click();
    if (e.key === "Tab") { // keep focus inside the tour card
      const buttons = [...document.querySelectorAll("#tour-card button:not(:disabled)")];
      const i = buttons.indexOf(document.activeElement);
      e.preventDefault();
      buttons[(i + (e.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus();
    }
  });
  window.addEventListener("resize", () => tour.open && placeTour());
  window.addEventListener("scroll", () => tour.open && placeTour(), { passive: true });
}

// ---------- polling ----------
async function refreshState() {
  try {
    const s = await getJSON("/api/state");
    if (!s.ready) return;
    renderHeader(s);
    for (const h of s.hosts) renderBoard(h);
    // the 3D view (scene3d.js) draws from the same snapshot
    window.PMIMS_STATE = s;
    document.dispatchEvent(new CustomEvent("pmims:state", { detail: s }));
    renderSteps(s.stage);
    renderIncident(s.incident, s.time);
    renderHistory(s.history);
    renderEvents(s.events);
    renderApprovals(s.approvals || []);
    renderDemo(s.demo);
    refreshModel(s.model.version, s.model.source);
    lastUpdate = Date.now();
    failures = 0;
  } catch (err) {
    failures += 1;
    if (failures >= 3) {
      $("#verdict").dataset.status = "unknown";
      $("#verdict-text").textContent = "Cannot reach the Control Room service";
    }
  }
  renderLive();
}

async function refreshHistory() {
  try {
    history = await getJSON("/api/history");
    for (const [id, el] of boards) renderTraces(el, id);
    window.PMIMS_HISTORY = history;
    document.dispatchEvent(new CustomEvent("pmims:history", { detail: history }));
  } catch (_) { /* keep the old trace */ }
}

async function init() {
  setupTabs();
  setupDisplay();
  setupTips();
  setupTour();
  $("#stop").addEventListener("click", stopDemo);
  renderClocks();
  setInterval(() => { renderClocks(); tickCountdowns(); renderLive(); }, 1000);
  try { buildDemoControls(await getJSON("/api/demo/options")); } catch (_) { /* console shows nothing */ }
  try { renderResults(await getJSON("/api/results")); } catch (_) { /* tab stays empty */ }
  await refreshHistory();
  await refreshState();
  setInterval(refreshState, STATE_EVERY_MS);
  setInterval(refreshHistory, HISTORY_EVERY_MS);
}

init();
