<script setup lang="ts">
/**
 * 站点管理（云端汇总服务，仅管理员）：登记各厂的 Hub（一个站点 = 一台厂内 Hub），生成站点接入 token，
 * 启用 / 停用接入、改显示名，看每个站点是否在线。点“查看”切到该站点的看板。
 */
import { computed, onMounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import { fmtTime } from "../format";
import { loadSites, setSite } from "../stores/console";
import type { Site } from "../types";
import Icon from "../Icon.vue";
import AppModal from "../../components/AppModal.vue";
import Panel from "../components/Panel.vue";
import TokenModal from "../components/TokenModal.vue";

/** 与服务端一致：字母或数字开头，只含字母、数字、点、横线、下划线，最长 64 位（它会成为数据目录名） */
const CODE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;

const router = useRouter();
const sites = ref<Site[]>([]);
const loading = ref(true);
const error = ref("");
const form = reactive({ code: "", name: "" });
const saving = ref(false);
/** 点过一次“创建”之后才把空编号当错误显示（刚打开页面时不标红） */
const attempted = ref(false);
const token = reactive({ open: false, value: "", code: "" });
const rename = reactive({ open: false, saving: false, code: "", name: "" });

const codeError = computed(() => {
  const code = form.code.trim();
  if (!code) return attempted.value ? "站点编号不能为空" : "";
  if (!CODE_PATTERN.test(code)) return "站点编号需以字母或数字开头，只含字母、数字、点、横线、下划线，最长 64 位";
  if (sites.value.some((item) => item.code === code)) return "站点编号已存在";
  return "";
});
const canSubmit = computed(() => Boolean(form.code.trim()) && !codeError.value);
const onlineCount = computed(() => sites.value.filter((item) => item.online).length);

async function load() {
  try {
    sites.value = await api<Site[]>("/api/hub/sites");
    error.value = "";
  } catch (failure) {
    error.value = (failure as Error).message;
  } finally {
    loading.value = false;
  }
}
onMounted(load);

async function create() {
  attempted.value = true;
  if (!canSubmit.value) return;
  saving.value = true;
  try {
    const result = await api<{ site: Site; token: string }>("/api/hub/sites", { method: "POST", body: { code: form.code.trim(), name: form.name.trim() } });
    token.value = result.token;
    token.code = result.site.code;
    token.open = true;
    form.code = "";
    form.name = "";
    attempted.value = false;
    await Promise.all([load(), loadSites()]);
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

async function rotate(item: Site) {
  const ok = await confirmDialog({
    title: "重置站点接入 token",
    message: `确定重置站点 ${item.name || item.code} 的接入 token 吗？\n旧 token 立即失效：要重新填到该厂 Hub 的「云端上报」页，否则那个厂的数据不再上报。`,
    confirmLabel: "重置",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ token: string }>(`/api/hub/sites/${encodeURIComponent(item.code)}/token`, { method: "POST" });
    token.value = result.token;
    token.code = item.name || item.code;
    token.open = true;
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function toggle(item: Site) {
  try {
    await api(`/api/hub/sites/${encodeURIComponent(item.code)}/enabled`, { method: "PUT", body: { enabled: !item.enabled } });
    toast(`站点 ${item.name || item.code} 的接入已${item.enabled ? "停用" : "启用"}`, "success");
    await Promise.all([load(), loadSites()]);
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

function startRename(item: Site) {
  rename.code = item.code;
  rename.name = item.name;
  rename.open = true;
}

async function saveName() {
  if (!rename.name.trim()) return;
  rename.saving = true;
  try {
    await api(`/api/hub/sites/${encodeURIComponent(rename.code)}`, { method: "PUT", body: { name: rename.name.trim() } });
    toast("站点名称已更新", "success");
    rename.open = false;
    await Promise.all([load(), loadSites()]);
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    rename.saving = false;
  }
}

function view(item: Site) {
  setSite(item.code);
  void router.push("/");
}

function ago(value: string | null): string {
  if (!value) return "从未";
  const minutes = Math.round((Date.now() - new Date(value).getTime()) / 60000);
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  if (minutes < 1440) return `${Math.round(minutes / 60)} 小时前`;
  return `${Math.round(minutes / 1440)} 天前`;
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <span>站点 <b class="num">{{ sites.length }}</b> 个 · 在线 <b class="num">{{ onlineCount }}</b></span>
        <span class="panel-note">一个站点对应一台厂内 Hub；厂内只需要能出站访问本服务，不用开放任何端口</span>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-secondary btn-small" type="button" @click="load"><Icon name="refresh" />刷新</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-4" eyebrow="NEW SITE" title="新增站点（工厂）">
        <form class="form-grid" @submit.prevent="create">
          <label class="field wide">
            <span>站点编号</span>
            <input v-model="form.code" class="input mono" :class="{ invalid: Boolean(codeError) }" maxlength="64" autocomplete="off" spellcheck="false" placeholder="如 beijing / shenzhen（创建后不能改）" />
            <small :class="{ 'field-error': codeError }">{{ codeError || "字母、数字、点、横线、下划线" }}</small>
          </label>
          <label class="field wide">
            <span>显示名</span>
            <input v-model="form.name" class="input" maxlength="120" placeholder="如 北京工厂" />
          </label>
          <div class="form-actions wide">
            <button class="btn btn-primary" type="submit" :disabled="saving || !canSubmit"><Icon name="key" />{{ saving ? "创建中…" : "创建并生成接入 token" }}</button>
          </div>
        </form>
      </Panel>

      <Panel class="span-8" eyebrow="SITES" title="站点列表" :loading="loading" :error="error" :keep-content="!!sites.length" @retry="load" :pad="false">
        <div v-if="sites.length" class="table-wrap">
          <table class="data-table">
            <thead><tr><th>站点</th><th>接入状态</th><th>接入标识</th><th>版本</th><th>最近上报</th><th>创建时间</th><th class="num">操作</th></tr></thead>
            <tbody>
              <tr v-for="item in sites" :key="item.code">
                <td><span class="cell-main">{{ item.name || item.code }}</span><span class="cell-sub mono">{{ item.code }}</span></td>
                <td>
                  <span v-if="!item.enabled" class="badge badge-pending">已停用</span>
                  <span v-else-if="item.online" class="badge badge-pass">在线</span>
                  <span v-else class="badge badge-warning">离线</span>
                </td>
                <td><span class="mono clipped" :title="item.device_id">{{ item.device_id ? `${item.device_id.slice(0, 18)}…` : "从未接入" }}</span></td>
                <td>{{ item.app_version || "—" }}</td>
                <td>{{ ago(item.last_seen_at) }}</td>
                <td class="mono">{{ fmtTime(item.created_at) }}</td>
                <td class="num actions">
                  <button class="text-button" type="button" @click="view(item)">查看</button>
                  <button class="text-button" type="button" @click="startRename(item)">改名</button>
                  <button class="text-button" type="button" @click="rotate(item)">重置 token</button>
                  <button class="text-button" :class="{ danger: item.enabled }" type="button" @click="toggle(item)">{{ item.enabled ? "停用" : "启用" }}</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="panel-state state-empty">
          <b>还没有站点</b><span>在左边新增第一个工厂：创建后把 token 填到该厂 Hub 控制台的「云端上报」页</span>
        </div>
      </Panel>
    </div>

    <AppModal :open="rename.open" title="修改站点名称" eyebrow="SITE" width="440px" @close="rename.open = false">
      <label class="field">
        <span>显示名</span>
        <input v-model="rename.name" class="input" maxlength="120" @keydown.enter="saveName" />
        <small>站点编号 {{ rename.code }} 不变</small>
      </label>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="rename.open = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="rename.saving || !rename.name.trim()" @click="saveName">{{ rename.saving ? "保存中…" : "保存" }}</button>
      </template>
    </AppModal>

    <TokenModal :open="token.open" kind="site" :code="token.code" :token="token.value" @close="token.open = false" />
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.field-error { color: var(--fail) !important; }
.clipped { font-size: 12px; }
td.actions { white-space: nowrap; }
</style>
