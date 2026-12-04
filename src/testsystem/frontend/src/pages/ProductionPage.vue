<script setup lang="ts">
/** 生产执行台：扫码开工、运行状态轮询、单步调试入口与逐项结果展示的主操作页。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { displayValue, formatDuration, formatTime, mesStatusText } from "../lib/format";
import type { DashboardData, RunItem, ScanResult, ScriptInfo, TestRun } from "../lib/types";
import { previewTestNodes } from "../flow/preview";
import StatusBadge from "../components/StatusBadge.vue";
import NavIcon from "../components/NavIcon.vue";
import { data, loadMasterData, loadScripts, loadStationSettings } from "../stores/data";
import { openReport, modals } from "../stores/modals";
import { session } from "../stores/session";
import { toast } from "../stores/toast";

/**
 * 生产测试执行台：产品/工站/流程三级索引 → 扫码绑定 → 开始测试 → 轮询结果。
 * 选择规则与旧版一致：候选流程为全部启用流程；工站候选来自主数据（含“不限工站”）；
 * 产品 + 工站精确匹配出测试流程。
 */

const dashboard = ref<DashboardData | null>(null);
const selectedProduct = ref<string | null>(null);
const selectedStation = ref("");
const selectedScriptId = ref<number | null>(null);
const sn = ref("");
const scan = ref<ScanResult | null>(null);
const scanFeedback = ref<{ kind: "" | "success" | "error"; message: string; reportId?: string }>({ kind: "", message: "SN 将与本次测试脚本快照和唯一报告绑定" });
const run = ref<TestRun | null>(null);
const snInput = ref<HTMLInputElement | null>(null);
let pollTimer = 0;
// 轮询令牌：清空执行台/离开页面时递增，使在途请求与已排队的下一次轮询全部作废
let pollToken = 0;
// 开始测试的提交锁：双击/F2 连按只发一次 POST，避免第二个请求被 409 误报为“工位忙”
const starting = ref(false);

// ---------- 索引候选（与旧 app.js 同一套规则） ----------

const candidates = computed(() => data.scripts.filter((script) => script.enabled));

/** 产品候选：启用主数据产品在前，已有启用流程但不在主数据的型号附加在末尾。 */
const productOptions = computed(() => {
  const enabled = data.master.products.filter((item) => item.enabled);
  const options = enabled.map((item) => ({ code: item.code, label: `${item.code} · ${item.name}` }));
  candidates.value.forEach((script) => {
    if (!options.some((option) => option.code === script.product_model)) {
      const known = data.master.products.find((item) => item.code === script.product_model);
      const suffix = data.master.products.length ? (known ? "（已停用）" : " · 不在主数据") : "";
      options.push({ code: script.product_model, label: `${script.product_model}${suffix}` });
    }
  });
  return options;
});

/** 工站候选：主数据启用工站 + “不限工站”（产品有未绑定工站的流程时）+ 流程绑定的主数据外工站。 */
const stationOptions = computed(() => {
  const productScripts = selectedProduct.value
    ? candidates.value.filter((script) => script.product_model === selectedProduct.value)
    : [];
  const enabledStations = data.master.stations.filter((item) => item.enabled);
  if (!enabledStations.length) {
    return [...new Set(productScripts.map((script) => script.station_code || ""))];
  }
  const stations = enabledStations.map((item) => item.code);
  if (productScripts.some((script) => !(script.station_code || ""))) stations.unshift("");
  productScripts.forEach((script) => {
    const code = script.station_code || "";
    if (code && !stations.includes(code)) stations.push(code);
  });
  return stations;
});

function stationLabel(code: string): string {
  if (!code) return "不限工站";
  const known = data.master.stations.find((item) => item.enabled && item.code === code);
  return known ? `${code} · ${known.name}` : code;
}

const matches = computed(() =>
  candidates.value.filter((script) =>
    script.product_model === selectedProduct.value && (script.station_code || "") === (selectedStation.value || "")));

const currentScript = computed<ScriptInfo | null>(() =>
  data.scripts.find((script) => script.id === selectedScriptId.value) || null);

/** 选择收敛：数据源或选择变化后，保证三级选择都落在合法候选上（对应旧 renderProductionPicker 的修正逻辑）。 */
function ensureSelection() {
  const products = productOptions.value.map((option) => option.code);
  if (products.length && !products.includes(selectedProduct.value ?? "")) {
    selectedProduct.value = products[0];
    selectedStation.value = "";
    selectedScriptId.value = null;
  }
  const stations = stationOptions.value;
  if (!stations.includes(selectedStation.value || "")) {
    const preferred = data.settings?.station_id || "";
    selectedStation.value = stations.includes(preferred) ? preferred : (stations[0] || "");
    selectedScriptId.value = null;
  }
  if (!matches.value.some((item) => item.id === selectedScriptId.value)) {
    selectedScriptId.value = matches.value[0]?.id || null;
  }
}

watch([productOptions, stationOptions, matches], ensureSelection);

function onProductChange() {
  const stations = stationOptions.value;
  const preferred = data.settings?.station_id && stations.includes(data.settings.station_id)
    ? data.settings.station_id
    : stations[0] || "";
  if (!stations.includes(selectedStation.value)) selectedStation.value = preferred;
  ensureSelection();
  resetConsole();
}

function onStationChange() {
  ensureSelection();
  resetConsole();
}

function onFlowChange() {
  ensureSelection();
  resetConsole();
}

// ---------- 执行台状态 ----------

const running = computed(() => run.value?.status === "RUNNING");
const pickersDisabled = computed(() => running.value || starting.value);

/** 未运行时的测试项预览（PENDING）；运行中显示运行明细。 */
const tableItems = computed<RunItem[]>(() => {
  if (run.value) return run.value.items;
  const script = currentScript.value;
  if (!script) return [];
  return previewTestNodes(script.definition).map((step) => ({
    name: step.name,
    status: "PENDING",
    expected: step.actions?.find((action) => action.type === "assert")?.expected,
  }));
});

const progress = computed(() => {
  if (!run.value) return 0;
  const completed = run.value.items.filter((item) => ["PASS", "FAIL"].includes(item.status)).length;
  return run.value.items.length ? (completed / run.value.items.length) * 100 : 0;
});

const overallBadge = computed(() => {
  if (run.value) return run.value.status;
  return scan.value ? "BOUND" : "READY";
});

const unitStatus = computed(() => {
  if (!run.value) return { className: "", ring: "READY", text: "等待开始测试" };
  const status = run.value.status;
  return {
    className: status.toLowerCase(),
    ring: status === "RUNNING" ? "TESTING" : status,
    text: status === "RUNNING" ? "正在执行产品测试" : status === "PASS" ? "全部测试项通过" : "测试未通过，请查看失败项",
  };
});

const bannerFlow = computed(() => {
  const script = currentScript.value;
  if (script) {
    return { name: script.name, meta: `流程 v${script.version} · ${previewTestNodes(script.definition).length} 个测试项`, noMatch: false };
  }
  return {
    name: productOptions.value.length ? "该产品在当前工站下没有绑定的测试流程" : "暂无可用流程，请在流程编排中创建并启用",
    meta: "",
    noMatch: true,
  };
});

// ---------- 数据加载与运行控制 ----------

async function loadDashboard() {
  try {
    dashboard.value = await api<DashboardData>("/api/dashboard");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 加载流程列表并确定默认选中项：优先保持当前选中，其次绑定终端工站的流程，最后第一个启用流程。 */
async function initScripts() {
  await loadScripts();
  const list = candidates.value;
  let script = list.find((item) => item.id === selectedScriptId.value);
  if (!script) {
    const station = data.settings?.station_id || "";
    script = (selectedProduct.value && matches.value[0])
      || list.find((item) => station && item.station_code === station)
      || list[0]
      || undefined;
  }
  selectedScriptId.value = script ? script.id : null;
  selectedProduct.value = script ? script.product_model : null;
  selectedStation.value = script ? (script.station_code || "") : "";
  ensureSelection();
}

function resetConsole() {
  stopPolling();
  run.value = null;
  scan.value = null;
  sn.value = "";
  scanFeedback.value = { kind: "", message: "SN 将与本次测试脚本快照和唯一报告绑定" };
  snInput.value?.focus();
}

/** 扫码预检：提交 SN、流程与所选工站，展示能否开始及原因；有活动运行时恢复该运行。 */
async function scanSn() {
  const value = sn.value.trim();
  const script = currentScript.value;
  if (!value) { toast("请先扫描或输入 SN", "error"); return; }
  if (!script) { toast("没有可用的测试流程", "error"); return; }
  scanFeedback.value = { kind: "", message: "正在校验 SN 与报告唯一性…" };
  try {
    const result = await api<ScanResult>("/api/test-runs/scan", {
      method: "POST",
      body: { sn: value, script_id: script.id, station: selectedStation.value || undefined },
    });
    scan.value = result;
    sn.value = result.sn;
    scanFeedback.value = result.report
      ? { kind: result.can_start ? "success" : "error", message: result.message, reportId: result.report.id }
      : { kind: result.can_start ? "success" : "error", message: result.message };
    if (result.active_run_id) await resumeRun(result.active_run_id);
  } catch (error) {
    scan.value = null;
    scanFeedback.value = { kind: "error", message: (error as Error).message };
  }
}

/** 开始测试：创建运行（携带所选工站）、锁定选择器并开始轮询。 */
async function startTest() {
  if (!scan.value?.can_start || running.value || starting.value) return;
  const script = currentScript.value;
  const operator = session.user?.username || "";
  if (!operator) { toast("请填写测试操作员", "error"); return; }
  starting.value = true;
  try {
    const token = pollToken;
    const created = await api<TestRun>("/api/test-runs", {
      method: "POST",
      body: { sn: scan.value.sn, script_id: script!.id, operator, station: selectedStation.value || undefined },
    });
    if (token !== pollToken) return; // 请求期间执行台已被清空
    run.value = created;
    scanFeedback.value = { kind: "", message: `正在测试 ${created.sn}，请勿断开产品连接` };
    pollRun();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    starting.value = false;
  }
}

/** 停止轮询并作废在途响应：清空执行台、离开页面、恢复其他运行时调用。 */
function stopPolling() {
  pollToken += 1;
  window.clearTimeout(pollTimer);
}

/** 轮询运行状态：执行中每 450ms 一次；完成时提示结果并刷新仪表盘；失败退避到 1500ms。 */
async function pollRun() {
  if (!run.value || run.value.status !== "RUNNING") return;
  const token = pollToken;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}`);
    if (token !== pollToken) return;
    run.value = result;
    if (result.status === "RUNNING") {
      scanFeedback.value = { kind: "", message: `正在测试 ${result.sn}，请勿断开产品连接` };
      pollTimer = window.setTimeout(pollRun, 450);
    } else {
      scanFeedback.value = {
        kind: result.status === "PASS" ? "success" : "error",
        message: `测试完成，报告 ${result.report_no} 已与 ${result.sn} 一对一绑定`,
        reportId: result.report_id || undefined,
      };
      toast(`${result.sn} 测试完成：${result.status}`, result.status === "PASS" ? "success" : "error");
      data.reportsVersion += 1;
      loadDashboard();
    }
  } catch (error) {
    if (token !== pollToken) return;
    toast(`状态刷新失败：${(error as Error).message}`, "error");
    pollTimer = window.setTimeout(pollRun, 1500);
  }
}

/** 恢复运行：页面刷新或扫码发现活动运行时，重建选中项与轮询。 */
async function resumeRun(runId: string) {
  stopPolling();
  const token = pollToken;
  const result = await api<TestRun>(`/api/test-runs/${runId}`);
  if (token !== pollToken) return;
  run.value = result;
  selectedScriptId.value = result.script_id;
  const boundScript = data.scripts.find((item) => item.id === result.script_id);
  selectedProduct.value = boundScript ? boundScript.product_model : result.product_model;
  selectedStation.value = boundScript ? (boundScript.station_code || "") : "";
  ensureSelection();
  sn.value = result.sn;
  scanFeedback.value = result.status === "RUNNING"
    ? { kind: "", message: `正在测试 ${result.sn}，请勿断开产品连接` }
    : { kind: result.status === "PASS" ? "success" : "error", message: `测试完成，报告 ${result.report_no} 已与 ${result.sn} 一对一绑定`, reportId: result.report_id || undefined };
  if (result.status === "RUNNING") pollRun();
}

/** F2 快捷键开始测试（报告弹窗打开时不触发）。 */
function onKeydown(event: KeyboardEvent) {
  if (event.key === "F2" && !modals.reportId) {
    event.preventDefault();
    startTest();
  }
}

onMounted(async () => {
  window.addEventListener("keydown", onKeydown);
  // 先同步清空执行台再加载数据：避免加载期间操作员已扫码的 SN 被 resetConsole 覆盖
  resetConsole();
  await Promise.all([
    loadStationSettings().catch((error) => toast((error as Error).message, "error")),
    loadMasterData(),
    initScripts().catch((error) => toast((error as Error).message, "error")),
  ]);
  loadDashboard();
  try {
    const active = await api<TestRun | null>("/api/test-runs/active");
    if (active) await resumeRun(active.id);
  } catch { /* 无活动运行或探测失败均可忽略 */ }
});

onUnmounted(() => {
  window.removeEventListener("keydown", onKeydown);
  stopPolling();
});
</script>

<template>
  <div>
    <!-- 指标卡带：今日测试 / 一次通过率 / 累计报告 / 累计失败，左侧色调光条 + hover 上浮 -->
    <div class="metrics-grid">
      <article class="metric-card tone-gold">
        <span class="metric-icon"><NavIcon name="bolt" /></span>
        <span class="metric-label">今日测试</span>
        <strong>{{ dashboard?.today ?? 0 }}</strong>
        <small>产品数量</small>
      </article>
      <article class="metric-card tone-green">
        <span class="metric-icon"><NavIcon name="check-circle" /></span>
        <span class="metric-label">今日一次通过率</span>
        <strong>{{ dashboard?.today ? `${((dashboard.today_passed / dashboard.today) * 100).toFixed(1)}%` : "—" }}</strong>
        <small>{{ dashboard?.today_passed ?? 0 }} 项通过</small>
      </article>
      <article class="metric-card tone-sky">
        <span class="metric-icon"><NavIcon name="layers" /></span>
        <span class="metric-label">累计报告</span>
        <strong>{{ dashboard?.total ?? 0 }}</strong>
        <small>每次测试一份报告</small>
      </article>
      <article class="metric-card tone-red">
        <span class="metric-icon"><NavIcon name="alert" /></span>
        <span class="metric-label">累计失败</span>
        <strong>{{ dashboard?.failed ?? 0 }}</strong>
        <small>待分析与处理</small>
      </article>
    </div>

    <div class="test-layout">
      <!-- 测试执行台：三级索引选择器 → 流程横幅 → 扫码区 → 测试项明细表 -->
      <article class="card test-console">
        <div class="card-header">
          <div><span class="eyebrow">TEST SEQUENCE</span><h2>测试执行台</h2></div>
          <StatusBadge :status="overallBadge" />
        </div>

        <div class="picker-row">
          <div class="field">
            <label for="production-product">产品型号</label>
            <select id="production-product" v-model="selectedProduct" :disabled="pickersDisabled" @change="onProductChange">
              <option v-if="!productOptions.length" value="">无可用产品</option>
              <option v-for="option in productOptions" :key="option.code" :value="option.code">{{ option.label }}</option>
            </select>
          </div>
          <div class="field">
            <label for="production-station">测试工站</label>
            <select id="production-station" v-model="selectedStation" :disabled="pickersDisabled" @change="onStationChange">
              <option v-if="!stationOptions.length" value="">—</option>
              <option v-for="code in stationOptions" :key="code" :value="code">{{ stationLabel(code) }}</option>
            </select>
          </div>
          <div v-if="matches.length" class="field">
            <label for="production-flow">测试流程</label>
            <select id="production-flow" v-model="selectedScriptId" :disabled="pickersDisabled" @change="onFlowChange">
              <option v-for="script in matches" :key="script.id" :value="script.id">{{ script.name }} · v{{ script.version }}</option>
            </select>
          </div>
        </div>

        <div class="script-banner" :class="{ 'no-match': bannerFlow.noMatch }">
          <div class="banner-cell"><span>产品型号</span><strong>{{ selectedProduct || "—" }}</strong></div>
          <div class="banner-cell"><span>测试工站</span><strong>{{ stationOptions.length ? (selectedStation || "不限工站") : "—" }}</strong></div>
          <div class="banner-flow">
            <span>{{ bannerFlow.name }}</span>
            <small>{{ bannerFlow.meta }}</small>
          </div>
        </div>

        <form class="scan-zone" @submit.prevent="scanSn">
          <label for="sn-input">产品序列号（SN）</label>
          <div class="scan-input-row">
            <span class="scan-icon"><NavIcon name="scan" /></span>
            <input
              id="sn-input"
              ref="snInput"
              v-model="sn"
              autocomplete="off"
              spellcheck="false"
              placeholder="扫描或输入 SN，按 Enter 确认"
              maxlength="128"
              :disabled="running"
            >
            <button class="btn btn-secondary" type="submit" :disabled="running">绑定 SN</button>
          </div>
          <div class="scan-feedback" :class="scanFeedback.kind">
            {{ scanFeedback.message }}
            <button v-if="scanFeedback.reportId" class="text-button" type="button" @click="openReport(scanFeedback.reportId!)">查看已有报告</button>
          </div>
        </form>

        <div class="sequence-heading">
          <div>
            <h3>测试项目</h3>
            <span>{{ run ? run.id : (scan ? `${scan.sn} · 已绑定当前流程` : "等待扫描产品") }}</span>
          </div>
          <StatusBadge :status="overallBadge" />
        </div>
        <div class="progress-track"><i :style="{ width: `${progress}%` }" :class="{ failed: run?.status === 'FAIL' }" /></div>
        <div class="table-wrap test-table-wrap">
          <table class="data-table test-table">
            <thead><tr><th>#</th><th>测试项</th><th>实测值</th><th>判定条件</th><th>耗时</th><th>结果</th></tr></thead>
            <tbody>
              <tr v-for="(item, index) in tableItems" :key="index" :class="`row-${(item.status || 'PENDING').toLowerCase()}`">
                <td>{{ String(index + 1).padStart(2, "0") }}</td>
                <td>
                  {{ item.name }}
                  <span v-if="item.message && !['测试通过', '正在测试'].includes(item.message)" class="item-message">{{ item.message }}</span>
                  <details v-if="item.prints?.length" class="item-prints">
                    <summary class="text-button">打印（{{ item.prints.length }} 条）</summary>
                    <pre>{{ item.prints.map((entry) => `${entry.label} = ${entry.value}`).join("\n") }}</pre>
                  </details>
                </td>
                <td :title="displayValue(item.actual)">{{ displayValue(item.actual) }}</td>
                <td>{{ displayValue(item.expected) }}</td>
                <td>{{ item.status === "PENDING" ? "—" : formatDuration(item.duration_ms) }}</td>
                <td><StatusBadge :status="item.status" /></td>
              </tr>
              <tr v-if="!tableItems.length"><td colspan="6" class="empty-row">请选择测试流程</td></tr>
            </tbody>
          </table>
        </div>
      </article>

      <!-- 当前产品面板：状态环 + 运行明细 + 开始/清空操作 + MES 状态 -->
      <aside class="card run-panel">
        <div class="card-header">
          <div><span class="eyebrow">CURRENT UNIT</span><h2>当前产品</h2></div>
          <span class="live-dot" :class="{ running }" />
        </div>
        <div class="unit-status" :class="unitStatus.className">
          <div class="status-ring"><span>{{ unitStatus.ring }}</span></div>
          <p>{{ unitStatus.text }}</p>
        </div>
        <dl class="unit-details">
          <div><dt>产品 SN</dt><dd>{{ run?.sn || scan?.sn || "—" }}</dd></div>
          <div><dt>产品型号</dt><dd>{{ run?.product_model || currentScript?.product_model || "—" }}</dd></div>
          <div><dt>工位</dt><dd>{{ run?.station || selectedStation || data.settings?.station_id || "STATION-01" }}</dd></div>
          <div><dt>脚本版本</dt><dd>{{ run ? `v${run.script_version}` : (currentScript ? `v${currentScript.version}` : "—") }}</dd></div>
          <div><dt>开始时间</dt><dd>{{ run ? formatTime(run.started_at) : "—" }}</dd></div>
        </dl>
        <div class="operator-field field">
          <label for="operator-input">测试操作员（登录账号）</label>
          <input id="operator-input" :value="run?.operator || session.user?.username" readonly title="由当前登录账号自动记录，不能手工修改">
        </div>
        <button class="btn btn-primary btn-large btn-block" :disabled="!scan?.can_start || running || starting" @click="startTest">
          <span>开始测试</span><kbd>F2</kbd>
        </button>
        <button class="btn btn-ghost btn-block" @click="resetConsole">清空 / 下一台</button>
        <div class="mes-state">
          <span>MES 状态</span>
          <strong>{{ run ? (run.report_id ? mesStatusText(run.mes_status) : "报告生成中") : "等待生成报告" }}</strong>
        </div>
        <p class="shortcut-tip">扫码枪确认：Enter　·　开始测试：F2</p>
      </aside>
    </div>

    <!-- 最近测试报告：最近 5 份以芯片卡横向排列，点击直接打开报告详情弹窗 -->
    <article class="card recent-card">
      <div class="card-header">
        <div><span class="eyebrow">TRACEABILITY</span><h2>最近测试报告</h2></div>
        <RouterLink class="text-button" to="/reports">查看全部报告 →</RouterLink>
      </div>
      <div class="recent-reports-list">
        <button
          v-for="report in (dashboard?.recent_reports || []).slice(0, 5)"
          :key="report.id"
          class="recent-report-chip"
          :class="report.status.toLowerCase()"
          type="button"
          @click="openReport(report.id)"
        >
          <span class="chip-dot" aria-hidden="true" />
          <strong class="mono">{{ report.report_no }}</strong>
          <span>{{ report.sn }}</span>
          <small>{{ formatTime(report.finished_at) }}</small>
          <em>{{ report.status === "PASS" ? "合格" : "不合格" }}</em>
        </button>
        <p v-if="!dashboard?.recent_reports?.length" class="recent-empty">暂无报告，扫描 SN 开始第一台产品测试</p>
      </div>
    </article>
  </div>
</template>

<style scoped>
/* 指标卡带：四列等宽；卡片含左侧图标气泡、大数字与色调光晕 */
.metrics-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 18px; }
.metric-card {
  position: relative;
  padding: 16px 18px 14px 20px;
  background: var(--card-grad);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow);
  overflow: hidden;
  transition: transform .18s, border-color .18s, box-shadow .18s;
}
.metric-card:hover { transform: translateY(-3px); border-color: var(--border-strong); box-shadow: var(--shadow-lg); }
/* 卡内左侧色调光条（颜色随 tone-* 变化），替代旧版右上角光晕，横向排列更整齐 */
.metric-card::before {
  content: "";
  position: absolute;
  left: 0;
  top: 14px;
  bottom: 14px;
  width: 3px;
  border-radius: 2px;
  background: var(--tone, var(--primary));
  box-shadow: 0 0 10px var(--tone, var(--primary));
  opacity: .75;
}
/* 指标色调色板：金（主色）/ 绿（通过）/ 冰青（运行）/ 红（失败） */
.tone-gold { --tone: #f0b64a; }
.tone-green { --tone: #4ade80; }
.tone-sky { --tone: #4cc9f0; }
.tone-red { --tone: #f87171; }
.metric-icon {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  margin-bottom: 10px;
  border-radius: 9px;
  background: color-mix(in srgb, var(--tone, var(--primary)) 14%, transparent);
  color: var(--tone, var(--primary));
  box-shadow: 0 0 12px color-mix(in srgb, var(--tone, var(--primary)) 22%, transparent);
}
.metric-icon svg { width: 19px; height: 19px; }
.metric-label { display: block; color: var(--text-2); font-size: 12px; }
.metric-card strong { display: block; margin: 3px 0 2px; font-size: 26px; font-variant-numeric: tabular-nums; letter-spacing: .3px; }
.metric-card small { color: var(--text-3); font-size: 11.5px; }

/* 主布局：左侧执行台（宽）+ 右侧当前产品面板（窄、sticky 跟随） */
.test-layout { display: grid; grid-template-columns: minmax(0, 1.9fr) minmax(280px, 1fr); gap: 16px; align-items: start; }

/* 三级索引选择器：产品型号 / 测试工站 / 测试流程 */
.picker-row { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; padding: 14px 18px 0; }

/* 流程横幅：当前收敛出的产品/工站/流程快照；无匹配时转警示色 */
.script-banner {
  display: flex;
  align-items: center;
  gap: 22px;
  margin: 14px 18px 0;
  padding: 11px 14px;
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
  border-radius: var(--radius);
}
.script-banner.no-match { background: var(--warning-soft); border-color: color-mix(in srgb, var(--warning) 42%, transparent); }
.banner-cell span { display: block; color: var(--text-3); font-size: 11px; }
.banner-cell strong { font-size: 13px; }
.banner-flow { flex: 1; min-width: 0; text-align: right; }
.banner-flow span { display: block; font-weight: 700; font-size: 13px; }
.banner-flow small { color: var(--text-2); font-size: 11.5px; }

/* 扫码区：SN 输入框 + 绑定按钮 + 校验反馈 */
.scan-zone { padding: 14px 18px 0; }
.scan-zone > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.scan-input-row { display: flex; gap: 10px; }
.scan-icon { display: grid; place-items: center; width: 42px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--surface-2); color: var(--primary); }
.scan-icon svg { width: 20px; height: 20px; }
.scan-input-row input {
  flex: 1;
  padding: 10px 12px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--input-bg);
  color: var(--text);
  font: 15px var(--mono);
  letter-spacing: .5px;
  outline: none;
  transition: border-color .15s, box-shadow .15s;
}
.scan-input-row input:focus { border-color: var(--primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--primary) 18%, transparent); }
.scan-feedback { min-height: 22px; margin-top: 7px; font-size: 12.5px; color: var(--text-3); }
.scan-feedback.success { color: var(--pass); }
.scan-feedback.error { color: var(--fail); }

/* 测试项明细：序号 / 名称 / 实测值 / 判定条件 / 耗时 / 结果 */
.sequence-heading { display: flex; align-items: center; justify-content: space-between; padding: 12px 18px 8px; }
.sequence-heading h3 { font-size: 14px; }
.sequence-heading span { color: var(--text-3); font-size: 11.5px; font-family: var(--mono); }
.progress-track { height: 5px; margin: 0 18px 10px; background: var(--surface-3); border-radius: 3px; overflow: hidden; }
.progress-track i { display: block; height: 100%; background: var(--grad-primary); border-radius: 3px; transition: width .3s; }
.progress-track i.failed { background: var(--fail); }
.test-table-wrap { max-height: 430px; overflow-y: auto; }
.test-table td { font-size: 12.5px; }
.test-table td:nth-child(3) { max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.item-message { display: block; color: var(--fail); font-size: 11.5px; }
/* “打印变量”动作的输出：默认收起，点开看每条“显示名 = 值” */
.item-prints pre { max-height: 160px; overflow: auto; margin: 4px 0 0; padding: 6px 8px; background: var(--surface-3); border-radius: 6px; font: 11px/1.5 var(--mono); white-space: pre-wrap; word-break: break-all; }
/* 测试项行底色：结果语义色 7% 透明叠加，保持整表对齐可读 */
.row-pass { background: color-mix(in srgb, var(--pass) 7%, transparent); }
.row-fail { background: color-mix(in srgb, var(--fail) 7%, transparent); }
.row-running { background: color-mix(in srgb, var(--running) 9%, transparent); }

/* 当前产品面板：状态环旋转指示运行中，颜色随结果变化 */
.run-panel { position: sticky; top: calc(var(--topbar-h) + 16px); }
.live-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--border-strong); }
.live-dot.running { background: var(--running); box-shadow: 0 0 8px var(--running); animation: pulse 1.1s infinite; }
@keyframes pulse { 50% { opacity: .35; } }
.unit-status { padding: 18px 16px 10px; text-align: center; }
.status-ring {
  display: grid;
  place-items: center;
  width: 108px;
  height: 108px;
  margin: 0 auto 10px;
  border: 5px solid var(--surface-3);
  border-radius: 50%;
  color: var(--text-3);
  font-size: 15px;
  font-weight: 800;
  letter-spacing: 1px;
}
.unit-status.running .status-ring { border-color: var(--running-soft); color: var(--running); border-top-color: var(--running); animation: spin 1.2s linear infinite; }
.unit-status.running .status-ring span { animation: spin 1.2s linear infinite reverse; }
.unit-status.pass .status-ring { border-color: var(--pass); color: var(--pass); box-shadow: 0 0 18px color-mix(in srgb, var(--pass) 26%, transparent); }
.unit-status.fail .status-ring { border-color: var(--fail); color: var(--fail); box-shadow: 0 0 18px color-mix(in srgb, var(--fail) 26%, transparent); }
@keyframes spin { to { transform: rotate(360deg); } }
.unit-status p { color: var(--text-2); font-size: 12.5px; }
.unit-details { padding: 8px 18px; }
.unit-details > div { display: flex; justify-content: space-between; gap: 12px; padding: 7px 0; border-bottom: 1px dashed var(--border); }
.unit-details dt { color: var(--text-3); font-size: 12px; }
.unit-details dd { font-size: 12.5px; font-weight: 600; text-align: right; word-break: break-all; }
.operator-field { padding: 10px 18px 0; }
.run-panel .btn-block { width: calc(100% - 36px); margin: 12px 18px 0; }
.mes-state {
  display: flex;
  justify-content: space-between;
  margin: 14px 18px 0;
  padding: 9px 12px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  font-size: 12px;
}
.mes-state span { color: var(--text-3); }
.shortcut-tip { padding: 12px 18px 16px; color: var(--text-3); font-size: 11px; text-align: center; }

/* 最近报告：芯片卡横向排列（最多 5 份），点击直达详情；左点颜色区分合格/不合格 */
.recent-card { margin-top: 16px; }
.recent-reports-list { display: flex; flex-wrap: wrap; gap: 10px; padding: 14px 18px; }
.recent-report-chip {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  padding: 9px 13px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--input-bg);
  font-size: 12.5px;
  transition: border-color .15s, background .15s, transform .15s;
}
.recent-report-chip:hover { border-color: var(--border-strong); background: var(--surface-2); transform: translateY(-1px); }
.recent-report-chip .chip-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
.recent-report-chip.pass .chip-dot { background: var(--pass); box-shadow: 0 0 7px var(--pass); }
.recent-report-chip.fail .chip-dot { background: var(--fail); box-shadow: 0 0 7px var(--fail); }
.recent-report-chip strong { font-size: 12px; letter-spacing: .3px; }
.recent-report-chip span:not(.chip-dot) { color: var(--text-2); }
.recent-report-chip small { color: var(--text-3); font-size: 11px; }
.recent-report-chip em {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 700;
  font-style: normal;
}
.recent-report-chip.pass em { background: var(--pass-soft); color: var(--pass); }
.recent-report-chip.fail em { background: var(--fail-soft); color: var(--fail); }
.recent-empty { padding: 6px 2px; color: var(--text-3); font-size: 12.5px; }

/* 窄屏：单栏堆叠，指标卡两列 */
@media (max-width: 1100px) {
  .test-layout { grid-template-columns: 1fr; }
  .metrics-grid { grid-template-columns: repeat(2, 1fr); }
  .run-panel { position: static; }
}
</style>
