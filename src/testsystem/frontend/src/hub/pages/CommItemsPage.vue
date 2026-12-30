<script setup lang="ts">
/**
 * 通讯项目录（Hub 控制台）：登记自定义通讯项的名字 / 协议类型 / 显示名，改显示名，删除不再用的项。
 * 端口等连接参数不在这里——每个工站接的口不一样，在终端的「通讯配置」页填；
 * 流程里引用过但没登记的通讯项也会列出来（终端应用流程时自动按协议建默认配置）。
 * 云端角色只读（要改请到对应厂的主服务端上）。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { hasFeature } from "../../stores/session";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import { protocolLabels, protocolTypes } from "../../lib/constants";
import { buildQuery, hubConsole } from "../stores/console";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";

/** GET /api/comm-items 的一行：builtin = 内置协议项；managed = 目录里登记的；used_by = 引用它的流程数。 */
interface CommItem {
  name: string;
  protocol: string;
  label: string;
  builtin: boolean;
  managed: boolean;
  used_by: number;
  sites: string[];
}

const items = ref<CommItem[]>([]);
const loading = ref(true);
const error = ref("");
const keyword = ref("");
/** 云端只读；厂内主服务端上要有流程编排功能才能改 */
const writable = computed(() => !hubConsole.cloud && hasFeature("scripts"));

const visible = computed(() => {
  const text = keyword.value.trim().toLowerCase();
  if (!text) return items.value;
  return items.value.filter((item) => [item.name, item.protocol, item.label].some((value) => value.toLowerCase().includes(text)));
});
const counts = computed(() => ({
  managed: items.value.filter((item) => item.managed).length,
  referenced: items.value.filter((item) => item.used_by > 0).length,
}));

let sequence = 0;
async function load() {
  const ticket = ++sequence;
  try {
    const list = await api<CommItem[]>(`/api/comm-items${buildQuery({})}`);
    if (ticket !== sequence) return;
    items.value = list;
    error.value = "";
  } catch (failure) {
    if (ticket !== sequence) return;
    error.value = (failure as Error).message;
  } finally {
    if (ticket === sequence) loading.value = false;
  }
}
watch(() => hubConsole.site, () => {
  sequence++;
  loading.value = true;
  void load();
}, { immediate: true });
onBeforeUnmount(() => { sequence++; });

function sourceText(item: CommItem): string {
  if (item.builtin) return "内置协议";
  if (item.managed) return "目录登记";
  return "流程引用";
}

// ---------- 新建 / 改名 / 删除 ----------

const editor = reactive({ open: false, saving: false, name: "", protocol: "serial", label: "", attempted: false });
const nameError = computed(() => {
  if (!editor.attempted) return "";
  if (!editor.name) return "";  // 留空 = 自动生成（如 serial_2）
  if (editor.name.length > 40 || !/^[A-Za-z][A-Za-z0-9_-]*$/.test(editor.name)) return "名字需以字母开头，仅含字母、数字、下划线或连字符，最长 40 位";
  return "";
});

function startCreate() {
  editor.name = "";
  editor.protocol = "serial";
  editor.label = "";
  editor.attempted = false;
  editor.open = true;
}

function startRename(item: CommItem) {
  editor.name = item.name;
  editor.protocol = item.protocol;
  editor.label = item.label === item.name ? "" : item.label;
  editor.attempted = false;
  editor.open = true;
}

async function save() {
  editor.attempted = true;
  if (nameError.value) return;
  editor.saving = true;
  try {
    if (items.value.some((item) => item.name === editor.name && item.managed)) {
      await api(`/api/comm-items/${encodeURIComponent(editor.name)}`, { method: "PUT", body: { label: editor.label.trim() } });
      toast(`「${editor.name}」显示名已更新`, "success");
    } else {
      const result = await api<{ message: string }>("/api/comm-items", {
        method: "POST",
        body: { name: editor.name.trim(), protocol: editor.protocol, label: editor.label.trim() },
      });
      toast(result.message || "通讯项已创建", "success");
    }
    editor.open = false;
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    editor.saving = false;
  }
}

async function remove(item: CommItem) {
  const ok = await confirmDialog({
    title: "删除通讯项",
    message: `确定从目录移除「${item.name}」吗？\n仍被流程引用时会被拒绝；各终端上已保存的连接参数不受影响。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/comm-items/${encodeURIComponent(item.name)}`, { method: "DELETE" });
    toast(result.message || "已移除", "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}
</script>

<template>
  <div>
    <div v-if="hubConsole.cloud" class="notice warning">
      云端是只读的汇总视图：要增删改通讯项，请到对应厂的主服务端控制台上操作（选择站点后可以查看）。
    </div>

    <div class="page-toolbar">
      <div class="stat-meta">
        <span>目录登记 <b class="num">{{ counts.managed }}</b> 项</span>
        <span>被流程引用 <b class="num">{{ counts.referenced }}</b> 项</span>
        <span class="panel-note">连接参数（端口等）在各终端的「通讯配置」页填写</span>
      </div>
      <div class="toolbar-actions">
        <input v-model="keyword" class="input search" aria-label="搜索通讯项" placeholder="搜索名字 / 协议 / 显示名" />
        <button class="btn btn-secondary btn-small" type="button" title="重新读取" @click="load"><Icon name="refresh" />刷新</button>
        <button v-if="writable" class="btn btn-primary btn-small" type="button" @click="startCreate"><Icon name="plus" />添加通讯项</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="COMM ITEMS" title="通讯项目录" :loading="loading" :error="error" @retry="load">
        <template #tools><span class="panel-note">{{ visible.length }} 条</span></template>
        <div v-if="items.length" class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>名字</th><th>协议</th><th>显示名</th><th>来源</th><th class="num">被流程引用</th><th>站点</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in visible" :key="item.name">
                <td class="mono">{{ item.name }}</td>
                <td>{{ protocolLabels[item.protocol] || item.protocol }}</td>
                <td><span class="cell-main">{{ item.label || "—" }}</span></td>
                <td><span class="badge" :class="item.builtin ? 'badge-muted' : item.managed ? 'badge-info' : 'badge-pending'">{{ sourceText(item) }}</span></td>
                <td class="num">{{ item.used_by || "—" }}</td>
                <td class="mono">{{ item.sites.length ? item.sites.join("、") : "—" }}</td>
                <td v-if="writable" class="num actions">
                  <button v-if="item.managed" class="text-button" type="button" @click="startRename(item)">改显示名</button>
                  <button v-if="item.managed" class="text-button danger" type="button" @click="remove(item)">删除</button>
                  <span v-if="!item.managed" class="panel-note">{{ item.builtin ? "内置项不可删" : "未登记（流程引用自动建）" }}</span>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="!visible.length" class="panel-empty">没有匹配「{{ keyword }}」的通讯项</div>
        </div>
        <div v-else class="panel-state state-empty">
          <b>还没有登记的通讯项</b>
          <span>{{ writable ? "点右上角「添加通讯项」开始；流程里直接引用协议类型也可以" : "请管理员或工程师在主服务端上添加" }}</span>
        </div>
      </Panel>
    </div>

    <AppModal
      :open="editor.open"
      :title="items.some((item) => item.name === editor.name && item.managed) ? `修改显示名 · ${editor.name}` : '添加通讯项'"
      eyebrow="COMM ITEM"
      width="520px"
      @close="editor.open = false"
    >
      <form class="form-grid" @submit.prevent="save">
        <label class="field">
          <span>名字</span>
          <input v-model="editor.name" class="input mono" :class="{ invalid: Boolean(nameError) }" maxlength="40" autocomplete="off" spellcheck="false" placeholder="留空 = 自动生成（如 serial_2）" />
          <small v-if="nameError" class="field-error">{{ nameError }}</small>
          <small v-else>流程按名字引用通讯项；创建后不能改（改名只改显示名）</small>
        </label>
        <label class="field">
          <span>协议类型</span>
          <select v-model="editor.protocol" class="input" :disabled="items.some((item) => item.name === editor.name && item.managed)">
            <option v-for="kind in protocolTypes" :key="kind" :value="kind">{{ protocolLabels[kind] || kind }}</option>
          </select>
          <small>决定流程里可用的下发 / 解析格式；连接参数在终端上填</small>
        </label>
        <label class="field wide">
          <span>显示名（可选）</span>
          <input v-model="editor.label" class="input" maxlength="200" placeholder="流程编辑器下拉里显示的名字" />
        </label>
      </form>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="editor.open = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="editor.saving || Boolean(nameError)" @click="save">
          {{ editor.saving ? "保存中…" : items.some((item) => item.name === editor.name && item.managed) ? "保存显示名" : "创建" }}
        </button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.search { width: 200px; max-width: 100%; }
td.actions { white-space: nowrap; }
.field-error { color: var(--fail); }
.notice { margin-bottom: 12px; }
</style>
