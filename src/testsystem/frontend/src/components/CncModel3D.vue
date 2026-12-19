<script setup lang="ts">
/** 参照 Makera A1S 实机照片的 WebGL 3D 模型：八角切角封闭罩（蓝色透明面板 + 白色底座/顶盖 + 深色框架），
 *  内部龙门横梁 / 主轴模块（MAKERA A1S 铭牌）/ 拖链 / 工作台。工作台移动机型语义与点动一致：
 *  X/Y 由工作台物理反向移动、Z 主轴升降、A 台面卡盘旋转；刀尖三色轴矢量恒为刀具系（ISO 841）。
 *  拖拽旋转、滚轮缩放；无 WebGL 时回退到等距 SVG 版（CncModel）。 */
import { onBeforeUnmount, onMounted, ref } from "vue";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";
import CncModel from "./CncModel.vue";

const props = defineProps<{ x: number; y: number; z: number; a: number; busy: string | null; frame: "table" | "tool" }>();

const host = ref<HTMLDivElement | null>(null);
const failed = ref(false);

/** 标称行程内的示意位移（mm），超限贴边；真实值见坐标卡 */
const TRAVEL = { x: 240, y: 180, z: 80 };
const SHIFT = { x: 60, y: 45, z: 55 };
const clampSym = (v: number) => Math.max(-1, Math.min(1, v));
const fmt = (v: number) => (Number.isFinite(v) ? v.toFixed(2) : "—");

function cssColor(name: string, fallback: string): THREE.Color {
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return new THREE.Color(raw || fallback);
}

/** 罩体平面八角形（切角 45），坐标 (x, z)，操作者在 +Z 前侧 */
const W = 170, D = 150, C = 45;
const PLAN: [number, number][] = [
  [W, D - C], [W - C, D], [-(W - C), D], [-W, D - C],
  [-W, -(D - C)], [-(W - C), -D], [W - C, -D], [W, -(D - C)],
];
function planShape(scale = 1): THREE.Shape {
  const s = new THREE.Shape();
  PLAN.forEach(([x, z], i) => (i ? s.lineTo(x * scale, z * scale) : s.moveTo(x * scale, z * scale)));
  s.closePath();
  return s;
}
/** 水平板：shape 的 y 即世界 z，沿 -Y 挤出 depth，顶面位于 topY */
function slab(shape: THREE.Shape, depth: number, topY: number, mat: THREE.Material): THREE.Mesh {
  const mesh = new THREE.Mesh(new THREE.ExtrudeGeometry(shape, { depth, bevelEnabled: false }), mat);
  mesh.rotation.x = Math.PI / 2;
  mesh.position.y = topY;
  return mesh;
}
function ringShape(): THREE.Shape {
  const s = planShape();
  const hole = new THREE.Path();
  PLAN.forEach(([x, z], i) => (i ? hole.lineTo(x * 0.965, z * 0.965) : hole.moveTo(x * 0.965, z * 0.965)));
  hole.closePath();
  s.holes.push(hole);
  return s;
}
function box(w: number, h: number, d: number, mat: THREE.Material, x = 0, y = 0, z = 0): THREE.Mesh {
  const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
  m.position.set(x, y, z);
  return m;
}
function cyl(r: number, h: number, mat: THREE.Material, x = 0, y = 0, z = 0): THREE.Mesh {
  const m = new THREE.Mesh(new THREE.CylinderGeometry(r, r, h, 28), mat);
  m.position.set(x, y, z);
  return m;
}
function textTexture(draw: (ctx: CanvasRenderingContext2D, w: number, h: number) => void, w: number, h: number): THREE.CanvasTexture {
  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d")!;
  draw(ctx, w, h);
  const tex = new THREE.CanvasTexture(canvas);
  tex.anisotropy = 4;
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}
/** 轴矢量箭头：圆柱杆 + 圆锥头（与场景其它实体同渲染路径），默认沿 +Y，再旋转到目标方向 */
function axisArrow(dir: THREE.Vector3, color: THREE.Color): THREE.Group {
  const g = new THREE.Group();
  const mat = new THREE.MeshBasicMaterial({ color, toneMapped: false });
  const shaft = new THREE.Mesh(new THREE.CylinderGeometry(1.7, 1.7, 30, 10), mat);
  shaft.position.y = 15;
  const head = new THREE.Mesh(new THREE.ConeGeometry(4.6, 10, 12), mat);
  head.position.y = 35;
  g.add(shaft, head);
  g.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir);
  return g;
}
function labelSprite(text: string, color: string): THREE.Sprite {
  const tex = textTexture((ctx, w, h) => {
    ctx.font = "700 26px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = color;
    ctx.fillText(text, w / 2, h / 2);
  }, 96, 48);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false, toneMapped: false }));
  sp.scale.set(34, 17, 1);
  return sp;
}

let renderer: THREE.WebGLRenderer | null = null;
let scene: THREE.Scene | null = null;
let camera: THREE.PerspectiveCamera | null = null;
let controls: OrbitControls | null = null;
let ro: ResizeObserver | null = null;
let raf = 0;
let pmrem: THREE.PMREMGenerator | null = null;

const HOME_POS = new THREE.Vector3(430, 330, 520);
const HOME_TARGET = new THREE.Vector3(0, 155, 0);

function resetView() {
  if (!camera || !controls) return;
  camera.position.copy(HOME_POS);
  controls.target.copy(HOME_TARGET);
  controls.update();
}

onMounted(() => {
  const el = host.value;
  if (!el) return;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: true });
  } catch {
    failed.value = true;
    return;
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setClearColor(0x000000, 0);
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  el.appendChild(renderer.domElement);

  scene = new THREE.Scene();
  pmrem = new THREE.PMREMGenerator(renderer);
  scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;

  camera = new THREE.PerspectiveCamera(38, 1, 1, 5000);
  camera.position.copy(HOME_POS);
  controls = new OrbitControls(camera, renderer.domElement);
  controls.target.copy(HOME_TARGET);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.enablePan = false;
  controls.minDistance = 320;
  controls.maxDistance = 1400;
  controls.minPolarAngle = 0.3;
  controls.maxPolarAngle = 1.45;
  controls.update();

  const colFail = cssColor("--fail", "#e5484d");
  const colPass = cssColor("--pass", "#46a758");
  const colRun = cssColor("--running", "#3b9eff");
  const colAccent = cssColor("--accent", "#a06ae0");
  const colPrimary = cssColor("--primary", "#f0a93c");
  const colText4 = cssColor("--text-4", "#8b949e");

  const white = new THREE.MeshStandardMaterial({ color: 0xe9ebee, roughness: 0.35, metalness: 0.1 });
  const frame = new THREE.MeshStandardMaterial({ color: 0x141c28, roughness: 0.5, metalness: 0.4 });
  const panel = new THREE.MeshPhysicalMaterial({
    color: 0x1e4f8f, transparent: true, opacity: 0.24, roughness: 0.08, metalness: 0,
    side: THREE.DoubleSide, depthWrite: false, clearcoat: 0.3,
  });
  const silver = new THREE.MeshStandardMaterial({ color: 0xb9c2cc, roughness: 0.3, metalness: 0.85 });
  const steel = new THREE.MeshStandardMaterial({ color: 0x8d97a3, roughness: 0.35, metalness: 0.9 });
  const darkSteel = new THREE.MeshStandardMaterial({ color: 0x39424d, roughness: 0.45, metalness: 0.7 });
  const moduleMat = new THREE.MeshStandardMaterial({ color: 0x33445e, roughness: 0.45, metalness: 0.3 });
  const tableMat = new THREE.MeshStandardMaterial({ color: 0x232a33, roughness: 0.55, metalness: 0.5 });
  const slotMat = new THREE.MeshStandardMaterial({ color: 0x39424d, roughness: 0.5, metalness: 0.6 });
  const workMat = new THREE.MeshStandardMaterial({ color: 0xe0a63f, roughness: 0.5, metalness: 0.3 });
  const chuckMat = new THREE.MeshStandardMaterial({ color: 0x4a5462, roughness: 0.4, metalness: 0.8 });
  const chainMat = new THREE.MeshStandardMaterial({ color: 0x1a222c, roughness: 0.6, metalness: 0.3 });
  const tipMat = new THREE.MeshStandardMaterial({ color: 0x7ac142, roughness: 0.4, metalness: 0.2 });

  // ---- 封闭罩体 ----
  scene.add(slab(planShape(), 40, 40, white));
  scene.add(slab(planShape(), 16, 330, white));
  scene.add(slab(ringShape(), 6, 46, frame));
  scene.add(slab(ringShape(), 6, 314, frame));
  scene.add(slab(planShape(0.94), 4, 44, tableMat));
  const PANEL_H = 262, PANEL_Y = 177;
  for (const [x, z] of PLAN) scene.add(box(7, PANEL_H + 6, 7, frame, x, PANEL_Y, z));
  for (let i = 0; i < PLAN.length; i++) {
    const [x1, z1] = PLAN[i];
    const [x2, z2] = PLAN[(i + 1) % PLAN.length];
    const dx = x2 - x1, dz = z2 - z1;
    const len = Math.hypot(dx, dz);
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(len, PANEL_H), panel);
    let phi = Math.atan2(-dz, dx);
    if (Math.sin(phi) * (x1 + x2) / 2 + Math.cos(phi) * (z1 + z2) / 2 < 0) phi += Math.PI;
    mesh.rotation.y = phi;
    mesh.position.set((x1 + x2) / 2, PANEL_Y, (z1 + z2) / 2);
    mesh.renderOrder = 3;
    scene.add(mesh);
  }
  const logoTex = textTexture((ctx, w, h) => {
    ctx.font = "800 46px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#2a2f36";
    ctx.fillText("MAKERA", w / 2, h / 2);
  }, 256, 64);
  const logo = new THREE.Mesh(new THREE.PlaneGeometry(110, 27), new THREE.MeshBasicMaterial({ map: logoTex, transparent: true }));
  logo.position.set(0, 20, D + 0.6);
  scene.add(logo);

  // ---- 龙门（固定） ----
  scene.add(box(300, 26, 26, silver, 0, 190, 0));
  for (const y of [206, 174]) {
    const rail = cyl(2.5, 300, steel, 0, y, 16);
    rail.rotation.z = Math.PI / 2;
    scene.add(rail);
  }
  scene.add(box(16, 60, 30, darkSteel, -150, 190, 0));
  scene.add(box(16, 60, 30, darkSteel, 150, 190, 0));
  scene.add(box(74, 64, 22, darkSteel, 0, 190, 20));

  // ---- 主轴组：随 Z 升降 ----
  const spindle = new THREE.Group();
  spindle.add(box(56, 120, 40, moduleMat, 0, 205, 34));
  const plateTex = textTexture((ctx, w, h) => {
    ctx.fillStyle = "rgba(223,230,238,.92)";
    ctx.fillRect(w - 22, 14, 5, h - 28);
    ctx.save();
    ctx.translate(w / 2 - 8, h / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.font = "700 34px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#dfe6ee";
    ctx.fillText("MAKERA   A1S", 0, 0);
    ctx.restore();
  }, 128, 256);
  const plate = new THREE.Mesh(new THREE.PlaneGeometry(46, 112), new THREE.MeshBasicMaterial({ map: plateTex, transparent: true }));
  plate.position.set(0, 205, 54.6);
  spindle.add(plate);
  spindle.add(cyl(11, 30, steel, 0, 132, 34));
  spindle.add(cyl(6.5, 10, darkSteel, 0, 112, 34));
  spindle.add(cyl(1.8, 22, steel, 0, 98, 34));
  const tipCone = new THREE.Mesh(new THREE.ConeGeometry(1.8, 6, 16), tipMat);
  tipCone.rotation.x = Math.PI;
  tipCone.position.set(0, 84, 34);
  spindle.add(tipCone);
  const chain = new THREE.Mesh(new THREE.TorusGeometry(38, 4.5, 10, 28, Math.PI), chainMat);
  chain.rotation.z = -Math.PI / 2;
  chain.position.set(30, 227, 20);
  spindle.add(chain);

  const triad = new THREE.Group();
  triad.position.set(18, 86, 52);
  const triadDefs: [THREE.Vector3, THREE.Color, string][] = [
    [new THREE.Vector3(1, 0, 0), colFail, "X+"],
    [new THREE.Vector3(0, 0, -1), colPass, "Y+"],
    [new THREE.Vector3(0, 1, 0), colRun, "Z+"],
  ];
  const triadArrows: THREE.Group[] = [];
  for (const [dir, color, label] of triadDefs) {
    const arrow = axisArrow(dir, color);
    triad.add(arrow);
    triadArrows.push(arrow);
    const sp = labelSprite(label, `#${color.getHexString()}`);
    sp.position.copy(dir.clone().multiplyScalar(52));
    triad.add(sp);
  }
  spindle.add(triad);
  scene.add(spindle);

  // ---- 工作台组：X/Y 物理反向移动 ----
  const table = new THREE.Group();
  table.add(box(220, 14, 160, tableMat, 0, 53, 0));
  for (let i = -2; i <= 2; i++) table.add(box(220, 1.6, 5, slotMat, 0, 60.5, i * 30));
  table.add(box(52, 10, 36, workMat, 10, 65, 0));
  table.add(cyl(20, 8, chuckMat, -70, 64, 20));
  table.add(cyl(4, 10, darkSteel, -70, 65, 20));
  const marker = new THREE.Mesh(new THREE.SphereGeometry(2.6, 14, 12), new THREE.MeshStandardMaterial({ color: colAccent.getHex(), roughness: 0.4 }));
  table.add(marker);
  const physArrow = axisArrow(new THREE.Vector3(1, 0, 0), colPrimary);
  physArrow.position.set(0, 78, 95);
  physArrow.scale.setScalar(1.4);
  physArrow.visible = false;
  table.add(physArrow);
  scene.add(table);

  // ---- 刀尖投影虚线 ----
  const dropGeo = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3()]);
  const drop = new THREE.Line(dropGeo, new THREE.LineDashedMaterial({ color: colText4.getHex(), dashSize: 4, gapSize: 3, transparent: true, opacity: 0.85 }));
  scene.add(drop);

  scene.add(new THREE.HemisphereLight(0xdfe8ff, 0x2a2f36, 0.55));
  const key = new THREE.DirectionalLight(0xffffff, 1.25);
  key.position.set(220, 420, 320);
  scene.add(key);
  const fill = new THREE.DirectionalLight(0xbfd4ff, 0.4);
  fill.position.set(-320, 160, -220);
  scene.add(fill);

  const resize = () => {
    if (!renderer || !camera || !el.clientWidth) return;
    const w = el.clientWidth, h = el.clientHeight || Math.round(w * 0.9);
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  };
  ro = new ResizeObserver(resize);
  ro.observe(el);
  resize();

  const cur = { x: 0, y: 0, z: 0, a: 0 };
  let last = performance.now();
  const tick = (now: number) => {
    raf = requestAnimationFrame(tick);
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    const k = 1 - Math.exp(-dt * 12);
    cur.x += (clampSym(props.x / TRAVEL.x) * SHIFT.x - cur.x) * k;
    cur.y += (clampSym(props.y / TRAVEL.y) * SHIFT.y - cur.y) * k;
    cur.z += (clampSym(props.z / TRAVEL.z) * SHIFT.z - cur.z) * k;
    cur.a += (props.a - cur.a) * k;

    table.position.set(-cur.x, 0, cur.y);
    spindle.position.y = cur.z;
    const rad = (cur.a * Math.PI) / 180;
    marker.position.set(-70 + 14 * Math.cos(rad), 69, 20 + 14 * Math.sin(rad));

    const axis = props.busy ? props.busy[0] : null;
    const sign = props.busy?.endsWith("+") ? 1 : -1;
    const xy = axis === "X" || axis === "Y";
    tableMat.emissive.copy(colPrimary);
    tableMat.emissiveIntensity = xy ? 0.22 : 0;
    moduleMat.emissive.copy(colRun);
    moduleMat.emissiveIntensity = axis === "Z" ? 0.3 : 0;
    chuckMat.emissive.copy(colAccent);
    chuckMat.emissiveIntensity = axis === "A" ? 0.35 : 0;
    triadArrows.forEach((arrow, i) => {
      const active = (axis === "X" && i === 0) || (axis === "Y" && i === 1) || (axis === "Z" && i === 2);
      arrow.scale.setScalar(active ? 1.18 : 1);
    });
    physArrow.visible = xy;
    if (xy) physArrow.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), axis === "X" ? new THREE.Vector3(-sign, 0, 0) : new THREE.Vector3(0, 0, sign));

    const pos = dropGeo.attributes.position as THREE.BufferAttribute;
    pos.setXYZ(0, 0, 81 + cur.z, 34);
    pos.setXYZ(1, 10 - cur.x, 70, cur.y);
    pos.needsUpdate = true;
    drop.computeLineDistances();

    controls!.update();
    renderer!.render(scene!, camera!);
  };
  raf = requestAnimationFrame(tick);
});

onBeforeUnmount(() => {
  cancelAnimationFrame(raf);
  ro?.disconnect();
  controls?.dispose();
  scene?.traverse((obj) => {
    const mesh = obj as THREE.Mesh;
    if (mesh.geometry) mesh.geometry.dispose();
    const mat = mesh.material as THREE.Material | THREE.Material[] | undefined;
    if (Array.isArray(mat)) mat.forEach((m) => m.dispose());
    else mat?.dispose();
  });
  pmrem?.dispose();
  renderer?.dispose();
  renderer?.domElement.remove();
  renderer = null;
  scene = null;
  camera = null;
  controls = null;
});
</script>

<template>
  <div class="cnc3d">
    <CncModel v-if="failed" :x="x" :y="y" :z="z" :a="a" :busy="busy" :frame="frame" />
    <template v-else>
      <div ref="host" class="cnc3d-view" />
      <button type="button" class="cnc3d-reset" @click="resetView">复位视角</button>
      <div class="cm-chips num">
        <span><i style="background: var(--fail)" />X {{ fmt(x) }}</span>
        <span><i style="background: var(--pass)" />Y {{ fmt(y) }}</span>
        <span><i style="background: var(--running)" />Z {{ fmt(z) }}</span>
        <span><i style="background: var(--accent)" />A {{ fmt(a) }}°</span>
      </div>
      <p class="cm-note">
        {{ frame === "table" ? "工作台移动机型：X/Y 由工作台反向运动实现，Z 主轴升降，A 台面卡盘；轴矢量恒为刀具系。" : "刀具系视角：箭头为刀具相对工件方向；工作台实际移动与 X/Y 箭头反向。" }}
        拖拽旋转 · 滚轮缩放。
      </p>
    </template>
  </div>
</template>

<style scoped>
.cnc3d { position: relative; min-width: 0; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); padding: 6px 8px 8px; }
.cnc3d-view { position: relative; width: 100%; aspect-ratio: 10 / 9; }
.cnc3d-view :deep(canvas) { display: block; width: 100%; height: 100%; touch-action: none; cursor: grab; }
.cnc3d-view :deep(canvas:active) { cursor: grabbing; }
.cnc3d-reset { position: absolute; top: 8px; left: 8px; padding: 3px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-glass); backdrop-filter: blur(6px); color: var(--text-2); font-size: 10.5px; }
.cnc3d-reset:hover { color: var(--primary-strong); border-color: var(--primary-border); }
.cm-chips { position: absolute; top: 8px; right: 8px; display: flex; flex-direction: column; gap: 2px; padding: 5px 7px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-glass); backdrop-filter: blur(6px); font-size: 10.5px; color: var(--text-2); }
.cm-chips span { display: flex; align-items: center; gap: 5px; white-space: nowrap; }
.cm-chips i { width: 6px; height: 6px; border-radius: 2px; flex: none; }
.cm-note { margin: 4px 2px 0; color: var(--text-4); font-size: 10px; line-height: 1.55; }
</style>