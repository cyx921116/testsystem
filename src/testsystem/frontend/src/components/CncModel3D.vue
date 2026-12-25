<script setup lang="ts">
/** 手动页 3D 机床模型：按 Makera A1S ATC 整机 CAD 装配体（a1s-atc-000_asm.stp）提取的网格，网格数据与运行时在
 *  lib/cncModel/（a1s-atc.meta.json + a1s-atc.bin 为 meshopt 压缩的 469 个零件 / 约 39 万三角形，machine.js 负责解码、
 *  合并、运动学分组和全部联动）。外观是风格化的「曜石·霓虹」：石墨深灰机身 + 青色轮廓光、灯带、全息网格台面，辉光后期
 *  用纯 three 自带 shader 实现（不依赖外部后期件）；机器吃力时自动关掉辉光。
 *
 *  运动学与坐标系（机床行业标准：右手笛卡尔，Z 沿主轴、+Z 远离工件；+X 为操作者面向机床时的右侧；+Y 指向机内）：
 *  编程坐标是「刀具相对工件」，A1S 上 X/Z 动刀架、Y 动工作台——模型按设备坐标（G53）实时跟随；机床原点在回零位
 *  （右上后角 + Z 顶），行程域坐标为负（X −302~0 · Y −212~0 · Z −121~0）；刀具可达范围 300×200 随工作台移动，后 60 mm
 *  为刀库区；G54 三角架挂在工件原点随工作台移动。
 *
 *  联动：坐标、主轴转速与丝杠 / 风扇、12+1 刀库取放（刀号 1~12、8888 激光模块、9999 无线探针）、照明、吹气、集尘、
 *  外部输出、机舱 / 主轴风扇、蜂鸣、对刀器供电、无线探针充电 / 配对 / 触发 / 激光、延时录像、激光模式与测试输出、
 *  罩门（模拟），哪个开关亮着就带一条浮动标注。刀路：工件 Z ≤ 0（在工件零平面以下）的移动画在台面上，机器跑程序时
 *  走出来的就是实际刀路。演示刀路与「未连接时的终端离线预览」只在模型里走，不下发设备。 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { createMachineModule } from "../lib/cncModel/machine";
import { createOfflineSim } from "../lib/cncModel/offline";
import type { Demo, Machine, MachineState, Post, ToolChange } from "../lib/cncModel/machine";
import type { OfflineSim, OfflineSnapshot } from "../lib/cncModel/offline";
import metaUrl from "../lib/cncModel/a1s-atc.meta.json?url";
import binUrl from "../lib/cncModel/a1s-atc.bin?url";
import CncModel from "./CncModel.vue";

const props = withDefaults(defineProps<{
  /** 机床坐标 G53（mm） */
  x: number;
  y: number;
  z: number;
  a: number;
  /** 工件坐标 G54（mm）：机床坐标 − 工件坐标 = 工件原点 */
  wpos?: number[] | null;
  rpm?: number;
  /** 当前刀号：>0 刀具、-1 空刀、8888 激光模块、9999 探针 */
  tool?: number;
  light?: boolean | null;
  /** 主轴风扇 */
  fan?: boolean | null;
  /** 激光正在输出 */
  laser?: boolean;
  shell?: "glass" | "hidden" | "solid";
  axes?: boolean;
  trail?: boolean;
  follow?: boolean;
  connected?: boolean;
  /** 视角预设（iso/front/top/left）：变化时平滑过渡到该视角 */
  view?: string;
  /** 清空刀路：数值变化即清空 */
  clearSeq?: number;
  /** 演示刀路：只在模型里走一段示例刀路（不下发设备） */
  demo?: boolean;
  /** 画布顶部 / 底部被工具条、图例盖住的高度（CSS px）：取景与居中都避开这两块 */
  padTop?: number;
  padBottom?: number;
  /* ---- 联动状态（设备回读；null = 设备没回读，按默认处理）---- */
  spindleOn?: boolean | null;
  air?: boolean | null;
  vacuum?: boolean | null;
  extOut?: boolean | null;
  machineFan?: boolean | null;
  beep?: boolean;
  toolSensorPower?: boolean | null;
  probeCharge?: boolean | null;
  timelapse?: boolean | null;
  laserMode?: boolean;
  laserTest?: boolean;
  probePairing?: boolean;
  probeLaser?: boolean;
  /** 机器状态：Idle / Run / Hold / Alarm / Home（状态灯按键的颜色） */
  stateName?: string;
  /** 罩门（模拟）：打开蛤式罩门 */
  door?: boolean;
  /** 刀盒翻盖手动预览：null 跟随台面 Y 机械联动，0 打开，1 合上 */
  lid?: number | null;
  /** 浮动标注：亮着的开关旁显示名字 */
  labels?: boolean;
}>(), {
  wpos: null, rpm: 0, tool: -1, light: null, fan: null, laser: false,
  shell: "glass", axes: true, trail: true, follow: false, connected: true, view: "iso", clearSeq: 0,
  demo: false, padTop: 0, padBottom: 0,
  spindleOn: null, air: null, vacuum: null, extOut: null, machineFan: null, beep: false,
  toolSensorPower: null, probeCharge: null, timelapse: null, laserMode: false, laserTest: false,
  probePairing: false, probeLaser: false, stateName: "idle", door: false, lid: null, labels: true,
});

const emit = defineEmits<{
  /** 离线预览的终端应答（运动结束、探测触发这类延后的应答） */
  (e: "term", text: string, kind: string): void;
  (e: "log", text: string, kind: "ok" | "error" | "info"): void;
  /** 未连接时模型机床的读数（DRO 跟随离线预览） */
  (e: "offline", snapshot: OfflineSnapshot): void;
  /** 演示刀路自然走完（父组件据此把「演示刀路」按钮弹起，避免循环重播） */
  (e: "demoEnd"): void;
  (e: "ready", ready: boolean): void;
}>();

const host = ref<HTMLDivElement | null>(null);
const tag = ref<HTMLDivElement | null>(null);
const gizmoEl = ref<HTMLCanvasElement | null>(null);
/** 网格加载进度 0~1；-1 = 不在加载 */
const loading = ref(-1);
const failed = ref(false);
const failText = ref("");
/** 离线预览用过一次后，未连接时模型不再压暗（它就是主角） */
const offlineUsed = ref(false);

type Vec3 = [number, number, number];
const COL = { x: 0xff6b6b, y: 0x4ade80, z: 0x60a5fa, cyan: 0x35d6ff, orange: 0xff9a3c };

function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}
/** 机床坐标按软限位夹紧到行程域（与真机一致）；非法值回 0 */
function lim(v: number, lo: number, hi: number): number {
  return Number.isFinite(v) ? clamp(v, lo, hi) : 0;
}
function canvasCtx(c: HTMLCanvasElement): CanvasRenderingContext2D {
  const g = c.getContext("2d");
  if (!g) throw new Error("canvas 2d 不可用");
  return g;
}

/** 画面里不随缩放变大的文字标签（每帧按相机距离补回屏幕尺寸） */
function makeLabel(text: string, color = "#eaf6ff", k = 0.5): THREE.Sprite {
  const c = document.createElement("canvas");
  const font = '600 34px "Segoe UI","Microsoft YaHei UI",sans-serif';
  const g0 = canvasCtx(c); g0.font = font;
  const w = Math.ceil(g0.measureText(text).width) + 24; c.width = w; c.height = 52;
  const g = canvasCtx(c); g.font = font; g.textAlign = "center"; g.textBaseline = "middle";
  g.lineWidth = 7; g.strokeStyle = "rgba(6,8,12,.85)"; g.strokeText(text, w / 2, 27); g.fillStyle = color; g.fillText(text, w / 2, 27);
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace;
  const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: t, transparent: true, depthTest: false, depthWrite: false }));
  s.scale.set(w * k, 52 * k, 1); s.renderOrder = 40;
  s.userData.base = { x: w * k, y: 52 * k };
  return s;
}

/** 带进度地取二进制网格 */
async function loadBin(url: string, onProgress: (p: number) => void): Promise<ArrayBuffer> {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  if (!res.body) { const buf = await res.arrayBuffer(); onProgress(1); return buf; }
  const total = Number(res.headers.get("content-length")) || 0;
  const reader = res.body.getReader();
  const chunks: Uint8Array[] = [];
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (value) { chunks.push(value); got += value.length; if (total) onProgress(Math.min(1, got / total)); }
  }
  const out = new Uint8Array(got);
  let at = 0;
  for (const c of chunks) { out.set(c, at); at += c.length; }
  onProgress(1);
  return out.buffer;
}

/** 离线预览 / 演示共用的「模型机床」状态的初值 */
function baseState(): MachineState {
  return {
    x: 0, y: 0, z: 0, a: 0, rpm: 0, rpmSet: 10000, dir: 1, spindleOn: false, light: true, air: false, vacuum: false, extOut: false,
    fanMachine: false, fanSpindle: false, toolSensorPower: false, probeCharge: true, timelapse: false, beep: false, door: 0,
    laserOn: false, laserTest: false, probePairing: false, probeLaser: false, probeTriggered: false, toolTouch: false,
    stateName: "idle", trail: false, cutting: false,
  };
}

let renderer: THREE.WebGLRenderer | null = null;
let controls: OrbitControls | null = null;
let raf = 0;
let disposed = false;
let resizeObserver: ResizeObserver | null = null;
let machine: Machine | null = null;
let post: Post | null = null;
let demo: Demo | null = null;
let demoEnded = false;   // 本次演示已自然走完（等父组件把 demo 置回 false 之前不再重播）
let atc: ToolChange | null = null;
let startToolVisual: ((target: number) => void) | null = null;
let offline: OfflineSim | null = null;
let disposeScene: (() => void) | null = null;
let api: { setView: (name: string) => void; reset: () => void; clearTrail: () => void; reframe: () => void } | null = null;

/* 视角预设：方位角、仰角（弧度）、注视点相对机身中心的竖直偏移 */
const VIEWS: Record<string, { th: number; ph: number; ty: number }> = {
  iso: { th: -0.72, ph: 1.12, ty: -6 },
  front: { th: 0, ph: 1.46, ty: -6 },
  top: { th: 0, ph: 0.1, ty: -30 },
  left: { th: -Math.PI / 2, ph: 1.3, ty: -6 },
};

function fail(text: string): void {
  failed.value = true;
  failText.value = text;
  loading.value = -1;
  emit("ready", false);
  if (renderer) { renderer.dispose(); renderer.domElement.remove(); renderer = null; }
}

async function init(): Promise<void> {
  const el = host.value;
  if (!el) return;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: false, alpha: true, powerPreference: "high-performance" });
  } catch (error) {
    console.warn("WebGL 不可用，3D 模型回退 SVG", error);
    fail("当前环境不支持 WebGL");
    return;
  }
  loading.value = 0;
  let meta: Record<string, unknown>;
  let bin: ArrayBuffer;
  try {
    [meta, bin] = await Promise.all([
      fetch(metaUrl).then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); }),
      loadBin(binUrl, (p) => { if (!disposed) loading.value = p; }),
    ]);
  } catch (error) {
    console.warn("机床网格加载失败", error);
    if (!disposed) fail(`机床网格加载失败：${(error as Error).message || error}`);
    return;
  }
  if (disposed) return;
  try {
    await buildScene(el, meta, bin);
    loading.value = -1;
    emit("ready", true);
  } catch (error) {
    console.warn("3D 场景初始化失败", error);
    fail(`3D 场景初始化失败：${(error as Error).message || error}`);
  }
}

async function buildScene(el: HTMLDivElement, meta: Record<string, unknown>, bin: ArrayBuffer): Promise<void> {
  const r = renderer as THREE.WebGLRenderer;
  const lib = createMachineModule(THREE);
  const theme = lib.DEFAULT_THEME;
  r.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  r.outputColorSpace = THREE.SRGBColorSpace;
  r.setClearColor(0x000000, 0);
  r.shadowMap.enabled = true;
  r.shadowMap.type = THREE.PCFShadowMap;
  r.domElement.className = "cnc3d-cv";
  r.domElement.setAttribute("aria-label", "MAKERA A1S 3D 模型：刀架沿 X 移动、主轴沿 Z 升降、工作台沿 Y 前后移动；拖动旋转，双击回到默认视角");
  el.prepend(r.domElement);

  const scene = new THREE.Scene();
  scene.environment = lib.studioEnvironment(r, 0x0a0d14, theme.accent);
  scene.environmentIntensity = 1.0;
  scene.add(new THREE.HemisphereLight(0xdfe8f5, 0x0c0f14, 0.95));
  const L = theme.light;
  const addLight = (color: number, intensity: number, pos: Vec3, shadow: boolean) => {
    const d = new THREE.DirectionalLight(color, intensity); d.position.set(...pos);
    if (shadow) {
      d.castShadow = true; d.shadow.mapSize.set(2048, 2048);
      Object.assign(d.shadow.camera, { left: -640, right: 640, top: 640, bottom: -640, near: 100, far: 3600 });
      d.shadow.bias = -0.0003; d.shadow.normalBias = 1.5; d.shadow.radius = 4;
    }
    scene.add(d);
  };
  addLight(L.key, L.keyI, [-520, 950, 720], true); addLight(L.fill, L.fillI, [760, 480, 520], false); addLight(L.rim, L.rimI, [220, 620, -920], false);

  // 舞台：接触阴影、一圈底色的柔光池、细光环 + 两段慢速旋转的亮弧（系统开了「减少动态效果」时静止）
  const shadow = new THREE.Mesh(new THREE.PlaneGeometry(1800, 1800), new THREE.ShadowMaterial({ opacity: theme.stage.shadow }));
  shadow.rotation.x = -Math.PI / 2; shadow.position.y = -0.5; shadow.receiveShadow = true; scene.add(shadow);
  const gc = document.createElement("canvas"); gc.width = gc.height = 256;
  const gg = canvasCtx(gc);
  const grd = gg.createRadialGradient(128, 128, 0, 128, 128, 128);
  grd.addColorStop(0, "rgba(255,255,255,0.5)"); grd.addColorStop(0.3, "rgba(255,255,255,0.2)"); grd.addColorStop(0.62, "rgba(255,255,255,0.07)"); grd.addColorStop(1, "rgba(255,255,255,0)");
  gg.fillStyle = grd; gg.fillRect(0, 0, 256, 256);
  const pool = new THREE.Mesh(new THREE.PlaneGeometry(1500, 1200), new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(gc), color: theme.accent, transparent: true, opacity: theme.stage.pool, blending: THREE.AdditiveBlending, depthWrite: false }));
  pool.rotation.x = -Math.PI / 2; pool.position.set(0, -0.2, -225); scene.add(pool);
  const ring = new THREE.Group();
  const seg = (r0: number, r1: number, a0: number, a1: number, opacity: number) => {
    const m = new THREE.Mesh(new THREE.RingGeometry(r0, r1, 96, 1, a0, a1 - a0), new THREE.MeshBasicMaterial({ color: theme.accent, transparent: true, opacity, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide }));
    m.rotation.x = -Math.PI / 2; ring.add(m); return m;
  };
  seg(344, 354, 0, Math.PI * 2, 0.28);
  const sweepA = seg(341, 357, 0, 0.62, 0.8), sweepB = seg(341, 357, 0, 0.36, 0.6);
  sweepB.rotation.z = Math.PI;
  ring.position.set(0, 0.3, -225); scene.add(ring);
  const still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // 机床：解码压缩网格 → 合并建场景（着色器在首帧才编译）
  const data = await lib.decodeScene(meta, bin);
  if (disposed) return;                        // 解码期间组件已卸载：不再建场景
  const M = lib.buildMachine(data, { theme, labels: props.labels });
  machine = M;
  scene.add(M.root);
  const A = M.A, MC = M.MC, tab = M.groups.y;
  const LIM = MC.travel as Record<string, [number, number]>;
  const TIP0 = A.spindle[3] - MC.toolLen;
  const yTop = MC.tableTopY + 0.7;
  M.setShell(props.shell);

  // ---- 坐标标记（行业标准配色：X 红 / Y 绿 / Z 蓝）----
  const labels: THREE.Sprite[] = [];
  const label = (text: string, color = "#eaf6ff", k = 0.5) => { const s = makeLabel(text, color, k); labels.push(s); return s; };
  const flat = (c: number, o = 0.9) => new THREE.MeshBasicMaterial({ color: c, transparent: o < 1, opacity: o, depthTest: false, depthWrite: false });
  const css = (c: number) => "#" + c.toString(16).padStart(6, "0");
  const moving = { x: flat(COL.x), y: flat(COL.y), z: flat(COL.z) };
  function axisArrow(dir: Vec3, len: number, color: number, parent: THREE.Object3D, radius = 1.3, mat?: THREE.MeshBasicMaterial) {
    const g = new THREE.Group(); parent.add(g); const d = new THREE.Vector3(...dir).normalize();
    const m1 = mat || flat(color), m2 = mat || flat(color);
    const c = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, len - 14, 10), m1); c.position.y = (len - 14) / 2; g.add(c);
    const tip = new THREE.Mesh(new THREE.ConeGeometry(radius * 3.8, 14, 14), m2); tip.position.y = len - 7; g.add(tip);
    g.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), d); g.renderOrder = 31; c.renderOrder = 31; tip.renderOrder = 31;
    return [m1, m2];
  }
  const bar = (p1: Vec3, p2: Vec3, t: number, mat: THREE.Material, parent: THREE.Object3D) => {
    const a = new THREE.Vector3(...p1), b = new THREE.Vector3(...p2); const len = a.distanceTo(b);
    const m = new THREE.Mesh(new THREE.BoxGeometry(t, len, t), mat);
    m.position.copy(a).add(b).multiplyScalar(0.5);
    m.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), b.clone().sub(a).normalize()); m.renderOrder = 31; parent.add(m); return m;
  };
  const line = (pts: Vec3[], mat: THREE.Material, parent: THREE.Object3D, closed = false): THREE.Line => {
    const v = pts.map((p) => new THREE.Vector3(...p)); if (closed) v.push(v[0].clone());
    const l = new THREE.Line(new THREE.BufferGeometry().setFromPoints(v), mat); l.renderOrder = 30; parent.add(l); return l;
  };
  /* 机床坐标系 G53：原点 = 回零位刀尖，固定在机床空间（X0 在最右、Z0 在最高、主轴轴线上） */
  const origin = new THREE.Group(); origin.position.set(A.spindle[0] - MC.xPose, TIP0, A.spindle[2]); M.root.add(origin);
  axisArrow([1, 0, 0], 110, COL.x, origin, 1.6, moving.x);
  axisArrow([0, 0, 1], 110, COL.y, origin, 1.6, moving.y);
  axisArrow([0, 1, 0], 90, COL.z, origin, 1.6, moving.z);
  const dot0 = new THREE.Mesh(new THREE.SphereGeometry(4, 16, 12), flat(0xffffff)); dot0.renderOrder = 31; origin.add(dot0);
  ([[116, 0, 0, "X", css(COL.x)], [0, 0, 116, "Y", css(COL.y)], [0, 98, 0, "Z", css(COL.z)]] as [number, number, number, string, string][]).forEach(([x, y, z, t, c]) => {
    const s = label(t, c); s.position.set(x, y, z); origin.add(s);
  });
  const orgLabel = label("机床原点 G53 · 0, 0, 0", "#ffffff", 0.46); orgLabel.position.set(-96, -20, 46); origin.add(orgLabel);
  /* 行程域：从原点出发的负向范围（X −302 / Y −212 / Z −121） */
  const extMat = new THREE.MeshBasicMaterial({ color: COL.cyan, transparent: true, opacity: 0.55, depthTest: false });
  const [x0, x1] = LIM.x, [y0, y1] = LIM.y, [z0, z1] = LIM.z;
  bar([x0, 0, 0], [x1, 0, 0], 1.4, extMat, origin);
  bar([0, 0, 0], [0, 0, -y0], 1.4, extMat, origin);
  bar([0, z0, 0], [0, z1, 0], 1.4, extMat, origin);
  ([[x0 - 34, 8, 0, `X 0 → ${x0}`], [104, 30, -y0 + 14, `Y 0 → ${y0}`], [20, z0 - 10, 0, `Z 0 → ${z0}`]] as [number, number, number, string][]).forEach(([x, y, z, t]) => {
    const s = label(t, "#8fd9f5", 0.4); s.position.set(x, y, z); origin.add(s);
  });
  const dirLabel = label("+Y 工作台前进", "#bff0cf", 0.38); dirLabel.position.set(112, 4, 198); origin.add(dirLabel);

  /* 台面可达范围（随工作台）：300×200，后 60 mm 为刀库区 */
  const W = MC.work, REACH = 200, RACK = 60;
  const reachGroup = new THREE.Group(); tab.add(reachGroup);
  line([[W.x0, yTop, W.z1 - REACH], [W.x1, yTop, W.z1 - REACH], [W.x1, yTop, W.z1], [W.x0, yTop, W.z1]], new THREE.LineBasicMaterial({ color: COL.cyan, transparent: true, opacity: 0.85, depthTest: false }), reachGroup, true);
  const rackLine = line([[W.x0, yTop, W.z1 - REACH + RACK], [W.x1, yTop, W.z1 - REACH + RACK]], new THREE.LineDashedMaterial({ color: COL.orange, dashSize: 8, gapSize: 6, depthTest: false }), reachGroup);
  rackLine.computeLineDistances(); rackLine.renderOrder = 30;
  const areaLabel = label("刀具可达范围 300 × 200（随工作台）", "#8fd9f5", 0.4); areaLabel.position.set((W.x0 + W.x1) / 2, yTop + 10, W.z1 - 12); reachGroup.add(areaLabel);
  const rackLbl = label("刀库区 Y −60…0", "#ffb877", 0.4); rackLbl.position.set(W.x0 + 52, yTop + 8, W.z1 - 170); reachGroup.add(rackLbl);
  /* 工件坐标系 G54：挂在工件原点（机床坐标 − 工件坐标），随工作台移动 */
  const wo = new THREE.Group(); tab.add(wo);
  axisArrow([1, 0, 0], 24, COL.x, wo, 1.0);
  axisArrow([0, 0, 1], 24, COL.y, wo, 1.0);
  axisArrow([0, 1, 0], 28, COL.z, wo, 1.0);
  /* 标签放在原点左后侧、贴台面：刀路都在原点右前侧的工件上方，标签不挡主轴下面的刀具 */
  const wol = label("工件原点 G54", "#ffd08a", 0.42); wol.position.set(-58, 4, 12); wo.add(wol);
  /* 刀尖在台面上的投影十字 */
  const cross = new THREE.Group(); tab.add(cross);
  const ringC = new THREE.Mesh(new THREE.RingGeometry(7, 8.6, 40), flat(COL.cyan, 0.95)); ringC.rotation.x = -Math.PI / 2; cross.add(ringC);
  [[26, 1], [1, 26]].forEach(([w, h]) => { const m = new THREE.Mesh(new THREE.PlaneGeometry(w, h), flat(COL.cyan, 0.95)); m.rotation.x = -Math.PI / 2; cross.add(m); });
  cross.children.forEach((c) => { c.renderOrder = 32; });
  /* 刀尖标记 + 到台面的投影垂线 */
  const tipMark = new THREE.Mesh(new THREE.SphereGeometry(3.2, 18, 14), flat(COL.cyan)); tipMark.renderOrder = 33; scene.add(tipMark);
  const drop = new THREE.Mesh(new THREE.CylinderGeometry(0.9, 0.9, 1, 8), flat(COL.cyan, 0.45)); drop.renderOrder = 30; scene.add(drop);

  // ---- 后期：辉光（纯 three shader）。建不出来（显卡不支持半浮点渲染目标）就退回直接渲染 ----
  try {
    post = lib.makePost(r);
    post.params.threshold = theme.bloom.threshold; post.params.strength = theme.bloom.strength; post.params.knee = theme.bloom.knee; post.params.exposure = theme.exposure;
  } catch (error) {
    console.warn("辉光后期不可用，改用直接渲染", error);
    post = null;
    r.toneMapping = THREE.ACESFilmicToneMapping;
    r.toneMappingExposure = theme.exposure;
  }

  // ---- 相机与轨道控制 ----
  const camera = new THREE.PerspectiveCamera(30, 1, 5, 12000);
  const orb = new OrbitControls(camera, r.domElement);
  orb.enableDamping = true; orb.dampingFactor = 0.09;
  orb.minDistance = 500; orb.maxDistance = 6000; orb.minPolarAngle = 0.05; orb.maxPolarAngle = 1.5;
  controls = orb;
  let tween: { from: THREE.Vector3; to: THREE.Vector3; tFrom: THREE.Vector3; tTo: THREE.Vector3; t: number; top: boolean } | null = null;
  let userMoved = false; let currentView = "iso"; let labelDist = 1600;
  orb.addEventListener("start", () => { tween = null; userMoved = true; });
  r.domElement.addEventListener("dblclick", () => goTo(currentView, false));
  // 机身包围盒（不含显示屏臂）决定取景与「模型居中」
  M.root.updateMatrixWorld(true);
  const fb = new THREE.Box3();
  for (const m of M.meshes) if (m.parent !== M.groups.screen) fb.expandByObject(m);
  const home = fb.getCenter(new THREE.Vector3());
  const fitBox: THREE.Vector3[] = [];
  for (const x of [fb.min.x, fb.max.x]) for (const y of [fb.min.y, fb.max.y]) for (const z of [fb.min.z, fb.max.z]) fitBox.push(new THREE.Vector3(x, y, z));
  const v = new THREE.Vector3();
  /** 取景距离：机身包围盒的 8 个角投影后都落在工具条与图例之间的可用区域里（NDC 余量 0.8 × 0.68） */
  function fitDistance(theta: number, phi: number, target: THREE.Vector3): number {
    const dir = new THREE.Vector3(Math.sin(phi) * Math.sin(theta), Math.cos(phi), Math.sin(phi) * Math.cos(theta));
    let d = 1500;
    for (let i = 0; i < 14; i++) {
      camera.position.copy(target).addScaledVector(dir, d);
      camera.lookAt(target);
      camera.updateMatrixWorld();
      let m = 0;
      for (const c of fitBox) { v.copy(c).project(camera); m = Math.max(m, Math.abs(v.x) / 0.8, Math.abs(v.y) / 0.68); }
      if (Math.abs(m - 1) < 0.004) break;
      d *= Math.pow(m, 0.85);
    }
    return clamp(d, orb.minDistance, orb.maxDistance);
  }
  /** 到某个视角：注视点回到机身中心（被工具条 / 图例让开的那块正中）；俯视时隐藏顶盖，看得清里面 */
  function goTo(name: string, instant: boolean): void {
    const p = VIEWS[name]; if (!p) return;
    currentView = name;
    const target = home.clone().setY(home.y + p.ty);
    const dist = fitDistance(p.th, p.ph, target); labelDist = dist;
    const to = target.clone().add(new THREE.Vector3(Math.sin(p.ph) * Math.sin(p.th), Math.cos(p.ph), Math.sin(p.ph) * Math.cos(p.th)).multiplyScalar(dist));
    if (instant) { tween = null; camera.position.copy(to); orb.target.copy(target); M.setTopVisible(name !== "top"); }
    else tween = { from: camera.position.clone(), to, tFrom: orb.target.clone(), tTo: target, t: 0, top: name === "top" };
    userMoved = false;
  }
  /* 取景：视野整体上移半个（底部遮挡 − 顶部遮挡），模型正好落在可用区域正中；用户没动过视角时按新尺寸重新取景 */
  function reframe(): void {
    const w = el.clientWidth, h = el.clientHeight; if (!w || !h) return;
    camera.setViewOffset(w, h, 0, Math.max(0, (props.padBottom - props.padTop) / 2), w, h);
    camera.aspect = w / h; camera.updateProjectionMatrix();
    if (tween || userMoved) return;
    const p = VIEWS[currentView]; if (!p) return;
    const target = home.clone().setY(home.y + p.ty);
    const dist = fitDistance(p.th, p.ph, target); labelDist = dist;
    camera.position.copy(target).add(new THREE.Vector3(Math.sin(p.ph) * Math.sin(p.th), Math.cos(p.ph), Math.sin(p.ph) * Math.cos(p.th)).multiplyScalar(dist));
    orb.target.copy(target);
  }
  api = { setView: (name: string) => goTo(name, false), reset: () => goTo(currentView, false), clearTrail: () => M.clearTrail(), reframe };
  const resize = () => {
    const w = el.clientWidth, h = el.clientHeight; if (!w || !h) return;
    r.setSize(w, h, false);
    const pr = r.getPixelRatio();
    post?.setSize(Math.round(w * pr), Math.round(h * pr));
    M.trail.setViewport(w * pr, h * pr);
    reframe();
  };
  resizeObserver = new ResizeObserver(resize); resizeObserver.observe(el);
  const initial = String(props.view || "").split("#")[0];
  if (VIEWS[initial]) currentView = initial;
  resize();
  goTo(currentView, true);

  // ---- 模型机床：离线预览（未连接时终端里的 G 代码）与演示刀路都驱动它 ----
  const sim = baseState();
  // 初始摆「回零 + 台面在外（Y=0）」：TOOLLOCKER 刀盒盖纯机械地随工作台开合，这样一打开就能看到开着的刀盒、
  // 12 把短刀和无线探针；台面收进机内（Y ≤ -70）时刀盒盖合上
  Object.assign(sim, { x: MC.xPose, y: 0 });
  demo = lib.makeDemo(M, sim);
  atc = lib.makeToolChange(M, sim);
  const dm = demo, tc = atc;
  const offSim = createOfflineSim(M, sim, tc, { reply: (text) => emit("term", text, /^(?:error|报警)/m.test(text) ? "err" : "rx"), log: (text, kind) => emit("log", text, kind ?? "info") });
  offline = offSim;
  M.setTool(0);
  const real = baseState();
  const blendS: MachineState = baseState();

  // 设备坐标每 500ms 刷新一次：始终从「当前画面正在显示的位置」线性过渡到新目标坐标，
  // 不依赖历史样条起点，因此长间隔跳变、仿真器瞬时到位或轮询抖动都不会造成第一帧跳点。
  let segFrom: [number, number, number] | null = null;
  let segTo: [number, number, number] = [lim(props.x, x0, x1), lim(props.y, y0, y1), lim(props.z, z0, z1)];
  let segStart = 0, segDur = 0.5;
  function interpolatedLivePos(now: number): [number, number, number] {
    const p: [number, number, number] = [lim(props.x, x0, x1), lim(props.y, y0, y1), lim(props.z, z0, z1)];
    if (!segFrom) { segFrom = [...p]; segTo = [...p]; segStart = now; segDur = 0.5; }
    const elapsed = (now - segStart) / 1000;
    const uNow = clamp(elapsed / segDur, 0, 1);
    const current: [number, number, number] = [
      segFrom[0] + (segTo[0] - segFrom[0]) * uNow,
      segFrom[1] + (segTo[1] - segFrom[1]) * uNow,
      segFrom[2] + (segTo[2] - segFrom[2]) * uNow,
    ];
    if (Math.hypot(p[0] - segTo[0], p[1] - segTo[1], p[2] - segTo[2]) > 1e-4) {
      segDur = clamp(elapsed > 0.2 && elapsed < 2 ? elapsed : 0.5, 0.3, 0.8);
      segFrom = current; segTo = p; segStart = now;
      return current;
    }
    return current;
  }

  let lastDeviceTool: number | null = null;
  let liveAtc = false;
  let atcBlend = 0;
  let wasAtcActive = false;
  function beginVisualAtc(target: number) {
    if (!props.connected || dm.active || tc.active) return;
    Object.assign(sim, { x: real.x || props.x, y: real.y || props.y, z: real.z || props.z, rpm: 0, spindleOn: false, trail: false, cutting: false, stateName: "run" });
    sim.x = real.x; sim.y = real.y; sim.z = real.z;
    tc.start(target);
    liveAtc = true;
    atcBlend = Math.max(atcBlend, 0.02);
  }
  startToolVisual = beginVisualAtc;

  // ---- 导航小陀螺（2D 画布：X 红 / Y 绿 / Z 蓝，按相机朝向画）----
  const gzCanvas = gizmoEl.value;
  const gz = gzCanvas ? gzCanvas.getContext("2d") : null;
  const gzW = gzCanvas ? gzCanvas.width : 104, gzH = gzCanvas ? gzCanvas.height : 104;
  function drawGizmo(): void {
    if (!gz) return;
    if (!props.axes) { gz.clearRect(0, 0, gzW, gzH); return; }
    const k = gzW / 104, cx = gzW / 2, cy = gzH / 2, R = 30 * k;
    gz.clearRect(0, 0, gzW, gzH);
    const m = camera.matrixWorld.elements;
    const right = [m[0], m[1], m[2]], up = [m[4], m[5], m[6]];
    const axes: [number, number, number, string, string, string][] = [[1, 0, 0, "X", "#ff5a63", "#ff7b7b"], [0, 0, 1, "Y", "#3fd27f", "#5fdc94"], [0, 1, 0, "Z", "#58b5e8", "#74abff"]];
    const pts = axes.map((a) => ({ a, x: a[0] * right[0] + a[1] * right[1] + a[2] * right[2], y: a[0] * up[0] + a[1] * up[1] + a[2] * up[2] })).sort((p, q) => p.y - q.y);
    for (const p of pts) {
      const px = cx + p.x * R, py = cy - p.y * R, ux = p.x, uy = -p.y, l = Math.hypot(ux, uy) || 1, nx = ux / l, ny = uy / l;
      gz.strokeStyle = p.a[4]; gz.lineWidth = 2.5 * k; gz.lineCap = "round";
      gz.beginPath(); gz.moveTo(cx, cy); gz.lineTo(px, py); gz.stroke();
      gz.fillStyle = p.a[4];
      gz.beginPath(); gz.moveTo(px + nx * 6 * k, py + ny * 6 * k); gz.lineTo(px - ny * 5 * k, py + nx * 5 * k); gz.lineTo(px + ny * 5 * k, py - nx * 5 * k); gz.closePath(); gz.fill();
      gz.font = `800 ${Math.round(21 * k)}px "Segoe UI", Arial, sans-serif`; gz.textAlign = "center"; gz.textBaseline = "middle";
      gz.lineWidth = 5 * k; gz.strokeStyle = "rgba(11,12,15,.9)"; gz.strokeText(p.a[3], px + nx * 15 * k, py + ny * 15 * k);
      gz.fillStyle = p.a[5]; gz.fillText(p.a[3], px + nx * 15 * k, py + ny * 15 * k);
    }
  }

  // ---- 每帧更新 ----
  let last = performance.now(), snapT = 0, emaDt = 16, warm = 0;
  const v3 = new THREE.Vector3(), v2 = new THREE.Vector3();
  let shownTool = Number.NaN, shownLaser: boolean | null = null;
  let lastLidAttr = "";
  const frame = (now: number) => {
    raf = requestAnimationFrame(frame);
    const dt = clamp((now - last) / 1000, 0, 0.05); last = now;
    const w = el.clientWidth, h = el.clientHeight;
    if (!w || !h || document.hidden) return;

    /* 谁在驱动模型：连着设备 = 设备坐标；没连接 = 离线预览（终端 G 代码）；演示刀路优先 */
    const live = props.connected;
    const demoOn = !!props.demo;
    if (demoOn) {
      if (!dm.active && !demoEnded) {
        if (tc.active) tc.stop();
        liveAtc = false; atcBlend = 0;
        // 连着设备时从当前实际坐标起步；没连接时从「回零 + 台面在外」起步（刀盒盖打开、刀库与探针都在画面里）
        if (live) Object.assign(sim, { x: props.x, y: props.y, z: props.z });
        else Object.assign(sim, { x: MC.xPose, y: 0, z: 0 });
        offSim.stop();
        dm.start();
      }
      shownTool = Number.NaN; shownLaser = null;   // 演示结束回到设备画面时强制重新套用设备刀号 / 激光状态
    } else {
      demoEnded = false;
      if (dm.active) dm.stop();
    }
    if (!live && !demoOn) { offSim.step(dt, now); segFrom = null; }
    const demoWas = dm.active;
    if (dm.active) dm.step(dt);
    if (demoWas && !dm.active) { demoEnded = true; emit("demoEnd"); }
    if (tc.active && (live || !offSim.held)) tc.step(dt);
    if (live && wasAtcActive && !tc.active) { shownTool = Number.NaN; shownLaser = null; }
    wasAtcActive = tc.active;

    const wp: number[] | null = Array.isArray(props.wpos) && props.wpos.length >= 3 ? props.wpos : null;
    const tip = M.tip;
    if (live && !demoOn) {
      const toolNo = props.tool > 0 || props.tool === 8888 || props.tool === 9999 ? props.tool : 0;
      if (lastDeviceTool === null) lastDeviceTool = toolNo;
      else if (toolNo !== lastDeviceTool) {
        lastDeviceTool = toolNo;
        const expectedInternal = toolNo === 9999 ? -3 : toolNo === 8888 ? -2 : toolNo;
        if (!tc.active && M.tool !== expectedInternal) beginVisualAtc(toolNo);
      }
      if (atcBlend < 0.02) {
        if (toolNo !== shownTool) { M.setTool(toolNo); shownTool = toolNo; }
        if (props.laserMode !== shownLaser) { M.setLaserMode(props.laserMode); shownLaser = props.laserMode; }
      }
      const px = interpolatedLivePos(now);
      const rpm = Math.max(0, Number(props.rpm) || 0);
      const ts = A.toolsetter;
      real.toolTouch = !!ts && Math.abs(tip.x - ts.c[0]) < 11 && Math.abs(tip.z - tab.position.z - ts.c[2]) < 11 && tip.y < ts.bb[4] + 1.5 && tip.y > ts.bb[4] - 12;
      Object.assign(real, {
        x: px[0], y: px[1], z: px[2],
        rpm: Number(props.rpm) || 0, spindleOn: props.spindleOn == null ? rpm > 0 : !!props.spindleOn,
        light: props.light == null ? true : !!props.light, air: !!props.air, vacuum: !!props.vacuum, extOut: !!props.extOut,
        fanMachine: !!props.machineFan, fanSpindle: props.fan == null ? true : !!props.fan, beep: !!props.beep,
        toolSensorPower: !!props.toolSensorPower, probeCharge: !!props.probeCharge, timelapse: !!props.timelapse,
        laserOn: !!props.laser, laserTest: !!props.laserTest, probePairing: !!props.probePairing, probeLaser: !!props.probeLaser,
        stateName: props.stateName, trail: props.trail && !!wp && Number(wp[2]) <= 0.05,
      });
    } else if (!live) {
      lastDeviceTool = null;
    }
    if (liveAtc) {
      atcBlend = tc.active ? Math.min(1, atcBlend + dt * 2.8) : Math.max(0, atcBlend - dt * 2.2);
      if (atcBlend <= 0) { liveAtc = false; shownTool = Number.NaN; shownLaser = null; }
    }
    const S = live && !demoOn
      ? (liveAtc ? Object.assign(blendS, real, {
          x: (real.x ?? 0) + ((sim.x ?? 0) - (real.x ?? 0)) * atcBlend,
          y: (real.y ?? 0) + ((sim.y ?? 0) - (real.y ?? 0)) * atcBlend,
          z: (real.z ?? 0) + ((sim.z ?? 0) - (real.z ?? 0)) * atcBlend,
          trail: real.trail && atcBlend < 0.2,
        }) : real)
      : sim;
    S.door = props.door ? 1 : 0;
    S.lid = props.lid == null ? undefined : clamp(props.lid, 0, 1);
    if (S === sim) {
      sim.trail = props.trail && (sim.z ?? 0) - offSim.G54.z <= 0.02;
      sim.probePairing = !!props.probePairing; sim.probeLaser = !!props.probeLaser;
      // 装在主轴上的无线探针测尖碰到任何面（台面 / 刀盒座）= 触发，探针 LED 变绿
      sim.probeTriggered = M.tool === -3 && M.tip.y <= M.fx.surfaceHeightAt(M.tip.x, M.tip.z - M.groups.y.position.z) + 0.35;
    }
    if (!live && now - snapT > 120) { snapT = now; emit("offline", offSim.snapshot()); }
    M.update(dt, S);

    /* 坐标标记 */
    const shown = M.cur;
    const mvX = Math.abs((S.x ?? 0) - shown.x) > 0.08, mvY = Math.abs((S.y ?? 0) - shown.y) > 0.08, mvZ = Math.abs((S.z ?? 0) - shown.z) > 0.08;
    moving.x.opacity = mvX ? 1 : 0.72; moving.y.opacity = mvY ? 1 : 0.72; moving.z.opacity = mvZ ? 1 : 0.72;
    const off = offSim.G54;
    const ox = S === real && wp ? lim(props.x, x0, x1) - Number(wp[0]) : off.x, oy = S === real && wp ? lim(props.y, y0, y1) - Number(wp[1]) : off.y;
    wo.position.set(ox - MC.xOff, yTop, A.spindle[2] - (oy - MC.yPose));
    cross.position.set(tip.x, yTop, tip.z - tab.position.z);
    tipMark.position.copy(tip);
    const dropH = tip.y - MC.tableTopY;
    drop.visible = props.axes && dropH > 1; drop.scale.y = Math.max(dropH, 1); drop.position.set(tip.x, MC.tableTopY + dropH / 2, tip.z);
    reachGroup.visible = wo.visible = props.axes; origin.visible = props.axes; tipMark.visible = props.axes;
    M.trail.line.visible = props.trail;

    /* 视角预设过渡；跟随刀尖 = 只在刀尖快出画面时才把镜头挪过去（平时模型稳稳居中） */
    if (tween) {
      tween.t = Math.min(1, tween.t + dt * 1.8); const e = 1 - Math.pow(1 - tween.t, 3);
      camera.position.lerpVectors(tween.from, tween.to, e); orb.target.lerpVectors(tween.tFrom, tween.tTo, e);
      if (tween.top) M.setTopVisible(false);
      if (tween.t >= 1) { M.setTopVisible(!tween.top); tween = null; }
    } else if (props.follow && !demoOn) {
      v3.copy(tip).project(camera);
      if (Math.abs(v3.x) > 0.6 || Math.abs(v3.y) > 0.62) {
        v2.copy(tip).setY(tip.y + 12).sub(orb.target).multiplyScalar(Math.min(1, dt * 2.5));
        camera.position.add(v2); orb.target.add(v2);
      }
    }
    orb.update();
    const cy = clamp(orb.target.y, 0, 560); const dx = clamp(orb.target.x, -700, 700) - orb.target.x; const dz = clamp(orb.target.z, -600, 600) - orb.target.z;
    if (dx || dz || cy !== orb.target.y) { camera.position.x += dx; camera.position.z += dz; camera.position.y += cy - orb.target.y; orb.target.x += dx; orb.target.z += dz; orb.target.y = cy; }

    /* 文字标签保持屏幕尺寸：缩放模型时不会跟着放大糊住画面 */
    const lf = clamp(1600 / labelDist, 0.6, 1); const dT = Math.max(1, camera.position.distanceTo(orb.target));
    for (const s of labels) {
      const b = s.userData.base as { x: number; y: number };
      s.getWorldPosition(v2);
      const f = lf * clamp(camera.position.distanceTo(v2) / dT, 0.5, 1.6);
      s.scale.set(b.x * f, b.y * f, 1);
    }

    /* 渲染：帧时间持续超标就关掉辉光（后期只剩色调映射），再吃力也不改变画面结构 */
    emaDt = emaDt * 0.94 + dt * 1000 * 0.06; warm += dt;
    if (post && warm > 5 && emaDt > 40) post.params.enabled = false;
    if (post) post.render(scene, camera);
    else { r.setClearColor(0x000000, 0); r.clear(); r.render(scene, camera); }
    const lidAttr = M.lidProgress.toFixed(2);
    if (lidAttr !== lastLidAttr) { el.dataset.lidProgress = lidAttr; lastLidAttr = lidAttr; }
    if (!still) { const a = now * 0.001; sweepA.rotation.z = a * 0.42; sweepB.rotation.z = Math.PI - a * 0.31; }

    drawGizmo();
    /* 坐标读数固定在工具条下方右侧：不跟着刀尖跑，不会盖住工件、刀路和主轴下面的刀具 */
    const tagEl = tag.value;
    if (tagEl) {
      tagEl.hidden = !props.axes;
      if (props.axes) {
        const text = `X ${shown.x.toFixed(3)}  Y ${shown.y.toFixed(3)}  Z ${shown.z.toFixed(3)}`;
        if (tagEl.textContent !== text) tagEl.textContent = text;
      }
    }
  };
  raf = requestAnimationFrame(frame);

  const disposeAll = (root: THREE.Object3D) => root.traverse((o) => {
    const m = o as THREE.Mesh;
    if (m.geometry) m.geometry.dispose();
    const mat = m.material as THREE.Material | THREE.Material[] | undefined;
    if (Array.isArray(mat)) mat.forEach((x) => x.dispose()); else if (mat) {
      const mapped = mat as THREE.SpriteMaterial;
      if (mapped.map) mapped.map.dispose();
      mat.dispose();
    }
  });
  disposeScene = () => {
    scene.environment?.dispose();
    for (const m of M.mat._list as THREE.Material[]) { const mm = m as THREE.MeshStandardMaterial; mm.map?.dispose(); mm.roughnessMap?.dispose(); m.dispose(); }
    disposeAll(scene);
  };
}

onMounted(() => { void init(); });
onBeforeUnmount(() => {
  disposed = true;
  startToolVisual = null;
  cancelAnimationFrame(raf);
  resizeObserver?.disconnect();
  controls?.dispose();
  post?.dispose();
  post = null;
  disposeScene?.();
  if (renderer) { renderer.dispose(); renderer.domElement.remove(); renderer = null; }
});

watch(() => props.view, (value) => { const name = String(value || "").split("#")[0]; if (name) api?.setView(name); });
watch(() => props.clearSeq, () => api?.clearTrail());
/* 关掉「跟随刀尖」时镜头已经偏了：立刻回到预设视角，模型归位 */
watch(() => props.follow, (on) => { if (!on) api?.reset(); });
/* 工具条 / 图例高度变了（换行、窄屏隐藏）：取景与居中跟着重算 */
watch([() => props.padTop, () => props.padBottom], () => api?.reframe());
/* 外壳与浮动标注：模型建好后随设置变 */
watch(() => props.shell, (mode) => machine?.setShell(mode));
watch(() => props.labels, (on) => machine?.fx.setLabels(on));

defineExpose({
  setView: (name: string) => api?.setView(name),
  reset: () => api?.reset(),
  clearTrail: () => api?.clearTrail(),
  /** 离线预览：在模型机床里运行一段 G 代码，返回同步产生的应答文本（模型未就绪返回 null；纯异步运动可返回空串，应答随后经 term 事件推送） */
  runOffline: (text: string): string | null => {
    if (!offline) return null;
    const out = offline.run(text);
    offlineUsed.value = true;
    return out;
  },
  /** 无线探针配对成功：座里的探针慢闪 5 下绿灯 */
  probePaired: () => machine?.fx.probePaired(),
  /** 换刀视觉联动：按真实座标取放刀并驱动台面进出与刀盒开合 */
  playToolChange: (target: number) => startToolVisual?.(target),
});
</script>

<template>
  <div ref="host" class="cnc3d" :class="{ off: !connected && !offlineUsed }">
    <canvas ref="gizmoEl" class="cnc3d-gizmo" width="104" height="104" aria-hidden="true"></canvas>
    <div ref="tag" class="cnc3d-tag" :style="{ top: `${Math.max(8, padTop - 6)}px` }" hidden></div>
    <div v-if="loading >= 0" class="cnc3d-load" role="status">
      <span class="cnc3d-spin"></span>
      <span>正在加载机床模型{{ loading < 1 ? ` ${Math.round(loading * 100)}%` : "…" }}</span>
    </div>
    <div v-if="failed" class="cnc3d-fallback">
      <CncModel :x="x" :y="y" :z="z" :a="a" :busy="null" frame="tool" />
      <p>{{ failText }}，已切换为示意模型。</p>
    </div>
  </div>
</template>

<style scoped>
.cnc3d { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.cnc3d :deep(.cnc3d-cv) { position: absolute; inset: 0; width: 100% !important; height: 100% !important; display: block; touch-action: none; }
.cnc3d.off :deep(.cnc3d-cv) { filter: grayscale(.5) brightness(.72); }
.cnc3d-tag { position: absolute; right: 12px; z-index: 3; pointer-events: none; max-width: calc(100% - 24px); padding: 3px 8px; border-radius: 6px; background: rgba(11, 12, 15, .82); border: 1px solid rgba(53, 214, 255, .35); color: #35d6ff; font: 600 11.5px var(--mono); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cnc3d-gizmo { position: absolute; right: 12px; top: 124px; z-index: 3; width: 104px; height: 104px; pointer-events: none; }
.cnc3d-load { position: absolute; inset: 0; z-index: 4; display: flex; align-items: center; justify-content: center; gap: 10px; color: var(--text-2); font-size: 12.5px; pointer-events: none; }
.cnc3d-spin { width: 16px; height: 16px; border-radius: 50%; border: 2px solid rgba(53, 214, 255, .25); border-top-color: #35d6ff; animation: cnc3d-rot .9s linear infinite; }
@keyframes cnc3d-rot { to { transform: rotate(360deg); } }
.cnc3d-fallback { position: absolute; inset: 0; display: grid; place-items: center; align-content: center; gap: 8px; padding: 16px; }
.cnc3d-fallback p { margin: 0; color: var(--text-3); font-size: 12px; text-align: center; }
</style>
