<script setup lang="ts">
/** 系统设置页（管理员）：工位策略、数据备份、操作日志三个分区，各分区按需加载。 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { onBeforeRouteLeave } from "vue-router";
import { api, apiDownload } from "../lib/api";
import { formatFileSize, formatTime, roleText } from "../lib/format";
import type { AuditLogResponse, BackupInfo, MaintenanceResult, StationSettings } from "../lib/types";
import { confirmDialog } from "../stores/confirm";
import { data, loadMasterData, loadStationSettings } from "../stores/data";
import { toast } from "../stores/toast";
import Pager from "../components/Pager.vue";

type Tab = "station" | "backup" | "audit";
const tabs: { key: Tab; label: string }[] = [
  { key: "station", label: "工位策略" },
  { key: "backup", label: "数据备份" },
  { key: "audit", label: "操作日志" },
];
const tab = ref<Tab>("station");

const loading = ref(true);
const loadError = ref("");

// ---------- 工位策略 ----------

const policy = reactive({
  station: "",
  operator: "",
  snPattern: "",
  snHubGuard: true,
  snOfflinePolicy: "local",
  debugMode: false,
  maxRetests: 3,
  maxParallelTests: 8,
  flashJobParallel: 4,
  flashStallTimeoutS: 180,
  autoUpload: false,
  reportSaveDir: "reports",
  autoStart: false,
  agingKeepDays: 30,
  auditKeepDays: 365,
});
const backupPolicy = reactive({ autoBackup: true, intervalHours: 24, keep: 7 });
// “已保存”时的表单样子。必须是响应式的：保存回来的值和表单里一模一样时表单不会变化，
// 普通变量的话“有没有未保存修改”会一直停在保存前的 true。
const policySnapshot = ref("");
const backupSnapshot = ref("");
const policyDirty = computed(() => JSON.stringify(policy) !== policySnapshot.value);
const backupDirty = computed(() => JSON.stringify(backupPolicy) !== backupSnapshot.value);
const saving = ref(false);

/** 切到别的页面时哪张表单有未保存的修改，返回它的名字（都没有返回空串）。 */
function dirtyFormName(): string {
  const names: string[] = [];
  if (policyDirty.value) names.push("工位策略");
  if (backupDirty.value) names.push("备份策略");
  return names.join("、");
}

/** 离开本页（侧边栏导航）前先确认，避免改了一半的策略悄悄丢掉（与通讯配置页、流程编排页一致）。 */
onBeforeRouteLeave(async () => {
  const names = dirtyFormName();
  if (!names) return true;
  return confirmDialog({
    title: "放弃未保存的修改？",
    message: `${names}的修改还没有保存，离开本页后会丢失。`,
    confirmLabel: "放弃修改",
    danger: true,
  });
});

/** 把后端返回的设置填进两张表单，并记下“已保存”的样子（用来提示有没有没保存的修改）。 */
const policySources = ref<Record<string, string>>({});

async function loadPolicySources() {
  try {
    policySources.value = await api<Record<string, string>>("/api/policy-sources");
  } catch {
    policySources.value = {};
  }
}

function applySettings(settings: StationSettings) {
  void loadPolicySources();
  data.settings = settings;
  policy.station = settings.station_id || "";
  policy.operator = settings.operator || "";
  policy.snPattern = settings.sn_pattern || "";
  policy.snHubGuard = settings.sn_offline_policy === "forbid" || (settings.sn_hub_guard ?? true);
  policy.snOfflinePolicy = settings.sn_offline_policy || "local";
  policy.debugMode = Boolean(settings.debug_mode);
  policy.maxRetests = settings.max_retests ?? 3;
  policy.maxParallelTests = settings.max_parallel_tests ?? 8;
  policy.flashJobParallel = settings.flash_job_parallel ?? 4;
  policy.flashStallTimeoutS = settings.flash_stall_timeout_s ?? 180;
  policy.autoUpload = Boolean(settings.auto_upload);
  policy.reportSaveDir = settings.report_save_dir || "";
  policy.autoStart = Boolean(settings.auto_start);
  policy.agingKeepDays = settings.aging_keep_days ?? 30;
  policy.auditKeepDays = settings.audit_keep_days ?? 365;
  policySnapshot.value = JSON.stringify(policy);
  backupPolicy.autoBackup = settings.auto_backup ?? true;
  backupPolicy.intervalHours = settings.backup_interval_hours ?? 24;
  backupPolicy.keep = settings.backup_keep ?? 7;
  backupSnapshot.value = JSON.stringify(backupPolicy);
}

async function loadSettings() {
  loading.value = true;
  loadError.value = "";
  try {
    applySettings(await loadStationSettings());
  } catch (error) {
    loadError.value = (error as Error).message;
  } finally {
    loading.value = false;
  }
}

function clampInt(value: unknown, min: number, max: number): number {
  return Math.min(max, Math.max(min, Math.trunc(Number(value)) || 0));
}

async function savePolicy() {
  if (saving.value) return;
  saving.value = true;
  try {
    applySettings(await api<StationSettings>("/api/settings", {
      method: "PUT",
      body: {
        station_id: policy.station.trim(),
        operator: policy.operator.trim(),
        sn_pattern: policy.snPattern.trim(),
        sn_hub_guard: policy.snHubGuard,
        sn_offline_policy: policy.snOfflinePolicy,
        debug_mode: policy.debugMode,
        max_retests: clampInt(policy.maxRetests, 0, 20),
        max_parallel_tests: clampInt(policy.maxParallelTests, 1, 32),
        flash_job_parallel: clampInt(policy.flashJobParallel, 1, 16),
        flash_stall_timeout_s: clampInt(policy.flashStallTimeoutS, 30, 3600),
        auto_upload: policy.autoUpload,
        report_save_dir: policy.reportSaveDir.trim(),
        auto_start: policy.autoStart,
        aging_keep_days: clampInt(policy.agingKeepDays, 0, 3650),
        audit_keep_days: clampInt(policy.auditKeepDays, 0, 3650),
      },
    }));
    toast("工位策略已保存", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

async function saveBackupPolicy() {
  if (saving.value) return;
  saving.value = true;
  try {
    applySettings(await api<StationSettings>("/api/settings", {
      method: "PUT",
      body: {
        auto_backup: backupPolicy.autoBackup,
        backup_interval_hours: clampInt(backupPolicy.intervalHours, 1, 720),
        backup_keep: clampInt(backupPolicy.keep, 1, 100),
      },
    }));
    toast("备份策略已保存", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

/** 工位编号候选：启用工站 + 当前值兜底。 */
const stationOptions = computed(() => {
  const enabled = data.master.stations.filter((item) => item.enabled);
  const options = [{ value: "", label: "请选择工站" }];
  options.push(...enabled.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  const current = policy.station;
  if (current && !enabled.some((item) => item.code === current)) {
    const known = data.master.stations.find((item) => item.code === current);
    options.push({ value: current, label: `${current} · ${known ? "已停用" : "不在主数据"}` });
  }
  return options;
});

// SN 规则的样例试配：JS 正则与 Python 的 re 写法略有差别，这里只做近似预览，最终以后端校验为准
const snSample = ref("");
const snRegex = computed(() => {
  try {
    return new RegExp(policy.snPattern.trim());
  } catch {
    return null;
  }
});
const snSampleResult = computed(() => {
  const sample = snSample.value.trim();
  if (!snRegex.value || !sample) return null;
  return snRegex.value.test(sample);
});

// ---------- 数据备份 ----------

const backups = ref<BackupInfo[] | null>(null);
const creatingBackup = ref(false);
const maintaining = ref(false);

async function loadBackups() {
  try {
    backups.value = await api<BackupInfo[]>("/api/backup");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function createBackup() {
  creatingBackup.value = true;
  try {
    const created = await api<BackupInfo>("/api/backup", { method: "POST" });
    toast(`备份已创建：${created.name}`, "success");
    await loadBackups();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    creatingBackup.value = false;
  }
}

async function downloadBackup(item: BackupInfo) {
  try {
    await apiDownload(`/api/backup/${encodeURIComponent(item.name)}/download`, item.name);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function deleteBackup(item: BackupInfo) {
  const ok = await confirmDialog({
    title: "删除备份文件",
    message: `删除备份文件 ${item.name}？删除后无法恢复。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/backup/${encodeURIComponent(item.name)}`, { method: "DELETE" });
    toast("备份已删除", "success");
    await loadBackups();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 立即跑一轮维护：清掉过期的老化轮次记录与操作日志，到间隔了就顺手自动备份。 */
async function runMaintenance() {
  maintaining.value = true;
  try {
    const result = await api<MaintenanceResult>("/api/maintenance/purge", { method: "POST" });
    if (result.errors.length) {
      toast(`维护完成，但有 ${result.errors.length} 项失败：${result.errors.join("；")}`, "error");
    } else {
      toast(`维护完成：清理老化轮次 ${result.cycles} 条、操作日志 ${result.logs} 条${result.backup ? "，已自动备份" : ""}`, "success");
    }
    await loadBackups();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    maintaining.value = false;
  }
}

// ---------- 操作日志 ----------

const auditFilters = reactive({ username: "", action: "" });
const audit = ref<AuditLogResponse | null>(null);
const auditActions = ref<string[]>([]);
const auditPage = ref(0);
const AUDIT_PAGE_SIZE = 50;

async function loadAudit() {
  const params = new URLSearchParams();
  if (auditFilters.username.trim()) params.set("username", auditFilters.username.trim());
  if (auditFilters.action) params.set("action", auditFilters.action);
  params.set("limit", String(AUDIT_PAGE_SIZE));
  params.set("offset", String(auditPage.value * AUDIT_PAGE_SIZE));
  try {
    const result = await api<AuditLogResponse>(`/api/audit-logs?${params}`);
    audit.value = result;
    auditActions.value = result.actions;
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function searchAudit() {
  auditPage.value = 0;
  void loadAudit();
}

function auditDetail(entry: Record<string, unknown>): string {
  return Object.keys(entry).length ? JSON.stringify(entry, null, 2) : "";
}

// 切到某个分区时才加载它的数据（之后留在内存里，来回切换不重复请求）
watch(tab, (next) => {
  if (next === "backup" && backups.value === null) void loadBackups();
  if (next === "audit" && audit.value === null) void loadAudit();
});

onMounted(() => {
  void loadSettings();
  void loadMasterData();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>系统设置</h2>
        <p>工位策略、数据备份与操作日志。保存后立即生效，服务重启后保持。</p>
      </div>
    </div>

    <div class="section-tabs" role="tablist">
      <button
        v-for="item in tabs"
        :key="item.key"
        role="tab"
        type="button"
        :aria-selected="tab === item.key"
        :class="{ active: tab === item.key }"
        @click="tab = item.key"
      >{{ item.label }}</button>
    </div>

    <!-- 工位策略 -->
    <template v-if="tab === 'station'">
      <div v-if="loading" class="card skeleton">正在读取设置…</div>
      <div v-else-if="loadError" class="notice danger">
        <span>{{ loadError }}</span>
        <button class="text-button" @click="loadSettings">重试</button>
      </div>
      <form v-else class="card policy-card" @submit.prevent="savePolicy">
        <div class="card-header">
          <div><span class="eyebrow">STATION POLICY</span><h2>工位策略</h2></div>
          <span v-if="policyDirty" class="badge badge-warning">有未保存的修改</span>
        </div>
        <div class="card-body">
          <h3 class="group-title">工位与操作员</h3>
          <div class="config-grid">
            <div class="field">
              <label for="setting-station">工位编号</label>
              <span class="src-badge" :class="'src-' + (policySources['station_id'] || 'default')" :title="policySources['station_id'] === 'hub' ? '值来自主服务端策略模板（本机未覆盖）' : policySources['station_id'] === 'local' ? '本机覆盖：主服务端模板不再自动改这个值' : '使用内置默认值'">{{ policySources['station_id'] === 'hub' ? 'Hub 模板' : policySources['station_id'] === 'local' ? '本机覆盖' : '默认' }}</span>
              <select id="setting-station" v-model="policy.station" required>
                <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <small>候选来自工站主数据，可在「MES 集成」页同步或本地添加；主服务端指派工站后，此处只作本机默认兜底</small>
            </div>
            <div class="field">
              <label for="setting-operator">默认操作员</label>
              <input id="setting-operator" v-model="policy.operator" required>
              <small>仅用于 MES 报文预览等未登录场景；正式测试记录的操作员始终是登录账号</small>
            </div>
          </div>

          <h3 class="group-title">扫码与复测</h3>
          <div class="config-grid">
            <div class="field span-2">
              <label for="setting-sn-pattern">SN 正则校验规则</label>
              <span class="src-badge" :class="'src-' + (policySources['sn_pattern'] || 'default')" :title="policySources['sn_pattern'] === 'hub' ? '值来自主服务端策略模板（本机未覆盖）' : policySources['sn_pattern'] === 'local' ? '本机覆盖：主服务端模板不再自动改这个值' : '使用内置默认值'">{ policySources['sn_pattern'] === 'hub' ? 'Hub 模板' : policySources['sn_pattern'] === 'local' ? '本机覆盖' : '默认' }</span>
              <input id="setting-sn-pattern" v-model="policy.snPattern" class="mono" required spellcheck="false">
              <small>扫到的 SN 必须匹配该规则才会放行。默认：字母或数字开头，4~64 位，可含 . _ -</small>
            </div>
            <div class="field">
              <label for="setting-max-retests">失败复测次数上限（0–20）</label>
              <span class="src-badge" :class="'src-' + (policySources['max_retests'] || 'default')">{{ policySources['max_retests'] === 'hub' ? 'Hub 模板' : policySources['max_retests'] === 'local' ? '本机覆盖' : '默认' }}</span>
              <input id="setting-max-retests" v-model.number="policy.maxRetests" type="number" min="0" max="20" step="1">
              <small>测试失败的 SN 允许复测的次数，0 表示失败后禁止复测；已合格的 SN 始终禁止重复测试</small>
            </div>
            <div class="field">
              <label for="setting-sn-hub-guard">Hub 集中 SN 防重</label>
              <span class="src-badge" :class="'src-' + (policySources['sn_hub_guard'] || 'default')">{{ policySources['sn_hub_guard'] === 'hub' ? 'Hub 模板' : policySources['sn_hub_guard'] === 'local' ? '本机覆盖' : '默认' }}</span>
              <select id="setting-sn-hub-guard" v-model="policy.snHubGuard" :disabled="policy.snOfflinePolicy === 'forbid'">
                <option :value="true">开启（连上 Hub 时已测 SN 与在测占用由 Hub 统一判定）</option>
                <option :value="false">关闭（只按本机本地已测记录判定）</option>
              </select>
              <small>多台电脑同时测不同机器建议开启：某台电脑测过的 SN 会实时传到 Hub，其它电脑再扫同一 SN 会被统一拦截；SN 格式仍按本机规则校验</small>
            </div>
            <div class="field">
              <label for="setting-sn-offline-policy">未连接 Hub 时的 SN 策略</label>
              <span class="src-badge" :class="'src-' + (policySources['sn_offline_policy'] || 'default')">{{ policySources['sn_offline_policy'] === 'hub' ? 'Hub 模板' : policySources['sn_offline_policy'] === 'local' ? '本机覆盖' : '默认' }}</span>
              <select id="setting-sn-offline-policy" v-model="policy.snOfflinePolicy"
                @change="policy.snOfflinePolicy === 'forbid' && (policy.snHubGuard = true)">
                <option value="local">按本机本地规则（默认）</option>
                <option value="allow">断网放行（联网后记录自动补传 Hub）</option>
                <option value="forbid">必须连接 Hub 才允许开测</option>
              </select>
              <small>多终端生产建议选“必须连接 Hub”，此时强制开启集中防重。断网期间禁止新开测，恢复后补传已有记录。</small>
            </div>
            <div class="field">
              <label for="setting-max-parallel">最大并行测试数（1–32）</label>
              <span class="src-badge" :class="'src-' + (policySources['max_parallel_tests'] || 'default')">{{ policySources['max_parallel_tests'] === 'hub' ? 'Hub 模板' : policySources['max_parallel_tests'] === 'local' ? '本机覆盖' : '默认' }}</span>
              <input id="setting-max-parallel" v-model.number="policy.maxParallelTests" type="number" min="1" max="32" step="1">
              <small>仅限制本机总并发。同一台电脑每个工站同时运行一个生产测试。同一工站可由多台独立终端同时测试不同 SN。</small>
            </div>
            <div class="field">
              <label for="setting-flash-parallel">烧录台并行数（1–16）</label>
              <input id="setting-flash-parallel" v-model.number="policy.flashJobParallel" type="number" min="1" max="16" step="1">
              <small>烧录台同时执行的烧录任务数：不同通道（不同串口/探针）并行，同一通道一次只烧一台</small>
            </div>
            <div class="field">
              <label for="setting-flash-stall">烧录卡死判定（秒，30–3600）</label>
              <input id="setting-flash-stall" v-model.number="policy.flashStallTimeoutS" type="number" min="30" max="3600" step="10">
              <small>连续这么多秒没有烧录进度就断开烧录器并把任务判失败，防止厂商工具挂死后一直占着工位</small>
            </div>
            <div class="field">
              <label for="sn-sample">用样例 SN 试一下规则</label>
              <div class="sample-row">
                <input id="sn-sample" v-model="snSample" class="mono" placeholder="输入一个 SN" spellcheck="false">
                <span v-if="snSampleResult === true" class="badge badge-pass">匹配</span>
                <span v-else-if="snSampleResult === false" class="badge badge-fail">不匹配</span>
              </div>
              <small>浏览器里的近似校验，保存时以后端校验为准</small>
            </div>
            <label class="toggle-row span-2">
              <span><strong>扫码即测</strong><small>扫码预检通过后直接开始测试，不用再点「开始测试」或按 F2</small></span>
              <input v-model="policy.autoStart" type="checkbox"><i />
            </label>
            <label class="toggle-row span-2">
              <span><strong>调试模式</strong><small>调试这台终端时打开：数据同步与自动上报停用、测试数据不进同步队列（切回正式模式也不会补传），页面顶部显示调试横幅</small></span>
              <input v-model="policy.debugMode" type="checkbox"><i />
            </label>
          </div>

          <h3 class="group-title">上传与数据保留</h3>
          <div class="config-grid">
            <label class="toggle-row span-2">
              <span><strong>报告完成后自动上传 MES</strong><small>上传失败时保留报告，可在报告中心重试</small></span>
              <input v-model="policy.autoUpload" type="checkbox"><i />
            </label>
            <div class="field span-2">
              <label for="setting-report-dir">测试报告本地保存目录</label>
              <input id="setting-report-dir" v-model="policy.reportSaveDir" class="mono" spellcheck="false" placeholder="reports">
              <small>每次测试结束自动把报告存成 PDF 文件，合格与不合格都保存：按「产品型号_SN_测试结束时间」命名，分 PASS / FAIL 子目录存放，可直接打印；相对路径基于数据目录（默认 reports），留空关闭</small>
            </div>
            <div class="field">
              <label for="setting-aging-keep">老化「通过」轮次保留天数</label>
              <input id="setting-aging-keep" v-model.number="policy.agingKeepDays" type="number" min="0" max="3650" step="1">
              <small>0 表示不清理；失败和手动停止的轮次一直保留到删除任务</small>
            </div>
            <div class="field">
              <label for="setting-audit-keep">操作日志保留天数</label>
              <input id="setting-audit-keep" v-model.number="policy.auditKeepDays" type="number" min="0" max="3650" step="1">
              <small>0 表示不清理</small>
            </div>
          </div>

          <div class="form-actions">
            <span v-if="policyDirty" class="note">修改后需要保存才生效</span>
            <button v-if="policyDirty" class="btn btn-ghost" type="button" @click="loadSettings">放弃修改</button>
            <button class="btn btn-primary" type="submit" :disabled="saving || !policyDirty">{{ saving ? "保存中…" : "保存工位策略" }}</button>
          </div>
        </div>
      </form>
    </template>

    <!-- 数据备份 -->
    <template v-else-if="tab === 'backup'">
      <div v-if="loading" class="card skeleton">正在读取设置…</div>
      <div v-else class="stack">
        <article class="card">
          <div class="card-header">
            <div><span class="eyebrow">BACKUP POLICY</span><h2>自动备份策略</h2></div>
            <span v-if="backupDirty" class="badge badge-warning">有未保存的修改</span>
          </div>
          <div class="card-body">
            <div class="config-grid">
              <label class="toggle-row span-2">
                <span><strong>自动备份</strong><small>服务启动时以及后台维护时，距上次自动备份超过间隔就备一次</small></span>
                <input v-model="backupPolicy.autoBackup" type="checkbox"><i />
              </label>
              <div class="field">
                <label for="backup-interval">备份间隔（小时）</label>
                <input id="backup-interval" v-model.number="backupPolicy.intervalHours" type="number" min="1" max="720" step="1">
              </div>
              <div class="field">
                <label for="backup-keep">自动备份保留份数</label>
                <input id="backup-keep" v-model.number="backupPolicy.keep" type="number" min="1" max="100" step="1">
                <small>超出份数的旧自动备份会被删除；手动备份不受影响</small>
              </div>
            </div>
            <div class="form-actions">
              <button class="btn btn-ghost" type="button" :disabled="maintaining" @click="runMaintenance">
                {{ maintaining ? "维护中…" : "立即清理过期记录" }}
              </button>
              <button class="btn btn-primary" type="button" :disabled="saving || !backupDirty" @click="saveBackupPolicy">保存备份策略</button>
            </div>
            <p class="maintenance-note">后台每 6 小时自动执行一轮：清理过期的老化轮次记录与操作日志，并按需自动备份。</p>
          </div>
        </article>

        <article class="card">
          <div class="card-header">
            <div><span class="eyebrow">BACKUPS</span><h2>备份文件</h2></div>
            <div class="toolbar-actions">
              <button class="btn btn-primary" :disabled="creatingBackup" @click="createBackup">{{ creatingBackup ? "备份中…" : "立即备份" }}</button>
            </div>
          </div>
          <div v-if="backups === null" class="skeleton">正在读取备份列表…</div>
          <div v-else-if="!backups.length" class="empty-state">
            <b>还没有备份</b>
            点击「立即备份」生成第一份；之后服务会按上面的策略自动备份
          </div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead><tr><th>备份文件</th><th>备份时间</th><th>类型</th><th>大小</th><th>内容</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="item in backups" :key="item.name">
                  <td><span class="sn-primary mono">{{ item.name }}</span></td>
                  <td class="num">{{ item.created_at || "—" }}</td>
                  <td><span class="badge" :class="item.auto ? 'badge-idle' : 'badge-pass'">{{ item.auto ? "自动" : "手动" }}</span></td>
                  <td class="num">{{ formatFileSize(item.size) }}</td>
                  <td>
                    <span v-if="item.broken" class="badge badge-fail">文件损坏</span>
                    <span v-else class="sn-secondary">数据库 {{ formatFileSize(item.db_bytes || 0) }} · 固件 {{ item.firmware_files || 0 }} 个</span>
                  </td>
                  <td>
                    <div class="table-actions">
                      <button class="text-button" @click="downloadBackup(item)">下载</button>
                      <button class="text-button danger" @click="deleteBackup(item)">删除</button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="card-body restore-help">
            <strong>恢复方法</strong>
            <ol>
              <li>停止服务（关闭程序窗口或结束进程）。</li>
              <li>在程序目录执行 <code>python src/main.py --restore &lt;备份文件.zip&gt;</code>（打包版：<code>testsystem.exe --restore &lt;备份文件.zip&gt;</code>）。</li>
              <li>重新启动服务。恢复前的数据会挪到数据目录下的 <code>restore-previous</code> 文件夹，不会丢失；所有账号需要重新登录。</li>
            </ol>
            <p>备份文件默认在数据目录的 <code>backups</code> 文件夹里，建议定期下载到 U 盘或网盘，不要只留在本机。</p>
          </div>
        </article>
      </div>
    </template>

    <!-- 操作日志 -->
    <article v-else class="card">
      <form class="audit-filter" @submit.prevent="searchAudit">
        <div class="filter-bar">
          <div class="field wide">
            <label for="audit-username">账号</label>
            <input id="audit-username" v-model="auditFilters.username" placeholder="输入账号关键字" spellcheck="false">
          </div>
          <div class="field">
            <label for="audit-action">操作</label>
            <select id="audit-action" v-model="auditFilters.action">
              <option value="">全部操作</option>
              <option v-for="action in auditActions" :key="action" :value="action">{{ action }}</option>
            </select>
          </div>
          <button class="btn btn-secondary" type="submit">查询</button>
        </div>
      </form>
      <div v-if="!audit" class="skeleton">正在读取操作日志…</div>
      <template v-else>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>时间</th><th>账号</th><th>操作</th><th>对象</th><th>结果</th><th>来源 IP</th><th></th></tr></thead>
            <tbody>
              <tr v-for="entry in audit.items" :key="entry.id">
                <td class="num">{{ formatTime(entry.created_at) }}</td>
                <td>
                  <span class="sn-primary">{{ entry.username || "未登录" }}</span>
                  <span class="sn-secondary">{{ roleText(entry.role) }}</span>
                </td>
                <td>{{ entry.action }}</td>
                <td><span class="sn-primary">{{ entry.target || "—" }}</span>
                  <span v-if="entry.detail?.change_note" class="sn-secondary" style="white-space:pre-wrap;overflow-wrap:anywhere">{{ entry.detail.change_note }}</span>
                </td>
                <td><span class="badge" :class="entry.success ? 'badge-pass' : 'badge-fail'">{{ entry.success ? "成功" : "失败" }} {{ entry.status_code }}</span></td>
                <td class="num">{{ entry.ip || "—" }}</td>
                <td>
                  <details v-if="auditDetail(entry.detail)">
                    <summary class="text-button">详情</summary>
                    <pre class="code-view">{{ auditDetail(entry.detail) }}</pre>
                  </details>
                </td>
              </tr>
              <tr v-if="!audit.items.length"><td colspan="7" class="empty-row">没有符合条件的操作记录</td></tr>
            </tbody>
          </table>
        </div>
        <div class="table-footer">
          <Pager :page="auditPage" :page-size="AUDIT_PAGE_SIZE" :total="audit.total" @change="(page) => { auditPage = page; loadAudit(); }" />
        </div>
      </template>
    </article>
  </div>
</template>

<style scoped>
.policy-card { max-width: 880px; }
.group-title {
  margin: 20px 0 12px;
  padding-bottom: 7px;
  border-bottom: 1px solid var(--border);
  color: var(--text-3);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: .06em;
}
.group-title:first-child { margin-top: 0; }
.sample-row { position: relative; }
.sample-row input { padding-right: 76px; }
.sample-row .badge { position: absolute; right: 9px; top: 6px; }

.stack { display: flex; flex-direction: column; gap: 16px; }
.maintenance-note { margin-top: 12px; color: var(--text-3); font-size: 12.5px; }
.restore-help { border-top: 1px solid var(--border); color: var(--text-2); font-size: 12.5px; }
.restore-help strong { display: block; margin-bottom: 6px; color: var(--text); font-size: 13px; }
.restore-help ol { margin: 0; padding-left: 20px; display: grid; gap: 4px; }
.restore-help p { margin-top: 8px; color: var(--text-3); }
.restore-help code { padding: 1px 6px; border: 1px solid var(--border); border-radius: 5px; background: var(--surface-3); color: var(--text); font: 12px var(--font-mono); }

.audit-filter { padding: 14px 18px; border-bottom: 1px solid var(--border); }
@media (max-width: 720px) { .audit-filter { padding: 12px 14px; } }
/* 策略来源徽标：Hub 模板 / 本机覆盖 / 默认 */
.src-badge {
  display: inline-flex; align-items: center; margin-left: 8px; padding: 0 8px; height: 18px;
  border-radius: 5px; font-size: 10.5px; font-weight: 700; vertical-align: middle;
}
.src-badge.src-hub { background: var(--primary-soft); color: var(--primary-strong); border: 1px solid var(--primary-border); }
.src-badge.src-local { background: rgba(63, 210, 127, .12); color: #6ee7b7; border: 1px solid rgba(63, 210, 127, .35); }
.src-badge.src-default { background: var(--surface-3); color: var(--text-3); }
</style>
