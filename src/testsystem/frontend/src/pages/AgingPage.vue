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
import { api } from "../lib/api";
import { agingBadgeClass, agingJobStatusLabels } from "../lib/constants";
import { formatTime, formatUptime } from "../lib/format";
import { playAlarm, playTick } from "../lib/sound";
import type { AgingChannel, AgingJob, AgingJobSummary, ScriptInfo } from "../lib/types";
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
/** 通道上可选的流程（“流程编排”里启用着的）；选中任务时刷新一次，改完流程切回来就能看到 */
const scripts = ref<ScriptInfo[]>([]);
/** 上次轮询时的通道状态：用来发现“刚刚失败 / 刚刚完成”的通道再提示 */
let previous = new Map<number, AgingChannel>();
let jobTimer: number | undefined;
let listTimer: number | undefined;

const detailChannel = computed(() => job.value?.channels.find((channel) => channel.channel_no === detailNo.value) ?? null);

/** 通道流程下拉里列的流程：启用中的（停用的流程设置时会 404，不列出来） */
const enabledScripts = computed(() => scripts.value.filter((script) => script.enabled));

/** 工具条上的汇总：运行中的任务数 / 通道数 / 失败通道数 */
const totals = computed(() => ({
  jobs: jobs.value.filter((item) => item.status === "RUNNING").length,
  running: jobs.value.reduce((sum, item) => sum + item.summary.running, 0),
  failed: jobs.value.reduce((sum, item) => sum + item.summary.fail, 0),
}));

/** 任务参数摘要（看板标题下的一排标签） */
const chips = computed(() => {
  const config = job.value?.config;
  if (!config) return [];
  const list = [
    { label: "模式", value: config.scan_mode ? "扫码" : "不扫码" },
    { label: "循环间隔", value: `${config.interval_s} 秒` },
    { label: "运行时长", value: config.duration_minutes ? formatUptime(config.duration_minutes * 60) : "不限" },
    { label: "循环次数", value: config.max_cycles ? `${config.max_cycles} 轮` : "不限" },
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

/** 扫码模式的任务：光标放回扫码框，扫码枪即扫即上通道。 */
function focusScan() {
  if (job.value?.config.scan_mode) nextTick(() => scanInput.value?.focus());
}

async function loadJobs() {
  try {
    jobs.value = await api<AgingJobSummary[]>("/api/aging/jobs");
    if (selectedId.value && !jobs.value.some((item) => item.id === selectedId.value)) select("");
    else if (!selectedId.value && jobs.value.length) select(jobs.value[0].id);
  } catch {
    // 列表轮询失败不打扰：下次再取
  }
}

function select(id: string) {
  selectedId.value = id;
  job.value = null;
  previous = new Map();
  detailNo.value = null;
  scanFeedback.value = { kind: "", text: "" };
  adding.value = false;
  if (id) {
    void refreshJob();
    api<ScriptInfo[]>("/api/scripts").then((list) => (scripts.value = list)).catch(() => { /* 失败不打扰，下次选中再取 */ });
  }
}

async function refreshJob() {
  const id = selectedId.value;
  if (!id || document.visibilityState === "hidden") return;
  let latest: AgingJob;
  try {
    latest = await api<AgingJob>(`/api/aging/jobs/${id}`);
  } catch (error) {
    toastOnce("aging-poll", `老化看板刷新失败：${(error as Error).message}`, "error");
    return;
  }
  clearToastKey("aging-poll");
  if (id !== selectedId.value) return;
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

async function scan() {
  const sn = scanText.value.trim();
  if (!sn) return;
  try {
    const latest = await api<AgingJob>(`/api/aging/jobs/${selectedId.value}/scan`, { method: "POST", body: { sn } });
    const channel = latest.channels.find((item) => item.sn === sn);
    job.value = latest;
    previous = new Map(latest.channels.map((item) => [item.channel_no, item]));
    scanText.value = "";
    playTick();
    scanFeedback.value = { kind: "ok", text: `${sn} 已上通道 ${channel?.channel_no ?? "?"}，开始老化` };
    nextTick(() => scanInput.value?.focus());
    void loadJobs();
  } catch (error) {
    scanFeedback.value = { kind: "bad", text: (error as Error).message };
    scanInput.value?.select();
  }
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

function exportJob() {
  const link = document.createElement("a");
  link.href = `/api/aging/jobs/${selectedId.value}/export`;
  link.download = `aging-${job.value?.name ?? selectedId.value}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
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
  jobTimer = window.setInterval(() => void refreshJob(), 2000);
  listTimer = window.setInterval(() => void loadJobs(), 8000);
});
onUnmounted(() => {
  window.clearInterval(jobTimer);
  window.clearInterval(listTimer);
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>老化测试</h2>
        <p>多通道并行循环执行测试流程，每个通道一个独立进程，可以各跑各的流程；扫码模式下扫一个 SN 就自动上通道并启动。</p>
      </div>
      <div class="toolbar-actions">
        <div v-if="jobs.length" class="stat-strip">
          <span class="stat"><b>{{ totals.jobs }}</b>个任务运行中</span>
          <span class="stat"><b>{{ totals.running }}</b>个通道运行中</span>
          <span class="stat" :class="{ fail: totals.failed > 0 }"><b>{{ totals.failed }}</b>失败 / 异常</span>
        </div>
        <button class="btn btn-primary" type="button" @click="openCreate"><NavIcon name="plus" />新建老化任务</button>
      </div>
    </div>

    <div class="aging-layout">
      <aside class="card job-list">
        <div class="card-header">
          <div><span class="eyebrow">BURN-IN JOBS</span><h2>老化任务</h2></div>
          <span class="count-badge">{{ jobs.length }}</span>
        </div>
        <ul v-if="jobs.length" class="job-items">
          <li v-for="item in jobs" :key="item.id" :class="{ active: item.id === selectedId }" @click="select(item.id)">
            <div class="job-item-head">
              <strong>{{ item.name }}</strong>
              <span class="badge" :class="agingBadgeClass[item.status]">{{ agingJobStatusLabels[item.status] }}</span>
            </div>
            <span class="job-item-meta">{{ item.product_model }} · {{ item.script.name }} v{{ item.script.version }}</span>
            <span class="job-item-meta">
              运行 {{ item.summary.running }}/{{ item.summary.total }} · 失败 {{ item.summary.fail }} · 失败轮次 {{ item.fails }}
            </span>
            <span class="job-item-meta">{{ formatTime(item.created_at) }}</span>
            <button class="job-delete" type="button" title="删除任务" aria-label="删除任务" @click.stop="removeJob(item)">×</button>
          </li>
        </ul>
        <p v-else class="job-empty">还没有老化任务。点右上角的「新建老化任务」，选一个测试流程开始。</p>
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
              <div class="board-title">
                <h2>{{ job.name }}</h2>
                <p>{{ job.product_model }} · 默认流程 {{ job.script.name }} v{{ job.script.version }} · {{ job.steps.length }} 个测试项 · 建任务人 {{ job.operator }}</p>
              </div>
              <div class="board-actions">
                <button class="btn btn-ghost btn-small" type="button" @click="openEdit">修改参数</button>
                <button class="btn btn-ghost btn-small" type="button" @click="exportJob">导出 CSV</button>
                <button class="btn btn-ghost btn-small" type="button" @click="adding = !adding">添加通道</button>
              </div>
            </div>

            <div class="job-chips">
              <span v-for="chip in chips" :key="chip.label"><i>{{ chip.label }}</i>{{ chip.value }}</span>
            </div>

            <form v-if="job.config.scan_mode" class="aging-scan" :class="{ spaced: scanFeedback.text }" @submit.prevent="scan">
              <span class="scan-icon"><NavIcon name="scan" /></span>
              <input
                ref="scanInput"
                v-model="scanText"
                class="input"
                autocomplete="off"
                spellcheck="false"
                maxlength="128"
                placeholder="扫描或输入 SN，按 Enter 上通道开始老化"
              >
              <button class="btn btn-secondary" type="submit">上通道</button>
              <span v-if="scanFeedback.text" class="scan-feedback" :class="scanFeedback.kind">{{ scanFeedback.text }}</span>
            </form>

            <form v-if="adding" class="add-row" @submit.prevent="addChannels">
              <label for="aging-add-count">添加</label>
              <input id="aging-add-count" v-model.number="addCount" class="input" type="number" min="1" max="64" step="1">
              <span>个通道（上限 64）</span>
              <button class="btn btn-secondary btn-small" type="submit">添加</button>
              <button class="btn btn-ghost btn-small" type="button" @click="adding = false">取消</button>
            </form>

            <div class="board-foot">
              <div class="board-kpis">
                <div class="tone-running"><strong>{{ job.summary.running }}</strong><span>运行中</span></div>
                <div class="tone-pass"><strong>{{ job.summary.pass }}</strong><span>通过</span></div>
                <div class="tone-fail" :class="{ alert: job.summary.fail > 0 }"><strong>{{ job.summary.fail }}</strong><span>失败 / 异常</span></div>
                <div><strong>{{ job.summary.idle }}</strong><span>未开始</span></div>
                <div><strong>{{ job.summary.stopped }}</strong><span>已停止 / 中断</span></div>
              </div>
              <div class="board-bulk">
                <button class="btn btn-primary" type="button" :disabled="job.channels.every((channel) => channel.running || channel.pending)" @click="startAll">全部启动</button>
                <button class="btn btn-danger" type="button" :disabled="!job.summary.running" @click="stopAll">全部停止</button>
              </div>
            </div>
          </article>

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
              @sn="bindSn(channel.channel_no, $event)"
            />
          </div>
        </template>
      </section>
    </div>

    <AgingJobModal :open="jobModalOpen" :job="editing ? job : null" @close="jobModalOpen = false" @saved="onJobSaved" />
    <AgingChannelModal v-if="job && detailChannel" :channel="detailChannel" :job="job" @close="detailNo = null" />
  </div>
</template>

<style scoped>
.page-toolbar .btn :deep(svg) { width: 15px; height: 15px; }
.aging-layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); gap: 18px; align-items: start; }

/* 左侧：任务列表 */
.job-list { display: flex; flex-direction: column; gap: 12px; padding: 14px; position: sticky; top: calc(var(--topbar-h) + 16px); }
.job-list .card-header { padding: 4px 4px 10px; }
.job-items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; max-height: calc(100vh - 290px); overflow-y: auto; }
.job-items li {
  position: relative; display: grid; gap: 3px; padding: 10px 30px 10px 12px;
  border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2);
  cursor: pointer; transition: border-color .15s, background .15s;
}
.job-items li:hover { border-color: var(--border-strong); }
.job-items li.active { border-color: var(--primary-border); background: var(--primary-soft); }
.job-item-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.job-item-head strong { font-size: 13px; overflow-wrap: anywhere; }
.job-item-meta { color: var(--text-3); font-size: 11.5px; overflow-wrap: anywhere; }
.job-delete {
  position: absolute; top: 6px; right: 6px; width: 20px; height: 20px; padding: 0;
  border-radius: 5px; background: transparent; color: var(--text-3); font-size: 15px; line-height: 1; opacity: 0;
}
.job-items li:hover .job-delete, .job-items li.active .job-delete { opacity: 1; }
.job-delete:hover { background: var(--fail-soft); color: var(--fail); }
.job-empty { margin: 0; padding: 4px; color: var(--text-3); font-size: 12.5px; line-height: 1.6; }

/* 右侧：空状态 / 看板 */
.aging-main { display: grid; gap: 16px; min-width: 0; }
.aging-blank { display: grid; justify-items: center; gap: 12px; padding: 56px 28px; text-align: center; }
.aging-blank .blank-icon { display: grid; place-items: center; width: 56px; height: 56px; border-radius: 16px; background: var(--primary-soft); color: var(--primary); }
.aging-blank .blank-icon svg { width: 28px; height: 28px; }
.aging-blank h2 { margin: 0; font-size: 18px; }
.aging-blank p { max-width: 560px; margin: 0; color: var(--text-2); font-size: 13px; line-height: 1.7; }

.job-board { display: grid; gap: 12px; padding: 18px 20px 16px; }
.board-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; flex-wrap: wrap; }
.board-title h2 { font-size: 17px; }
.board-title p { margin: 3px 0 0; color: var(--text-3); font-size: 12px; }
.board-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.job-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.job-chips span {
  display: inline-flex; align-items: baseline; gap: 6px; padding: 4px 10px;
  border: 1px solid var(--border); border-radius: 999px; background: var(--surface-3); font-size: 12px;
}
.job-chips i { color: var(--text-3); font-size: 10.5px; font-style: normal; }

.aging-scan { position: relative; display: flex; align-items: center; gap: 10px; }
.aging-scan .scan-icon { display: grid; place-items: center; width: 36px; height: 40px; border-radius: 8px; background: var(--surface-3); color: var(--text-2); }
.aging-scan .scan-icon svg { width: 18px; height: 18px; }
.aging-scan input { flex: 1; height: 40px; font-family: var(--font-mono); font-size: 14px; }
.scan-feedback { position: absolute; left: 46px; top: calc(100% + 4px); font-size: 12px; }
.scan-feedback.ok { color: var(--pass); }
.scan-feedback.bad { color: var(--fail); }
.aging-scan.spaced { margin-bottom: 16px; }

.add-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px 10px; border: 1px dashed var(--border-strong); border-radius: 8px; font-size: 12.5px; color: var(--text-2); }
.add-row input { width: 64px; padding: 5px 8px; color: var(--text); }

.board-foot { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; margin-top: 6px; padding-top: 14px; border-top: 1px solid var(--border); }
.board-kpis { display: flex; flex-wrap: wrap; gap: 10px; }
.board-kpis > div { display: grid; gap: 1px; min-width: 86px; padding: 8px 14px; border: 1px solid var(--border); border-left: 3px solid var(--tone, var(--border-strong)); border-radius: 8px; background: var(--surface-2); }
.board-kpis strong { font-family: var(--font-mono); font-size: 18px; font-weight: 600; line-height: 1.1; }
.board-kpis span { color: var(--text-3); font-size: 11px; }
.board-kpis .tone-running { --tone: var(--running); }
.board-kpis .tone-pass { --tone: var(--pass); }
.board-kpis .tone-fail { --tone: var(--fail); }
.board-kpis .alert { border-color: color-mix(in srgb, var(--fail) 50%, transparent); background: var(--fail-soft); }
.board-kpis .alert strong { color: var(--fail); }
.board-bulk { display: flex; flex-wrap: wrap; gap: 10px; }

.channel-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); gap: 14px; }

@media (max-width: 1100px) {
  .aging-layout { grid-template-columns: 1fr; }
  .job-list { position: static; }
  .job-items { max-height: 320px; }
}
</style>
