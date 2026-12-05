// PMIMS Control Room - the 3D view (three.js, kept in /static/vendor so it works offline).
//
// The two CLIENS sites stand as server racks in a dark server room. Everything in the scene is
// driven by the same live data as the 2D monitors (app.js sends it with "pmims:state" and
// "pmims:history" events):
//   * the rack's front screen shows the site's monitor: failure risk + CPU, memory and disk
//     over the last 30 minutes (drawn on a canvas, used as a texture);
//   * the blade LEDs blink faster when the CPU is busier;
//   * the side strips, the beacon on top and the light on the floor take the status colour:
//     green normal, amber warning (pulsing), red down (flashing).
//   * between the racks floats the AI core: it takes the colour of the worst site and pulses
//     faster as the highest failure risk rises; data cables run from each rack to it, with
//     packets of light flowing in the site's colour (none from a site that is down);
//   * bloom makes every light glow, and the racks stand on a mirror floor.
// Below each rack an HTML label carries its name, status and a real "Open website" link.
// Without WebGL the page simply keeps the 2D monitors (data-scene is never set to "ready").
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/addons/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";
import { Reflector } from "three/addons/objects/Reflector.js";

const root = document.documentElement;
const container = document.getElementById("scene");
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const C = { // the night palette of style.css
  screen: "#030506", grid: "rgba(120, 200, 170, 0.08)", ink: "#eef2f4", muted: "#8b979f",
  dim: "#5d6870", risk: "#3df2a0", cpu: "#ffd84a", memory: "#52d6ff", disk: "#c79bff",
  caution: "#ffb224", alarm: "#ff4559",
};
const STATUS_COLOR = { healthy: C.risk, at_risk: C.caution, failing: C.alarm, unknown: C.dim };
const STATUS_WORDS = { healthy: "Normal", at_risk: "Warning", failing: "Down", unknown: "No data" };
const CODES = { cliens: "LIVE", "cliens-local": "COPY" };
const NUM_FONT = '"Bahnschrift Condensed", "Bahnschrift SemiCondensed", "Bahnschrift", "Arial Narrow", sans-serif';
const TEXT_FONT = '"Bahnschrift", "Segoe UI", sans-serif';
const WINDOW_S = 1800;
const HOME = { pos: new THREE.Vector3(0, 1.8, 5.2), target: new THREE.Vector3(0, 1.3, 0) };
const START = new THREE.Vector3(0, 3.2, 9.5); // where the opening camera glide starts

let state = window.PMIMS_STATE || null;
let history = window.PMIMS_HISTORY || {};
const racks = new Map(); // host id -> rack

// ------------------------------------------------------------------ renderer + scene
let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "low-power" });
} catch (err) {
  root.dataset.webgl = "no"; // no 3D on this computer: the 2D monitors stay
  document.dispatchEvent(new CustomEvent("pmims:view"));
  throw err;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 1.05;
renderer.domElement.className = "scene__canvas";
renderer.domElement.setAttribute("aria-hidden", "true");
container.prepend(renderer.domElement);

const scene = new THREE.Scene();
scene.fog = new THREE.Fog(0x05080a, 9, 24);
const camera = new THREE.PerspectiveCamera(34, 2, 0.1, 100);
camera.position.copy(reduceMotion ? HOME.pos : START);

// bloom: everything bright (LEDs, strips, beacons, the AI core, packets) glows like real light
const composer = new EffectComposer(renderer);
composer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
composer.addPass(new RenderPass(scene, camera));
composer.addPass(new UnrealBloomPass(new THREE.Vector2(512, 512), 0.5, 0.35, 0.9));
composer.addPass(new OutputPass()); // tone mapping + colours, as the plain renderer did

const controls = new OrbitControls(camera, renderer.domElement);
controls.target.copy(HOME.target);
controls.enableDamping = true;
controls.dampingFactor = 0.08;
controls.enablePan = false;
controls.minDistance = 3.4;
controls.maxDistance = 9.5;
controls.minPolarAngle = 1.0; // never under the floor, never straight down
controls.maxPolarAngle = 1.5;
controls.minAzimuthAngle = -0.6;
controls.maxAzimuthAngle = 0.6;
controls.update();

// The backdrop: an AI-generated server-room image (Pollinations.ai, see static/art/CREDITS.md),
// darkened and softened so the racks stay in front. Shown like CSS "cover".
const backdrop = { texture: null, aspect: 16 / 9 };
new THREE.ImageLoader().load("/static/art/server-room.jpg", (img) => {
  const c = document.createElement("canvas");
  c.width = img.width;
  c.height = img.height;
  const ctx = c.getContext("2d");
  ctx.filter = "blur(2px) saturate(0.9)";
  ctx.drawImage(img, 0, 0);
  ctx.filter = "none";
  ctx.fillStyle = "rgba(2, 5, 7, 0.45)";
  ctx.fillRect(0, 0, c.width, c.height);
  backdrop.texture = new THREE.CanvasTexture(c);
  backdrop.texture.colorSpace = THREE.SRGBColorSpace;
  backdrop.aspect = img.width / img.height;
  scene.background = backdrop.texture;
  fitBackdrop();
});
scene.background = new THREE.Color(0x05080a);

function fitBackdrop() {
  const t = backdrop.texture;
  if (!t) return;
  const view = camera.aspect;
  if (view > backdrop.aspect) { // wider than the image: crop top and bottom
    t.repeat.set(1, backdrop.aspect / view);
    t.offset.set(0, (1 - t.repeat.y) / 2);
  } else { // narrower: crop the sides
    t.repeat.set(view / backdrop.aspect, 1);
    t.offset.set((1 - t.repeat.x) / 2, 0);
  }
}

// ------------------------------------------------------------------ the room
scene.add(new THREE.HemisphereLight(0x9fdcff, 0x06090b, 0.55));
const key = new THREE.DirectionalLight(0xdff6ff, 1.1);
key.position.set(2.5, 5, 6);
scene.add(key);
const rim = new THREE.PointLight(0x2fe0c0, 30, 12, 2);
rim.position.set(0, 3, -2.8);
scene.add(rim);

// The floor: raised-floor metal tiles drawn in code (brushed plates, seams, corner screws).
function floorTexture() {
  const c = document.createElement("canvas");
  c.width = c.height = 512;
  const ctx = c.getContext("2d");
  ctx.fillStyle = "#1c242a";
  ctx.fillRect(0, 0, 512, 512);
  for (let i = 0; i < 1400; i++) { // brushed-metal streaks
    const y = Math.random() * 512;
    ctx.strokeStyle = `rgba(${Math.random() < 0.5 ? "255,255,255" : "0,0,0"},${0.02 + Math.random() * 0.04})`;
    ctx.beginPath(); ctx.moveTo(Math.random() * 512, y); ctx.lineTo(Math.random() * 512, y + (Math.random() - 0.5) * 2); ctx.stroke();
  }
  ctx.strokeStyle = "rgba(0,0,0,0.75)"; // the seams between tiles
  ctx.lineWidth = 6;
  ctx.strokeRect(3, 3, 506, 506);
  ctx.strokeStyle = "rgba(120,220,200,0.08)";
  ctx.lineWidth = 2;
  ctx.strokeRect(8, 8, 496, 496);
  ctx.fillStyle = "rgba(0,0,0,0.6)";
  for (const [x, y] of [[26, 26], [486, 26], [26, 486], [486, 486]]) { ctx.beginPath(); ctx.arc(x, y, 6, 0, Math.PI * 2); ctx.fill(); }
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = tex.wrapT = THREE.RepeatWrapping;
  tex.repeat.set(20, 20); // 2 m tiles over a 40 m floor
  tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
  return tex;
}
// The mirror: a reflecting plane just under the floor; the metal tiles on top are partly
// see-through, so the racks and their lights show in the floor like on polished tiles.
const mirror = new Reflector(new THREE.PlaneGeometry(40, 40), {
  textureWidth: 1024, textureHeight: 1024, color: 0x5a6670, clipBias: 0.003,
});
mirror.rotation.x = -Math.PI / 2;
mirror.position.y = -0.002;
scene.add(mirror);
const floorMat = new THREE.MeshStandardMaterial({
  map: floorTexture(), roughness: 0.4, metalness: 0.6, transparent: true, opacity: 0.8,
});
const floor = new THREE.Mesh(new THREE.PlaneGeometry(40, 40), floorMat);
floor.rotation.x = -Math.PI / 2;
scene.add(floor);
const grid = new THREE.GridHelper(40, 50, 0x2fe0c0, 0x1b2a30);
grid.material.transparent = true;
grid.material.opacity = 0.22;
grid.position.y = 0.002;
scene.add(grid);

// a soft dark patch under each rack (a "contact shadow" without the cost of real shadows)
const shadowTexture = (() => {
  const c = document.createElement("canvas");
  c.width = c.height = 128;
  const ctx = c.getContext("2d");
  const g = ctx.createRadialGradient(64, 64, 4, 64, 64, 64);
  g.addColorStop(0, "rgba(0,0,0,0.85)");
  g.addColorStop(1, "rgba(0,0,0,0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, 128, 128);
  return new THREE.CanvasTexture(c);
})();

// ------------------------------------------------------------------ a rack
const LED_ROWS = 5;
const LED_COLS = 6;
const RACK = { w: 1.5, h: 2.4, d: 0.95 };
const SCREEN = { w: 1.36, h: 1.02, y: 1.75 }; // 4:3, like the canvas it shows

function makeRack(host, x) {
  const group = new THREE.Group();
  group.position.x = x;
  scene.add(group);

  const metal = new THREE.MeshStandardMaterial({ color: 0x161c21, roughness: 0.35, metalness: 0.85 });
  const body = new THREE.Mesh(new THREE.BoxGeometry(RACK.w, RACK.h, RACK.d), metal);
  body.position.y = RACK.h / 2;
  group.add(body);

  const edges = new THREE.LineSegments(
    new THREE.EdgesGeometry(body.geometry),
    new THREE.LineBasicMaterial({ color: C.risk, transparent: true, opacity: 0.35 }),
  );
  edges.position.copy(body.position);
  group.add(edges);

  const shadow = new THREE.Mesh(
    new THREE.PlaneGeometry(RACK.w * 2.1, RACK.d * 2.6),
    new THREE.MeshBasicMaterial({ map: shadowTexture, transparent: true, depthWrite: false }),
  );
  shadow.rotation.x = -Math.PI / 2;
  shadow.position.y = 0.004;
  group.add(shadow);

  // the front screen: the site's monitor, drawn on a canvas
  const canvas = document.createElement("canvas");
  canvas.width = 1024;
  canvas.height = 768;
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = renderer.capabilities.getMaxAnisotropy();
  const front = RACK.d / 2;
  const bezel = new THREE.Mesh(
    new THREE.PlaneGeometry(SCREEN.w + 0.08, SCREEN.h + 0.08),
    new THREE.MeshStandardMaterial({ color: 0x050708, roughness: 0.2, metalness: 0.4 }),
  );
  bezel.position.set(0, SCREEN.y, front + 0.004);
  group.add(bezel);
  const screen = new THREE.Mesh(
    new THREE.PlaneGeometry(SCREEN.w, SCREEN.h),
    new THREE.MeshBasicMaterial({ map: texture, toneMapped: false, color: 0xd4d4d4 }), // under the glow threshold: text stays sharp
  );
  screen.position.set(0, SCREEN.y, front + 0.008);
  group.add(screen);

  // blade servers with activity LEDs
  const bladeMat = new THREE.MeshStandardMaterial({ color: 0x1f262c, roughness: 0.5, metalness: 0.7 });
  for (let r = 0; r < LED_ROWS; r++) {
    const blade = new THREE.Mesh(new THREE.BoxGeometry(RACK.w - 0.16, 0.115, 0.03), bladeMat);
    blade.position.set(0, 0.26 + r * 0.155, front + 0.012);
    group.add(blade);
  }
  const leds = new THREE.InstancedMesh(
    new THREE.BoxGeometry(0.03, 0.03, 0.012),
    new THREE.MeshBasicMaterial({ toneMapped: false }),
    LED_ROWS * LED_COLS,
  );
  const m = new THREE.Matrix4();
  for (let r = 0; r < LED_ROWS; r++) {
    for (let c = 0; c < LED_COLS; c++) {
      m.makeTranslation(0.32 + c * 0.055, 0.26 + r * 0.155, front + 0.032);
      leds.setMatrixAt(r * LED_COLS + c, m);
      leds.setColorAt(r * LED_COLS + c, new THREE.Color(0x0c1a14));
    }
  }
  group.add(leds);

  // status strips on both front edges, the beacon on top, and the light it throws on the floor
  const statusMat = new THREE.MeshBasicMaterial({ color: C.risk, toneMapped: false });
  for (const side of [-1, 1]) {
    const strip = new THREE.Mesh(new THREE.BoxGeometry(0.025, RACK.h - 0.12, 0.025), statusMat);
    strip.position.set(side * (RACK.w / 2 - 0.03), RACK.h / 2, front + 0.015);
    group.add(strip);
  }
  const beacon = new THREE.Mesh(new THREE.CylinderGeometry(0.1, 0.12, 0.14, 24), statusMat);
  beacon.position.set(0, RACK.h + 0.07, 0);
  group.add(beacon);
  const glow = new THREE.PointLight(C.risk, 6, 3.2, 2);
  glow.position.set(0, 0.35, front + 0.55);
  group.add(glow);
  const halo = new THREE.PointLight(C.risk, 4, 2.5, 2);
  halo.position.set(0, RACK.h + 0.35, 0.2);
  group.add(halo);

  const label = makeLabel(host);
  return { host, group, canvas, ctx: canvas.getContext("2d"), texture, leds, statusMat, edges, glow, halo,
    label, status: "unknown", cpu: 0, lit: new Uint8Array(LED_ROWS * LED_COLS) };
}

// ------------------------------------------------------------------ HTML labels under the racks
function makeLabel(host) {
  const el = document.createElement("div");
  el.className = "rack-label";
  el.id = `rack-label-${host}`;
  el.dataset.status = "unknown";
  const id = document.createElement("span");
  id.className = "rack-label__id";
  id.textContent = CODES[host] || host.toUpperCase();
  const name = document.createElement("span");
  name.className = "visually-hidden";
  const pill = document.createElement("span");
  pill.className = "pill";
  const light = document.createElement("span");
  light.className = "light";
  light.setAttribute("aria-hidden", "true");
  const word = document.createElement("span");
  word.className = "pill__word";
  pill.append(light, word);
  const visit = document.createElement("a");
  visit.className = "visit";
  visit.target = "_blank";
  visit.rel = "noopener noreferrer";
  visit.hidden = true;
  const more = document.createElement("span");
  more.className = "visit__more";
  more.textContent = " website"; // hidden on a phone-width scene: the button then reads "Open"
  visit.append("Open", more);
  el.append(id, name, pill, visit);
  document.getElementById("scene-labels").append(el);
  return { el, name, word, visit };
}

function updateLabel(rack, h) {
  const { el, name, word, visit } = rack.label;
  el.dataset.status = h.status;
  name.textContent = h.name;
  el.title = h.name;
  word.textContent = STATUS_WORDS[h.status] || h.status;
  const url = typeof h.url === "string" && /^https?:\/\//.test(h.url) ? h.url : null;
  visit.hidden = !url;
  if (url && visit.getAttribute("href") !== url) {
    visit.href = url;
    visit.title = `${url} (opens in a new tab)`;
    visit.setAttribute("aria-label", `Open the ${h.name} in a new tab`);
  }
}

const v = new THREE.Vector3();
function placeLabels() {
  const w = container.clientWidth;
  const h = container.clientHeight;
  // where each rack's foot lands on screen, left to right
  const spots = [...racks.values()].map((rack) => {
    v.set(rack.group.position.x, 0, RACK.d / 2 + 0.35).project(camera);
    return { rack, x: (v.x * 0.5 + 0.5) * w, y: (-v.y * 0.5 + 0.5) * h, half: rack.label.el.offsetWidth / 2 };
  }).sort((a, b) => a.x - b.x);
  // when the room is turned, the labels can meet: push each pair apart around its middle
  for (let i = 1; i < spots.length; i++) {
    const a = spots[i - 1];
    const b = spots[i];
    const overlap = a.x + a.half + 10 - (b.x - b.half);
    if (overlap > 0) { a.x -= overlap / 2; b.x += overlap / 2; }
  }
  for (const { rack, x, y, half } of spots) {
    const cx = Math.max(half + 6, Math.min(w - half - 6, x)); // never off the edge
    rack.label.el.style.transform = `translate(${Math.round(cx - half)}px, ${Math.round(Math.min(y + 6, h - 44))}px)`;
  }
  v.copy(CORE_POS).setY(CORE_POS.y + 0.6).project(camera);
  coreLabel.style.transform = `translate(${Math.round((v.x * 0.5 + 0.5) * w - coreLabel.offsetWidth / 2)}px, ${Math.round((-v.y * 0.5 + 0.5) * h)}px)`;
}

// ------------------------------------------------------------------ the screen (2D canvas)
function series(key, host) {
  return ((history[key] || {})[host] || []);
}

function trace(ctx, pts, box, color, { fill = false, threshold = null } = {}) {
  const { x, y, w, h } = box;
  ctx.strokeStyle = C.grid;
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) { ctx.beginPath(); ctx.moveTo(x, y + (h * i) / 4); ctx.lineTo(x + w, y + (h * i) / 4); ctx.stroke(); }
  for (let i = 0; i <= 10; i++) { ctx.beginPath(); ctx.moveTo(x + (w * i) / 10, y); ctx.lineTo(x + (w * i) / 10, y + h); ctx.stroke(); }
  if (threshold != null) {
    ctx.setLineDash([10, 12]);
    ctx.strokeStyle = "rgba(238, 242, 244, 0.35)";
    ctx.beginPath(); ctx.moveTo(x, y + h * (1 - threshold)); ctx.lineTo(x + w, y + h * (1 - threshold)); ctx.stroke();
    ctx.setLineDash([]);
  }
  if (pts.length < 2) return;
  const t1 = Math.max(Date.now() / 1000 - 60, pts[pts.length - 1][0]);
  const t0 = t1 - WINDOW_S;
  const xy = pts.filter(([t]) => t >= t0).map(([t, val]) => [
    x + ((t - t0) / WINDOW_S) * w, y + h * (1 - Math.max(0, Math.min(1, val))),
  ]);
  if (xy.length < 2) return;
  if (fill) {
    ctx.beginPath();
    ctx.moveTo(xy[0][0], y + h);
    for (const [px, py] of xy) ctx.lineTo(px, py);
    ctx.lineTo(xy[xy.length - 1][0], y + h);
    ctx.closePath();
    ctx.fillStyle = `${color}2e`;
    ctx.fill();
  }
  ctx.beginPath();
  xy.forEach(([px, py], i) => (i ? ctx.lineTo(px, py) : ctx.moveTo(px, py)));
  ctx.strokeStyle = color;
  ctx.lineWidth = fill ? 5 : 4;
  ctx.lineJoin = "round";
  ctx.shadowColor = color;
  ctx.shadowBlur = 12;
  ctx.stroke();
  ctx.shadowBlur = 0;
  const [lx, ly] = xy[xy.length - 1];
  ctx.fillStyle = color;
  ctx.beginPath(); ctx.arc(lx, ly, 7, 0, Math.PI * 2); ctx.fill();
}

function drawScreen(rack, h) {
  const { ctx, canvas } = rack;
  const W = canvas.width;
  const H = canvas.height;
  const statusColor = STATUS_COLOR[h.status] || C.dim;
  const learning = h.trained === false;
  const riskColor = learning ? C.dim : h.status === "healthy" ? C.risk : statusColor;
  ctx.fillStyle = C.screen;
  ctx.fillRect(0, 0, W, H);
  ctx.fillStyle = statusColor;
  ctx.fillRect(W * 0.2, 0, W * 0.6, 8); // the alarm bar

  // header: code, name, status
  ctx.fillStyle = C.ink;
  ctx.fillRect(36, 34, 112, 52);
  ctx.fillStyle = C.screen;
  ctx.font = `700 38px ${TEXT_FONT}`;
  ctx.textBaseline = "middle";
  ctx.fillText(CODES[h.id] || h.id, 48, 61);
  ctx.fillStyle = C.ink;
  ctx.font = `600 40px ${TEXT_FONT}`;
  ctx.fillText(h.name, 168, 52);
  ctx.fillStyle = C.muted;
  ctx.font = `400 28px ${TEXT_FONT}`;
  ctx.fillText((h.reason || "").slice(0, 46), 168, 88);
  ctx.textAlign = "right";
  ctx.fillStyle = statusColor;
  ctx.font = `700 40px ${TEXT_FONT}`;
  ctx.fillText(STATUS_WORDS[h.status] || h.status, W - 36, 58);
  ctx.textAlign = "left";

  // failure risk: label, trace, big number
  ctx.fillStyle = riskColor;
  ctx.font = `600 28px ${TEXT_FONT}`;
  ctx.fillText("Failure risk", 36, 136);
  ctx.fillStyle = C.dim;
  ctx.font = `400 24px ${TEXT_FONT}`;
  ctx.fillText("next 30 min", 200, 137);
  trace(ctx, learning ? [] : series("risk", h.id), { x: 36, y: 160, w: 680, h: 200 }, riskColor, { fill: true, threshold: 0.5 });
  ctx.textAlign = "right";
  ctx.fillStyle = riskColor;
  ctx.font = `700 168px ${NUM_FONT}`;
  const risk = learning || h.risk == null ? "--" : String(Math.round(h.risk * 100));
  const unitW = 46;
  ctx.fillText(risk, W - 36 - unitW, 268);
  ctx.font = `600 52px ${NUM_FONT}`;
  ctx.fillText("%", W - 36, 300);
  ctx.textAlign = "left";

  // CPU, memory, disk
  const rows = [["CPU", "cpu", C.cpu], ["Memory", "memory", C.memory], ["Disk", "disk", C.disk]];
  rows.forEach(([label, key, color], i) => {
    const y = 400 + i * 108;
    const val = h[key];
    const c = val != null && val >= 0.95 ? C.alarm : val != null && val >= 0.8 ? C.caution : color;
    ctx.strokeStyle = "rgba(42, 49, 56, 0.8)";
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(36, y - 14); ctx.lineTo(W - 36, y - 14); ctx.stroke();
    ctx.fillStyle = c;
    ctx.font = `600 26px ${TEXT_FONT}`;
    ctx.fillText(label, 36, y + 10);
    trace(ctx, series(key, h.id), { x: 36, y: y + 28, w: 680, h: 58 }, c);
    ctx.textAlign = "right";
    ctx.font = `600 86px ${NUM_FONT}`;
    ctx.fillText(val == null ? "--" : String(Math.round(val * 100)), W - 36 - 34, y + 58);
    ctx.font = `600 34px ${NUM_FONT}`;
    ctx.fillText("%", W - 36, y + 64);
    ctx.textAlign = "left";
  });

  // footer: forecast + API
  const soon = [["Disk", h.tte_disk_min], ["Memory", h.tte_memory_min]].filter(([, mins]) => mins != null).sort((a, b) => a[1] - b[1])[0];
  ctx.font = `400 26px ${TEXT_FONT}`;
  ctx.fillStyle = soon ? (soon[1] < 60 ? C.caution : C.ink) : C.risk;
  const fc = soon ? `${soon[0]} full in ${soon[1] < 90 ? `${Math.round(soon[1])} min` : `${(soon[1] / 60).toFixed(1)} h`}` : "Nothing is running out";
  ctx.fillText(fc, 36, H - 30);
  ctx.textAlign = "right";
  ctx.fillStyle = C.muted;
  ctx.fillText(h.app_up === 1 ? `API ${h.req_rate != null ? h.req_rate.toFixed(1) : "?"} req/s` : "API not answering", W - 36, H - 30);
  ctx.textAlign = "left";
  rack.texture.needsUpdate = true;
}

// ------------------------------------------------------------------ the AI core + data cables
const CORE_POS = new THREE.Vector3(0, 1.55, -1.7);
const core = new THREE.Group();
core.position.copy(CORE_POS);
scene.add(core);
const coreColor = new THREE.Color(C.risk);
const shell = new THREE.LineSegments(
  new THREE.EdgesGeometry(new THREE.IcosahedronGeometry(0.3, 1)),
  new THREE.LineBasicMaterial({ color: C.risk, transparent: true, opacity: 0.75, toneMapped: false }),
);
core.add(shell);
const heart = new THREE.Mesh(
  new THREE.IcosahedronGeometry(0.12, 2),
  new THREE.MeshBasicMaterial({ color: C.risk, toneMapped: false }),
);
core.add(heart);
const ring = new THREE.Mesh(
  new THREE.TorusGeometry(0.4, 0.006, 8, 96),
  new THREE.MeshBasicMaterial({ color: C.risk, transparent: true, opacity: 0.6, toneMapped: false }),
);
ring.rotation.x = Math.PI / 2.3;
core.add(ring);
const coreLight = new THREE.PointLight(C.risk, 3, 2.2, 2);
core.add(coreLight);
const pillar = new THREE.Mesh( // the plinth the core floats above
  new THREE.CylinderGeometry(0.28, 0.36, 0.12, 32),
  new THREE.MeshStandardMaterial({ color: 0x11171b, roughness: 0.3, metalness: 0.8 }),
);
pillar.position.set(CORE_POS.x, 0.06, CORE_POS.z);
scene.add(pillar);

const coreLabel = document.createElement("div");
coreLabel.className = "core-label";
coreLabel.textContent = "The AI";
coreLabel.title = "The AI: it reads both sites every 15 seconds and predicts failures";
document.getElementById("scene-labels").append(coreLabel);

const PACKETS = 5;
const cableMat = new THREE.MeshStandardMaterial({ color: 0x0d1215, roughness: 0.5, metalness: 0.6 });
const packetGeo = new THREE.SphereGeometry(0.035, 12, 12);
function makeCable(rackX) {
  // from the back of the rack, along the floor, then up into the plinth under the core
  const curve = new THREE.CatmullRomCurve3([
    new THREE.Vector3(rackX * 0.82, 0.03, -RACK.d / 2),
    new THREE.Vector3(rackX * 0.55, 0.03, -1.0),
    new THREE.Vector3(rackX * 0.18, 0.03, CORE_POS.z + 0.1),
    new THREE.Vector3(CORE_POS.x, 0.12, CORE_POS.z),
  ]);
  scene.add(new THREE.Mesh(new THREE.TubeGeometry(curve, 48, 0.03, 8), cableMat));
  const mat = new THREE.MeshBasicMaterial({ color: C.risk, toneMapped: false });
  const packets = Array.from({ length: PACKETS }, () => {
    const m = new THREE.Mesh(packetGeo, mat);
    scene.add(m);
    return m;
  });
  return { curve, mat, packets };
}

// ------------------------------------------------------------------ live data in
function applyState() {
  if (!state || !state.hosts) return;
  const hosts = state.hosts;
  const gap = 2.4;
  hosts.forEach((h, i) => {
    if (!racks.has(h.id)) {
      const x = (i - (hosts.length - 1) / 2) * gap;
      racks.set(h.id, { ...makeRack(h.id, x), cable: makeCable(x) });
    }
    const rack = racks.get(h.id);
    rack.cable.mat.color.set(STATUS_COLOR[h.status] || C.dim);
    for (const pk of rack.cable.packets) pk.visible = h.status !== "failing"; // a down site sends nothing
    rack.status = h.status;
    rack.cpu = h.cpu || 0;
    const color = new THREE.Color(STATUS_COLOR[h.status] || C.dim);
    rack.statusMat.color.copy(color);
    rack.edges.material.color.copy(color);
    rack.glow.color.copy(color);
    rack.halo.color.copy(color);
    drawScreen(rack, h);
    updateLabel(rack, h);
  });
  // the core: the colour of the worst site; its pulse quickens with the highest risk
  const rank = { failing: 3, at_risk: 2, healthy: 1, unknown: 0 };
  const worst = hosts.reduce((a, h) => ((rank[h.status] || 0) > (rank[a] || 0) ? h.status : a), "unknown");
  coreColor.set(STATUS_COLOR[worst] || C.dim);
  shell.material.color.copy(coreColor);
  heart.material.color.copy(coreColor);
  ring.material.color.copy(coreColor);
  coreLight.color.copy(coreColor);
  core.userData.risk = Math.max(0, ...hosts.map((h) => (h.trained === false ? 0 : h.risk || 0)));
  container.setAttribute("aria-label", "3D view of the sites: " + hosts.map((h) =>
    `${h.name} ${STATUS_WORDS[h.status] || h.status}, failure risk ${h.risk == null ? "unknown" : `${Math.round(h.risk * 100)} percent`}`).join("; "));
}

document.addEventListener("pmims:state", (e) => { state = e.detail; applyState(); });
document.addEventListener("pmims:history", (e) => { history = e.detail || {}; applyState(); });

// ------------------------------------------------------------------ animation
const clock = new THREE.Clock();
let intro = reduceMotion ? 1 : 0;
let lastBlink = 0;
const ledOn = new THREE.Color();
const ledOff = new THREE.Color(0x0b1712);

function blinkLeds(t) {
  if (t - lastBlink < 0.12) return;
  lastBlink = t;
  for (const rack of racks.values()) {
    // busier CPU -> more LEDs change each tick; a down site's LEDs go dark red
    const activity = 0.04 + rack.cpu * 0.6;
    ledOn.set(rack.status === "failing" ? C.alarm : C.risk);
    for (let i = 0; i < rack.lit.length; i++) {
      if (reduceMotion ? i % 3 === 0 : Math.random() < activity) rack.lit[i] = reduceMotion ? 1 : rack.lit[i] ^ 1;
      rack.leds.setColorAt(i, rack.lit[i] ? ledOn : ledOff);
    }
    rack.leds.instanceColor.needsUpdate = true;
  }
}

function pulse(rack, t) {
  if (reduceMotion || rack.status === "healthy" || rack.status === "unknown") return 1;
  if (rack.status === "failing") return Math.floor(t / 0.3) % 2 ? 0.25 : 1; // flashing
  return 0.55 + 0.45 * Math.sin((t * Math.PI * 2) / 1.6); // pulsing
}

let lastDraw = 0;
function frame(now) {
  requestAnimationFrame(frame);
  // draw only when the 3D view is on screen, and at most 30 times a second: the blinking and
  // pulsing look the same, and the laptop's GPU does half the work
  if (document.hidden || root.dataset.view !== "3d" || !container.offsetParent) return;
  if (now - lastDraw < 32) return;
  lastDraw = now;
  const t = clock.getElapsedTime();
  if (intro < 1) { // the one orchestrated moment: the camera glides in once (about 2 s)
    intro = Math.min(1, t / 2);
    const e = 1 - (1 - intro) ** 3;
    camera.position.lerpVectors(START, HOME.pos, e);
  }
  blinkLeds(t);
  for (const rack of racks.values()) {
    const p = pulse(rack, t);
    rack.glow.intensity = 6 * p;
    rack.halo.intensity = 4 * p;
    rack.edges.material.opacity = 0.2 + 0.3 * p;
  }
  if (!reduceMotion) {
    const risk = core.userData.risk || 0;
    shell.rotation.y = t * 0.35;
    shell.rotation.x = t * 0.12;
    ring.rotation.z = -t * 0.5;
    core.position.y = CORE_POS.y + Math.sin(t * 1.3) * 0.05;
    const beat = 0.5 + 0.5 * Math.sin(t * Math.PI * 2 * (0.4 + risk * 1.6)); // faster with more risk
    heart.scale.setScalar(0.85 + beat * 0.3);
    coreLight.intensity = 2 + beat * 2.5;
  }
  for (const rack of racks.values()) { // data packets flowing from each site to the AI
    const { curve, packets } = rack.cable;
    packets.forEach((pk, i) => {
      const u = reduceMotion ? i / PACKETS : (t * 0.22 + i / PACKETS) % 1;
      curve.getPointAt(u, pk.position);
      pk.position.y += 0.03;
    });
  }
  controls.update();
  composer.render();
  placeLabels();
}

function resize() {
  const w = container.clientWidth;
  const h = container.clientHeight;
  if (!w || !h) return;
  renderer.setSize(w, h, false);
  composer.setSize(w, h);
  camera.aspect = w / h;
  // keep both racks in view on narrow screens: move the camera back (both racks need ~4.6 m
  // of width; at 5.2 m away the 34-degree view is that wide once the scene is 1.5x wider than tall)
  const back = Math.min(Math.max(1, 1.5 / (w / h)), 2.2);
  HOME.pos.set(0, 1.8, 5.2 * back);
  controls.maxDistance = Math.max(9.5, 5.2 * back + 1);
  camera.updateProjectionMatrix();
  fitBackdrop();
}
new ResizeObserver(resize).observe(container);

document.getElementById("scene-reset").addEventListener("click", () => {
  intro = reduceMotion ? 1 : 0.35;
  camera.position.copy(reduceMotion ? HOME.pos : camera.position);
  controls.target.copy(HOME.target);
  if (reduceMotion) controls.update();
  else {
    const from = camera.position.clone();
    let k = 0;
    const step = () => {
      k = Math.min(1, k + 0.05);
      camera.position.lerpVectors(from, HOME.pos, 1 - (1 - k) ** 3);
      if (k < 1) requestAnimationFrame(step);
    };
    intro = 1;
    step();
  }
});

applyState();
resize();
root.dataset.scene = "ready"; // CSS switches the live view to the 3D scene
document.dispatchEvent(new CustomEvent("pmims:view"));
requestAnimationFrame(frame);
