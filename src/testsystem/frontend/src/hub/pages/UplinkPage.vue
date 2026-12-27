<script setup lang="ts">
/**
 * 云端上报（厂内主服务端，仅管理员）：把本厂的测试数据与主数据上报到云端汇总服务，供异地查看。
 * 配置地址与站点 token、测试连接、立即上报、补传历史报告；看主数据游标、队列、最近错误与失败列表。
 * 云端不可用时数据留在本机队列里，恢复后自动补传，不影响厂内测试。
 */
import { computed, reactive, ref, watch } from "vue";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import { fmtTime } from "../format";
import { usePolling } from "../composables/usePolling";
import type { UplinkStatus } from "../types";
import Icon from "../Icon.vue";
import KpiCard from "../components/KpiCard.vue";
import Panel from "../components/Panel.vue";
import Stamp from "../components/Stamp.vue";
import PasswordInput from "../../components/PasswordInput.vue";

const ENTITY_LABEL: Record<string, string> = {
  flow: "流程", product: "产品", station: "工站", firmware: "固件", repair: "维修登记", run: "测试运行", "report.state": "报告状态",
};

const { data, loading, busy, error, updatedAt, refresh } = usePolling<UplinkStatus>(() => api<UplinkStatus>("/api/hub/uplink"), 5000, () => []);
const errors = ref<{ id: number; entity: string; entity_key: string; message: string; created_at: string }[]>([]);
const errorsLoading = ref(false);

async function loadErrors() {
  errorsLoading.value = true;
  try {
    errors.value = await api<typeof errors.value>("/api/hub/uplink/errors?limit=500");
  } catch {
    // 连通状态由顶栏提示
  } finally {
    errorsLoading.value = false;
  }
}
void loadErrors();
watch(() => data.value?.errors, () => { void loadErrors(); });

// ---------- 配置 ----------

const form = reactive({ enabled: false, url: "", token: "", interval_seconds: 15, timeout_seconds: 60, verify_tls: true });
const saving = ref(false);
/** 第一次拿到配置时填进表单（之后不再覆盖用户正在填的内容） */
watch(data, (value) => {
  if (!value || form.url || form.token) return;
  Object.assign(form, {
    enabled: value.config.enabled, url: value.config.url, interval_seconds: value.config.interval_seconds,
    timeout_seconds: value.config.timeout_seconds, verify_tls: value.config.verify_tls,
  });
}, { immediate: true });

const urlError = computed(() => {
  const text = form.url.trim();
  if (!text) return form.enabled ? "启用上报需要填写云端地址" : "";
  if (!/^https?:\/\/.+/i.test(text)) return "地址要以 http:// 或 https:// 开头";
  return "";
});

async function save() {
  if (urlError.value) return;
  saving.value = true;
  try {
    await api("/api/hub/uplink/config", {
      method: "PUT",
      body: {
        enabled: form.enabled, url: form.url.trim(), token: form.token.trim() || null,
        interval_seconds: Number(form.interval_seconds) || 15, timeout_seconds: Number(form.timeout_seconds) || 60, verify_tls: form.verify_tls,
      },
    });
    form.token = "";
    toast("云端上报配置已保存", "success");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

const testing = ref(false);
const testResult = ref("");
async function testConnection() {
  testing.value = true;
  testResult.value = "";
  try {
    const info = await api<{ cloud_version?: string; site_code?: string; message?: string }>("/api/hub/uplink/test", { method: "POST" });
    testResult.value = `连接成功：云端 v${info.cloud_version || "?"}，所属站点 ${info.site_code || "?"}${info.message ? `（${info.message}）` : ""}`;
    toast("连接成功", "success");
  } catch (failure) {
    testResult.value = (failure as Error).message;
    toast(testResult.value, "error");
  } finally {
    testing.value = false;
  }
}

async function syncNow() {
  try {
    await api("/api/hub/uplink/sync", { method: "POST" });
    toast("已通知上报线程立即跑一轮", "success");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function backfill(days: number) {
  const ok = await confirmDialog({
    title: days ? `补传近 ${days} 天的报告` : "补传全部历史报告",
    message: days
      ? `把近 ${days} 天里还没有云端确认标记的报告加入上报队列（可重复执行）。报告较多时会在后台慢慢传完。`
      : "把全部还没有云端确认标记的历史报告加入上报队列（最多两万份）。报告较多时会在后台慢慢传完。",
    confirmLabel: "开始补传",
  });
  if (!ok) return;
  try {
    const result = await api<{ message?: string; queued?: number; count?: number }>("/api/hub/uplink/backfill", { method: "POST", body: { days, limit: days ? 5000 : 20000 } });
    toast(result.message || `已加入上报队列：${result.queued ?? result.count ?? 0} 份`, "success");
    await refresh();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function dismiss(id: number) {
  try {
    await api(`/api/hub/uplink/errors/${id}`, { method: "DELETE" });
    await Promise.all([loadErrors(), refresh()]);
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

const state = computed(() => {
  const value = data.value;
  if (!value) return { text: "—", tone: "var(--text-4)", sub: "" };
  if (!value.config.enabled) return { text: "未启用", tone: "var(--text-4)", sub: "厂内一切照常，只是不向云端上报" };
  if (value.last_error) return { text: "上报出错", tone: "var(--fail)", sub: value.last_error_at ? `${fmtTime(value.last_error_at)}：${value.last_error}` : value.last_error };
  if (!value.last_success_at) return { text: "等待首次上报", tone: "var(--c-amber)", sub: "保存配置后几秒内会开始" };
  return { text: "正常", tone: "var(--pass)", sub: `最近成功 ${fmtTime(value.last_success_at)}` };
});
const pendingRows = computed(() => Object.entries(data.value?.pending ?? {}).map(([kind, count]) => ({ kind, label: ENTITY_LABEL[kind] ?? kind, count })));
const pendingTotal = computed(() => data.value?.pending_total ?? 0);
const cursorBehind = computed(() => !!data.value && data.value.master_cursor < data.value.master_latest);
/** 启用上报之前的报告要人工补传：队列空着却还有没同步的报告时，直接在页面里给出入口 */
const needsBackfill = computed(() => !!data.value?.config.enabled && Number(data.value.reports_unsynced) > 0 && pendingTotal.value === 0 && !data.value.last_error);
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <Stamp :updated-at="updatedAt" :error="error" :interval="5" />
        <span class="panel-note">云端不可用时数据留在本机队列里，恢复后自动补传，不影响厂内测试</span>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-secondary btn-small" type="button" :disabled="testing || !data?.config.url" @click="testConnection"><Icon name="link" />{{ testing ? "连接中…" : "测试连接" }}</button>
        <button class="btn btn-secondary btn-small" type="button" :disabled="!data?.config.enabled" @click="syncNow"><Icon name="refresh" />立即上报</button>
        <button class="btn btn-secondary btn-small" type="button" :disabled="!data?.config.enabled" @click="backfill(30)"><Icon name="upload" />补传近 30 天</button>
        <button class="btn btn-ghost btn-small" type="button" :disabled="!data?.config.enabled" @click="backfill(0)">补传全部</button>
      </div>
    </div>

    <div class="kpi-grid">
      <KpiCard label="上报状态" :text="state.text" :loading="loading" accent="var(--c-cyan)" :sub="state.sub" />
      <KpiCard label="云端 / 所属站点" :text="data ? (data.config.enabled ? `v${data.cloud_version || '?'} · ${data.site_code || '?'}` : '—') : '—'" :loading="loading" accent="var(--c-violet)" :sub="data?.device_id ? `本厂接入标识 ${data.device_id.slice(0, 16)}…` : ''" />
      <KpiCard label="主数据游标" :text="data ? `${data.master_cursor} / ${data.master_latest}` : '—'" :loading="loading" :accent="cursorBehind ? 'var(--c-amber)' : 'var(--c-green)'" :sub="cursorBehind ? '还有主数据没推到云端' : '与本地最新版本一致'" />
      <KpiCard label="待上报" :value="pendingTotal" unit="条" :loading="loading" :accent="pendingTotal ? 'var(--c-amber)' : 'var(--c-green)'" :sub="data?.oldest_pending ? `最早一条 ${fmtTime(data.oldest_pending)}` : '队列是空的'" />
      <KpiCard label="未同步报告" :value="data?.reports_unsynced" unit="份" :loading="loading" accent="var(--c-blue)" sub="还没拿到云端确认标记的报告（含此前的历史报告）" />
      <KpiCard label="失败记录" :value="data?.errors" unit="条" :loading="loading" :accent="data?.errors ? 'var(--c-rose)' : 'var(--c-green)'" sub="上报失败的条目，解决后自动关闭" />
    </div>

    <div v-if="needsBackfill" class="notice warning backfill-notice">
      <span>
        有 <b class="num">{{ data?.reports_unsynced }}</b> 份报告还没报上去：它们是启用云端上报之前产生的，不会自动上报
        （避免一打开上报就把全部历史灌向公网）。要让云端看到这些历史数据，点「补传近 30 天」或「补传全部」；启用之后新产生的报告会自动上报。
      </span>
      <button class="btn btn-secondary btn-small" type="button" @click="backfill(30)"><Icon name="upload" />补传近 30 天</button>
    </div>

    <div class="grid">
      <Panel class="span-5" eyebrow="CONFIG" title="云端上报配置" :loading="loading" :error="error" :keep-content="!!data" @retry="refresh">
        <form class="form-grid" @submit.prevent="save">
          <label class="toggle-row wide">
            <span><strong>启用云端上报</strong><small>不启用时本服务就是单机主服务端，所有功能照常</small></span>
            <input v-model="form.enabled" type="checkbox" /><i />
          </label>
          <label class="field wide">
            <span>云端地址</span>
            <input v-model="form.url" class="input" :class="{ invalid: Boolean(urlError) }" maxlength="300" placeholder="https://cloud.example.com" spellcheck="false" />
            <small :class="{ 'field-error': urlError }">{{ urlError || "云端汇总服务的地址；放在公网上时请用 HTTPS" }}</small>
          </label>
          <label class="field wide">
            <span>站点 token</span>
            <PasswordInput v-model="form.token" class="input" autocomplete="new-password" maxlength="200" :placeholder="data?.config.has_token ? '已保存（留空表示不改）' : '在云端控制台的「站点管理」里生成'" />
          </label>
          <label class="field">
            <span>上报间隔（秒）</span>
            <input v-model.number="form.interval_seconds" class="input" type="number" min="5" max="600" />
          </label>
          <label class="field">
            <span>超时（秒）</span>
            <input v-model.number="form.timeout_seconds" class="input" type="number" min="3" max="300" />
          </label>
          <label class="toggle-row wide">
            <span><strong>校验 HTTPS 证书</strong><small>自签名证书的内网环境可以关掉</small></span>
            <input v-model="form.verify_tls" type="checkbox" /><i />
          </label>
          <div class="form-actions wide">
            <button class="btn btn-primary" type="submit" :disabled="saving || Boolean(urlError)">{{ saving ? "保存中…" : "保存配置" }}</button>
            <span v-if="testResult" class="test-result">{{ testResult }}</span>
          </div>
        </form>
      </Panel>

      <Panel class="span-7" eyebrow="QUEUE" title="上报队列" :loading="loading" :error="error" :keep-content="!!data" :busy="busy" @retry="refresh" :pad="false">
        <template v-if="data">
          <div v-if="pendingRows.length" class="table-wrap">
            <table class="data-table">
              <thead><tr><th>内容</th><th class="num">待上报</th><th>说明</th></tr></thead>
              <tbody>
                <tr v-for="row in pendingRows" :key="row.kind">
                  <td>{{ row.label }}</td>
                  <td class="num">{{ row.count }}</td>
                  <td class="cell-sub">{{ row.kind === "run" ? "测试数据包（报告、测试项、烧录记录…）" : row.kind === "report.state" ? "报告删除 / 恢复的变化" : "主数据变化" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-else class="panel-state state-empty"><b>{{ data.config.enabled ? "队列是空的：没有等待上报的数据" : "云端上报未启用" }}</b></div>
          <div class="queue-meta">
            <div><span>本厂接入标识</span><b class="mono">{{ data.device_id || "—" }}</b></div>
            <div><span>最近成功</span><b>{{ data.last_success_at ? fmtTime(data.last_success_at) : "还没有成功上报过" }}</b></div>
            <div><span>最近错误</span><b :class="{ 'text-fail': data.last_error }">{{ data.last_error ? `${data.last_error_at ? `${fmtTime(data.last_error_at)}：` : ""}${data.last_error}` : "无" }}</b></div>
          </div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="FAILURES" :title="`上报失败（${errors.length}）`" :loading="errorsLoading" :pad="false">
        <div v-if="errors.length" class="table-wrap">
          <table class="data-table">
            <thead><tr><th>时间</th><th>内容</th><th>标识</th><th>原因</th><th class="num">操作</th></tr></thead>
            <tbody>
              <tr v-for="item in errors" :key="item.id">
                <td class="mono">{{ fmtTime(item.created_at) }}</td>
                <td>{{ ENTITY_LABEL[item.entity] ?? item.entity }}</td>
                <td class="mono">{{ item.entity_key || "—" }}</td>
                <td><span class="cell-main" :title="item.message">{{ item.message || "—" }}</span></td>
                <td class="num actions"><button class="text-button" type="button" @click="dismiss(item.id)">忽略</button></td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="panel-state state-empty"><b>没有上报失败的记录</b></div>
      </Panel>
    </div>
  </div>
</template>

<style scoped>
.field-error { color: var(--fail) !important; }
.form-actions { align-items: center; }
.test-result { color: var(--text-2); font-size: 12.5px; }
.backfill-notice { align-items: center; flex-wrap: wrap; margin-bottom: 12px; font-size: 12.5px; line-height: 1.7; }
.backfill-notice span { flex: 1 1 420px; }
.backfill-notice b { color: var(--warning); font-size: 14px; }
/* 队列下方的概况：标签在上、值在下，一行三栏（窄了自动换行） */
.queue-meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px 24px; padding: 12px 14px; border-top: 1px solid var(--border); }
.queue-meta > div { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.queue-meta span { color: var(--text-3); font-size: 12.5px; }
.queue-meta b { color: var(--text); font-size: 12.5px; font-weight: 500; overflow-wrap: anywhere; }
td.actions { white-space: nowrap; }
</style>
