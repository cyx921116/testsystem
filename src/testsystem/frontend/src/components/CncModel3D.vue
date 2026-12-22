<script setup lang="ts">
/** 手动页 3D 机床模型（WebGL / three.js）：Makera A1S ATC 实机外观——银白悬臂 C 型机架、蓝色半透明罩
 *  （前门顶铰链可开启）、暗蓝主轴滑块（LED 灯带）、两根 X 导柱、拖链与吸尘管、随工作台运动的
 *  TOOLLOCKER 12+1 刀库、黑色 T 槽台面与装夹的示意工件。
 *
 * 建模方式：全部用代码生成，不依赖外部模型文件——旋转成型（主轴鼻、夹头螺母）、带倒角的挤出件
 *  （机架、端板、T 槽型材、拖链节）、程序化贴图（木纹、滚花、螺旋刃纹、波纹管、格栅）、PBR 材质 +
 *  程序化柔光箱环境光照 + 柔和阴影；渲染走「MSAA 渲染目标 → GTAO 环境光遮蔽 → 输出」后期链，
 *  机器吃力（帧时间超标）时自动降级到直接渲染。
 *
 * 运动学与坐标系（机床行业标准：右手笛卡尔，Z 沿主轴、+Z 远离工件；+X 为操作者面向机床时的右侧；
 * +Y 由右手定则指向机内。编程坐标是“刀具相对工件”，所以 A1S 上 X/Z 动的是刀架、Y 动的是工作台：
 * +Y = 工作台向操作者前进）：
 *  · X：刀架沿导柱左右（car.position.x = X）；Z：主轴滑块升降（zb.position.y = Z）；
 *  · Y：工作台前后（tab.position.z = 台面基准 + Y）——回零位 Y0 是工作台最靠前（伸出门外）的位置，
 *    负向是工作台退回机内；固件换刀点 Y≈−6.5、ATC 间隙位 −65 与此一致；
 *  · 机床原点（回零位刀尖）固定在机床空间：右上后角 + Z 顶；行程域坐标为负，按软限位夹紧
 *    （X −302~0 · Y −212~0 · Z −121~0）；
 *  · 台面 300×200 可达范围矩形随工作台移动，后 60 mm 为刀库区；G54 三角架挂在工件原点随工作台移动。
 *
 * 刀路与联动：模型按设备坐标实时跟随；工件 Z ≤ 0（在工件零平面以下）的移动记成刀路画在台面坐标系里，
 * 机器跑程序时走出来的轨迹就是实际刀路。demo 只在模型里走一段示例刀路（不下发设备），用来看效果。
 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { GTAOPass } from "three/addons/postprocessing/GTAOPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { LineSegments2 } from "three/addons/lines/LineSegments2.js";
import { LineSegmentsGeometry } from "three/addons/lines/LineSegmentsGeometry.js";
import { LineMaterial } from "three/addons/lines/LineMaterial.js";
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
  fan?: boolean | null;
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
}>(), {
  wpos: null, rpm: 0, tool: -1, light: null, fan: null, laser: false,
  shell: "glass", axes: true, trail: true, follow: false, connected: true, view: "iso", clearSeq: 0,
  demo: false, padTop: 0, padBottom: 0,
});

const host = ref<HTMLDivElement | null>(null);
const tag = ref<HTMLDivElement | null>(null);
const failed = ref(false);

/* ---------- 场景常量（mm）---------- */
const ZX = 150;        // X=0 时刀尖 / 刀架的世界 x（可达范围右缘）
const TIP0 = 247;      // Z=0 时刀尖的世界高度：Z −121 正好到台面（125.7）
const TZ = 62;         // 主轴所在的世界 z：工作台回零（Y0）时伸出前门约 65 mm
const TABC = TZ + 100; // 工作台组在 Y=0 的世界 z：台面可达范围 u∈[−100,100] ↔ Y∈[0,−200]
const LIMIT = { x: 302, y: 212, z: 121 };
const RACK_X = (k: number) => -156 + 24 * k;
const RACK_U = -93.5;  // 刀位在工作台局部深度：Y=−6.5 时在主轴正下方
const ROD_Y = 373;
const DOOR_Y = 225 - (TABC + 131); // 台面前缘越过门面（z=225）的 Y：大于它门必须打开
/** 示意工件（装夹在台面左前）：机床坐标里刀尖落在工件左前上角时的 X/Y/Z，也是演示刀路的工件坐标原点
 *  （台面局部 x 与世界 x 相同，刀尖世界 x = ZX + X，所以 X 范围是 [−260, −150]） */
const STOCK = { x: -260, y: -160, z: -110, w: 110, d: 70 } as const;

type AddOpt = { cast?: boolean; recv?: boolean };
type Vec3 = [number, number, number];

function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}
/** 机床坐标按软限位夹紧到 [−行程, 0]（与真机一致）；非法值回 0 */
function lim(v: number, limit: number): number {
  return Number.isFinite(v) ? clamp(v, -limit, 0) : 0;
}
function canvasCtx(c: HTMLCanvasElement): CanvasRenderingContext2D {
  const g = c.getContext("2d");
  if (!g) throw new Error("canvas 2d 不可用");
  return g;
}
function setLetterSpacing(g: CanvasRenderingContext2D, value: string): void {
  (g as unknown as { letterSpacing: string }).letterSpacing = value;
}
function roundRect(g: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number): void {
  g.beginPath(); g.moveTo(x + r, y);
  g.arcTo(x + w, y, x + w, y + h, r); g.arcTo(x + w, y + h, x, y + h, r); g.arcTo(x, y + h, x, y, r); g.arcTo(x, y, x + w, y, r);
  g.closePath();
}

/** 演示刀路（工件坐标：原点在工件左前上角，+Y 向机内，z 为工件顶面以上高度）：外轮廓 → 内轮廓 → 圆 */
interface DemoSeg { a: Vec3; b: Vec3; cut: boolean; len: number }
function buildDemo(): DemoSeg[] {
  const segs: DemoSeg[] = []; let cur: Vec3 = [6, 6, 8];
  const to = (p: Vec3, cut: boolean) => {
    const len = Math.hypot(p[0] - cur[0], p[1] - cur[1], p[2] - cur[2]);
    if (len > 1e-6) segs.push({ a: cur, b: p, cut, len });
    cur = p;
  };
  to([6, 6, 0], true);
  ([[104, 6], [104, 64], [6, 64], [6, 6]] as [number, number][]).forEach(([wx, wy]) => to([wx, wy, 0], true));
  to([6, 6, 6], false); to([20, 20, 6], false); to([20, 20, -3], true);
  ([[90, 20], [90, 50], [20, 50], [20, 20]] as [number, number][]).forEach(([wx, wy]) => to([wx, wy, -3], true));
  to([20, 20, 6], false); to([55, 47, 6], false); to([55, 47, -5], true);
  for (let i = 1; i <= 48; i++) {
    const ang = (i / 48) * Math.PI * 2 + Math.PI / 2;
    to([55 + 12 * Math.cos(ang), 35 + 12 * Math.sin(ang), -5], true);
  }
  to([55, 35, 12], false);
  return segs;
}

let renderer: THREE.WebGLRenderer | null = null;
let controls: OrbitControls | null = null;
let raf = 0;
let resizeObserver: ResizeObserver | null = null;
let disposeScene: (() => void) | null = null;
let api: { setView: (name: string) => void; reset: () => void; clearTrail: () => void; reframe: () => void } | null = null;
let composer: EffectComposer | null = null;
let gtao: GTAOPass | null = null;

/* 视角预设：方位角、仰角、基准距离（按画幅与遮挡自动放大）、注视点 x/y/z */
const PRESETS: Record<string, number[]> = {
  iso: [-0.72, 1.1, 1600, 0, 230, 40],
  front: [0, 1.3, 1600, 0, 230, 40],
  top: [0, 0.06, 1600, 0, 205, 40],
  left: [-Math.PI / 2, 1.28, 1600, 0, 230, 40],
};

function init(): void {
  const el = host.value;
  if (!el) return;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "high-performance" });
  } catch (error) {
    console.warn("WebGL 不可用，3D 模型回退 SVG", error);
    failed.value = true;
    return;
  }
  const r = renderer;
  r.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  r.outputColorSpace = THREE.SRGBColorSpace;
  r.toneMapping = THREE.ACESFilmicToneMapping;
  r.toneMappingExposure = 1.02;
  r.shadowMap.enabled = true;
  r.shadowMap.type = THREE.VSMShadowMap;
  r.autoClear = false;
  r.setClearColor(0x000000, 0);
  r.domElement.className = "cnc3d-cv";
  r.domElement.setAttribute("aria-label", "MAKERA A1S 3D 模型：刀架沿 X 移动、主轴沿 Z 升降、工作台沿 Y 前后移动；双击回到默认视角");
  el.prepend(r.domElement);

  const scene = new THREE.Scene();
  /* 环境光：程序化柔光箱（PMREM），不依赖外部贴图 */
  const pm = new THREE.PMREMGenerator(r);
  const env = new THREE.Scene();
  const room = new THREE.Mesh(new THREE.BoxGeometry(3200, 1600, 3200), new THREE.MeshBasicMaterial({ color: 0x1a1e25, side: THREE.BackSide }));
  room.position.y = 600; env.add(room);
  const soft = (w: number, h: number, x: number, y: number, z: number, k: number) => {
    const p = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({ color: new THREE.Color().setScalar(k) }));
    p.position.set(x, y, z); p.lookAt(0, 200, 0); env.add(p);
  };
  soft(1000, 520, -520, 1250, 520, 11); soft(1500, 320, 60, 1380, -360, 6); soft(420, 1050, 940, 520, 320, 5);
  soft(320, 950, -940, 420, 220, 3.6); soft(1700, 420, 0, 300, 1450, 2.2);
  scene.environment = pm.fromScene(env, 0.02).texture;
  scene.environmentIntensity = 1.15;
  pm.dispose();
  env.traverse((o) => {
    const m = o as THREE.Mesh;
    if (m.isMesh) { m.geometry.dispose(); (m.material as THREE.Material).dispose(); }
  });

  /* 灯光：主光（投影）+ 冷色补光 + 轮廓光 + 半球环境光 + 罩内工作灯 */
  scene.add(new THREE.HemisphereLight(0xdfe7f3, 0x1a1d23, 0.55));
  const key = new THREE.DirectionalLight(0xffffff, 2.7); key.position.set(-520, 900, 760); key.castShadow = true;
  key.shadow.mapSize.set(2048, 2048);
  const sc = key.shadow.camera as THREE.OrthographicCamera;
  Object.assign(sc, { left: -560, right: 560, top: 560, bottom: -560, near: 100, far: 3200 }); sc.updateProjectionMatrix();
  key.shadow.bias = -0.0002; key.shadow.normalBias = 1.2; key.shadow.radius = 5; key.shadow.blurSamples = 14; scene.add(key);
  const fill = new THREE.DirectionalLight(0xcfe0ff, 0.75); fill.position.set(760, 480, 520); scene.add(fill);
  const rim = new THREE.DirectionalLight(0xffffff, 1.3); rim.position.set(220, 620, -990); scene.add(rim);
  const inner = new THREE.PointLight(0xe6f1ff, 90000, 900, 2); inner.position.set(-30, 330, 40); scene.add(inner);

  const camera = new THREE.PerspectiveCamera(30, 1, 10, 9000);
  const gcam = new THREE.OrthographicCamera(-1.35, 1.35, 1.35, -1.35, 0.1, 10); gcam.position.set(0, 0, 4);
  const gscene = new THREE.Scene();

  /* ---------- 程序化贴图（全部现画，不依赖外部文件；linear=true 的是凹凸贴图，不做 sRGB 解码）---------- */
  function textTex(w: number, h: number, draw: (g: CanvasRenderingContext2D, w: number, h: number) => void, linear = false): THREE.CanvasTexture {
    const c = document.createElement("canvas"); c.width = w; c.height = h;
    draw(canvasCtx(c), w, h);
    const t = new THREE.CanvasTexture(c); t.colorSpace = linear ? THREE.NoColorSpace : THREE.SRGBColorSpace; t.anisotropy = 4; return t;
  }
  const tex = (t: THREE.CanvasTexture, ru: number, rv: number): THREE.CanvasTexture => {
    t.wrapS = t.wrapT = THREE.RepeatWrapping; t.repeat.set(ru, rv); return t;
  };
  /* 木纹：沿 X 的深色波纹年轮 + 细噪点（挤出件 UV 以 mm 为单位，一块贴图铺 90 mm） */
  const woodTex = tex(textTex(512, 512, (g, w, h) => {
    g.fillStyle = "#c49566"; g.fillRect(0, 0, w, h);
    for (let i = 0; i < 58; i++) {
      const y0 = (i / 58) * h + Math.random() * 6, amp = 2 + Math.random() * 7, k = 1 + Math.random() * 2.5, ph = Math.random() * 6.28;
      g.strokeStyle = `rgba(${(96 + Math.random() * 40) | 0},${(56 + Math.random() * 26) | 0},${(24 + Math.random() * 16) | 0},${(0.1 + Math.random() * 0.24).toFixed(3)})`;
      g.lineWidth = 0.8 + Math.random() * 2.2; g.beginPath();
      for (let x = 0; x <= w; x += 6) { const y = y0 + Math.sin((x / w) * Math.PI * 2 * k + ph) * amp; if (x) g.lineTo(x, y); else g.moveTo(x, y); }
      g.stroke();
    }
    for (let i = 0; i < 2400; i++) { g.fillStyle = `rgba(70,40,18,${(Math.random() * 0.1).toFixed(3)})`; g.fillRect(Math.random() * w, Math.random() * h, 2, 1); }
  }), 1 / 90, 1 / 90);
  /* 滚花（凹凸）：交叉斜线 */
  const knurlTex = textTex(128, 128, (g, w, h) => {
    g.fillStyle = "#808080"; g.fillRect(0, 0, w, h); g.strokeStyle = "#3c3c3c"; g.lineWidth = 3;
    for (let i = -h; i < w + h; i += 10) { g.beginPath(); g.moveTo(i, 0); g.lineTo(i + h, h); g.stroke(); g.beginPath(); g.moveTo(i, h); g.lineTo(i + h, 0); g.stroke(); }
  }, true);
  /* 吸尘管波纹（凹凸）：一圈圈凸筋 */
  const ribTex = tex(textTex(64, 8, (g, w, h) => {
    g.fillStyle = "#8a8a8a"; g.fillRect(0, 0, w, h); g.fillStyle = "#2e2e2e"; g.fillRect(0, 0, 22, h); g.fillStyle = "#e6e6e6"; g.fillRect(28, 0, 12, h);
  }, true), 34, 1);
  /* 立铣刀刃部：三条斜向亮刃（贴在圆柱面上，刀具旋转时纹路跟着走） */
  const fluteTex = tex(textTex(256, 128, (g, w, h) => {
    g.fillStyle = "#353a42"; g.fillRect(0, 0, w, h);
    g.fillStyle = "#e6ebf2";
    for (let k = -1; k <= 3; k++) { const x0 = k * (w / 3); g.beginPath(); g.moveTo(x0, 0); g.lineTo(x0 + 16, 0); g.lineTo(x0 + 68, h); g.lineTo(x0 + 52, h); g.closePath(); g.fill(); }
    g.fillStyle = "rgba(120,128,140,.55)";
    for (let k = -1; k <= 3; k++) { const x0 = k * (w / 3); g.beginPath(); g.moveTo(x0 + 16, 0); g.lineTo(x0 + 21, 0); g.lineTo(x0 + 73, h); g.lineTo(x0 + 68, h); g.closePath(); g.fill(); }
  }), 1, 1);
  /* 通风格栅（带透明通道的贴花） */
  const grilleTex = textTex(256, 128, (g) => {
    g.clearRect(0, 0, 256, 128); g.fillStyle = "rgba(8,10,14,.92)";
    for (let row = 0; row < 4; row++) for (let col = 0; col < 8; col++) { roundRect(g, 8 + col * 31, 12 + row * 29, 24, 15, 7); g.fill(); }
  });

  /* ---------- 材质（PBR：金属度 / 粗糙度 / 清漆层，配合环境贴图出反射）---------- */
  const MAT = {
    shell: new THREE.MeshPhysicalMaterial({ color: 0xe3e6ea, metalness: 0.1, roughness: 0.4, clearcoat: 0.6, clearcoatRoughness: 0.25 }),
    inner: new THREE.MeshStandardMaterial({ color: 0xc3c8cf, metalness: 0.3, roughness: 0.5 }),
    dark: new THREE.MeshStandardMaterial({ color: 0x171a1f, metalness: 0.6, roughness: 0.38 }),
    trim: new THREE.MeshStandardMaterial({ color: 0x0b1017, metalness: 0.7, roughness: 0.3 }),
    slate: new THREE.MeshPhysicalMaterial({ color: 0x33549a, metalness: 0.55, roughness: 0.36, clearcoat: 0.65, clearcoatRoughness: 0.22 }),
    slateDark: new THREE.MeshPhysicalMaterial({ color: 0x223a6c, metalness: 0.6, roughness: 0.42, clearcoat: 0.5, clearcoatRoughness: 0.28 }),
    steel: new THREE.MeshStandardMaterial({ color: 0xd9dde3, metalness: 1, roughness: 0.14 }),
    bright: new THREE.MeshStandardMaterial({ color: 0xf3f5f8, metalness: 0.35, roughness: 0.28, emissive: 0x8a94a2, emissiveIntensity: 0.5 }),
    alu: new THREE.MeshStandardMaterial({ color: 0xb6bac1, metalness: 0.9, roughness: 0.32 }),
    table: new THREE.MeshPhysicalMaterial({ color: 0x24282e, metalness: 0.78, roughness: 0.4, clearcoat: 0.35, clearcoatRoughness: 0.3 }),
    wood: new THREE.MeshStandardMaterial({ map: woodTex, color: 0xffffff, metalness: 0.02, roughness: 0.8 }),
    black: new THREE.MeshStandardMaterial({ color: 0x17191d, metalness: 0.55, roughness: 0.5 }),
    rubber: new THREE.MeshStandardMaterial({ color: 0x0c0d0f, metalness: 0, roughness: 0.92 }),
    /* 罩子：低透明度 + 偏暗的蓝，只蒙一层淡淡的蓝雾；高光靠清漆层与环境反射。漫反射别调亮——
     * 线性值 0.06 经色调映射和 sRGB 编码后就是肉眼很显眼的蓝板 */
    glass: new THREE.MeshPhysicalMaterial({ color: 0x4f74a8, transparent: true, opacity: 0.075, roughness: 0.12, metalness: 0, clearcoat: 1, clearcoatRoughness: 0.06, side: THREE.FrontSide, depthWrite: false, envMapIntensity: 1.0 }),
    led: new THREE.MeshStandardMaterial({ color: 0x9fe9ff, emissive: 0x35d6ff, emissiveIntensity: 2.4 }),
    green: new THREE.MeshStandardMaterial({ color: 0x6ef0a8, emissive: 0x2fd674, emissiveIntensity: 2.2 }),
    carbide: new THREE.MeshStandardMaterial({ color: 0x3a3d43, metalness: 0.8, roughness: 0.3 }),
    flute: new THREE.MeshStandardMaterial({ map: fluteTex, color: 0xffffff, metalness: 0.75, roughness: 0.28 }),
    nut: new THREE.MeshStandardMaterial({ color: 0xc9ccd2, metalness: 0.95, roughness: 0.36, bumpMap: tex(knurlTex.clone(), 24, 2), bumpScale: 0.5 }),
    outline: new THREE.MeshBasicMaterial({ color: 0x05070a, side: THREE.BackSide }),
    hose: new THREE.MeshStandardMaterial({ color: 0x1a1c20, metalness: 0.3, roughness: 0.6, bumpMap: ribTex, bumpScale: 1.4 }),
    lens: new THREE.MeshStandardMaterial({ color: 0x1b3a66, metalness: 0.8, roughness: 0.1 }),
    red: new THREE.MeshStandardMaterial({ color: 0xe04b4b, metalness: 0.5, roughness: 0.4 }),
    laser: new THREE.MeshStandardMaterial({ color: 0x2a2c31, metalness: 0.7, roughness: 0.35 }),
    laserGlow: new THREE.MeshStandardMaterial({ color: 0xff6b6b, emissive: 0xff2a2a, emissiveIntensity: 2.6 }),
    rear: new THREE.MeshStandardMaterial({ color: 0x2a2f38, metalness: 0.5, roughness: 0.55 }),
  };
  const COL = { x: 0xff6b6b, y: 0x4ade80, z: 0x60a5fa, cyan: 0x35d6ff, orange: 0xff9a3c };
  const flat = (c: number, o = 0.9) => new THREE.MeshBasicMaterial({ color: c, transparent: o < 1, opacity: o, depthTest: false, depthWrite: false });
  const css = (c: number) => "#" + c.toString(16).padStart(6, "0");

  /* ---------- 几何工具 ---------- */
  const machine = new THREE.Group(); scene.add(machine);
  const add = (parent: THREE.Object3D, mesh: THREE.Mesh, x: number, y: number, z: number, o: AddOpt = {}) => {
    mesh.position.set(x, y, z); mesh.castShadow = !!o.cast; mesh.receiveShadow = o.recv !== false; parent.add(mesh); return mesh;
  };
  const box = (w: number, h: number, d: number, mat: THREE.Material, x: number, y: number, z: number, parent: THREE.Object3D = machine, o?: AddOpt) =>
    add(parent, new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat), x, y, z, o);
  const cyl = (radius: number, h: number, mat: THREE.Material, x: number, y: number, z: number, axis: "x" | "y" | "z" = "y", parent: THREE.Object3D = machine, o: AddOpt = {}, seg = 28) => {
    const m = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, h, seg), mat);
    if (axis === "x") m.rotation.z = Math.PI / 2;
    if (axis === "z") m.rotation.x = Math.PI / 2;
    return add(parent, m, x, y, z, o);
  };
  /** 六角螺栓头 */
  const hexBolt = (radius: number, h: number, x: number, y: number, z: number, axis: "x" | "y" | "z" = "y", parent: THREE.Object3D = machine) =>
    cyl(radius, h, MAT.steel, x, y, z, axis, parent, {}, 6);
  /** 旋转成型：points 为 [半径, 高度]，自下而上（外法线朝外） */
  const lathe = (points: [number, number][], mat: THREE.Material, x: number, y: number, z: number, parent: THREE.Object3D = machine, o: AddOpt = {}, seg = 48) =>
    add(parent, new THREE.Mesh(new THREE.LatheGeometry(points.map(([rr, yy]) => new THREE.Vector2(rr, yy)), seg), mat), x, y, z, o);
  function rbox(w: number, h: number, d: number, radius: number, mat: THREE.Material, x: number, y: number, z: number, parent: THREE.Object3D = machine, o: AddOpt = {}) {
    const rr = Math.min(radius, h / 2 - 0.01, w / 2 - 0.01, d / 2 - 0.01);
    const s = new THREE.Shape(); const hw = w / 2 - rr, hd = d / 2 - rr;
    s.moveTo(-hw, -hd); s.lineTo(hw, -hd); s.lineTo(hw, hd); s.lineTo(-hw, hd); s.closePath();
    const g = new THREE.ExtrudeGeometry(s, { depth: h - 2 * rr, bevelEnabled: true, bevelThickness: rr, bevelSize: rr - 0.02, bevelSegments: 3, curveSegments: 2, steps: 1 });
    g.rotateX(-Math.PI / 2); g.translate(0, rr - h / 2, 0);
    return add(parent, new THREE.Mesh(g, mat), x, y, z, o);
  }
  const OCT: [number, number][] = [[-190, 225], [190, 225], [250, 165], [250, -165], [190, -225], [-190, -225], [-250, -165], [-250, 165]];
  /** 八角截面板（底座 / 顶盖）：scale 用于做略微外凸的装饰线或内缩的密封条 */
  function octaSlab(h: number, bevel: number, mat: THREE.Material, y: number, o?: AddOpt, scale = 1, parent: THREE.Object3D = machine) {
    const s = new THREE.Shape(); const k = scale * (1 - bevel / 250);
    OCT.forEach(([x, z], i) => { if (i) s.lineTo(x * k, z * k); else s.moveTo(x * k, z * k); });
    s.closePath();
    const g = new THREE.ExtrudeGeometry(s, { depth: Math.max(0.01, h - 2 * bevel), bevelEnabled: bevel > 0, bevelThickness: bevel, bevelSize: bevel, bevelSegments: 3, steps: 1 });
    g.rotateX(-Math.PI / 2); g.translate(0, bevel, 0);
    return add(parent, new THREE.Mesh(g, mat), 0, y, 0, o);
  }
  const logoTex = (text: string, color: string, font: string, w = 1024, h = 96, spacing = "8px") => textTex(w, h, (g) => {
    g.fillStyle = color; g.font = font; g.textAlign = "center"; g.textBaseline = "middle"; setLetterSpacing(g, spacing); g.fillText(text, w / 2, h / 2 + 2);
  });
  const decal = (t: THREE.Texture, w: number, h: number, x: number, y: number, z: number, ry = 0, parent: THREE.Object3D = machine) => {
    const m = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({ map: t, transparent: true, depthWrite: false, polygonOffset: true, polygonOffsetFactor: -2 }));
    m.position.set(x, y, z); m.rotation.y = ry; m.renderOrder = 5; parent.add(m); return m;
  };
  /* 画面里不随缩放变大的文字标签（每帧按相机距离补回屏幕尺寸；track=false 的留给正交小相机） */
  const labels: THREE.Sprite[] = [];
  function label(text: string, color = "#eaf6ff", k = 0.5, track = true): THREE.Sprite {
    const c = document.createElement("canvas");
    const font = '600 34px "Segoe UI","Microsoft YaHei UI",sans-serif';
    const g0 = canvasCtx(c); g0.font = font;
    const w = Math.ceil(g0.measureText(text).width) + 24; c.width = w; c.height = 52;
    const g = canvasCtx(c); g.font = font; g.textAlign = "center"; g.textBaseline = "middle";
    g.lineWidth = 7; g.strokeStyle = "rgba(6,8,12,.85)"; g.strokeText(text, w / 2, 27); g.fillStyle = color; g.fillText(text, w / 2, 27);
    const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace;
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: t, transparent: true, depthTest: false, depthWrite: false }));
    s.scale.set(w * k, 52 * k, 1); s.renderOrder = 40;
    if (track) { s.userData.base = { x: w * k, y: 52 * k }; labels.push(s); }
    return s;
  }
  const bar = (p1: Vec3, p2: Vec3, t: number, mat: THREE.Material, parent: THREE.Object3D = machine) => {
    const a = new THREE.Vector3(...p1), b = new THREE.Vector3(...p2); const len = a.distanceTo(b);
    const m = new THREE.Mesh(new THREE.BoxGeometry(t, len, t), mat);
    m.position.copy(a).add(b).multiplyScalar(0.5);
    m.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), b.clone().sub(a).normalize()); parent.add(m); return m;
  };
  const line = (pts: Vec3[], mat: THREE.Material, parent: THREE.Object3D = machine, closed = false): THREE.Line => {
    const v = pts.map((p) => new THREE.Vector3(...p)); if (closed) v.push(v[0].clone());
    const g = new THREE.BufferGeometry().setFromPoints(v);
    const l = new THREE.Line(g, mat); l.renderOrder = 30; parent.add(l); return l;
  };

  /* 地面：柔和光晕 + 接收阴影的透明平面 */
  const glow = new THREE.Mesh(new THREE.PlaneGeometry(2400, 2400), new THREE.MeshBasicMaterial({
    map: textTex(512, 512, (g) => {
      const rg = g.createRadialGradient(256, 256, 20, 256, 256, 256);
      rg.addColorStop(0, "rgba(96,108,128,.55)"); rg.addColorStop(0.5, "rgba(52,58,70,.22)"); rg.addColorStop(1, "rgba(11,12,15,0)");
      g.fillStyle = rg; g.fillRect(0, 0, 512, 512);
    }), transparent: true, depthWrite: false,
  }));
  glow.rotation.x = -Math.PI / 2; glow.position.y = 0.3; scene.add(glow);
  const shadowPlane = new THREE.Mesh(new THREE.PlaneGeometry(2600, 2600), new THREE.ShadowMaterial({ opacity: 0.42 }));
  shadowPlane.rotation.x = -Math.PI / 2; shadowPlane.position.y = 0.6; shadowPlane.receiveShadow = true; scene.add(shadowPlane);

  /* 底座：八角台 + 橡胶脚 + 装饰线 + 暗色床身 + Y 轴导轨/丝杠/电机 + 前脸铭牌与指示灯 */
  octaSlab(54, 4, MAT.shell, 8, { cast: true });
  octaSlab(2, 0, MAT.dark, 50, {}, 1.004);
  [[-200, 172], [200, 172], [-200, -172], [200, -172]].forEach(([x, z]) => cyl(12, 8, MAT.rubber, x, 4, z, "y", machine, {}, 20));
  rbox(420, 3, 300, 1.5, MAT.dark, 0, 63.2, 60);
  box(10, 9, 440, MAT.steel, -130, 68, 20); box(10, 9, 440, MAT.steel, 130, 68, 20);
  cyl(6, 440, new THREE.MeshStandardMaterial({ color: 0xcfd3d9, metalness: 1, roughness: 0.3, bumpMap: tex(knurlTex.clone(), 70, 1), bumpScale: 0.35 }), 0, 69, 20, "z", machine, {}, 24);
  cyl(18, 42, MAT.black, 0, 74, -176, "z", machine, { cast: true }, 28); cyl(20, 3, MAT.alu, 0, 74, -198, "z"); cyl(9, 12, MAT.alu, 0, 74, -150, "z");
  decal(logoTex("MAKERA", "#262a31", '800 58px "Segoe UI",Arial,sans-serif', 512, 96, "7px"), 110, 20.6, 0, 35, 225.7);
  box(4, 4, 1.2, MAT.green, 176, 36, 225.8);
  cyl(6, 1.6, MAT.trim, 158, 35, 225.9, "z", machine, {}, 24);

  /* 右后立柱（悬臂 C 型机架的支撑）+ 侧面通风格栅 */
  {
    const s = new THREE.Shape();
    ([[225, 62], [186, 62], [186, 440], [192, 460], [225, 460]] as [number, number][]).forEach(([u, v], i) => { if (i) s.lineTo(u, v); else s.moveTo(u, v); });
    s.closePath();
    const g = new THREE.ExtrudeGeometry(s, { depth: 92, bevelEnabled: true, bevelThickness: 2, bevelSize: 2, bevelSegments: 2, steps: 1 }); g.rotateY(Math.PI / 2);
    const m = new THREE.Mesh(g, MAT.shell); m.position.x = 150; m.castShadow = true; m.receiveShadow = true; machine.add(m);
    box(2, 70, 26, MAT.inner, 244.6, 250, -206);
    decal(grilleTex, 58, 29, 244.5, 340, -206, Math.PI / 2);
  }

  /* 机头：后墙 / 后部机箱 / 顶盖（密封条、铭牌、电源键、灯带、摄像头）/ 端板 / 前饰条 / 风扇 */
  const rearHead = box(496, 210, 12, MAT.shell, 0, 355, -219);
  box(476, 190, 4, MAT.inner, 0, 157, -207);
  box(470, 150, 96, MAT.rear, 0, 372, -136, machine, { cast: true });
  /* 顶盖组：俯视时整组隐藏（连同密封条、铭牌、电源键、螺栓）——否则暗色密封条会盖住整台机床。
   *  顶盖不投影，罩内始终被主光照到，看得清里面的结构 */
  const lidGroup = new THREE.Group(); machine.add(lidGroup);
  octaSlab(24, 4, MAT.shell, 460, {}, 1, lidGroup);
  octaSlab(3, 0, MAT.trim, 457, {}, 0.985, lidGroup);
  decal(logoTex("MAKERA  A1S", "rgba(38,42,49,.78)", '700 56px "Segoe UI",Arial,sans-serif'), 150, 14, 0, 484.6, 60, 0, lidGroup).rotation.x = -Math.PI / 2;
  cyl(17, 1.6, MAT.trim, -150, 484.6, 120, "y", lidGroup); cyl(13, 1.8, MAT.dark, -150, 484.9, 120, "y", lidGroup);
  add(lidGroup, new THREE.Mesh(new THREE.TorusGeometry(14.6, 0.9, 8, 48), MAT.led), -150, 485.2, 120).rotation.x = -Math.PI / 2;
  [[-120, 40], [120, 40], [-120, -100], [120, -100]].forEach(([x, z]) => hexBolt(2.6, 1.2, x, 484.6, z, "y", lidGroup));
  box(12, 160, 222, MAT.shell, -244, ROD_Y, -78); box(12, 160, 222, MAT.shell, 244, ROD_Y, -78);
  [-244, 244].forEach((x) => [[ROD_Y - 62, -170], [ROD_Y + 62, -170], [ROD_Y - 62, 14], [ROD_Y + 62, 14]].forEach(([y, z]) => hexBolt(3, 1.4, x + (x > 0 ? 6.2 : -6.2), y, z, "x")));
  box(400, 26, 12, MAT.dark, 0, 271, 214);
  decal(logoTex("MAKERA    A1S", "#f3f5f8", '700 56px "Segoe UI",Arial,sans-serif'), 190, 17.8, 0, 271, 220.2);
  box(3.5, 3.5, 1.2, MAT.green, 186, 271, 220.8);
  box(360, 2, 5, MAT.led, 0, 457.6, 196);
  const fan = new THREE.Group(); fan.position.set(200, 400, -87.6); machine.add(fan);
  add(fan, new THREE.Mesh(new THREE.CylinderGeometry(34, 34, 2, 36), MAT.dark), 0, 0, 0).rotation.x = Math.PI / 2;
  [12, 22, 31].forEach((radius) => add(fan, new THREE.Mesh(new THREE.TorusGeometry(radius, 1.1, 8, 40), MAT.trim), 0, 0, 1.6));
  add(fan, new THREE.Mesh(new THREE.CylinderGeometry(6, 6, 5, 16), MAT.trim), 0, 0, 2.5).rotation.x = Math.PI / 2;
  cyl(11, 10, MAT.dark, 0, 452, 150, "y"); cyl(6, 2, MAT.lens, 0, 446.6, 150, "y");

  /* X 轴：导柱 + 丝杠 + 两端支撑座（带螺栓）+ 滑座（主轴面在 TZ） */
  cyl(11, 476, MAT.steel, 0, ROD_Y - 38, TZ - 44, "x"); cyl(11, 476, MAT.steel, 0, ROD_Y + 38, TZ - 44, "x"); cyl(5.5, 476, MAT.steel, 0, ROD_Y, TZ - 32, "x");
  [-220, 220].forEach((x) => {
    rbox(40, 40, 40, 3, MAT.alu, x, ROD_Y, TZ - 32, machine, { cast: true });
    [[-12, -12], [12, -12], [-12, 12], [12, 12]].forEach(([dy, dz]) => hexBolt(2.4, 1.2, x + dz, ROD_Y + dy, TZ - 32 + 20.2, "z"));
  });
  const car = new THREE.Group(); machine.add(car);
  rbox(150, 130, 10, 2.5, MAT.dark, ZX, ROD_Y, TZ - 36, car, { cast: true });
  [[-50, -38], [50, -38], [-50, 38], [50, 38]].forEach(([dx, dy]) => rbox(30, 24, 22, 2, MAT.alu, ZX + dx, ROD_Y + dy, TZ - 44, car));

  /* Z 轴滑块 + 主轴 + 刀具（刀尖在 TIP0，露出夹头螺母 31 mm） */
  const zb = new THREE.Group(); machine.add(zb);
  rbox(120, 138, 64, 5, MAT.slate, ZX, ROD_Y + 7, TZ, zb, { cast: true });
  rbox(104, 122, 2.4, 4, MAT.slateDark, ZX, ROD_Y + 7, TZ + 32.2, zb);
  cyl(4, 150, MAT.steel, ZX - 63, ROD_Y, TZ + 16, "y", zb); cyl(4, 150, MAT.steel, ZX + 63, ROD_Y, TZ + 16, "y", zb);
  box(2.4, 112, 1, MAT.led, ZX - 44, ROD_Y + 7, TZ + 33.6, zb);
  [[-46, -55], [46, -55], [-46, 55], [46, 55]].forEach(([dx, dy]) => hexBolt(2.6, 1.2, ZX + dx, ROD_Y + 7 + dy, TZ + 33.7, "z", zb));
  decal(textTex(160, 420, (g) => {
    g.fillStyle = "#e2e8f2"; g.font = '700 40px "Segoe UI",Arial,sans-serif'; g.textAlign = "left"; g.textBaseline = "middle";
    g.save(); g.translate(44, 400); g.rotate(-Math.PI / 2); g.fillText("MAKERA   A1S", 0, 0); g.restore();
    g.fillStyle = "#9fb0cc"; g.font = '600 20px "Segoe UI",Arial,sans-serif';
    g.save(); g.translate(112, 400); g.rotate(-Math.PI / 2); g.fillText("POWERCORE 600   ·   24,000 RPM", 0, 0); g.restore();
  }), 50, 131, ZX + 2, ROD_Y + 7, TZ + 33.7, 0, zb);
  /* 主轴鼻（旋转成型的钢制锥面）+ 滚花夹头螺母 */
  lathe([[11.5, 292], [13.5, 294.5], [17, 301], [17, 313], [0, 313]], MAT.steel, ZX, 0, TZ, zb, { cast: true });
  lathe([[8.4, 278], [10.5, 279.5], [10.5, 291], [0, 291]], MAT.nut, ZX, 0, TZ, zb, { cast: true });
  /* 立铣刀（尖朝下竖直装在主轴下）：亮钢刀柄 + 三条螺旋刃 + 底刃，外加一圈反向描边，暗背景里也有清晰轮廓 */
  const tool = new THREE.Group(); tool.position.set(ZX, TIP0, TZ); zb.add(tool);
  add(tool, new THREE.Mesh(new THREE.CylinderGeometry(6, 6, 10, 28), MAT.bright), 0, 27, 0);
  add(tool, new THREE.Mesh(new THREE.CylinderGeometry(6, 6, 23, 28), MAT.flute), 0, 11.5, 0);
  add(tool, new THREE.Mesh(new THREE.CylinderGeometry(6.15, 6.15, 1.2, 28), MAT.bright), 0, 0.6, 0);
  add(tool, new THREE.Mesh(new THREE.CylinderGeometry(6.9, 6.9, 32.4, 28, 1, true), MAT.outline), 0, 16.2, 0).castShadow = false;
  /* 激光模块（T8888）与接触式探针（T9999） */
  const laserHead = new THREE.Group(); laserHead.position.set(ZX, TIP0, TZ); zb.add(laserHead);
  add(laserHead, new THREE.Mesh(new THREE.CylinderGeometry(9, 9, 26, 20), MAT.laser), 0, 31, 0);
  add(laserHead, new THREE.Mesh(new THREE.CylinderGeometry(5, 7, 8, 20), MAT.laser), 0, 14, 0);
  add(laserHead, new THREE.Mesh(new THREE.CylinderGeometry(3.2, 3.2, 1.6, 20), MAT.laserGlow), 0, 9.6, 0);
  const beam = add(laserHead, new THREE.Mesh(new THREE.CylinderGeometry(0.7, 1.6, 1, 8), new THREE.MeshBasicMaterial({ color: 0xff3b3b, transparent: true, opacity: 0.85 })), 0, 0, 0);
  const probeHead = new THREE.Group(); probeHead.position.set(ZX, TIP0, TZ); zb.add(probeHead);
  add(probeHead, new THREE.Mesh(new THREE.CylinderGeometry(7, 7, 38, 20), MAT.steel), 0, 32, 0);
  add(probeHead, new THREE.Mesh(new THREE.CylinderGeometry(7.2, 7.2, 3, 20), MAT.red), 0, 45, 0);
  add(probeHead, new THREE.Mesh(new THREE.CylinderGeometry(1.2, 1.2, 6, 10), MAT.steel), 0, 5, 0);
  add(probeHead, new THREE.Mesh(new THREE.SphereGeometry(2.2, 14, 10), MAT.steel), 0, 1.4, 0);

  /* 拖链（挤出带孔的链节，跟随 X）与吸尘管（波纹，跟随 X/Z） */
  const chain = new THREE.Group(); machine.add(chain); const links: THREE.Mesh[] = [];
  const linkShape = new THREE.Shape(); linkShape.moveTo(-6.5, -11); linkShape.lineTo(6.5, -11); linkShape.lineTo(6.5, 11); linkShape.lineTo(-6.5, 11); linkShape.closePath();
  const linkHole = new THREE.Path(); linkHole.absellipse(0, 0, 3.6, 7.6, 0, Math.PI * 2, true); linkShape.holes.push(linkHole);
  const linkGeo = new THREE.ExtrudeGeometry(linkShape, { depth: 9, bevelEnabled: true, bevelThickness: 0.6, bevelSize: 0.6, bevelSegments: 2, curveSegments: 10, steps: 1 });
  linkGeo.translate(0, 0, -4.5); linkGeo.rotateX(-Math.PI / 2);
  for (let i = 0; i < 22; i++) links.push(add(chain, new THREE.Mesh(linkGeo, i % 2 ? MAT.black : MAT.dark), 0, 0, 0, { cast: true }));
  let hose: THREE.Mesh | null = null; let hoseX = 1e9; let hoseZ = 1e9;

  /* 工作台（沿 Y 前后移动；Y0 最靠前）+ T 槽型材台面 + 装夹的示意工件 */
  const tab = new THREE.Group(); tab.position.z = TABC; machine.add(tab);
  rbox(390, 30, 262, 3, MAT.alu, 0, 88, 0, tab, { cast: true });
  {
    /* 5 道 T 型槽沿 X 贯穿：整条型材截面一次挤出（槽口 12、槽底 22、槽距 46） */
    const s = new THREE.Shape(); s.moveTo(-115, 103); s.lineTo(-115, 125);
    [-92, -46, 0, 46, 92].forEach((c) => ([[c - 6, 125], [c - 6, 119], [c - 11, 119], [c - 11, 113], [c + 11, 113], [c + 11, 119], [c + 6, 119], [c + 6, 125]] as [number, number][]).forEach(([u, v]) => s.lineTo(u, v)));
    s.lineTo(115, 125); s.lineTo(115, 103); s.closePath();
    const g = new THREE.ExtrudeGeometry(s, { depth: 350, bevelEnabled: false, steps: 1 }); g.rotateY(Math.PI / 2); g.translate(-175, 0, 0);
    add(tab, new THREE.Mesh(g, MAT.table), 0, 0, 0, { cast: true });
  }
  [[-175, 23], [175, 23]].forEach(([x, z]) => hexBolt(3, 1.4, x, 125.6, z, "y", tab));
  const stockCx = STOCK.x + ZX + STOCK.w / 2, stockCz = -100 - (STOCK.y + STOCK.d / 2);
  rbox(STOCK.w, 12, STOCK.d, 1.2, MAT.wood, stockCx, 131, stockCz, tab, { cast: true });
  /* 两端一样的压板（压条贴着工件顶面、外侧垫台阶块、螺栓压紧）：一眼看出是被装夹的工件 */
  [-1, 1].forEach((side) => {
    const cx = stockCx + side * (STOCK.w / 2 - 6);
    box(22, 5, 34, MAT.alu, cx, 139.5, stockCz, tab, { cast: true });
    box(22, 12, 12, MAT.dark, cx + side * 17, 131.5, stockCz, tab, { cast: true });
    cyl(3, 20, MAT.steel, cx + side * 20, 142, stockCz, "y", tab, { cast: true }, 14);
    cyl(5.5, 4, MAT.steel, cx + side * 20, 153, stockCz, "y", tab, { cast: true }, 6);
  });

  /* TOOLLOCKER 12+1 刀库：装在工作台后端（刀库区 Y −60…0），随工作台进出。
   * 13 个直立的刀柄座排成一排，刀具刀柄朝上从座顶伸出（主轴从上方抓刀）——不另立背板，从哪个角度看都是立着的刀库 */
  rbox(316, 14, 40, 2, MAT.dark, -12, 132, RACK_U, tab, { cast: true });
  decal(textTex(1024, 96, (g) => {
    g.fillStyle = "#cdd5e0"; g.font = '700 40px "Segoe UI",Arial,sans-serif'; g.textBaseline = "middle"; setLetterSpacing(g, "5px");
    g.textAlign = "left"; g.fillText("TOOLLOCKER", 28, 50); g.textAlign = "right"; g.fillText("12 + 1 ATC", 996, 50);
  }), 232, 8, -12, 132, RACK_U + 20.2, 0, tab);
  const ringGeo = new THREE.TorusGeometry(9.4, 1.7, 10, 36);
  const rackTools: THREE.Group[] = [];
  for (let k = 0; k < 13; k++) {
    const x = RACK_X(k);
    /* 刀柄座：底盘 → 立柱 → 顶部外张的夹头，夹持环是亮铝，一眼看出是竖着插刀的座 */
    lathe([[9.6, 139], [9.6, 143], [7.4, 146.5], [7.4, 175], [10.2, 179.5], [10.2, 188], [0, 188]], MAT.trim, x, 0, RACK_U, tab, { cast: true }, 30);
    add(tab, new THREE.Mesh(ringGeo, MAT.alu), x, 183.6, RACK_U, { cast: true }).rotation.x = -Math.PI / 2;
    [[-1, 0], [1, 0], [0, 1]].forEach(([dx, dz]) => box(1.6, 9, 1.6, MAT.dark, x + dx * 10.4, 183.5, RACK_U + dz * 10.4, tab));
    const g = new THREE.Group(); g.position.set(x, 0, RACK_U); tab.add(g); rackTools.push(g);
    if (k === 12) {
      /* 探针位：探针竖插在座里，红环与测尖露出座顶 */
      lathe([[7, 186], [7, 212]], MAT.steel, 0, 0, 0, g, { cast: true }, 24);
      add(g, new THREE.Mesh(new THREE.CylinderGeometry(7.3, 7.3, 3.2, 24), MAT.red), 0, 213.6, 0);
      add(g, new THREE.Mesh(new THREE.CylinderGeometry(1.3, 1.3, 8, 10), MAT.steel), 0, 219.2, 0);
      add(g, new THREE.Mesh(new THREE.SphereGeometry(2.4, 14, 10), MAT.steel), 0, 223.4, 0);
    } else {
      /* 刀具：刀柄朝上露出座顶 28 mm（亮钢，顶端倒角），切削部分藏在座里 */
      add(g, new THREE.Mesh(new THREE.CylinderGeometry(3.4, 3.4, 29, 18), MAT.bright), 0, 202.5, 0).castShadow = true;
      add(g, new THREE.Mesh(new THREE.CylinderGeometry(2.6, 3.4, 1.6, 18), MAT.steel), 0, 217.8, 0);
    }
  }

  /* ---------- 坐标标记（行业标准配色：X 红 / Y 绿 / Z 蓝）---------- */
  function axisArrow(dir: Vec3, len: number, color: number, parent: THREE.Object3D, radius = 1.3): THREE.MeshBasicMaterial[] {
    const g = new THREE.Group(); parent.add(g); const d = new THREE.Vector3(...dir).normalize();
    const m1 = flat(color), m2 = flat(color);
    const c = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, len - 14, 10), m1); c.position.y = (len - 14) / 2; g.add(c);
    const tip = new THREE.Mesh(new THREE.ConeGeometry(radius * 3.8, 14, 14), m2); tip.position.y = len - 7; g.add(tip);
    g.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), d); g.renderOrder = 31; c.renderOrder = 31; tip.renderOrder = 31;
    return [m1, m2];
  }
  /* 机床坐标系 G53：原点 = 回零位刀尖，固定在机床空间（右上后角 + Z 顶） */
  const origin = new THREE.Group(); origin.position.set(ZX, TIP0, TZ); machine.add(origin);
  const arrowX = axisArrow([1, 0, 0], 110, COL.x, origin, 1.6);
  const arrowY = axisArrow([0, 0, -1], 110, COL.y, origin, 1.6);
  const arrowZ = axisArrow([0, 1, 0], 90, COL.z, origin, 1.6);
  add(origin, new THREE.Mesh(new THREE.SphereGeometry(4, 16, 12), flat(0xffffff)), 0, 0, 0).renderOrder = 31;
  ([[116, 0, 0, "X", css(COL.x)], [0, 0, -116, "Y", css(COL.y)], [0, 98, 0, "Z", css(COL.z)]] as [number, number, number, string, string][]).forEach(([x, y, z, t, c]) => {
    const s = label(t, c, 0.5); s.position.set(x, y, z); origin.add(s);
  });
  const orgLabel = label("机床原点 G53 · 0, 0, 0", "#ffffff", 0.46); orgLabel.position.set(-96, -20, 46); origin.add(orgLabel);
  /* 行程域：从原点出发的负向范围（X −302 / Y −212 / Z −121） */
  const ext = new THREE.Group(); origin.add(ext);
  const extMat = new THREE.MeshBasicMaterial({ color: COL.cyan, transparent: true, opacity: 0.55, depthTest: false });
  bar([-LIMIT.x, 0, 0], [0, 0, 0], 1.4, extMat, ext).renderOrder = 31;
  bar([0, 0, 0], [0, 0, LIMIT.y], 1.4, extMat, ext).renderOrder = 31;
  bar([0, -LIMIT.z, 0], [0, 0, 0], 1.4, extMat, ext).renderOrder = 31;
  ([[-LIMIT.x - 34, 8, 0, "X 0 → −302"], [104, 30, LIMIT.y + 14, "Y 0 → −212"], [20, -LIMIT.z - 10, 0, "Z 0 → −121"]] as [number, number, number, string][]).forEach(([x, y, z, t]) => {
    const s = label(t, "#8fd9f5", 0.4); s.position.set(x, y, z); ext.add(s);
  });
  const dirLabel = label("+Y 工作台前进", "#bff0cf", 0.38); dirLabel.position.set(112, 4, -198); ext.add(dirLabel);

  /* 台面可达范围（随工作台）：300×200，后 60 mm 为刀库区 */
  const mk = new THREE.Group(); tab.add(mk);
  line([[-150, 125.7, -100], [150, 125.7, -100], [150, 125.7, 100], [-150, 125.7, 100]], new THREE.LineBasicMaterial({ color: COL.cyan, transparent: true, opacity: 0.85, depthTest: false }), mk, true);
  const rackLine = line([[-150, 125.7, -40], [150, 125.7, -40]], new THREE.LineDashedMaterial({ color: COL.orange, dashSize: 8, gapSize: 6, depthTest: false }), mk);
  rackLine.computeLineDistances(); rackLine.renderOrder = 30;
  const wire = line([[150, 125.7, -100], [150, TIP0, -100]], new THREE.LineBasicMaterial({ color: COL.cyan, transparent: true, opacity: 0.3, depthTest: false }), mk);
  const areaLabel = label("刀具可达范围 300 × 200（随工作台）", "#8fd9f5", 0.4); areaLabel.position.set(0, 10, 96); mk.add(areaLabel);
  const rackLbl = label("刀库区 Y −60…0", "#ffb877", 0.4); rackLbl.position.set(-120, 8, -70); mk.add(rackLbl);
  /* 工件坐标系 G54：挂在工件原点（机床坐标 − 工件坐标），随工作台移动 */
  const wo = new THREE.Group(); tab.add(wo);
  axisArrow([1, 0, 0], 24, COL.x, wo, 1.0);
  axisArrow([0, 0, -1], 24, COL.y, wo, 1.0);
  axisArrow([0, 1, 0], 28, COL.z, wo, 1.0);
  /* 标签放在原点左后侧、贴台面：刀路都在原点右前侧的工件上方，标签不挡主轴下面的刀具 */
  const wol = label("工件原点 G54", "#ffd08a", 0.42); wol.position.set(-58, 4, 12); wo.add(wol);
  /* 刀尖在台面上的投影十字 */
  const cross = new THREE.Group(); tab.add(cross);
  add(cross, new THREE.Mesh(new THREE.RingGeometry(7, 8.6, 40), flat(COL.cyan, 0.95)), 0, 0, 0).rotation.x = -Math.PI / 2;
  [[26, 1], [1, 26]].forEach(([w, h]) => add(cross, new THREE.Mesh(new THREE.PlaneGeometry(w, h), flat(COL.cyan, 0.95)), 0, 0, 0).rotation.x = -Math.PI / 2);
  cross.children.forEach((c) => { c.renderOrder = 32; });

  /* 刀路轨迹：记在台面坐标里（随工作台），画在工件零平面（G54 的 Z0，通常就是工件顶面）上方一点点，
   * 吃刀多深都看得见；加粗、不做深度测试，作为覆盖层始终可见 */
  const MAXPTS = 6000;
  const trailMat = new LineMaterial({ color: COL.cyan, linewidth: 2.6, transparent: true, opacity: 0.95, depthTest: false, depthWrite: false, toneMapped: false });
  /* 实例缓冲一次建好（整段容量），之后原位改数据、改绘制条数：不重建几何体 */
  const trailGeo = new LineSegmentsGeometry(); const trailArr = new Float32Array(MAXPTS * 3); trailGeo.setPositions(trailArr);
  const trailBuf = (trailGeo.getAttribute("instanceStart") as THREE.InterleavedBufferAttribute).data;
  const trail = new LineSegments2(trailGeo, trailMat); trail.frustumCulled = false; trail.renderOrder = 26; tab.add(trail);
  /* 线段对（prev→p）：抬刀或关掉刀路后另起一笔，不会跨空档连线 */
  let trailN = 0; let trailDirty = false; let prevPt: Vec3 | null = null;
  const clearTrail = () => { trailN = 0; trailDirty = true; prevPt = null; };
  const pushSeg = (a: Vec3, b: Vec3) => {
    if (trailN + 6 > trailArr.length) { trailArr.copyWithin(0, 1800); trailN -= 1800; }   // 满了丢最旧的 300 段
    trailArr[trailN] = a[0]; trailArr[trailN + 1] = a[1]; trailArr[trailN + 2] = a[2];
    trailArr[trailN + 3] = b[0]; trailArr[trailN + 4] = b[1]; trailArr[trailN + 5] = b[2];
    trailN += 6; trailDirty = true;
  };

  /* 刀尖标记 + 投影垂线 */
  const tipMark = add(scene, new THREE.Mesh(new THREE.SphereGeometry(3.2, 18, 14), flat(COL.cyan)), 0, 0, 0); tipMark.renderOrder = 33;
  const drop = add(scene, new THREE.Mesh(new THREE.CylinderGeometry(0.9, 0.9, 1, 8), flat(COL.cyan, 0.45)), 0, 0, 0); drop.renderOrder = 30;

  /* 半透明外罩 + 深色包边 + 可开启前门 */
  const canopy = new THREE.Group(); machine.add(canopy); const H0 = 62, HH = 398;
  const doorPivot = new THREE.Group(); doorPivot.position.set(0, H0 + HH, 225); canopy.add(doorPivot);
  OCT.forEach(([x1, z1], i) => {
    const [x2, z2] = OCT[(i + 1) % 8]; const mx = (x1 + x2) / 2, mz = (z1 + z2) / 2; const len = Math.hypot(x2 - x1, z2 - z1);
    const m = new THREE.Mesh(new THREE.PlaneGeometry(len, HH), MAT.glass); m.renderOrder = 20;
    if (i === 0) { m.position.set(0, -HH / 2, 0); doorPivot.add(m); }
    else { m.position.set(mx, H0 + HH / 2, mz); m.lookAt(mx * 2, H0 + HH / 2, mz * 2); canopy.add(m); }
    if (i === 0) { bar([-190, 0, 0], [-190, -HH, 0], 5, MAT.trim, doorPivot); bar([190, 0, 0], [190, -HH, 0], 5, MAT.trim, doorPivot); bar([-190, -HH, 0], [190, -HH, 0], 5, MAT.trim, doorPivot); }
    bar([x1, H0, z1], [x1, H0 + HH, z1], 6, MAT.trim, canopy);
    bar([x1, H0 - 1, z1], [x2, H0 - 1, z2], 6, MAT.trim, canopy);
    bar([x1, H0 + HH + 1, z1], [x2, H0 + HH + 1, z2], 6, MAT.trim, canopy);
  });
  rbox(86, 7, 6, 2.5, MAT.trim, 0, -386, 10, doorPivot);
  box(6, 6, 8, MAT.trim, -34, -386, 4.5, doorPivot); box(6, 6, 8, MAT.trim, 34, -386, 4.5, doorPivot);
  let doorAngle = 0;

  /* 导航小陀螺：X 红 / Y 绿 / Z 蓝 */
  const giz = new THREE.Group(); gscene.add(giz);
  ([[COL.x, [1, 0, 0], "X"], [COL.y, [0, 0, -1], "Y"], [COL.z, [0, 1, 0], "Z"]] as [number, Vec3, string][]).forEach(([c, d, t]) => {
    const g = new THREE.Group(); giz.add(g);
    const a = new THREE.Mesh(new THREE.CylinderGeometry(0.05, 0.05, 0.7, 10), new THREE.MeshBasicMaterial({ color: c })); a.position.y = 0.35; g.add(a);
    const b = new THREE.Mesh(new THREE.ConeGeometry(0.13, 0.24, 14), new THREE.MeshBasicMaterial({ color: c })); b.position.y = 0.82; g.add(b);
    const s = label(t, css(c), 0.02, false); s.position.y = 1.12; g.add(s);
    g.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), new THREE.Vector3(...d));
  });

  /* ---------- 后期：MSAA 渲染目标 → GTAO 环境光遮蔽（接触处的暗部，立体感）→ 输出（色调映射 / 色彩空间）
   *     画布保持透明（页面底色透出来）；机器吃力时按帧时间自动降级：先关遮蔽，再退回直接渲染 ---------- */
  let quality: 0 | 1 | 2 = 0; let emaDt = 16; let warm = 0;
  try {
    const rt = new THREE.WebGLRenderTarget(1, 1, { samples: 4, type: THREE.HalfFloatType });
    composer = new EffectComposer(r, rt);
    composer.addPass(new RenderPass(scene, camera));
    gtao = new GTAOPass(scene, camera, 1, 1);
    gtao.updateGtaoMaterial({ radius: 16, distanceExponent: 1, thickness: 40, scale: 1, samples: 16, screenSpaceRadius: false });
    gtao.updatePdMaterial({ lumaPhi: 10, depthPhi: 2, normalPhi: 3, radius: 5, rings: 2, samples: 16 });
    gtao.blendIntensity = 0.8;
    composer.addPass(gtao);
    composer.addPass(new OutputPass());
    quality = 2;
  } catch (error) {
    console.warn("后期处理不可用，改用直接渲染", error);
    composer?.dispose(); composer = null; gtao = null; quality = 0;
  }
  r.domElement.dataset.quality = String(quality);

  /* ---------- 相机与轨道控制 ---------- */
  const orb = new OrbitControls(camera, r.domElement);
  orb.enableDamping = true; orb.dampingFactor = 0.09;
  orb.minDistance = 620; orb.maxDistance = 3600; orb.minPolarAngle = 0.05; orb.maxPolarAngle = 1.5;
  controls = orb;
  let dragging = false; let userMoved = false; let tween: { from: THREE.Vector3; to: THREE.Vector3; tFrom: THREE.Vector3; tTo: THREE.Vector3; t: number; top: boolean } | null = null;
  let topView = false; let currentView = "iso"; let labelDist = 1600;
  orb.addEventListener("start", () => { dragging = true; userMoved = true; tween = null; });
  orb.addEventListener("end", () => { dragging = false; });
  r.domElement.addEventListener("dblclick", () => goTo(currentView, false));
  /** 取景距离：基准距离按画幅与上下遮挡放大，让整台机床落在工具条和图例之间（不压住它们） */
  const fitDistance = (base: number): number => {
    const w = Math.max(1, el.clientWidth), h = Math.max(1, el.clientHeight);
    const t = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
    const free = clamp((h - props.padTop - props.padBottom) / h, 0.3, 1);
    return Math.min(orb.maxDistance, (0.82 * base * t) / (t * Math.min(free, w / h)));
  };
  /** 到某个视角：视角预设、回正都走这里——注视点回到预设点，模型回到画面中央（被工具条 / 图例让开的那块正中） */
  function goTo(name: string, instant: boolean): void {
    const p = PRESETS[name]; if (!p) return;
    currentView = name;
    const theta = p[0], phi = p[1], dist = fitDistance(p[2]), tx = p[3], ty = p[4], tz = p[5];
    labelDist = dist;
    const to = new THREE.Vector3(tx + dist * Math.sin(phi) * Math.sin(theta), ty + dist * Math.cos(phi), tz + dist * Math.sin(phi) * Math.cos(theta));
    const tTo = new THREE.Vector3(tx, ty, tz);
    if (instant) { tween = null; camera.position.copy(to); orb.target.copy(tTo); topView = name === "top"; }
    else tween = { from: camera.position.clone(), to, tFrom: orb.target.clone(), tTo, t: 0, top: name === "top" };
    userMoved = false;
  }

  /* 取景：视野整体上移半个（底部遮挡 − 顶部遮挡），预设注视点正好落在可用区域正中；用户没动过视角时按新尺寸重新取景 */
  const reframe = (): void => {
    const w = el.clientWidth, h = el.clientHeight; if (!w || !h) return;
    camera.setViewOffset(w, h, 0, Math.max(0, (props.padBottom - props.padTop) / 2), w, h);
    const p = PRESETS[currentView]; if (!p) return;
    const dist = fitDistance(p[2]); labelDist = dist;
    const to = new THREE.Vector3(p[3] + dist * Math.sin(p[1]) * Math.sin(p[0]), p[4] + dist * Math.cos(p[1]), p[5] + dist * Math.sin(p[1]) * Math.cos(p[0]));
    if (tween) { tween.to.copy(to); tween.t = 0; }
    else if (!userMoved) { camera.position.copy(to); orb.target.set(p[3], p[4], p[5]); }
  };
  const resize = () => {
    const w = el.clientWidth, h = el.clientHeight; if (!w || !h) return;
    r.setSize(w, h, false); trailMat.resolution.set(w, h);
    if (composer) { composer.setPixelRatio(r.getPixelRatio()); composer.setSize(w, h); }
    reframe();
  };
  api = { setView: (name: string) => goTo(name, false), reset: () => goTo(currentView, false), clearTrail, reframe };
  const initial = String(props.view || "").split("#")[0];
  if (PRESETS[initial]) currentView = initial;
  resizeObserver = new ResizeObserver(resize); resizeObserver.observe(el);

  /* ---------- 每帧更新 ---------- */
  const shown = { x: lim(props.x, LIMIT.x), y: lim(props.y, LIMIT.y), z: lim(props.z, LIMIT.z) };
  let last = performance.now();
  const v = new THREE.Vector3(); const v2 = new THREE.Vector3(); const v3 = new THREE.Vector3();
  /* 演示刀路的进度 */
  const DEMO = buildDemo();
  let demoActive = false; let demoIdx = 0; let demoT = 0; let demoRest = 0; let demoPos: Vec3 = [DEMO[0].a[0], DEMO[0].a[1], DEMO[0].a[2]];
  function stepDemo(dt: number): boolean {
    if (!props.demo) { demoActive = false; return false; }
    if (!demoActive) { demoActive = true; demoIdx = 0; demoT = 0; demoRest = 0; demoPos = [DEMO[0].a[0], DEMO[0].a[1], DEMO[0].a[2]]; clearTrail(); }
    if (demoRest > 0) { demoRest -= dt; return true; }
    if (demoIdx >= DEMO.length) { demoIdx = 0; demoT = 0; demoRest = 2.2; clearTrail(); return true; }
    const seg = DEMO[demoIdx]; const speed = seg.cut ? 26 : 130;   // 演示速度 mm/s（切削慢、快移快）
    demoT += (speed * dt) / seg.len;
    const k = Math.min(1, demoT);
    demoPos = [seg.a[0] + (seg.b[0] - seg.a[0]) * k, seg.a[1] + (seg.b[1] - seg.a[1]) * k, seg.a[2] + (seg.b[2] - seg.a[2]) * k];
    if (demoT >= 1) { demoIdx += 1; demoT = 0; }
    return true;
  }
  const frame = (now: number) => {
    raf = requestAnimationFrame(frame);
    const dt = Math.min(0.1, (now - last) / 1000); last = now;
    const w = el.clientWidth, h = el.clientHeight;
    if (!w || !h || document.hidden) return;

    /* 演示刀路开着时，模型位置与刀路都取演示值（设备坐标不参与） */
    const demoOn = stepDemo(dt);
    const tx0 = demoOn ? lim(STOCK.x + demoPos[0], LIMIT.x) : lim(props.x, LIMIT.x);
    const ty0 = demoOn ? lim(STOCK.y + demoPos[1], LIMIT.y) : lim(props.y, LIMIT.y);
    const tz0 = demoOn ? lim(STOCK.z + demoPos[2], LIMIT.z) : lim(props.z, LIMIT.z);
    const wp: number[] | null = demoOn ? demoPos : (Array.isArray(props.wpos) && props.wpos.length >= 3 ? props.wpos : null);

    const k = 1 - Math.pow(0.001, dt);          // 平滑逼近目标（约 1 s 内到位）
    shown.x += (tx0 - shown.x) * k; shown.y += (ty0 - shown.y) * k; shown.z += (tz0 - shown.z) * k;
    const X = shown.x, Y = shown.y, Z = shown.z, tipY = TIP0 + Z;
    car.position.x = X; zb.position.set(X, Z, 0); tab.position.z = TABC + Y;
    cross.position.set(ZX + X, 126.6, -100 - Y);
    const woff = wp ? { x: X - Number(wp[0]), y: Y - Number(wp[1]), z: Z - Number(wp[2]) } : null;
    if (woff) wo.position.set(ZX + woff.x, TIP0 + woff.z, -100 - woff.y);
    tipMark.position.set(ZX + X, tipY, TZ);
    const dropH = tipY - 125.6; drop.visible = props.axes && dropH > 0; drop.scale.y = Math.max(dropH, 1); drop.position.set(ZX + X, 125.6 + dropH / 2, TZ);

    const rpm = Math.max(0, Number(props.rpm) || 0); const spinning = rpm > 200 || (demoOn && DEMO[Math.min(demoIdx, DEMO.length - 1)]?.cut);
    tool.rotation.y += dt * Math.min(14, rpm / 60 * 2 * Math.PI + (demoOn ? 8 : 0));
    const toolNo = Number(props.tool);
    const kind = demoOn ? "mill" : toolNo === 8888 ? "laser" : toolNo === 9999 ? "probe" : toolNo > 0 ? "mill" : "none";
    tool.visible = kind === "mill"; laserHead.visible = kind === "laser"; probeHead.visible = kind === "probe";
    beam.visible = kind === "laser" && !!props.laser;
    if (beam.visible) { const bh = Math.max(tipY - 125.6, 1); beam.scale.y = bh; beam.position.y = -bh / 2; }
    rackTools.forEach((g, i) => { g.visible = i === 12 ? kind !== "probe" : toolNo !== i + 1; });

    const lightOn = props.light == null ? true : !!props.light;
    MAT.led.emissiveIntensity = spinning ? 4.2 : 2.4; inner.intensity = lightOn ? 90000 : 8000;
    fan.rotation.z -= dt * ((props.fan == null ? true : !!props.fan) || spinning ? 16 : 0);
    doorAngle += ((Y > DOOR_Y ? -1.05 : 0) - doorAngle) * Math.min(1, dt * 3.2); doorPivot.rotation.x = doorAngle;

    const moving = { x: Math.abs(tx0 - shown.x) > 0.08, y: Math.abs(ty0 - shown.y) > 0.08, z: Math.abs(tz0 - shown.z) > 0.08 };
    ([[arrowX, moving.x], [arrowY, moving.y], [arrowZ, moving.z]] as [THREE.MeshBasicMaterial[], boolean][]).forEach(([mats, m]) => mats.forEach((mt) => { mt.opacity = m ? 1 : 0.72; }));

    /* 刀路：工件 Z ≤ 0.05 视为切削，按台面坐标落笔（高度取工件零平面，吃刀深度不影响可见性） */
    if (props.trail && wp && Number(wp[2]) <= 0.05) {
      const p: Vec3 = [ZX + tx0, Math.max(TIP0 + tz0 - Number(wp[2]) + 0.4, 126.1), -100 - ty0];
      if (prevPt && Math.hypot(p[0] - prevPt[0], p[2] - prevPt[2], p[1] - prevPt[1]) > 0.3) { pushSeg(prevPt, p); prevPt = p; }
      else if (!prevPt) prevPt = p;
    } else prevPt = null;
    if (trailDirty) { trailGeo.instanceCount = trailN / 6; trailBuf.needsUpdate = true; trailDirty = false; }

    if (Math.abs(X - hoseX) > 0.4 || Math.abs(Z - hoseZ) > 0.4) {
      hoseX = X; hoseZ = Z; const bx = ZX + X;
      const c = new THREE.CatmullRomCurve3([new THREE.Vector3(190, 446, -88), new THREE.Vector3(206, 452, -40), new THREE.Vector3(bx + 96, 444, TZ + 2), new THREE.Vector3(bx + 58, 426 + Z, TZ)]);
      const m = new THREE.Mesh(new THREE.TubeGeometry(c, 26, 11, 10, false), MAT.hose); m.castShadow = true; machine.add(m);
      if (hose) { hose.geometry.dispose(); machine.remove(hose); }
      hose = m;
    }
    const bx = ZX + X, span = bx - 63 + 236, sag = clamp(span * 0.42, 6, 110);
    const cc = new THREE.CatmullRomCurve3([new THREE.Vector3(-236, 405, TZ - 56), new THREE.Vector3((-236 + bx - 63) / 2, 405 - sag, TZ - 56), new THREE.Vector3(bx - 63, 402, TZ - 56)]);
    links.forEach((l, i) => { const t = (i + 0.5) / links.length; l.position.copy(cc.getPoint(t)); const tg = cc.getTangent(t); l.rotation.z = Math.atan2(tg.y, tg.x); });

    /* 显示开关 */
    const shell = props.shell;
    canopy.visible = shell !== "hidden";
    MAT.glass.opacity = shell === "solid" ? 0.72 : 0.075; MAT.glass.color.setHex(shell === "solid" ? 0x6f8fb5 : 0x4f74a8);
    lidGroup.visible = !topView; rearHead.visible = !topView; if (hose) hose.visible = !topView;
    mk.visible = props.axes; wo.visible = props.axes && !!woff; origin.visible = props.axes;
    trail.visible = props.trail; wire.visible = props.axes;

    /* 视角预设过渡；跟随刀尖 = 只在刀尖快出画面时才把镜头挪过去（平时模型稳稳居中） */
    if (tween) {
      tween.t = Math.min(1, tween.t + dt * 1.8); const e = 1 - Math.pow(1 - tween.t, 3);
      camera.position.lerpVectors(tween.from, tween.to, e); orb.target.lerpVectors(tween.tFrom, tween.tTo, e);
      topView = tween.top;
      if (tween.t >= 1) tween = null;
    } else if (props.follow && !dragging) {
      v3.set(ZX + X, tipY, TZ).project(camera);
      if (Math.abs(v3.x) > 0.6 || Math.abs(v3.y) > 0.62) {
        v.set(ZX + X, tipY, TZ).sub(orb.target).multiplyScalar(Math.min(1, dt * 2.5));
        camera.position.add(v); orb.target.add(v);
      }
    }
    orb.update();
    const cy = clamp(orb.target.y, 0, 560); const dx = clamp(orb.target.x, -700, 700) - orb.target.x; const dz = clamp(orb.target.z, -600, 600) - orb.target.z;
    if (dx || dz || cy !== orb.target.y) { camera.position.x += dx; camera.position.z += dz; camera.position.y += cy - orb.target.y; orb.target.x += dx; orb.target.z += dz; orb.target.y = cy; }

    /* 文字标签保持屏幕尺寸：缩放模型时不会跟着放大糊住画面 */
    const lf = clamp(1600 / labelDist, 0.6, 1); const dT = Math.max(1, camera.position.distanceTo(orb.target));
    for (let i = 0; i < labels.length; i++) {
      const s = labels[i]; const b = s.userData.base as { x: number; y: number };
      s.getWorldPosition(v2);
      const f = lf * clamp(camera.position.distanceTo(v2) / dT, 0.5, 1.6);
      s.scale.set(b.x * f, b.y * f, 1);
    }

    /* 渲染：视口/裁剪一律用 CSS 像素（three 内部按 pixelRatio 放大，再乘 dpr 会溢出画布）。
     * 走后期链时环境遮蔽要多画一遍法线/深度；帧时间持续超标就降级（先关遮蔽，再退回直接渲染） */
    r.setScissorTest(false); r.setViewport(0, 0, w, h);
    if (composer && quality > 0) {
      emaDt = emaDt * 0.94 + dt * 1000 * 0.06; warm += dt;
      if (warm > 4 && !dragging) {
        if (quality === 2 && emaDt > 30) { quality = 1; if (gtao) gtao.enabled = false; }
        else if (quality === 1 && emaDt > 34) quality = 0;
        if (r.domElement.dataset.quality !== String(quality)) r.domElement.dataset.quality = String(quality);   // 排障用：2=带遮蔽 1=仅后期 0=直接渲染
      }
      if (quality > 0) composer.render(dt);
    }
    if (!composer || quality === 0) { r.setClearColor(0x000000, 0); r.clear(); r.render(scene, camera); }
    giz.quaternion.copy(camera.quaternion).invert();
    const gs = 104, gx = w - 12 - gs, gy = 62;
    r.clearDepth(); r.setScissorTest(true); r.setScissor(gx, gy, gs, gs); r.setViewport(gx, gy, gs, gs); r.render(gscene, gcam);
    r.setScissorTest(false);

    /* 坐标读数固定在工具条下方右侧：不跟着刀尖跑，不会盖住工件、刀路和主轴下面的刀具 */
    const tagEl = tag.value;
    if (tagEl) {
      tagEl.hidden = !props.axes;
      if (props.axes) {
        const text = `X ${X.toFixed(3)}  Y ${Y.toFixed(3)}  Z ${Z.toFixed(3)}`;
        if (tagEl.textContent !== text) tagEl.textContent = text;
      }
    }
  };
  raf = requestAnimationFrame(frame);
  resize();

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
  disposeScene = () => { disposeAll(scene); disposeAll(gscene); };
}

onMounted(init);
onBeforeUnmount(() => {
  cancelAnimationFrame(raf);
  resizeObserver?.disconnect();
  controls?.dispose();
  composer?.dispose();
  composer = null; gtao = null;
  disposeScene?.();
  if (renderer) { renderer.dispose(); renderer.domElement.remove(); renderer = null; }
});

watch(() => props.view, (value) => { const name = String(value || "").split("#")[0]; if (name) api?.setView(name); });
watch(() => props.clearSeq, () => api?.clearTrail());
/* 关掉「跟随刀尖」时镜头已经偏了：立刻回到预设视角，模型归位 */
watch(() => props.follow, (on) => { if (!on) api?.reset(); });
/* 工具条 / 图例高度变了（换行、窄屏隐藏）：取景与居中跟着重算 */
watch([() => props.padTop, () => props.padBottom], () => api?.reframe());

defineExpose({
  setView: (name: string) => api?.setView(name),
  reset: () => api?.reset(),
  clearTrail: () => api?.clearTrail(),
});
</script>

<template>
  <div ref="host" class="cnc3d" :class="{ off: !connected }">
    <div ref="tag" class="cnc3d-tag" :style="{ top: `${padTop - 20}px` }" hidden></div>
    <div v-if="failed" class="cnc3d-fallback">
      <CncModel :x="x" :y="y" :z="z" :a="a" :busy="null" frame="tool" />
      <p>当前环境不支持 WebGL，已切换为示意模型。</p>
    </div>
  </div>
</template>

<style scoped>
.cnc3d { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; }
.cnc3d :deep(.cnc3d-cv) { position: absolute; inset: 0; width: 100% !important; height: 100% !important; display: block; touch-action: none; }
.cnc3d.off :deep(.cnc3d-cv) { filter: grayscale(.5) brightness(.62); }
.cnc3d-tag { position: absolute; right: 12px; z-index: 3; pointer-events: none; max-width: calc(100% - 24px); padding: 3px 8px; border-radius: 6px; background: rgba(11, 12, 15, .82); border: 1px solid rgba(53, 214, 255, .35); color: #35d6ff; font: 600 11.5px var(--mono); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cnc3d-fallback { position: absolute; inset: 0; display: grid; place-items: center; align-content: center; gap: 8px; padding: 16px; }
.cnc3d-fallback p { margin: 0; color: var(--text-3); font-size: 12px; text-align: center; }
</style>
