// Runtime for the CAD-derived A1S ATC machine model.
// Input: scene.json (parts / buckets / instances / dynamics / chains / anchors) + scene.bin (per part: f32 positions,
// f32 normals, u32 indices). Builds merged per-bucket meshes under kinematic groups and exposes update(dt, state)
// that drives every linkage: motion + drag chains, spindle / screws / fans, lamps, LEDs, air jet, vacuum, laser,
// door, status key, tools, holographic callouts and the tool trail.
// Written as a factory so the host page decides where three.js comes from (bundled, import map or CDN).
// Plain JS on purpose (no build-time types): the typed surface lives in machine.d.ts next to this file.
export function createMachineModule(THREE) {
// ---------------------------------------------------------------------------------------------
// Looks. One theme = one complete stylised finish on the untouched CAD geometry: body materials, glass, fresnel rim
// light, table grid, light-strip colour, work light, bloom, stage and key lights. None of them imitates the real paint.
// rim strength per material (soft parts glow less than the painted shell)
const RIM_WEIGHT = { paint: 1, alu: 0.7, steel: 0.5, blackmetal: 1, brass: 0.5, plastic: 0.8, rubber: 0.3, table: 0.5, board: 0.2, rack: 0.8, elec: 0.3, screenbody: 0.8, dustshoe: 0.8, fanblade: 0.5, fangrille: 0.6 };
const DEFAULT_THEME = {
  label: '曜石 · 霓虹', accent: 0x35d6ff,
  paint: { color: 0x232a35, metalness: 0.72, roughness: 0.2, clearcoat: 1, clearcoatRoughness: 0.06 },
  alu: { color: 0x5a6578, metalness: 1.0, roughness: 0.24 },
  steel: { color: 0xd5dde8, metalness: 1.0, roughness: 0.14 },
  blackmetal: { color: 0x090b10, metalness: 0.8, roughness: 0.4 },
  brass: { color: 0x8a93a6, metalness: 1.0, roughness: 0.28 },
  plastic: { color: 0x161a21, metalness: 0.2, roughness: 0.5 },
  rubber: { color: 0x07080a, metalness: 0.0, roughness: 0.9 },
  table: { color: 0x12161d, metalness: 0.7, roughness: 0.3 },
  board: { color: 0x1c222c, metalness: 0.25, roughness: 0.6 },
  rack: { color: 0x20262f, metalness: 0.7, roughness: 0.34 },
  elec: { color: 0x0a1a18, metalness: 0.3, roughness: 0.5 },
  screenbody: { color: 0x080a0e, metalness: 0.6, roughness: 0.2 },
  dustshoe: { color: 0x0f1218, metalness: 0.5, roughness: 0.4 },
  fanblade: { color: 0x232a36, metalness: 0.6, roughness: 0.4 },
  fangrille: { color: 0x11151c, metalness: 0.8, roughness: 0.4 },
  pc: { color: 0xcfeeff, opacity: 0.06, edge: 0.5, solidColor: 0x2a4a66, solidOpacity: 0.8 },
  smoke: { color: 0x0e131a, opacity: 0.52 },
  rim: { color: 0x35d6ff, strength: 0.7, power: 3.2 },
  grid: { color: 0x35d6ff, strength: 0.45, step: 25 },
  strip: { color: 0x35d6ff, intensity: 2.8 },
  lamp: { color: 0xffe9c8, intensity: 1.6 },
  led: 1.9,
  bloom: { threshold: 1.05, strength: 0.6, knee: 0.4 },
  exposure: 1.22,
  stage: { pool: 0.32, ring: 0.5, shadow: 0.5 },
  light: { key: 0xffffff, keyI: 3.2, fill: 0x9fc4ff, fillI: 0.6, rim: 0xdff6ff, rimI: 1.8 },
};
const THEMES = {
  neon: DEFAULT_THEME,
  holo: {
    ...DEFAULT_THEME, label: '全息蓝图', accent: 0x6ff2ff,
    paint: { color: 0x0b2540, metalness: 0.9, roughness: 0.08, clearcoat: 1, clearcoatRoughness: 0.04 },
    alu: { color: 0x12304a, metalness: 1.0, roughness: 0.14 }, blackmetal: { color: 0x04121f, metalness: 0.8, roughness: 0.3 },
    plastic: { color: 0x0c2036, metalness: 0.5, roughness: 0.4 }, table: { color: 0x06182b, metalness: 0.8, roughness: 0.2 },
    board: { color: 0x071426, metalness: 0.4, roughness: 0.5 }, rack: { color: 0x0e2438, metalness: 0.8, roughness: 0.3 },
    dustshoe: { color: 0x081a2c, metalness: 0.7, roughness: 0.3 }, fanblade: { color: 0x16405c, metalness: 0.7, roughness: 0.35 },
    pc: { color: 0x9ff4ff, opacity: 0.07, edge: 0.9, solidColor: 0x1a5a80, solidOpacity: 0.78 },
    smoke: { color: 0x081c30, opacity: 0.5 },
    rim: { color: 0x6ff2ff, strength: 1.3, power: 2.3 }, grid: { color: 0x6ff2ff, strength: 1.0, step: 20 },
    strip: { color: 0x6ff2ff, intensity: 3.4 }, lamp: { color: 0xdff8ff, intensity: 1.5 }, led: 2.2,
    bloom: { threshold: 0.9, strength: 0.9, knee: 0.45 }, exposure: 0.95, stage: { pool: 0.4, ring: 0.7, shadow: 0.4 },
    light: { key: 0xdff6ff, keyI: 1.5, fill: 0x3fd0ff, fillI: 1.5, rim: 0x9fefff, rimI: 1.8 },
  },
  ice: {
    ...DEFAULT_THEME, label: '极地白 · 冷光', accent: 0x35d6ff,
    paint: { color: 0xe9eef5, metalness: 0.25, roughness: 0.18, clearcoat: 1, clearcoatRoughness: 0.06 },
    alu: { color: 0xdfe6ee, metalness: 0.9, roughness: 0.22 }, steel: { color: 0xf2f5f8, metalness: 1.0, roughness: 0.1 },
    blackmetal: { color: 0x1b2028, metalness: 0.8, roughness: 0.38 }, brass: { color: 0x9fb0c4, metalness: 1.0, roughness: 0.26 },
    plastic: { color: 0xd5dde6, metalness: 0.1, roughness: 0.45 }, rubber: { color: 0x20242a, metalness: 0.0, roughness: 0.85 },
    table: { color: 0xcfd8e2, metalness: 0.6, roughness: 0.3 }, board: { color: 0x2a2f36, metalness: 0.2, roughness: 0.7 },
    rack: { color: 0xb9c4d0, metalness: 0.6, roughness: 0.38 }, elec: { color: 0x1c3a3a, metalness: 0.3, roughness: 0.5 },
    dustshoe: { color: 0xe4e9ef, metalness: 0.4, roughness: 0.36 }, fanblade: { color: 0x8f9bab, metalness: 0.6, roughness: 0.4 },
    fangrille: { color: 0xb5bfcb, metalness: 0.8, roughness: 0.38 },
    pc: { color: 0xbfe9ff, opacity: 0.12, edge: 0.5, solidColor: 0x7fb2d8, solidOpacity: 0.8 },
    smoke: { color: 0x9aa6b4, opacity: 0.4 },
    rim: { color: 0x4fd8ff, strength: 0.35, power: 3.5 }, grid: { color: 0x2fb8ff, strength: 0.3, step: 25 },
    strip: { color: 0x35d6ff, intensity: 2.6 }, lamp: { color: 0xffffff, intensity: 1.2 }, led: 1.8,
    bloom: { threshold: 1.1, strength: 0.45, knee: 0.4 }, exposure: 1.0, stage: { pool: 0.2, ring: 0.35, shadow: 0.6 },
    light: { key: 0xffffff, keyI: 2.6, fill: 0xbfe0ff, fillI: 0.9, rim: 0xffffff, rimI: 2.0 },
  },
  violet: {
    ...DEFAULT_THEME, label: '暗夜 · 紫电', accent: 0xb56cff,
    paint: { color: 0x100a18, metalness: 0.6, roughness: 0.2, clearcoat: 1, clearcoatRoughness: 0.05 },
    alu: { color: 0x2a2238, metalness: 1.0, roughness: 0.2 }, steel: { color: 0xd6cfe8, metalness: 1.0, roughness: 0.12 },
    blackmetal: { color: 0x08060c, metalness: 0.75, roughness: 0.42 }, brass: { color: 0x6a5a8a, metalness: 1.0, roughness: 0.28 },
    plastic: { color: 0x16101f, metalness: 0.2, roughness: 0.5 }, rubber: { color: 0x060409, metalness: 0.0, roughness: 0.9 },
    table: { color: 0x0e0a16, metalness: 0.7, roughness: 0.28 }, board: { color: 0x0b0812, metalness: 0.2, roughness: 0.7 },
    rack: { color: 0x1a1426, metalness: 0.7, roughness: 0.36 }, elec: { color: 0x160a1c, metalness: 0.3, roughness: 0.5 },
    screenbody: { color: 0x080510, metalness: 0.6, roughness: 0.2 }, dustshoe: { color: 0x0d0915, metalness: 0.5, roughness: 0.4 },
    fanblade: { color: 0x221a33, metalness: 0.6, roughness: 0.4 }, fangrille: { color: 0x100c1a, metalness: 0.8, roughness: 0.4 },
    pc: { color: 0xd2b4ff, opacity: 0.1, edge: 0.55, solidColor: 0x3a2a5c, solidOpacity: 0.8 },
    smoke: { color: 0x120d20, opacity: 0.52 },
    rim: { color: 0xb56cff, strength: 0.7, power: 3.0 }, grid: { color: 0x8a5cff, strength: 0.35, step: 25 },
    strip: { color: 0xc77dff, intensity: 2.8 }, lamp: { color: 0xf0e8ff, intensity: 1.5 }, led: 1.9,
    bloom: { threshold: 1.05, strength: 0.65, knee: 0.4 }, exposure: 1.08, stage: { pool: 0.3, ring: 0.5, shadow: 0.5 },
    light: { key: 0xffffff, keyI: 2.2, fill: 0x9a6bff, fillI: 0.9, rim: 0xd9b8ff, rimI: 1.6 },
  },
  ember: {
    ...DEFAULT_THEME, label: '熔金 · 暗铜', accent: 0xffa62b,
    paint: { color: 0x120e0a, metalness: 0.6, roughness: 0.18, clearcoat: 1, clearcoatRoughness: 0.05 },
    alu: { color: 0x3a2c22, metalness: 1.0, roughness: 0.22 }, steel: { color: 0xe8d6c2, metalness: 1.0, roughness: 0.12 },
    blackmetal: { color: 0x0a0705, metalness: 0.75, roughness: 0.42 }, brass: { color: 0xc98a3c, metalness: 1.0, roughness: 0.26 },
    plastic: { color: 0x1a1410, metalness: 0.2, roughness: 0.5 }, rubber: { color: 0x070504, metalness: 0.0, roughness: 0.9 },
    table: { color: 0x120d09, metalness: 0.7, roughness: 0.28 }, board: { color: 0x120e0a, metalness: 0.2, roughness: 0.7 },
    rack: { color: 0x241a12, metalness: 0.7, roughness: 0.36 }, elec: { color: 0x1c120c, metalness: 0.3, roughness: 0.5 },
    screenbody: { color: 0x0a0705, metalness: 0.6, roughness: 0.2 }, dustshoe: { color: 0x120c08, metalness: 0.5, roughness: 0.4 },
    fanblade: { color: 0x2c2018, metalness: 0.6, roughness: 0.4 }, fangrille: { color: 0x160f0a, metalness: 0.8, roughness: 0.4 },
    pc: { color: 0xffc89a, opacity: 0.1, edge: 0.55, solidColor: 0x6a4426, solidOpacity: 0.8 },
    smoke: { color: 0x18110c, opacity: 0.52 },
    rim: { color: 0xff9a3c, strength: 0.6, power: 3.2 }, grid: { color: 0xffa62b, strength: 0.35, step: 25 },
    strip: { color: 0xffb347, intensity: 2.8 }, lamp: { color: 0xfff0dc, intensity: 1.5 }, led: 1.9,
    bloom: { threshold: 1.05, strength: 0.6, knee: 0.4 }, exposure: 1.08, stage: { pool: 0.3, ring: 0.5, shadow: 0.5 },
    light: { key: 0xfff1e0, keyI: 2.2, fill: 0xff9a4c, fillI: 0.8, rim: 0xffd2a0, rimI: 1.6 },
  },
};
// intensities the effects read (set by applyTheme)
const LOOK = { led: DEFAULT_THEME.led, lamp: DEFAULT_THEME.lamp.intensity, lampColor: DEFAULT_THEME.lamp.color };

// deterministic noise texture (brushed metal roughness) - purely cosmetic
function brushedTexture(size = 256, seed = 7) {
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const g = c.getContext('2d');
  let s = seed;
  const rnd = () => { s = (s * 16807) % 2147483647; return s / 2147483647; };
  g.fillStyle = '#b4b4b4';
  g.fillRect(0, 0, size, size);
  for (let y = 0; y < size; y++) {
    const k = 150 + rnd() * 90;
    g.fillStyle = `rgb(${k | 0},${k | 0},${k | 0})`;
    g.fillRect(0, y, size, 1);
  }
  for (let i = 0; i < 2600; i++) {
    const k = 120 + rnd() * 130;
    g.fillStyle = `rgba(${k | 0},${k | 0},${k | 0},0.35)`;
    g.fillRect(rnd() * size, rnd() * size, 4 + rnd() * 40, 1);
  }
  const t = new THREE.CanvasTexture(c);
  t.wrapS = t.wrapT = THREE.RepeatWrapping;
  t.colorSpace = THREE.NoColorSpace;
  return t;
}

const OPAQUE = ['paint', 'alu', 'steel', 'blackmetal', 'brass', 'plastic', 'rubber', 'table', 'board', 'rack', 'elec', 'screenbody', 'dustshoe', 'fanblade', 'fangrille'];

// Shader add-on for the stylised looks, injected into three's stock PBR shader (no extra passes, no addons):
//   · fresnel rim light  -> glowing silhouettes
//   · table grid         -> holographic square grid, fixed to the table (object space), anti-aliased with fwidth
//   · glass (kind 'glass') -> opacity rises towards grazing angles, so panes read as glass with bright edges
function techify(m, shared, kind) {
  const own = { uRimK: { value: 0 }, uGridK: { value: 0 } };
  m._u = own;
  m.onBeforeCompile = (sh) => {
    Object.assign(sh.uniforms, shared, own);
    sh.vertexShader = sh.vertexShader
      .replace('#include <common>', '#include <common>\nvarying vec3 vLpos;')
      .replace('#include <begin_vertex>', '#include <begin_vertex>\nvLpos = transformed.xyz;');
    sh.fragmentShader = sh.fragmentShader
      .replace('#include <common>', `#include <common>
varying vec3 vLpos;
uniform vec3 uRim; uniform float uRimK; uniform float uRimP; uniform vec3 uGrid; uniform float uGridK; uniform float uGridStep; uniform vec2 uGlass;`)
      .replace('#include <emissivemap_fragment>', `#include <emissivemap_fragment>
{
  float fres = pow(1.0 - clamp(dot(normalize(normal), normalize(vViewPosition)), 0.0, 1.0), uRimP);
  totalEmissiveRadiance += uRim * (fres * uRimK);
  if (uGridK > 0.0) {
    vec2 gc = vLpos.xz / uGridStep;
    vec2 gl = abs(fract(gc - 0.5) - 0.5) / max(fwidth(gc), vec2(1e-5));
    totalEmissiveRadiance += uGrid * ((1.0 - min(min(gl.x, gl.y), 1.0)) * uGridK);
  }
}`);
    if (kind === 'glass') {
      // edge-lit glass: the normal flips at every panel border, so its screen-space derivative marks the panel edges
      sh.fragmentShader = sh.fragmentShader.replace('#include <emissivemap_fragment>', `#include <emissivemap_fragment>
{
  float eg = smoothstep(0.28, 0.75, length(fwidth(normal)));
  totalEmissiveRadiance += uRim * (eg * uRimK);
}`)
        .replace('#include <color_fragment>', `#include <color_fragment>
{
  float gf = pow(1.0 - clamp(dot(normalize(vNormal), normalize(vViewPosition)), 0.0, 1.0), 2.2);
  diffuseColor.a = clamp(uGlass.x + uGlass.y * gf, 0.0, 1.0);
}`);
    }
  };
  m.customProgramCacheKey = () => 'mk-tech-' + kind;
  return m;
}

function makeMaterials(theme = DEFAULT_THEME) {
  const brushed = brushedTexture();
  const shared = {
    uRim: { value: new THREE.Color(theme.rim.color) }, uRimP: { value: theme.rim.power },
    uGrid: { value: new THREE.Color(theme.grid.color) }, uGridStep: { value: theme.grid.step },
    uGlass: { value: new THREE.Vector2(theme.pc.opacity, theme.pc.edge) },
  };
  const M = {};
  for (const key of OPAQUE) {
    const p = { ...theme[key] };
    M[key] = techify(new THREE.MeshPhysicalMaterial(p), shared);
    M[key]._u.uRimK.value = theme.rim.strength * (RIM_WEIGHT[key] || 0.5);
    if (key === 'table' || key === 'board') M[key]._u.uGridK.value = theme.grid.strength * (key === 'board' ? 0.8 : 1);
  }
  M.paint.roughnessMap = brushed;
  M.alu.roughnessMap = brushed;
  M.steel.envMapIntensity = 1.5; M.alu.envMapIntensity = 1.25;
  M.pc = techify(new THREE.MeshPhysicalMaterial({ color: theme.pc.color, metalness: 0.0, roughness: 0.05, transparent: true, opacity: theme.pc.opacity, depthWrite: false, side: THREE.DoubleSide, clearcoat: 0.9, clearcoatRoughness: 0.06, emissive: new THREE.Color(theme.rim.color), emissiveIntensity: 0 }), shared, 'glass');
  M.pc.envMapIntensity = 0.5;
  M.pc._u.uRimK.value = theme.rim.strength * 1.3;
  M.pcSolid = techify(new THREE.MeshPhysicalMaterial({ color: theme.pc.solidColor, metalness: 0.1, roughness: 0.14, transparent: true, opacity: theme.pc.solidOpacity, depthWrite: true, side: THREE.DoubleSide, clearcoat: 1, clearcoatRoughness: 0.08, emissive: new THREE.Color(theme.rim.color), emissiveIntensity: 0 }), shared, 'glass');
  M.pcSolid._u.uRimK.value = theme.rim.strength * 1.3;
  // smoked acrylic of the TOOLLOCKER flip lid: dark translucent sheet with a faint accent-coloured rim
  const sk = theme.smoke || { color: 0x0e131a, opacity: 0.52 };
  M.smoke = techify(new THREE.MeshPhysicalMaterial({ color: sk.color, metalness: 0.1, roughness: 0.06, transparent: true, opacity: sk.opacity, depthWrite: false, side: THREE.DoubleSide, clearcoat: 1, clearcoatRoughness: 0.05, emissive: new THREE.Color(theme.rim.color), emissiveIntensity: 0 }), shared);
  M.smoke.envMapIntensity = 0.8;
  M.smoke._u.uRimK.value = theme.rim.strength * 0.9;
  M.led = new THREE.MeshPhysicalMaterial({ color: 0x061014, emissive: new THREE.Color(theme.accent), emissiveIntensity: theme.led, roughness: 0.3 });
  M.lamp = new THREE.MeshPhysicalMaterial({ color: 0x1a1a16, emissive: new THREE.Color(theme.lamp.color), emissiveIntensity: 0.0, roughness: 0.4 });
  M.statuskey = new THREE.MeshPhysicalMaterial({ color: 0x0a0d10, emissive: new THREE.Color(theme.accent), emissiveIntensity: 1.2, roughness: 0.25, clearcoat: 1 });
  // status LED of the wireless probe (yellow = charging, green = triggered / pairing) and a steady accent ring
  M.probeLed = new THREE.MeshPhysicalMaterial({ color: 0x0a0a08, emissive: new THREE.Color(0xffc21a), emissiveIntensity: 0, roughness: 0.28, clearcoat: 1, clearcoatRoughness: 0.08 });
  M.accent = new THREE.MeshPhysicalMaterial({ color: 0x061014, emissive: new THREE.Color(theme.accent), emissiveIntensity: 1.3, roughness: 0.3, clearcoat: 1 });
  M._brushed = brushed;
  M._shared = shared;
  M._list = Object.values(M).filter((m) => m.isMaterial);
  return M;
}

// ---------------------------------------------------------------------------------------------
function partViews(bin, part) {
  return {
    p: new Float32Array(bin, part.o, part.v * 3),
    n: new Float32Array(bin, part.o + part.v * 12, part.v * 3),
    i: new Uint32Array(bin, part.o + part.v * 24, part.t * 3),
  };
}

function fillInto(pos, nrm, idx, vo, io, views, m) {
  const { p, n, i } = views;
  const e = m.elements;
  for (let k = 0, v = 0; k < p.length; k += 3, v++) {
    const x = p[k], y = p[k + 1], z = p[k + 2];
    pos[vo * 3 + k] = e[0] * x + e[4] * y + e[8] * z + e[12];
    pos[vo * 3 + k + 1] = e[1] * x + e[5] * y + e[9] * z + e[13];
    pos[vo * 3 + k + 2] = e[2] * x + e[6] * y + e[10] * z + e[14];
    const nx = n[k], ny = n[k + 1], nz = n[k + 2];
    const tx = e[0] * nx + e[4] * ny + e[8] * nz, ty = e[1] * nx + e[5] * ny + e[9] * nz, tz = e[2] * nx + e[6] * ny + e[10] * nz;
    const l = Math.hypot(tx, ty, tz) || 1;
    nrm[vo * 3 + k] = tx / l; nrm[vo * 3 + k + 1] = ty / l; nrm[vo * 3 + k + 2] = tz / l;
  }
  for (let k = 0; k < i.length; k++) idx[io + k] = i[k] + vo;
}

function geometryFrom(pos, nrm, idx) {
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  g.setAttribute('normal', new THREE.BufferAttribute(nrm, 3));
  g.setIndex(new THREE.BufferAttribute(idx, 1));
  return g;
}

function parseScene(meta, bin) {
  return { ...meta, parts: meta.parts.map((p) => ({ ...p, ...partViews(bin, p) })) };
}

// Pure-JS meshopt decoder for hosts that give no WASM decoder (conversation sandboxes block WebAssembly via CSP).
// Reference implementation from meshoptimizer (MIT, Jasper St. Pierre), unwrapped and without the glTF attribute
// filters (unused here); same decode calls as the WASM module. Index decoding writes through target.buffer, so it
// must get a dedicated buffer.
function jsMeshoptDecoder() {
  const MeshoptDecoder = {};
  MeshoptDecoder.supported = true;
  MeshoptDecoder.ready = Promise.resolve();

  function assert(cond) {
    if (!cond) {
      throw new Error('Assertion failed');
    }
  }

  function dezig(v) {
    return (v & 1) !== 0 ? ~(v >>> 1) : v >>> 1;
  }

  MeshoptDecoder.decodeVertexBuffer = (target, elementCount, byteStride, source, filter) => {
    assert(source[0] === 0xa0 || source[0] === 0xa1);
    const version = source[0] & 0x0f;

    const maxBlockElements = Math.min((0x2000 / byteStride) & ~0x000f, 0x100);

    const deltas = new Uint8Array(maxBlockElements * byteStride);

    const tailSize = version === 0 ? byteStride : byteStride + byteStride / 4;
    const tailDataOffs = source.length - tailSize;

    // What deltas are stored relative to
    const tempData = source.slice(tailDataOffs, tailDataOffs + byteStride);

    // Channel modes for v1
    const channels = version === 0 ? null : source.slice(tailDataOffs + byteStride, tailDataOffs + tailSize);

    let srcOffs = 1; // Skip header byte

    const headerModes = [
      [0, 2, 4, 8], // v0
      [0, 1, 2, 4], // v1, when control is 0
      [1, 2, 4, 8], // v1, when control is 1
    ];

    // Attribute blocks
    for (let dstElemBase = 0; dstElemBase < elementCount; dstElemBase += maxBlockElements) {
      const attrBlockElementCount = Math.min(elementCount - dstElemBase, maxBlockElements);
      const groupCount = ((attrBlockElementCount + 0x0f) & ~0x0f) >>> 4;
      const headerByteCount = ((groupCount + 0x03) & ~0x03) >>> 2;

      // Control modes for v1
      const controlBitsOffs = srcOffs;
      srcOffs += version === 0 ? 0 : byteStride / 4;

      // Zero out deltas to simplify logic
      deltas.fill(0x00);

      // Data blocks
      for (let byte = 0; byte < byteStride; byte++) {
        const deltaBase = byte * attrBlockElementCount;

        // Control mode for current byte for v1
        const controlMode = version === 0 ? 0 : (source[controlBitsOffs + (byte >>> 2)] >>> ((byte & 0x03) << 1)) & 0x03;

        if (controlMode === 2) {
          // All byte deltas are 0; no data is stored for this byte
          continue;
        } else if (controlMode === 3) {
          // Byte deltas are stored uncompressed with no header bits
          deltas.set(source.subarray(srcOffs, srcOffs + attrBlockElementCount), deltaBase);
          srcOffs += attrBlockElementCount;
          continue;
        }

        // Header bits are omitted for v1 when using control modes 2/3
        const headerBitsOffs = srcOffs;
        srcOffs += headerByteCount;

        for (let group = 0; group < groupCount; group++) {
          const mode = (source[headerBitsOffs + (group >>> 2)] >>> ((group & 0x03) << 1)) & 0x03;
          const modeBits = headerModes[version === 0 ? 0 : controlMode + 1][mode];

          const deltaOffs = deltaBase + (group << 4);

          if (modeBits === 0) {
            // All 16 byte deltas are 0; the size of the encoded block is 0 bytes
          } else if (modeBits === 1) {
            // Deltas are using 1-bit sentinel encoding; the size of the encoded block is [2..18] bytes
            const srcBase = srcOffs;
            srcOffs += 0x02;
            for (let m = 0; m < 0x10; m++) {
              // Bits are stored from least significant to most significant for 1-bit encoding
              const shift = m & 0x07;
              let delta = (source[srcBase + (m >>> 3)] >>> shift) & 0x01;
              if (delta === 1) delta = source[srcOffs++];
              deltas[deltaOffs + m] = delta;
            }
          } else if (modeBits === 2) {
            // Deltas are using 2-bit sentinel encoding; the size of the encoded block is [4..20] bytes
            const srcBase = srcOffs;
            srcOffs += 0x04;
            for (let m = 0; m < 0x10; m++) {
              // 0 = >>> 6, 1 = >>> 4, 2 = >>> 2, 3 = >>> 0
              const shift = 6 - ((m & 0x03) << 1);
              let delta = (source[srcBase + (m >>> 2)] >>> shift) & 0x03;
              if (delta === 3) delta = source[srcOffs++];
              deltas[deltaOffs + m] = delta;
            }
          } else if (modeBits === 4) {
            // Deltas are using 4-bit sentinel encoding; the size of the encoded block is [8..24] bytes
            const srcBase = srcOffs;
            srcOffs += 0x08;
            for (let m = 0; m < 0x10; m++) {
              // 0 = >>> 6, 1 = >>> 4, 2 = >>> 2, 3 = >>> 0
              const shift = 4 - ((m & 0x01) << 2);
              let delta = (source[srcBase + (m >>> 1)] >>> shift) & 0x0f;
              if (delta === 0xf) delta = source[srcOffs++];
              deltas[deltaOffs + m] = delta;
            }
          } else {
            // All 16 byte deltas are stored verbatim; the size of the encoded block is 16 bytes
            deltas.set(source.subarray(srcOffs, srcOffs + 0x10), deltaOffs);
            srcOffs += 0x10;
          }
        }
      }

      // Go through and apply deltas to data
      for (let elem = 0; elem < attrBlockElementCount; elem++) {
        const dstElem = dstElemBase + elem;

        for (let byteGroup = 0; byteGroup < byteStride; byteGroup += 4) {
          let channelMode = version === 0 ? 0 : channels[byteGroup >>> 2] & 0x03;
          assert(channelMode !== 0x03);

          if (channelMode === 0) {
            // Channel 0 (byte deltas): zigzag-encoded differences between the byte values of the element and of the previous element.
            for (let byte = byteGroup; byte < byteGroup + 4; byte++) {
              const delta = dezig(deltas[byte * attrBlockElementCount + elem]);
              const temp = (tempData[byte] + delta) & 0xff; // wrap around

              const dstOffs = dstElem * byteStride + byte;
              target[dstOffs] = tempData[byte] = temp;
            }
          } else if (channelMode === 1) {
            // Channel 1 (2-byte deltas): zigzag-encoded differences between 16-bit values of the element and of the previous element.
            for (let byte = byteGroup; byte < byteGroup + 4; byte += 2) {
              const delta = dezig(deltas[byte * attrBlockElementCount + elem] + (deltas[(byte + 1) * attrBlockElementCount + elem] << 8));
              let temp = tempData[byte] + (tempData[byte + 1] << 8);

              temp = (temp + delta) & 0xffff; // wrap around

              const dstOffs = dstElem * byteStride + byte;
              target[dstOffs] = tempData[byte] = temp & 0xff;
              target[dstOffs + 1] = tempData[byte + 1] = temp >>> 8;
            }
          } else if (channelMode === 2) {
            // Channel 2 (4-byte XOR deltas): XOR between 32-bit values with a rotation from the high 4 bits of the channel mode byte.
            const byte = byteGroup;
            const delta =
              deltas[byte * attrBlockElementCount + elem] +
              (deltas[(byte + 1) * attrBlockElementCount + elem] << 8) +
              (deltas[(byte + 2) * attrBlockElementCount + elem] << 16) +
              (deltas[(byte + 3) * attrBlockElementCount + elem] << 24);
            let temp = tempData[byte] + (tempData[byte + 1] << 8) + (tempData[byte + 2] << 16) + (tempData[byte + 3] << 24);

            const rot = channels[byteGroup >>> 2] >>> 4;
            temp = temp ^ ((delta >>> rot) | (delta << (32 - rot))); // rotate and XOR

            const dstOffs = dstElem * byteStride + byte;
            target[dstOffs] = tempData[byte] = temp & 0xff;
            target[dstOffs + 1] = tempData[byte + 1] = (temp >>> 8) & 0xff;
            target[dstOffs + 2] = tempData[byte + 2] = (temp >>> 16) & 0xff;
            target[dstOffs + 3] = tempData[byte + 3] = temp >>> 24;
          }
        }
      }
    }

    const tailSizePadded = Math.max(tailSize, version === 0 ? 32 : 24);
    assert(srcOffs == source.length - tailSizePadded);
  };
  function pushfifo(fifo, n) {
    for (let i = fifo.length - 1; i > 0; i--) fifo[i] = fifo[i - 1];
    fifo[0] = n;
  }

  MeshoptDecoder.decodeIndexBuffer = (target, count, byteStride, source) => {
    assert(source[0] === 0xe1);
    assert(count % 3 === 0);
    assert(byteStride === 2 || byteStride === 4);

    let dst;
    if (byteStride === 2) dst = new Uint16Array(target.buffer);
    else dst = new Uint32Array(target.buffer);

    const triCount = count / 3;

    let codeOffs = 0x01;
    let dataOffs = codeOffs + triCount;
    let codeauxOffs = source.length - 0x10;

    function readLEB128() {
      let n = 0;
      for (let i = 0; ; i += 7) {
        const b = source[dataOffs++];
        n |= (b & 0x7f) << i;

        if (b < 0x80) return n;
      }
    }

    let next = 0,
      last = 0;
    const edgefifo = new Uint32Array(32);
    const vertexfifo = new Uint32Array(16);

    function decodeIndex(v) {
      return (last += dezig(v));
    }

    let dstOffs = 0;
    for (let i = 0; i < triCount; i++) {
      const code = source[codeOffs++];
      const b0 = code >>> 4,
        b1 = code & 0x0f;

      if (b0 < 0x0f) {
        const a = edgefifo[(b0 << 1) + 0],
          b = edgefifo[(b0 << 1) + 1];
        let c = -1;

        if (b1 === 0x00) {
          c = next++;
          pushfifo(vertexfifo, c);
        } else if (b1 < 0x0d) {
          c = vertexfifo[b1];
        } else if (b1 === 0x0d) {
          c = --last;
          pushfifo(vertexfifo, c);
        } else if (b1 === 0x0e) {
          c = ++last;
          pushfifo(vertexfifo, c);
        } else if (b1 === 0x0f) {
          const v = readLEB128();
          c = decodeIndex(v);
          pushfifo(vertexfifo, c);
        }

        // fifo pushes happen backwards
        pushfifo(edgefifo, b);
        pushfifo(edgefifo, c);
        pushfifo(edgefifo, c);
        pushfifo(edgefifo, a);

        dst[dstOffs++] = a;
        dst[dstOffs++] = b;
        dst[dstOffs++] = c;
      } else {
        // b0 === 0x0F
        let a = -1,
          b = -1,
          c = -1;

        if (b1 < 0x0e) {
          const e = source[codeauxOffs + b1];
          const z = e >>> 4,
            w = e & 0x0f;

          a = next++;

          if (z === 0x00) b = next++;
          else b = vertexfifo[z - 1];

          if (w === 0x00) c = next++;
          else c = vertexfifo[w - 1];

          pushfifo(vertexfifo, a);
          if (z === 0x00) pushfifo(vertexfifo, b);
          if (w === 0x00) pushfifo(vertexfifo, c);
        } else {
          const e = source[dataOffs++];
          if (e === 0x00) next = 0;

          const z = e >>> 4,
            w = e & 0x0f;

          if (b1 === 0x0e) a = next++;
          else a = decodeIndex(readLEB128());

          if (z === 0x00) b = next++;
          else if (z === 0x0f) b = decodeIndex(readLEB128());
          else b = vertexfifo[z - 1];

          if (w === 0x00) c = next++;
          else if (w === 0x0f) c = decodeIndex(readLEB128());
          else c = vertexfifo[w - 1];

          pushfifo(vertexfifo, a);
          if (z === 0x00 || z === 0x0f) pushfifo(vertexfifo, b);
          if (w === 0x00 || w === 0x0f) pushfifo(vertexfifo, c);
        }

        pushfifo(edgefifo, a);
        pushfifo(edgefifo, b);
        pushfifo(edgefifo, b);
        pushfifo(edgefifo, c);
        pushfifo(edgefifo, c);
        pushfifo(edgefifo, a);

        dst[dstOffs++] = a;
        dst[dstOffs++] = b;
        dst[dstOffs++] = c;
      }
    }
  };

  MeshoptDecoder.decodeIndexSequence = (target, count, byteStride, source) => {
    assert(source[0] === 0xd1);
    assert(byteStride === 2 || byteStride === 4);

    let dst;
    if (byteStride === 2) dst = new Uint16Array(target.buffer);
    else dst = new Uint32Array(target.buffer);

    let dataOffs = 0x01;

    function readLEB128() {
      let n = 0;
      for (let i = 0; ; i += 7) {
        const b = source[dataOffs++];
        n |= (b & 0x7f) << i;

        if (b < 0x80) return n;
      }
    }

    const last = new Uint32Array(2);

    for (let i = 0; i < count; i++) {
      const v = readLEB128();
      const b = v & 0x01;
      const delta = dezig(v >>> 1);
      dst[i] = last[b] += delta;
    }
  };

  MeshoptDecoder.decodeGltfBuffer = (target, count, size, source, mode, filter) => {
    const table = {
      ATTRIBUTES: MeshoptDecoder.decodeVertexBuffer,
      TRIANGLES: MeshoptDecoder.decodeIndexBuffer,
      INDICES: MeshoptDecoder.decodeIndexSequence,
    };
    assert(table[mode] !== undefined);
    table[mode](target, count, size, source, filter);
  };

  return MeshoptDecoder;
}

// Decode a meshopt-compressed scene (see scripts/encode.mjs) into the raw layout parseScene expects.
// MeshoptDecoder may be the WASM module; without one (or where WebAssembly is unavailable) the pure-JS decoder is used.
async function decodeScene(meta, bin, MeshoptDecoder) {
  const dec = !MeshoptDecoder || MeshoptDecoder.supported === false ? jsMeshoptDecoder() : MeshoptDecoder;
  await dec.ready;
  const parts = meta.parts;
  let size = 0;
  for (const p of parts) { p.o = size; size += p.v * 24 + p.t * 12; }
  const out = new ArrayBuffer(size);
  const u8 = new Uint8Array(out);
  const src = new Uint8Array(bin);
  const tmp16 = new Uint16Array(Math.max(...parts.map((p) => p.v)) * 4);
  const tmpBytes = new Uint8Array(tmp16.buffer, 0, tmp16.length * 2);   // the decoder wants byte views
  const idxTmp = new Uint8Array(Math.max(...parts.map((p) => p.t)) * 12);
  for (const p of parts) {
    dec.decodeGltfBuffer(tmpBytes, p.v, 8, src.subarray(p.p, p.p + p.pl), 'ATTRIBUTES');
    const pos = new Float32Array(out, p.o, p.v * 3);
    const [mx, my, mz, sc] = p.b;
    for (let i = 0; i < p.v; i++) {
      pos[i * 3] = mx + tmp16[i * 4] / 65535 * sc;
      pos[i * 3 + 1] = my + tmp16[i * 4 + 1] / 65535 * sc;
      pos[i * 3 + 2] = mz + tmp16[i * 4 + 2] / 65535 * sc;
    }
    dec.decodeIndexBuffer(idxTmp, p.t * 3, 4, src.subarray(p.i, p.i + p.il));
    u8.set(idxTmp.subarray(0, p.t * 12), p.o + p.v * 24);
    const idx = new Uint32Array(out, p.o + p.v * 24, p.t * 3);
    const nrm = new Float32Array(out, p.o + p.v * 12, p.v * 3);
    if (p.nl) {
      tmpBytes.fill(128);
      dec.decodeGltfBuffer(tmpBytes, p.v, 4, src.subarray(p.n, p.n + p.nl), 'ATTRIBUTES');
      for (let i = 0; i < p.v; i++) {
        let x = (tmpBytes[i * 4] - 128) / 127, z = (tmpBytes[i * 4 + 1] - 128) / 127, y = 1 - Math.abs(x) - Math.abs(z);
        if (y < 0) { const ox = x, oz = z; x = (1 - Math.abs(oz)) * (ox < 0 ? -1 : 1); z = (1 - Math.abs(ox)) * (oz < 0 ? -1 : 1); }
        const l = Math.hypot(x, y, z) || 1;
        nrm[i * 3] = x / l; nrm[i * 3 + 1] = y / l; nrm[i * 3 + 2] = z / l;
      }
    } else {
      // area-weighted vertex normals from the triangles (welded vertices stay smooth)
      for (let j = 0; j < idx.length; j += 3) {
        const a = idx[j] * 3, b = idx[j + 1] * 3, c = idx[j + 2] * 3;
        const e1x = pos[b] - pos[a], e1y = pos[b + 1] - pos[a + 1], e1z = pos[b + 2] - pos[a + 2];
        const e2x = pos[c] - pos[a], e2y = pos[c + 1] - pos[a + 1], e2z = pos[c + 2] - pos[a + 2];
        const nx = e1y * e2z - e1z * e2y, ny = e1z * e2x - e1x * e2z, nz = e1x * e2y - e1y * e2x;
        for (const k of [a, b, c]) { nrm[k] += nx; nrm[k + 1] += ny; nrm[k + 2] += nz; }
      }
      for (let i = 0; i < nrm.length; i += 3) {
        const l = Math.hypot(nrm[i], nrm[i + 1], nrm[i + 2]) || 1;
        nrm[i] /= l; nrm[i + 1] /= l; nrm[i + 2] /= l;
      }
    }
  }
  return parseScene({ ...meta, parts: meta.parts.map(({ b, p, pl, n, nl, i, il, ...rest }) => rest) }, out);
}
// ---------------------------------------------------------------------------------------------
function buildMachine(scene, opts = {}) {
  const mat = opts.materials || makeMaterials(opts.theme);
  const root = new THREE.Group();
  root.name = 'machine';
  const groups = { fixed: root, x: new THREE.Group(), y: new THREE.Group(), z: new THREE.Group(), door: new THREE.Group(), shell: new THREE.Group(), screen: new THREE.Group(), lid: new THREE.Group() };
  groups.x.name = 'gX'; groups.y.name = 'gY'; groups.z.name = 'gZ'; groups.door.name = 'gDoor'; groups.shell.name = 'gShell'; groups.screen.name = 'gScreen'; groups.lid.name = 'gLid';
  root.add(groups.x, groups.y, groups.door, groups.shell, groups.screen);
  groups.x.add(groups.z);
  const A = scene.anchors, MC = A.machine;
  // the TOOLLOCKER flip lid lives on the table; its meshes are hinge-local, so the group sits on the hinge axis
  groups.y.add(groups.lid);
  if (A.lid) groups.lid.position.set(0, A.lid.hinge[0], A.lid.hinge[1]);
  const acc = new THREE.Color(opts.theme?.accent ?? DEFAULT_THEME.accent);

  // ---- merged static buckets ----
  // Left X-end drive assembly (motor mount plate, NEMA17 body, bearing/coupler and mounting screws) sits on the frame,
  // not on the moving carriage: its instances were tagged x.*, which pushed the bracket ~131 mm out through the left
  // wall at X = -301. Route those instances into the matching fixed.* buckets (mirrors fixed.steel p=82 on the right).
  const FIXED_X_END = new Set([109, 114, 115, 116, 117, 118, 119, 124, 125, 131, 132, 173, 174, 175, 176, 191, 192, 193, 207, 208, 209, 212]);
  const fixedBucketByMat = new Map();
  scene.buckets.forEach((b, bi) => { if (!b.dynamic && b.id.startsWith('fixed.')) fixedBucketByMat.set(b.id.slice(6), bi); });
  const byBucket = scene.buckets.map(() => []);
  scene.instances.forEach((it, ii) => {
    let bi = it.b;
    const b = scene.buckets[bi];
    if (b && !b.dynamic && b.id.startsWith('x.') && FIXED_X_END.has(ii) && fixedBucketByMat.has(b.id.slice(2))) bi = fixedBucketByMat.get(b.id.slice(2));
    byBucket[bi].push(it);
  });
  const meshes = [];
  const m4 = new THREE.Matrix4();
  scene.buckets.forEach((b, bi) => {
    if (b.dynamic) return;
    const list = byBucket[bi];
    let nV = 0, nI = 0;
    for (const it of list) { nV += scene.parts[it.p].v; nI += scene.parts[it.p].t * 3; }
    const pos = new Float32Array(nV * 3), nrm = new Float32Array(nV * 3), idx = new Uint32Array(nI);
    let vo = 0, io = 0;
    for (const it of list) {
      const part = scene.parts[it.p];
      m4.fromArray(it.m);
      fillInto(pos, nrm, idx, vo, io, part, m4);
      vo += part.v; io += part.t * 3;
    }
    const matName = b.id.split('.')[1];
    const mesh = new THREE.Mesh(geometryFrom(pos, nrm, idx), mat[matName] || mat.paint);
    mesh.name = b.id;
    mesh.castShadow = matName !== 'pc' && matName !== 'smoke';
    mesh.receiveShadow = true;
    mesh.userData.mat = matName;
    (groups[b.id.split('.')[0]] || root).add(mesh);
    meshes.push(mesh);
  });

  // ---- rotors (spindle rotor, lead screws, fan impellers): geometry re-centred on the pivot ----
  const rotors = [];
  const byDyn = new Map();
  for (const it of scene.instances) if (scene.buckets[it.b].dynamic) byDyn.set(it.b, it);
  for (const d of scene.dynamics) {
    const it = byDyn.get(d.bucket);
    const part = scene.parts[it.p];
    const pos = new Float32Array(part.v * 3), nrm = new Float32Array(part.v * 3), idx = new Uint32Array(part.t * 3);
    m4.fromArray(it.m);
    fillInto(pos, nrm, idx, 0, 0, part, m4);
    for (let k = 0; k < pos.length; k += 3) { pos[k] -= d.pivot[0]; pos[k + 1] -= d.pivot[1]; pos[k + 2] -= d.pivot[2]; }
    const mesh = new THREE.Mesh(geometryFrom(pos, nrm, idx), mat[scene.buckets[d.bucket].mat] || mat.steel);
    mesh.position.set(d.pivot[0], d.pivot[1], d.pivot[2]);
    mesh.castShadow = true; mesh.receiveShadow = true;
    (groups[d.group] || root).add(mesh);
    rotors.push({ mesh, axis: new THREE.Vector3(...d.axis), tag: d.tag, angle: 0, size: d.size, group: d.group });
  }
  const spindleRotor = rotors.find((r) => r.tag === 'spindle_rotor' && Math.max(...r.size) > 100) || rotors.find((r) => r.tag === 'spindle_rotor');
  const screws = rotors.filter((r) => r.tag === 'screw' || r.tag === 'pulley');
  const fans = rotors.filter((r) => r.tag === 'fan');
  // small balancing rings of the rotor turn with the spindle as well
  const rotorRings = rotors.filter((r) => r.tag === 'spindle_rotor' && r !== spindleRotor);

  // procedural impeller for the spindle fan (the CAD has only its cover)
  const spindleFan = makeImpeller(mat.fanblade, 36);
  const fanAnchor = A.spindleFan || [-18.16, 397.0, -223.9];
  spindleFan.position.set(fanAnchor[0], fanAnchor[1] - 6, fanAnchor[2]);
  groups.z.add(spindleFan);

  // ---- drag chains ----
  const chains = [];
  for (const ch of scene.chains) {
    const parent = groups[ch.parent] || root;
    const pieces = ch.pieces.map((q) => {
      const p = scene.parts[q.p];
      const mesh = new THREE.Mesh(geometryFrom(p.p.slice(), p.n.slice(), p.i.slice()), mat.plastic);
      mesh.matrixAutoUpdate = false;
      mesh.castShadow = true; mesh.receiveShadow = true;
      root.add(mesh);
      return { s: q.s, c: new THREE.Vector3(...q.c), t: new THREE.Vector3(...q.t), m: new THREE.Matrix4().fromArray(q.m), mesh };
    });
    chains.push({ id: ch.id, parent, pieces, u: new THREE.Vector3(...ch.u), n: new THREE.Vector3(...ch.n), k: new THREE.Vector3(...ch.k), f: new THREE.Vector3(...ch.f), r: ch.r, len: ch.len, a0: ch.a0, d0: ch.d0 });
  }

  // ---- door: clamshell PC cover hinged on the two top-rear pins ----
  const door = groups.door;
  let doorAxis = null, doorPivot = null;
  if (A.hinge && A.hinge.length >= 2) {
    const a = new THREE.Vector3(...A.hinge[0]), b = new THREE.Vector3(...A.hinge[1]);
    doorPivot = a.clone().lerp(b, 0.5);
    doorAxis = b.clone().sub(a).normalize();
    door.position.copy(doorPivot);
    const inv = new THREE.Matrix4().makeTranslation(-doorPivot.x, -doorPivot.y, -doorPivot.z);
    for (const child of [...door.children]) { child.matrixAutoUpdate = false; child.matrix.copy(inv); child.matrixWorldNeedsUpdate = true; }
  }
  const shellMeshes = meshes.filter((m) => m.parent === groups.shell);
  const pcMeshes = meshes.filter((m) => m.userData.mat === 'pc');
  const topMeshes = meshes.filter((m) => /PC上盖|外框PC/.test(m.name) || m.name.startsWith('shell.pc'));

  // ---- light strips laid on the real surfaces: rows of parallel rays find the first face of the merged meshes and
  // the hits become thin emissive tubes (base front, both door edges, table front, both edges of the spindle cover) ----
  const bbox = new THREE.Box3().setFromObject(root);
  const strips = [];
  const stripMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(DEFAULT_THEME.strip.color).multiplyScalar(DEFAULT_THEME.strip.intensity) });
  const ray = new THREE.Raycaster();
  const TO_BACK = new THREE.Vector3(0, 0, -1);
  function lightLines(targets, parent, shift, axis, fixed, from, to, steps, radius) {
    let run = [];
    const nominal = Math.abs(to - from) / steps;
    const flush = () => {
      if (run.length < 3) { run = []; return; }
      const tube = new THREE.Mesh(new THREE.TubeGeometry(new THREE.CatmullRomCurve3(run), run.length * 3, radius, 6, false), stripMat);
      tube.position.copy(shift);
      parent.add(tube); strips.push(tube); run = [];
    };
    for (let i = 0; i <= steps; i++) {
      const v = from + (to - from) * (i / steps);
      ray.set(axis === 'y' ? new THREE.Vector3(fixed, v, bbox.max.z + 500) : new THREE.Vector3(v, fixed, bbox.max.z + 500), TO_BACK);
      const h = ray.intersectObjects(targets, false)[0];
      if (!h) { flush(); continue; }
      const p = h.point.clone().addScaledVector(h.face.normal, radius + 0.6);
      if (run.length && p.distanceTo(run[run.length - 1]) > nominal * 2.6) flush();
      run.push(p);
    }
    flush();
    return strips.length;
  }
  const box = (o) => new THREE.Box3().setFromObject(o);
  const zero = new THREE.Vector3();
  // base: front bottom edge (the frame's front face sits at world y 18..72)
  const fixedMeshes = meshes.filter((m) => m.parent === root);
  lightLines(fixedMeshes, root, zero, 'x', 34, -200, 200, 34, 1.5);
  // table: front edge (moves with the table)
  const tableMeshes = meshes.filter((m) => m.parent === groups.y && m.userData.mat === 'table');
  if (tableMeshes.length) {
    lightLines(tableMeshes, groups.y, zero, 'x', MC.tableTopY - 9, MC.work.x0 - 10, MC.work.x1 + 10, 30, 1.2);
  }
  // tool rack: one line of light along the front top edge of the rack (anchored on the rack box, moves with the table)
  const stripLine = (a, b, radius, parent) => {
    const d = b.clone().sub(a), n = d.length();
    if (n < 20) return null;
    const tube = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, n, 6, 1, true), stripMat);
    tube.position.copy(a).addScaledVector(d, 0.5);
    tube.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), d.normalize());
    parent.add(tube); strips.push(tube);
    return tube;
  };
  if (A.rack) {
    const rb = A.rack.bb;
    stripLine(new THREE.Vector3(rb[0] + 14, rb[4] - 2, rb[5] + 1.2), new THREE.Vector3(rb[3] - 14, rb[4] - 2, rb[5] + 1.2), 1.3, groups.y);
  }

  // ---- lit display: a UI panel placed on the largest face of the screen (thinnest axis of its box = the normal) ----
  let screenGlow = null;
  try {
    const scr = meshes.filter((m) => m.parent === groups.screen && m.userData.mat !== 'pc');
    const sb = A.screen ? new THREE.Box3(new THREE.Vector3(...A.screen.bb.slice(0, 3)), new THREE.Vector3(...A.screen.bb.slice(3, 6))) : null;
    if (scr.length && sb) {
      const size = sb.getSize(new THREE.Vector3()), c = sb.getCenter(new THREE.Vector3());
      const ax = [0, 1, 2].sort((a, b) => size.getComponent(a) - size.getComponent(b))[0];
      const n = new THREE.Vector3(); n.setComponent(ax, 1);
      if (n.y * 0.35 + n.z < 0) n.negate();                       // the display looks towards the operator (front / up)
      ray.set(c.clone().addScaledVector(n, 600), n.clone().negate());
      let h = ray.intersectObjects(scr, false)[0];
      if (!h) { n.negate(); ray.set(c.clone().addScaledVector(n, 600), n.clone().negate()); h = ray.intersectObjects(scr, false)[0]; }
      if (h) {
        const [t1, t2] = [0, 1, 2].filter((k) => k !== ax);
        const cv = document.createElement('canvas'); cv.width = 512; cv.height = 320;
        const g = cv.getContext('2d');
        const grd = g.createLinearGradient(0, 0, 0, 320);
        grd.addColorStop(0, '#0b2233'); grd.addColorStop(1, '#050c14');
        g.fillStyle = grd; g.fillRect(0, 0, 512, 320);
        g.fillStyle = '#35d6ff'; g.fillRect(0, 0, 512, 34);
        g.fillStyle = '#04121c'; g.font = '700 20px "Segoe UI", Arial, sans-serif'; g.fillText('MAKERA  A1S', 18, 24);
        g.fillStyle = '#9fe9ff'; g.font = '600 44px "Segoe UI", Arial, sans-serif'; g.fillText('X 0.000', 24, 104);
        g.font = '600 22px "Segoe UI", Arial, sans-serif'; g.fillStyle = '#7fb8cc';
        g.fillText('Y 0.000   Z 0.000', 24, 140); g.fillText('Idle · T3 · S 0 rpm', 24, 176);
        g.strokeStyle = 'rgba(53,214,255,.35)'; g.lineWidth = 1;
        for (let i = 0; i <= 8; i++) { g.beginPath(); g.moveTo(24 + i * 34, 206); g.lineTo(24 + i * 34, 300); g.stroke(); }
        for (let i = 0; i <= 3; i++) { g.beginPath(); g.moveTo(24, 206 + i * 31.3); g.lineTo(296, 206 + i * 31.3); g.stroke(); }
        g.strokeStyle = '#35d6ff'; g.lineWidth = 2.5; g.beginPath();
        for (let x = 0; x <= 272; x += 4) { const y = 256 - Math.sin(x * 0.045) * 34 * Math.sin(x * 0.011); if (x) g.lineTo(24 + x, y); else g.moveTo(24 + x, y); }
        g.stroke();
        for (let i = 0; i < 5; i++) { g.fillStyle = i === 2 ? '#ffd27a' : '#1d6a86'; const bh = 30 + i * 16; g.fillRect(330 + i * 34, 300 - bh, 22, bh); }
        const tex = new THREE.CanvasTexture(cv); tex.colorSpace = THREE.SRGBColorSpace;
        const w = size.getComponent(t1) * 0.84, hgt = size.getComponent(t2) * 0.8;
        if (w > 60 && hgt > 40) {
          screenGlow = new THREE.Mesh(new THREE.PlaneGeometry(w, hgt), new THREE.MeshBasicMaterial({ map: tex, color: new THREE.Color(1.25, 1.25, 1.25) }));
          screenGlow.position.copy(h.point).addScaledVector(n, 1.2);
          screenGlow.lookAt(h.point.clone().add(n));
          groups.screen.add(screenGlow);
        }
      }
    }
  } catch (err) { screenGlow = null; }

  // ---- tools: 12 rack tools + wireless probe + the tool held by the spindle ----
  const tools = makeTools(A, MC, mat, acc);
  groups.y.add(tools.rack, tools.probe);          // rack and probe seat travel with the table
  groups.z.add(tools.held);
  const lidPrint = makeLidPrint(A);
  if (lidPrint) groups.lid.add(lidPrint);

  // ---- effects ----
  const fx = makeEffects(root, groups, A, MC, mat, acc, opts, tools);
  root.add(fx.group);

  // ---- tool trail (machining / jog path), preallocated fat line in table space so it stays on the workpiece ----
  const trail = makeTrail(acc);
  groups.y.add(trail.line);
  const trailState = { on: false, last: new THREE.Vector3(NaN, NaN, NaN) };
  const trailTip = new THREE.Vector3();

  function updateTrail(tip, state) {
    const want = !!state.trail;
    // root-space tip -> table-local (the table carries the trail along Y); the path is drawn on the board surface
    trailTip.set(tip.x, MC.tableTopY + 0.6, tip.z - groups.y.position.z);
    if (want && !trailState.on) trailState.last.copy(trailTip);            // trail just enabled: start here without a jump line
    if (want && trailState.on && trailTip.distanceTo(trailState.last) > 0.4) {
      trail.push(trailState.last, trailTip, state.cutting !== false);
      trailState.last.copy(trailTip);
    }
    trailState.on = want;
  }

  function clearTrail() { trail.clear(); trailState.last.set(NaN, NaN, NaN); trailState.on = false; }

  // ---------------------------------------------------------------- state
  const LID_OPEN_Y = -20, LID_CLOSED_Y = -70;
  const clamp01 = (v) => Math.min(1, Math.max(0, v));
  const mechanicalLid = (y) => clamp01((LID_OPEN_Y - y) / (LID_OPEN_Y - LID_CLOSED_Y));
  const cur = { x: MC.xPose, y: MC.yPose, z: 0, door: 0, lid: mechanicalLid(MC.yPose), light: 0, led: 0, key: 0, air: 0, vac: 0, laser: 0 };
  const tip = new THREE.Vector3(A.spindle[0], A.spindle[3] - MC.toolLen, A.spindle[2]);
  let time = 0;
  let tool = 0, laserMode = false;
  // how far the point of the held item reaches below the spindle nose: end mill 39, laser module 54, probe its whole length
  let heldLen = MC.toolLen;

  // ---- TOOLLOCKER flip lid: mechanical Y linkage by default, or explicit state.lid progress (0 open .. 1 closed).
  // cur.lid advances at a bounded pace (~1.5s full travel) so a 500ms status jump still plays the full
  // lift -> fold -> slide -> close sequence instead of snapping through it in a few frames.
  const LID_TRAVEL_S = 1.5;
  const LID_A0 = LID_OPEN_ANGLE;              // open panel long axis above the horizontal (CAD pose)
  const smoothstep = (a, b, w) => { const t = Math.min(1, Math.max(0, (w - a) / (b - a))); return t * t * (3 - 2 * t); };
  function lidPose(w) {
    const L = A.lid;
    const H = { y: L.hinge[0], z: L.hinge[1] }, C0 = { y: L.center[0], z: L.center[1] }, CC = { y: L.closed[0], z: L.closed[1] };
    const lifted = { y: C0.y + 8.5, z: C0.z };            // clear of the tower slot before folding
    const flatRear = { y: 139.0, z: -345.2 };             // lying flat above the tower, clear of the beam top (135.1)
    const flatFront = { y: 139.0, z: CC.z };              // slid forward over the collar row (tops at 130.5)
    const t1 = smoothstep(0.00, 0.16, w), t2 = smoothstep(0.16, 0.50, w), t3 = smoothstep(0.50, 0.80, w), t4 = smoothstep(0.80, 1.00, w);
    let c = C0, ang = LID_A0;
    if (t1 > 0) c = { y: C0.y + (lifted.y - C0.y) * t1, z: C0.z };
    if (t2 > 0) { c = { y: lifted.y + (flatRear.y - lifted.y) * t2, z: lifted.z + (flatRear.z - lifted.z) * t2 }; ang = LID_A0 * (1 - t2); }
    if (t3 > 0) { c = { y: flatRear.y + (flatFront.y - flatRear.y) * t3, z: flatRear.z + (flatFront.z - flatRear.z) * t3 }; ang = 0; }
    if (t4 > 0) { c = { y: flatFront.y + (CC.y - flatFront.y) * t4, z: flatFront.z + (CC.z - flatFront.z) * t4 }; ang = (Math.PI / 2) * t4; }
    // panel centre relative to the hinge in the open pose, turned with the panel (CCW in the z-y plane)
    const d = ang - LID_A0, cs = Math.cos(d), sn = Math.sin(d);
    const vz = C0.z - H.z, vy = C0.y - H.y;
    return { x: -d, y: c.y - (vz * sn + vy * cs), z: c.z - (vz * cs - vy * sn) };
  }
  const tmpV = new THREE.Vector3(), tmpQ = new THREE.Quaternion(), tmpM = new THREE.Matrix4(), R = new THREE.Matrix4(), TP = new THREE.Matrix4(), TC = new THREE.Matrix4();

  function applyTool() {
    const n = laserMode ? -2 : tool;
    tools.rack.children.forEach((t) => { t.visible = t.userData.tool !== n; });     // the slot of the tool in the spindle stays empty
    tools.laser.visible = laserMode;
    tools.heldTool.visible = !laserMode && n >= 1 && n <= 12;
    tools.probe.visible = n !== -3;
    tools.heldProbe.visible = n === -3;
    heldLen = laserMode ? LASER_LEN : n === -3 ? PROBE.len : MC.toolLen;
  }

  // tool numbers follow the firmware convention: 1..12 rack tools, 8888 laser module, 9999 wireless probe, 0 empty
  function setTool(n) { tool = n === 9999 ? -3 : n === 8888 ? -2 : (n | 0); applyTool(); }
  function setLaserMode(on) { laserMode = !!on; applyTool(); }

  let shellMode = 'glass', topHidden = false;
  const topMeshSet = new Set(topMeshes);
  function applyShellVisibility() {
    for (const m of shellMeshes) m.visible = shellMode !== 'hidden' && !(topHidden && topMeshSet.has(m));
    for (const m of doorMeshes()) m.visible = shellMode !== 'hidden';
  }
  function setShell(mode) {
    shellMode = mode;
    applyShellVisibility();
    for (const m of pcMeshes) {
      m.material = mode === 'solid' ? mat.pcSolid : mat.pc;
      m.castShadow = false;
    }
    fx.onShell(mode);
  }
  function doorMeshes() { return door.children; }
  function setTopVisible(v) { topHidden = !v; applyShellVisibility(); }

  function updateChain(ch, delta, offset) {
    const a = ch.a0 + delta / 2;                 // fixed-run length; the bend travels half the moving end's displacement
    const bendLen = Math.PI * ch.r;
    const C = ch.f.clone().addScaledVector(ch.u, a).addScaledVector(ch.n, ch.r).add(offset);
    const F = ch.f.clone().add(offset);
    const P = new THREE.Vector3(), T = new THREE.Vector3(), cross = new THREE.Vector3();
    for (const q of ch.pieces) {
      const s = q.s;
      if (s <= a) { P.copy(F).addScaledVector(ch.u, s); T.copy(ch.u); }
      else if (s <= a + bendLen) {
        const th = (s - a) / ch.r;
        P.copy(C).addScaledVector(ch.n, -ch.r * Math.cos(th)).addScaledVector(ch.u, ch.r * Math.sin(th));
        T.copy(ch.n).multiplyScalar(Math.sin(th)).addScaledVector(ch.u, Math.cos(th));
      } else { P.copy(C).addScaledVector(ch.n, ch.r).addScaledVector(ch.u, -(s - a - bendLen)); T.copy(ch.u).negate(); }
      cross.crossVectors(q.t, T);
      tmpQ.setFromAxisAngle(ch.k, Math.atan2(cross.dot(ch.k), q.t.dot(T)));
      R.makeRotationFromQuaternion(tmpQ);
      TC.makeTranslation(-q.c.x, -q.c.y, -q.c.z);
      TP.makeTranslation(P.x, P.y, P.z);
      tmpM.copy(TC).premultiply(R).premultiply(TP);
      q.mesh.matrix.multiplyMatrices(tmpM, q.m);
      q.mesh.matrixWorldNeedsUpdate = true;
    }
  }

  function update(dt, state = {}) {
    dt = Math.max(0, Math.min(dt, 0.1));   // a negative dt (frame timestamp older than the clock) would poison every smoothed value
    time += dt;
    const k = 1 - Math.exp(-dt / 0.07);
    cur.x += ((state.x ?? cur.x) - cur.x) * k;
    cur.y += ((state.y ?? cur.y) - cur.y) * k;
    cur.z += ((state.z ?? cur.z) - cur.z) * k;
    cur.door += ((state.door ?? cur.door) - cur.door) * (1 - Math.exp(-dt / 0.25));
    groups.x.position.x = cur.x - MC.xPose;
    groups.z.position.y = cur.z - MC.zPose;
    groups.y.position.z = cur.y - MC.yPose;
    // TOOLLOCKER flip lid: mechanical from table Y, or explicit 0..1 progress override
    if (A.lid) {
      const targetW = typeof state.lid === 'number' ? clamp01(state.lid) : mechanicalLid(cur.y);
      const step = dt / LID_TRAVEL_S;
      cur.lid = targetW > cur.lid ? Math.min(targetW, cur.lid + step) : Math.max(targetW, cur.lid - step);
      const p = lidPose(cur.lid);
      groups.lid.position.set(0, p.y, p.z);
      groups.lid.rotation.x = p.x;
    }
    if (doorAxis) door.quaternion.setFromAxisAngle(doorAxis, -cur.door * 1.05);

    // rotors
    const rpm = state.rpm || 0;
    if (spindleRotor) {
      spindleRotor.angle += rpm / 60 * 2 * Math.PI * dt;
      spindleRotor.mesh.quaternion.setFromAxisAngle(spindleRotor.axis, spindleRotor.angle);
      for (const r of rotorRings) r.mesh.quaternion.copy(spindleRotor.mesh.quaternion);
    }
    const pitch = 5;
    for (const s of screws) {
      const travel = s.axis.x ? cur.x : s.axis.y ? cur.z : cur.y;
      s.mesh.quaternion.setFromAxisAngle(s.axis, travel / pitch * 2 * Math.PI);
    }
    const fanSpeed = state.fanMachine ? 2600 / 60 * 2 * Math.PI : 0;
    const fanSp = state.fanSpindle ? 3000 / 60 * 2 * Math.PI : 0;
    for (const f of fans) { f.angle += fanSpeed * dt; f.mesh.quaternion.setFromAxisAngle(f.axis, f.angle); }
    spindleFan.rotation.y += fanSp * dt;

    // drag chains
    for (const ch of chains) {
      const off = ch.parent === groups.x ? tmpV.set(groups.x.position.x, 0, 0) : tmpV.set(0, 0, 0);
      const delta = ch.id === 'chain_z' ? -cur.z : ch.id === 'chain_x' ? cur.x - MC.xPose : -(cur.y - MC.yPose);
      updateChain(ch, delta, off);
    }

    // tip (root space)
    tip.set(A.spindle[0] + groups.x.position.x, A.spindle[3] - heldLen + cur.z, A.spindle[2]);
    updateTrail(tip, state);
    fx.update(dt, state, cur, time, { x: cur.x, y: cur.y, z: cur.z, tip, laserMode, tool: laserMode ? -2 : tool, heldLen });
    return tip;
  }

  // swap the look in place (materials are shared by reference all over the runtime); returns the resolved theme
  function applyTheme(theme) {
    const th = theme || DEFAULT_THEME;
    for (const key of OPAQUE) {
      const p = th[key]; if (!p) continue;
      const m = mat[key];
      if (p.color !== undefined) m.color.set(p.color);
      if (p.metalness !== undefined) m.metalness = p.metalness;
      if (p.roughness !== undefined) m.roughness = p.roughness;
      if (p.clearcoat !== undefined) m.clearcoat = p.clearcoat;
      if (p.clearcoatRoughness !== undefined) m.clearcoatRoughness = p.clearcoatRoughness;
      m._u.uRimK.value = th.rim.strength * (RIM_WEIGHT[key] || 0.5);
      m._u.uGridK.value = key === 'table' ? th.grid.strength : key === 'board' ? th.grid.strength * 0.8 : 0;
    }
    const sh = mat._shared;
    sh.uRim.value.set(th.rim.color); sh.uRimP.value = th.rim.power;
    sh.uGrid.value.set(th.grid.color); sh.uGridStep.value = th.grid.step;
    sh.uGlass.value.set(th.pc.opacity, th.pc.edge);
    mat.pc.color.set(th.pc.color);
    mat.pcSolid.color.set(th.pc.solidColor);
    mat.pc._u.uRimK.value = th.rim.strength * 1.3;
    mat.pcSolid._u.uRimK.value = th.rim.strength * 1.3;
    if (th.smoke) { mat.smoke.color.set(th.smoke.color); mat.smoke.opacity = th.smoke.opacity; mat.smoke._u.uRimK.value = th.rim.strength * 0.9; }
    stripMat.color.set(th.strip.color).multiplyScalar(th.strip.intensity);
    LOOK.led = th.led; LOOK.lamp = th.lamp.intensity; LOOK.lampColor = th.lamp.color;
    mat.lamp.emissive.set(th.lamp.color);
    if (th.accent !== undefined) { mat.led.emissive.set(th.accent); mat.accent.emissive.set(th.accent); fx.setAccent(th.accent); }
    return th;
  }

  return { root, groups, mat, meshes, rotors, chains, A, MC, update, cur, get lidProgress() { return cur.lid; }, setShell, setTopVisible, setTool, setLaserMode, fx, tools, tip, trail, clearTrail, applyTheme, bbox, strips, screenGlow, PROBE,
    get tool() { return laserMode ? -2 : tool; }, get laserMode() { return laserMode; }, get heldLen() { return heldLen; } };
}
// ---------------------------------------------------------------------------------------------
// Tool trail: constant-width glowing lines in screen space (custom shader, no addon dependency).
const TRAIL_MAX = 6000;
function makeTrail(acc) {
  const pos = new Float32Array(TRAIL_MAX * 4 * 3);
  const other = new Float32Array(TRAIL_MAX * 4 * 3);
  const side = new Float32Array(TRAIL_MAX * 4);
  const col = new Float32Array(TRAIL_MAX * 4 * 3);
  const alpha = new Float32Array(TRAIL_MAX * 4);
  const idx = new Uint32Array(TRAIL_MAX * 6);
  for (let i = 0; i < TRAIL_MAX; i++) {
    idx.set([i * 4, i * 4 + 2, i * 4 + 1, i * 4 + 2, i * 4 + 3, i * 4 + 1], i * 6);
    side[i * 4] = -1; side[i * 4 + 1] = 1; side[i * 4 + 2] = -1; side[i * 4 + 3] = 1;   // a-left, a-right, b-left, b-right
  }
  const geo = new THREE.BufferGeometry();
  const aPos = new THREE.BufferAttribute(pos, 3), aOther = new THREE.BufferAttribute(other, 3), aSide = new THREE.BufferAttribute(side, 1), aCol = new THREE.BufferAttribute(col, 3), aAlpha = new THREE.BufferAttribute(alpha, 1);
  aSide.setUsage(THREE.StaticDrawUsage); aPos.setUsage(THREE.DynamicDrawUsage); aOther.setUsage(THREE.DynamicDrawUsage); aCol.setUsage(THREE.DynamicDrawUsage); aAlpha.setUsage(THREE.DynamicDrawUsage);
  geo.setAttribute('position', aPos); geo.setAttribute('aOther', aOther); geo.setAttribute('aSide', aSide); geo.setAttribute('aColor', aCol); geo.setAttribute('aAlpha', aAlpha);
  geo.setIndex(new THREE.BufferAttribute(idx, 1));
  geo.setDrawRange(0, 0);
  const mat = new THREE.ShaderMaterial({
    uniforms: { uViewport: { value: new THREE.Vector2(400, 300) }, uWidth: { value: 2.2 }, uOpacity: { value: 1 } },
    vertexShader: `
      attribute vec3 aOther; attribute float aSide; attribute vec3 aColor; attribute float aAlpha;
      uniform vec2 uViewport; uniform float uWidth;
      varying vec3 vColor; varying float vAlpha;
      void main() {
        vec4 c0 = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
        vec4 c1 = projectionMatrix * modelViewMatrix * vec4(aOther, 1.0);
        vec2 s0 = c0.xy / c0.w * uViewport;
        vec2 s1 = c1.xy / c1.w * uViewport;
        vec2 d = s1 - s0; float l = length(d); d = l > 1e-6 ? d / l : vec2(1.0, 0.0);
        c0.xy += vec2(-d.y, d.x) * aSide * uWidth / uViewport * c0.w;
        gl_Position = c0;
        vColor = aColor; vAlpha = aAlpha;
      }`,
    fragmentShader: `
      precision mediump float; varying vec3 vColor; varying float vAlpha; uniform float uOpacity;
      void main() { gl_FragColor = vec4(vColor * vAlpha * uOpacity, 1.0); }`,
    transparent: true, depthTest: true, depthWrite: false, blending: THREE.AdditiveBlending,   // depth-tested: the trail lies on the board and disappears behind the frame
  });
  const line = new THREE.Mesh(geo, mat);
  line.frustumCulled = false;
  line.renderOrder = 15;
  const cut = new THREE.Color(acc);
  const rapid = new THREE.Color(0x3a6f99);
  let head = 0, count = 0;
  function write(k, a, b, c, al) {
    for (let j = 0; j < 2; j++) {
      const p = j ? b : a, q = j ? a : b;
      pos.set([p.x, p.y, p.z], (k * 4 + j * 2) * 3); other.set([q.x, q.y, q.z], (k * 4 + j * 2) * 3);
      pos.set([p.x, p.y, p.z], (k * 4 + j * 2 + 1) * 3); other.set([q.x, q.y, q.z], (k * 4 + j * 2 + 1) * 3);
      for (let v = 0; v < 2; v++) { col.set([c.r, c.g, c.b], (k * 4 + j * 2 + v) * 3); alpha[k * 4 + j * 2 + v] = al; }
    }
    for (const at of [aPos, aOther, aCol, aAlpha]) at.needsUpdate = true;
  }
  return {
    line,
    push(a, b, cutting) { write(head % TRAIL_MAX, a, b, cutting ? cut : rapid, cutting ? 1 : 0.45); head++; count = Math.min(count + 1, TRAIL_MAX); geo.setDrawRange(0, count * 6); },
    clear() { head = 0; count = 0; geo.setDrawRange(0, 0); },
    get count() { return count; },
    setViewport(w, h) { mat.uniforms.uViewport.value.set(w / 2, h / 2); },
  };
}

// ---------------------------------------------------------------------------------------------
function makeImpeller(material, radius) {
  const g = new THREE.Group();
  const hub = new THREE.Mesh(new THREE.CylinderGeometry(radius * 0.32, radius * 0.32, 9, 20), material);
  g.add(hub);
  const blade = new THREE.BoxGeometry(radius * 0.78, 1.4, radius * 0.34);
  for (let i = 0; i < 7; i++) {
    const b = new THREE.Mesh(blade, material);
    b.position.set(Math.cos(i / 7 * Math.PI * 2) * radius * 0.58, 0, Math.sin(i / 7 * Math.PI * 2) * radius * 0.58);
    b.rotation.y = -i / 7 * Math.PI * 2 + Math.PI / 2;
    b.rotation.x = 0.6;
    g.add(b);
  }
  return g;
}

// Tool and probe dimensions (mm). A rack tool is a short 50 mm end mill (1/8" — 3.175 mm shank and cutter, like the
// Makera tool kit) standing cutter-down in its collar: the collar spans y 115.5..130.5 (anchor at its centre) and
// the tool's tip sits in the spring pocket below it, so only ~13 mm of smooth shank shows above the collar, exactly
// as on the real TOOLLOCKER. Clamped in the spindle, 39 mm of it show below the collet nose (the remaining 11 mm
// sit inside the collet) — the fluted cutter is what you see below the collet.
const TOOL_TOTAL = 50, TOOL_FLUTE = 12, TOOL_R = 1.5875, LASER_LEN = 54;
const RACK_TIP_DROP = 29.5;                                  // tool tip below the slot anchor (collar centre)
const slotTipY = (s) => s[1] - RACK_TIP_DROP;
// Wireless probe. The CAD assembly only carries its charging seat (EDU-无线探针座, 23.8 mm square), so the body is built here:
// stylus -> nose cone -> status LED ring -> body -> charge band -> cap -> tail shaft (6 mm, clamped by the collet).
// Origin at the stylus tip, +Y up. Makera publishes no dimensions; these are an estimate fitted to the seat: docked,
// the body sinks into the seat block (bottom at its lower rim) and the cap ends level with the collar tops.
const PROBE = { stylusTop: 8, noseTop: 12, ledY: 13.2, bodyR: 9.5, bodyTop: 40, shaftTop: 62, len: 62, dockTipY: 83 };
const LED_YELLOW = 0xffc21a, LED_GREEN = 0x3dff6a;
// TOOLLOCKER flip lid: panel long axis above the horizontal in the CAD (open) pose, and the print on its outer face
const LID_OPEN_ANGLE = 72 * Math.PI / 180;

// "TOOLLOCKER ... 12 + 1 ATC" printed in white on the smoked lid; the plane is part of groups.lid (hinge-local) and
// sits just off the outer face, so it turns with the lid and reads from the front both open and closed
function makeLidPrint(A) {
  const L = A.lid;
  if (!L) return null;
  const c = document.createElement('canvas');
  c.width = 1024; c.height = 96;
  const g = c.getContext('2d');
  g.clearRect(0, 0, c.width, c.height);
  g.fillStyle = 'rgba(232,240,250,0.94)';
  g.font = '600 58px "Segoe UI", "Helvetica Neue", Arial, sans-serif';
  g.textBaseline = 'middle';
  g.textAlign = 'left';
  g.fillText('TOOLLOCKER', 46, 52);
  g.textAlign = 'right';
  g.fillText('12 + 1 ATC', 978, 52);
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 4;
  const mesh = new THREE.Mesh(
    new THREE.PlaneGeometry(286, 27),
    new THREE.MeshBasicMaterial({ map: tex, transparent: true, opacity: 0.94, depthWrite: false, side: THREE.DoubleSide, color: 0xffffff }),
  );
  const a = Math.PI / 2 - LID_OPEN_ANGLE;                 // outer face normal (front, slightly down) and tilt of the print
  const dz = L.center[1] - L.hinge[1], dy = L.center[0] - L.hinge[0];
  const ux = Math.cos(LID_OPEN_ANGLE), uy = Math.sin(LID_OPEN_ANGLE);
  mesh.position.set(0, dy - uy * 2 + (-Math.sin(a)) * 2.9, dz - ux * 2 + Math.cos(a) * 2.9);
  mesh.rotation.x = a;
  mesh.renderOrder = 4;
  mesh.name = 'lidPrint';
  return mesh;
}

function makeTools(A, MC, mat, acc) {
  // tools follow the theme: shank = steel, cutter = ground carbide with helical flutes
  const steel = mat.steel;
  // helical flute look: diagonal dark bands on a grayscale canvas (a cylinder's u+v lines wrap into a helix)
  const fluteMat = (() => {
    const cv = document.createElement('canvas'); cv.width = 64; cv.height = 64;
    const c = cv.getContext('2d');
    c.fillStyle = '#8a93a0'; c.fillRect(0, 0, 64, 64);
    c.strokeStyle = '#20252d'; c.lineWidth = 6;
    for (let k = -64; k < 128; k += 16) { c.beginPath(); c.moveTo(k, 0); c.lineTo(k + 64, 64); c.stroke(); }
    const tex = new THREE.CanvasTexture(cv);
    tex.wrapS = tex.wrapT = THREE.RepeatWrapping; tex.colorSpace = THREE.SRGBColorSpace;
    return new THREE.MeshStandardMaterial({ color: 0xc8d0da, metalness: 0.92, roughness: 0.28, map: tex });
  })();
  // origin at the cutter tip, +Y towards the shank: tip chamfer 0..0.8, flutes 0.8..TOOL_FLUTE, shank TOOL_FLUTE..total
  const toolGeo = (total) => {
    const g = new THREE.Group();
    const fl = Math.min(TOOL_FLUTE, total);
    const chamfer = new THREE.Mesh(new THREE.CylinderGeometry(TOOL_R, TOOL_R * 0.82, 0.8, 16), mat.blackmetal);
    chamfer.position.y = 0.4;
    const flute = new THREE.Mesh(new THREE.CylinderGeometry(TOOL_R, TOOL_R, fl - 0.8, 16), fluteMat);
    flute.position.y = 0.8 + (fl - 0.8) / 2;
    const shank = new THREE.Mesh(new THREE.CylinderGeometry(TOOL_R, TOOL_R, total - fl, 16), steel);
    shank.position.y = fl + (total - fl) / 2;
    chamfer.castShadow = flute.castShadow = shank.castShadow = true;
    g.add(shank, flute, chamfer);
    return g;
  };
  const rack = new THREE.Group();
  rack.name = 'rackTools';
  // numbered like the firmware: T1 is the rightmost slot
  (A.slots || []).forEach((s, i) => {
    const t = toolGeo(TOOL_TOTAL);
    t.position.set(s[0], slotTipY(s), s[2]);
    t.userData.tool = A.slots.length - i;
    rack.add(t);
  });
  const probeGeo = () => {
    const g = new THREE.Group();
    const add = (geo, m, y) => { const me = new THREE.Mesh(geo, m); me.position.y = y; me.castShadow = true; g.add(me); return me; };
    add(new THREE.SphereGeometry(1.2, 16, 12), steel, 1.2);                               // ball tip 0..2.4
    add(new THREE.CylinderGeometry(1.0, 1.0, PROBE.stylusTop - 2.4, 12), steel, (PROBE.stylusTop + 2.4) / 2);   // stylus 2.4..8
    add(new THREE.CylinderGeometry(8.6, 1.8, PROBE.noseTop - PROBE.stylusTop, 40), mat.blackmetal, (PROBE.noseTop + PROBE.stylusTop) / 2);   // nose cone 8..12
    add(new THREE.CylinderGeometry(PROBE.bodyR + 0.2, PROBE.bodyR + 0.2, 2.4, 40), mat.probeLed, PROBE.ledY);   // status LED ring 12..14.4
    add(new THREE.CylinderGeometry(PROBE.bodyR, PROBE.bodyR, PROBE.bodyTop - 14.4, 40), mat.blackmetal, (PROBE.bodyTop + 14.4) / 2);   // body 14.4..40
    add(new THREE.CylinderGeometry(PROBE.bodyR + 0.15, PROBE.bodyR + 0.15, 1.0, 40), mat.accent, 26);          // accent ring
    add(new THREE.CylinderGeometry(PROBE.bodyR + 0.1, PROBE.bodyR + 0.1, 2.4, 40), steel, 36.5);               // charge band 35.3..37.7
    add(new THREE.CylinderGeometry(6, PROBE.bodyR, 4, 40), mat.blackmetal, PROBE.bodyTop + 2);                  // cap 40..44
    add(new THREE.CylinderGeometry(3.1, 3.1, PROBE.shaftTop - (PROBE.bodyTop + 4), 20), steel, (PROBE.shaftTop + PROBE.bodyTop + 4) / 2);   // tail shaft 44..62
    return g;
  };
  // probe docked in its seat on the rack (table space); charged there by the coil in the seat
  const probe = probeGeo();
  if (A.probeslot) probe.position.set(A.probeslot.c[0], PROBE.dockTipY, A.probeslot.c[2]);
  // origin of `held` = spindle nose on the spindle axis; items hang down from it, their shank end at the nose (y = 0)
  const held = new THREE.Group();
  held.position.set(A.spindle[0], A.spindle[3], A.spindle[2]);
  const heldTool = toolGeo(TOOL_TOTAL);
  heldTool.position.y = -MC.toolLen;
  held.add(heldTool);
  // the wireless probe picked up by the spindle (T9999): same body, clamped by its tail shaft
  const heldProbe = probeGeo();
  heldProbe.position.y = -PROBE.len;
  heldProbe.visible = false;
  held.add(heldProbe);
  const laser = new THREE.Group();
  const body = new THREE.Mesh(new THREE.BoxGeometry(42, 46, 42), mat.blackmetal);
  body.position.y = -20;
  const lens = new THREE.Mesh(new THREE.CylinderGeometry(7, 9, 10, 18), mat.steel);
  lens.position.y = -48;
  const ring = new THREE.Mesh(new THREE.TorusGeometry(9, 1.2, 8, 24), new THREE.MeshStandardMaterial({ color: 0x1a0000, emissive: 0xff2a2a, emissiveIntensity: 1.5 }));
  ring.rotation.x = Math.PI / 2;
  ring.position.y = -53;
  laser.add(body, lens, ring);
  laser.visible = false;
  held.add(laser);
  return { rack, probe, held, heldTool, heldProbe, laser };
}

// ---------------------------------------------------------------------------------------------
// radial gradient used by the glow halos
function glowTexture(size = 128) {
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const g = c.getContext('2d');
  const grd = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
  grd.addColorStop(0, 'rgba(255,255,255,1)');
  grd.addColorStop(0.25, 'rgba(255,255,255,0.55)');
  grd.addColorStop(0.6, 'rgba(255,255,255,0.12)');
  grd.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = grd;
  g.fillRect(0, 0, size, size);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

function labelSprite(text, acc) {
  const c = document.createElement('canvas');
  c.width = 256; c.height = 64;
  const g = c.getContext('2d');
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: t, transparent: true, opacity: 0, depthWrite: false, depthTest: false }));
  s.scale.set(56, 14, 1);
  s.renderOrder = 20;
  s.userData.on = false;
  s.userData.repaint = (hex) => {
    const col = '#' + new THREE.Color(hex).getHexString();
    g.clearRect(0, 0, 256, 64);
    g.fillStyle = 'rgba(6,14,22,0.72)';
    g.strokeStyle = col;
    g.lineWidth = 2;
    roundRect(g, 4, 6, 248, 52, 14);
    g.fill(); g.stroke();
    g.fillStyle = col;
    g.font = '600 28px "Microsoft YaHei UI", "PingFang SC", "Segoe UI", sans-serif';
    g.textAlign = 'center'; g.textBaseline = 'middle';
    g.fillText(text, 128, 33);
    t.needsUpdate = true;
  };
  s.userData.repaint(acc);
  return s;
}
function roundRect(g, x, y, w, h, r) {
  g.beginPath();
  g.moveTo(x + r, y); g.arcTo(x + w, y, x + w, y + h, r); g.arcTo(x + w, y + h, x, y + h, r); g.arcTo(x, y + h, x, y, r); g.arcTo(x, y, x + w, y, r); g.closePath();
}
function makeEffects(root, groups, A, MC, mat, acc, opts, tools) {
  const group = new THREE.Group();
  group.name = 'effects';
  const off = (v) => new THREE.Vector3(v[0], v[1], v[2]);
  const labels = {};
  const addLabel = (key, text, pos, dy = 30, parent = group) => {
    const s = labelSprite(text, acc);
    s.position.copy(off(pos)).add(new THREE.Vector3(0, dy, 0));
    s.userData.y0 = s.position.y;
    parent.add(s);
    labels[key] = s;
    return s;
  };
  const P = (a) => a.c || a;
  const keyPos = A.key ? off(P(A.key)).setY(A.key.bb[4]) : new THREE.Vector3(0, 480, -85);
  const camPos = A.camera ? off(P(A.camera)) : keyPos.clone();
  const setterPos = A.toolsetter ? off(P(A.toolsetter)).setY(A.toolsetter.bb[4]) : null;
  const probePos = A.probeslot ? off(P(A.probeslot)).setY(A.probeslot.bb[4] + 2) : null;
  const nozzle = A.nozzle ? off([A.nozzle.bb[0], A.nozzle.bb[1], (A.nozzle.bb[2] + A.nozzle.bb[5]) / 2]) : new THREE.Vector3(A.spindle[0] + 12, A.spindle[3] + 10, A.spindle[2]);
  const ledSp = A.ledSpindle ? off(P(A.ledSpindle)) : new THREE.Vector3(A.spindle[0], 280, -186);
  const sol = A.solenoid ? off(P(A.solenoid)) : new THREE.Vector3(0, 300, -400);
  const tableTop = MC.tableTopY;

  // lamps: emissive shades + spot lights throwing a pool of light onto the work area (a spot keeps its reflection
  // off the side glass, where a point light showed up as a round blob)
  const lampLights = (A.lamps || []).map((l) => {
    const pl = new THREE.SpotLight(0xfff4e0, 0, 760, 0.9, 0.75, 1.5);
    pl.position.set(l[0], l[1] - 8, l[2]);
    pl.target.position.set(l[0] * 0.3, MC.tableTopY, l[2] - 70);
    group.add(pl, pl.target);
    return pl;
  });
  // status key glow light
  const keyLight = new THREE.PointLight(acc, 0, 160, 2);
  keyLight.position.copy(keyPos).add(new THREE.Vector3(0, 20, 0));
  group.add(keyLight);
  // beep ripples
  const rippleMat = new THREE.MeshBasicMaterial({ color: acc, transparent: true, opacity: 0.6, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide });
  const ripples = [0, 1, 2].map((i) => {
    const r = new THREE.Mesh(new THREE.RingGeometry(18, 22, 48), rippleMat.clone());
    r.rotation.x = -Math.PI / 2;
    r.position.copy(keyPos).add(new THREE.Vector3(0, 4, 0));
    r.visible = false;
    group.add(r);
    return r;
  });
  // indicator rings (tool setter, probe seat, camera LED, ext-out beacon); the seats travel with the table
  const ringAt = (pos, radius, color, parent = group) => {
    const r = new THREE.Mesh(new THREE.TorusGeometry(radius, 1.4, 8, 36), new THREE.MeshStandardMaterial({ color: 0x05070a, emissive: color, emissiveIntensity: 0, roughness: 0.4 }));
    r.rotation.x = Math.PI / 2;
    r.position.copy(pos);
    parent.add(r);
    return r;
  };
  const setterRing = setterPos ? ringAt(setterPos.clone().setY(A.toolsetter.bb[4] + 0.6), 9, 0x4fd8ff, groups.y) : null;
  const probeRing = probePos ? ringAt(probePos.clone().setY(A.probeslot.bb[4] + 0.6), 13, 0x4fd8ff, groups.y) : null;
  const camLed = new THREE.Mesh(new THREE.SphereGeometry(1.8, 10, 8), new THREE.MeshStandardMaterial({ color: 0x200000, emissive: 0xff3030, emissiveIntensity: 0 }));
  camLed.position.copy(camPos).add(new THREE.Vector3(20, 10, 0));
  group.add(camLed);
  const extBeacon = new THREE.Mesh(new THREE.SphereGeometry(3.2, 12, 10), new THREE.MeshStandardMaterial({ color: 0x061014, emissive: acc, emissiveIntensity: 0 }));
  extBeacon.position.copy(sol).add(new THREE.Vector3(0, 26, 0));
  group.add(extBeacon);
  const vacRing = A.dustshoe ? ringAt(off(P(A.dustshoe)).setY(A.dustshoe.bb[1] + 2), 24, 0xffb347, groups.z) : null;

  // air jet: translucent cone from the nozzle toward the tool tip
  const jetMat = new THREE.MeshBasicMaterial({ color: 0xbfefff, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide });
  const jet = new THREE.Mesh(new THREE.ConeGeometry(4.5, 1, 20, 1, true), jetMat);
  jet.visible = false;
  group.add(jet);

  // vacuum particles: chips streaming up into the dust shoe
  const PN = 90;
  const pPos = new Float32Array(PN * 3), pGeo = new THREE.BufferGeometry();
  pGeo.setAttribute('position', new THREE.BufferAttribute(pPos, 3));
  const particles = new THREE.Points(pGeo, new THREE.PointsMaterial({ color: 0xffcf8a, size: 2.2, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false, sizeAttenuation: true }));
  particles.frustumCulled = false;
  group.add(particles);
  const pSeed = Array.from({ length: PN }, (_, i) => [((i * 7919) % 97) / 97, ((i * 104729) % 89) / 89, ((i * 1299709) % 83) / 83]);

  // laser beam
  const beamMat = new THREE.MeshBasicMaterial({ color: 0xff3b2f, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false });
  const beam = new THREE.Mesh(new THREE.CylinderGeometry(0.35, 0.9, 1, 8, 1, true), beamMat);
  beam.visible = false;
  group.add(beam);
  const spot = new THREE.Mesh(new THREE.CircleGeometry(5, 24), new THREE.MeshBasicMaterial({ color: 0xff6a4a, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false }));
  spot.rotation.x = -Math.PI / 2;
  spot.visible = false;
  group.add(spot);
  const laserGlow = new THREE.PointLight(0xff3020, 0, 160, 2);
  group.add(laserGlow);
  // wireless-probe alignment laser: a thin red beam from the probe nose and a cross-hair where it lands, only while the
  // probe is held (T9999)
  const probeBeam = new THREE.Mesh(new THREE.CylinderGeometry(0.16, 0.16, 1, 6, 1, true), new THREE.MeshBasicMaterial({ color: 0xff2a2a, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false }));
  const probeSpot = new THREE.Mesh(new THREE.CircleGeometry(1.6, 16), new THREE.MeshBasicMaterial({ color: 0xff4040, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false }));
  probeSpot.rotation.x = -Math.PI / 2;
  probeBeam.visible = probeSpot.visible = false;
  group.add(probeBeam, probeSpot);
  const crossMat = new THREE.MeshBasicMaterial({ color: 0xff3a2a, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide });
  const cross = new THREE.Group();
  for (const [w, h] of [[30, 0.9], [0.9, 30]]) { const bar = new THREE.Mesh(new THREE.PlaneGeometry(w, h), crossMat); bar.rotation.x = -Math.PI / 2; cross.add(bar); }
  const crossRing = new THREE.Mesh(new THREE.RingGeometry(5.2, 6.2, 40), crossMat);
  crossRing.rotation.x = -Math.PI / 2;
  cross.add(crossRing);
  cross.visible = false;
  group.add(cross);

  // small additive halos: the bloom pass does the wide glow, these only add a soft core at the light source
  const glowTex = glowTexture();
  const halo = (x, y, z, sx, sy, color, parent = group) => {
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: glowTex, color, transparent: true, opacity: 0, blending: THREE.AdditiveBlending, depthWrite: false }));
    s.position.set(x, y, z); s.scale.set(sx, sy, 1); s.renderOrder = 12;
    parent.add(s);
    return s;
  };
  const lampHalos = (A.lamps || []).map((l) => halo(l[0], l[1] - 6, l[2], 46, 16, 0xfff1d6));
  const ledHalo = halo(ledSp.x, ledSp.y, ledSp.z + 3, 14, 100, acc);
  const keyHalo = halo(keyPos.x, keyPos.y + 2, keyPos.z, 38, 38, acc);
  const setterHalo = setterPos ? halo(setterPos.x, setterPos.y + 1, setterPos.z, 26, 26, 0x4fd8ff, groups.y) : null;
  const probeHalo = probePos ? halo(probePos.x, probePos.y + 6, probePos.z, 28, 28, 0x4fd8ff, groups.y) : null;
  const laserHalo = halo(0, 0, 0, 34, 34, 0xff4a30);
  laserHalo.visible = false;
  // status LED of the wireless probe: the same LED state shows on the body in the seat and on the one in the spindle
  const seatX = probePos ? probePos.x : 0, seatZ = probePos ? probePos.z : 0;
  const ledSeatY = PROBE.dockTipY + PROBE.ledY, ledHeldY = -(PROBE.len - PROBE.ledY);
  const probeLedHaloSeat = probePos ? halo(seatX, ledSeatY, seatZ, 30, 30, LED_YELLOW, groups.y) : null;
  const probeLedHaloHeld = halo(0, ledHeldY, 0, 30, 30, LED_YELLOW, tools.held);
  const probeLedLightSeat = new THREE.PointLight(LED_YELLOW, 0, 170, 2);
  const probeLedLightHeld = new THREE.PointLight(LED_YELLOW, 0, 170, 2);
  probeLedLightSeat.position.set(seatX, ledSeatY, seatZ);
  probeLedLightHeld.position.set(0, ledHeldY, 0);
  if (probePos) groups.y.add(probeLedLightSeat);
  tools.held.add(probeLedLightHeld);

  // holographic callouts
  const L = {
    spindle: addLabel('spindle', '主轴', [A.spindle[0] - 70, A.spindle[3] + 30, A.spindle[2] + 50], 0),
    light: addLabel('light', '照明', (A.lamps && A.lamps[0]) || [0, 450, -160], 40),
    air: addLabel('air', '吹气', nozzle.toArray(), 46),
    vacuum: addLabel('vacuum', '集尘', A.dustshoe ? P(A.dustshoe) : [0, 200, -235], 60),
    ext: addLabel('ext', '外部输出', sol.toArray(), 46),
    beep: addLabel('beep', '蜂鸣', keyPos.toArray(), 44),
    timelapse: addLabel('timelapse', '延时录像', camPos.toArray(), 70),
    fanSpindle: addLabel('fanSpindle', '主轴风扇', (A.spindleFan || [-18.16, 397, -223.9]), 46),
    fanMachine: addLabel('fanMachine', '机舱风扇', [190, 290, -420], 46),
    toolSensor: setterPos ? addLabel('toolSensor', '对刀器供电', setterPos.toArray(), 34, groups.y) : null,
    setterTouch: setterPos ? addLabel('setterTouch', '对刀中', setterPos.toArray(), 80, groups.y) : null,
    probeCharge: probePos ? addLabel('probeCharge', '探针充电', probePos.toArray(), 112, groups.y) : null,
    probePair: probePos ? addLabel('probePair', '探针配对中', probePos.toArray(), 158, groups.y) : null,
    probeTrigger: addLabel('probeTrigger', '探针触发', [A.spindle[0], A.spindle[3] - 60, A.spindle[2] + 30], 0),
    probeLaser: addLabel('probeLaser', '探针激光', [A.spindle[0], A.spindle[3] - 30, A.spindle[2]], 40),
    laser: addLabel('laser', '激光', [A.spindle[0], A.spindle[3] + 20, A.spindle[2] + 60], 0),
    door: A.hinge ? addLabel('door', '门已打开', [0, A.hinge[0][1] + 20, A.hinge[0][2] + 200], 0) : null,
  };
  if (opts.labels === false) group.userData.noLabels = true;

  const lerp = (a, b, t) => a + (b - a) * t;
  const st = { lamp: 0, key: 0, jet: 0, vac: 0, laser: 0, cam: 0, ext: 0, setter: 0, probe: 0, touch: 0, pl: 0, led: 0 };
  const tmp = new THREE.Vector3(), tmp2 = new THREE.Vector3(), cTmp = new THREE.Color();
  let rippleT = 0;
  // labels that follow a moving part get their position written every frame; all others only bob
  const FOLLOW_TIP = { spindle: 1, air: 1, vacuum: 1, laser: 1, probeLaser: 1, probeTrigger: 1, door: 1 };
  const PAIR_BLINK = 5;                 // seconds: five slow green blinks after a successful pair
  let pairBlink = 0;

  // height of the top surface under a table-local point (x, zl): rack tools, tool setter, probe (in its seat or not),
  // tools or the plate
  function surfaceHeightAt(x, zl) {
    let h = -Infinity;
    const inside = (bb, pad = 0) => x >= bb[0] - pad && x <= bb[3] + pad && zl >= bb[2] - pad && zl <= bb[5] + pad;
    if (A.table && inside(A.table.bb)) h = Math.max(h, tableTop);
    for (const k of ['rack', 'toolsetter', 'probeslot']) { const a = A[k]; if (a && inside(a.bb)) h = Math.max(h, a.bb[4]); }
    if (A.slots) for (const s of A.slots) if (Math.abs(s[0] - x) < 3.5 && Math.abs(s[2] - zl) < 3.5) h = Math.max(h, slotTipY(s) + TOOL_TOTAL);
    if (A.probeslot && tools.probe.visible && Math.hypot(A.probeslot.c[0] - x, A.probeslot.c[2] - zl) < PROBE.bodyR + 2) h = Math.max(h, PROBE.dockTipY + PROBE.len);
    return h === -Infinity ? tableTop : h;
  }

  function onShell(mode) {
    for (const k in labels) labels[k].userData.shellHidden = false;
  }

  function update(dt, state, cur, time, ctx) {
    const e = (rate) => 1 - Math.exp(-dt / rate);
    const on = (v) => (typeof v === 'number' ? v > 0 : !!v);
    // lamps
    st.lamp = lerp(st.lamp, on(state.light) ? 1 : 0, e(0.12));
    mat.lamp.emissiveIntensity = st.lamp * LOOK.lamp;
    for (const h of lampHalos) { h.material.opacity = st.lamp * 0.38; h.material.color.setHex(LOOK.lampColor); }
    for (const pl of lampLights) { pl.intensity = st.lamp * 2.6e4; pl.color.setHex(LOOK.lampColor); }
    // spindle LED strip
    const rpm = Math.abs(state.rpm || 0);
    const ledOn = on(state.spindleOn) || rpm > 0;
    const breathe = 0.55 + 0.45 * Math.sin(time * 3.2);
    mat.led.emissiveIntensity = ledOn ? LOOK.led + Math.min(rpm / 12000, 0.6) : LOOK.led * (0.3 + 0.2 * breathe);
    ledHalo.material.opacity = (ledOn ? 0.34 : 0.12 + 0.1 * breathe);
    ledHalo.position.set(ledSp.x + groups.x.position.x, ledSp.y + groups.z.position.y, ledSp.z + 3);
    // status key by machine state
    const stateCol = { idle: acc, run: 0x3dff9a, hold: 0xffb020, alarm: 0xff3030, jog: 0x4f8cff, home: 0x4f8cff }[state.stateName] ?? acc;
    mat.statuskey.emissive.lerp(new THREE.Color(stateCol), e(0.1));
    const pulse = state.stateName === 'alarm' ? (Math.sin(time * 14) > 0 ? 1 : 0.15) : state.stateName === 'run' ? 0.7 + 0.5 * Math.sin(time * 6) : state.stateName === 'idle' ? 0.55 + 0.45 * breathe : 1.1;
    mat.statuskey.emissiveIntensity = pulse * 1.4;
    keyLight.color.copy(mat.statuskey.emissive);
    keyLight.intensity = pulse * 9000;
    keyHalo.material.color.copy(mat.statuskey.emissive);
    keyHalo.material.opacity = pulse * 0.6;

    // air jet
    st.jet = lerp(st.jet, on(state.air) ? 1 : 0, e(0.08));
    jet.visible = st.jet > 0.01;
    if (jet.visible) {
      const tipP = ctx.tip;
      const from = nozzle.clone().add(new THREE.Vector3(groups.x.position.x, groups.z.position.y, 0));
      const to = new THREE.Vector3(tipP.x, tipP.y + 6, tipP.z);
      const mid = from.clone().lerp(to, 0.5);
      jet.position.copy(mid);
      jet.scale.set(1, from.distanceTo(to), 1 + 0.25 * Math.sin(time * 40));
      jet.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), from.clone().sub(to).normalize());
      jet.material.opacity = st.jet * (0.13 + 0.05 * Math.sin(time * 31));
    }
    // solenoid valve glow when air is on
    extBeacon.material.emissiveIntensity = on(state.air) ? 0.8 + 0.3 * Math.sin(time * 20) : st.ext * 2.2;
    extBeacon.material.emissive.set(on(state.air) ? 0x9fe8ff : acc);
    st.ext = lerp(st.ext, on(state.extOut) ? 1 : 0, e(0.1));
    if (!on(state.air)) extBeacon.material.emissiveIntensity = st.ext * 2.2;

    // vacuum: ring on the dust shoe + chips streaming up
    st.vac = lerp(st.vac, on(state.vacuum) ? 1 : 0, e(0.15));
    if (vacRing) vacRing.material.emissiveIntensity = st.vac * (1.6 + 0.4 * Math.sin(time * 9));
    particles.material.opacity = st.vac * 0.95;
    particles.visible = st.vac > 0.02;
    if (particles.visible) {
      const shoe = A.dustshoe ? P(A.dustshoe) : [ctx.tip.x, ctx.tip.y + 20, ctx.tip.z];
      const sx = groups.x.position.x, dy = groups.z.position.y, ty = groups.y.position.z;
      for (let i = 0; i < PN; i++) {
        const s = pSeed[i];
        const ph = (s[2] + time * 1.6) % 1;
        const ang = s[0] * Math.PI * 2 + time * 2.5;
        const r0 = 26 * (1 - ph) + 4;
        const yTop = shoe[1] + 26 + dy;
        pPos[i * 3] = ctx.tip.x + Math.cos(ang) * r0;
        pPos[i * 3 + 1] = lerp(ctx.tip.y - 1, yTop, ph);
        pPos[i * 3 + 2] = ctx.tip.z + Math.sin(ang) * r0;
      }
      pGeo.attributes.position.needsUpdate = true;
    }

    // tool-length calibration touch on the setter
    st.setter = lerp(st.setter, on(state.toolSensorPower) ? 1 : 0, e(0.12));
    st.touch = lerp(st.touch, on(state.toolTouch) ? 1 : 0, e(0.05));
    if (setterRing) setterRing.material.emissiveIntensity = Math.max(st.setter * 2.2, st.touch * (3.2 + 1.6 * Math.sin(time * 30)));
    if (setterHalo) setterHalo.material.opacity = Math.max(st.setter * 0.7, st.touch * 0.95);

    // ---- wireless probe: status LED (the body in the seat and the one in the spindle show the same state) ----
    // official behaviour: yellow while charging in its seat, green while triggered, fast green blink while pairing
    // and five slow green blinks after a successful pair
    st.probe = lerp(st.probe, on(state.probeCharge) ? 1 : 0, e(0.12));
    const pairing = on(state.probePairing);
    const pairPulse = 0.5 + 0.5 * Math.sin(time * 26);
    if (pairBlink > 0) pairBlink = Math.max(0, pairBlink - dt);
    const triggered = on(state.probeTriggered);
    const inSeat = ctx.tool !== -3;
    let ledHex = LED_YELLOW, ledK = 0;
    if (pairing) { ledHex = LED_GREEN; ledK = pairPulse > 0.5 ? 1 : 0.1; }
    else if (pairBlink > 0) { ledHex = LED_GREEN; ledK = Math.floor((PAIR_BLINK - pairBlink) / 0.5) % 2 === 0 ? 1 : 0.06; }
    else if (triggered) { ledHex = LED_GREEN; ledK = 1; }
    else if (st.probe > 0.01 && inSeat) ledK = st.probe;                  // it only charges in its seat
    mat.probeLed.emissive.setHex(ledHex);
    mat.probeLed.emissiveIntensity = ledK * 3.4;
    st.led = lerp(st.led, ledK, e(0.03));
    cTmp.setHex(ledHex);
    if (probeLedHaloSeat) { probeLedHaloSeat.material.color.copy(cTmp); probeLedHaloSeat.material.opacity = inSeat ? st.led * 0.6 : 0; }
    probeLedLightSeat.color.copy(cTmp); probeLedLightSeat.intensity = inSeat ? st.led * 2600 : 0;
    probeLedHaloHeld.material.color.copy(cTmp); probeLedHaloHeld.material.opacity = inSeat ? 0 : st.led * 0.6;
    probeLedLightHeld.color.copy(cTmp); probeLedLightHeld.intensity = inSeat ? 0 : st.led * 2600;
    const seatGreen = pairing || pairBlink > 0 || triggered;
    if (probeRing) {
      probeRing.material.emissive.setHex(seatGreen ? LED_GREEN : LED_YELLOW);
      probeRing.material.emissiveIntensity = pairing ? 1.2 + 2.4 * pairPulse : st.probe * (1.8 + 0.6 * Math.sin(time * 5));
    }
    if (probeHalo) {
      probeHalo.material.color.setHex(seatGreen ? LED_GREEN : LED_YELLOW);
      probeHalo.material.opacity = pairing ? 0.3 + 0.7 * pairPulse : st.probe * (0.5 + 0.2 * Math.sin(time * 5));
    }
    // alignment laser while the probe is held: thin red beam from the tip down to the surface, cross-hair where it lands
    st.pl = lerp(st.pl, ctx.tool === -3 && on(state.probeLaser) ? 1 : 0, e(0.08));
    probeBeam.visible = cross.visible = st.pl > 0.01;
    probeSpot.visible = false;
    if (probeBeam.visible) {
      const px = A.spindle[0] + groups.x.position.x, pz = A.spindle[2];
      const topY = A.spindle[3] - ctx.heldLen + groups.z.position.y + 0.5;
      const hitY = Math.min(topY - 0.5, surfaceHeightAt(px, pz - groups.y.position.z));
      const len = Math.max(0.5, topY - hitY);
      probeBeam.position.set(px, topY - len / 2, pz);
      probeBeam.scale.set(1, len, 1);
      probeBeam.material.opacity = st.pl * 0.85;
      cross.position.set(px, hitY + 0.4, pz);
      crossMat.opacity = st.pl * 0.8;
    }
    st.cam = lerp(st.cam, on(state.timelapse) ? 1 : 0, e(0.12));
    camLed.material.emissiveIntensity = st.cam * (Math.sin(time * 4) > 0 ? 2.5 : 0.4);

    // beep ripples
    const beepOn = on(state.beep);
    rippleT += dt;
    if (!beepOn) rippleT = 0;
    ripples.forEach((r, i) => {
      r.visible = beepOn;
      if (!beepOn) return;
      const ph = (rippleT * 1.2 + i / 3) % 1;
      r.scale.setScalar(0.4 + ph * 1.5);
      r.material.opacity = (1 - ph) * 0.55;
    });

    // laser: the beam ends on the highest surface under it (rack / tool setter / probe seat / table plate)
    st.laser = lerp(st.laser, ctx.laserMode && on(state.laserOn) ? 1 : 0, e(0.08));
    beam.visible = spot.visible = st.laser > 0.01;
    if (!beam.visible) laserHalo.visible = false;
    if (beam.visible) {
      const top = new THREE.Vector3(A.spindle[0], A.spindle[3] - 54 + groups.z.position.y, A.spindle[2]);
      const hitY = surfaceHeightAt(top.x, top.z - groups.y.position.z);
      const bottomY = Math.min(top.y - 1, hitY);
      const len = Math.max(1, top.y - bottomY);
      beam.position.set(top.x, top.y - len / 2, top.z);
      beam.scale.set(1, len, 1);
      const low = on(state.laserTest) ? 0.35 : 1;
      beam.material.opacity = st.laser * low * (0.75 + 0.15 * Math.sin(time * 50));
      spot.position.set(top.x, bottomY + 0.3, top.z);
      spot.material.opacity = st.laser * low * 0.9;
      laserHalo.visible = true;
      laserHalo.position.set(top.x, bottomY + 0.5, top.z);
      laserHalo.material.opacity = st.laser * low * 0.9;
      laserGlow.position.set(top.x, bottomY + 6, top.z);
      laserGlow.intensity = st.laser * low * 6e4;
    }

    // labels
    const labelState = {
      spindle: ledOn, light: on(state.light), air: on(state.air), vacuum: on(state.vacuum), ext: on(state.extOut), beep: beepOn,
      timelapse: on(state.timelapse), fanSpindle: on(state.fanSpindle), fanMachine: on(state.fanMachine),
      toolSensor: on(state.toolSensorPower), setterTouch: on(state.toolTouch), probeCharge: on(state.probeCharge) && ctx.tool !== -3, probePair: pairing,
      probeTrigger: triggered, probeLaser: ctx.tool === -3 && probeBeam.visible, laser: ctx.laserMode, door: cur.door > 0.05,
    };
    if (group.userData.noLabels) return;
    for (const k in L) {
      const s = L[k];
      if (!s) continue;
      const target = labelState[k] ? 1 : 0;
      s.userData.a = lerp(s.userData.a ?? 0, target, e(0.15));
      s.material.opacity = s.userData.a * 0.95;
      s.visible = s.userData.a > 0.02;
      if (!FOLLOW_TIP[k]) s.position.y = s.userData.y0 + Math.sin(time * 2 + k.length) * 1.4;     // fixed labels bob around their anchor
    }
    if (L.spindle) L.spindle.position.set(A.spindle[0] - 70 + groups.x.position.x, A.spindle[3] + 30 + groups.z.position.y, A.spindle[2] + 50);
    if (L.air) L.air.position.set(nozzle.x + groups.x.position.x, nozzle.y + groups.z.position.y + 46, nozzle.z);
    if (L.vacuum) L.vacuum.position.set(ctx.tip.x, ctx.tip.y + MC.toolLen + 70, ctx.tip.z);
    if (L.laser) L.laser.position.set(A.spindle[0], A.spindle[3] + 20 + groups.z.position.y, A.spindle[2] + 60);
    if (L.probeLaser) L.probeLaser.position.set(ctx.tip.x + 78, ctx.tip.y + 26, ctx.tip.z);
    if (L.probeTrigger) L.probeTrigger.position.set(ctx.tip.x + 60, ctx.tip.y - 34, ctx.tip.z + 40);
    if (L.door) L.door.position.y = A.hinge[0][1] + 20;
  }
  function setLabels(on) { group.userData.noLabels = !on; if (!on) for (const k in L) if (L[k]) { L[k].visible = false; L[k].userData.a = 0; } }
  function setAccent(hex) { for (const k in L) if (L[k]) L[k].userData.repaint(hex); keyLight.color.set(hex); ledHalo.material.color.set(hex); }
  // a successful pair ends with five slow green blinks on the probe in its seat
  function probePaired() { pairBlink = PAIR_BLINK; }
  return { group, update, onShell, labels: L, setLabels, setAccent, surfaceHeightAt, probePaired };
}
// ---------------------------------------------------------------------------------------------
// Demo showcase ("▶ 演示刀路"): one scripted run that drives every linkage of the model and sends nothing to a
// device — the table comes out so the TOOLLOCKER lid opens, a rack tool is picked (ATC cycle + tool setter), the
// table goes in (lid closes) and the sample part is cut with the tool path drawn on the table, the table comes out
// again (lid opens) to put the tool back, the wireless probe (T9999) is taken out and touches the table (triggered
// LED), then goes back; the run ends with the table out and the lid open. Every seat change moves the table (the
// rack rides on it), so the lid opens whenever a seat slides under the spindle and closes when the table parks or
// goes to the work area. Shared by the landed component and the prototype page.
function makeDemo(machine, state, opts = {}) {
  const speed = opts.speed || 1.25;
  const demo = { speed };
  const cx = opts.cx ?? -150, cy = opts.cy ?? -122;   // part sits well inside the lid-closed zone (Y <= -70)
  const MC = machine.MC, A = machine.A;
  // machine Z=0 is the homed (tool-change) height; the table surface sits ~106 mm lower
  const touch = A.spindle[3] - MC.toolLen - MC.tableTopY;
  const SAFE = -touch + 6, DEPTH = -touch - 3;
  // Z at which the wireless probe's stylus just rests on the table (the probe hangs PROBE.len below the nose)
  const PROBE_TOUCH = MC.tableTopY + 0.16 - (A.spindle[3] - PROBE.len);
  const DEMO_TOOL = 5;
  // sample part: rounded frame + circle pocket + triangle + zigzag + diagonals (machine coordinates of the tip)
  const segs = [];
  let cur = [cx - 70, cy - 45, SAFE];
  const rapid = (x, y, z = SAFE) => { segs.push({ a: cur, b: [x, y, z], cut: false }); cur = [x, y, z]; };
  const cutTo = (x, y, z = DEPTH) => { segs.push({ a: cur, b: [x, y, z], cut: true }); cur = [x, y, z]; };
  const polyline = (pts, close = true) => { rapid(pts[0][0], pts[0][1]); cutTo(pts[0][0], pts[0][1]); for (let i = 1; i < pts.length; i++) cutTo(pts[i][0], pts[i][1]); if (close) cutTo(pts[0][0], pts[0][1]); rapid(cur[0], cur[1]); };
  const arc = (x0, y0, r, n = 40, a0 = 0, a1 = Math.PI * 2) => { const p = []; for (let i = 0; i <= n; i++) { const a = a0 + (a1 - a0) * i / n; p.push([x0 + Math.cos(a) * r, y0 + Math.sin(a) * r]); } return p; };
  // 1) rounded rectangle frame
  const rr = [];
  for (let i = 0; i <= 24; i++) { const a = -Math.PI / 2 + Math.PI / 2 * i / 24; rr.push([cx + 55 + Math.cos(a) * 12, cy - 33 + Math.sin(a) * 12]); }
  for (let i = 0; i <= 24; i++) { const a = Math.PI / 2 * i / 24; rr.push([cx + 55 + Math.cos(a) * 12, cy + 33 + Math.sin(a) * 12]); }
  polyline(rr);
  // 2) circle + triangle (spiral-ish pocket)
  polyline(arc(cx - 32, cy, 20));
  polyline(arc(cx - 32, cy, 12));
  polyline([[cx + 10, cy + 22], [cx + 40, cy + 22], [cx + 25, cy - 4]]);
  // 3) zigzag
  const zz = [];
  for (let i = 0; i <= 10; i++) zz.push([cx - 55 + i * 11, cy + (i % 2 ? 24 : 10)]);
  polyline(zz, false);
  // 4) diagonal engraves
  polyline([[cx - 50, cy - 40], [cx - 10, cy - 22]], false);
  polyline([[cx - 10, cy - 40], [cx - 50, cy - 22]], false);
  segs.push({ a: cur, b: [cur[0], cur[1], SAFE], cut: false }); cur = [cur[0], cur[1], SAFE];

  // the demo owns an ATC driver for its scripted tool / probe changes (the page's own ATC stays idle meanwhile)
  const tc = makeToolChange(machine, state);
  function buildPhases() {
    const list = [];
    const move = (to, v = 190) => list.push({ kind: 'move', to, v });
    const dwell = (t) => list.push({ kind: 'dwell', t });
    const atc = (target) => list.push({ kind: 'atc', target });
    move({ z: 0 });                          // lift to the tool-change height
    move({ y: 0 });                          // table out: the TOOLLOCKER lid opens (tools + probe come into view)
    dwell(1.0);
    atc(DEMO_TOOL);                          // pick T5: ATC cycle to the slot (table slides out -> lid open), setter touch, park
    list.push({ kind: 'path', segs });       // table in (lid closes), cut the sample part, tool path trails on the table
    move({ z: 0 });
    move({ y: 0 });                          // table out: lid opens
    dwell(0.6);
    atc(0);                                  // put T5 back (table slides to its slot -> lid open), park
    atc(9999);                               // take the wireless probe out of its seat
    move({ x: cx, y: cy, z: 0 });            // over the table, lid closes with the table in
    move({ z: PROBE_TOUCH }, 40);            // probe stylus touches the table (triggered, green LED)
    dwell(0.8);
    move({ z: 0 });
    move({ y: 0 });                          // table out: lid opens
    dwell(0.4);
    atc(0);                                  // return the probe to its seat, park
    move({ y: 0 });                          // end with the table out: lid open, tools and probe in view
    return list;
  }
  let phases = [], pi = 0, active = false, pathI = 0, pathU = 0;
  function start() {
    phases = buildPhases();
    pi = 0; pathI = 0; pathU = 0; active = true;
    machine.clearTrail();
    Object.assign(state, { stateName: 'run', cutting: false, trail: false, rpm: 0, spindleOn: false, air: false, vacuum: false, fanSpindle: false, fanMachine: false, light: true });
  }
  function stop() {
    active = false;
    if (tc.active) tc.stop();
    Object.assign(state, { trail: false, stateName: 'idle', rpm: 0, spindleOn: false, vacuum: false, air: false, fanSpindle: false, fanMachine: false, cutting: false });
  }
  function step(dt) {
    if (!active) return;
    let budget = dt * demo.speed;
    let guard = 0;
    while (budget > 1e-9 && active && guard++ < 8) {
      const ph = phases[pi];
      if (!ph) { stop(); return; }
      if (ph.kind === 'dwell') {
        const d = Math.min(budget, ph.t); ph.t -= d; budget -= d;
        if (ph.t <= 1e-9) pi++;
        continue;
      }
      if (ph.kind === 'atc') {
        if (!ph.started) { ph.started = true; tc.start(ph.target); }
        if (tc.active) { tc.step(budget); budget = 0; break; }
        pi++;
        continue;
      }
      if (ph.kind === 'move') {
        if (!ph.from) ph.from = [state.x, state.y, state.z];
        const to = [ph.to.x ?? ph.from[0], ph.to.y ?? ph.from[1], ph.to.z ?? ph.from[2]];
        const d = Math.hypot(to[0] - ph.from[0], to[1] - ph.from[1], to[2] - ph.from[2]);
        if (d < 1e-6) { pi++; continue; }
        if (ph.u === undefined) ph.u = 0;
        const adv = Math.min(1 - ph.u, budget * ph.v / d);
        ph.u += adv; budget -= adv * d / ph.v;
        state.x = ph.from[0] + (to[0] - ph.from[0]) * ph.u;
        state.y = ph.from[1] + (to[1] - ph.from[1]) * ph.u;
        state.z = ph.from[2] + (to[2] - ph.from[2]) * ph.u;
        state.cutting = false;
        if (ph.u >= 1 - 1e-9) pi++;
        continue;
      }
      if (ph.kind === 'path') {
        if (!ph.started) {
          ph.started = true;
          // lead-in rapid from wherever the machine is now, so the trail never shows a teleport
          ph.path = [{ a: [state.x, state.y, state.z], b: ph.segs[0].a, cut: false }, ...ph.segs];
          pathI = 0; pathU = 0;
          Object.assign(state, { rpmSet: 12000, rpm: 12000, spindleOn: true, fanSpindle: true, fanMachine: true, vacuum: true, air: true, light: true, stateName: 'run' });
        }
        while (budget > 1e-9 && pathI < ph.path.length) {
          const s = ph.path[pathI];
          const d = Math.hypot(s.b[0] - s.a[0], s.b[1] - s.a[1], s.b[2] - s.a[2]) || 1e-6;
          const v = s.cut ? 55 : 170;                     // mm/s
          const adv = Math.min((1 - pathU) * d, budget * v);
          pathU += adv / d; budget -= adv / v;
          state.x = s.a[0] + (s.b[0] - s.a[0]) * pathU;
          state.y = s.a[1] + (s.b[1] - s.a[1]) * pathU;
          state.z = s.a[2] + (s.b[2] - s.a[2]) * pathU;
          state.cutting = s.cut;
          if (pathU >= 1 - 1e-9) { pathI++; pathU = 0; }
        }
        if (pathI >= ph.path.length) {
          pi++;
          Object.assign(state, { rpm: 0, spindleOn: false, vacuum: false, air: false, cutting: false });
        }
        continue;
      }
      pi++;
    }
  }
  return { ...demo, start, stop, step, get active() { return active; }, get progress() { return phases.length ? Math.min(1, pi / phases.length) : 0; }, segs };
}

// ---------------------------------------------------------------------------------------------
// Tool change (M6 Tn): Z to the change height -> over the seat of the held tool -> release -> over the target
// seat -> clamp -> length calibration on the tool setter (rack tools only) -> park. Seats: rack slots 1..12 and
// the wireless-probe seat (T9999); T8888 only swaps the spindle nose for the laser module. Moves run at a fixed
// rapid rate per axis so the model never teleports.
function makeToolChange(machine, state) {
  const MC = machine.MC, A = machine.A;
  // the firmware numbers the rack from the right: T1 is the rightmost slot (X -54.11), 22 mm apart
  const slotOf = (n) => (A.slots || [])[A.slots.length - n];
  // machine Y that puts the spindle over a seat at table-space z (the table carries the rack along Y)
  const overZ = (z) => MC.yPose + (A.spindle[2] - z);
  // seat of a rack tool / of the probe in machine coordinates (x, y), and the spindle Z at which the collet closes
  // on the item standing there: the held tip then rests exactly at the docked tip (shank top / probe shaft in the collet)
  const seat = (n) => {
    if (n === -3 && A.probeslot) return [A.probeslot.c[0] + MC.xOff, overZ(A.probeslot.c[2])];
    const s = slotOf(n);
    return n >= 1 && n <= 12 && s ? [s[0] + MC.xOff, overZ(s[2])] : null;
  };
  const pickZ = (n) => (n === -3 ? PROBE.dockTipY + PROBE.len : slotTipY(slotOf(n) || A.slots[0]) + MC.toolLen) - A.spindle[3];
  const steps = [];
  let i = 0, active = false;
  const move = (x, y, z, tag) => steps.push({ k: 'move', x, y, z, tag });
  const dwell = (t, flag) => steps.push({ k: 'dwell', t, flag });
  const call = (f) => steps.push({ k: 'call', f });
  function start(target) {
    target = target === 9999 ? -3 : target === 8888 ? -2 : target;      // firmware tool numbers
    steps.length = 0;
    const cur = machine.tool;
    move(state.x, state.y, 0, 'lift');
    if (cur === -2) call(() => machine.setLaserMode(false));
    else if (cur !== 0 && seat(cur)) {
      const from = seat(cur);
      move(from[0], from[1], 0, 'seat');
      move(from[0], from[1], pickZ(cur), 'release');
      dwell(0.35, 'release');
      call(() => machine.setTool(0));
      dwell(0.45, 'release');
      move(from[0], from[1], 0, 'seat');
    }
    if (target === -2) call(() => machine.setLaserMode(true));
    else if (target !== 0 && seat(target)) {
      const to = seat(target);
      move(to[0], to[1], 0, 'seat');
      move(to[0], to[1], pickZ(target), 'clamp');
      dwell(0.35, 'clamp');
      call(() => machine.setTool(target));
      dwell(0.45, 'clamp');
      move(to[0], to[1], 0, 'seat');
      if (target >= 1 && A.toolsetter) {
        const sx = A.toolsetter.c[0] + MC.xOff, sy = overZ(A.toolsetter.c[2]);
        const zTouch = A.toolsetter.bb[4] - (A.spindle[3] - MC.toolLen);
        move(sx, sy, 0, 'setter');
        move(sx, sy, zTouch, 'touch');
        dwell(0.5, 'touch');
        move(sx, sy, 0, 'setter');
      }
    }
    move(-150, -80, 0, 'park');
    i = 0; active = true;
  }
  function stop() { active = false; state.toolTouch = false; }
  // calibrate_tool: with a tool in the spindle, touch it on the tool setter (sensor powered while touching), then park
  function calibrate() {
    if (!A.toolsetter) return;
    steps.length = 0;
    const sx = A.toolsetter.c[0] + MC.xOff, sy = overZ(A.toolsetter.c[2]);
    const zTouch = A.toolsetter.bb[4] - (A.spindle[3] - machine.heldLen);
    move(state.x, state.y, 0, 'lift');
    call(() => { state.toolSensorPower = true; });
    move(sx, sy, 0, 'setter');
    move(sx, sy, zTouch, 'touch');
    dwell(0.6, 'touch');
    move(sx, sy, 0, 'setter');
    move(-150, -80, 0, 'park');
    call(() => { state.toolSensorPower = false; });
    i = 0; active = true;
  }
  function step(dt) {
    if (!active) return;
    const v = 190 * dt;                      // rapid rate per axis, mm/s
    let guard = 0;
    while (i < steps.length && guard++ < 16) {
      const s = steps[i];
      if (s.k === 'move') {
        let done = true;
        for (const ax of ['x', 'y', 'z']) {
          const d = s[ax] - state[ax];
          if (Math.abs(d) > 0.03) { state[ax] += (d < 0 ? -1 : 1) * Math.min(Math.abs(d), v); done = false; }
          else state[ax] = s[ax];
        }
        state.cutting = false;
        if (!done) return;
      } else if (s.k === 'dwell') {
        if (s.flag === 'touch') state.toolTouch = true;
        s.t -= dt;
        if (s.t > 0) return;
        if (s.flag === 'touch') state.toolTouch = false;
      } else s.f();
      i++;
    }
    if (i >= steps.length) stop();
  }
  return { start, calibrate, stop, step, get active() { return active; }, get progress() { return i / Math.max(1, steps.length); }, get phase() { const s = active && steps[i]; return s ? (s.tag || s.flag || s.k) : ''; } };
}

// ---------------------------------------------------------------------------------------------
// Self-contained bloom + output (core three only, no addons): MSAA half-float scene target -> bright pass (half res)
// -> separable blur -> composite with ACES tone mapping and sRGB encode. The canvas stays transparent: tone mapping is
// applied to the un-premultiplied surface colour and the bloom keeps its own alpha, so it also glows over the page.
const POST_VS = 'varying vec2 vUv; void main() { vUv = uv; gl_Position = vec4(position.xy, 0.0, 1.0); }';
const POST_BRIGHT = `
uniform sampler2D tSrc; uniform vec2 uTexel; uniform float uThreshold; uniform float uKnee;
varying vec2 vUv;
void main() {
  vec3 c = texture2D(tSrc, vUv + uTexel * vec2(-1.0, -1.0)).rgb + texture2D(tSrc, vUv + uTexel * vec2(1.0, -1.0)).rgb
         + texture2D(tSrc, vUv + uTexel * vec2(-1.0, 1.0)).rgb + texture2D(tSrc, vUv + uTexel * vec2(1.0, 1.0)).rgb;
  c *= 0.25;
  float l = max(c.r, max(c.g, c.b));
  float soft = clamp(l - uThreshold + uKnee, 0.0, 2.0 * uKnee);
  soft = soft * soft / (4.0 * uKnee + 1e-5);
  float wgt = max(soft, l - uThreshold) / max(l, 1e-5);
  gl_FragColor = vec4(c * wgt, 1.0);
}`;
const POST_BLUR = `
uniform sampler2D tSrc; uniform vec2 uDir;
varying vec2 vUv;
void main() {
  vec3 c = texture2D(tSrc, vUv).rgb * 0.227027;
  c += (texture2D(tSrc, vUv + uDir * 1.3846).rgb + texture2D(tSrc, vUv - uDir * 1.3846).rgb) * 0.316216;
  c += (texture2D(tSrc, vUv + uDir * 3.2308).rgb + texture2D(tSrc, vUv - uDir * 3.2308).rgb) * 0.070270;
  gl_FragColor = vec4(c, 1.0);
}`;
const POST_COMP = `
uniform sampler2D tScene; uniform sampler2D tBloom; uniform float uStrength; uniform float uExposure;
varying vec2 vUv;
vec3 RRTAndODTFit(vec3 v) { vec3 a = v * (v + 0.0245786) - 0.000090537; vec3 b = v * (0.983729 * v + 0.4329510) + 0.238081; return a / b; }
vec3 aces(vec3 color) {
  const mat3 ACESInputMat = mat3(vec3(0.59719, 0.07600, 0.02840), vec3(0.35458, 0.90834, 0.13383), vec3(0.04823, 0.01566, 0.83777));
  const mat3 ACESOutputMat = mat3(vec3(1.60475, -0.10208, -0.00327), vec3(-0.53108, 1.10813, -0.07276), vec3(-0.07367, -0.00605, 1.07602));
  color = ACESInputMat * color;
  color = RRTAndODTFit(color);
  color = ACESOutputMat * color;
  return clamp(color, 0.0, 1.0);
}
vec3 toSRGB(vec3 c) { return mix(pow(c, vec3(0.41666)) * 1.055 - vec3(0.055), c * 12.92, vec3(lessThanEqual(c, vec3(0.0031308)))); }
void main() {
  vec4 s = texture2D(tScene, vUv);
  vec3 b = texture2D(tBloom, vUv).rgb * uStrength;
  float a = clamp(s.a + min(1.0, (b.r + b.g + b.b) * 0.6), 0.0, 1.0);
  vec3 c = toSRGB(aces((s.rgb / max(s.a, 1e-4)) * uExposure)) * s.a + toSRGB(aces(b * uExposure));
  gl_FragColor = vec4(c, a);
}`;
function makePost(renderer) {
  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.BufferAttribute(new Float32Array([-1, -1, 0, 3, -1, 0, -1, 3, 0]), 3));
  geo.setAttribute('uv', new THREE.BufferAttribute(new Float32Array([0, 0, 2, 0, 0, 2]), 2));
  const cam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
  const pass = (frag, uniforms) => {
    const mat = new THREE.ShaderMaterial({ uniforms, vertexShader: POST_VS, fragmentShader: frag, depthTest: false, depthWrite: false, toneMapped: false });
    const scene = new THREE.Scene();
    const q = new THREE.Mesh(geo, mat); q.frustumCulled = false; scene.add(q);
    return { scene, mat };
  };
  const mk = (o) => {
    const rt = new THREE.WebGLRenderTarget(4, 4, o);
    rt.texture.minFilter = THREE.LinearFilter; rt.texture.magFilter = THREE.LinearFilter; rt.texture.generateMipmaps = false;
    return rt;
  };
  const sceneRT = mk({ type: THREE.HalfFloatType, samples: 4 });
  const a = mk({ type: THREE.HalfFloatType, depthBuffer: false }), b = mk({ type: THREE.HalfFloatType, depthBuffer: false });
  const bright = pass(POST_BRIGHT, { tSrc: { value: sceneRT.texture }, uTexel: { value: new THREE.Vector2(0.5, 0.5) }, uThreshold: { value: 1.05 }, uKnee: { value: 0.4 } });
  const blur = pass(POST_BLUR, { tSrc: { value: a.texture }, uDir: { value: new THREE.Vector2() } });
  const comp = pass(POST_COMP, { tScene: { value: sceneRT.texture }, tBloom: { value: a.texture }, uStrength: { value: 0.6 }, uExposure: { value: 1.08 } });
  const P = { threshold: 1.05, strength: 0.6, knee: 0.4, exposure: 1.08, enabled: true };
  let w = 4, h = 4;
  function setSize(W, H) {
    w = Math.max(4, W | 0); h = Math.max(4, H | 0);
    sceneRT.setSize(w, h); a.setSize(w >> 1, h >> 1); b.setSize(w >> 1, h >> 1);
    // the bright pass downsamples 2x2: its taps sit half an output texel apart (a stale 0.5 here mirrored bright
    // spots to the other side of the picture as ghost blobs)
    bright.mat.uniforms.uTexel.value.set(0.5 / a.width, 0.5 / a.height);
  }
  function render(scene, camera) {
    const on = P.enabled && P.strength > 0.001;
    bright.mat.uniforms.uThreshold.value = P.threshold; bright.mat.uniforms.uKnee.value = P.knee;
    comp.mat.uniforms.uStrength.value = on ? P.strength : 0; comp.mat.uniforms.uExposure.value = P.exposure;
    renderer.setRenderTarget(sceneRT);
    renderer.render(scene, camera);
    if (on) {
      renderer.setRenderTarget(a); renderer.render(bright.scene, cam);
      for (const r of [1, 2, 4]) {
        blur.mat.uniforms.tSrc.value = a.texture; blur.mat.uniforms.uDir.value.set(r / a.width, 0); renderer.setRenderTarget(b); renderer.render(blur.scene, cam);
        blur.mat.uniforms.tSrc.value = b.texture; blur.mat.uniforms.uDir.value.set(0, r / a.height); renderer.setRenderTarget(a); renderer.render(blur.scene, cam);
      }
    }
    renderer.setRenderTarget(null);
    renderer.render(comp.scene, cam);
  }
  function dispose() { sceneRT.dispose(); a.dispose(); b.dispose(); for (const p of [bright, blur, comp]) p.mat.dispose(); geo.dispose(); }
  return { render, setSize, dispose, params: P };
}

// Procedural studio environment for PBR reflections (no HDR file needed): dark room, big soft boxes, long narrow strip
// lights (the highlights that make glossy bodies read) and two accent-tinted side panels.
function studioEnvironment(renderer, tint = 0x0a0d14, accent = 0x35d6ff) {
  const pm = new THREE.PMREMGenerator(renderer);
  const env = new THREE.Scene();
  const room = new THREE.Mesh(new THREE.BoxGeometry(4000, 2200, 4000), new THREE.MeshBasicMaterial({ color: tint, side: THREE.BackSide }));
  room.position.y = 500;
  env.add(room);
  const panel = (w, h, x, y, z, k, col = 0xffffff) => {
    const p = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({ color: new THREE.Color(col).multiplyScalar(k) }));
    p.position.set(x, y, z);
    p.lookAt(0, 250, 0);
    env.add(p);
  };
  panel(1700, 800, -600, 1300, 600, 6);
  panel(2200, 460, 100, 1450, -500, 4.5);
  panel(2600, 70, 0, 1560, 120, 16);           // long top strip light
  panel(90, 1700, -1250, 500, 900, 12);        // left strip light
  panel(90, 1700, 1250, 500, 900, 10);         // right strip light
  panel(1100, 600, -1250, 260, -600, 1.3, accent);
  panel(1100, 600, 1250, 260, -600, 1.1, accent);
  panel(1700, 700, 0, 420, 1550, 1.8, 0xcfe6ff);
  panel(2600, 1400, 0, -300, 0, 1.0, 0x8aa0b8); // soft floor bounce
  const tex = pm.fromScene(env, 0.03).texture;
  pm.dispose();
  return tex;
}

return { DEFAULT_THEME, THEMES, RIM_WEIGHT, OPAQUE, PROBE, makeMaterials, brushedTexture, parseScene, decodeScene, buildMachine, makeDemo, makeToolChange, studioEnvironment, makePost };
}
