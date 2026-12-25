/**
 * machine.js 的类型面。运行时本身是纯 JS（不带构建期类型，原型与正式页共用同一份），这里只声明页面用得到的部分；
 * 场景数据（anchors / buckets / meta）是脚本生成的，统一按宽松对象处理。
 */
import type * as THREE from "three";

export type Loose = Record<string, any>;

/** update(dt, state) 读取的机床状态：坐标、转速和各开关；运行时不认识的键会被忽略 */
export interface MachineState extends Loose {
  x?: number;
  y?: number;
  z?: number;
  rpm?: number;
  stateName?: "idle" | "run" | "hold" | "alarm" | "home" | "jog";
}

export interface Machine {
  root: THREE.Group;
  /** 运动组：x 刀架、z 主轴滑块（挂在 x 下）、y 工作台、lid 刀盒翻盖（挂在 y 下，随 Y 轴机械开合）、door 蛤式罩门、shell 外壳、screen 显示屏臂 */
  groups: Loose & { x: THREE.Group; y: THREE.Group; z: THREE.Group; door: THREE.Group; shell: THREE.Group; screen: THREE.Group; lid: THREE.Group };
  mat: Loose;
  meshes: THREE.Mesh[];
  /** 场景锚点：spindle / slots / probeslot / toolsetter / rack / lamps / hinge / lid{hinge,center,closed} …（CAD 世界坐标） */
  A: Loose;
  /** 机床常量：CAD 位姿 → 机床坐标的映射、行程、可达范围、台面高度 */
  MC: Loose & {
    xOff: number; xPose: number; yPose: number; toolLen: number; tableTopY: number;
    travel: Record<string, [number, number]>;
    work: { x0: number; x1: number; z0: number; z1: number };
  };
  /** 刀尖（机床根空间） */
  tip: THREE.Vector3;
  cur: { x: number; y: number; z: number; door: number };
  trail: { line: THREE.Mesh; setViewport(w: number, h: number): void; clear(): void; readonly count: number };
  fx: Loose & { setLabels(on: boolean): void; surfaceHeightAt(x: number, zLocal: number): number; probePaired(): void; labels: Loose };
  tools: Loose & { rack: THREE.Group; held: THREE.Group; probe: THREE.Group };
  update(dt: number, state?: Partial<MachineState>): THREE.Vector3;
  setShell(mode: "glass" | "hidden" | "solid"): void;
  setTopVisible(visible: boolean): void;
  /** 刀号按固件约定：1~12 刀库刀具、8888 激光模块、9999 无线探针、其余空刀 */
  setTool(n: number): void;
  setLaserMode(on: boolean): void;
  clearTrail(): void;
  readonly tool: number;
  readonly laserMode: boolean;
  /** 刀盒翻盖进度：0 = 完全打开，1 = 完全合上 */
  readonly lidProgress: number;
  /** 主轴上装的东西伸出主轴鼻端的长度：铣刀 39、激光模块 54、探针全长 */
  readonly heldLen: number;
}

export interface Demo {
  start(): void;
  stop(): void;
  step(dt: number): void;
  readonly active: boolean;
  readonly progress: number;
}

export interface ToolChange {
  start(target: number): void;
  calibrate(): void;
  stop(): void;
  step(dt: number): void;
  readonly active: boolean;
  readonly progress: number;
  readonly phase: string;
}

export interface Post {
  render(scene: THREE.Scene, camera: THREE.Camera): void;
  setSize(w: number, h: number): void;
  dispose(): void;
  params: { threshold: number; strength: number; knee: number; exposure: number; enabled: boolean };
}

export interface MachineLib {
  DEFAULT_THEME: Loose;
  THEMES: Loose;
  PROBE: { len: number; dockTipY: number; ledY: number; bodyR: number };
  decodeScene(meta: Loose, bin: ArrayBuffer, decoder?: unknown): Promise<Loose>;
  buildMachine(scene: Loose, opts?: { theme?: Loose; labels?: boolean }): Machine;
  makeDemo(machine: Machine, state: MachineState, opts?: Loose): Demo;
  makeToolChange(machine: Machine, state: MachineState): ToolChange;
  studioEnvironment(renderer: THREE.WebGLRenderer, tint?: number, accent?: number): THREE.Texture;
  makePost(renderer: THREE.WebGLRenderer): Post;
}

export function createMachineModule(THREE: typeof import("three")): MachineLib;
