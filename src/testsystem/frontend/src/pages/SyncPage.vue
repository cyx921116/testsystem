<script setup lang="ts">
/** 数据同步页：把这台终端接进主服务端（Hub），查看队列/冲突/失败并人工处理。
 *
 * 接入不用逐台填 token：填一个接入码（服务端是开放接入时什么都不用填），终端自己登记；
 * 服务端打开「允许终端自动发现」时连地址都不用填，终端在局域网里自己找。
 * 主数据（流程/工站/产品）在本机保存后自动进入 outbox，由后台线程推送到 Hub；
 * 其他终端对同一实体的改动通过 Hub 分发回来。并发改动按「最后修改的最新版本」自动收敛；
 * 本地改动被覆盖时会留档在冲突列表，可另存副本或放弃本地，改动推上去获胜后留档自动了结。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { formatTime } from "../lib/format";
import type { HubSyncStatus, SyncConflict, SyncError } from "../lib/types";
import { session } from "../stores/session";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import PasswordInput from "../components/PasswordInput.vue";

const status = ref<HubSyncStatus | null>(null);
const conflicts = ref<SyncConflict[]>([]);
const errors = ref<SyncError[]>([]);
const loading = ref(true);
const loadError = ref("");
const busy = ref("");
const formLoaded = ref(false);
const historySince = ref("");
const historyUntil = ref("");

const form = reactive({
  enabled: false,
  url: "",
  enroll_code: "",
  token: "",
  station_code: "",
  discovery: true,
  interval_seconds: 30,
  timeout_seconds: 15,
  verify_tls: true,
});

const isAdmin = computed(() => session.user?.role === "admin");

/** 这一项是不是写在配置文件里、由配置文件管理的（页面上锁定） */
const managedKeys = computed(() => new Set(status.value?.config.managed ?? []));
const managedNote = "写在配置文件 testsystem.conf 的 [hub] 段里（或环境变量 TESTSYSTEM_HUB_*），请在那里改，改完重启生效";
/** 页面上有输入框、会被锁定的项；查找端口（discovery_port）不在页面上，不算 */
const LOCKABLE_KEYS: readonly string[] = ["enabled", "discovery", "url", "enroll_code", "station_code"];
const hasLockedField = computed(() => [...managedKeys.value].some((key) => LOCKABLE_KEYS.includes(key)));

const connectionLabel = computed(() => {
  const value = status.value;
  if (!value) return "读取中";
  if (!value.config.enabled) return "未启用";
  if (value.discovering) return "正在查找主服务端";
  if (value.last_error) {
    // 连不上才算「连接异常」；被主服务端拒绝是数据/配置问题，别让人去查网络
    if (value.last_error_kind === "unreachable") return "连接异常";
    if (value.last_error_kind === "rejected") return "同步被拒";
    return "同步错误";
  }
  if (value.last_success_at) return "已连接";
  return "等待首次同步";
});

const connectionBadge = computed(() => {
  const label = connectionLabel.value;
  if (label === "已连接") return "badge-success";
  if (label === "连接异常" || label === "同步错误") return "badge-fail";
  if (label === "同步被拒") return "badge-warning";
  return "badge-pending";
});

/** 「测试连接」用的是已保存的配置：表单里改了还没保存时先提醒，免得以为填了不生效 */
const formDirty = computed(() => {
  const config = status.value?.config;
  if (!config || !formLoaded.value) return false;
  return (
    form.enabled !== config.enabled
    || form.url.trim() !== config.url
    || form.station_code.trim() !== config.station_code
    || form.discovery !== config.discovery
    || form.enroll_code.trim() !== ""
    || form.token.trim() !== ""
  );
});

const entityLabels: Record<string, string> = {
  flow: "流程",
  product: "产品",
  station: "工站",
  firmware: "固件",
  repair: "维修登记",
  run: "测试运行",
  "report.state": "报告状态",
  "flash.batch": "烧录记录",
  "aging.batch": "老化轮次",
  "scan.batch": "扫码预检",
};

/** 主数据版本卡片下面的一行：服务端还有更新的版本没拉到时提示一声 */
const revisionNote = computed(() => {
  const value = status.value;
  const synced = value?.last_success_at ? `最近成功：${formatTime(value.last_success_at)}` : "尚未同步";
  const latest = value?.latest_revision ?? 0;
  return value && latest > value.master_cursor ? `服务端版本 ${latest}，同步中 · ${synced}` : synced;
});

/** 还没到位的固件：每份一行，带上第几次重试和最近一次原因 */
const firmwareRows = computed(() => (status.value?.firmware_pending ?? []).map((item) => ({
  ...item,
  state: item.attempts > 0 ? `第 ${item.attempts} 次重试` : "等待下载",
})));

const pendingRows = computed(() => {
  const pending = status.value?.pending || {};
  return Object.entries(pending).map(([kind, count]) => ({ kind: kindLabel(kind), count }));
});

function kindLabel(kind: string): string {
  if (kind === "master.flow") return "流程";
  if (kind === "master.product") return "产品";
  if (kind === "master.station") return "工站";
  if (kind === "run") return "测试运行";
  if (kind === "report.state") return "报告状态";
  if (kind === "aging.batch") return "老化轮次";
  if (kind === "flash.batch") return "烧录记录";
  return kind;
}

let statusSeq = 0;
let detailsSeq = 0;
let allSeq = 0;
let disposed = false;

async function loadStatus(refreshDetails = true): Promise<void> {
  const ticket = ++statusSeq;
  try {
    const data = await api<HubSyncStatus>("/api/hub/status");
    if (disposed || ticket !== statusSeq) return;
    status.value = data;
    if (!formLoaded.value) {
      form.enabled = data.config.enabled;
      form.url = data.config.url;
      form.station_code = data.config.station_code;
      form.discovery = data.config.discovery;
      form.interval_seconds = data.config.interval_seconds;
      form.timeout_seconds = data.config.timeout_seconds;
      form.verify_tls = data.config.verify_tls;
      formLoaded.value = true;
    }
    loadError.value = "";
    // 轮询发现冲突/失败数量变化时同步刷新明细，不用用户手动点刷新
    if (refreshDetails && (data.conflicts !== conflicts.value.length || data.errors !== errors.value.length)) {
      void loadDetails();
    }
  } catch (error) {
    if (!disposed && ticket === statusSeq) loadError.value = error instanceof Error ? error.message : String(error);
  }
}

async function loadDetails(): Promise<void> {
  const ticket = ++detailsSeq;
  try {
    const [conflictList, errorList] = await Promise.all([
      api<SyncConflict[]>("/api/hub/conflicts?limit=500"),
      api<SyncError[]>("/api/hub/errors?limit=500"),
    ]);
    if (disposed || ticket !== detailsSeq) return;
    conflicts.value = conflictList;
    errors.value = errorList;
  } catch {
    // 状态页失败已经在 loadStatus 里提示，这里不重复弹 toast
  }
}

async function loadAll(): Promise<void> {
  const ticket = ++allSeq;
  loading.value = true;
  await Promise.all([loadStatus(false), loadDetails()]);
  if (!disposed && ticket === allSeq) loading.value = false;
}

async function saveConfig(): Promise<void> {
  busy.value = "save";
  try {
    const body: Record<string, unknown> = {
      enabled: form.enabled,
      url: form.url.trim(),
      station_code: form.station_code.trim(),
      discovery: form.discovery,
      interval_seconds: Number(form.interval_seconds),
      timeout_seconds: Number(form.timeout_seconds),
      verify_tls: form.verify_tls,
    };
    // 接入码 / token 留空就是“不改动”
    if (form.enroll_code.trim()) body.enroll_code = form.enroll_code.trim();
    if (form.token.trim()) body.token = form.token.trim();
    const result = await api<{ message: string }>("/api/hub/config", { method: "PUT", body });
    form.token = "";
    form.enroll_code = "";
    toast(result.message || "同步配置已保存", "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function clearEnrollCode(): Promise<void> {
  const confirmed = await confirmDialog({
    title: "清除接入码",
    message: "清除后这台终端不能再自助接入主服务端（已经拿到的 token 不受影响）。确定继续？",
    confirmLabel: "清除",
    danger: true,
  });
  if (!confirmed) return;
  busy.value = "clear-code";
  try {
    await api("/api/hub/config", { method: "PUT", body: { enroll_code: "" } });
    form.enroll_code = "";
    toast("接入码已清除", "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function clearToken(): Promise<void> {
  const confirmed = await confirmDialog({
    title: "清除设备 token",
    message: "清除后终端会凭接入码重新接入；没有接入码（服务端也不是开放接入）时要等重新填写才能连上。确定继续？",
    confirmLabel: "清除",
    danger: true,
  });
  if (!confirmed) return;
  busy.value = "clear";
  try {
    await api("/api/hub/config", { method: "PUT", body: { token: "" } });
    form.token = "";
    toast("token 已清除", "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function testConnection(): Promise<void> {
  if (formDirty.value) {
    toast("表单里有改动还没保存：先点「保存配置」，再测试连接（测试用的是已保存的配置）");
    return;
  }
  busy.value = "test";
  try {
    const info = await api<Record<string, unknown>>("/api/hub/test", { method: "POST" });
    const where = `Hub ${info.hub_version || ""} / 工站 ${info.station_code || ""}`;
    toast(info.enrolled ? `已自动接入主服务端：${where}` : `连接成功：${where}`, "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function syncNow(): Promise<void> {
  busy.value = "sync";
  try {
    await api("/api/hub/sync-now", { method: "POST" });
    toast("已触发同步，稍后刷新状态", "success");
    if (syncRetryTimer !== undefined) window.clearTimeout(syncRetryTimer);
    syncRetryTimer = window.setTimeout(() => {
      syncRetryTimer = undefined;
      if (!disposed) void loadAll();
    }, 1200);
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function backfill(): Promise<void> {
  const confirmed = await confirmDialog({
    title: "首次上传现有主数据",
    message: "将把本机现有的产品、工站与流程排入上传队列。已有同名数据以服务端版本为准。确定继续？",
    confirmLabel: "开始上传",
  });
  if (!confirmed) return;
  busy.value = "backfill";
  try {
    const result = await api<{ products: number; stations: number; flows: number; message: string }>(
      "/api/hub/backfill",
      { method: "POST" }
    );
    toast(`已排队：产品 ${result.products}、工站 ${result.stations}、流程 ${result.flows}`, "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function backfillData(): Promise<void> {
  const confirmed = await confirmDialog({
    title: "补传历史测试数据",
    message:
      "将把本机现有的测试运行/报告、烧录台记录、老化轮次与审计日志排入上传队列。数据量大时后台会持续一段时间，确定继续？",
    confirmLabel: "开始补传",
  });
  if (!confirmed) return;
  busy.value = "backfill-data";
  try {
    const result = await api<{
      reports: number;
      skipped: number;
      cycles: number;
      truncated: boolean;
      total_reports: number;
    }>("/api/hub/backfill-data", {
      method: "POST",
      body: { since: historySince.value, until: historyUntil.value },
    });
    const extra = result.truncated ? `（共 ${result.total_reports} 份报告，本次只排了 2000 份）` : "";
    toast(`已排队：报告 ${result.reports}、老化轮次 ${result.cycles}${extra}`, result.skipped ? "error" : "success");
    await loadStatus();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function resolveConflict(item: SyncConflict, action: "discard" | "fork"): Promise<void> {
  const title = action === "fork" ? "另存为副本" : "放弃本地改动";
  const confirmed = await confirmDialog({
    title,
    message:
      action === "fork"
        ? "把冲突里的本地版本另存为一份未启用的本地副本，之后可自行修改或发布。确定继续？"
        : "本地版本会被丢弃，当前行保持服务端版本。确定继续？",
    confirmLabel: title,
    danger: action === "discard",
  });
  if (!confirmed) return;
  busy.value = `conflict-${item.id}`;
  try {
    await api(`/api/hub/conflicts/${item.id}/resolve`, { method: "POST", body: { action } });
    toast("冲突已处理", "success");
    await loadAll();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function retryError(item: SyncError): Promise<void> {
  busy.value = `error-${item.id}`;
  try {
    await api(`/api/hub/errors/${item.id}/retry`, { method: "POST" });
    toast("已重新排队", "success");
    await loadAll();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

async function discardError(item: SyncError): Promise<void> {
  const ok = await confirmDialog({
    title: "放弃这条数据？",
    message: `「${entityLabels[item.entity] || item.entity}」${item.entity_key} 将不再上传，运行数据一并清掉，之后无法恢复。`,
    confirmLabel: "放弃",
    danger: true,
  });
  if (!ok) return;
  busy.value = `error-${item.id}`;
  try {
    await api(`/api/hub/errors/${item.id}/discard`, { method: "POST" });
    toast("已放弃", "success");
    await loadAll();
  } catch (error) {
    toast(error instanceof Error ? error.message : String(error), "error");
  } finally {
    busy.value = "";
  }
}

function summaryText(payload: Record<string, unknown>): string {
  const name = payload.name ?? payload.code ?? payload.uid ?? "";
  const version = payload.version !== undefined ? `v${payload.version}` : "";
  const text = [name, version].filter(Boolean).join(" ");
  return text || "（无摘要）";
}

let timer: number | undefined;
let syncRetryTimer: number | undefined;
onMounted(async () => {
  disposed = false;
  await loadAll();
  if (disposed) return;
  timer = window.setInterval(() => {
    void loadStatus();
  }, 5000);
});
onBeforeUnmount(() => {
  disposed = true;
  statusSeq += 1;
  detailsSeq += 1;
  allSeq += 1;
  if (timer !== undefined) window.clearInterval(timer);
  if (syncRetryTimer !== undefined) window.clearTimeout(syncRetryTimer);
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <span class="eyebrow">MASTER DATA SYNC</span>
        <h2>数据同步</h2>
        <p>流程、工站、产品在任意终端维护后先同步到主服务端，再分发到所有终端；测试报告逐步上传汇总。</p>
      </div>
      <div class="toolbar-actions">
        <span class="badge" :class="connectionBadge">{{ connectionLabel }}</span>
        <button class="btn btn-ghost" :disabled="busy !== ''" @click="loadAll">刷新</button>
      </div>
    </div>

    <div v-if="loading" class="card skeleton">正在读取同步状态…</div>
    <div v-else-if="loadError" class="notice danger">
      <span>{{ loadError }}</span>
      <button class="text-button" @click="loadAll">重试</button>
    </div>

    <template v-else>
      <div v-if="status?.debug_mode" class="notice warning">
        <strong>调试模式运行中：</strong>数据同步与自动查找已停用，测试数据不会上报；到「系统设置」页关闭调试模式后恢复同步。
      </div>
      <div class="metric-grid">
        <div class="card metric-card">
          <span class="metric-value">{{ status?.pending_total ?? 0 }}</span>
          <span class="metric-label">待上传</span>
          <span class="metric-sub">{{ pendingRows.length ? pendingRows.map((row) => `${row.kind} ${row.count}`).join(" · ") : "队列为空" }}</span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status?.conflicts ?? 0 }}</span>
          <span class="metric-label">未处理冲突</span>
          <span class="metric-sub">服务端版本已生效</span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status?.errors ?? 0 }}</span>
          <span class="metric-label">同步失败</span>
          <span class="metric-sub">查看下方原因后重试</span>
        </div>
        <div class="card metric-card">
          <span class="metric-value">{{ status?.master_cursor ?? 0 }}</span>
          <span class="metric-label">主数据版本</span>
          <span class="metric-sub">{{ revisionNote }}</span>
        </div>
      </div>

      <div v-if="status?.last_error" class="notice warning">
        <strong>最近一次同步失败：</strong>{{ status.last_error }}
      </div>

      <div v-if="firmwareRows.length" class="notice warning">
        <strong>固件还没到位（引用它的流程等固件到位后才生效）：</strong>
        <div v-for="item in firmwareRows" :key="item.name" class="firmware-row">
          <code>{{ item.name }}</code>
          <span>{{ item.op === "delete" ? "待删除" : `版本 ${item.version || "—"} · ${item.state}` }}</span>
          <span v-if="item.last_error" class="wrap">{{ item.last_error }}</span>
        </div>
      </div>

      <div v-if="status?.discovering" class="notice">
        <strong>正在查找主服务端…</strong>
        <span>没有填地址（或填的地址连不上）：正在局域网里找，找到后自动填上。只在同一个网段内有效，并且服务端要打开「允许终端自动发现」。</span>
      </div>

      <div class="card">
        <div class="card-header">
          <div><span class="eyebrow">CONNECTION</span><h3>主服务端连接</h3></div>
          <span class="sync-note">设备 ID：{{ status?.device_id }}<template v-if="status?.hub_version"> · Hub {{ status.hub_version }} / 站点 {{ status.site_code }}</template></span>
        </div>
        <form class="card-body" @submit.prevent="saveConfig">
          <div class="config-grid">
            <div class="field">
              <label for="hub-enabled">启用同步</label>
              <label class="toggle-row" for="hub-enabled">
                <span>{{ form.enabled ? "已启用" : "未启用" }}</span>
                <input id="hub-enabled" v-model="form.enabled" type="checkbox" :disabled="!isAdmin || managedKeys.has('enabled')" />
                <i />
              </label>
            </div>
            <div class="field">
              <label for="hub-discovery">自动查找主服务端</label>
              <label class="toggle-row" for="hub-discovery">
                <span>{{ form.discovery ? "已开启" : "已关闭" }}</span>
                <input id="hub-discovery" v-model="form.discovery" type="checkbox" :disabled="!isAdmin || managedKeys.has('discovery')" />
                <i />
              </label>
              <small>没填地址、或填的地址连不上 5 分钟后，在局域网里找，找到后自动填上地址<template v-if="managedKeys.has('discovery_port')">；查找端口由配置文件管理</template></small>
            </div>
            <div class="field span-2">
              <label for="hub-url">主服务端地址</label>
              <input
                id="hub-url"
                v-model="form.url"
                placeholder="留空则自动查找；或填 http://192.168.1.10:8100"
                :disabled="!isAdmin || managedKeys.has('url')"
              />
              <small v-if="managedKeys.has('url')">由配置文件管理</small>
              <small v-else>厂内主服务端电脑的地址；云部署时填 https 地址</small>
            </div>
            <div class="field">
              <label for="hub-enroll-code">接入码</label>
              <PasswordInput
                id="hub-enroll-code"
                v-model="form.enroll_code"
                autocomplete="off"
                maxlength="200"
                :placeholder="status?.config.has_enroll_code ? '已设置，留空表示不修改' : '向主服务端管理员索取；开放接入时不用填'"
                :disabled="!isAdmin || managedKeys.has('enroll_code')"
              />
              <small v-if="managedKeys.has('enroll_code')">由配置文件管理</small>
              <small v-else-if="status?.config.has_enroll_code">
                已设置，这台终端凭它自己接入。<button type="button" class="text-button" :disabled="!isAdmin" @click="clearEnrollCode">清除接入码</button>
              </small>
              <small v-else>填一次就行：终端凭它在主服务端上自己登记，token 失效（比如服务端重置过）后也能自己接回去</small>
            </div>
            <div class="field">
              <label for="hub-station">工站编号</label>
              <input id="hub-station" v-model="form.station_code" placeholder="留空使用系统设置里的工位编号" :disabled="!isAdmin || managedKeys.has('station_code')" />
              <small>同一工站允许多台终端共用（主服务端不做唯一校验）；接入身份建议在主服务端「终端管理 → 指派」里统一维护，改动会随心跳自动同步到这里</small>
            </div>
            <div class="field">
              <label for="hub-interval">同步间隔（秒）</label>
              <input id="hub-interval" v-model.number="form.interval_seconds" type="number" min="5" max="600" :disabled="!isAdmin" />
            </div>
            <div class="field">
              <label class="toggle-row" for="hub-tls">
                <span>校验 HTTPS 证书</span>
                <input id="hub-tls" v-model="form.verify_tls" type="checkbox" :disabled="!isAdmin" />
                <i />
              </label>
            </div>
            <div class="field">
              <label for="hub-history-since">补传起始日期</label>
              <input id="hub-history-since" v-model="historySince" type="date" />
            </div>
            <div class="field">
              <label for="hub-history-until">补传结束日期</label>
              <input id="hub-history-until" v-model="historyUntil" type="date" />
            </div>
          </div>
          <details class="advanced-editor">
            <summary>手动填写 token<span>平时用不上：接入码或开放接入的终端自己会拿到 token；排错、或主服务端上手动登记的终端才在这里填</span></summary>
            <div class="config-grid">
              <div class="field span-2">
                <label for="hub-token">设备 token</label>
                <PasswordInput
                  id="hub-token"
                  v-model="form.token"
                  autocomplete="off"
                  :placeholder="status?.config.has_token ? '已设置，留空表示不修改' : '粘贴主服务端「终端管理」里生成的 token'"
                  :disabled="!isAdmin"
                />
                <small v-if="status?.config.has_token">
                  已设置。<button type="button" class="text-button" :disabled="!isAdmin" @click="clearToken">清除 token</button>
                </small>
              </div>
            </div>
          </details>
          <div class="form-actions">
            <button v-if="isAdmin" class="btn btn-primary" type="submit" :disabled="busy !== ''">保存配置</button>
            <button class="btn btn-ghost" type="button" :disabled="busy !== ''" @click="testConnection">测试连接</button>
            <button class="btn btn-ghost" type="button" :disabled="busy !== ''" @click="syncNow">立即同步</button>
            <button class="btn btn-ghost" type="button" :disabled="busy !== ''" @click="backfill">首次上传现有主数据</button>
            <button class="btn btn-ghost" type="button" :disabled="busy !== ''" @click="backfillData">补传历史数据</button>
          </div>
          <p v-if="hasLockedField" class="sync-note">带“由配置文件管理”的项{{ managedNote }}。</p>
          <p v-else-if="status?.hub_id && status.config.discovery" class="sync-note">这台终端已经记住当前的主服务端：以后自动查找时只认它，服务端换了 IP 也能自己找回去。</p>
          <p v-if="!isAdmin" class="sync-note">当前账号不是管理员，只能查看状态；连接配置请由管理员修改。</p>
        </form>
      </div>

      <div class="card">
        <div class="card-header">
          <div><span class="eyebrow">CONFLICTS</span><h3>主数据冲突</h3></div>
          <span class="sync-note">{{ conflicts.length }} 条未处理</span>
        </div>
        <div class="card-body">
          <div v-if="!conflicts.length" class="empty-state">没有未处理的冲突。</div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead>
                <tr><th>类型</th><th>标识</th><th>本地版本</th><th>服务端版本</th><th>时间</th><th>处理</th></tr>
              </thead>
              <tbody>
                <tr v-for="item in conflicts" :key="item.id">
                  <td>{{ entityLabels[item.entity] || item.entity }}</td>
                  <td><code>{{ item.key }}</code></td>
                  <td>{{ summaryText(item.local) }}</td>
                  <td>{{ summaryText(item.remote) }}</td>
                  <td>{{ formatTime(item.created_at) }}</td>
                  <td class="row-actions">
                    <button class="text-button" :disabled="busy !== ''" @click="resolveConflict(item, 'fork')">另存副本</button>
                    <button class="text-button danger" :disabled="busy !== ''" @click="resolveConflict(item, 'discard')">放弃本地</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <div><span class="eyebrow">FAILURES</span><h3>同步失败</h3></div>
          <span class="sync-note">{{ errors.length }} 条未处理</span>
        </div>
        <div class="card-body">
          <div v-if="!errors.length" class="empty-state">没有未处理的失败。</div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead>
                <tr><th>类型</th><th>标识</th><th>原因</th><th>时间</th><th>处理</th></tr>
              </thead>
              <tbody>
                <tr v-for="item in errors" :key="item.id">
                  <td>{{ entityLabels[item.entity] || item.entity }}</td>
                  <td><code>{{ item.entity_key }}</code></td>
                  <td class="wrap">{{ item.message }}</td>
                  <td>{{ formatTime(item.created_at) }}</td>
                  <td>
                    <span class="row-actions">
                      <button class="text-button" :disabled="busy !== ''" @click="retryError(item)">重试</button>
                      <button class="text-button danger" :disabled="busy !== ''" @click="discardError(item)">放弃</button>
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.row-actions {
  display: flex;
  gap: 8px;
  white-space: nowrap;
}
.wrap {
  white-space: normal;
  max-width: 420px;
}
.firmware-row {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-top: 4px;
  font-size: 12px;
}
.sync-note {
  color: var(--text-3);
  font-size: 12px;
  overflow-wrap: anywhere;
}
.empty-state {
  color: var(--muted);
  padding: 12px 0;
}
/* 窄屏：冲突 / 失败表格不再把列压成竖排，改在 table-wrap 里横向滚动 */
.data-table {
  min-width: 740px;
}
</style>
