<script setup lang="ts">
/**
 * 报告详情（主服务端 / 云端）：完整报告 JSON——结论、测试项与判定明细、控制流记录、烧录记录、MES 状态。
 * 管理员可以删除（进回收站）、恢复、彻底删除；失败的报告可以一键转维修登记。
 * 报告文件已经不在服务器上时（410）给出明确说明，列表字段照常显示。
 */
import { computed, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { api } from "../../lib/api";
import { displayValue, formatDuration, formatTime, mesStatusText } from "../../lib/format";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import StatusBadge from "../../components/StatusBadge.vue";
import { buildQuery } from "../stores/console";
import type { HubReportDetail, HubReportImage } from "../types";

const props = defineProps<{
  open: boolean;
  /** 报告号；关闭后清空 */
  reportNo: string;
  /** 云端“全部站点”时，报告所在站点（同号报告可能出现在多个站点） */
  site?: string;
  isAdmin: boolean;
  /** 能登记维修（有报告与维修功能，且在厂内主服务端上） */
  canRepair: boolean;
}>();
const emit = defineEmits<{ close: []; changed: [] }>();

const router = useRouter();
const report = ref<HubReportDetail | null>(null);
const loading = ref(false);
const error = ref("");
/** 文件已经不在服务器上：只有列表信息 */
const missing = ref(false);
const busy = ref("");

function printLine(entry: unknown): string {
  if (entry && typeof entry === "object") {
    const e = entry as { label?: unknown; value?: unknown };
    return `${String(e.label ?? "实测")}：${String(e.value ?? "")}`;
  }
  return String(entry ?? "");
}

function imageUrl(filename: string): string {
  if (!report.value) return "";
  return `/api/reports/${encodeURIComponent(report.value.report_no)}/images/${encodeURIComponent(filename)}${buildQuery({ site: props.site })}`;
}

function itemImages(item: { item_id?: string }): HubReportImage[] {
  if (!item.item_id || !report.value?.images) return [];
  return report.value.images.filter((img) => img.item_id === item.item_id);
}

const extraImages = computed(() => {
  const detail = report.value;
  if (!detail?.images?.length) return [];
  const ids = new Set((detail.items || []).map((item) => item.item_id).filter(Boolean));
  return detail.images.filter((img) => !img.item_id || !ids.has(img.item_id));
});

async function load() {
  if (!props.reportNo) return;
  loading.value = true;
  error.value = "";
  missing.value = false;
  report.value = null;
  try {
    report.value = await api<HubReportDetail>(`/api/reports/${encodeURIComponent(props.reportNo)}${buildQuery({ site: props.site })}`);
  } catch (failure) {
    if ((failure as { status?: number }).status === 410) missing.value = true;
    error.value = (failure as Error).message;
  } finally {
    loading.value = false;
  }
}
watch(() => [props.open, props.reportNo], () => { if (props.open) void load(); }, { immediate: true });

const summary = computed(() => {
  const value = report.value;
  if (!value) return [];
  return [
    ["产品型号", value.product_model || "—"],
    ["工站", value.station_code || "—"],
    ["流程", `${value.script_name || "—"}${value.script_version ? ` v${value.script_version}` : ""}`],
    ["操作员", value.operator || "—"],
    ["开始", formatTime(value.started_at)],
    ["完成", formatTime(value.finished_at)],
    ["耗时", formatDuration(value.duration_ms)],
    ["MES", `${mesStatusText(value.mes_status)}（${value.mes_attempts} 次）`],
  ];
});

async function run(name: string, action: () => Promise<unknown>, message: string) {
  busy.value = name;
  try {
    await action();
    toast(message, "success");
    emit("changed");
    emit("close");
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    busy.value = "";
  }
}

async function remove() {
  if (!report.value) return;
  const ok = await confirmDialog({
    title: "删除报告",
    message: `确定删除报告 ${report.value.report_no} 吗？\n会进回收站，可随时恢复；删除后不再计入复测次数与看板统计。`,
    confirmLabel: "移入回收站",
    danger: true,
  });
  if (!ok) return;
  await run("delete", () => api(`/api/reports/${encodeURIComponent(report.value!.report_no)}${buildQuery({ site: props.site })}`, { method: "DELETE" }), "报告已移入回收站");
}

async function restore() {
  if (!report.value) return;
  await run("restore", () => api(`/api/reports/${encodeURIComponent(report.value!.report_no)}/restore${buildQuery({ site: props.site })}`, { method: "POST" }), "报告已恢复");
}

async function purge() {
  if (!report.value) return;
  const ok = await confirmDialog({
    title: "彻底删除报告",
    message: `确定彻底删除报告 ${report.value.report_no} 吗？\n连同报告文件一起删除，不可恢复。谁删的哪份会留在操作日志里。`,
    confirmLabel: "彻底删除",
    danger: true,
  });
  if (!ok) return;
  await run("purge", () => api(`/api/reports/${encodeURIComponent(report.value!.report_no)}/purge${buildQuery({ site: props.site })}`, { method: "DELETE" }), "报告已彻底删除");
}

function download() {
  if (!report.value) return;
  // 同源地址带会话 Cookie：新开标签页触发浏览器的下载（服务端给的是附件响应）
  window.open(`/api/reports/${encodeURIComponent(report.value.report_no)}/download${buildQuery({ site: props.site })}`, "_blank");
}

function repair() {
  if (!report.value) return;
  emit("close");
  void router.push({ path: "/repairs", query: { sn: report.value.sn, report: report.value.report_no } });
}
</script>

<template>
  <AppModal :open="open" title="测试报告" eyebrow="TEST REPORT" width="920px" @close="emit('close')">
    <div v-if="loading" class="report-loading"><span class="skeleton-line w80" /><span class="skeleton-line w60" /><span class="skeleton-line w40" /></div>
    <div v-else-if="error && !missing" class="notice danger">{{ error }}</div>
    <div v-else-if="missing" class="notice warning">
      报告文件已经不在服务器上（记录还在，文件可能在清理磁盘或迁移时丢失）。下面是列表里保存的信息，无法查看测试项明细。
    </div>
    <template v-if="report">
      <div v-if="report.deleted_at" class="notice warning trash-notice">
        <span>这份报告在回收站里（{{ report.deleted_by || "—" }} 于 {{ formatTime(report.deleted_at) }} 删除），不再计入复测次数与看板统计。</span>
      </div>
      <div class="report-head">
        <div>
          <span class="eyebrow">{{ report.report_no }}</span>
          <div class="report-sn">SN <b class="mono">{{ report.sn }}</b></div>
        </div>
        <div v-if="!missing" class="report-verdict">
          <StatusBadge :status="report.status" />
          <strong :class="report.status === 'PASS' ? 'pass' : 'fail'">{{ report.status === "PASS" ? "合格" : "不合格" }}</strong>
        </div>
      </div>
      <div class="report-summary">
        <div v-for="[label, value] in summary" :key="label"><span>{{ label }}</span><strong>{{ value }}</strong></div>
      </div>

      <template v-if="!missing">
        <p class="report-line">
          共 {{ report.summary.total ?? report.items.length }} 项参与判定：{{ report.summary.passed }} 项通过，{{ report.summary.failed }} 项失败<template v-if="report.summary.skipped">；另有 {{ report.summary.skipped }} 项已屏蔽（不参与判定）</template>
        </p>
        <h3 class="report-section-title">测试项与判定明细</h3>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>#</th><th>测试项</th><th>实测 / 期望</th><th class="num">重试</th><th class="num">耗时</th><th>结果</th></tr></thead>
            <tbody>
              <tr v-for="(item, index) in report.items" :key="index">
                <td class="num">{{ index + 1 }}</td>
                <td>
                  <span class="sn-primary">{{ item.name }}</span>
                  <span v-if="item.message" class="sn-secondary">{{ item.message }}</span>
                  <div v-for="(p, pi) in item.prints || []" :key="`p-${index}-${pi}`" class="sn-secondary">{{ printLine(p) }}</div>
                  <details v-if="item.assertions?.length">
                    <summary class="text-button">断言明细</summary>
                    <pre class="assertion-detail">{{ JSON.stringify(item.assertions, null, 2) }}</pre>
                  </details>
                  <div v-if="itemImages(item).length" class="item-images">
                    <a
                      v-for="img in itemImages(item)"
                      :key="img.filename"
                      class="item-image-link"
                      :href="imageUrl(img.filename)"
                      target="_blank"
                      rel="noopener"
                      :title="`打开原图：${img.name}`"
                    >
                      <img :src="imageUrl(img.filename)" :alt="img.name" loading="lazy">
                      <span>{{ img.name }}</span>
                    </a>
                  </div>
                </td>
                <td><span class="sn-primary">{{ displayValue(item.actual) }}</span><span class="sn-secondary">期望 {{ displayValue(item.expected) }}</span></td>
                <td class="num">{{ item.attempts || 0 }}</td>
                <td class="num">{{ item.status === "SKIP" ? "—" : formatDuration(item.duration_ms) }}</td>
                <td><StatusBadge :status="item.status" /></td>
              </tr>
            </tbody>
          </table>
        </div>

        <template v-if="extraImages.length">
          <h3 class="report-section-title">报告图片（{{ extraImages.length }}）</h3>
          <div class="item-images">
            <a
              v-for="img in extraImages"
              :key="img.filename"
              class="item-image-link"
              :href="imageUrl(img.filename)"
              target="_blank"
              rel="noopener"
              :title="`打开原图：${img.name}`"
            >
              <img :src="imageUrl(img.filename)" :alt="img.name" loading="lazy">
              <span>{{ img.name }}</span>
            </a>
          </div>
        </template>

        <template v-if="report.controls?.length">
          <h3 class="report-section-title">控制流执行记录</h3>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>节点</th><th>类型</th><th>路径</th><th>结果</th></tr></thead>
              <tbody>
                <tr v-for="(control, index) in report.controls" :key="index">
                  <td>{{ control.name }}</td>
                  <td>{{ control.type }}</td>
                  <td><span class="sn-secondary">{{ control.path }}</span></td>
                  <td><StatusBadge :status="control.status" /></td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>

        <template v-if="report.flash_records?.length">
          <h3 class="report-section-title">固件烧录记录</h3>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>固件</th><th>版本</th><th>后端</th><th>结果</th><th class="num">耗时</th></tr></thead>
              <tbody>
                <tr v-for="(record, index) in report.flash_records" :key="index">
                  <td>
                    <span class="sn-primary">{{ record.firmware?.name || "—" }}</span>
                    <span class="sn-secondary mono" :title="record.firmware?.sha256 || ''">{{ String(record.firmware?.sha256 || "").slice(0, 16) }}…</span>
                  </td>
                  <td>{{ record.firmware?.version || "—" }}</td>
                  <td>{{ record.backend || "—" }}</td>
                  <td><StatusBadge :status="record.ok ? 'PASS' : 'FAIL'" /><span v-if="record.message" class="sn-secondary">{{ record.message }}</span></td>
                  <td class="num">{{ formatDuration(record.duration_ms) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>

        <div class="report-mes-info">
          <strong>MES：{{ mesStatusText(report.mes_status) }}</strong> · 已尝试 {{ report.mes_attempts }} 次
          <template v-if="report.uploaded_at"> · {{ formatTime(report.uploaded_at) }}</template>
          <template v-if="report.mes_response"><br />响应：{{ report.mes_response }}</template>
        </div>
      </template>
    </template>

    <template v-if="report" #footer>
      <div class="left">
        <button v-if="isAdmin && !report.deleted_at" class="btn btn-danger-ghost" type="button" :disabled="!!busy" @click="remove">移入回收站</button>
        <template v-if="isAdmin && report.deleted_at">
          <button class="btn btn-secondary" type="button" :disabled="!!busy" @click="restore">恢复报告</button>
          <button class="btn btn-danger-ghost" type="button" :disabled="!!busy" @click="purge">彻底删除</button>
        </template>
      </div>
      <button class="btn btn-ghost" type="button" @click="router.push({ path: '/trace', query: { sn: report.sn, site: site || undefined } }); emit('close')">追溯 SN</button>
      <button class="btn btn-secondary" type="button" @click="download">下载 JSON</button>
      <button v-if="canRepair && report.status === 'FAIL' && !report.deleted_at" class="btn btn-primary" type="button" @click="repair">登记维修</button>
      <button class="btn" :class="canRepair && report.status === 'FAIL' ? 'btn-ghost' : 'btn-primary'" type="button" @click="emit('close')">关闭</button>
    </template>
  </AppModal>
</template>

<style scoped>
.report-loading { display: flex; flex-direction: column; gap: 10px; padding: 30px 0; }
.trash-notice { margin-bottom: 14px; }
.report-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.report-sn { margin-top: 2px; color: var(--text-2); font-size: 13px; }
.report-sn b { color: var(--text); font-size: 18px; font-weight: 700; letter-spacing: .02em; }
.report-verdict { display: flex; align-items: center; gap: 10px; }
.report-verdict strong { font-size: 20px; font-weight: 700; }
.report-verdict strong.pass { color: var(--pass); }
.report-verdict strong.fail { color: var(--fail); }
.report-summary { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 14px; }
.report-summary > div { padding: 9px 11px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); }
.report-summary span { display: block; color: var(--text-3); font-size: 11.5px; }
.report-summary strong { display: block; margin-top: 2px; font-size: 12.5px; font-weight: 600; word-break: break-all; }
.report-line { color: var(--text-2); font-size: 12.5px; }
.report-section-title { margin: 18px 0 10px; font-size: 13.5px; }
.report-mes-info { margin-top: 16px; padding: 11px 13px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); color: var(--text-2); font-size: 12.5px; }
.sn-primary { display: block; }
.sn-secondary { display: block; color: var(--text-3); font-size: 11.5px; word-break: break-all; }
.assertion-detail { max-height: 200px; overflow: auto; margin: 6px 0 0; padding: 8px; border-radius: 6px; background: var(--surface-3); font: 11px/1.5 var(--font-mono); }
.item-images { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.item-image-link { display: inline-flex; flex-direction: column; width: 132px; text-decoration: none; color: var(--text-2); font-size: 11px; }
.item-image-link img { display: block; width: 132px; height: 100px; object-fit: contain; border: 1px solid var(--border); border-radius: 6px; background: #000; }
.item-image-link span { margin-top: 4px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.left { display: flex; gap: 8px; margin-right: auto; }
@media (max-width: 800px) { .report-summary { grid-template-columns: repeat(2, 1fr); } }
</style>
