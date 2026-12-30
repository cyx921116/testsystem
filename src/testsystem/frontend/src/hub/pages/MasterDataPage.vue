<script setup lang="ts">
/**
 * 产品与工站主数据：添加、修改、启用 / 停用、删除。保存即下发到全部终端（几秒内生效）。
 * 编号是流程、报告、终端里的标识，创建后不能改；仍被流程或工站引用的不能删（服务端会拒绝并说明）。
 * 云端角色只读（要改请到对应厂的主服务端上）。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { hasFeature } from "../../stores/session";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import { fmtTime } from "../format";
import { buildQuery, hubConsole } from "../stores/console";
import { loadOptions } from "../stores/options";
import type { HubProduct, HubStation } from "../types";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";

type Kind = "products" | "stations";
type Item = HubProduct | HubStation;

/** 表格与编辑弹窗用的一行：产品和工站各有的字段补成空串，模板里不用到处判断类型 */
interface Row {
  code: string;
  name: string;
  enabled: boolean;
  revision: number;
  updated_at: string;
  spec: string;
  description: string;
  line: string;
  station_type: string;
  product_model: string;
}

function toRow(item: Item): Row {
  const base = { code: item.code ?? "", name: item.name ?? "", enabled: item.enabled, revision: item.revision, updated_at: item.updated_at };
  // 服务端上没填的文本字段是 null：这里统一成空串
  return "spec" in item
    ? { ...base, spec: item.spec ?? "", description: item.description ?? "", line: "", station_type: "", product_model: "" }
    : { ...base, spec: "", description: "", line: item.line ?? "", station_type: item.station_type ?? "", product_model: item.product_model ?? "" };
}

interface Form {
  code: string;
  name: string;
  spec: string;
  description: string;
  line: string;
  station_type: string;
  product_model: string;
  enabled: boolean;
}

const STATION_CODE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const KIND_LABEL = { products: "产品", stations: "工站" } as const;

const kind = ref<Kind>("products");
const products = ref<HubProduct[]>([]);
const stations = ref<HubStation[]>([]);
const loading = ref(true);
const error = ref("");
const keyword = ref("");
/** 云端只读；厂内主服务端上要有流程编排功能才能改 */
const writable = computed(() => !hubConsole.cloud && hasFeature("scripts"));

const items = computed<Item[]>(() => (kind.value === "products" ? products.value : stations.value));
const visible = computed<Row[]>(() => {
  const text = keyword.value.trim().toLowerCase();
  const rows = items.value.map(toRow);
  if (!text) return rows;
  return rows.filter((row) => [row.code, row.name, row.line, row.station_type].some((value) => value.toLowerCase().includes(text)));
});
const counts = computed(() => ({
  products: { total: products.value.length, enabled: products.value.filter((item) => item.enabled).length },
  stations: { total: stations.value.length, enabled: stations.value.filter((item) => item.enabled).length },
}));

let sequence = 0;
async function load() {
  const ticket = ++sequence;
  try {
    const [list, group] = await Promise.all([
      api<{ items: HubProduct[] }>(`/api/mes/products${buildQuery({ include_disabled: "true" })}`),
      api<{ items: HubStation[] }>(`/api/mes/stations${buildQuery({ include_disabled: "true" })}`),
    ]);
    if (ticket !== sequence) return;
    products.value = list.items;
    stations.value = group.items;
    error.value = "";
  } catch (failure) {
    if (ticket !== sequence) return;
    error.value = (failure as Error).message;
  } finally {
    if (ticket === sequence) loading.value = false;
  }
}

function schedule() {
  sequence++;
  loading.value = true;
  void load();
}

/** 增删改之后：刷新本页，也刷新各页面筛选下拉里的清单 */
async function reload() {
  await Promise.all([load(), loadOptions(true)]);
}
watch(() => hubConsole.site, schedule, { immediate: true });
onBeforeUnmount(() => { sequence++; });

// ---------- 编辑 ----------

const blank = (): Form => ({ code: "", name: "", spec: "", description: "", line: "", station_type: "", product_model: "", enabled: true });
const editor = reactive({ open: false, saving: false, creating: true, original: "", attempted: false, form: blank() });
/** 创建时的编号不让改；云端把编号转成大写（服务端按大写保存）。空编号要点过一次保存才算错（刚打开不标红）。 */
const codeError = computed(() => {
  const code = editor.form.code.trim();
  if (!code) return editor.attempted ? "编号不能为空" : "";
  if (code.length > 64 || /\s/.test(code)) return "编号不能超过 64 个字符，且不能含空白字符";
  if (kind.value === "stations" && !STATION_CODE.test(code)) return "工站编号仅允许字母、数字、点、下划线、连字符，且以字母或数字开头";
  return "";
});

function startCreate() {
  editor.form = blank();
  editor.creating = true;
  editor.original = "";
  editor.attempted = false;
  editor.open = true;
}

function startEdit(row: Row) {
  const { code, name, spec, description, line, station_type, product_model, enabled } = row;
  editor.form = { code, name, spec, description, line, station_type, product_model, enabled };
  editor.creating = false;
  editor.original = code;
  editor.attempted = false;
  editor.open = true;
}

function payload(): Record<string, unknown> {
  const form = editor.form;
  return kind.value === "products"
    ? { code: form.code.trim(), name: form.name.trim(), spec: form.spec.trim(), description: form.description.trim(), enabled: form.enabled }
    : { code: form.code.trim(), name: form.name.trim(), line: form.line.trim(), station_type: form.station_type.trim(), product_model: form.product_model, enabled: form.enabled };
}

async function save() {
  editor.attempted = true;
  if (codeError.value) return;
  editor.saving = true;
  const label = KIND_LABEL[kind.value];
  try {
    if (editor.creating) {
      await api(`/api/mes/${kind.value}`, { method: "POST", body: payload() });
      toast(`${label}「${editor.form.name || editor.form.code}」已添加，正在下发到各终端`, "success");
    } else {
      const { code: _code, ...changes } = payload();
      await api(`/api/mes/${kind.value}/${encodeURIComponent(editor.original)}`, { method: "PUT", body: changes });
      toast(`${label}「${editor.form.name || editor.original}」已保存，正在下发到各终端`, "success");
    }
    editor.open = false;
    await reload();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    editor.saving = false;
  }
}

async function toggle(row: Row) {
  try {
    await api(`/api/mes/${kind.value}/${encodeURIComponent(row.code)}`, { method: "PUT", body: { enabled: !row.enabled } });
    toast(`${row.enabled ? "已停用" : "已启用"}「${row.name || row.code}」，正在下发到各终端`, "success");
    await reload();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function remove(row: Row) {
  const label = KIND_LABEL[kind.value];
  const ok = await confirmDialog({
    title: `删除${label}`,
    message: `确定删除${label}「${row.name || row.code}」（${row.code}）吗？\n各终端会同步移除；仍被流程或工站引用时会拒绝删除。历史报告不受影响。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/mes/${kind.value}/${encodeURIComponent(row.code)}`, { method: "DELETE" });
    toast(result.message || `${label}已删除`, "success");
    await reload();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}
</script>

<template>
  <div>
    <div v-if="hubConsole.cloud" class="notice warning">
      云端是只读的汇总视图：要增删改产品或工站，请到对应厂的主服务端控制台上操作（选择站点后可以查看）。
    </div>

    <div class="page-toolbar">
      <div class="stat-meta">
        <span>产品 <b class="num">{{ counts.products.enabled }}</b> / {{ counts.products.total }} 个启用</span>
        <span>工站 <b class="num">{{ counts.stations.enabled }}</b> / {{ counts.stations.total }} 台启用</span>
        <span class="panel-note">保存后几秒内下发到全部终端</span>
      </div>
      <div class="toolbar-actions">
        <div class="seg" role="group" aria-label="主数据类型">
          <button type="button" :class="{ active: kind === 'products' }" @click="kind = 'products'; keyword = ''">产品</button>
          <button type="button" :class="{ active: kind === 'stations' }" @click="kind = 'stations'; keyword = ''">工站</button>
        </div>
        <input v-model="keyword" class="input search" :aria-label="`搜索${KIND_LABEL[kind]}`" :placeholder="`搜索${KIND_LABEL[kind]}编号或名称`" />
        <button class="btn btn-secondary btn-small" type="button" title="重新读取" @click="reload"><Icon name="refresh" />刷新</button>
        <button v-if="writable" class="btn btn-primary btn-small" type="button" @click="startCreate"><Icon name="plus" />添加{{ KIND_LABEL[kind] }}</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-12" :eyebrow="kind === 'products' ? 'PRODUCTS' : 'STATIONS'" :title="kind === 'products' ? '产品型号' : '工站'" :loading="loading" :error="error" @retry="load">
        <template #tools><span class="panel-note">{{ visible.length }} 条</span></template>
        <div v-if="items.length" class="table-wrap">
          <table class="data-table">
            <thead v-if="kind === 'products'"><tr>
              <th>编号</th><th>名称</th><th>规格</th><th>说明</th><th>状态</th><th class="num">版本</th><th>更新时间</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <thead v-else><tr>
              <th>编号</th><th>名称</th><th>产线</th><th>类型</th><th>绑定产品</th><th>状态</th><th class="num">版本</th><th>更新时间</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="row in visible" :key="row.code">
                <td class="mono">{{ row.code }}</td>
                <td><span class="cell-main">{{ row.name || "—" }}</span></td>
                <template v-if="kind === 'products'">
                  <td><span class="cell-main" :title="row.spec">{{ row.spec || "—" }}</span></td>
                  <td><span class="cell-main" :title="row.description">{{ row.description || "—" }}</span></td>
                </template>
                <template v-else>
                  <td>{{ row.line || "—" }}</td>
                  <td>{{ row.station_type || "—" }}</td>
                  <td class="mono">{{ row.product_model || "—" }}</td>
                </template>
                <td><span class="badge" :class="row.enabled ? 'badge-pass' : 'badge-pending'">{{ row.enabled ? "启用" : "停用" }}</span></td>
                <td class="num">{{ row.revision }}</td>
                <td class="mono">{{ fmtTime(row.updated_at) }}</td>
                <td v-if="writable" class="num actions">
                  <button class="text-button" type="button" @click="startEdit(row)">修改</button>
                  <button class="text-button" type="button" @click="toggle(row)">{{ row.enabled ? "停用" : "启用" }}</button>
                  <button class="text-button danger" type="button" @click="remove(row)">删除</button>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="!visible.length" class="panel-empty">没有匹配「{{ keyword }}」的{{ KIND_LABEL[kind] }}</div>
        </div>
        <div v-else class="panel-state state-empty">
          <b>还没有{{ KIND_LABEL[kind] }}</b>
          <span>{{ writable ? `点右上角「添加${KIND_LABEL[kind]}」开始` : "请管理员或工程师在主服务端上添加" }}</span>
        </div>
      </Panel>
    </div>

    <AppModal :open="editor.open" :title="editor.creating ? `添加${KIND_LABEL[kind]}` : `修改${KIND_LABEL[kind]}`" eyebrow="MASTER DATA" width="560px" @close="editor.open = false">
      <form class="form-grid" @submit.prevent="save">
        <label class="field">
          <span>编号</span>
          <input v-model="editor.form.code" class="input mono" :class="{ invalid: Boolean(codeError) }" :disabled="!editor.creating" maxlength="64" autocomplete="off" spellcheck="false" placeholder="如 PROD-100 / ST-A" />
          <small v-if="codeError" class="field-error">{{ codeError }}</small>
          <small v-else-if="editor.creating">流程、报告、终端都用它来标识，创建后不能改</small>
        </label>
        <label class="field">
          <span>名称</span>
          <input v-model="editor.form.name" class="input" maxlength="200" placeholder="显示名称" />
        </label>
        <template v-if="kind === 'products'">
          <label class="field">
            <span>规格</span>
            <input v-model="editor.form.spec" class="input" maxlength="200" />
          </label>
          <label class="field wide">
            <span>说明</span>
            <textarea v-model="editor.form.description" class="input" rows="2" maxlength="500" />
          </label>
        </template>
        <template v-else>
          <label class="field">
            <span>产线</span>
            <input v-model="editor.form.line" class="input" maxlength="200" placeholder="如 一线（看板按它分组）" />
          </label>
          <label class="field">
            <span>工站类型</span>
            <input v-model="editor.form.station_type" class="input" maxlength="200" placeholder="如 功能测试 / 老化" />
          </label>
          <label class="field wide">
            <span>绑定产品</span>
            <select v-model="editor.form.product_model" class="input">
              <option value="">（不绑定，全部产品）</option>
              <option v-for="item in products" :key="item.code" :value="item.code">{{ item.code }}{{ item.name ? ` · ${item.name}` : "" }}</option>
            </select>
          </label>
        </template>
        <label class="toggle-row wide">
          <span><strong>启用</strong><small>停用后各终端的下拉里不再出现</small></span>
          <input v-model="editor.form.enabled" type="checkbox" /><i />
        </label>
      </form>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="editor.open = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="editor.saving || Boolean(codeError)" @click="save">{{ editor.saving ? "保存中…" : editor.creating ? "添加并下发" : "保存并下发" }}</button>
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
