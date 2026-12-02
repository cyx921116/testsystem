<script setup lang="ts">
/** MES 配置页：上报参数与字段映射、工位策略，以及主数据（产品/工位）的同步与本地维护。 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { formatTime, parseJsonField } from "../lib/format";
import type { MasterItem } from "../lib/types";
import { data, loadMasterData, loadStationSettings } from "../stores/data";
import { toast } from "../stores/toast";

/** MES 数据集成页：主数据同步与维护、报告接口与字段映射、工位策略、报文预览。 */

// ---------- MES 配置与工位策略表单 ----------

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
  productsUrl: "",
  productsPath: "",
  productsMap: "{}",
  stationsUrl: "",
  stationsPath: "",
  stationsMap: "{}",
});
const settingsForm = reactive({
  station: "",
  operator: "",
  snPattern: "",
  maxRetests: 3,
  autoUpload: false,
});
const preview = ref("点击“保存并预览”查看实际发送的数据结构。预览不会调用 MES。");
const saving = ref(false);

async function loadMesSettings() {
  try {
    const [config] = await Promise.all([api<Record<string, any>>("/api/mes/config"), loadStationSettings()]);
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
    form.productsUrl = master.products?.url || "";
    form.productsPath = master.products?.items_path || "";
    form.productsMap = JSON.stringify(master.products?.field_map || {}, null, 2);
    form.stationsUrl = master.stations?.url || "";
    form.stationsPath = master.stations?.items_path || "";
    form.stationsMap = JSON.stringify(master.stations?.field_map || {}, null, 2);
    const settings = data.settings!;
    settingsForm.station = settings.station_id || "";
    settingsForm.operator = settings.operator || "";
    settingsForm.snPattern = settings.sn_pattern || "";
    settingsForm.maxRetests = settings.max_retests ?? 3;
    settingsForm.autoUpload = Boolean(settings.auto_upload);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 保存 MES 配置与工位策略（保留未在表单暴露的配置键）。 */
async function saveMesSettings(showToast = true) {
  const headers = parseJsonField(form.headers, "请求头");
  const mapping = parseJsonField(form.mapping, "字段映射");
  const previousMaster = mesConfig.value.master_data || {};
  const config = {
    ...mesConfig.value,
    endpoint: form.endpoint.trim(),
    method: form.method,
    timeout_seconds: Number(form.timeout),
    headers,
    idempotency_header: form.idempotency.trim(),
    payload_mode: form.payloadMode,
    payload_mapping: mapping,
    master_data: {
      mode: form.masterMode,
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
  const settings = {
    station_id: settingsForm.station.trim(),
    operator: settingsForm.operator.trim(),
    sn_pattern: settingsForm.snPattern.trim(),
    max_retests: Math.max(0, Math.min(20, Math.trunc(Number(settingsForm.maxRetests) || 0))),
    auto_upload: settingsForm.autoUpload,
  };
  const [savedConfig, savedSettings] = await Promise.all([
    api<Record<string, any>>("/api/mes/config", { method: "PUT", body: { config } }),
    api("/api/settings", { method: "PUT", body: settings }),
  ]);
  mesConfig.value = savedConfig;
  data.settings = savedSettings as any;
  if (showToast) toast("MES 与工位配置已保存", "success");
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

const entityMeta = {
  products: { label: "产品", fields: [["code", "编号"], ["name", "名称"], ["spec", "规格（可选）"]] as [string, string][] },
  stations: { label: "工站", fields: [["code", "编号"], ["name", "名称"], ["line", "产线（可选）"], ["station_type", "类型（可选）"]] as [string, string][] },
} as const;

type Entity = keyof typeof entityMeta;

const masterForms = reactive<Record<Entity, { values: Record<string, string>; editCode: string }>>({
  products: { values: {}, editCode: "" },
  stations: { values: {}, editCode: "" },
});
const masterSearch = reactive<Record<Entity, string>>({ products: "", stations: "" });

const syncMeta = computed(() => {
  const modeText = data.master.mode === "simulator" ? "模拟器" : "HTTP 接口";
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
  if (!window.confirm(`确认删除本地${entityMeta[entity].label} ${item.code}？`)) return;
  try {
    await api(`/api/mes/${entity}/${encodeURIComponent(item.code)}`, { method: "DELETE" });
    toast(`本地${entityMeta[entity].label}已删除`, "success");
    await loadMasterData();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 工位策略的工位编号候选：启用工站 + 当前值兜底。 */
const stationOptions = computed(() => {
  const enabled = data.master.stations.filter((item) => item.enabled);
  const options = [{ value: "", label: "请选择工站" }];
  options.push(...enabled.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  const current = settingsForm.station;
  if (current && !enabled.some((item) => item.code === current)) {
    const known = data.master.stations.find((item) => item.code === current);
    options.push({ value: current, label: `${current} · ${known ? "已停用" : "不在主数据"}` });
  }
  return options;
});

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
      <button class="btn btn-primary" :disabled="saving" @click="onSaveAll">保存全部配置</button>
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
                <tr v-if="entity === 'products'"><th>编号</th><th>名称</th><th>规格</th><th>来源</th><th>状态</th><th>操作</th></tr>
                <tr v-else><th>编号</th><th>名称</th><th>产线</th><th>类型</th><th>来源</th><th>状态</th><th>操作</th></tr>
              </thead>
              <tbody>
                <tr v-for="item in filteredItems(entity)" :key="item.code">
                  <td><span class="sn-primary">{{ item.code }}</span></td>
                  <td>{{ item.name }}</td>
                  <td v-if="entity === 'products'">{{ item.spec || "—" }}</td>
                  <template v-else>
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
                  <td :colspan="entity === 'products' ? 6 : 7" class="empty-row">暂无数据，点击右上角“同步”从 MES 拉取，或在下方添加本地数据</td>
                </tr>
              </tbody>
            </table>
          </div>
          <form class="master-form" @submit.prevent="submitMasterForm(entity)">
            <input
              v-for="[field, label] in entityMeta[entity].fields"
              :key="field"
              v-model="masterForms[entity].values[field]"
              :placeholder="label"
              :disabled="field === 'code' && !!masterForms[entity].editCode"
              :required="field === 'code' || field === 'name'"
            >
            <button class="btn btn-small btn-primary" type="submit">{{ masterForms[entity].editCode ? `保存${entityMeta[entity].label}` : `添加本地${entityMeta[entity].label}` }}</button>
            <button v-if="masterForms[entity].editCode" class="btn btn-small btn-ghost" type="button" @click="resetMasterForm(entity)">取消编辑</button>
          </form>
        </section>
      </div>
      <p class="master-hint">「同步」从 MES 拉取产品与工站（模拟器模式使用内置示例数据）；本地添加的数据不受同步影响，同编号时以 MES 为准。</p>
    </article>

    <!-- 下区：左接口配置（宽），右主数据接口/工位策略/报文预览（纵向堆叠） -->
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
          <div class="card-header"><div><span class="eyebrow">STATION POLICY</span><h2>工位策略</h2></div></div>
          <div class="config-grid single card-body">
            <div class="field">
              <label for="setting-station">工位编号</label>
              <select id="setting-station" v-model="settingsForm.station">
                <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <small>候选来自工站主数据，点“同步工站”后更新</small>
            </div>
            <div class="field"><label for="setting-operator">默认操作员</label><input id="setting-operator" v-model="settingsForm.operator"></div>
            <div class="field"><label for="setting-sn-pattern">SN 正则校验规则</label><input id="setting-sn-pattern" v-model="settingsForm.snPattern" class="mono"></div>
            <div class="field">
              <label for="setting-max-retests">失败复测次数上限（0-20）</label>
              <input id="setting-max-retests" v-model="settingsForm.maxRetests" type="number" min="0" max="20" step="1">
              <small>测试失败的 SN 允许复测的次数；0 表示失败后禁止复测，已合格的 SN 始终禁止重复测试</small>
            </div>
            <label class="toggle-row">
              <span><strong>报告完成后自动上传 MES</strong><small>失败时保留报告，可在报告中心重试</small></span>
              <input v-model="settingsForm.autoUpload" type="checkbox"><i />
            </label>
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
.master-form input { flex: 1; min-width: 100px; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12.5px; }
.master-form input:disabled { background: var(--surface-3); color: var(--text-3); }
.master-hint { padding: 0 18px 14px; color: var(--text-3); font-size: 11.5px; }

/* 下区双栏：左接口配置，右三张卡纵向堆叠 */
.mes-layout { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(320px, 1fr); gap: 16px; align-items: start; }
.stacked-cards { display: flex; flex-direction: column; gap: 16px; }
.mapping-input { min-height: 220px; }

/* 窄屏：全部单栏堆叠 */
@media (max-width: 1100px) {
  .mes-layout, .master-grid { grid-template-columns: 1fr; }
  .master-panel + .master-panel { border-left: 0; border-top: 1px solid var(--border); }
}
</style>
