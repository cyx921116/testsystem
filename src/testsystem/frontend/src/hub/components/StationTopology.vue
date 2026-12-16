<script setup lang="ts">
/**
 * 工站实时拓扑：按产线分组排开全部工站，每台是一张节点卡，状态来自终端心跳（每几秒刷新）。
 * 点一张卡 = 把看板筛选到这个工站，再点一次取消。云端不转发心跳，节点只显示主数据信息。
 */
import { computed } from "vue";
import { fmtAgo, fmtMs, STATE_TEXT } from "../format";
import type { HubStation, Terminal, TerminalState } from "../types";

const props = withDefaults(defineProps<{
  stations: HubStation[];
  /** 实时状态；null = 这个角色不提供（云端） */
  terminals: Terminal[] | null;
  selected?: string;
}>(), { selected: "" });
const emit = defineEmits<{ select: [code: string] }>();

const STATE_COLOR: Record<TerminalState, string> = {
  offline: "var(--text-4)",
  testing: "var(--running)",
  aging: "var(--c-violet)",
  debug: "var(--c-amber)",
  flash: "var(--c-cyan)",
  idle: "var(--text-3)",
};

interface Node {
  station: HubStation;
  terminal: Terminal | null;
  state: TerminalState | "";
  title: string;
  sub: string;
  foot: string;
  progress: number | null;
}

const byCode = computed(() => new Map((props.terminals ?? []).map((item) => [item.station_code, item])));

/** 卡片上的三行字：在测显示 SN 与进度；老化 / 烧录显示任务概况；空闲 / 离线显示最近在线 */
function describe(station: HubStation): Node {
  const terminal = byCode.value.get(station.code) ?? null;
  if (!terminal) {
    return { station, terminal, state: props.terminals ? "offline" : "", title: props.terminals ? "未接入" : station.station_type || "工站", sub: "", foot: "", progress: null };
  }
  const seen = `${STATE_TEXT[terminal.state]}${terminal.last_seen_s !== null ? ` · ${fmtAgo(terminal.last_seen_s)}` : ""}`;
  const run = terminal.run;
  if (terminal.state === "testing" && run) {
    return {
      station, terminal, state: "testing", title: run.sn || "—", sub: `${run.flow_name || "流程"}${run.current_item ? ` · ${run.current_item}` : ""}`,
      foot: `${run.done}/${run.total} 项 · 已用 ${fmtMs(run.elapsed_ms)}${run.failed ? ` · 不良 ${run.failed}` : ""}`,
      progress: run.progress ?? (run.total ? (run.done / run.total) * 100 : 0),
    };
  }
  if (terminal.state === "aging" && terminal.aging) {
    const first = terminal.aging.channels[0];
    return {
      station, terminal, state: "aging", title: terminal.aging.name || "老化任务",
      sub: first ? `${terminal.aging.channels.map((item) => `CH${item.channel_no}`).join(" ")}${first.cycles ? ` · ${first.cycle}/${first.cycles} 轮` : ""}` : "",
      foot: `${terminal.aging.running} 通道运行${terminal.aging.failed ? ` · 失败 ${terminal.aging.failed}` : ""} · ${seen}`,
      progress: first && first.cycles ? (first.cycle / first.cycles) * 100 : null,
    };
  }
  if (terminal.state === "flash") {
    return { station, terminal, state: "flash", title: `烧录 ${terminal.flash} 个任务`, sub: terminal.queue ? `队列里还有 ${terminal.queue} 个` : "", foot: seen, progress: null };
  }
  return { station, terminal, state: terminal.state, title: STATE_TEXT[terminal.state], sub: "", foot: `最近在线 ${fmtAgo(terminal.last_seen_s)}`, progress: null };
}

const groups = computed(() => {
  const map = new Map<string, HubStation[]>();
  for (const station of props.stations) {
    const line = (station.line || "").trim() || "未分产线";
    if (!map.has(line)) map.set(line, []);
    map.get(line)!.push(station);
  }
  return [...map.entries()]
    .sort(([left], [right]) => (left === "未分产线" ? 1 : right === "未分产线" ? -1 : left.localeCompare(right, "zh-CN")))
    .map(([line, stations]) => ({ line, nodes: stations.sort((left, right) => left.code.localeCompare(right.code)).map(describe) }));
});

const counts = computed(() => {
  const result = { testing: 0, aging: 0, flash: 0, debug: 0, idle: 0, offline: 0 };
  for (const station of props.stations) {
    const node = describe(station);
    if (node.state) result[node.state] += 1;
  }
  return result;
});

function toggle(code: string) {
  emit("select", props.selected === code ? "" : code);
}
</script>

<template>
  <div class="topology">
    <div v-for="group in groups" :key="group.line" class="line">
      <div class="line-label"><span>{{ group.line }}</span><em class="num">{{ group.nodes.length }} 台</em></div>
      <div class="line-nodes">
        <button
          v-for="node in group.nodes" :key="node.station.code" type="button"
          class="node" :class="[`is-${node.state || 'static'}`, { selected: selected === node.station.code }]"
          :style="{ '--state': node.state ? STATE_COLOR[node.state] : 'var(--text-4)' }"
          :title="terminals ? '点击只看这个工站' : node.station.name"
          @click="toggle(node.station.code)"
        >
          <span class="node-head">
            <i class="dot" :class="{ pulse: node.state === 'testing' || node.state === 'aging' }" />
            <b>{{ node.station.code }}</b>
            <em v-if="node.state">{{ STATE_TEXT[node.state] }}</em>
          </span>
          <span class="node-name" :title="node.station.name">{{ node.station.name || node.station.station_type || node.station.product_model }}</span>
          <span v-if="node.title" class="node-title" :title="node.title">{{ node.title }}</span>
          <span v-if="node.sub" class="node-sub" :title="node.sub">{{ node.sub }}</span>
          <span v-if="node.progress !== null" class="node-bar"><i :style="{ width: `${Math.min(100, Math.max(0, node.progress))}%` }" /></span>
          <span v-if="node.foot" class="node-foot">{{ node.foot }}</span>
          <span v-if="node.terminal && !node.terminal.synced" class="node-flag" title="主数据版本落后于服务端">待同步</span>
        </button>
      </div>
    </div>
    <div v-if="!stations.length" class="panel-state state-empty"><b>还没有工站</b><span>先在「产品与工站」里添加工站，这里就会按产线排开</span></div>
    <div v-if="terminals" class="topology-legend">
      <span v-if="counts.testing"><i style="--dot: var(--running)" />在测 {{ counts.testing }}</span>
      <span v-if="counts.aging"><i style="--dot: var(--c-violet)" />老化 {{ counts.aging }}</span>
      <span v-if="counts.flash"><i style="--dot: var(--c-cyan)" />烧录 {{ counts.flash }}</span>
      <span v-if="counts.debug"><i style="--dot: var(--c-amber)" />调试 {{ counts.debug }}</span>
      <span v-if="counts.idle"><i style="--dot: var(--text-3)" />空闲 {{ counts.idle }}</span>
      <span v-if="counts.offline"><i style="--dot: var(--text-4)" />离线 / 未接入 {{ counts.offline }}</span>
    </div>
  </div>
</template>

<style scoped>
.topology { display: flex; flex-direction: column; }
.line { display: grid; grid-template-columns: 88px minmax(0, 1fr); border-bottom: 1px solid var(--border); }
.line:last-of-type { border-bottom: 0; }
.line-label {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 1px;
  padding: 10px 12px;
  border-right: 1px solid var(--border);
  color: var(--text-2);
  font-size: 12.5px;
  overflow: hidden;
}
.line-label span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.line-label em { color: var(--text-4); font-size: 11px; font-style: normal; }
.line-nodes { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 8px; padding: 10px 12px; }
.node {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  padding: 9px 10px 8px;
  border: 1px solid var(--border);
  border-left: 2px solid var(--state);
  border-radius: 5px;
  background: rgba(11, 20, 38, .72);
  color: var(--text-2);
  text-align: left;
  transition: border-color .12s, background .12s;
}
.node:hover { border-color: var(--border-strong); background: var(--surface-2); }
.node.selected { border-color: var(--primary-border); background: var(--primary-soft); }
.node.is-offline { border-left-style: dashed; opacity: .78; }
.node-head { display: flex; align-items: center; gap: 6px; color: var(--text); font-size: 12.5px; }
.node-head b { overflow: hidden; font-family: var(--font-mono); font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.node-head em { margin-left: auto; color: var(--state); font-size: 11px; font-style: normal; white-space: nowrap; }
.node-head .dot { background: var(--state); }
.node-name, .node-title, .node-sub, .node-foot { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.node-name { color: var(--text-3); font-size: 11.5px; }
.node-title { color: var(--text); font-family: var(--font-mono); font-size: 13px; font-weight: 600; }
.node-sub { color: var(--text-2); font-size: 11.5px; }
.node-foot { color: var(--text-4); font-size: 11px; }
.node-bar { display: block; height: 3px; margin: 2px 0; border-radius: 2px; background: rgba(96, 156, 255, .14); overflow: hidden; }
.node-bar i { display: block; height: 100%; border-radius: 2px; background: linear-gradient(90deg, var(--state), var(--primary-strong)); transition: width .5s ease-out; }
.node-flag {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 0 5px;
  border-radius: 3px;
  background: var(--warning-soft);
  color: var(--warning);
  font-size: 10px;
}
.topology-legend { display: flex; flex-wrap: wrap; gap: 4px 16px; padding: 9px 14px; border-top: 1px solid var(--border); color: var(--text-3); font-size: 11.5px; }
.topology-legend span { display: inline-flex; align-items: center; gap: 5px; }
.topology-legend i { width: 7px; height: 7px; border-radius: 50%; background: var(--dot); }
@media (max-width: 520px) {
  .line { grid-template-columns: 1fr; }
  .line-label { border-right: 0; border-bottom: 1px solid var(--border); }
  .line-nodes { grid-template-columns: 1fr; }
}
</style>
