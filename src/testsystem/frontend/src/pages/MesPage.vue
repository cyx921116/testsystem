<script setup lang="ts">
/** MES 配置页：报告上报接口与字段映射，以及主数据（产品/工站）的同步与本地维护。 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { formatTime, parseJsonField } from "../lib/format";
import type { MasterItem } from "../lib/types";
import { data, loadMasterData } from "../stores/data";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";

/** MES 数据集成页：主数据同步与维护、报告接口与字段映射、报文预览。工位策略在「系统设置」页。 */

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
});
const preview = ref("点击“保存并预览”查看实际发送的数据结构。预览不会调用 MES。");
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
  if (showToast) {
    const purged = saved.purged_simulator ?? 0;
    toast(purged > 0 ? `MES 配置已保存，已清掉 ${purged} 条模拟同步的数据` : "MES 配置已保存", "success");
  }
}

async function onSaveAll() {
  if (saving.value) return;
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
  products: { label: "产品", fields: [["code", "编号（产品型号）"], ["name", "名称"], ["spec", "规格（可选）"], ["description", "说明（可选）"]] as [string, string][] },
  stations: { label: "工站", fields: [["code", "编号"], ["name", "名称"], ["product_model", "所属产品（下拉选择）"], ["line", "产线（可选）"], ["station_type", "类型（可选）"]] as [string, string][] },
} as const;

type Entity = keyof typeof entityMeta;

const masterForms = reactive<Record<Entity, { values: Record<string, string>; editCode: string }>>({
  products: { values: {}, editCode: "" },
  stations: { values: {}, editCode: "" },
});
const masterSearch = reactive<Record<Entity, string>>({ products: "", stations: "" });

const syncMeta = computed(() => {
  const simulatorOff = data.master.mode === "simulator" && data.master.simulatorEnabled === false;
  const modeText = data.master.mode === "simulator" ? (simulatorOff ? "模拟器（模拟数据已关闭）" : "模拟器") : "HTTP 接口";
  const fmt = (value: string | null) => (value ? formatTime(value) : "未同步");
  return `来源：${modeText} · 产品 ${fmt(data.master.productsSync)} · 工站 ${fmt(data.master.stationsSync)}`;
});

function filteredItems(entity: Entity): MasterItem[] {
  const keyword = masterSearch[entity].trim().toLowerCase();
  const items = data.master[entity];
  if (!keyword) return items;
  return items.filter((item) =>
    item.code.toLowerCase().includes(keyword)
    || item.name.toLowerCase().includes(keyword)
    || (item.spec || "").toLowerCase().includes(keyword)
    || (item.line || "").toLowerCase().includes(keyword)
    || (item.station_type || "").toLowerCase().includes(keyword));
}

/** 从 MES 同步主数据（products/stations/both），完成后刷新主数据与流程列表。 */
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

/** 把本地行载入表单进入编辑模式（编号不可改）。 */
function editMasterItem(entity: Entity, item: MasterItem) {
  const values: Record<string, string> = {};
  entityMeta[entity].fields.forEach(([field]) => { values[field] = String((item as any)[field] || ""); });
  masterForms[entity].values = values;
  masterForms[entity].editCode = item.code;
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
    resetMasterForm(entity);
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
        <p>配置 HTTP 接口与字段映射；报告编号作为幂等键，避免重复上传。</p>
      </div>
      <button class="btn btn-primary" :disabled="saving" @click="onSaveAll">保存 MES 配置</button>
    </div>

    <!-- 主数据卡：产品/工站双栏，支持 MES 同步与本地维护 -->
    <article class="card master-card">
      <div class="card-header">
        <div><span class="eyebrow">MASTER DATA</span><h2>产品与工站主数据</h2></div>
        <div class="toolbar-actions">
          <span class="master-meta">{{ syncMeta }}</span>
          <button class="btn btn-small btn-secondary" @click="syncMaster('products')">同步产品</button>
          <button class="btn btn-small btn-secondary" @click="syncMaster('stations')">同步工站</button>
          <button class="btn btn-small btn-primary" @click="syncMaster('both')">全部同步</button>
        </div>
      </div>
      <div class="master-grid">
        <section v-for="entity in ['products', 'stations'] as Entity[]" :key="entity" class="master-panel">
          <div class="master-panel-head">
            <h3>{{ entityMeta[entity].label }}</h3>
            <input v-model="masterSearch[entity]" class="input master-search" :placeholder="`搜索${entityMeta[entity].label}…`" spellcheck="false">
            <span class="count-badge">{{ data.master[entity].length }}</span>
          </div>
          <div class="table-wrap master-table-wrap">
            <table class="data-table">
              <thead>
                <tr v-if="entity === 'products'"><th>编号（型号）</th><th>名称</th><th>规格</th><th>说明</th><th>来源</th><th>状态</th><th>操作</th></tr>
                <tr v-else><th>编号</th><th>名称</th><th>所属产品</th><th>产线</th><th>类型</th><th>来源</th><th>状态</th><th>操作</th></tr>
              </thead>
              <tbody>
                <tr v-for="item in filteredItems(entity)" :key="item.code">
                  <td><span class="sn-primary">{{ item.code }}</span></td>
                  <td>{{ item.name }}</td>
                  <td v-if="entity === 'products'">{{ item.spec || "—" }}</td>
                  <td v-if="entity === 'products'"><span class="sn-secondary">{{ item.description || "—" }}</span></td>
                  <template v-else>
                    <td>{{ item.product_model || "通用" }}</td>
                    <td>{{ item.line || "—" }}</td>
                    <td>{{ item.station_type || "—" }}</td>
                  </template>
                  <td>{{ item.source === "mes" ? "MES" : "本地" }}</td>
                  <td><span class="badge" :class="item.enabled ? 'badge-pass' : 'badge-fail'">{{ item.enabled ? "启用" : "停用" }}</span></td>
                  <td>
                    <div class="table-actions">
                      <button v-if="item.source === 'local'" class="btn btn-small btn-secondary" @click="editMasterItem(entity, item)">编辑</button>
                      <button class="btn btn-small btn-secondary" @click="toggleMasterItem(entity, item)">{{ item.enabled ? "停用" : "启用" }}</button>
                      <button v-if="item.source === 'local'" class="btn btn-small btn-ghost danger-text" @click="deleteMasterItem(entity, item)">删除</button>
                    </div>
                  </td>
                </tr>
                <tr v-if="!filteredItems(entity).length">
                  <td :colspan="entity === 'products' ? 7 : 8" class="empty-row">暂无数据，点击右上角“同步”从 MES 拉取，或在下方添加本地数据</td>
                </tr>
              </tbody>
            </table>
          </div>
          <form class="master-form" @submit.prevent="submitMasterForm(entity)">
            <template v-for="[field, label] in entityMeta[entity].fields" :key="entity + field">
              <select
                v-if="entity === 'stations' && field === 'product_model'"
                v-model="masterForms[entity].values[field]"
                :aria-label="label"
              >
                <option value="">通用（不绑定产品）</option>
                <option v-for="model in masterProductOptions" :key="model.code" :value="model.code">{{ model.code }} · {{ model.name }}</option>
              </select>
              <input
                v-else
                v-model="masterForms[entity].values[field]"
                :placeholder="label"
                :disabled="field === 'code' && !!masterForms[entity].editCode"
                :required="field === 'code' || field === 'name'"
              >
            </template>
            <button class="btn btn-small btn-secondary" type="submit">{{ masterForms[entity].editCode ? `保存${entityMeta[entity].label}` : `添加本地${entityMeta[entity].label}` }}</button>
            <button v-if="masterForms[entity].editCode" class="btn btn-small btn-ghost" type="button" @click="resetMasterForm(entity)">取消编辑</button>
          </form>
        </section>
      </div>
      <p class="master-hint">「同步」从 MES 拉取产品与工站（模拟器模式使用内置示例数据，可在下方「主数据接口」里关闭模拟数据）；本地添加的数据不受同步影响，同编号时以 MES 为准。</p>
    </article>

    <!-- 下区：左接口配置（宽），右主数据接口/报文预览（纵向堆叠） -->
    <div class="mes-layout">
      <article class="card config-card">
        <div class="card-header"><div><span class="eyebrow">HTTP ENDPOINT</span><h2>接口配置</h2></div></div>
        <div class="config-grid card-body">
          <div class="field span-2"><label for="mes-endpoint">报告接收地址</label><input id="mes-endpoint" v-model="form.endpoint" placeholder="https://mes.example.com/api/test-reports"></div>
          <div class="field">
            <label for="mes-method">请求方法</label>
            <select id="mes-method" v-model="form.method"><option>POST</option><option>PUT</option><option>PATCH</option></select>
          </div>
          <div class="field"><label for="mes-timeout">超时时间（秒）</label><input id="mes-timeout" v-model="form.timeout" type="number" min="1" max="120"></div>
          <div class="field span-2"><label for="mes-headers">请求头（JSON）</label><textarea id="mes-headers" v-model="form.headers" class="code-input" rows="4" spellcheck="false" /></div>
          <div class="field span-2"><label for="mes-idempotency">幂等请求头名称</label><input id="mes-idempotency" v-model="form.idempotency" placeholder="Idempotency-Key"></div>
          <div class="field span-2">
            <label for="mes-payload-mode">报文模式</label>
            <select id="mes-payload-mode" v-model="form.payloadMode">
              <option value="mapped">字段映射（使用下方模板）</option>
              <option value="full">完整报告（直接发送标准报告）</option>
            </select>
          </div>
          <div class="field span-2">
            <label for="mes-mapping">字段映射模板（JSON）</label>
            <textarea id="mes-mapping" v-model="form.mapping" class="code-input mapping-input" rows="12" spellcheck="false" />
            <small>支持 ${report_no}、${sn}、${status}、${items}、${report} 等占位符；单独使用占位符可保留原始数据类型。</small>
          </div>
        </div>
      </article>

      <div class="stacked-cards">
        <article class="card config-card">
          <div class="card-header"><div><span class="eyebrow">MASTER DATA SOURCE</span><h2>主数据接口</h2></div></div>
          <div class="config-grid single card-body">
            <div class="field">
              <label for="mes-master-mode">数据来源</label>
              <select id="mes-master-mode" v-model="form.masterMode">
                <option value="simulator">模拟器（内置示例数据）</option>
                <option value="http">HTTP 接口</option>
              </select>
            </div>
            <label class="toggle-row">
              <span><strong>模拟数据</strong><small>关闭后「模拟器」来源不能再同步，保存时会清掉模拟器同步来的产品 / 工站（本地添加的、HTTP 同步的数据不受影响）；重新打开后点「同步」即可灌回演示数据</small></span>
              <input v-model="form.simulatorEnabled" type="checkbox"><i />
            </label>
            <div class="field"><label for="mes-master-products-url">产品查询地址</label><input id="mes-master-products-url" v-model="form.productsUrl" placeholder="https://mes.example.com/api/products"></div>
            <div class="field"><label for="mes-master-products-path">产品列表路径</label><input id="mes-master-products-path" v-model="form.productsPath" class="mono" placeholder="data.list"></div>
            <div class="field">
              <label for="mes-master-products-map">产品字段映射（JSON）</label>
              <textarea id="mes-master-products-map" v-model="form.productsMap" class="code-input" rows="3" spellcheck="false" />
              <small>把 MES 返回的字段映射到 编号/名称/规格，例如 {"code": "itemCode", "name": "itemName"}</small>
            </div>
            <div class="field"><label for="mes-master-stations-url">工站查询地址</label><input id="mes-master-stations-url" v-model="form.stationsUrl" placeholder="https://mes.example.com/api/stations"></div>
            <div class="field"><label for="mes-master-stations-path">工站列表路径</label><input id="mes-master-stations-path" v-model="form.stationsPath" class="mono" placeholder="data.list"></div>
            <div class="field">
              <label for="mes-master-stations-map">工站字段映射（JSON）</label>
              <textarea id="mes-master-stations-map" v-model="form.stationsMap" class="code-input" rows="3" spellcheck="false" />
              <small>把 MES 返回的字段映射到 编号/名称/产线/类型，例如 {"code": "stationCode", "name": "stationName"}</small>
            </div>
            <small>HTTP 模式下地址、列表路径和字段映射必填；模拟器模式无需填写。查询方法默认 GET，可在完整 MES 配置 JSON 中调整。</small>
          </div>
        </article>

        <article class="card config-card">
          <div class="card-header">
            <div><span class="eyebrow">PAYLOAD PREVIEW</span><h2>报文预览</h2></div>
            <button class="btn btn-small btn-secondary" @click="previewMes">保存并预览</button>
          </div>
          <div class="card-body"><pre class="json-preview">{{ preview }}</pre></div>
        </article>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 主数据卡：产品/工站双栏并排，中间竖线分隔 */
.master-card { margin-bottom: 16px; }
.master-meta { color: var(--text-3); font-size: 11.5px; }
.master-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0; }
.master-panel { min-width: 0; padding: 12px 18px 14px; }
.master-panel + .master-panel { border-left: 1px solid var(--border); }
.master-panel-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.master-panel-head h3 { font-size: 13.5px; }
.master-search { flex: 1; max-width: 200px; padding: 6px 9px; font-size: 12px; }
.master-table-wrap { max-height: 300px; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); }

/* 本地数据维护表单：跟随表格底部 */
.master-form { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
/* input 与 select（工站「所属产品」下拉）统一深色主题样式 */
.master-form input, .master-form select {
  flex: 1; min-width: 100px; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 7px;
  background: var(--input-bg); color: var(--text); font-size: 12.5px;
}
.master-form select { padding-right: 26px; }
.master-form select option { background: var(--surface-2); color: var(--text); }
.master-form input:disabled, .master-form select:disabled { background: var(--surface-3); color: var(--text-3); }
.master-hint { padding: 0 18px 14px; color: var(--text-3); font-size: 11.5px; }

/* 下区双栏：左接口配置，右两张卡纵向堆叠 */
.mes-layout { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(320px, 1fr); gap: 16px; align-items: start; }
.stacked-cards { display: flex; flex-direction: column; gap: 16px; }
.mapping-input { min-height: 220px; }

/* 窄屏：全部单栏堆叠 */
@media (max-width: 1100px) {
  .mes-layout, .master-grid { grid-template-columns: 1fr; }
  .master-panel + .master-panel { border-left: 0; border-top: 1px solid var(--border); }
}
</style>
