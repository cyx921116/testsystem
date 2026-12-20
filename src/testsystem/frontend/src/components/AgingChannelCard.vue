<script setup lang="ts">
/**
 * 老化通道卡片：一个通道对应一台产品。显示 SN、状态、轮次/通过/失败、运行时长、正在执行的测试项、
 * 监控变量最近值；没在运行时可以给本通道选流程、选通讯项、绑定 SN、启动；运行中可以停止。
 */
import { computed, ref } from "vue";
import { agingBadgeClass, agingStatusText } from "../lib/constants";
import type { AgingChannel, AgingJob, ScriptInfo } from "../lib/types";

const props = defineProps<{ channel: AgingChannel; job: AgingJob; scripts: ScriptInfo[] }>();
const emit = defineEmits<{
  start: [];
  stop: [];
  clear: [];
  remove: [];
  detail: [];
  flow: [scriptId: number | null];
  comm: [mapping: Record<string, string>];
  sn: [sn: string];
}>();

const snDraft = ref("");
const idle = computed(() => !props.channel.running && !props.channel.pending);
const canStart = computed(() => idle.value && (!props.job.config.scan_mode || !!props.channel.sn));
const canClear = computed(() => idle.value && (!!props.channel.sn || props.channel.cycle_count > 0 || props.channel.status !== "IDLE"));
/** 从未跑过（也没绑定 SN）的通道可以移除；其余通道编号是历史记录的索引，只能清空 */
const canRemove = computed(() => idle.value && props.channel.status === "IDLE" && !props.channel.sn && props.channel.cycle_count === 0);

/** 本通道生效流程的通讯项列表：自己另选了流程用通道自己的，跟随任务就用任务默认流程的 */
const flowComms = computed(() => props.channel.flow_comms ?? props.job.flow_comms);
/** 流程显示名：另选的带版本号，跟随任务标注出来 */
const flowLabel = computed(() =>
  props.channel.flow.custom
    ? `${props.channel.flow.script_name} v${props.channel.flow.script_version}`
    : `跟随任务 · ${props.job.script.name} v${props.job.script.version}`,
);

function metric(value: number): string {
  return Number.isFinite(value) ? String(Number(value.toPrecision(5))) : "—";
}

/** 累计运行时长 hh:mm:ss。 */
function clock(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(Math.floor(total / 3600))}:${pad(Math.floor((total % 3600) / 60))}:${pad(total % 60)}`;
}

/** 这个通道对流程里的某个通讯项实际使用的通讯项（没映射就用流程自己的）。 */
function actualName(commName: string): string {
  return props.channel.comm[commName] || commName;
}

/** 独占型硬件（串口、CAN、蓝牙、J-Link、Carvera）：同一个通讯项不能被两个通道同时打开。 */
const EXCLUSIVE_PROTOCOLS = new Set(["serial", "can", "bluetooth", "jlink", "carvera"]);
const conflicts = computed(() => {
  const messages: string[] = [];
  for (const comm of flowComms.value) {
    if (!EXCLUSIVE_PROTOCOLS.has(comm.protocol)) continue;
    const actual = actualName(comm.name);
    const other = props.job.channels.find(
      (item) => item.channel_no !== props.channel.channel_no && (item.comm[comm.name] || comm.name) === actual,
    );
    if (other) messages.push(`${comm.label}与通道 ${other.channel_no} 是同一个通讯项，同时运行会冲突`);
  }
  return messages;
});

function onFlow(event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  emit("flow", value ? Number(value) : null);
}

function onComm(commName: string, event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  const mapping = { ...props.channel.comm };
  if (value) mapping[commName] = value;
  else delete mapping[commName];
  emit("comm", mapping);
}

function bindSn() {
  const sn = snDraft.value.trim();
  if (sn) emit("sn", sn);
}

/** 环形进度：按当前轮已走到的测试项下标估算；通过=100%，跑完过轮次的空闲通道显示满环 */
const ringPct = computed(() => {
  const channel = props.channel;
  if (channel.status === "PASS") return 100;
  const ids = channel.flow.custom && channel.steps.length
    ? channel.steps.map((step) => step.id)
    : props.job.steps.map((step) => step.id);
  const index = channel.current_step ? ids.indexOf(channel.current_step) : -1;
  if (index >= 0 && ids.length) return Math.round(((index + 1) / ids.length) * 100);
  return channel.running || channel.pending ? 0 : channel.cycle_count > 0 ? 100 : 0;
});
const ringTone = computed(() => {
  const status = props.channel.status;
  if (status === "FAIL" || status === "ERROR") return "var(--fail)";
  if (status === "PASS") return "var(--pass)";
  return "var(--running)";
});
const RING_R = 19;
const RING_C = 2 * Math.PI * RING_R;
/** 上轮结果：最近一轮各测试项里有失败/异常即 FAIL */
const lastRound = computed(() => {
  const channel = props.channel;
  if (!channel.cycle_count) return "—";
  if (channel.steps.length) return channel.steps.some((step) => step.status === "FAIL" || step.status === "ERROR") ? "FAIL" : "PASS";
  return channel.status === "FAIL" || channel.status === "ERROR" ? "FAIL" : "PASS";
});
const cyclesTarget = computed(() => props.job.config.max_cycles || 0);
</script>

<template>
  <article
    class="channel-card"
    :class="[`is-${channel.status.toLowerCase()}`, { 'is-running': channel.running, 'is-bad': channel.status === 'FAIL' || channel.status === 'ERROR' }]"
  >
    <header class="channel-head">
      <b>通道 {{ String(channel.channel_no).padStart(2, "0") }}</b>
      <span class="badge" :class="agingBadgeClass[channel.status]">{{ channel.pending ? "启动中" : agingStatusText(channel.status) }}</span>
      <span class="sp" />
      <button type="button" class="text-button detail-link" @click="emit('detail')">详情</button>
    </header>

    <div class="channel-sn">
      <strong v-if="channel.sn" class="mono">{{ channel.sn }}</strong>
      <template v-else-if="job.config.scan_mode && idle">
        <input v-model="snDraft" class="input" placeholder="输入 SN 绑定" maxlength="128" spellcheck="false" @keydown.enter.prevent="bindSn">
        <button type="button" class="btn btn-secondary btn-small" @click="bindSn">绑定</button>
      </template>
      <span v-else class="channel-sn-empty mono">{{ job.config.scan_mode ? "未绑定 SN" : "未绑定 SN · 不扫码" }}</span>
    </div>

    <div class="channel-main">
      <svg class="ring" width="46" height="46" aria-hidden="true">
        <circle cx="23" cy="23" :r="RING_R" fill="none" stroke="var(--surface-3)" stroke-width="5" />
        <circle
          cx="23" cy="23" :r="RING_R" fill="none" :stroke="ringTone" stroke-width="5" stroke-linecap="round"
          :stroke-dasharray="RING_C" :stroke-dashoffset="RING_C * (1 - ringPct / 100)" transform="rotate(-90 23 23)"
        />
        <text x="50%" y="53%" text-anchor="middle" dominant-baseline="middle" fill="var(--text)" font-size="10.5" font-weight="700">{{ Math.round(ringPct) }}%</text>
      </svg>
      <div class="channel-cycles num">轮次 {{ channel.cycle_count }}/{{ cyclesTarget || "∞" }}<br>上轮 {{ lastRound }}</div>
      <span class="sp" />
      <div class="channel-ops">
        <button
          v-if="channel.running"
          type="button"
          class="btn btn-secondary btn-small"
          :disabled="channel.stopping"
          @click="emit('stop')"
        >{{ channel.stopping ? "停止中…" : "停止" }}</button>
        <button v-else-if="channel.pending" type="button" class="btn btn-secondary btn-small" disabled>启动中…</button>
        <button v-else type="button" class="btn btn-secondary btn-small" :disabled="!canStart" @click="emit('start')">启动</button>
        <button v-if="canClear" type="button" class="btn btn-ghost btn-small" @click="emit('clear')">清空</button>
        <button v-if="canRemove" type="button" class="btn btn-ghost btn-small" title="移除这个从未启动的通道" @click="emit('remove')">移除</button>
      </div>
    </div>

    <div class="channel-stats">
      <div><strong>{{ channel.pass_count }}</strong><span>通过</span></div>
      <div :class="{ bad: channel.fail_count > 0 }"><strong>{{ channel.fail_count }}</strong><span>失败</span></div>
      <div><strong>{{ clock(channel.elapsed_s) }}</strong><span>运行时长</span></div>
    </div>

    <p class="channel-now" :class="{ live: channel.running }">
      <template v-if="channel.pending">正在启动通道进程…</template>
      <template v-else-if="channel.running">正在执行：<b>{{ channel.current_step_name || "等待下一轮" }}</b></template>
      <template v-else>{{ channel.last_message || "尚未启动" }}</template>
    </p>

    <div v-if="Object.keys(channel.values).length" class="channel-values">
      <span v-for="(value, name) in channel.values" :key="name"><i>{{ name }}</i>{{ metric(value) }}</span>
    </div>

    <div v-if="idle" class="channel-flow">
      <span>流程</span>
      <select class="input" :value="channel.flow.custom ? channel.flow.script_id : ''" @change="onFlow">
        <option value="">跟随任务（{{ job.script.name }}）</option>
        <option v-for="script in scripts" :key="script.id" :value="script.id">
          {{ script.name }} · v{{ script.version }}
        </option>
      </select>
    </div>
    <p v-else class="channel-flow-readonly" :class="{ custom: channel.flow.custom }" :title="flowLabel">流程：{{ flowLabel }}</p>

    <div v-if="idle && flowComms.length" class="channel-comm">
      <label v-for="comm in flowComms" :key="comm.name">
        <span>{{ comm.label }}{{ comm.name !== comm.protocol ? `（${comm.name}）` : "" }}</span>
        <select class="input" :value="channel.comm[comm.name] || ''" @change="onComm(comm.name, $event)">
          <option value="">流程自带</option>
          <option v-for="option in comm.options.filter((item) => item.name !== comm.name)" :key="option.name" :value="option.name">
            {{ option.label }}（{{ option.name }}）
          </option>
        </select>
      </label>
      <p v-for="message in conflicts" :key="message" class="channel-warn">{{ message }}</p>
    </div>
  </article>
</template>

<style scoped>
.channel-card {
  display: flex; flex-direction: column; gap: 8px; min-width: 0;
  padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--card-grad); box-shadow: var(--shadow);
  transition: border-color .2s, box-shadow .2s;
}
/* 运行中：蓝色描边；失败/异常：红色描边 + 淡红底；通过：绿色描边 */
.channel-card.is-running { border-color: color-mix(in srgb, var(--running) 65%, transparent); }
.channel-card.is-bad { border-color: color-mix(in srgb, var(--fail) 60%, transparent); background: var(--fail-soft); }
.channel-card.is-pass { border-color: color-mix(in srgb, var(--pass) 45%, transparent); }

.channel-head { display: flex; align-items: center; gap: 8px; }
.channel-head b { font-size: 13px; font-weight: 700; letter-spacing: .3px; }
.channel-head .badge { height: 18px; padding: 0 6px; font-size: 10px; }
.detail-link { font-size: 11.5px; padding: 0 2px; }
.channel-sn { display: flex; align-items: center; gap: 8px; min-height: 20px; flex-wrap: wrap; }
.channel-sn strong { font-size: 12px; color: var(--text-2); overflow-wrap: anywhere; }
.channel-sn input { flex: 1; min-width: 120px; height: 26px; padding: 0 8px; font-size: 12px; }
.channel-sn-empty { color: var(--text-3); font-size: 12px; }

.channel-main { display: flex; align-items: center; gap: 10px; }
.ring { flex: none; display: block; }
.channel-cycles { color: var(--text-3); font-size: 11px; line-height: 1.55; }
.channel-ops { display: flex; flex-direction: column; gap: 5px; flex: none; }
.channel-ops .btn { min-width: 56px; }

/* 累计统计：通过 / 失败 / 运行时长（轮次在上方进度环旁边） */
.channel-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
.channel-stats > div { display: grid; gap: 1px; padding: 6px 9px; border-radius: 8px; background: var(--surface-2); border: 1px solid var(--border); }
.channel-stats strong { font-family: var(--mono); font-size: 14px; font-weight: 600; color: var(--text); }
.channel-stats span { color: var(--text-3); font-size: 10.5px; }
.channel-stats .bad strong { color: var(--fail); }

.channel-now { margin: 0; min-height: 17px; color: var(--text-2); font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
.channel-now.live { color: var(--running); }
.channel-now b { font-weight: 600; }

.channel-values { display: flex; flex-wrap: wrap; gap: 5px 6px; }
.channel-values span {
  display: inline-flex; align-items: baseline; gap: 6px; padding: 3px 8px;
  border: 1px solid var(--border); border-radius: 999px; background: var(--input-bg);
  font-family: var(--mono); font-size: 12px; color: var(--text);
}
.channel-values i { color: var(--text-3); font-size: 10.5px; font-style: normal; }

.channel-flow { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: center; gap: 8px; padding-top: 2px; border-top: 1px dashed var(--border); }
.channel-flow > span { color: var(--text-3); font-size: 11px; font-weight: 700; letter-spacing: .5px; }
.channel-flow select { padding: 5px 8px; font-size: 12px; color: var(--text); }
.channel-flow-readonly {
  margin: 0; padding-top: 2px; border-top: 1px dashed var(--border);
  color: var(--text-3); font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.channel-flow-readonly.custom { color: var(--primary-strong); }
.channel-comm { display: grid; gap: 6px; }
.channel-comm label { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.2fr); align-items: center; gap: 8px; }
.channel-comm label > span { color: var(--text-2); font-size: 11.5px; overflow-wrap: anywhere; }
.channel-comm select { padding: 5px 8px; font-size: 12px; color: var(--text); }
.channel-warn { margin: 0; color: var(--warning); font-size: 11.5px; line-height: 1.5; }
</style>
