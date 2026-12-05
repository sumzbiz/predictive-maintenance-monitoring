// PMIMS Control Room - the 3D room behind the whole page (three.js, vendored, offline).
//
// Every tab sits inside one server room: a corridor of racks with blinking LEDs, light strips
// on the ceiling, a grid floor and drifting dust. It is scenery only (no data); the live racks
// with real data are in scene3d.js.
//   * switching tab glides the camera to another part of the room (the page's one big motion):
//     Live looks down the corridor, Results turns left, Incident history walks further in,
//     The AI turns right and looks up;
//   * the camera leans a little with the mouse, and the panels in front lean the other way
//     (CSS variables --lean-x / --lean-y), which gives the page its depth;
//   * night and day mode get their own colours; reduced motion = a still room, no glide.
// Without WebGL nothing happens: the page keeps its plain background.
import * as THREE from "three";

const root = document.documentElement;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const POSES = { // where the camera stands and looks, per tab
  live: { pos: [0, 1.7, 7], look: [0, 1.4, -12] },
  results: { pos: [-0.6, 1.8, 2], look: [-7, 1.5, -6] },
  history: { pos: [0, 2.3, -7], look: [0, 1.3, -24] },
  ai: { pos: [0.6, 1.6, 2], look: [7, 2.6, -6] },
};
const PALETTES = { // fog/background, rack metal, floor grid, light strips, LEDs
  night: { bg: 0x0b0f12, rack: 0x1b242b, grid: 0x1d3a3a, strip: 0x2fe0c0, led: 0x3df2a0, dust: 0x7fe9d0, edge: 0x2fe0c0 },
  day: { bg: 0xdedad7, rack: 0xc9c3bf, grid: 0xc4a9a3, strip: 0xffffff, led: 0x087a4e, dust: 0x9c8f8a, edge: 0x9d8c86 },
};

// no WebGL: this throws, the module stops here, and the page keeps its plain background
const renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: "low-power" });
renderer.setPixelRatio(1); // scenery behind glass: full resolution is not needed
renderer.outputColorSpace = THREE.SRGBColorSpace;
const canvas = renderer.domElement;
canvas.className = "room";
canvas.setAttribute("aria-hidden", "true");
document.body.prepend(canvas);

const scene = new THREE.Scene();
scene.fog = new THREE.Fog(0x0b0f12, 6, 34);
scene.background = new THREE.Color(0x0b0f12);
const camera = new THREE.PerspectiveCamera(50, 2, 0.1, 80);

// ------------------------------------------------------------------ the corridor
scene.add(new THREE.HemisphereLight(0xbfe9ff, 0x050708, 0.9));
const rackMat = new THREE.MeshStandardMaterial({ color: 0x1b242b, roughness: 0.55, metalness: 0.35 });
const edgeMat = new THREE.LineBasicMaterial({ color: 0x2fe0c0, transparent: true, opacity: 0.32 });
const ROWS = 14; // racks per side
const rackGeo = new THREE.BoxGeometry(1.1, 2.4, 1.0);
const racks = new THREE.InstancedMesh(rackGeo, rackMat, ROWS * 2);
const edgeGeo = new THREE.EdgesGeometry(rackGeo);
const m = new THREE.Matrix4();
let n = 0;
for (const side of [-1, 1]) {
  for (let i = 0; i < ROWS; i++) {
    const x = side * 4.6;
    const z = 2 - i * 1.25;
    m.makeTranslation(x, 1.2, z);
    racks.setMatrixAt(n++, m);
    const e = new THREE.LineSegments(edgeGeo, edgeMat);
    e.position.set(x, 1.2, z);
    scene.add(e);
  }
}
scene.add(racks);

// LEDs on the rack fronts (facing the corridor), blinking at random
const LEDS_PER_RACK = 18;
const ledGeo = new THREE.PlaneGeometry(0.05, 0.05);
const ledMat = new THREE.MeshBasicMaterial({ toneMapped: false });
const leds = new THREE.InstancedMesh(ledGeo, ledMat, ROWS * 2 * LEDS_PER_RACK);
const ledOn = new THREE.Color();
const ledOff = new THREE.Color();
n = 0;
for (const side of [-1, 1]) {
  for (let i = 0; i < ROWS; i++) {
    for (let k = 0; k < LEDS_PER_RACK; k++) {
      const z = 2 - i * 1.25 + ((k % 6) - 2.5) * 0.12;
      const y = 0.4 + Math.floor(k / 6) * 0.55 + Math.random() * 0.1;
      m.makeRotationY(-side * Math.PI / 2).setPosition(side * (4.6 - 0.56), y, z);
      leds.setMatrixAt(n, m);
      leds.setColorAt(n, ledOff);
      n++;
    }
  }
}
scene.add(leds);

// light strips on the ceiling, and their glow on the floor
const stripMat = new THREE.MeshBasicMaterial({ color: 0x2fe0c0, toneMapped: false });
const strips = new THREE.Group();
for (let i = 0; i < 9; i++) {
  const s = new THREE.Mesh(new THREE.PlaneGeometry(3.2, 0.12), stripMat);
  s.rotation.x = Math.PI / 2;
  s.position.set(0, 4.3, 3 - i * 3.6);
  strips.add(s);
}
scene.add(strips);

const grid = new THREE.GridHelper(60, 60, 0x1d3a3a, 0x1d3a3a);
grid.material.transparent = true;
grid.material.opacity = 0.55;
scene.add(grid);
const floor = new THREE.Mesh(
  new THREE.PlaneGeometry(60, 60),
  new THREE.MeshStandardMaterial({ color: 0x0b0f12, roughness: 0.3, metalness: 0.7 }),
);
floor.rotation.x = -Math.PI / 2;
floor.position.y = -0.01;
scene.add(floor);

// dust drifting slowly upwards in the light
const DUST = 420;
const dustPos = new Float32Array(DUST * 3);
for (let i = 0; i < DUST; i++) {
  dustPos[i * 3] = (Math.random() - 0.5) * 8;
  dustPos[i * 3 + 1] = Math.random() * 4.2;
  dustPos[i * 3 + 2] = 4 - Math.random() * 28;
}
const dustGeo = new THREE.BufferGeometry();
dustGeo.setAttribute("position", new THREE.BufferAttribute(dustPos, 3));
const dustMat = new THREE.PointsMaterial({ color: 0x7fe9d0, size: 0.035, transparent: true, opacity: 0.55, depthWrite: false });
scene.add(new THREE.Points(dustGeo, dustMat));

// ------------------------------------------------------------------ colours (night / day)
function applyTheme() {
  const p = PALETTES[root.dataset.theme === "day" ? "day" : "night"];
  scene.background.set(p.bg);
  scene.fog.color.set(p.bg);
  rackMat.color.set(p.rack);
  edgeMat.color.set(p.edge);
  grid.material.color.set(p.grid);
  floor.material.color.set(p.bg);
  stripMat.color.set(p.strip);
  dustMat.color.set(p.dust);
  ledOn.set(p.led);
  ledOff.set(p.rack).multiplyScalar(0.8);
}
new MutationObserver(applyTheme).observe(root, { attributes: true, attributeFilter: ["data-theme"] });
applyTheme();

// ------------------------------------------------------------------ camera: tab poses + lean
const cur = { pos: new THREE.Vector3(...POSES.live.pos), look: new THREE.Vector3(...POSES.live.look) };
const glide = { from: null, to: null, start: 0, ms: 1400 };
const lean = { x: 0, y: 0, tx: 0, ty: 0 };

function tabNow() {
  const sel = document.querySelector('.tab[aria-selected="true"]');
  return (sel && sel.dataset.tab) || "live";
}
function goTo(tab) {
  const p = POSES[tab] || POSES.live;
  const to = { pos: new THREE.Vector3(...p.pos), look: new THREE.Vector3(...p.look) };
  if (reduceMotion) { cur.pos.copy(to.pos); cur.look.copy(to.look); return; }
  glide.from = { pos: cur.pos.clone(), look: cur.look.clone() };
  glide.to = to;
  glide.start = performance.now();
}
// follow the selected tab (app.js changes aria-selected on the tab buttons)
for (const tab of document.querySelectorAll(".tab")) {
  new MutationObserver(() => goTo(tabNow())).observe(tab, { attributes: true, attributeFilter: ["aria-selected"] });
}
{ // the first view: arrive from further back
  const p = POSES[tabNow()] || POSES.live;
  cur.pos.set(p.pos[0], p.pos[1] + 0.6, p.pos[2] + 5);
  cur.look.set(...p.look);
  goTo(tabNow());
}

if (!reduceMotion) {
  window.addEventListener("pointermove", (e) => {
    lean.tx = (e.clientX / window.innerWidth) * 2 - 1;
    lean.ty = (e.clientY / window.innerHeight) * 2 - 1;
  }, { passive: true });
}

// ------------------------------------------------------------------ animation
const ease = (k) => (k < 0.5 ? 4 * k * k * k : 1 - (-2 * k + 2) ** 3 / 2);
const look = new THREE.Vector3();
let last = 0;
let lastBlink = 0;

function frame(now) {
  requestAnimationFrame(frame);
  if (document.hidden || now - last < 32) return; // at most ~30 frames a second
  last = now;

  if (glide.to) {
    const k = Math.min(1, (now - glide.start) / glide.ms);
    const e = ease(k);
    cur.pos.lerpVectors(glide.from.pos, glide.to.pos, e);
    cur.look.lerpVectors(glide.from.look, glide.to.look, e);
    if (k === 1) glide.to = null;
  }
  // lean: the camera moves a little with the mouse; the panels lean the opposite way (CSS)
  lean.x += (lean.tx - lean.x) * 0.06;
  lean.y += (lean.ty - lean.y) * 0.06;
  const lx = lean.x.toFixed(3);
  const ly = lean.y.toFixed(3);
  if (lx !== lean.cssX || ly !== lean.cssY) { // only when it moved: each change restyles the page
    lean.cssX = lx;
    lean.cssY = ly;
    root.style.setProperty("--lean-x", lx);
    root.style.setProperty("--lean-y", ly);
  }
  camera.position.set(cur.pos.x + lean.x * 0.35, cur.pos.y - lean.y * 0.18, cur.pos.z);
  look.copy(cur.look);
  camera.lookAt(look);

  if (!reduceMotion) {
    const pos = dustGeo.attributes.position;
    for (let i = 0; i < DUST; i++) {
      let y = pos.getY(i) + 0.004;
      if (y > 4.2) y = 0;
      pos.setY(i, y);
    }
    pos.needsUpdate = true;
    if (now - lastBlink > 140) {
      lastBlink = now;
      for (let i = 0; i < leds.count; i++) {
        if (Math.random() < 0.06) leds.setColorAt(i, Math.random() < 0.45 ? ledOn : ledOff);
      }
      leds.instanceColor.needsUpdate = true;
    }
  } else if (!lastBlink) { // still room: a fixed pattern of lit LEDs
    lastBlink = 1;
    for (let i = 0; i < leds.count; i++) leds.setColorAt(i, i % 4 === 0 ? ledOn : ledOff);
    leds.instanceColor.needsUpdate = true;
  }
  renderer.render(scene, camera);
}

function resize() {
  renderer.setSize(window.innerWidth, window.innerHeight, false);
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
}
window.addEventListener("resize", resize);
resize();
root.dataset.room = "ready"; // CSS: glass panels over the room instead of solid ones
requestAnimationFrame(frame);
