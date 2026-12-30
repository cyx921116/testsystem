<script setup lang="ts">
/**
 * 系统概览（仅管理员）：服务信息、数据量（主数据、报告、运行、烧录、老化、操作日志、存储占用）、
 * 最近收到的数据批次；厂内主服务端上另有看板设置（日产能目标、老化通过轮次明细保留天数）。
 * 云端角色按站点列出各厂的数据量与合计。
 */
import { computed, reactive } from "vue";
import { api, apiDownload } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import { fmtBytes, fmtInt, fmtTime } from "../format";
import { usePolling } from "../composables/usePolling";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import type { Batch, HubBackup, MaintenanceResult, Overview } from "../types";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import Stamp from "../components/Stamp.vue";

const KIND_LABEL: Record<string, string> = {
  run: "测试运行", "report.state": "报告状态", activity: "工站活动", aging: "老化", scan: "扫码", flash: "烧录", audit: "操作日志", events: "事件",
};

const scope = () => [hubConsole.scope];
const overview = usePolling<Overview>(() => api<Overview>(`/api/hub/overview${buildQuery({ site: siteParam() })}`), 15000, scope);
const { data, loading, busy, error, updatedAt, refresh } = overview;
const batches = usePolling<Batch[]>(() => api<Batch[]>(`/api/hub/batches${buildQuery({ limit: 30, site: siteParam() })}`), 15000, scope);

const d = computed(() => data.value);
/** 厂内 Hub 把自己的数据量平铺在顶层；云端选了站点时是该站点的数据量，没选站点时没有 */
const master = computed(() => d.value?.master);
const reports = computed(() => d.value?.reports);
const siteName = (code: string) => (code ? hubConsole.sites.find((item) => item.code === code)?.name || code : "（本厂）");
/** 批次号入库时带「设备ID:」前缀（同工站多台终端各自的批次互不覆盖），页面上只显示批次本身，悬停看完整值 */
const shortBatch = (batchId: string) => (batchId.includes(":") ? batchId.slice(batchId.indexOf(":") + 1) : batchId);

// ---------- 看板设置（厂内主服务端） ----------

const settings = reactive({ daily_target: 0, aging_pass_keep_days: 0, loaded: false, saving: false });
async function loadSettings() {
  if (hubConsole.cloud) return;
  try {
    const result = await api<{ daily_target: number; aging_pass_keep_days: number }>("/api/hub/dashboard/settings");
    settings.daily_target = result.daily_target;
    settings.aging_pass_keep_days = result.aging_pass_keep_days;
    settings.loaded = true;
  } catch {
    // 取不到时保持默认值；保存时会再校验
  }
}
void loadSettings();

async function saveSettings() {
  settings.saving = true;
  try {
    const result = await api<{ daily_target: number; aging_pass_keep_days: number }>("/api/hub/dashboard/settings", {
      method: "PUT",
      body: { daily_target: Math.max(0, Number(settings.daily_target) || 0), aging_pass_keep_days: Math.max(0, Number(settings.aging_pass_keep_days) || 0) },
    });
    settings.daily_target = result.daily_target;
    settings.aging_pass_keep_days = result.aging_pass_keep_days;
    toast("看板设置已保存", "success");
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    settings.saving = false;
  }
}

const cloudSites = computed(() => (d.value?.sites ?? []).map((site) => ({ site, metrics: d.value?.by_site?.[site.code] })));
const cloudTotals = computed(() => d.value?.totals);

// ---------- 数据维护（备份 / 立即清理，仅厂内主服务端） ----------

const backups = reactive<{ items: HubBackup[]; loaded: boolean; creating: boolean; purging: boolean }>({
  items: [], loaded: false, creating: false, purging: false,
});
async function loadBackups() {
  if (hubConsole.cloud) return;
  try {
    backups.items = await api<HubBackup[]>("/api/hub/backup");
    backups.loaded = true;
  } catch {
    // 取不到时保持空列表；点操作时会再报错
  }
}
void loadBackups();

async function createBackup() {
  backups.creating = true;
  try {
    const created = await api<HubBackup>("/api/hub/backup", { method: "POST" });
    toast(`备份已创建：${created.name}`, "success");
    await loadBackups();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    backups.creating = false;
  }
}

async function downloadBackup(name: string) {
  try {
    await apiDownload(`/api/hub/backup/${encodeURIComponent(name)}/download`, name);
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function removeBackup(item: HubBackup) {
  const ok = await confirmDialog({
    title: "删除这份备份？",
    message: `确定删除备份「${item.name}」吗？\n只删除这一份备份文件，数据库与固件仓本身不受影响。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/hub/backup/${encodeURIComponent(item.name)}`, { method: "DELETE" });
    toast(result.message, "success");
    await loadBackups();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function runPurge() {
  const ok = await confirmDialog({
    title: "立即清理？",
    message: "按看板设置里的保留天数清理超期的老化通过轮次明细与操作日志，并按需做一次自动备份。\n运行 / 报告 / 烧录记录是追溯数据，不会被清理。",
    confirmLabel: "清理",
  });
  if (!ok) return;
  backups.purging = true;
  try {
    const result = await api<MaintenanceResult>("/api/hub/maintenance/purge", { method: "POST" });
    const parts = [`老化轮次 ${result.cycles} 条`, `操作日志 ${result.logs} 条`];
    if (result.backup) parts.push(`自动备份 ${result.backup.name}`);
    toast(result.errors.length ? `清理完成，但有失败：${result.errors.join("；")}` : `清理完成：${parts.join("，")}`, result.errors.length ? "error" : "success");
    await loadBackups();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    backups.purging = false;
  }
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="15" />
        <span class="role-chip" :class="{ cloud: hubConsole.cloud }">{{ hubConsole.cloud ? "云端汇总服务" : "厂内主数据服务端" }}</span>
        <span v-if="d">版本 <b class="num">v{{ d.hub_version }}</b> · 站点编号 <b class="mono">{{ d.site_code || "default" }}</b></span>
      </div>
      <button class="btn btn-secondary btn-small" type="button" @click="refresh(); batches.refresh()"><Icon name="refresh" />刷新</button>
    </div>

    <div class="kpi-grid">
      <KpiCard v-if="d?.devices" label="终端" :value="d.devices.total" unit="台" :loading="loading" accent="var(--c-cyan)" :sub="`在线 ${d.devices.online} 台（最近 5 分钟内有握手）`" />
      <KpiCard v-if="cloudTotals" label="站点" :value="cloudTotals.sites" unit="个" :loading="loading" accent="var(--c-violet)" :sub="`在线 ${cloudTotals.online} 个`" />
      <KpiCard v-if="master" label="流程 / 产品 / 工站" :text="`${fmtInt(master.flows)} / ${fmtInt(master.products)} / ${fmtInt(master.stations)}`" :loading="loading" accent="var(--c-blue)" :sub="`主数据版本 ${master.latest_revision}`" />
      <KpiCard v-if="reports" label="测试报告" :value="reports.count" unit="份" :loading="loading" accent="var(--c-green)" :sub="`近 24 小时 ${fmtInt(reports.recent)} 份 · 通过 ${fmtInt(reports.recent_pass)}`" />
      <KpiCard v-if="master" label="测试运行 / 测试项记录" :value="d?.runs" unit="次" :loading="loading" accent="var(--c-cyan)" sub="全部终端上传的运行" />
      <KpiCard v-if="master" label="烧录 / 老化轮次" :text="`${fmtInt(d?.flash_records)} / ${fmtInt(d?.aging_cycles)}`" :loading="loading" accent="var(--c-violet)" sub="烧录记录条数 / 老化轮次记录条数" />
      <KpiCard v-if="master" label="操作日志" :value="d?.audit_logs" unit="条" :loading="loading" accent="var(--c-amber)" sub="终端与控制台上的操作" />
      <KpiCard v-if="reports" label="报告存储占用" :text="fmtBytes(reports.bytes)" :loading="loading" accent="var(--c-blue)" sub="报告文件（压缩后）合计" />
    </div>

    <div class="grid">
      <Panel v-if="cloudTotals" class="span-12" eyebrow="SITES" title="各站点数据量" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="d">
          <div v-if="cloudSites.length" class="table-wrap">
            <table class="data-table">
              <thead><tr><th>站点</th><th>接入状态</th><th class="num">流程</th><th class="num">产品</th><th class="num">工站</th><th class="num">报告</th><th class="num">近 24 小时</th><th class="num">运行</th><th class="num">烧录记录</th><th class="num">老化轮次</th><th class="num">存储占用</th><th>最近上报</th></tr></thead>
              <tbody>
                <tr v-for="row in cloudSites" :key="row.site.code">
                  <td><span class="cell-main">{{ row.site.name || row.site.code }}</span><span class="cell-sub mono">{{ row.site.code }}</span></td>
                  <td><span class="badge" :class="!row.site.enabled ? 'badge-pending' : row.site.online ? 'badge-pass' : 'badge-warning'">{{ !row.site.enabled ? "已停用" : row.site.online ? "在线" : "离线" }}</span></td>
                  <td class="num">{{ fmtInt(row.metrics?.master.flows) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.master.products) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.master.stations) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.reports.count) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.reports.recent) }}<span class="cell-sub">通过 {{ fmtInt(row.metrics?.reports.recent_pass) }}</span></td>
                  <td class="num">{{ fmtInt(row.metrics?.runs) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.flash_records) }}</td>
                  <td class="num">{{ fmtInt(row.metrics?.aging_cycles) }}</td>
                  <td class="num">{{ fmtBytes(row.metrics?.reports.bytes ?? null) }}</td>
                  <td>{{ row.site.last_seen_at ? fmtTime(row.site.last_seen_at) : "从未" }}</td>
                </tr>
                <tr class="total">
                  <td>合计</td><td>在线 {{ cloudTotals.online }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.master.flows) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.master.products) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.master.stations) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.reports) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.reports_recent) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.runs) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.flash_records) }}</td>
                  <td class="num">{{ fmtInt(cloudTotals.aging_cycles) }}</td>
                  <td class="num">{{ fmtBytes(cloudTotals.reports_bytes) }}</td><td />
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>还没有站点</b><span>在「站点管理」里新增第一个工厂</span></div>
        </template>
      </Panel>

      <Panel v-if="!hubConsole.cloud" class="span-5" eyebrow="DASHBOARD" title="看板设置" :loading="loading">
        <form class="form-grid" @submit.prevent="saveSettings">
          <label class="field wide">
            <span>日产能目标（台）</span>
            <input v-model.number="settings.daily_target" class="input" type="number" min="0" max="10000000" :disabled="!settings.loaded" />
            <small>填了之后看板显示“日目标达成”；0 = 不设目标</small>
          </label>
          <label class="field wide">
            <span>老化通过轮次明细保留天数</span>
            <input v-model.number="settings.aging_pass_keep_days" class="input" type="number" min="0" max="3650" :disabled="!settings.loaded" />
            <small>过了保留期的“通过”轮次明细会被清掉，省磁盘；台档案与良率统计不受影响。0 = 永久保留</small>
          </label>
          <div class="form-actions wide">
            <button class="btn btn-primary" type="submit" :disabled="settings.saving || !settings.loaded">{{ settings.saving ? "保存中…" : "保存" }}</button>
          </div>
        </form>
      </Panel>

      <Panel :class="hubConsole.cloud ? 'span-12' : 'span-7'" eyebrow="INGEST" title="最近收到的数据批次" :loading="batches.loading.value" :error="batches.error.value" :keep-content="!!batches.data.value" :busy="batches.busy.value" @retry="batches.refresh()" :pad="false">
        <template #tools><span class="panel-note">终端每传上来一批数据记一条（排障用）</span></template>
        <template v-if="batches.data.value">
          <div v-if="batches.data.value.length" class="table-wrap scroll-big">
            <table class="data-table">
              <thead><tr><th v-if="hubConsole.cloud">站点</th><th>接收时间</th><th>工站</th><th>内容</th><th class="num">事件数</th><th>批次号</th></tr></thead>
              <tbody>
                <tr v-for="item in batches.data.value" :key="`${item.site}-${item.batch_id}`">
                  <td v-if="hubConsole.cloud">{{ siteName(item.site) }}</td>
                  <td class="mono">{{ fmtTime(item.received_at) }}</td>
                  <td class="mono">{{ item.station_code || "—" }}</td>
                  <td><span class="badge" :class="item.kind === 'run' ? 'badge-running' : 'badge-pending'">{{ KIND_LABEL[item.kind] || item.kind }}</span></td>
                  <td class="num">{{ fmtInt(item.event_count) }}</td>
                  <td class="mono clipped" :title="item.batch_id">{{ shortBatch(item.batch_id) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>还没有收到数据</b><span>终端连上并上传后，这里会出现收到的批次</span></div>
        </template>
      </Panel>

      <Panel v-if="!hubConsole.cloud" class="span-12" eyebrow="MAINTENANCE" title="数据维护" :loading="loading && !backups.loaded">
        <template #tools>
          <button class="btn btn-secondary btn-small" type="button" :disabled="backups.purging" @click="runPurge"><Icon name="refresh" />立即清理</button>
          <button class="btn btn-primary btn-small" type="button" :disabled="backups.creating" @click="createBackup">{{ backups.creating ? "备份中…" : "立即备份" }}</button>
        </template>
        <div v-if="backups.items.length" class="table-wrap">
          <table class="data-table">
            <thead><tr><th>备份文件</th><th>创建时间</th><th>类型</th><th class="num">大小</th><th class="num">库</th><th class="num">固件文件</th><th></th></tr></thead>
            <tbody>
              <tr v-for="item in backups.items" :key="item.name">
                <td><span class="cell-main mono">{{ item.name }}</span></td>
                <td>{{ item.created_at }}</td>
                <td><span class="badge" :class="item.auto ? 'badge-pending' : 'badge-pass'">{{ item.auto ? "自动" : "手动" }}</span></td>
                <td class="num">{{ fmtBytes(item.size) }}</td>
                <td class="num">{{ fmtBytes(item.db_bytes) }}</td>
                <td class="num">{{ fmtInt(item.firmware_files) }}</td>
                <td class="row-actions">
                  <button type="button" class="btn btn-secondary btn-small" @click="downloadBackup(item.name)">下载</button>
                  <button class="btn btn-secondary btn-small" type="button" @click="removeBackup(item)">删除</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="panel-state state-empty">
          <b>还没有备份</b>
          <span>点「立即备份」把 hub 数据库与固件仓存成一份 zip；每天也会按设置自动备份（保留最近 7 份），用启动器 --hub --restore 可恢复</span>
        </div>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
tr.total td { border-top: 1px solid var(--border-strong); background: rgba(34, 211, 238, .05); color: var(--text); font-weight: 600; }
.clipped { max-width: 220px; overflow: hidden; font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.scroll-big { max-height: 420px; overflow-y: auto; }
</style>
