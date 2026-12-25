/** 离线预览的「模型机床」：未连接设备时，手动页终端里的 G 代码只在 3D 模型里走，不下发设备。
 *
 *  能走的：运动（G0 / G1 / G2 / G3 按直线插值，G53 机床坐标与 G54 工件坐标、G90 / G91、G28、$H 回零）、工件原点
 *  （G92、G10 L20）、主轴与各辅助输出（M3 / M5、M7 / M9 吹气、M801 / 802 集尘、M851 / 852 外部输出、M811 / 812 主轴风扇、
 *  M871 / 872 机舱风扇）、激光模式（M321 T8888）与换刀（M6 Tn，刀号按固件：1~12 刀库、8888 激光、9999 无线探针；
 *  取放动作由运行时的换刀序列在模型里走完）、探针探测（G38.x 碰到面即停并回 [PRB:…]）。快速移动 190 mm/s、切削按 F
 *  进给，模型不会瞬移；超出软限位会像真机一样进报警。 */
import type { Machine, MachineState, ToolChange } from "./machine";

export interface OfflineHooks {
  /** 终端里的一行应答 */
  reply(text: string): void;
  /** 执行日志 */
  log(text: string, kind?: "ok" | "error" | "info"): void;
}

/** 给页面读数用的快照（DRO 跟随离线预览） */
export interface OfflineSnapshot {
  mpos: [number, number, number, number];
  wpos: [number, number, number, number] | null;
  tool: number;
  rpm: number;
  active: boolean;
}

interface Move { a: [number, number, number]; b: [number, number, number]; len: number; u: number; rapid: boolean; probe: boolean }
interface Job { lines: string[]; i: number; active: boolean; move: Move | null; feed: number; absolute: boolean; home: boolean; waitAtc: boolean; t: number | null }

export interface OfflineSim {
  /** 工件原点（机床坐标）；G92 / G10 L20 会改它 */
  G54: { x: number; y: number; z: number };
  job: Job;
  readonly alarm: boolean;
  readonly held: boolean;
  /** 受理一段 G 代码（多行按顺序执行）；返回同步产生的应答文本，之后每段运动结束再逐行应答 ok */
  run(text: string): string;
  /** 每帧推进；now 用 performance.now()（蜂鸣这种限时输出靠它） */
  step(dt: number, now: number): void;
  stop(): void;
  snapshot(): OfflineSnapshot;
}

export function createOfflineSim(machine: Machine, state: MachineState, atc: ToolChange, hooks: OfflineHooks): OfflineSim {
  const MC = machine.MC, A = machine.A;
  const LIM = MC.travel as Record<string, [number, number]>, RAPID = 190;
  const TIP0 = A.spindle[3] - MC.toolLen;
  // 默认工件原点：可达范围的左前上角（X 最小、Y 最靠前、台面高度）
  const G54 = { x: MC.work.x0 + MC.xOff, y: MC.yPose + (A.spindle[2] - MC.work.z1), z: MC.tableTopY - TIP0 };
  const job: Job = { lines: [], i: 0, active: false, move: null, feed: 600, absolute: true, home: false, waitAtc: false, t: null };
  let alarm = false, held = false, beepUntil = 0;
  // 应答出口：run() 期间临时换成收集器，同步产生的应答作为返回值交给调用方
  let sink: (text: string) => void = hooks.reply;
  const f3 = (v: number) => (Math.abs(v) < 5e-4 ? 0 : v).toFixed(3);

  function stopMotion() {
    atc.stop();
    job.active = false; job.move = null; job.home = false; job.waitAtc = false;
    state.toolTouch = false;
    held = false;
  }
  function estop(reason: string) {
    alarm = true;
    stopMotion();
    Object.assign(state, { spindleOn: false, laserOn: false, laserTest: false, vacuum: false, air: false, probeLaser: false, extOut: false });
    hooks.log("急停 0x18" + (reason ? `：${reason}` : ""), "error");
  }
  function unlock() {
    if (!alarm) { hooks.log("当前没有报警", "info"); return; }
    alarm = false;
    hooks.log("解除故障锁定 $X", "ok");
  }
  function hold() {
    if (job.active || atc.active) { if (!held) { held = true; hooks.log("进给保持 !", "info"); } }
    else hooks.log("没有正在执行的动作", "info");
  }
  function resume() {
    if (held) { held = false; hooks.log("解除保持 ~", "ok"); }
  }
  function toolNo() { return machine.tool === -2 ? 8888 : machine.tool === -3 ? 9999 : machine.tool; }
  function stateWord() { return alarm ? "Alarm" : held ? "Hold" : job.active || atc.active ? "Run" : "Idle"; }
  function statusLine() {
    const p: [number, number, number, number] = [state.x ?? 0, state.y ?? 0, state.z ?? 0, state.a ?? 0];
    const m = p.map(f3).join(",");
    const w = [p[0] - G54.x, p[1] - G54.y, p[2] - G54.z, p[3]].map(f3).join(",");
    const feed = job.move && !job.move.rapid ? Math.round(job.feed) : 0;
    return `<${stateWord()}|MPos:${m}|FS:${Math.round(Math.abs(state.rpm || 0))},${feed}|WPos:${w}|T:${toolNo()}>`;
  }

  function startMove(space: "work" | "machine", w: Record<string, number>, rapid: boolean, probe: boolean) {
    const base = { x: state.x ?? 0, y: state.y ?? 0, z: state.z ?? 0 }, to = { ...base };
    for (const ax of ["x", "y", "z"] as const) {
      const k = ax.toUpperCase();
      if (w[k] === undefined) continue;
      to[ax] = job.absolute ? w[k] + (space === "work" ? G54[ax] : 0) : base[ax] + w[k];
    }
    for (const ax of ["x", "y", "z"] as const) {
      const [lo, hi] = LIM[ax];
      if (to[ax] < lo - 1e-6 || to[ax] > hi + 1e-6) {
        sink(`error: 软限位（${ax.toUpperCase()} ${lo}~${hi}）`);
        job.active = false; job.home = false;
        estop(`软限位 ${ax.toUpperCase()}`);
        return;
      }
    }
    const len = Math.hypot(to.x - base.x, to.y - base.y, to.z - base.z);
    if (len < 1e-4) { sink("ok"); return; }
    job.move = { a: [base.x, base.y, base.z], b: [to.x, to.y, to.z], len, u: 0, rapid, probe };
  }

  function runLine(raw: string) {
    const src = String(raw), up = src.replace(/\([^)]*\)/g, " ").replace(/;.*$/, "").trim().toUpperCase();
    if (!up) return;
    if (up === "$H") { job.home = true; job.lines.splice(job.i, 0, "G53 G0 Z0", "G53 G0 X0 Y0"); sink("ok"); return; }
    if (up === "$X") { unlock(); sink("ok"); return; }
    if (up === "!") { hold(); sink("ok"); return; }
    if (up === "~") { resume(); sink("ok"); return; }
    if (up === "?") { sink(statusLine()); return; }
    if (up[0] === "$") { sink("ok"); return; }
    const g: number[] = [], mc: number[] = [], w: Record<string, number> = {};
    let t: number | null = null;
    for (const m of up.matchAll(/([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))/g)) {
      const letter = m[1], value = parseFloat(m[2]);
      if (letter === "G") g.push(value); else if (letter === "M") mc.push(value); else if (letter === "T") t = value; else w[letter] = value;
    }
    if (w.F !== undefined) job.feed = Math.max(1, w.F);
    if (g.includes(90)) job.absolute = true;
    if (g.includes(91)) job.absolute = false;
    if (g.includes(92) || (g.includes(10) && w.L === 20)) {
      // 工件原点：G92 / G10 L20 让给定的工件坐标对上当前刀尖（不带轴字的 G92 = 全部清零）
      const is92 = g.includes(92), none = ["X", "Y", "Z"].every((k) => w[k] === undefined);
      for (const ax of ["x", "y", "z"] as const) {
        const k = ax.toUpperCase();
        if (w[k] !== undefined || (is92 && none)) G54[ax] = (state[ax] ?? 0) - (w[k] !== undefined ? w[k] : 0);
      }
      sink("ok");
      hooks.log(`${is92 ? "G92" : "G10 L20"}：工件原点设到当前刀尖，此处工作坐标 ${(["x", "y", "z"] as const).map((ax) => f3((state[ax] ?? 0) - G54[ax])).join(" / ")}`, "ok");
      return;
    }
    if (mc.includes(999)) { unlock(); sink("ok"); return; }
    if (g.includes(28)) { startMove("machine", { X: -5, Y: -65, Z: -3 }, true, false); return; }
    const probing = g.some((c) => c >= 38 && c < 39);          // G38.x：探测移动，探针触发即停
    const mv = g.includes(0) ? 0 : g.includes(1) || g.includes(2) || g.includes(3) ? 1 : -1;
    if ((mv >= 0 || probing) && (w.X !== undefined || w.Y !== undefined || w.Z !== undefined)) {
      startMove(g.includes(53) ? "machine" : "work", w, mv === 0 && !probing, probing);
      return;
    }
    if (w.S !== undefined && !mc.some((c) => c >= 800)) {
      state.rpmSet = Math.max(0, Math.min(15000, Math.round(w.S)));
      if (state.spindleOn) hooks.log(`spindle_speed S${state.rpmSet}`, "ok");
    }
    if (mc.includes(3) || mc.includes(4)) { state.dir = mc.includes(3) ? 1 : -1; state.spindleOn = true; state.fanSpindle = true; }
    if (mc.includes(5)) state.spindleOn = false;
    if (mc.includes(7)) state.air = true;
    if (mc.includes(9)) state.air = false;
    if (mc.includes(801)) state.vacuum = true;
    if (mc.includes(802)) state.vacuum = false;
    if (mc.includes(851)) state.extOut = true;
    if (mc.includes(852)) state.extOut = false;
    if (mc.includes(811)) state.fanSpindle = true;
    if (mc.includes(812)) state.fanSpindle = false;
    if (mc.includes(871)) state.fanMachine = true;
    if (mc.includes(872)) state.fanMachine = false;
    if (mc.includes(321) && t === 8888) { machine.setLaserMode(true); sink("ok"); return; }
    if (t !== null) job.t = t;
    if (mc.includes(6)) {
      if (job.t === null) { sink("error: 没有待换的刀具号 T"); job.active = false; return; }
      atc.start(job.t);
      job.waitAtc = true;
      hooks.log(`M6 T${job.t}`, "ok");
      return;
    }
    if (t !== null) hooks.log(`T${t}：待换刀具号已记下，M6 时换刀`, "info");
    sink("ok");
  }

  function jobStep(dt: number) {
    if (!job.active) return;
    if (job.move) {
      const mv = job.move, v = mv.rapid ? RAPID : job.feed / 60;
      const u = Math.min(1, mv.u + v * dt / mv.len);
      mv.u = u;
      state.x = mv.a[0] + (mv.b[0] - mv.a[0]) * u;
      state.y = mv.a[1] + (mv.b[1] - mv.a[1]) * u;
      state.z = mv.a[2] + (mv.b[2] - mv.a[2]) * u;
      state.cutting = !mv.rapid;
      // 无线探针是全机最低点：测尖一碰到面运动就停
      if (machine.tool === -3 && (state.z ?? 0) < mv.a[2]) {
        const surf = machine.fx.surfaceHeightAt(machine.tip.x, machine.tip.z - machine.groups.y.position.z);
        const zHit = surf + 0.2 - (A.spindle[3] - machine.heldLen);
        if ((state.z ?? 0) < zHit) {
          state.z = zHit; mv.u = 1;
          if (mv.probe) {
            sink(`[PRB:${[state.x - G54.x, state.y - G54.y, state.z - G54.z].map(f3).join(",")}:1]`);
            hooks.log(`探针触发：工作坐标 Z ${f3((state.z ?? 0) - G54.z)}`, "ok");
          } else {
            sink("error: 探针触到台面或台面上的物体，运动已停");
            job.active = false;
          }
        }
      }
      if (mv.u >= 1) { job.move = null; if (!mv.probe) sink("ok"); }
      return;
    }
    let guard = 0;
    while (job.active && !job.move && guard++ < 400) {
      if (job.waitAtc) { if (atc.active) return; job.waitAtc = false; }
      if (job.i >= job.lines.length) { job.active = false; job.home = false; hooks.log("程序结束", "ok"); return; }
      runLine(job.lines[job.i++]);
    }
  }

  // 实时查询/保持/恢复/解锁：不抢占当前运动或换刀，不改 job.active，Alarm 下也照常应答（对齐固件实时字符）
  const IMMEDIATE_LINE = /^(?:\?|!|~|\$X)$/i;

  function run(text: string): string {
    const lines = text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (!lines.length) return "";
    const out: string[] = [];
    sink = (t) => { out.push(t); };
    try {
      if (lines.every((l) => IMMEDIATE_LINE.test(l))) {
        for (const l of lines) runLine(l);
        return out.join("\n");
      }
      if (alarm) {
        const motionLines = lines.filter((l) => { if (IMMEDIATE_LINE.test(l)) { runLine(l); return false; } return true; });
        if (motionLines.length) out.push(`error: 报警锁定中，请先发 $X 解锁（本次 ${motionLines.length} 行未执行）`);
        return out.join("\n");
      }
      const program = lines.filter((l) => { if (IMMEDIATE_LINE.test(l)) { runLine(l); return false; } return true; });
      if (!program.length) return out.join("\n");
      stopMotion();
      job.lines = program; job.i = 0; job.active = true; job.move = null; job.absolute = true;
      jobStep(0);
    } finally {
      sink = hooks.reply;
    }
    return out.join("\n");
  }

  function step(dt: number, now: number) {
    if (!held) jobStep(dt);
    state.beep = now < beepUntil;
    state.rpm = state.spindleOn ? (state.rpmSet ?? 0) * (state.dir ?? 1) : 0;
    state.stateName = alarm ? "alarm" : held ? "hold" : job.home ? "home" : job.active || atc.active ? "run" : "idle";
    // 装在主轴上的探针测尖碰到任何面 = 触发（探针亮绿灯）
    state.probeTriggered = machine.tool === -3 && machine.tip.y <= machine.fx.surfaceHeightAt(machine.tip.x, machine.tip.z - machine.groups.y.position.z) + 0.35;
  }

  function snapshot(): OfflineSnapshot {
    const p = [state.x ?? 0, state.y ?? 0, state.z ?? 0, state.a ?? 0];
    return { mpos: [p[0], p[1], p[2], p[3]], wpos: [p[0] - G54.x, p[1] - G54.y, p[2] - G54.z, p[3]], tool: toolNo(), rpm: Math.abs(state.rpm || 0), active: job.active || atc.active };
  }

  return { G54, job, get alarm() { return alarm; }, get held() { return held; }, run, step, stop: stopMotion, snapshot };
}
