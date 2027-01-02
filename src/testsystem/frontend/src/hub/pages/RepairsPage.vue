<script setup lang="ts">
/**
 * 维修登记：登记不良代码、故障现象、原因、措施、更换物料、维修人、结果与工时；
 * 可从失败报告一键登记（带上报告号，产品 / 工站 / 流程自动填）。登记即同步到各终端并上报云端。
 * 另有不代码字典（登记时选、看板按它排行）的全量维护。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { hasFeature } from "../../stores/session";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import { REPAIR_RESULT_TEXT, fmtTime } from "../format";
import { buildQuery, hubConsole, siteParam } from "../stores/console";
import { hubOptions, loadOptions } from "../stores/options";
import type { Repair, RepairCode } from "../types";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";

const LIMIT = 50;
const RESULTS = ["FIXED", "SCRAP", "PENDING"] as const;
const CODE_PATTERN = /^[A-Z][A-Z0-9_]{0,63}$/;

const route = useRoute();
const router = useRouter();
const filters = reactive({
  sn: String(route.query.sn || ""),
  product_model: "",
  station: "",
  result: "",
  defect_code: "",
  date_from: "",
  date_to: "",
});
const page = ref(0);
const total = ref(0);
const items = ref<Repair[]>([]);
const codes = ref<RepairCode[]>([]);
const loading = ref(true);
const error = ref("");
const writable = computed(() => !hubConsole.cloud && hasFeature("repairs"));
const showSite = computed(() => hubConsole.cloud && !hubConsole.site);
const pages = computed(() => Math.max(1, Math.ceil(total.value / LIMIT)));

let sequence = 0;
async function load() {
  const ticket = ++sequence;
  try {
    const [result, dictionary] = await Promise.all([
      api<{ total: number; items: Repair[] }>(`/api/repairs${buildQuery({ ...filters, site: siteParam(), limit: LIMIT, offset: page.value * LIMIT })}`),
      api<RepairCode[]>("/api/repair-codes"),
    ]);
    if (ticket !== sequence) return;
    items.value = result.items;
    total.value = result.total;
    codes.value = dictionary;
    error.value = "";
  } catch (failure) {
    if (ticket !== sequence) return;
    error.value = (failure as Error).message;
  } finally {
    if (ticket === sequence) loading.value = false;
  }
}

let debounce = 0;
function schedule() {
  sequence++;
  window.clearTimeout(debounce);
  debounce = window.setTimeout(() => { void load(); }, 200);
}
onBeforeUnmount(() => {
  sequence++;
  window.clearTimeout(debounce);
});
/** 改筛选条件或换了站点：回到第一页再查；只是翻页时直接重新查 */
function resetAndLoad() {
  if (page.value !== 0) page.value = 0;
  else schedule();
}
watch(() => ({ ...filters }), resetAndLoad);
watch(() => hubConsole.site, resetAndLoad);
watch(page, schedule);
void load();
void loadOptions(true);
void router.replace({ query: { ...route.query, sn: undefined, report: undefined } });


// ---------- 登记 / 修改 ----------

const blank = () => ({
  sn: "", report_no: "", product_model: "", station_code: "", flow_uid: "", defect_code: "",
  phenomenon: "", cause: "", action: "", parts: "", operator: "", result: "PENDING", minutes: "" as number | "", note: "",
});
const editor = reactive({ open: false, saving: false, id: 0, form: blank() });

/** 从失败报告进来（报告页的“登记维修”）：SN 与报告号先填好 */
function fromQuery() {
  if (!route.query.sn) return;
  if (!writable.value) return;
  editor.form = { ...blank(), sn: String(route.query.sn || ""), report_no: String(route.query.report || ""), result: "FIXED" };
  editor.id = 0;
  editor.open = true;
}
fromQuery();

function startCreate() {
  editor.form = blank();
  editor.id = 0;
  editor.open = true;
}

function startEdit(item: Repair) {
  editor.form = {
    sn: item.sn, report_no: item.report_no, product_model: item.product_model, station_code: item.station_code, flow_uid: item.flow_uid,
    defect_code: item.defect_code, phenomenon: item.phenomenon, cause: item.cause, action: item.action, parts: item.parts,
    operator: item.operator, result: item.result, minutes: item.minutes, note: item.note,
  };
  editor.id = item.id;
  editor.open = true;
}

async function save() {
  if (!editor.form.sn.trim()) {
    toast("SN 不能为空", "error");
    return;
  }
  const minutes = editor.form.minutes === "" ? NaN : Number(editor.form.minutes);
  if (!Number.isFinite(minutes) || !Number.isInteger(minutes) || minutes <= 0 || minutes > 100000) {
    toast("工时（分钟）必须填写 1~100000 的整数", "error");
    return;
  }
  editor.saving = true;
  try {
    const body = { ...editor.form, minutes: Number(minutes) };
    if (editor.id) {
      await api(`/api/repairs/${editor.id}`, { method: "PUT", body });
      toast("维修登记已更新", "success");
    } else {
      await api("/api/repairs", { method: "POST", body });
      toast("已登记维修，正在同步到各终端", "success");
    }
    editor.open = false;
    filters.sn = "";
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    editor.saving = false;
  }
}

async function remove(item: Repair) {
  const ok = await confirmDialog({
    title: "删除维修登记",
    message: `确定删除 SN ${item.sn} 的这条维修登记吗？\n各终端与云端会同步删除。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/repairs/${item.id}`, { method: "DELETE" });
    toast(result.message, "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

// ---------- 不良代码字典 ----------

interface CodeRow { code: string; name: string; category: string; sort: number | ""; in_use: number }
const dictionary = reactive({ open: false, saving: false, rows: [] as CodeRow[] });

function openDictionary() {
  dictionary.rows = codes.value.map((item) => ({ code: item.code, name: item.name, category: item.category, sort: item.sort, in_use: item.in_use }));
  dictionary.open = true;
}

function codeError(row: CodeRow): string {
  if (!CODE_PATTERN.test(row.code.trim())) return "编码需以大写字母开头，仅含大写字母、数字、下划线";
  if (!row.name.trim()) return "名称不能为空";
  if (dictionary.rows.filter((item) => item.code.trim() === row.code.trim()).length > 1) return "编码重复";
  const sort = row.sort === "" ? NaN : Number(row.sort);
  if (!Number.isFinite(sort) || !Number.isInteger(sort) || sort < 0 || sort > 9999) return "排序必须是 0~9999 的整数";
  return "";
}
const dictionaryValid = computed(() => dictionary.rows.every((row) => !codeError(row)));

async function saveDictionary() {
  dictionary.saving = true;
  try {
    const result = await api<{ message: string }>("/api/repair-codes", {
      method: "PUT",
      body: { items: dictionary.rows.map((row) => ({ code: row.code.trim().toUpperCase(), name: row.name.trim(), category: row.category.trim(), sort: Number(row.sort) })) },
    });
    toast(result.message, "success");
    dictionary.open = false;
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    dictionary.saving = false;
  }
}

const siteName = (code: string) => (code ? hubConsole.sites.find((item) => item.code === code)?.name || code : "");
</script>

<template>
  <div>
    <div v-if="hubConsole.cloud" class="notice warning">云端是只读的汇总视图：登记维修请到各厂的主服务端控制台上操作。</div>

    <div class="page-toolbar">
      <div class="stat-meta"><span>共 <b class="num">{{ total }}</b> 条登记</span></div>
      <div class="toolbar-actions">
        <button class="btn btn-secondary btn-small" type="button" @click="openDictionary"><Icon name="layers" />不良代码字典</button>
        <button v-if="writable" class="btn btn-primary btn-small" type="button" @click="startCreate"><Icon name="plus" />登记维修</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="REPAIRS" title="维修登记" :loading="loading" :error="error" :keep-content="!!items.length" @retry="load" :pad="false">
        <template #tools>
          <div class="toolbar-actions">
            <input v-model="filters.sn" class="input" aria-label="SN" placeholder="SN（模糊）" />
            <select v-model="filters.product_model" class="input" aria-label="产品"><option value="">全部产品</option><option v-for="item in hubOptions.products" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option></select>
            <select v-model="filters.station" class="input" aria-label="工站"><option value="">全部工站</option><option v-for="item in hubOptions.stations" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option></select>
            <select v-model="filters.defect_code" class="input" aria-label="不良代码"><option value="">全部不良代码</option><option v-for="item in codes" :key="item.code" :value="item.code">{{ item.code }} {{ item.name }}</option></select>
            <select v-model="filters.result" class="input" aria-label="结果"><option value="">全部结果</option><option v-for="value in RESULTS" :key="value" :value="value">{{ REPAIR_RESULT_TEXT[value] }}</option></select>
            <input v-model="filters.date_from" class="input" type="date" aria-label="登记日期从" title="登记日期从" />
            <input v-model="filters.date_to" class="input" type="date" aria-label="登记日期到" title="登记日期到" />
          </div>
        </template>
        <div v-if="items.length" class="table-wrap">
          <table class="data-table">
            <thead><tr>
              <th>登记时间</th><th>SN</th><th v-if="showSite">站点</th><th>产品</th><th>工站</th><th>流程</th><th>不良代码</th><th>现象 / 原因 / 措施</th>
              <th>物料</th><th>维修人</th><th>结果</th><th class="num">工时</th><th v-if="writable" class="num">操作</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in items" :key="`${item.site}-${item.id}`">
                <td class="mono">{{ fmtTime(item.created_at) }}</td>
                <td class="mono">{{ item.sn }}</td>
                <td v-if="showSite">{{ siteName(item.site) }}</td>
                <td><span class="cell-main">{{ item.product_name || item.product_model || "—" }}</span><span v-if="item.product_name" class="cell-sub mono">{{ item.product_model }}</span></td>
                <td><span class="cell-main">{{ item.station_name || item.station_code || "—" }}</span></td>
                <td><span class="cell-main" :title="item.report_no ? `报告 ${item.report_no}` : undefined">{{ item.flow_name || "—" }}</span></td>
                <td><span class="inline-tag">{{ item.defect_code || "—" }}</span><span class="cell-sub">{{ item.defect_name !== item.defect_code ? item.defect_name : "" }}</span></td>
                <td class="wide-cell">
                  <span class="cell-main" :title="`现象：${item.phenomenon}`">现象：{{ item.phenomenon || "—" }}</span>
                  <span class="cell-sub" :title="`原因：${item.cause}`">原因：{{ item.cause || "—" }}</span>
                  <span class="cell-sub" :title="`措施：${item.action}`">措施：{{ item.action || "—" }}</span>
                </td>
                <td><span class="cell-main" :title="item.parts">{{ item.parts || "—" }}</span></td>
                <td>{{ item.operator || "—" }}</td>
                <td><span class="badge" :class="item.result === 'FIXED' ? 'badge-pass' : item.result === 'SCRAP' ? 'badge-fail' : 'badge-pending'">{{ REPAIR_RESULT_TEXT[item.result] || item.result }}</span></td>
                <td class="num">{{ item.minutes ? `${item.minutes} 分` : "—" }}</td>
                <td v-if="writable" class="num actions">
                  <button class="text-button" type="button" @click="startEdit(item)">修改</button>
                  <button class="text-button danger" type="button" @click="remove(item)">删除</button>
                </td>
              </tr>
            </tbody>
          </table>
          <div class="table-foot">
            <span>第 {{ page + 1 }} / {{ pages }} 页 · 每页 {{ LIMIT }} 条</span>
            <span class="pager">
              <button class="btn btn-secondary btn-small" type="button" :disabled="page <= 0" @click="page -= 1">上一页</button>
              <button class="btn btn-secondary btn-small" type="button" :disabled="page + 1 >= pages" @click="page += 1">下一页</button>
            </span>
          </div>
        </div>
        <div v-else class="panel-state state-empty"><b>没有符合条件的维修登记</b><span>{{ writable ? "点右上角「登记维修」，或在报告页对失败的报告点「登记维修」" : "还没有登记记录" }}</span></div>
      </Panel>
    </div>

    <AppModal :open="editor.open" :title="editor.id ? '修改维修登记' : '登记维修'" eyebrow="REPAIR" width="680px" @close="editor.open = false">
      <form class="form-grid" @submit.prevent="save">
        <label class="field">
          <span>SN</span>
          <input v-model="editor.form.sn" class="input mono" maxlength="120" required placeholder="产品序列号" />
        </label>
        <label class="field">
          <span>报告号（可选）</span>
          <input v-model="editor.form.report_no" class="input mono" maxlength="120" placeholder="填了就按报告带出产品 / 工站 / 流程" />
        </label>
        <label class="field">
          <span>不良代码</span>
          <select v-model="editor.form.defect_code" class="input">
            <option value="">（不填）</option>
            <option v-for="item in codes" :key="item.code" :value="item.code">{{ item.code }} {{ item.name }}{{ item.category ? ` · ${item.category}` : "" }}</option>
          </select>
        </label>
        <label class="field">
          <span>维修结果</span>
          <select v-model="editor.form.result" class="input">
            <option v-for="value in RESULTS" :key="value" :value="value">{{ REPAIR_RESULT_TEXT[value] }}</option>
          </select>
        </label>
        <label class="field wide">
          <span>故障现象</span>
          <textarea v-model="editor.form.phenomenon" class="input" rows="2" maxlength="2000" />
        </label>
        <label class="field wide">
          <span>原因</span>
          <textarea v-model="editor.form.cause" class="input" rows="2" maxlength="2000" />
        </label>
        <label class="field wide">
          <span>维修措施</span>
          <textarea v-model="editor.form.action" class="input" rows="2" maxlength="2000" />
        </label>
        <label class="field">
          <span>更换物料</span>
          <input v-model="editor.form.parts" class="input" maxlength="200" />
        </label>
        <label class="field">
          <span>维修人</span>
          <input v-model="editor.form.operator" class="input" maxlength="200" />
        </label>
        <label class="field">
          <span>工时（分钟）</span>
          <input v-model.number="editor.form.minutes" class="input" type="number" min="1" max="100000" step="1" required placeholder="正整数分钟" />
        </label>
        <label class="field wide">
          <span>备注</span>
          <input v-model="editor.form.note" class="input" maxlength="1000" />
        </label>
      </form>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="editor.open = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="editor.saving || !editor.form.sn.trim()" @click="save">{{ editor.saving ? "保存中…" : editor.id ? "保存" : "登记并同步" }}</button>
      </template>
    </AppModal>

    <AppModal :open="dictionary.open" title="不良代码字典" eyebrow="DEFECT CODES" width="760px" @close="dictionary.open = false">
      <p class="lead">登记维修时从这里选，看板按它排行。保存是全量覆盖：不在列表里的编码会被删除（仍被维修记录用到的会保留）。</p>
      <div class="table-wrap dict">
        <table class="data-table">
          <thead><tr><th>编码</th><th>名称</th><th>类别</th><th class="num">排序</th><th class="num">在用</th><th class="num"></th></tr></thead>
          <tbody>
            <tr v-for="(row, index) in dictionary.rows" :key="index">
              <td><input v-model="row.code" class="input mono" :class="{ invalid: Boolean(codeError(row)) }" maxlength="64" :disabled="row.in_use > 0" :title="row.in_use > 0 ? `仍被 ${row.in_use} 条维修记录用到，编码不能改` : ''" /></td>
              <td><input v-model="row.name" class="input" maxlength="64" :class="{ invalid: Boolean(codeError(row)) }" /></td>
              <td><input v-model="row.category" class="input" maxlength="32" placeholder="外观 / 电气…" /></td>
              <td class="num"><input v-model.number="row.sort" class="input sort" type="number" min="0" max="9999" /></td>
              <td class="num">{{ row.in_use || "" }}</td>
              <td class="num"><button class="text-button danger" type="button" title="从字典里移除" @click="dictionary.rows.splice(index, 1)">移除</button></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="form-actions">
        <button class="btn btn-secondary btn-small" type="button" @click="dictionary.rows.push({ code: '', name: '', category: '', sort: (dictionary.rows.length + 1) * 10, in_use: 0 })"><Icon name="plus" />加一条</button>
        <span class="panel-note">编码需以大写字母开头，仅含大写字母、数字、下划线</span>
      </div>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="dictionary.open = false">取消</button>
        <button class="btn btn-primary" type="button" :disabled="dictionary.saving || !dictionaryValid" @click="saveDictionary">{{ dictionary.saving ? "保存中…" : "保存字典" }}</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.panel .toolbar-actions .input { height: 28px; font-size: 12px; }
td.wide-cell { max-width: 360px; }
td.actions { white-space: nowrap; }
.inline-tag { display: inline-block; margin-right: 4px; padding: 0 6px; border: 1px solid var(--border); border-radius: 4px; color: var(--text); font-family: var(--font-mono); font-size: 12px; }
.lead { margin-bottom: 12px; color: var(--text-2); font-size: 13px; line-height: 1.6; }
.dict { max-height: 420px; overflow-y: auto; }
.dict .input { height: 28px; padding-top: 0; padding-bottom: 0; }
.dict .sort { width: 72px; }
.dict th.num, .dict td.num, .dict .text-button { white-space: nowrap; }
.dict td:last-child { padding-left: 16px; }
.notice { margin-bottom: 12px; }
.pager { display: inline-flex; gap: 6px; }
</style>
