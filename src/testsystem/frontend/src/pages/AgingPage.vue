<script setup lang="ts">
/**
 * 老化测试页：左侧老化任务列表，右侧是选中任务的通道看板。
 * - 流程在“流程编排”里编辑；这里新建任务时选流程、设老化参数和通道数；
 * - 每个通道默认跑任务的流程，也可以在通道卡片上单独另选别的流程；
 * - 扫码模式：扫一个 SN 自动上第一个空闲通道并启动；不扫码模式：用“全部启动”；
 * - 每个通道一个独立进程，卡片每 2 秒刷新；通道失败/异常时提示并报警（声音开关在顶栏）。
 */
import { computed, nextTick, onMounted, onUnmounted, ref } from "vue";
import AgingChannelCard from "../components/AgingChannelCard.vue";
import AgingChannelModal from "../components/AgingChannelModal.vue";
import AgingJobModal from "../components/AgingJobModal.vue";
import NavIcon from "../components/NavIcon.vue";
import { api, apiDownload } from "../lib/api";
import { agingBadgeClass, agingJobStatusLabels } from "../lib/constants";
import { formatTime, formatUptime } from "../lib/format";
import { playAlarm, playTick } from "../lib/sound";
import type { AgingChannel, AgingChannelEndpoint, AgingJob, AgingJobSummary, ScriptInfo } from "../lib/types";
import { confirmDialog } from "../stores/confirm";
import { clearToastKey, toast, toastOnce } from "../stores/toast";

const jobs = ref<AgingJobSummary[]>([]);
const job = ref<AgingJob | null>(null);
const selectedId = ref("");
const jobModalOpen = ref(false);
const editing = ref(false);
const detailNo = ref<number | null>(null);
const scanText = ref("");
const scanFeedback = ref<{ kind: "" | "ok" | "bad"; text: string }>({ kind: "", text: "" });
const scanInput = ref<HTMLInputElement | null>(null);
const adding = ref(false);
const addCount = ref(1);
const scripts = ref<ScriptInfo[]>([]);
const serialPorts = ref<{ device: string; description: string; hwid: string }[]>([]);
/** 上次轮询时的通道状态：用来发现“刚刚失败 / 刚刚完成”的通道再提示 */
let previous = new Map<number, AgingChannel>();
let jobTimer: number | undefined;
let listTimer: number | undefined;
let detailSeq = 0;
let listSeq = 0;
let selectionEpoch = 0;
let disposed = false;
interface ScanItem { jobId: string; sn: string; epoch: number }
const scanQueue: ScanItem[] = [];
let scanActive: ScanItem | null = null;
let scanDraining = false;

const detailChannel = computed(() => job.value?.channels.find((channel) => channel.channel_no === detailNo.value) ?? null);

/** 通道流程下拉里列的流程：启用中的（停用的流程设置时会 404，不列出来） */
const enabledScripts = computed(() => scripts.value.filter((script) => script.enabled));

/** 跨任务汇总（页头一排数字）：运行中的任务数 / 通道数 / 失败+异常通道数 */
const totals = computed(() => ({
  jobs: jobs.value.filter((item) => item.status === "RUNNING").length,
  running: jobs.value.reduce((sum, item) => sum + item.summary.running, 0),
  failed: jobs.value.reduce((sum, item) => sum + item.summary.fail, 0),
}));

/** 任务参数摘要（看板标题下的一排标签）：模式单独做成选中 chip，其余依次排开 */
const chips = computed(() => {
  const config = job.value?.config;
  if (!config) return [];
  const list = [
    { label: "模式", value: config.scan_mode ? "扫码" : "不扫码" },
    { label: "时长", value: config.duration_minutes ? formatUptime(config.duration_minutes * 60) : "不限" },
    { label: "间隔", value: `${config.interval_s} 秒` },
    { label: "次数", value: config.max_cycles ? `${config.max_cycles} 轮` : "不限" },
    { label: "失败处理", value: config.fail_policy === "stop" ? "遇失败即停" : `继续运行${config.fail_limit ? `（上限 ${config.fail_limit} 次）` : ""}` },
    { label: "监控变量", value: config.metrics.length ? config.metrics.join("、") : "自动收集数值变量" },
  ];
  const stop = config.stop_conditions;
  if (stop?.rules?.length) {
    const joiner = stop.mode === "all" ? " 且 " : " 或 ";
    const detail = stop.rules
      .map((rule) => `${rule.variable} ${rule.operator === "lte" ? "≤" : "≥"} ${rule.value}`)
      .join(joiner);
    list.push({ label: "停止条件", value: `${detail}${stop.cycles > 1 ? `（连续 ${stop.cycles} 轮）` : ""}` });
  }
  return list;
});

function isBad(status: string): boolean {
  return status === "FAIL" || status === "ERROR";
}

/** 左侧任务卡的一行摘要：模式 · 时长/次数 · 失败策略 */
function jobMode(item: AgingJobSummary): string {
  return item.config.max_cycles ? "次数模式" : "时长模式";
}
function jobDuration(item: AgingJobSummary): string {
  if (item.config.max_cycles) return `${item.config.max_cycles} 轮`;
  return item.config.duration_minutes ? formatUptime(item.config.duration_minutes * 60) : "不限时长";
}
function jobFail(item: AgingJobSummary): string {
  return item.config.fail_policy === "stop" ? "遇失败即停" : "失败继续";
}

/** 扫码模式的任务：光标放回扫码框，扫码枪即扫即上通道。 */
function focusScan() {
  if (job.value?.config.scan_mode) nextTick(() => scanInput.value?.focus());
}

async function loadJobs() {
  const ticket = ++listSeq;
  try {
    const list = await api<AgingJobSummary[]>("/api/aging/jobs");
    if (disposed || ticket !== listSeq) return;
    jobs.value = list;
    if (selectedId.value && !jobs.value.some((item) => item.id === selectedId.value)) select("");
    else if (!selectedId.value && jobs.value.length) select(jobs.value[0].id);
  } catch {
    // 列表轮询失败不打扰：下次再取
  }
}

function select(id: string) {
  detailSeq += 1;
  selectionEpoch += 1;
  scanQueue.length = 0;
  selectedId.value = id;
  job.value = null;
  previous = new Map();
  detailNo.value = null;
  scanFeedback.value = { kind: "", text: "" };
  adding.value = false;
  if (id) {
    void refreshJob();
    api<ScriptInfo[]>("/api/scripts").then((list) => {
      if (!disposed) scripts.value = list;
    }).catch(() => { /* 失败不打扰，下次选中再取 */ });
  }
}

async function refreshJob() {
  const id = selectedId.value;
  if (!id || document.visibilityState === "hidden" || disposed) return;
  const ticket = ++detailSeq;
  let latest: AgingJob;
  try {
    latest = await api<AgingJob>(`/api/aging/jobs/${id}`);
  } catch (error) {
    if (!disposed && id === selectedId.value && ticket === detailSeq) {
      toastOnce("aging-poll", `老化看板刷新失败：${(error as Error).message}`, "error");
    }
    return;
  }
  if (disposed || id !== selectedId.value || ticket !== detailSeq) return;
  clearToastKey("aging-poll");
  // 状态变化提示：进入失败/异常（报警）或通过。按“状态变了”判断，启动后一个轮询间隔内就失败的通道也报得出来
  for (const channel of latest.channels) {
    const old = previous.get(channel.channel_no);
    if (!old || channel.running || channel.pending || old.status === channel.status) continue;
    const label = `通道 ${channel.channel_no}${channel.sn ? `（${channel.sn}）` : ""}`;
    if (isBad(channel.status) && !isBad(old.status)) {
      toast(`${label} 老化${channel.status === "ERROR" ? "异常" : "失败"}：${channel.last_message || ""}`, "error");
      playAlarm();
    } else if (channel.status === "PASS" && old.status !== "PASS") {
      toast(`${label} 老化完成，全部通过`, "success");
    }
  }
  previous = new Map(latest.channels.map((channel) => [channel.channel_no, channel]));
  const firstLoad = job.value === null;
  job.value = latest;
  if (firstLoad) focusScan();
}

/** 执行一个通道/任务操作：失败弹错误，成功后立刻刷新看板与列表 */
async function run(request: () => Promise<unknown>, message = "") {
  try {
    await request();
    if (message) toast(message, "success");
    await Promise.all([refreshJob(), loadJobs()]);
  } catch (error) {
    toast((error as Error).message, "error");
  }
  focusScan();
}

function startChannel(no: number) {
  void run(() => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/start`, { method: "POST" }));
}

function stopChannel(no: number) {
  void run(() => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/stop`, { method: "POST" }));
}

async function clearChannel(no: number) {
  const ok = await confirmDialog({
    title: "清空通道",
    message: `清空通道 ${no}？会解绑 SN，并把轮次、失败统计清零；已经记录的轮次不删。`,
    confirmLabel: "清空",
    danger: true,
  });
  if (ok) await run(() => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/reset`, { method: "POST" }), `通道 ${no} 已清空`);
}

async function removeChannel(no: number) {
  const ok = await confirmDialog({
    title: "移除通道",
    message: `移除通道 ${no}？这个通道从未启动过；其余通道的编号不变。`,
    confirmLabel: "移除",
  });
  if (ok) await run(() => api(`/api/aging/jobs/${selectedId.value}/channels/${no}`, { method: "DELETE" }), `通道 ${no} 已移除`);
}

function setComm(no: number, mapping: Record<string, string>) {
  void run(() => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/comm`, { method: "PUT", body: { mapping } }));
}

function setEndpoint(no: number, endpoint: AgingChannelEndpoint) {
  void run(
    () => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/endpoint`, { method: "PUT", body: endpoint }),
    endpoint.mode ? `通道 ${no} 连接方式已保存` : `通道 ${no} 已恢复跟随流程自带通讯`,
  );
}

async function loadSerialPorts() {
  try {
    serialPorts.value = await api<{ device: string; description: string; hwid: string }[]>("/api/serial-ports");
  } catch {
    serialPorts.value = [];
  }
}

function setScript(no: number, scriptId: number | null) {
  void run(
    () => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/script`, { method: "PUT", body: { script_id: scriptId } }),
    scriptId ? `通道 ${no} 已切换流程` : `通道 ${no} 已恢复跟随任务流程`,
  );
}

function bindSn(no: number, sn: string) {
  void run(
    () => api(`/api/aging/jobs/${selectedId.value}/channels/${no}/sn`, { method: "POST", body: { sn } }),
    `通道 ${no} 已绑定 ${sn.trim()}，可以启动`,
  );
}

async function drainScans() {
  if (scanDraining) return;
  scanDraining = true;
  try {
    while (scanQueue.length && !disposed) {
      const item = scanQueue.shift()!;
      if (item.epoch !== selectionEpoch || item.jobId !== selectedId.value) continue;
      scanActive = item;
      try {
        const latest = await api<AgingJob>(`/api/aging/jobs/${item.jobId}/scan`, { method: "POST", body: { sn: item.sn } });
        if (disposed || item.epoch !== selectionEpoch || item.jobId !== selectedId.value) continue;
        detailSeq += 1;
        const channel = latest.channels.find((entry) => entry.sn === item.sn);
        job.value = latest;
        previous = new Map(latest.channels.map((entry) => [entry.channel_no, entry]));
        if (scanText.value.trim() === item.sn) scanText.value = "";
        playTick();
        scanFeedback.value = { kind: "ok", text: `${item.sn} 已上通道 ${channel?.channel_no ?? "?"}，开始老化` };
        nextTick(() => scanInput.value?.focus());
        void loadJobs();
      } catch (error) {
        if (disposed || item.epoch !== selectionEpoch || item.jobId !== selectedId.value) continue;
        scanFeedback.value = { kind: "bad", text: (error as Error).message };
        scanInput.value?.select();
      } finally {
        scanActive = null;
      }
    }
  } finally {
    scanDraining = false;
  }
}

function scan() {
  const sn = scanText.value.trim();
  const jobId = selectedId.value;
  if (!sn || !jobId) return;
  const duplicate = (scanActive?.jobId === jobId && scanActive.sn === sn)
    || scanQueue.some((item) => item.jobId === jobId && item.sn === sn);
  if (duplicate) return;
  scanQueue.push({ jobId, sn, epoch: selectionEpoch });
  void drainScans();
}

async function startAll() {
  try {
    const result = await api<{ started: number[]; skipped: { channel_no: number; message: string }[] }>(
      `/api/aging/jobs/${selectedId.value}/start-all`, { method: "POST" },
    );
    if (result.skipped.length) {
      toast(`通道 ${result.skipped.map((item) => item.channel_no).join("、")} 未启动：${result.skipped[0].message}`, result.started.length ? "" : "error");
    } else if (result.started.length) {
      toast(`已启动 ${result.started.length} 个通道`, "success");
    } else {
      toast("没有需要启动的通道");
    }
    await Promise.all([refreshJob(), loadJobs()]);
  } catch (error) {
    toast((error as Error).message, "error");
  }
  focusScan();
}

async function stopAll() {
  const running = job.value?.summary.running ?? 0;
  if (!running) return;
  const ok = await confirmDialog({
    title: "停止全部通道",
    message: `停止全部 ${running} 个运行中的通道？`,
    confirmLabel: "全部停止",
    danger: true,
  });
  if (ok) await run(() => api(`/api/aging/jobs/${selectedId.value}/stop-all`, { method: "POST" }));
}

async function addChannels() {
  if (adding.value) return;
  adding.value = true;
  await run(
    () => api(`/api/aging/jobs/${selectedId.value}/channels`, { method: "POST", body: { count: addCount.value } }),
    `已添加 ${addCount.value} 个通道`,
  );
  adding.value = false;
}

async function removeJob(item: AgingJobSummary) {
  const ok = await confirmDialog({
    title: "删除老化任务",
    message: `删除老化任务「${item.name}」？它的通道和全部轮次记录会一起删除，无法恢复。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  await run(async () => {
    await api(`/api/aging/jobs/${item.id}`, { method: "DELETE" });
    if (selectedId.value === item.id) select("");
  }, "老化任务已删除");
}

async function exportJob() {
  try {
    await apiDownload(`/api/aging/jobs/${selectedId.value}/export`, `aging-${job.value?.name ?? selectedId.value}.csv`);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function openCreate() {
  editing.value = false;
  jobModalOpen.value = true;
}

function openEdit() {
  editing.value = true;
  jobModalOpen.value = true;
}

async function onJobSaved(saved: AgingJob) {
  jobModalOpen.value = false;
  editing.value = false;
  await loadJobs();
  select(saved.id);
}

onMounted(() => {
  void loadJobs();
  void loadSerialPorts();
  jobTimer = window.setInterval(() => void refreshJob(), 2000);
  listTimer = window.setInterval(() => void loadJobs(), 8000);
});
onUnmounted(() => {
  disposed = true;
  detailSeq += 1;
  listSeq += 1;
  selectionEpoch += 1;
  scanQueue.length = 0;
  window.clearInterval(jobTimer);
  window.clearInterval(listTimer);
});
</script>

<template>
  <div>
    <div class="page-head">
      <h2>老化测试</h2>
      <div v-if="jobs.length" class="stat-strip">
        <span class="stat"><b>{{ totals.jobs }}</b>个任务运行中</span>
        <span class="stat"><b>{{ totals.running }}</b>个通道运行中</span>
        <span class="stat" :class="{ fail: totals.failed > 0 }"><b>{{ totals.failed }}</b>失败 / 异常</span>
      </div>
    </div>

    <div class="aging-layout">
      <aside class="card job-list">
        <b class="job-list-title">老化任务</b>
        <ul v-if="jobs.length" class="job-items">
          <li v-for="item in jobs" :key="item.id" :class="{ active: item.id === selectedId }" @click="select(item.id)">
            <strong>{{ item.name }}</strong>
            <span class="job-item-sub">{{ jobMode(item) }} · {{ jobDuration(item) }} · {{ jobFail(item) }}</span>
            <span class="job-item-sub">运行 {{ item.summary.running }}/{{ item.summary.total }} · 失败 {{ item.summary.fail }} · 失败轮次 {{ item.fails }}</span>
            <span class="job-item-meta">{{ formatTime(item.created_at) }}</span>
            <span class="badge" :class="agingBadgeClass[item.status]">{{ agingJobStatusLabels[item.status] }}</span>
            <button class="job-delete" type="button" title="删除任务" aria-label="删除任务" @click.stop="removeJob(item)">×</button>
          </li>
        </ul>
        <p v-else class="job-empty">还没有老化任务。点「新建任务」选一个测试流程开始。</p>
        <button class="btn btn-secondary btn-small job-create" type="button" @click="openCreate">＋ 新建任务</button>
      </aside>

      <section class="aging-main">
        <div v-if="!job" class="card aging-blank">
          <span class="blank-icon"><NavIcon name="aging" /></span>
          <h2>多通道并行老化</h2>
          <p>
            在“流程编排”里编辑好测试流程，这里新建老化任务：选流程、设循环间隔与运行时长、定通道数。
            每个通道是一个独立进程，各跑各的；扫码模式下扫一个 SN 就自动上一个通道并启动，曲线与轮次记录按 SN 留档。
          </p>
          <button class="btn btn-primary" type="button" @click="openCreate">新建老化任务</button>
        </div>

        <template v-else>
          <article class="card job-board">
            <div class="board-head">
              <b>{{ job.name }}</b>
              <span class="board-sub">{{ job.product_model }} · {{ job.script.name }} v{{ job.script.version }}</span>
              <span class="sp" />
              <button class="btn btn-ghost btn-small" type="button" @click="openEdit">修改参数</button>
              <button class="btn btn-secondary btn-small" type="button" @click="exportJob">导出 CSV</button>
              <input v-model.number="addCount" class="input add-count" type="number" min="1" max="64" step="1" title="一次添加的通道数（上限 64）">
              <button class="btn btn-secondary btn-small" type="button" :disabled="adding" @click="addChannels">＋ 添加通道</button>
            </div>

            <div class="board-chips">
              <span class="chip on">{{ job.config.scan_mode ? "扫码模式" : "不扫码模式" }}</span>
              <span v-for="chip in chips.slice(1)" :key="chip.label" class="chip">{{ chip.label }} {{ chip.value }}</span>
              <span class="sp" />
              <input
                v-if="job.config.scan_mode"
                ref="scanInput"
                v-model="scanText"
                class="input scan-input mono"
                autocomplete="off"
                spellcheck="false"
                maxlength="128"
                placeholder="扫码 SN 即上通道并启动"
                @keydown.enter.prevent="scan"
              >
              <button class="btn btn-primary btn-small" type="button" :disabled="job.channels.every((channel) => channel.running || channel.pending)" @click="startAll">全部启动</button>
              <button class="btn btn-secondary btn-small" type="button" :disabled="!job.summary.running" @click="stopAll">全部停止</button>
            </div>
            <p v-if="scanFeedback.text" class="scan-feedback" :class="scanFeedback.kind">{{ scanFeedback.text }}</p>
          </article>

          <div class="aging-kpis">
            <div class="kpi run"><div class="v num">{{ job.summary.running }}</div><div class="l">运行</div></div>
            <div class="kpi pass"><div class="v num">{{ job.summary.pass }}</div><div class="l">通过</div></div>
            <div class="kpi fail"><div class="v num">{{ job.summary.fail }}</div><div class="l">失败</div></div>
            <div class="kpi"><div class="v num">{{ job.summary.idle }}</div><div class="l">未开始</div></div>
            <div class="kpi"><div class="v num">{{ job.summary.stopped }}</div><div class="l">停止</div></div>
          </div>

          <div class="channel-grid">
            <AgingChannelCard
              v-for="channel in job.channels"
              :key="channel.channel_no"
              :channel="channel"
              :job="job"
              :scripts="enabledScripts"
              @start="startChannel(channel.channel_no)"
              @stop="stopChannel(channel.channel_no)"
              @clear="clearChannel(channel.channel_no)"
              @remove="removeChannel(channel.channel_no)"
              @detail="detailNo = channel.channel_no"
              @flow="setScript(channel.channel_no, $event)"
              @comm="setComm(channel.channel_no, $event)"
              @endpoint="setEndpoint(channel.channel_no, $event)"
              @refresh-ports="loadSerialPorts"
              @sn="bindSn(channel.channel_no, $event)"
            />
          </div>
        </template>
      </section>
    </div>

    <datalist id="aging-serial-port-options">
      <option v-for="item in serialPorts" :key="item.device" :value="item.device">{{ item.description }}</option>
    </datalist>
    <AgingJobModal :open="jobModalOpen" :job="editing ? job : null" @close="jobModalOpen = false" @saved="onJobSaved" />
    <AgingChannelModal v-if="job && detailChannel" :channel="detailChannel" :job="job" @close="detailNo = null" />
  </div>
</template>

<style scoped>
.page-head { margin-bottom: 14px; display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 18px; }
.page-head h2 { font-size: 20px; font-weight: 600; letter-spacing: .02em; }
.stat-strip { display: flex; align-items: baseline; gap: 16px; }
.stat { color: var(--text-3); font-size: 12px; white-space: nowrap; }
.stat b { margin-right: 4px; color: var(--text); font-family: var(--mono); font-size: 16px; font-weight: 700; }
.stat.fail b { color: var(--fail); }
.aging-layout { display: flex; gap: 14px; align-items: flex-start; }

/* 左侧：250px 任务卡 */
.job-list { width: 250px; flex: none; padding: 12px; position: sticky; top: calc(var(--topbar-h) + 16px); }
.job-list-title { display: block; font-size: 12.5px; margin-bottom: 8px; }
.job-items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; max-height: calc(100vh - 260px); overflow-y: auto; }
.job-items li {
  position: relative; display: grid; gap: 2px; padding: 9px 26px 9px 10px;
  border: 1px solid transparent; border-radius: 8px; cursor: pointer;
  transition: border-color .15s, background .15s;
}
.job-items li:hover { background: var(--surface-2); }
.job-items li.active { border-color: var(--primary-border); background: var(--primary-soft); }
.job-items strong { font-size: 12.5px; font-weight: 600; overflow-wrap: anywhere; }
.job-item-sub { color: var(--text-3); font-size: 10.5px; overflow-wrap: anywhere; }
.job-item-meta { color: var(--text-4); font-size: 10px; font-variant-numeric: tabular-nums; }
.job-items .badge { height: 18px; padding: 0 6px; font-size: 10px; margin-top: 4px; width: max-content; }
.job-delete {
  position: absolute; top: 6px; right: 6px; width: 18px; height: 18px; padding: 0;
  border-radius: 5px; background: transparent; color: var(--text-3); font-size: 14px; line-height: 1; opacity: 0;
}
.job-items li:hover .job-delete, .job-items li.active .job-delete { opacity: 1; }
.job-delete:hover { background: var(--fail-soft); color: var(--fail); }
.job-empty { margin: 0 0 8px; padding: 4px; color: var(--text-3); font-size: 12px; line-height: 1.6; }
.job-create { width: 100%; margin-top: 6px; }

/* 右侧：看板 + KPI + 通道网格 */
.aging-main { flex: 1; min-width: 0; display: grid; gap: 12px; align-content: start; }
.aging-blank { display: grid; justify-items: center; gap: 12px; padding: 56px 28px; text-align: center; }
.aging-blank .blank-icon { display: grid; place-items: center; width: 56px; height: 56px; border-radius: 16px; background: var(--primary-soft); color: var(--primary); }
.aging-blank .blank-icon svg { width: 28px; height: 28px; }
.aging-blank h2 { margin: 0; font-size: 18px; }
.aging-blank p { max-width: 560px; margin: 0; color: var(--text-2); font-size: 13px; line-height: 1.7; }

.job-board { padding: 0; overflow: hidden; }
.board-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 10px 15px; border-bottom: 1px solid var(--border); }
.board-head b { font-size: 13.5px; }
.board-sub { color: var(--text-3); font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.add-count { width: 52px; height: 28px; padding: 0 6px; font-size: 12px; text-align: center; }
.board-chips { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 10px 15px; }
.chip {
  display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
  border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2);
  color: var(--text-2); font-size: 11.5px; white-space: nowrap;
}
.chip.on { background: var(--primary-soft); border-color: var(--primary-border); color: var(--primary-strong); }
.scan-input { width: 220px; max-width: 100%; height: 28px; padding: 0 9px; font-size: 12px; }
.scan-feedback { margin: -4px 15px 10px; font-size: 12px; }
.scan-feedback.ok { color: var(--pass); }
.scan-feedback.bad { color: var(--fail); }

.aging-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; }
.kpi { padding: 10px 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); }
.kpi .v { font-size: 22px; font-weight: 700; line-height: 1.2; }
.kpi .l { margin-top: 2px; color: var(--text-3); font-size: 11px; }
.kpi.run .v { color: var(--running); }
.kpi.pass .v { color: var(--pass); }
.kpi.fail .v { color: var(--fail); }

.channel-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(280px, 100%), 1fr)); gap: 12px; }

@media (max-width: 1100px) {
  .aging-layout { flex-direction: column; }
  .job-list { width: 100%; position: static; }
  .job-items { max-height: 320px; }
}
</style>
