<script setup lang="ts">
/** 流程编排页：测试流程的创建与编辑（画布/步骤列表双模式）、编译校验与版本发布。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { clone, parseJsonField } from "../lib/format";
import type { MasterItem, ScriptInfo } from "../lib/types";
import { createNode, insertStep } from "../flow/model";
import FlowEditor from "../flow/FlowEditor.vue";
import StepListEditor from "../flow/StepListEditor.vue";
import DebugModal from "../components/DebugModal.vue";
import { data, loadFirmware, loadMasterData, loadScripts } from "../stores/data";
import { toast } from "../stores/toast";

/**
 * 流程编排页：左侧流程库（按产品分组，可搜索/折叠），右侧草稿编辑器
 * （图形画布 / 步骤列表 / 高级 JSON 三种模式共享同一份草稿，保存时后端编译固化版本）。
 */

const draft = ref<any>(null);
const draftId = ref<number | null>(null);
const draftVersion = ref<number | null>(null);
const mode = ref<"visual" | "list" | "json">("visual");
const validation = ref<{ valid: boolean; message?: string; errors?: string[] } | null>(null);
const jsonText = ref("");
const librarySearch = ref("");
const statusFilter = ref<"all" | "enabled" | "disabled">("all");
const debugOpen = ref(false);
const saving = ref(false);

// ---------- 未保存更改跟踪 ----------
// savedSnapshot 为最后一次“打开/新建/保存”时的草稿快照，用于脏标记与切换守卫
const savedSnapshot = ref("");
const isDirty = computed(() => !!draft.value && JSON.stringify(draft.value) !== savedSnapshot.value);

function takeSnapshot() {
  savedSnapshot.value = JSON.stringify(draft.value);
}

/** 有未保存更改时先确认；返回是否可以继续切换/新建。 */
function confirmDiscard(): boolean {
  return !isDirty.value || window.confirm("当前流程有未保存的更改，继续操作将丢失这些更改。是否继续？");
}

// ---------- 流程库（按产品分组 + 搜索 + 折叠） ----------

interface ScriptGroup {
  code: string;
  name: string;
  scripts: ScriptInfo[];
}

const groups = computed<ScriptGroup[]>(() => {
  const byProduct = new Map<string, ScriptInfo[]>();
  data.scripts.forEach((script) => {
    const key = script.product_model || "";
    if (!byProduct.has(key)) byProduct.set(key, []);
    byProduct.get(key)!.push(script);
  });
  const result: ScriptGroup[] = data.master.products
    .filter((item) => item.enabled)
    .map((item) => {
      const scripts = byProduct.get(item.code) || [];
      byProduct.delete(item.code);
      return { code: item.code, name: item.name, scripts };
    });
  const masterLoaded = data.master.products.length > 0;
  byProduct.forEach((scripts, code) => {
    const known = data.master.products.find((item) => item.code === code);
    result.push({ code, name: known ? `${known.name}（已停用）` : (masterLoaded ? "不在主数据" : ""), scripts });
  });
  return result;
});

/** 搜索 + 状态筛选：匹配产品编号/名称时保留整组；否则按流程名/工站过滤组内流程。 */
const filteredGroups = computed<ScriptGroup[]>(() => {
  const keyword = librarySearch.value.trim().toLowerCase();
  const byStatus = (scripts: ScriptInfo[]) => scripts.filter((script) =>
    statusFilter.value === "all" || (statusFilter.value === "enabled") === script.enabled);
  if (!keyword) {
    return groups.value
      .map((group) => ({ ...group, scripts: byStatus(group.scripts) }))
      .filter((group) => statusFilter.value === "all" || group.scripts.length);
  }
  return groups.value
    .map((group) => {
      const matched = group.code.toLowerCase().includes(keyword) || group.name.toLowerCase().includes(keyword);
      const scripts = byStatus(matched ? group.scripts : group.scripts.filter((script) =>
        script.name.toLowerCase().includes(keyword) || (script.station_code || "").toLowerCase().includes(keyword)));
      return { ...group, scripts };
    })
    .filter((group) => group.scripts.length || (statusFilter.value === "all" && (group.code.toLowerCase().includes(keyword) || group.name.toLowerCase().includes(keyword))));
});

/** 展开的组：默认只展开当前草稿所在组；搜索时全部展开。 */
const expandedGroups = ref<Set<string>>(new Set());

function isExpanded(group: ScriptGroup): boolean {
  if (librarySearch.value.trim()) return true;
  return expandedGroups.value.has(group.code);
}

function toggleGroup(group: ScriptGroup) {
  const next = new Set(expandedGroups.value);
  if (next.has(group.code)) next.delete(group.code);
  else next.add(group.code);
  expandedGroups.value = next;
}

function expandDraftGroup() {
  if (!draft.value) return;
  const code = draft.value.product_model || "";
  if (!expandedGroups.value.has(code)) {
    expandedGroups.value = new Set([...expandedGroups.value, code]);
  }
}

watch(draftId, expandDraftGroup);

// ---------- 草稿打开/新建/复制/启停 ----------

function openScript(scriptId: number) {
  if (scriptId === draftId.value) return;
  if (!confirmDiscard()) return;
  const script = data.scripts.find((item) => item.id === scriptId);
  if (!script) return;
  draftId.value = script.id;
  draftVersion.value = script.version;
  draft.value = clone(script.definition);
  validation.value = null;
  syncJsonText();
  takeSnapshot();
}

/** 把当前草稿写入 JSON 文本框：切换/新建/复制/保存流程时同步，避免 JSON 模式下“应用”的是上一份流程。 */
function syncJsonText() {
  jsonText.value = draft.value ? JSON.stringify(draft.value, null, 2) : "";
}

function newScriptDraft(productCode = ""): any {
  const firstProduct = data.master.products.find((item) => item.enabled);
  return {
    schema_version: 1,
    name: "新产品测试流程",
    product_model: productCode || (firstProduct ? firstProduct.code : ""),
    station_code: "",
    variables: {},
    steps: [createNode("test")],
  };
}

function createNewScript(productCode = "") {
  if (!confirmDiscard()) return;
  draftId.value = null;
  draftVersion.value = null;
  draft.value = newScriptDraft(productCode);
  validation.value = null;
  syncJsonText();
  takeSnapshot();
}

/** 复制流程为新草稿（未保存状态，保存后成为独立流程）。 */
function duplicateScript(script: ScriptInfo) {
  if (!confirmDiscard()) return;
  draftId.value = null;
  draftVersion.value = null;
  draft.value = clone(script.definition);
  draft.value.name = `${script.name}（副本）`;
  validation.value = null;
  syncJsonText();
  savedSnapshot.value = ""; // 副本尚未落库，立即视为未保存更改
  toast("已复制为新草稿，保存后生效", "success");
}

/** 停用/重新启用流程：停用后执行台不再索引；启用走保存通道（版本 +1）。 */
async function toggleScriptEnabled(script: ScriptInfo) {
  try {
    if (script.enabled) {
      await api(`/api/scripts/${script.id}`, { method: "DELETE" });
      toast(`流程「${script.name}」已停用，历史报告保留快照`, "success");
    } else {
      const saved = await api<ScriptInfo>(`/api/scripts/${script.id}`, { method: "PUT", body: { definition: script.definition } });
      if (draftId.value === script.id) draftVersion.value = saved.version;
      toast(`流程「${script.name}」已重新启用（v${saved.version}）`, "success");
    }
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 元信息字段 ----------

function onMetaInput(key: string, event: Event) {
  const value = (event.target as HTMLInputElement).value;
  if (key === "max_retests") {
    if (value === "") delete draft.value.max_retests;
    else draft.value.max_retests = Number(value);
    return;
  }
  draft.value[key] = value;
}

/** 主数据下拉选项：启用行 + 当前值兜底（已停用/不在主数据时保留并标注）。 */
function masterOptions(items: MasterItem[], currentValue: string, placeholder: string) {
  const enabled = items.filter((item) => item.enabled);
  const options = [{ value: "", label: placeholder }];
  options.push(...enabled.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  if (currentValue && !enabled.some((item) => item.code === currentValue)) {
    const known = items.find((item) => item.code === currentValue);
    options.push({ value: currentValue, label: `${currentValue} · ${known ? "已停用" : "不在主数据"}` });
  }
  return options;
}

const productOptions = computed(() => masterOptions(
  data.master.products,
  draft.value?.product_model || "",
  data.master.products.some((item) => item.enabled) ? "请选择产品" : "暂无产品，请先在 MES 页同步或添加",
));
const stationOptions = computed(() => masterOptions(data.master.stations, draft.value?.station_code || "", "不限工站"));

// ---------- 校验 / 保存 / JSON ----------

/** 编译校验草稿并展示结果；返回是否通过。 */
async function validateScript(showSuccess = true): Promise<boolean> {
  try {
    const result = await api<{ valid: boolean; message?: string; errors?: string[] }>("/api/scripts/validate", {
      method: "POST",
      body: { definition: draft.value },
    });
    validation.value = result;
    if (showSuccess && result.valid) toast("脚本编译校验通过", "success");
    return result.valid;
  } catch (error) {
    validation.value = { valid: false, errors: [(error as Error).message] };
    return false;
  }
}

/** 保存流程：先编译校验，再按 draftId 决定新建/更新；保存后刷新版本与列表。 */
async function saveScript() {
  if (saving.value) return;
  saving.value = true;
  try {
    const submitted = JSON.stringify(draft.value);
    if (!await validateScript(false)) { toast("请先修正脚本校验错误", "error"); return; }
    const isNew = !draftId.value;
    const saved = await api<ScriptInfo>(isNew ? "/api/scripts" : `/api/scripts/${draftId.value}`, {
      method: isNew ? "POST" : "PUT",
      body: { definition: JSON.parse(submitted) },
    });
    draftId.value = saved.id;
    draftVersion.value = saved.version;
    if (JSON.stringify(draft.value) === submitted) {
      // 保存往返期间草稿没有被继续编辑：用服务端规范化结果覆盖并清除脏标记
      draft.value = clone(saved.definition);
      syncJsonText();
      takeSnapshot();
      toast(`流程已保存为 v${saved.version}`, "success");
    } else {
      // 保存期间画布/列表仍有新编辑：保留当前草稿（仍为未保存状态），不被服务端结果覆盖
      toast(`已保存提交时的内容（v${saved.version}）；保存期间的新编辑尚未保存，请再次保存`, "error");
    }
    await loadScripts();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

function addStep() {
  const index = (draft.value?.steps || []).length;
  draft.value = insertStep(draft.value, createNode("test"), index);
}

watch(mode, (next) => {
  if (next === "json") syncJsonText();
});

function applyJson() {
  try {
    const parsed = parseJsonField(jsonText.value, "流程");
    if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") throw new Error("流程根节点必须是 JSON 对象");
    parsed.steps ||= [];
    draft.value = parsed;
    toast("JSON 已应用，请执行编译校验", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 单步调试 ----------

function openDebug() {
  if (!draft.value) return toast("请先从流程库打开一个流程", "error");
  if (!draftId.value) return toast("请先保存流程，再开始调试", "error");
  if (Number(draft.value.schema_version || 1) !== 1) return toast("单步调试暂仅支持步骤式（v1）流程", "error");
  debugOpen.value = true;
}

onMounted(async () => {
  window.addEventListener("keydown", onSaveShortcut);
  await Promise.all([loadMasterData(), loadFirmware(), loadScripts().catch((error) => toast((error as Error).message, "error"))]);
  if (!draft.value && data.scripts.length) openScript(data.scripts[0].id);
  if (!draft.value) {
    draft.value = newScriptDraft();
    takeSnapshot();
  }
  expandDraftGroup();
});
onUnmounted(() => window.removeEventListener("keydown", onSaveShortcut));

/** Ctrl/Cmd+S 快捷保存（编辑器内任意焦点生效）。 */
function onSaveShortcut(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
    event.preventDefault();
    if (draft.value) saveScript();
  }
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>低代码测试流程</h2>
        <p>通过测试项和动作组合逻辑，保存时由后端编译校验并固化版本。</p>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-ghost" @click="createNewScript()">新建流程</button>
        <button class="btn btn-secondary" @click="validateScript()">编译校验</button>
        <button class="btn btn-secondary" @click="openDebug">单步调试</button>
        <button class="btn btn-primary" :class="{ 'btn-attention': isDirty }" :disabled="saving" @click="saveScript">
          保存新版本<kbd>Ctrl S</kbd>
        </button>
      </div>
    </div>

    <div class="script-layout">
      <!-- 流程库：按产品分组，支持搜索/状态筛选/折叠，点击载入草稿 -->
      <aside class="card script-list-card">
        <div class="card-header">
          <h3>流程库</h3>
          <span class="count-badge">{{ data.scripts.length }}</span>
        </div>
        <div class="library-search">
          <input v-model="librarySearch" class="input" placeholder="搜索产品 / 流程 / 工站…" spellcheck="false">
          <div class="library-filter">
            <button
              v-for="option in [['all', '全部'], ['enabled', '启用'], ['disabled', '停用']] as const"
              :key="option[0]"
              :class="{ active: statusFilter === option[0] }"
              @click="statusFilter = option[0]"
            >{{ option[1] }}</button>
          </div>
        </div>
        <div class="script-list">
          <div v-for="group in filteredGroups" :key="group.code" class="script-group">
            <button type="button" class="script-group-summary" @click="toggleGroup(group)">
              <span class="script-group-chevron" :class="{ open: isExpanded(group) }">▸</span>
              <span class="script-group-code">{{ group.code || "未关联产品" }}</span>
              <small v-if="group.name">{{ group.name }}</small>
              <span class="count-badge">{{ group.scripts.length }}</span>
              <span class="script-group-add" title="为该产品新建流程" @click.stop="createNewScript(group.code)">+ 新建</span>
            </button>
            <div v-show="isExpanded(group)" class="script-group-items">
              <div
                v-for="script in group.scripts"
                :key="script.id"
                class="script-list-item"
                :class="{ active: script.id === draftId, disabled: !script.enabled }"
                @click="openScript(script.id)"
              >
                <div class="script-item-main">
                  <strong>{{ script.name }}</strong>
                  <span>{{ script.station_code || "不限工站" }} · {{ script.definition.steps.length }} 个测试项</span>
                  <small>VERSION {{ script.version }}{{ script.enabled ? "" : " · 已停用" }}</small>
                </div>
                <div class="script-item-actions">
                  <button title="复制为新流程草稿" @click.stop="duplicateScript(script)">复制</button>
                  <button
                    :title="script.enabled ? '停用后执行台不再索引，历史报告保留' : '重新启用（保存通道，版本 +1）'"
                    @click.stop="toggleScriptEnabled(script)"
                  >{{ script.enabled ? "停用" : "启用" }}</button>
                </div>
              </div>
              <div v-if="!group.scripts.length" class="script-group-empty">该产品暂无流程</div>
            </div>
          </div>
          <div v-if="!filteredGroups.length" class="empty-row">暂无流程，请新建</div>
        </div>
      </aside>

      <!-- 草稿编辑器：元信息 + 图形画布/步骤列表/JSON 三种编辑模式 -->
      <article class="card script-editor-card">
        <template v-if="draft">
          <div class="editor-meta">
            <div class="field span-2"><label for="draft-name">流程名称</label><input id="draft-name" :value="draft.name || ''" @input="onMetaInput('name', $event)"></div>
            <div class="field">
              <label for="draft-model">产品型号</label>
              <select id="draft-model" :value="draft.product_model || ''" @change="onMetaInput('product_model', $event)">
                <option v-for="option in productOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
            </div>
            <div class="field">
              <label for="draft-station">绑定工站</label>
              <select id="draft-station" :value="draft.station_code || ''" @change="onMetaInput('station_code', $event)">
                <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
            </div>
            <div class="field"><label for="draft-retests">失败复测次数</label><input id="draft-retests" type="number" min="0" max="20" step="1" placeholder="跟随工位策略" :value="draft.max_retests ?? ''" @input="onMetaInput('max_retests', $event)"></div>
            <div class="version-box" :class="{ dirty: isDirty }">
              <span>已保存版本</span>
              <strong>{{ draftVersion ? `v${draftVersion}` : "未保存" }}</strong>
              <em v-if="isDirty">● 未保存更改</em>
            </div>
          </div>

          <div class="editor-section-heading">
            <div>
              <h3>测试步骤</h3>
              <p>拖动画布节点组合逻辑，或切换为步骤列表；保存时统一编译。</p>
            </div>
            <div class="editor-heading-actions">
              <div class="editor-mode-switch">
                <button :class="{ active: mode === 'visual' }" @click="mode = 'visual'">图形画布</button>
                <button :class="{ active: mode === 'list' }" @click="mode = 'list'">步骤列表</button>
                <button :class="{ active: mode === 'json' }" @click="mode = 'json'">JSON</button>
              </div>
              <button v-if="mode === 'list'" class="btn btn-small btn-secondary" @click="addStep">+ 添加测试项</button>
            </div>
          </div>

          <div v-if="validation" class="validation-area">
            <div v-if="validation.valid" class="validation success">{{ validation.message }}，脚本可保存并由后端执行。</div>
            <div v-else class="validation error">
              <strong>脚本校验未通过</strong>
              <ul><li v-for="(error, index) in validation.errors || []" :key="index">{{ error }}</li></ul>
            </div>
          </div>

          <div v-show="mode === 'visual'" class="react-flow-editor">
            <FlowEditor v-model:definition="draft" />
          </div>
          <StepListEditor v-if="mode === 'list'" :draft="draft" @change="(next) => (draft = next)" />
          <div v-if="mode === 'json'" class="json-editor">
            <textarea v-model="jsonText" spellcheck="false" class="code-input" />
            <div class="form-actions">
              <button class="btn btn-secondary" @click="applyJson">应用 JSON</button>
              <span class="json-hint">画布与列表最终都生成同一份 JSON；应用后请执行编译校验。</span>
            </div>
          </div>
        </template>
        <div v-else class="empty-row" style="padding: 60px 0">正在加载流程…</div>
      </article>
    </div>

    <DebugModal :open="debugOpen" :draft-id="draftId" :draft="draft" @close="debugOpen = false" />
  </div>
</template>

<style scoped>
/* 双栏布局：左侧流程库（sticky 跟随）+ 右侧草稿编辑器 */
.script-layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); gap: 16px; align-items: start; }
.script-list-card { position: sticky; top: calc(var(--topbar-h) + 16px); max-height: calc(100vh - var(--topbar-h) - 40px); display: flex; flex-direction: column; }

/* 流程库搜索框与状态筛选胶囊组 */
.library-search { padding: 10px 12px; border-bottom: 1px solid var(--border); }
.library-filter { display: flex; gap: 4px; margin-top: 8px; padding: 3px; background: var(--surface-3); border-radius: 8px; }
.library-filter button { flex: 1; padding: 4px 0; border-radius: 6px; color: var(--text-2); font-size: 11.5px; transition: background .12s, color .12s; }
.library-filter button.active { background: var(--surface); color: var(--primary-strong); font-weight: 700; box-shadow: var(--shadow); }

/* 流程分组：产品为单位可折叠，hover 露出“+ 新建”入口 */
.script-list { flex: 1; overflow-y: auto; padding: 8px; }
.script-group { margin-bottom: 4px; }
.script-group-summary {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  padding: 8px 9px;
  border-radius: 8px;
  text-align: left;
  font-size: 13px;
}
.script-group-summary:hover { background: var(--surface-2); }
.script-group-chevron { color: var(--text-3); font-size: 11px; transition: transform .12s; }
.script-group-chevron.open { transform: rotate(90deg); }
.script-group-code { font-weight: 700; font-family: var(--mono); font-size: 12.5px; }
.script-group-summary small { flex: 1; color: var(--text-3); font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.script-group-add { padding: 2px 7px; border-radius: 5px; color: var(--primary); font-size: 11.5px; visibility: hidden; }
.script-group-summary:hover .script-group-add { visibility: visible; }
.script-group-add:hover { background: var(--primary-soft); }

/* 流程条目：选中项渐变高亮；操作按钮 hover 才显示 */
.script-group-items { padding: 2px 0 6px 18px; }
.script-list-item {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  width: 100%;
  margin-bottom: 4px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--input-bg);
  cursor: pointer;
  transition: border-color .15s, background .15s;
}
.script-list-item:hover { border-color: var(--primary); }
/* 选中流程：金→橙渐变底高亮（令牌驱动） */
.script-list-item.active { border-color: var(--primary-border); background: linear-gradient(90deg, color-mix(in srgb, var(--primary) 14%, transparent), color-mix(in srgb, var(--accent) 7%, transparent)); }
.script-list-item.disabled { opacity: .6; }
.script-item-main { flex: 1; min-width: 0; }
.script-item-main strong { display: block; font-size: 12.5px; }
.script-item-main span { display: block; margin-top: 2px; color: var(--text-2); font-size: 11.5px; }
.script-item-main small { display: block; margin-top: 2px; color: var(--text-3); font-size: 10px; letter-spacing: .5px; }
.script-item-actions { display: flex; flex-direction: column; gap: 4px; visibility: hidden; }
.script-list-item:hover .script-item-actions, .script-list-item.active .script-item-actions { visibility: visible; }
.script-item-actions button { padding: 2px 8px; border: 1px solid var(--border); border-radius: 5px; background: var(--surface); color: var(--text-2); font-size: 11px; white-space: nowrap; }
.script-item-actions button:hover { border-color: var(--primary); color: var(--primary); }
.script-group-empty { padding: 6px 10px; color: var(--text-3); font-size: 11.5px; }

/* 编辑器元信息栅格：名称 / 产品 / 工站 / 复测次数 / 版本状态盒 */
.script-editor-card { padding-bottom: 16px; }
.editor-meta { display: grid; grid-template-columns: 2fr 1.2fr 1.2fr 1fr auto; gap: 12px; padding: 16px 18px 0; align-items: end; }
.version-box { padding: 8px 14px; border: 1px dashed var(--border-strong); border-radius: var(--radius); text-align: center; }
.version-box span { display: block; color: var(--text-3); font-size: 10.5px; }
.version-box strong { font-size: 14px; font-family: var(--mono); }
.version-box em { display: block; margin-top: 2px; color: var(--warning); font-size: 10px; font-style: normal; }
.version-box.dirty { border-color: var(--warning); }
/* 有未保存更改时保存按钮带警示辉光 */
.btn-attention { box-shadow: 0 0 0 3px var(--warning-soft), 0 0 14px color-mix(in srgb, var(--warning) 36%, transparent); }

/* 步骤区标题栏：模式切换（图形画布/步骤列表/JSON）+ 添加测试项 */
.editor-section-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 16px 18px 12px; }
.editor-section-heading h3 { font-size: 14px; }
.editor-section-heading p { color: var(--text-3); font-size: 11.5px; margin-top: 2px; }
.editor-heading-actions { display: flex; align-items: center; gap: 10px; }
.editor-mode-switch { display: flex; padding: 3px; background: var(--surface-3); border-radius: 9px; }
.editor-mode-switch button { padding: 5px 13px; border-radius: 7px; color: var(--text-2); font-size: 12.5px; transition: background .12s, color .12s; }
.editor-mode-switch button.active { background: var(--surface); color: var(--primary-strong); font-weight: 700; box-shadow: var(--shadow); }

/* 编译校验结果条 */
.validation-area { padding: 0 18px 12px; }
.validation { padding: 11px 14px; border-radius: var(--radius); font-size: 12.5px; }
.validation.success { background: var(--pass-soft); border: 1px solid color-mix(in srgb, var(--pass) 40%, transparent); color: var(--pass); }
.validation.error { background: var(--fail-soft); border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent); color: var(--fail); }
.validation.error ul { margin: 6px 0 0; padding-left: 18px; }

/* 画布容器与 JSON 直编区 */
.react-flow-editor { height: 660px; margin: 0 18px; border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden; background: var(--surface); }
.steps-container, .json-editor { margin: 0 18px; }
.json-editor textarea { width: 100%; min-height: 420px; padding: 12px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--input-bg); color: var(--text); font: 12.5px/1.6 var(--mono); }
.json-hint { color: var(--text-3); font-size: 12px; }

/* 窄屏：单栏堆叠 */
@media (max-width: 1100px) {
  .script-layout { grid-template-columns: 1fr; }
  .script-list-card { position: static; max-height: 320px; }
  .editor-meta { grid-template-columns: 1fr 1fr; }
}
</style>
