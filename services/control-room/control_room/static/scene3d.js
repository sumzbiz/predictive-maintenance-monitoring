// PMIMS Control Room - the forecast map (three.js, kept in /static/vendor so it works offline).
//
// PMIMS is a weather service for websites: a failure is a storm, and the AI is the radar that
// sees it coming. This 3D map is the hero of the live view:
//   * an island at night; each site is a lit city on a hill (LIVE and COPY);
//   * above each city a cloud system builds with the site's failure risk; rain starts with a
//     warning; when the site is down there is lightning and the city's windows go dark;
//   * in the middle stands the AI as a radar mast: its sweep passes over the cities and lights
//     up a radar echo in the risk colour (green -> yellow -> orange -> red);
//   * forecast cards at the sides (HTML, so the text is sharp) carry the numbers, the last 30
//     minutes of risk, CPU/memory/disk, the outlook and a real "Open website" link.
// Everything is driven by the same live data as the flat monitors (app.js sends "pmims:state"
// and "pmims:history"). Without WebGL the flat monitors stay (data-scene is never "ready").
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/addons/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";
import { Reflector } from "three/addons/objects/Reflector.js";

const root = document.documentElement;
const container = document.getElementById("scene");
const labels = document.getElementById("scene-labels");
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const STATUS_COLOR = { healthy: "#8fd8ff", at_risk: "#ffb347", failing: "#ff5468", unknown: "#5b7386" };
const CODES = { cliens: "LIVE", "cliens-local": "COPY" };
const WINDOW_S = 1800;
const RADAR_Y = 1.5; // the radar layer floats between the ground and the clouds
const CLOUD_Y = 2.55;
const HOME = { pos: new THREE.Vector3(0, 6.0, 9.4), target: new THREE.Vector3(0, 0.9, 0) };
const START = new THREE.Vector3(0, 15, 5); // the opening shot: coming down from high above

// radar colour for a failure risk 0..1 (the colours of a weather radar)
function radarColor(r) {
  if (r >= 0.8) return "#ff4d5e";
  if (r >= 0.5) return "#ff9f43";
  if (r >= 0.3) return "#f5d547";
  return "#3ddc84";
}

let state = window.PMIMS_STATE || null;
let history = window.PMIMS_HISTORY || {};
const cities = new Map(); // host id -> city

// ------------------------------------------------------------------ renderer, camera, glow
let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "low-power" });
} catch (err) {
  root.dataset.webgl = "no"; // no 3D on this computer: the flat monitors stay
  document.dispatchEvent(new CustomEvent("pmims:view"));
  throw err;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 1.1;
renderer.domElement.className = "scene__canvas";
renderer.domElement.setAttribute("aria-hidden", "true");
container.prepend(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x061220);
scene.fog = new THREE.Fog(0x061220, 13, 30);
const camera = new THREE.PerspectiveCamera(38, 2, 0.1, 100);
camera.position.copy(reduceMotion ? HOME.pos : START);

// bloom: city lights, the radar, lightning and the beacons glow like real light
const composer = new EffectComposer(renderer);
composer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
composer.addPass(new RenderPass(scene, camera));
const bloom = new UnrealBloomPass(new THREE.Vector2(512, 512), 0.7, 0.4, 0.82);
composer.addPass(bloom);
composer.addPass(new OutputPass());

const controls = new OrbitControls(camera, renderer.domElement);
controls.target.copy(HOME.target);
controls.enableDamping = true;
controls.dampingFactor = 0.08;
controls.enablePan = false;
controls.minDistance = 6;
controls.maxDistance = 17;
controls.minPolarAngle = 0.45; // from nearly overhead (a weather map) ...
controls.maxPolarAngle = 1.25; // ... to a low view over the sea, never under it
controls.minAzimuthAngle = -0.8;
controls.maxAzimuthAngle = 0.8;
controls.update();

// ------------------------------------------------------------------ light
const hemi = new THREE.HemisphereLight(0x8fb8d8, 0x061220, 0.9);
scene.add(hemi);
const moon = new THREE.DirectionalLight(0xbcd7ff, 1.4); // the moon at night, the sun by day
moon.position.set(-6, 8, 4);
scene.add(moon);

// ------------------------------------------------------------------ night and day
// Night mode shows the map at night, day mode in daylight. Switching blends between the two in
// 1.6 s and passes through a warm dusk on the way: a sunset (to night) or a sunrise (to day).
const NIGHT = {
  bg: "#061220", hemiSky: "#8fb8d8", hemiGround: "#061220", hemi: 0.9, sunColor: "#bcd7ff", sun: 1.4,
  sea: "#3a5468", tint: "#06182a", tintOp: 0.55, grid: 0.35, building: "#14222e", windows: 1,
  cloudLight: "#dfe9f2", cloudDark: "#2b3644", rain: "#9fc6e2", radar: "#8fd8ff", dome: "#bfe6ff", bloom: 0.7, exposure: 1.1,
};
const DAY = {
  bg: "#cfe2ef", hemiSky: "#ffffff", hemiGround: "#6f8f6a", hemi: 1.5, sunColor: "#fff2dc", sun: 2.6,
  sea: "#a9d3e6", tint: "#3f97c2", tintOp: 0.42, grid: 0.16, building: "#e8edf1", windows: 0.06,
  cloudLight: "#ffffff", cloudDark: "#4c5866", rain: "#47708f", radar: "#0b4f7a", dome: "#0b6fa8", bloom: 0.16, exposure: 1.0,
};
const DUSK = new THREE.Color("#f0a070");
const isDay = () => root.dataset.theme === "day";
const sky = { k: isDay() ? 1 : 0, target: isDay() ? 1 : 0, building: new THREE.Color(), rain: new THREE.Color(), cloudLight: new THREE.Color(), cloudDark: new THREE.Color() };
const cA = new THREE.Color(), cB = new THREE.Color();
function mixColor(key, k, out = new THREE.Color()) { return out.copy(cA.set(NIGHT[key])).lerp(cB.set(DAY[key]), k); }
const mixNum = (key, k) => NIGHT[key] + (DAY[key] - NIGHT[key]) * k;


// A small value-noise (no library): smooth random hills, the same every load (seeded).
function hash(x, y) {
  const s = Math.sin(x * 127.1 + y * 311.7) * 43758.5453;
  return s - Math.floor(s);
}
function noise(x, y) {
  const xi = Math.floor(x), yi = Math.floor(y);
  const xf = x - xi, yf = y - yi;
  const u = xf * xf * (3 - 2 * xf), v = yf * yf * (3 - 2 * yf);
  const a = hash(xi, yi), b = hash(xi + 1, yi), c = hash(xi, yi + 1), d = hash(xi + 1, yi + 1);
  return a + (b - a) * u + (c - a) * v + (a - b - c + d) * u * v;
}
function fbm(x, y) {
  let f = 0, amp = 0.5, freq = 1;
  for (let i = 0; i < 4; i++) { f += amp * noise(x * freq, y * freq); amp *= 0.5; freq *= 2.03; }
  return f;
}

const CITY_SPOTS = [[-2.7, 0.5], [2.7, -0.3], [0.2, -2.4]]; // x, z on the island (a third site fits too)
const MAST = new THREE.Vector2(0, 1.1); // where the AI's radar mast stands

function height(x, z) {
  const e = Math.sqrt((x / 6.4) ** 2 + (z / 3.9) ** 2); // 0 in the middle, 1 at the coast
  const island = THREE.MathUtils.smoothstep(1.05, 0.3, e);
  let h = (fbm(x * 0.38 + 3, z * 0.38 + 7) * 0.9 + 0.1) * island;
  for (const [cx, cz] of CITY_SPOTS) h += 0.55 * Math.exp(-((x - cx) ** 2 + (z - cz) ** 2) / 1.1) * island;
  return h - 0.32 * (1 - island) - 0.06;
}

// a topographic map: height bands in steps, faceted. At night: shades of blue up to a snowy
// grey; by day: shallows, a sandy coast, green hills, rocky tops.
const BANDS_NIGHT = ["#0f2d44", "#16405a", "#1e5270", "#2b6584", "#3f7a97", "#5c92ab", "#86afc2"].map((c) => new THREE.Color(c));
const BANDS_DAY = ["#6fb1cc", "#e6d6a8", "#b3d495", "#8fc078", "#6fa863", "#568b52", "#aab59c"].map((c) => new THREE.Color(c));
const terrainGeo = new THREE.PlaneGeometry(16, 10, 170, 110);
terrainGeo.rotateX(-Math.PI / 2);
const bandOf = new Uint8Array(terrainGeo.attributes.position.count); // each corner's height band
{
  const pos = terrainGeo.attributes.position;
  for (let i = 0; i < pos.count; i++) {
    const h = height(pos.getX(i), pos.getZ(i));
    pos.setY(i, h);
    bandOf[i] = Math.max(0, Math.min(BANDS_NIGHT.length - 1, Math.floor(h / 0.14)));
  }
  terrainGeo.setAttribute("color", new THREE.BufferAttribute(new Float32Array(pos.count * 3), 3));
  terrainGeo.computeVertexNormals();
}
function paintTerrain(k) { // k: 0 = night, 1 = day
  const bands = BANDS_NIGHT.map((c, i) => c.clone().lerp(BANDS_DAY[i], k));
  const col = terrainGeo.attributes.color;
  for (let i = 0; i < bandOf.length; i++) { const b = bands[bandOf[i]]; col.setXYZ(i, b.r, b.g, b.b); }
  col.needsUpdate = true;
}
const terrain = new THREE.Mesh(terrainGeo, new THREE.MeshStandardMaterial({ vertexColors: true, flatShading: true, roughness: 0.9, metalness: 0.05 }));
scene.add(terrain);

// the sea: a dark mirror around the island (it reflects the lightning and the city lights)
const sea = new Reflector(new THREE.PlaneGeometry(60, 60), { textureWidth: 1024, textureHeight: 1024, color: 0x3a5468, clipBias: 0.003 });
sea.rotation.x = -Math.PI / 2;
scene.add(sea);
const seaTint = new THREE.Mesh(new THREE.PlaneGeometry(60, 60), new THREE.MeshBasicMaterial({ color: 0x06182a, transparent: true, opacity: 0.55, depthWrite: false }));
seaTint.rotation.x = -Math.PI / 2;
seaTint.position.y = 0.005;
scene.add(seaTint);

// map grid: latitude/longitude lines on the sea
const graticule = new THREE.GridHelper(40, 40, 0x2f5674, 0x1a3550);
graticule.material.transparent = true;
graticule.material.opacity = 0.35;
graticule.position.y = 0.01;
scene.add(graticule);

// ------------------------------------------------------------------ textures drawn in code
function canvasTexture(size, draw) {
  const c = document.createElement("canvas");
  c.width = c.height = size;
  draw(c.getContext("2d"), size);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}
// a soft cloud puff: a few overlapping blurred circles
const puffTexture = canvasTexture(128, (ctx, s) => {
  for (let i = 0; i < 7; i++) {
    const x = s / 2 + (Math.random() - 0.5) * s * 0.35;
    const y = s / 2 + (Math.random() - 0.5) * s * 0.25;
    const r = s * (0.18 + Math.random() * 0.16);
    const g = ctx.createRadialGradient(x, y, 0, x, y, r);
    g.addColorStop(0, "rgba(255,255,255,0.55)");
    g.addColorStop(1, "rgba(255,255,255,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, s, s);
  }
});
// lit windows for the buildings
const windowsTexture = canvasTexture(64, (ctx, s) => {
  ctx.fillStyle = "#000";
  ctx.fillRect(0, 0, s, s);
  for (let y = 4; y < s - 4; y += 7) {
    for (let x = 4; x < s - 4; x += 6) {
      if (Math.random() < 0.55) { ctx.fillStyle = Math.random() < 0.8 ? "#ffd59a" : "#cfe8ff"; ctx.fillRect(x, y, 3, 4); }
    }
  }
});
// a radar echo: a soft blob, brightest in the middle
const echoTexture = canvasTexture(128, (ctx, s) => {
  const g = ctx.createRadialGradient(s / 2, s / 2, 0, s / 2, s / 2, s / 2);
  g.addColorStop(0, "rgba(255,255,255,0.95)");
  g.addColorStop(0.45, "rgba(255,255,255,0.45)");
  g.addColorStop(1, "rgba(255,255,255,0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, s, s);
});
// the radar sweep: a bright leading edge fading behind it
const sweepTexture = canvasTexture(256, (ctx, s) => {
  const g = ctx.createConicGradient(0, s / 2, s / 2);
  g.addColorStop(0, "rgba(143,216,255,0.9)"); // drawn strong; the material's opacity tones it down at night
  g.addColorStop(0.05, "rgba(143,216,255,0.21)");
  g.addColorStop(0.11, "rgba(143,216,255,0)");
  g.addColorStop(1, "rgba(143,216,255,0)");
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(s / 2, s / 2, s / 2, 0, Math.PI * 2);
  ctx.fill();
});

function setSky(k) {
  sky.k = k;
  const dusk = Math.sin(Math.PI * k) * 0.45; // 0 at night and by day, warmest half way
  const bg = mixColor("bg", k).lerp(DUSK, dusk);
  scene.background.copy(bg);
  scene.fog.color.copy(bg);
  hemi.color.copy(mixColor("hemiSky", k));
  hemi.groundColor.copy(mixColor("hemiGround", k));
  hemi.intensity = mixNum("hemi", k);
  moon.color.copy(mixColor("sunColor", k).lerp(DUSK, dusk));
  moon.intensity = mixNum("sun", k);
  moon.position.set(-6 + 11 * k, 8 + 2 * k, 4 - k);
  sea.material.uniforms.color.value.copy(mixColor("sea", k));
  seaTint.material.color.copy(mixColor("tint", k));
  seaTint.material.opacity = mixNum("tintOp", k);
  graticule.material.opacity = mixNum("grid", k);
  mixColor("building", k, sky.building);
  mixColor("rain", k, sky.rain);
  mixColor("cloudLight", k, sky.cloudLight);
  mixColor("cloudDark", k, sky.cloudDark);
  ringMat.color.copy(mixColor("radar", k));
  ringMat.opacity = 0.16 + 0.14 * k;
  dome.material.color.copy(mixColor("dome", k));
  const blending = k > 0.5 ? THREE.NormalBlending : THREE.AdditiveBlending; // light adds up at night; ink by day
  for (const m of radarMats) if (m.blending !== blending) { m.blending = blending; m.needsUpdate = true; }
  sweep.material.color.copy(mixColor("radar", k)).lerp(cA.set("#ffffff"), 1 - k);
  sweep.material.opacity = 0.47 + 0.4 * k; // ink by day needs more than light at night
  bloom.strength = mixNum("bloom", k);
  renderer.toneMappingExposure = mixNum("exposure", k);
  for (const city of cities.values()) {
    city.windows.color.copy(sky.building);
    city.rain.material.color.copy(sky.rain);
  }
  paintTerrain(k);
}
new MutationObserver(() => {
  sky.target = isDay() ? 1 : 0;
  if (reduceMotion || root.dataset.view !== "3d" || !container.offsetParent) setSky(sky.target); // nobody sees it: no sunset
}).observe(root, { attributes: true, attributeFilter: ["data-theme"] });

// ------------------------------------------------------------------ the AI: a radar mast
const mastBase = height(MAST.x, MAST.y);
const mastMat = new THREE.MeshStandardMaterial({ color: 0x9fb7c9, roughness: 0.4, metalness: 0.7 });
const mast = new THREE.Mesh(new THREE.CylinderGeometry(0.025, 0.06, RADAR_Y - mastBase, 10), mastMat);
mast.position.set(MAST.x, mastBase + (RADAR_Y - mastBase) / 2, MAST.y);
scene.add(mast);
const dome = new THREE.Mesh(new THREE.SphereGeometry(0.12, 24, 16), new THREE.MeshBasicMaterial({ color: 0xbfe6ff, toneMapped: false }));
const radarMats = []; // the sweep and the echoes: glowing light at night, printed ink by day
dome.position.set(MAST.x, RADAR_Y, MAST.y);
scene.add(dome);

const radar = new THREE.Group(); // range rings, the sweep and the echoes, centred on the mast
radar.position.set(MAST.x, RADAR_Y, MAST.y);
scene.add(radar);
const ringMat = new THREE.LineBasicMaterial({ color: 0x8fd8ff, transparent: true, opacity: 0.16 });
for (const r of [1.4, 2.8, 4.2]) {
  const pts = Array.from({ length: 97 }, (_, i) => new THREE.Vector3(Math.cos((i / 96) * Math.PI * 2) * r, 0, Math.sin((i / 96) * Math.PI * 2) * r));
  radar.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(pts), ringMat));
}
const sweep = new THREE.Mesh(
  new THREE.CircleGeometry(4.6, 96),
  new THREE.MeshBasicMaterial({ map: sweepTexture, transparent: true, depthWrite: false, side: THREE.DoubleSide, blending: THREE.AdditiveBlending }),
);
radarMats.push(sweep.material);
sweep.rotation.x = -Math.PI / 2;
radar.add(sweep);

const aiLabel = document.createElement("div");
aiLabel.className = "core-label";
aiLabel.textContent = "The AI (radar)";
aiLabel.title = "The AI reads both sites every 15 seconds and forecasts failures, like a weather radar";
labels.append(aiLabel);

// ------------------------------------------------------------------ a city with its weather
const CLOUD_PUFFS = 46;
const RAIN = 260;
const BUILDINGS = 16;

function makeCity(host, index) {
  const [cx, cz] = CITY_SPOTS[index % CITY_SPOTS.length];
  const ground = height(cx, cz);
  const group = new THREE.Group();
  group.position.set(cx, 0, cz);
  scene.add(group);

  // buildings with lit windows (their brightness tells the status: dark = outage)
  const windows = new THREE.MeshStandardMaterial({
    color: sky.building.clone(), roughness: 0.6, metalness: 0.3, emissive: 0xffffff, emissiveMap: windowsTexture, emissiveIntensity: 1.6,
  });
  const blocks = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), windows, BUILDINGS);
  const m = new THREE.Matrix4();
  let tallest = { h: 0, x: 0, z: 0 };
  for (let i = 0; i < BUILDINGS; i++) {
    const a = (i / BUILDINGS) * Math.PI * 2 + Math.random() * 0.4;
    const r = Math.sqrt(Math.random()) * 0.6;
    const x = Math.cos(a) * r, z = Math.sin(a) * r;
    const h = 0.16 + Math.random() * 0.42 * (1 - r);
    const w = 0.12 + Math.random() * 0.1;
    const y = height(cx + x, cz + z);
    m.compose(new THREE.Vector3(x, y + h / 2 - 0.02, z), new THREE.Quaternion(), new THREE.Vector3(w, h, w));
    blocks.setMatrixAt(i, m);
    if (h > tallest.h) tallest = { h: y + h, x, z };
  }
  group.add(blocks);
  const glow = new THREE.PointLight(0xffc98a, 2.2, 2.2, 2);
  glow.position.set(0, ground + 0.35, 0);
  group.add(glow);
  const beacon = new THREE.Mesh(new THREE.SphereGeometry(0.035, 12, 12), new THREE.MeshBasicMaterial({ color: STATUS_COLOR.healthy, toneMapped: false }));
  beacon.position.set(tallest.x, tallest.h + 0.05, tallest.z);
  group.add(beacon);

  // the radar echo under the cloud, on the radar layer
  const echo = new THREE.Mesh(
    new THREE.CircleGeometry(1.05, 48),
    new THREE.MeshBasicMaterial({ map: echoTexture, color: radarColor(0), transparent: true, opacity: 0, depthWrite: false, blending: THREE.AdditiveBlending }),
  );
  echo.rotation.x = -Math.PI / 2;
  echo.position.set(cx, RADAR_Y + 0.01, cz);
  scene.add(echo);
  radarMats.push(echo.material);

  // the cloud: puffs (sprites) that appear, grow and darken as the risk rises
  const cloud = new THREE.Group();
  cloud.position.set(cx, CLOUD_Y, cz);
  scene.add(cloud);
  const puffs = [];
  for (let i = 0; i < CLOUD_PUFFS; i++) {
    const mat = new THREE.SpriteMaterial({ map: puffTexture, transparent: true, depthWrite: false, opacity: 0 });
    const s = new THREE.Sprite(mat);
    const a = Math.random() * Math.PI * 2;
    const r = Math.sqrt(Math.random());
    s.userData = { a, r, y: (Math.random() - 0.3) * 0.35, size: 0.7 + Math.random() * 0.7, order: Math.random() };
    cloud.add(s);
    puffs.push(s);
  }
  puffs.sort((p, q) => p.userData.order - q.userData.order); // the first puffs show at low risk

  // rain: short falling lines between the cloud and the ground
  const rainPos = new Float32Array(RAIN * 6);
  for (let i = 0; i < RAIN; i++) resetDrop(rainPos, i, ground, true);
  const rainGeo = new THREE.BufferGeometry();
  rainGeo.setAttribute("position", new THREE.BufferAttribute(rainPos, 3));
  const rain = new THREE.LineSegments(rainGeo, new THREE.LineBasicMaterial({ color: sky.rain.clone(), transparent: true, opacity: 0 }));
  rain.position.set(cx, 0, cz);
  scene.add(rain);

  // lightning: a jagged bolt and a flash of light inside the cloud
  const bolt = new THREE.Line(new THREE.BufferGeometry(), new THREE.LineBasicMaterial({ color: 0xe8f3ff, toneMapped: false }));
  bolt.visible = false;
  scene.add(bolt);
  const flash = new THREE.PointLight(0xcfe6ff, 0, 7, 1.6);
  flash.position.set(cx, CLOUD_Y - 0.2, cz);
  scene.add(flash);

  const card = makeCard(host);
  if (sky.k > 0.5) { echo.material.blending = THREE.NormalBlending; }
  return {
    host, cx, cz, ground, windows, glow, beacon, echo, cloud, puffs, rain, rainPos, bolt, flash, card,
    status: "unknown", risk: 0, shown: 0, echoBoost: 0, nextBolt: 0, boltOff: 0,
  };
}

function resetDrop(arr, i, ground, anywhere) {
  const a = Math.random() * Math.PI * 2;
  const r = Math.sqrt(Math.random()) * 0.9;
  const top = CLOUD_Y - 0.25;
  const y = anywhere ? ground + Math.random() * (top - ground) : top;
  const x = Math.cos(a) * r, z = Math.sin(a) * r;
  arr.set([x, y, z, x - 0.01, y - 0.14, z], i * 6);
}

// ------------------------------------------------------------------ forecast cards (HTML)
const ICONS = {
  sun: '<circle cx="12" cy="12" r="4.5"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6"/>',
  cloud: '<path d="M7 18h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 18z"/>',
  rain: '<path d="M7 15h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 15z"/><path d="M9 18l-1 2.5M13 18l-1 2.5M17 18l-1 2.5"/>',
  storm: '<path d="M7 14h10.5a4 4 0 0 0 .4-8 6 6 0 0 0-11.6 1.4A3.4 3.4 0 0 0 7 14z"/><path d="M12.5 13.5 10 18h3l-2 4"/>',
  unknown: '<circle cx="12" cy="12" r="8"/><path d="M9.8 9.6a2.3 2.3 0 1 1 3 2.2c-.6.2-.8.6-.8 1.2M12 16v.1"/>',
};

function weatherOf(h) {
  if (h.trained === false) return { icon: "unknown", word: "Still learning" };
  if (h.status === "failing") return { icon: "storm", word: "Storm: site down" };
  if (h.status === "at_risk") return { icon: "rain", word: "Storm warning" };
  if (h.status === "unknown") return { icon: "unknown", word: "No data" };
  return (h.risk || 0) >= 0.15 ? { icon: "cloud", word: "A few clouds" } : { icon: "sun", word: "Clear skies" };
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function makeCard(host) {
  const card = el("article", "fc");
  card.id = `fc-${host}`;
  card.dataset.status = "unknown";
  const head = el("header", "fc__head");
  const name = el("span", "fc__name", "");
  head.append(el("span", "fc__id", CODES[host] || host.toUpperCase()), name);
  const now = el("p", "fc__now");
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("class", "fc__icon");
  icon.setAttribute("aria-hidden", "true");
  const cond = el("span", "fc__cond", "");
  now.append(icon, cond);
  const risk = el("p", "fc__risk");
  const num = el("span", "fc__num", "--");
  risk.append(num, el("span", "fc__pct", "%"));
  const riskLabel = el("p", "fc__risklabel", "chance of failure in the next 30 min");
  const pctEl = risk.lastChild;
  const spark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  spark.setAttribute("viewBox", "0 0 200 36");
  spark.setAttribute("preserveAspectRatio", "none");
  spark.setAttribute("class", "fc__spark");
  spark.setAttribute("aria-hidden", "true");
  spark.innerHTML = '<line class="fc__half" x1="0" y1="18" x2="200" y2="18"/><path class="fc__area"/><polyline class="fc__line"/>';
  const stats = el("dl", "fc__stats");
  const statEls = {};
  for (const [key, label] of [["cpu", "CPU"], ["memory", "Memory"], ["disk", "Disk"]]) {
    const d = el("div", `fc__stat fc__stat--${key}`);
    const dd = el("dd", "", "--");
    d.append(el("dt", "", label), dd);
    stats.append(d);
    statEls[key] = dd;
  }
  const outlook = el("p", "fc__outlook", "");
  const visit = el("a", "visit");
  visit.target = "_blank";
  visit.rel = "noopener noreferrer";
  visit.hidden = true;
  visit.append("Open", el("span", "visit__more", " website"));
  card.append(head, now, risk, riskLabel, spark, stats, outlook, visit);
  labels.append(card);
  return { card, name, icon, cond, num, pctEl, riskLabel, spark, statEls, outlook, visit };
}

function pct(v) { return v == null ? "--" : String(Math.round(v * 100)); }

function updateCard(city, h) {
  const c = city.card;
  c.card.dataset.status = h.status;
  c.card.classList.toggle("fc--learning", h.trained === false);
  c.name.textContent = h.name;
  const w = weatherOf(h);
  c.icon.innerHTML = ICONS[w.icon];
  c.cond.textContent = w.word;
  // a site that is down is past forecasting: say so instead of showing a chance
  const down = h.status === "failing";
  c.num.textContent = down ? "Down" : h.trained === false ? "--" : pct(h.risk);
  c.pctEl.hidden = down;
  c.riskLabel.textContent = down ? "the failure is happening now" : "chance of failure in the next 30 min";
  c.card.style.setProperty("--radar", h.trained === false ? "#5b7386" : radarColor(h.risk || 0));
  for (const k of ["cpu", "memory", "disk"]) c.statEls[k].textContent = h[k] == null ? "--" : `${pct(h[k])}%`;
  const soon = [["Disk", h.tte_disk_min], ["Memory", h.tte_memory_min]].filter(([, m]) => m != null).sort((a, b) => a[1] - b[1])[0];
  c.outlook.textContent = h.status === "failing" ? `Right now: ${h.reason}`
    : soon ? `${soon[0]} full in ${soon[1] < 90 ? `${Math.round(soon[1])} min` : `${(soon[1] / 60).toFixed(1)} h`}`
      : h.reason || "Nothing is running out";
  c.outlook.classList.toggle("fc__outlook--soon", Boolean(soon && soon[1] < 60) || h.status === "failing");
  const url = typeof h.url === "string" && /^https?:\/\//.test(h.url) ? h.url : null;
  c.visit.hidden = !url;
  if (url && c.visit.getAttribute("href") !== url) {
    c.visit.href = url;
    c.visit.title = `${url} (opens in a new tab)`;
    c.visit.setAttribute("aria-label", `Open the ${h.name} in a new tab`);
  }
  // the last 30 minutes of risk, like the hourly line of a weather app
  const pts = ((history.risk || {})[h.id] || []);
  const t1 = Math.max(Date.now() / 1000 - 60, pts.length ? pts[pts.length - 1][0] : 0);
  const xy = h.trained === false ? [] : pts.filter(([t]) => t >= t1 - WINDOW_S).map(([t, val]) => [((t - (t1 - WINDOW_S)) / WINDOW_S) * 200, 34 - Math.max(0, Math.min(1, val)) * 32]);
  c.spark.querySelector(".fc__line").setAttribute("points", xy.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" "));
  c.spark.querySelector(".fc__area").setAttribute("d", xy.length > 1 ? `M${xy[0][0].toFixed(1)},36 ${xy.map(([x, y]) => `L${x.toFixed(1)},${y.toFixed(1)}`).join(" ")} L${xy[xy.length - 1][0].toFixed(1)},36Z` : "");
}

// ------------------------------------------------------------------ live data in
function applyState() {
  if (!state || !state.hosts) return;
  state.hosts.forEach((h, i) => {
    if (!cities.has(h.id)) cities.set(h.id, makeCity(h.id, i));
    const city = cities.get(h.id);
    city.status = h.status;
    // the weather follows the risk; a down site is a full storm; an untrained one stays calm
    city.risk = h.status === "failing" ? 1 : h.trained === false ? 0 : Math.max(0, Math.min(1, h.risk || 0));
    city.beacon.material.color.set(STATUS_COLOR[h.status] || STATUS_COLOR.unknown);
    city.echo.material.color.set(radarColor(city.risk));
    updateCard(city, h);
  });
  const words = { healthy: "clear", at_risk: "storm warning", failing: "down", unknown: "no data" };
  container.setAttribute("aria-label", "Forecast map: " + state.hosts.map((h) =>
    `${h.name} ${words[h.status] || h.status}, ${h.risk == null ? "risk unknown" : `${Math.round(h.risk * 100)} percent chance of failure`}`).join("; "));
}
document.addEventListener("pmims:state", (e) => { state = e.detail; applyState(); });
document.addEventListener("pmims:history", (e) => { history = e.detail || {}; applyState(); });

// ------------------------------------------------------------------ placing the HTML on the map
const leaders = document.createElementNS("http://www.w3.org/2000/svg", "svg");
leaders.setAttribute("class", "scene__leaders");
leaders.setAttribute("aria-hidden", "true");
labels.prepend(leaders);
const v = new THREE.Vector3();
function toScreen(x, y, z, w, h) {
  v.set(x, y, z).project(camera);
  return [(v.x * 0.5 + 0.5) * w, (-v.y * 0.5 + 0.5) * h];
}
function placeLabels() {
  const w = container.clientWidth;
  const h = container.clientHeight;
  leaders.setAttribute("viewBox", `0 0 ${w} ${h}`);
  const lines = [];
  let i = 0;
  for (const city of cities.values()) {
    const card = city.card.card;
    const [px, py] = toScreen(city.cx, city.ground + 0.45, city.cz, w, h);
    // cards stand at the sides like callouts on a weather map; a thin line points to the city
    const left = i % 2 === 0;
    const cw = card.offsetWidth;
    const ch = card.offsetHeight;
    const x = left ? 12 : w - cw - 12;
    const y = i < 2 ? 12 : Math.max(12, h - ch - 12);
    card.style.transform = `translate(${x}px, ${y}px)`;
    const ax = left ? x + cw : x;
    const ay = y + Math.min(ch - 20, 46);
    lines.push(`<polyline points="${ax.toFixed(0)},${ay.toFixed(0)} ${(left ? ax + 18 : ax - 18).toFixed(0)},${ay.toFixed(0)} ${px.toFixed(0)},${py.toFixed(0)}" data-status="${city.status}"/><circle cx="${px.toFixed(0)}" cy="${py.toFixed(0)}" r="3.5" data-status="${city.status}"/>`);
    i++;
  }
  leaders.innerHTML = lines.join("");
  const [ax, ay] = toScreen(MAST.x, RADAR_Y + 0.35, MAST.y, w, h);
  aiLabel.style.transform = `translate(${Math.round(ax - aiLabel.offsetWidth / 2)}px, ${Math.round(ay - 26)}px)`;
}

// ------------------------------------------------------------------ animation
const clock = new THREE.Clock();
let intro = reduceMotion ? 1 : 0;
let lastDraw = 0;
const tmp = new THREE.Color();

function weather(city, t, dt) {
  // ease towards the new risk, so a cloud builds up instead of jumping
  city.shown += (city.risk - city.shown) * Math.min(1, dt * 1.5);
  const r = reduceMotion ? city.risk : city.shown;

  // clouds: more puffs, bigger, darker and lower with more risk
  const visible = Math.round(5 + r * (CLOUD_PUFFS - 5));
  tmp.copy(sky.cloudLight).lerp(sky.cloudDark, Math.min(1, r * 1.15));
  city.puffs.forEach((p, i) => {
    const u = p.userData;
    const on = i < visible;
    p.material.opacity += ((on ? 0.35 + r * 0.55 : 0) - p.material.opacity) * Math.min(1, dt * 2);
    p.material.color.copy(tmp);
    const spread = 0.55 + r * 0.6;
    const a = u.a + (reduceMotion ? 0 : t * 0.04 * (u.r + 0.3));
    p.position.set(Math.cos(a) * u.r * spread, u.y - r * 0.2, Math.sin(a) * u.r * spread * 0.8);
    p.scale.setScalar(u.size * (0.7 + r * 0.7));
  });

  // rain from a warning upwards
  const wet = THREE.MathUtils.smoothstep(r, 0.25, 0.6);
  city.rain.material.opacity = wet * 0.55;
  if (wet > 0 && !reduceMotion) {
    const pos = city.rain.geometry.attributes.position;
    for (let i = 0; i < RAIN; i++) {
      const y = city.rainPos[i * 6 + 1] - dt * 5.5;
      if (y < city.ground) resetDrop(city.rainPos, i, city.ground, false);
      else { city.rainPos[i * 6 + 1] = y; city.rainPos[i * 6 + 4] = y - 0.14; }
    }
    pos.needsUpdate = true;
  }

  // lightning when the site is down (or the risk is very high)
  const stormy = city.status === "failing" || r > 0.8;
  if (stormy && !reduceMotion && t > city.nextBolt) {
    const pts = [];
    let x = (Math.random() - 0.5) * 0.6, z = (Math.random() - 0.5) * 0.6;
    for (let y = CLOUD_Y - 0.25; y > city.ground; y -= 0.18) {
      pts.push(new THREE.Vector3(city.cx + x, y, city.cz + z));
      x += (Math.random() - 0.5) * 0.18;
      z += (Math.random() - 0.5) * 0.18;
    }
    pts.push(new THREE.Vector3(city.cx + x, city.ground, city.cz + z));
    city.bolt.geometry.dispose();
    city.bolt.geometry = new THREE.BufferGeometry().setFromPoints(pts);
    city.bolt.visible = true;
    city.flash.intensity = 40;
    city.boltOff = t + 0.09;
    city.nextBolt = t + (city.status === "failing" ? 0.9 + Math.random() * 2 : 2.5 + Math.random() * 3.5);
  }
  if (city.bolt.visible && t > city.boltOff) city.bolt.visible = false;
  city.flash.intensity *= 0.82;

  // the city: lights on when fine, flickering on a warning, a blackout when down
  const down = city.status === "failing";
  const flicker = city.status === "at_risk" && !reduceMotion ? 0.75 + Math.random() * 0.35 : 1;
  const lightsOn = mixNum("windows", sky.k); // street lights are on at night, hardly by day
  city.windows.emissiveIntensity += ((down ? 0.05 : 1.6 * flicker * lightsOn) - city.windows.emissiveIntensity) * Math.min(1, dt * 4);
  city.glow.intensity = down ? 0.1 : 2.2 * flicker * lightsOn;
  // the beacon on the tallest building blinks on a warning, flashes when down
  const blinking = !reduceMotion && (down || city.status === "at_risk");
  city.beacon.visible = !blinking || Math.floor(t / (down ? 0.3 : 0.7)) % 2 === 0;

  // the radar echo: its colour is the risk; it lights up when the sweep passes over the city
  city.echo.material.opacity = (0.12 + r * 0.55) * (1 + city.echoBoost);
  city.echoBoost *= 0.93;
}

function frame(now) {
  requestAnimationFrame(frame);
  // draw only when the map is on screen, and at most 30 times a second
  if (document.hidden || root.dataset.view !== "3d" || !container.offsetParent) return;
  if (now - lastDraw < 32) return;
  const dt = Math.min(0.1, (now - lastDraw) / 1000);
  lastDraw = now;
  const t = clock.getElapsedTime();
  if (intro < 1) { // the one orchestrated moment: coming down from the sky onto the map
    intro = Math.min(1, t / 2.4);
    const e = 1 - (1 - intro) ** 3;
    camera.position.lerpVectors(START, HOME.pos, e);
  }
  if (sky.k !== sky.target) { // a sunset or sunrise in progress
    const step = dt / 1.6;
    setSky(sky.k < sky.target ? Math.min(sky.target, sky.k + step) : Math.max(sky.target, sky.k - step));
  }
  const sweepAngle = reduceMotion ? 0.6 : (t * 0.9) % (Math.PI * 2); // one turn every ~7 s
  sweep.rotation.z = sweepAngle;
  for (const city of cities.values()) {
    // light the echo when the sweep's leading edge passes over the city
    const ang = Math.atan2(-(city.cz - MAST.y), city.cx - MAST.x);
    const diff = Math.abs(((sweepAngle - ((ang + Math.PI * 2) % (Math.PI * 2))) + Math.PI * 3) % (Math.PI * 2) - Math.PI);
    if (diff < 0.12 && !reduceMotion) city.echoBoost = 1.2;
    weather(city, t, dt);
  }
  dome.scale.setScalar(reduceMotion ? 1 : 1 + 0.12 * Math.sin(t * 3));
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
  // narrow screens: step back so the whole island stays in view
  const back = Math.min(Math.max(1, 1.9 / (w / h)), 2.2);
  HOME.pos.set(0, 6.0 * back, 9.4 * back);
  controls.maxDistance = Math.max(17, 11.2 * back + 2);
  camera.updateProjectionMatrix();
}
new ResizeObserver(resize).observe(container);

document.getElementById("scene-reset").addEventListener("click", () => {
  controls.target.copy(HOME.target);
  if (reduceMotion) { camera.position.copy(HOME.pos); controls.update(); return; }
  const from = camera.position.clone();
  let k = 0;
  const step = () => {
    k = Math.min(1, k + 0.05);
    camera.position.lerpVectors(from, HOME.pos, 1 - (1 - k) ** 3);
    if (k < 1) requestAnimationFrame(step);
  };
  intro = 1;
  step();
});

setSky(sky.k);
applyState();
resize();
root.dataset.scene = "ready"; // CSS switches the live view to the map
document.dispatchEvent(new CustomEvent("pmims:view"));
requestAnimationFrame(frame);
