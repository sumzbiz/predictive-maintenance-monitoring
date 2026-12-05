// PMIMS Control Room - the weather map behind the whole page (plain canvas, no library).
//
// PMIMS forecasts failures the way a weather service forecasts storms, so every tab sits on a
// living weather map: isobars (lines of equal air pressure) around highs (H) and lows (L), and
// wind streaming along them. It is scenery only: no data.
//   * switching tab pans the map to another region (the page's one big motion);
//   * the map shifts a little with the mouse, and the panels in front lean the other way
//     (CSS variables --lean-x / --lean-y), which gives the page its depth;
//   * night and day mode get their own colours; reduced motion = a still map, no wind.

const root = document.documentElement;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// where each tab looks on the (bigger than the screen) map
const VIEWS = { live: [0, 0], results: [-520, 140], history: [320, 420], ai: [560, -180] };
// pressure centres: x, y (map pixels), strength (hPa), size, and a slow drift
const CENTRES = [
  { x: 520, y: 420, a: -24, s: 430, dx: 6, dy: 3 },   // a deep low
  { x: 1500, y: 820, a: 20, s: 520, dx: -4, dy: 2 },  // a high
  { x: 1380, y: 180, a: -13, s: 300, dx: 3, dy: -2 }, // a small low
  { x: 260, y: 1180, a: 15, s: 390, dx: 2, dy: -3 },  // a high
];
const PALETTE = {
  night: { iso: "rgba(143,216,255,0.13)", isoBold: "rgba(143,216,255,0.24)", wind: "143,216,255", low: "#ff8a9a", high: "#8fd8ff", text: "rgba(143,216,255,0.55)" },
  day: { iso: "rgba(20,70,120,0.13)", isoBold: "rgba(20,70,120,0.24)", wind: "30,80,130", low: "#c8102e", high: "#0b6fa8", text: "rgba(20,70,120,0.6)" },
};

// two layers: the isobars (redrawn now and then) and the wind trails (fading every frame)
function layer(cls) {
  const c = document.createElement("canvas");
  c.className = `skymap ${cls}`;
  c.setAttribute("aria-hidden", "true");
  document.body.prepend(c);
  return c;
}
const trails = layer("skymap--wind");
const isobars = layer("skymap--isobars");
const iso = isobars.getContext("2d");
const wind = trails.getContext("2d");
let W = 0, H = 0;
let colors = PALETTE.night;

// ------------------------------------------------------------------ the pressure field
function pressure(x, y, t) {
  let p = 1012;
  for (const c of CENTRES) {
    const cx = c.x + Math.sin(t * 0.02 + c.a) * c.dx * 10;
    const cy = c.y + Math.cos(t * 0.02 + c.a) * c.dy * 10;
    p += c.a * Math.exp(-((x - cx) ** 2 + (y - cy) ** 2) / (c.s * c.s));
  }
  return p;
}
// wind blows along the isobars (90 degrees to the pressure slope), a little into the lows
function windAt(x, y, t) {
  const e = 2;
  const gx = (pressure(x + e, y, t) - pressure(x - e, y, t)) / (2 * e);
  const gy = (pressure(x, y + e, t) - pressure(x, y - e, t)) / (2 * e);
  return [(-gy - gx * 0.25) * 900, (gx - gy * 0.25) * 900];
}

// ------------------------------------------------------------------ the camera on the map
const view = { x: 0, y: 0, from: null, to: null, start: 0 };
const lean = { x: 0, y: 0, tx: 0, ty: 0, cssX: "", cssY: "" };
function tabNow() {
  const sel = document.querySelector('.tab[aria-selected="true"]');
  return (sel && sel.dataset.tab) || "live";
}
function goTo(tab) {
  const [x, y] = VIEWS[tab] || VIEWS.live;
  if (reduceMotion) { view.x = x; view.y = y; drawIsobars(0); drawStillWind(0); return; }
  view.from = [view.x, view.y];
  view.to = [x, y];
  view.start = performance.now();
}
for (const tab of document.querySelectorAll(".tab")) {
  new MutationObserver(() => goTo(tabNow())).observe(tab, { attributes: true, attributeFilter: ["aria-selected"] });
}
[view.x, view.y] = VIEWS[tabNow()] || VIEWS.live;
if (!reduceMotion) {
  window.addEventListener("pointermove", (e) => {
    lean.tx = (e.clientX / window.innerWidth) * 2 - 1;
    lean.ty = (e.clientY / window.innerHeight) * 2 - 1;
  }, { passive: true });
}

// ------------------------------------------------------------------ drawing the isobars
// marching squares on a coarse grid: a line wherever the pressure crosses 1000, 1004, 1008, ...
const CELL = 22;
function drawIsobars(t) {
  iso.clearRect(0, 0, W, H);
  const ox = view.x + lean.x * 24, oy = view.y + lean.y * 16;
  const cols = Math.ceil(W / CELL) + 2, rows = Math.ceil(H / CELL) + 2;
  const p = new Float32Array(cols * rows);
  for (let j = 0; j < rows; j++) for (let i = 0; i < cols; i++) p[j * cols + i] = pressure(ox + (i - 1) * CELL, oy + (j - 1) * CELL, t);
  for (let level = 984; level <= 1036; level += 4) {
    iso.beginPath();
    for (let j = 0; j < rows - 1; j++) {
      for (let i = 0; i < cols - 1; i++) {
        const a = p[j * cols + i], b = p[j * cols + i + 1], c = p[(j + 1) * cols + i + 1], d = p[(j + 1) * cols + i];
        const pts = [];
        const x0 = (i - 1) * CELL, y0 = (j - 1) * CELL;
        if ((a < level) !== (b < level)) pts.push([x0 + ((level - a) / (b - a)) * CELL, y0]);
        if ((b < level) !== (c < level)) pts.push([x0 + CELL, y0 + ((level - b) / (c - b)) * CELL]);
        if ((d < level) !== (c < level)) pts.push([x0 + ((level - d) / (c - d)) * CELL, y0 + CELL]);
        if ((a < level) !== (d < level)) pts.push([x0, y0 + ((level - a) / (d - a)) * CELL]);
        for (let k = 0; k + 1 < pts.length; k += 2) { iso.moveTo(pts[k][0], pts[k][1]); iso.lineTo(pts[k + 1][0], pts[k + 1][1]); }
      }
    }
    iso.strokeStyle = level === 1012 ? colors.isoBold : colors.iso;
    iso.lineWidth = level === 1012 ? 1.6 : 1;
    iso.stroke();
  }
  // H and L at the centres, with their pressure
  iso.textAlign = "center";
  for (const c of CENTRES) {
    const cx = c.x + Math.sin(t * 0.02 + c.a) * c.dx * 10 - ox;
    const cy = c.y + Math.cos(t * 0.02 + c.a) * c.dy * 10 - oy;
    if (cx < -60 || cy < -60 || cx > W + 60 || cy > H + 60) continue;
    iso.fillStyle = c.a < 0 ? colors.low : colors.high;
    iso.font = '300 44px "Bahnschrift", "Segoe UI", sans-serif';
    iso.fillText(c.a < 0 ? "L" : "H", cx, cy + 14);
    iso.fillStyle = colors.text;
    iso.font = '400 13px "Bahnschrift", "Segoe UI", sans-serif';
    iso.fillText(String(Math.round(1012 + c.a)), cx, cy + 34);
  }
}

// ------------------------------------------------------------------ the wind
const COUNT = Math.round(Math.min(1100, (window.innerWidth * window.innerHeight) / 1500));
const parts = Array.from({ length: COUNT }, () => spawn({}));
function spawn(pt) {
  pt.x = Math.random() * (W || window.innerWidth);
  pt.y = Math.random() * (H || window.innerHeight);
  pt.life = 40 + Math.random() * 120;
  return pt;
}
function stepWind(t, dt) {
  // fade the old trails a little (they become transparent, the isobars below stay)
  wind.globalCompositeOperation = "destination-out";
  wind.fillStyle = "rgba(0,0,0,0.075)";
  wind.fillRect(0, 0, W, H);
  wind.globalCompositeOperation = "source-over";
  wind.lineWidth = 1.1;
  const ox = view.x + lean.x * 24, oy = view.y + lean.y * 16;
  wind.beginPath();
  for (const pt of parts) {
    const [vx, vy] = windAt(pt.x + ox, pt.y + oy, t);
    const nx = pt.x + vx * dt, ny = pt.y + vy * dt;
    wind.moveTo(pt.x, pt.y);
    wind.lineTo(nx, ny);
    pt.x = nx; pt.y = ny;
    if (--pt.life < 0 || nx < -10 || ny < -10 || nx > W + 10 || ny > H + 10) spawn(pt);
  }
  wind.strokeStyle = `rgba(${colors.wind},0.42)`;
  wind.stroke();
}
// reduced motion: short still streamlines instead of moving wind
function drawStillWind(t) {
  wind.clearRect(0, 0, W, H);
  const ox = view.x, oy = view.y;
  wind.beginPath();
  for (let k = 0; k < COUNT / 3; k++) {
    let x = Math.random() * W, y = Math.random() * H;
    wind.moveTo(x, y);
    for (let s = 0; s < 10; s++) {
      const [vx, vy] = windAt(x + ox, y + oy, t);
      x += vx * 0.04; y += vy * 0.04;
      wind.lineTo(x, y);
    }
  }
  wind.strokeStyle = `rgba(${colors.wind},0.25)`;
  wind.stroke();
}

// ------------------------------------------------------------------ colours, size, loop
function applyTheme() {
  colors = PALETTE[root.dataset.theme === "day" ? "day" : "night"];
  wind.clearRect(0, 0, W, H);
  drawIsobars(performance.now() / 1000);
  if (reduceMotion) drawStillWind(0);
}
new MutationObserver(applyTheme).observe(root, { attributes: true, attributeFilter: ["data-theme"] });

function resize() {
  const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
  W = window.innerWidth;
  H = window.innerHeight;
  for (const [c, ctx] of [[isobars, iso], [trails, wind]]) {
    c.width = Math.round(W * dpr);
    c.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  applyTheme();
}
window.addEventListener("resize", resize);
resize();

const ease = (k) => (k < 0.5 ? 4 * k * k * k : 1 - (-2 * k + 2) ** 3 / 2);
let last = 0;
let lastIso = 0;
function frame(now) {
  requestAnimationFrame(frame);
  if (reduceMotion || document.hidden || now - last < 32) return; // at most ~30 frames a second
  const dt = Math.min(0.1, (now - last) / 1000);
  last = now;
  const t = now / 1000;
  let moved = false;
  if (view.to) { // panning to another tab's region
    const k = Math.min(1, (now - view.start) / 1400);
    const e = ease(k);
    view.x = view.from[0] + (view.to[0] - view.from[0]) * e;
    view.y = view.from[1] + (view.to[1] - view.from[1]) * e;
    if (k === 1) view.to = null;
    moved = true;
  }
  const lx0 = lean.x, ly0 = lean.y;
  lean.x += (lean.tx - lean.x) * 0.06;
  lean.y += (lean.ty - lean.y) * 0.06;
  if (Math.abs(lean.x - lx0) + Math.abs(lean.y - ly0) > 0.002) moved = true;
  const cx = lean.x.toFixed(3), cy = lean.y.toFixed(3);
  if (cx !== lean.cssX || cy !== lean.cssY) { // only when it moved: each change restyles the page
    lean.cssX = cx;
    lean.cssY = cy;
    root.style.setProperty("--lean-x", cx);
    root.style.setProperty("--lean-y", cy);
  }
  // isobars: every frame while the map moves, otherwise every 2 s (the centres drift slowly)
  if (moved || now - lastIso > 2000) { drawIsobars(t); lastIso = now; }
  stepWind(t, dt);
}
root.dataset.sky = "ready"; // CSS: glass panels over the map instead of solid ones
requestAnimationFrame(frame);
