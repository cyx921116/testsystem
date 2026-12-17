<script setup lang="ts">
/** MES 配置页：报告上报接口与字段映射、主数据（产品/工站）的来源与维护、合格与复测规则。 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../lib/api";
import { formatTime, parseJsonField } from "../lib/format";
import type { MasterItem } from "../lib/types";
import { data, loadMasterData } from "../stores/data";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import AppModal from "../components/AppModal.vue";

/**
 * MES 数据集成页，按用途分成四个页内分区（`#/mes?tab=report|source|rule|master` 可直达）：
 * 报告上报（接口连接 + 报文与预览）、主数据来源（模拟器 / HTTP 接口）、合格与复测（开关）、产品与工站（同步与本地维护）。
 * 工位策略在「系统设置」页。前三个分区共用一个「保存配置」；产品与工站的增删改立即生效。
 */

type Tab = "report" | "source" | "rule" | "master";
const tabs: { key: Tab; label: string }[] = [
  { key: "report", label: "报告上报" },
  { key: "source", label: "主数据来源" },
  { key: "rule", label: "合格与复测" },
  { key: "master", label: "产品与工站" },
];

const route = useRoute();
const router = useRouter();

function tabFromQuery(): Tab {
  const value = String(route.query.tab || "");
  return tabs.some((item) => item.key === value) ? (value as Tab) : "report";
}

const tab = ref<Tab>(tabFromQuery());
watch(tab, (next) => {
  // 当前分区写进地址：刷新 / 分享链接仍落在同一页；默认分区不留参数
  if (route.query.tab !== next) router.replace({ query: { ...route.query, tab: next === "report" ? undefined : next } });
});
watch(() => route.query.tab, () => {
  const next = tabFromQuery();
  if (next !== tab.value) tab.value = next;
});

// ---------- MES 配置表单 ----------

const mesConfig = ref<Record<string, any>>({});
const form = reactive({
  endpoint: "",
  method: "POST",
  timeout: 10,
  headers: "{}",
  idempotency: "Idempotency-Key",
  payloadMode: "mapped",
  mapping: "{}",
  masterMode: "simulator",
  simulatorEnabled: true,
  productsUrl: "",
  productsPath: "",
  productsMap: "{}",
  stationsUrl: "",
  stationsPath: "",
  stationsMap: "{}",
  // 合格 / 复测限制开关（repeat_test_guard.enabled）：同一 SN 在同一流程上合格后禁止重复测、复测次数受限
  repeatGuard: true,
});

/** 各分区涉及哪些表单字段：用来标出“哪个分区有未保存的修改”（分区切换后改动藏在别的页签里，容易忘了存）。 */
const TAB_FIELDS: Record<Tab, (keyof typeof form)[]> = {
  report: ["endpoint", "method", "timeout", "headers", "idempotency", "payloadMode", "mapping"],
  source: ["masterMode", "simulatorEnabled", "productsUrl", "productsPath", "productsMap", "stationsUrl", "stationsPath", "stationsMap"],
  rule: ["repeatGuard"],
  master: [],
};

/** 最后一次读取 / 保存成功的表单值：当前表单与它不同的字段就是未保存的修改。
 *  必须是响应式的：保存成功后它变了，未保存标记要跟着消失（普通对象不会触发 computed 重算）。 */
const savedForm = ref<Record<string, unknown>>({});

/** 配置是否已成功加载：加载失败时表单是空默认值，绝不能拿它去保存（会把隐藏的配置覆盖成默认值）。 */
const configLoaded = ref(false);

const dirtyTabs = computed(() => new Set(
  configLoaded.value
    ? tabs.filter((item) => TAB_FIELDS[item.key].some((key) => (form as any)[key] !== savedForm.value[key])).map((item) => item.key)
    : [],
));
const isDirty = computed(() => dirtyTabs.value.size > 0);

const preview = ref("点「保存并预览」查看实际发送的数据结构（用最新一份报告渲染，没有报告时用内置示例）。预览不会调用 MES。");
const saving = ref(false);

async function loadMesSettings() {
  try {
    const config = await api<Record<string, any>>("/api/mes/config");
    mesConfig.value = config;
    form.endpoint = config.endpoint || "";
    form.method = config.method || "POST";
    form.timeout = config.timeout_seconds || 10;
    form.headers = JSON.stringify(config.headers || {}, null, 2);
    form.idempotency = config.idempotency_header || "Idempotency-Key";
    form.payloadMode = config.payload_mode || "mapped";
    form.mapping = JSON.stringify(config.payload_mapping || {}, null, 2);
    const master = config.master_data || {};
    form.masterMode = master.mode || "simulator";
    form.simulatorEnabled = master.simulator_enabled !== false;
    form.productsUrl = master.products?.url || "";
    form.productsPath = master.products?.items_path || "";
    form.productsMap = JSON.stringify(master.products?.field_map || {}, null, 2);
    form.stationsUrl = master.stations?.url || "";
    form.stationsPath = master.stations?.items_path || "";
    form.stationsMap = JSON.stringify(master.stations?.field_map || {}, null, 2);
    // 老配置没有这一段：缺省按“开启”处理，与后端判定一致
    form.repeatGuard = config.repeat_test_guard?.enabled !== false;
    savedForm.value = { ...form };
    configLoaded.value = true;
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 保存 MES 配置（保留未在表单暴露的配置键）。关闭模拟数据时后端顺带清掉模拟器同步的行。 */
async function saveMesSettings(showToast = true) {
  const headers = parseJsonField(form.headers, "请求头");
  const mapping = parseJsonField(form.mapping, "字段映射");
  const previousMaster = mesConfig.value.master_data || {};
  // 上次保存响应里带的 purged_simulator 是回执不是配置，存回去会污染 settings
  const { purged_simulator: _purged, ...previousConfig } = mesConfig.value;
  const config = {
    ...previousConfig,
    endpoint: form.endpoint.trim(),
    method: form.method,
    timeout_seconds: Number(form.timeout),
    headers,
    idempotency_header: form.idempotency.trim(),
    payload_mode: form.payloadMode,
    payload_mapping: mapping,
    repeat_test_guard: { enabled: form.repeatGuard },
    master_data: {
      mode: form.masterMode,
      simulator_enabled: form.simulatorEnabled,
      products: {
        ...(previousMaster.products || {}),
        url: form.productsUrl.trim(),
        items_path: form.productsPath.trim(),
        field_map: parseJsonField(form.productsMap || "{}", "产品字段映射"),
      },
      stations: {
        ...(previousMaster.stations || {}),
        url: form.stationsUrl.trim(),
        items_path: form.stationsPath.trim(),
        field_map: parseJsonField(form.stationsMap || "{}", "工站字段映射"),
      },
    },
  };
  const saved = await api<Record<string, any> & { purged_simulator?: number }>("/api/mes/config", { method: "PUT", body: { config } });
  mesConfig.value = saved;
  savedForm.value = { ...form };
  if (showToast) {
    const purged = saved.purged_simulator ?? 0;
    toast(purged > 0 ? `配置已保存，已清掉 ${purged} 条模拟同步的数据` : "配置已保存", "success");
  }
}

async function onSaveAll() {
  if (saving.value) return;
  if (!configLoaded.value) { toast("MES 配置还没加载成功，请刷新页面后重试（现在保存会用空默认值覆盖已有配置）", "error"); return; }
  saving.value = true;
  try { await saveMesSettings(); } catch (error) { toast((error as Error).message, "error"); }
  finally { saving.value = false; }
}

/** 报文预览：保存配置后请求后端渲染实际发送结构（不调用 MES）。 */
async function previewMes() {
  try {
    await saveMesSettings(false);
    const payload = await api("/api/mes/preview");
    preview.value = JSON.stringify(payload, null, 2);
    toast("报文预览已生成，未调用 MES", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 主数据 ----------

/** 已建立的产品（主数据）：工站添加/编辑时从下拉选择所属产品 */
const masterProductOptions = computed(() =>
  data.master.products
    .filter((item) => item.enabled)
    .map((item) => ({ code: item.code, name: item.name }))
    .sort((a, b) => a.code.localeCompare(b.code)),
);

const entityMeta = {
  products: { label: "产品", eyebrow: "PRODUCTS", fields: [["code", "编号（产品型号）"], ["name", "名称"], ["spec", "规格（可选）"], ["description", "说明（可选）"]] as [string, string][] },
  stations: { label: "工站", eyebrow: "STATIONS", fields: [["code", "编号"], ["name", "名称"], ["product_model", "所属产品（可选）"], ["line", "产线（可选）"], ["station_type", "类型（可选）"]] as [string, string][] },
} as const;

type Entity = keyof typeof entityMeta;

const masterForms = reactive<Record<Entity, { values: Record<string, string>; editCode: string }>>({
  products: { values: {}, editCode: "" },
  stations: { values: {}, editCode: "" },
});
const masterSearch = reactive<Record<Entity, string>>({ products: "", stations: "" });

/** 工站列表按所属产品筛选（空串 = 全部产品）。一个产品可能有多台工站，选产品后只看它名下的。 */
const stationProductFilter = ref("");

/** 产品筛选下拉的选项：主数据里的全部产品（含停用，停用的也允许查它名下的工站）。 */
const stationProductOptions = computed(() =>
  [...data.master.products]
    .sort((a, b) => a.code.localeCompare(b.code))
    .map((item) => ({ code: item.code, label: `${item.code} · ${item.name}${item.enabled ? "" : "（停用）"}` })),
);

const stationFilterActive = computed(() => Boolean(stationProductFilter.value));

/** 正在添加 / 编辑的那一类主数据（弹窗开着时非空）。 */
const masterModalEntity = ref<Entity | null>(null);
const modalMeta = computed(() => (masterModalEntity.value ? entityMeta[masterModalEntity.value] : null));
const modalForm = computed(() => (masterModalEntity.value ? masterForms[masterModalEntity.value] : null));

const syncMeta = computed(() => {
  const simulatorOff = data.master.mode === "simulator" && data.master.simulatorEnabled === false;
  const modeText = data.master.mode === "simulator" ? (simulatorOff ? "模拟器（模拟数据已关闭）" : "模拟器") : "HTTP 接口";
  const fmt = (value: string | null) => (value ? formatTime(value) : "未同步");
  return `主数据来源：${modeText} · 产品 ${fmt(data.master.productsSync)} · 工站 ${fmt(data.master.stationsSync)}`;
});

function filteredItems(entity: Entity): MasterItem[] {
  const keyword = masterSearch[entity].trim().toLowerCase();
  let items = data.master[entity];
  // 工站额外按所属产品筛选：选中产品后只列出挂在这个产品下的工站（通用工站不显示）
  if (entity === "stations" && stationProductFilter.value) {
    items = items.filter((item) => (item.product_model || "") === stationProductFilter.value);
  }
  if (!keyword) return items;
  return items.filter((item) =>
    item.code.toLowerCase().includes(keyword)
    || item.name.toLowerCase().includes(keyword)
    || (item.spec || "").toLowerCase().includes(keyword)
    || (item.line || "").toLowerCase().includes(keyword)
    || (item.station_type || "").toLowerCase().includes(keyword));
}

/** 从主数据来源同步（products/stations/both），完成后刷新主数据与流程列表。 */
async function syncMaster(target: "products" | "stations" | "both") {
  try {
    const result = await api<Record<string, { added: number; updated: number; disabled: number }>>("/api/mes/sync", { method: "POST", body: { target } });
    const summary = Object.entries(result).map(([entity, stats]) =>
      `${entityMeta[entity as Entity]?.label || entity}：新增 ${stats.added}、更新 ${stats.updated}、停用 ${stats.disabled}`).join("；");
    toast(`同步完成（${summary}）`, "success");
    await loadMasterData();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function resetMasterForm(entity: Entity) {
  masterForms[entity].values = {};
  masterForms[entity].editCode = "";
}

/** 「添加本地产品 / 工站」：清空表单，弹窗进入新建模式。 */
function openCreate(entity: Entity) {
  resetMasterForm(entity);
  // 工站正在按产品筛选时，新建的工站默认归到这个产品：否则保存后它不在筛选结果里，看起来像没建成
  if (entity === "stations" && stationProductFilter.value) {
    masterForms.stations.values = { product_model: stationProductFilter.value };
  }
  masterModalEntity.value = entity;
}

/** 把本地行载入表单进入编辑模式（编号不可改）。 */
function editMasterItem(entity: Entity, item: MasterItem) {
  const values: Record<string, string> = {};
  entityMeta[entity].fields.forEach(([field]) => { values[field] = String((item as any)[field] || ""); });
  masterForms[entity].values = values;
  masterForms[entity].editCode = item.code;
  masterModalEntity.value = entity;
}

function closeMasterForm() {
  if (masterModalEntity.value) resetMasterForm(masterModalEntity.value);
  masterModalEntity.value = null;
}

/** 提交主数据表单：有 editCode 走更新，否则新建本地行。 */
async function submitMasterForm(entity: Entity) {
  const meta = entityMeta[entity];
  const { values, editCode } = masterForms[entity];
  const payload: Record<string, string> = {};
  meta.fields.forEach(([field]) => { payload[field] = (values[field] || "").trim(); });
  try {
    if (editCode) {
      await api(`/api/mes/${entity}/${encodeURIComponent(editCode)}`, { method: "PUT", body: { ...payload, enabled: true } });
      toast(`${meta.label}已更新`, "success");
    } else {
      await api(`/api/mes/${entity}`, { method: "POST", body: payload });
      toast(`本地${meta.label}已添加`, "success");
    }
    closeMasterForm();
    await loadMasterData();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 启用/停用主数据行（MES 行唯一允许的本地操作）。 */
async function toggleMasterItem(entity: Entity, item: MasterItem) {
  try {
    await api(`/api/mes/${entity}/${encodeURIComponent(item.code)}`, { method: "PUT", body: { enabled: !item.enabled } });
    await loadMasterData();
    toast(`${item.code} 已${item.enabled ? "停用" : "启用"}`, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除本地主数据行（需确认；MES 行后端会拒绝）。 */
async function deleteMasterItem(entity: Entity, item: MasterItem) {
  const ok = await confirmDialog({
    title: `删除本地${entityMeta[entity].label}`,
    message: `确认删除本地${entityMeta[entity].label} ${item.code}（${item.name}）？`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/mes/${entity}/${encodeURIComponent(item.code)}`, { method: "DELETE" });
    toast(`本地${entityMeta[entity].label}已删除`, "success");
    await loadMasterData();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

onMounted(() => {
  loadMesSettings();
  loadMasterData();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>MES 数据集成</h2>
        <p>报告上报接口与字段映射、产品 / 工站主数据的来源与维护，以及合格与复测规则。</p>
      </div>
      <div class="toolbar-actions">
        <span v-if="isDirty" class="dirty-mark">● 有未保存的修改</span>
        <button class="btn btn-primary" :class="{ 'btn-attention': isDirty }" :disabled="saving || !configLoaded" :title="configLoaded ? '' : '配置尚未加载成功，暂不能保存'" @click="onSaveAll">
          {{ saving ? "保存中…" : "保存配置" }}
        </button>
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
      >{{ item.label }}<i v-if="dirtyTabs.has(item.key)" class="tab-dirty" title="这个分区有未保存的修改" /></button>
    </div>

    <!-- 报告上报：左接口连接，右报文（模式 + 映射模板 + 预览） -->
    <div v-if="tab === 'report'" class="report-layout">
      <article class="card">
        <div class="card-header"><div><span class="eyebrow">HTTP ENDPOINT</span><h2>接口连接</h2></div></div>
        <div class="card-body form-body">
          <div class="field">
            <label for="mes-endpoint">报告接收地址</label>
            <input id="mes-endpoint" v-model="form.endpoint" placeholder="https://mes.example.com/api/test-reports">
          </div>
          <div class="field-row">
            <div class="field">
              <label for="mes-method">请求方法</label>
              <select id="mes-method" v-model="form.method"><option>POST</option><option>PUT</option><option>PATCH</option></select>
            </div>
            <div class="field"><label for="mes-timeout">超时时间（秒）</label><input id="mes-timeout" v-model="form.timeout" type="number" min="1" max="120"></div>
          </div>
          <div class="field">
            <label for="mes-idempotency">幂等请求头名称</label>
            <input id="mes-idempotency" v-model="form.idempotency" placeholder="Idempotency-Key">
            <small>报告编号放进这个请求头：同一份报告重发时 MES 据此去重，不会重复入库。</small>
          </div>
          <div class="field"><label for="mes-headers">请求头（JSON）</label><textarea id="mes-headers" v-model="form.headers" class="code-input" rows="7" spellcheck="false" /></div>
        </div>
      </article>

      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">PAYLOAD</span><h2>报文内容</h2></div>
          <button class="btn btn-small btn-secondary" type="button" :disabled="saving" @click="previewMes">保存并预览</button>
        </div>
        <div class="card-body form-body">
          <div class="field">
            <label for="mes-payload-mode">报文模式</label>
            <select id="mes-payload-mode" v-model="form.payloadMode">
              <option value="mapped">字段映射（按下面的模板组装）</option>
              <option value="full">完整报告（直接发送标准报告）</option>
            </select>
          </div>
          <div v-if="form.payloadMode === 'mapped'" class="field">
            <label for="mes-mapping">字段映射模板（JSON）</label>
            <textarea id="mes-mapping" v-model="form.mapping" class="code-input mapping-input" spellcheck="false" />
            <small>支持 ${report_no}、${sn}、${status}、${items}、${report} 等占位符；单独使用占位符可保留原始数据类型。</small>
          </div>
          <div class="field">
            <label>报文预览</label>
            <pre class="json-preview">{{ preview }}</pre>
          </div>
        </div>
      </article>
    </div>

    <!-- 主数据来源：模拟器 / HTTP 接口二选一，HTTP 才显示地址与字段映射 -->
    <article v-else-if="tab === 'source'" class="card">
      <div class="card-header">
        <div><span class="eyebrow">MASTER DATA SOURCE</span><h2>产品与工站从哪里来</h2></div>
        <span class="master-meta">{{ syncMeta }}</span>
      </div>
      <div class="card-body form-body">
        <div class="choice-grid" role="radiogroup" aria-label="主数据来源">
          <label class="choice-card" :class="{ selected: form.masterMode === 'simulator' }">
            <input v-model="form.masterMode" type="radio" value="simulator">
            <strong>模拟器</strong>
            <span>使用内置示例数据，没有 MES 也能走通全流程；演示与联调时用。</span>
          </label>
          <label class="choice-card" :class="{ selected: form.masterMode === 'http' }">
            <input v-model="form.masterMode" type="radio" value="http">
            <strong>HTTP 接口</strong>
            <span>从 MES 的接口拉取产品与工站，按下面的地址、列表路径和字段映射解析。</span>
          </label>
        </div>

        <label v-if="form.masterMode === 'simulator'" class="toggle-row simulator-toggle">
          <span>
            <strong>模拟数据</strong>
            <small>关闭后「模拟器」来源不能再同步，保存时会清掉模拟器同步来的产品 / 工站（本地添加的、HTTP 同步的数据不受影响）；重新打开后到「产品与工站」里点「同步」即可灌回演示数据</small>
          </span>
          <input v-model="form.simulatorEnabled" type="checkbox"><i />
        </label>

        <div v-else class="source-grid">
          <section class="source-block">
            <h3>产品查询</h3>
            <div class="field"><label for="mes-master-products-url">产品查询地址</label><input id="mes-master-products-url" v-model="form.productsUrl" placeholder="https://mes.example.com/api/products"></div>
            <div class="field"><label for="mes-master-products-path">产品列表路径</label><input id="mes-master-products-path" v-model="form.productsPath" class="mono" placeholder="data.list"></div>
            <div class="field">
              <label for="mes-master-products-map">产品字段映射（JSON）</label>
              <textarea id="mes-master-products-map" v-model="form.productsMap" class="code-input" rows="6" spellcheck="false" />
              <small>把 MES 返回的字段映射到 编号 / 名称 / 规格，例如 {"code": "itemCode", "name": "itemName"}</small>
            </div>
          </section>
          <section class="source-block">
            <h3>工站查询</h3>
            <div class="field"><label for="mes-master-stations-url">工站查询地址</label><input id="mes-master-stations-url" v-model="form.stationsUrl" placeholder="https://mes.example.com/api/stations"></div>
            <div class="field"><label for="mes-master-stations-path">工站列表路径</label><input id="mes-master-stations-path" v-model="form.stationsPath" class="mono" placeholder="data.list"></div>
            <div class="field">
              <label for="mes-master-stations-map">工站字段映射（JSON）</label>
              <textarea id="mes-master-stations-map" v-model="form.stationsMap" class="code-input" rows="6" spellcheck="false" />
              <small>把 MES 返回的字段映射到 编号 / 名称 / 产线 / 类型，例如 {"code": "stationCode", "name": "stationName"}</small>
            </div>
          </section>
        </div>
        <p class="form-note">
          HTTP 模式下地址、列表路径和字段映射必填；查询方法默认 GET，可在完整 MES 配置 JSON 中调整。
          这里的修改与报告上报共用右上角的「保存配置」。
        </p>
      </div>
    </article>

    <!-- 合格与复测：一个总开关，两种状态说明并排 -->
    <article v-else-if="tab === 'rule'" class="card">
      <div class="card-header">
        <div><span class="eyebrow">TEST GATE</span><h2>合格与复测规则</h2></div>
        <label class="toggle-row rule-toggle">
          <span><strong>{{ form.repeatGuard ? "限制已开启" : "限制已关闭" }}</strong></span>
          <input v-model="form.repeatGuard" type="checkbox"><i />
        </label>
      </div>
      <div class="card-body form-body">
        <div class="rule-states">
          <section class="rule-state" :class="{ active: form.repeatGuard }">
            <h3>开启</h3>
            <ul>
              <li>按「SN + 流程」判定：同一个流程里，这个 SN 已有合格报告就禁止再测。</li>
              <li>复测次数也按流程算：该流程下的正式报告数达到「1 + 复测次数上限」后禁止再测（流程里配置的优先，没配置跟随工位策略）。</li>
              <li>同一台产品可以接着测别的流程：功能测试合格后，同一个 SN 仍可以扫进来跑疲劳测试。</li>
            </ul>
          </section>
          <section class="rule-state" :class="{ active: !form.repeatGuard }">
            <h3>关闭</h3>
            <ul>
              <li>任何 SN 都可以用任意流程反复测试，不管之前是 PASS 还是 FAIL。</li>
              <li>不再限制复测次数；每次测试照常生成报告并上传 MES。</li>
            </ul>
          </section>
        </div>
        <p class="form-note">单步调试不受这个开关影响（调试运行本来就不生成报告、不计复测次数）。改动要点右上角的「保存配置」才生效。</p>
      </div>
    </article>

    <!-- 产品与工站：两张通栏表（列不挤），添加 / 编辑走弹窗 -->
    <template v-else>
      <div class="master-meta-line">
        <span class="master-meta">{{ syncMeta }}</span>
        <button class="btn btn-small btn-secondary" type="button" @click="syncMaster('both')">全部同步</button>
      </div>
      <article v-for="entity in ['products', 'stations'] as Entity[]" :key="entity" class="card master-card">
        <div class="card-header">
          <div><span class="eyebrow">{{ entityMeta[entity].eyebrow }}</span><h2>{{ entityMeta[entity].label }}</h2></div>
          <div class="toolbar-actions">
            <select
              v-if="entity === 'stations'"
              v-model="stationProductFilter"
              class="input master-filter"
              title="按所属产品筛选工站"
            >
              <option value="">全部产品</option>
              <option v-for="option in stationProductOptions" :key="option.code" :value="option.code">{{ option.label }}</option>
            </select>
            <input v-model="masterSearch[entity]" class="input master-search" :placeholder="`搜索${entityMeta[entity].label}…`" spellcheck="false">
            <button class="btn btn-small btn-secondary" type="button" @click="syncMaster(entity)">同步{{ entityMeta[entity].label }}</button>
            <button class="btn btn-small btn-primary" type="button" @click="openCreate(entity)">＋ 添加本地{{ entityMeta[entity].label }}</button>
          </div>
        </div>
        <div class="table-wrap master-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>{{ entity === "products" ? "编号（型号）" : "编号" }}</th>
                <th>名称</th>
                <template v-if="entity === 'products'"><th>规格</th><th>说明</th></template>
                <template v-else><th>所属产品</th><th>产线</th><th>类型</th></template>
                <th>状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in filteredItems(entity)" :key="item.code">
                <td>
                  <span class="sn-primary">
                    {{ item.code }}
                    <span class="source-tag">{{ item.source === "mes" ? "MES" : "本地" }}</span>
                  </span>
                </td>
                <td>{{ item.name }}</td>
                <td v-if="entity === 'products'">{{ item.spec || "—" }}</td>
                <td v-if="entity === 'products'"><span class="sn-secondary">{{ item.description || "—" }}</span></td>
                <template v-else>
                  <td>{{ item.product_model || "通用" }}</td>
                  <td>{{ item.line || "—" }}</td>
                  <td>{{ item.station_type || "—" }}</td>
                </template>
                <td><span class="badge" :class="item.enabled ? 'badge-pass' : 'badge-fail'">{{ item.enabled ? "启用" : "停用" }}</span></td>
                <td>
                  <div class="table-actions">
                    <button v-if="item.source === 'local'" class="btn btn-small btn-secondary" @click="editMasterItem(entity, item)">编辑</button>
                    <button class="btn btn-small btn-ghost" @click="toggleMasterItem(entity, item)">{{ item.enabled ? "停用" : "启用" }}</button>
                    <button v-if="item.source === 'local'" class="btn btn-small btn-ghost danger-text" @click="deleteMasterItem(entity, item)">删除</button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredItems(entity).length">
                <td :colspan="entity === 'products' ? 6 : 7" class="empty-row">
                  <template v-if="entity === 'stations' && stationFilterActive">
                    该产品下暂无工站：可切回「全部产品」，或点「＋ 添加本地工站」并把所属产品选成它
                  </template>
                  <template v-else>暂无数据：点右上角「同步」从主数据来源拉取，或「添加本地{{ entityMeta[entity].label }}」</template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>
      <p class="master-hint">
        「同步」从主数据来源拉取产品与工站；本地添加的数据不受同步影响，同编号时以 MES 为准。
        要更换来源或关闭模拟数据，到「主数据来源」分区。
      </p>

      <AppModal
        :open="masterModalEntity !== null"
        :title="modalForm?.editCode ? `编辑${modalMeta?.label}` : `添加本地${modalMeta?.label}`"
        :eyebrow="modalMeta?.eyebrow"
        width="520px"
        @close="closeMasterForm"
      >
        <form v-if="masterModalEntity && modalForm" id="master-form" class="config-grid" @submit.prevent="submitMasterForm(masterModalEntity)">
          <template v-for="[field, label] in entityMeta[masterModalEntity].fields" :key="masterModalEntity + field">
            <div class="field" :class="{ 'span-2': !['code', 'name'].includes(field) }">
              <label :for="`master-${field}`">{{ label }}</label>
              <select
                v-if="masterModalEntity === 'stations' && field === 'product_model'"
                :id="`master-${field}`"
                v-model="modalForm.values[field]"
              >
                <option value="">通用（不绑定产品）</option>
                <option v-for="model in masterProductOptions" :key="model.code" :value="model.code">{{ model.code }} · {{ model.name }}</option>
              </select>
              <input
                v-else
                :id="`master-${field}`"
                v-model="modalForm.values[field]"
                :placeholder="label"
                :disabled="field === 'code' && !!modalForm.editCode"
                :required="field === 'code' || field === 'name'"
              >
            </div>
          </template>
        </form>
        <template #footer>
          <button class="btn btn-ghost" type="button" @click="closeMasterForm">取消</button>
          <button class="btn btn-primary" type="submit" form="master-form">{{ modalForm?.editCode ? "保存" : "添加" }}</button>
        </template>
      </AppModal>
    </template>
  </div>
</template>

<style scoped>
/* 未保存标记：右上角文字 + 页签上的小圆点（改动可能藏在别的页签里） */
.dirty-mark { color: var(--warning); font-size: 12.5px; white-space: nowrap; }
.tab-dirty { display: inline-block; width: 6px; height: 6px; margin-left: 6px; border-radius: 50%; background: var(--warning); vertical-align: 2px; }

/* 表单类卡片的正文：字段纵向排开 */
.form-body { display: flex; flex-direction: column; gap: 14px; }
.field-row { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
.form-note { margin: 0; color: var(--text-3); font-size: 12px; line-height: 1.7; }

/* 报告上报：左接口连接、右报文 */
.report-layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.15fr); gap: 16px; align-items: start; }
.mapping-input { min-height: 240px; }

/* 主数据来源：两张单选卡片 + HTTP 配置（产品 / 工站并排） */
.choice-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.choice-card {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 16px 18px;
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface-2);
  cursor: pointer;
  transition: border-color .12s, background .12s;
}
.choice-card input { position: absolute; opacity: 0; }
.choice-card strong { font-size: 14px; }
.choice-card span { color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.choice-card:hover { border-color: var(--border-strong); }
.choice-card.selected { border-color: var(--primary); background: var(--primary-soft); }
.choice-card:has(input:focus-visible) { box-shadow: var(--glow-primary); }
.simulator-toggle { padding: 14px 16px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface-2); }
.source-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 24px; padding-top: 18px; border-top: 1px solid var(--border); }
.source-block { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.source-block h3 { font-size: 13.5px; }

/* 合格与复测：两种状态并排，当前生效的高亮 */
.rule-toggle { flex: none; gap: 12px; }
.rule-toggle strong { font-size: 13px; }
.rule-states { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.rule-state { padding: 14px 18px 16px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface-2); opacity: .62; transition: opacity .12s, border-color .12s, background .12s; }
.rule-state h3 { font-size: 13.5px; margin-bottom: 8px; }
.rule-state ul { margin: 0; padding-left: 18px; color: var(--text-2); font-size: 12.5px; line-height: 1.75; }
.rule-state.active { opacity: 1; border-color: var(--primary); background: var(--primary-soft); }

/* 产品与工站：来源与同步时间一行，下面两张通栏表 */
.master-meta-line { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.master-meta { color: var(--text-3); font-size: 12px; }
.master-card { margin-bottom: 16px; }
.master-card .card-header { flex-wrap: wrap; }
.master-search { width: 220px; max-width: 100%; padding: 6px 9px; font-size: 12.5px; }
.master-filter { width: 170px; max-width: 100%; padding: 6px 9px; font-size: 12.5px; }
.master-table-wrap { max-height: 360px; overflow-y: auto; border-radius: 0 0 var(--radius-lg) var(--radius-lg); }
.source-tag { margin-left: 8px; padding: 1px 6px; border-radius: 4px; color: var(--text-2); background: var(--surface-3); font-size: 10.5px; font-weight: 600; vertical-align: 1px; }
.master-hint { color: var(--text-3); font-size: 12px; line-height: 1.7; }

/* 窄屏：全部单栏堆叠 */
@media (max-width: 1100px) {
  .report-layout, .source-grid, .choice-grid, .rule-states { grid-template-columns: 1fr; }
}
@media (max-width: 700px) {
  .field-row { grid-template-columns: 1fr; }
  .master-meta { overflow-wrap: anywhere; }
}
</style>
