<script setup lang="ts">
import { askChangeNote } from "../lib/changeNote";
/**
 * 导入流程弹窗：两种文件来源，共用“预览 → 确认 → 导入”的流程。
 * - 流程文件（.json）：流程库里「下载」得到的单个流程定义，或「导出全部」得到的全部流程文件；
 * - Excel 表格（.xlsx）：按模板一行一个测试项，由后端转成步骤式流程定义。
 * 导入本身走现有的“新建流程 / 保存新版本”接口：主数据校验与手动保存时一致。
 */
import { computed, ref, watch } from "vue";
import { previewTestNodes } from "../flow/preview";
import { api } from "../lib/api";
import type { MasterItem, ScriptInfo } from "../lib/types";
import { data } from "../stores/data";
import { hubMode } from "../stores/hubMode";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";
import NavIcon from "./NavIcon.vue";

/** POST /api/scripts/import-table 的返回：解析出的流程定义、逐行预览、带行号列名的错误。 */
interface TableImportResult {
  sheet: string;
  sheets: string[];
  meta: { name?: string; product_model?: string; station_code?: string; max_retests?: number | string };
  rows: { row: number; name: string; summary: string }[];
  comm_items: { name: string; protocol: string; exists: boolean }[];
  definition: any | null;
  valid: boolean;
  errors: { row: number | null; column: string; message: string }[];
  warnings: string[];
}

/** 全部流程文件里的一条：默认“流程库里有同名同型号同工站的启用流程就替换，否则新建”，每一行可以单独改。 */
interface BundleEntry {
  definition: any;
  name: string;
  /** 来源文件名：多文件上传时展示（单 bundle 文件可为空） */
  fileName?: string;
  product_model: string;
  station_code: string;
  testCount: number;
  match: ScriptInfo | null;
  target: string;
  status: "" | "done" | "skipped" | "failed";
  result: string;
}

type Mode = "pick" | "single" | "table" | "bundle";

const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ close: []; imported: [script: ScriptInfo]; changed: [] }>();

const fileInput = ref<HTMLInputElement | null>(null);
const mode = ref<Mode>("pick");
const busy = ref(false);
const saving = ref(false);
const fileName = ref("");
const jsonDefinition = ref<any>(null);
const jsonErrors = ref<string[]>([]);
const table = ref<TableImportResult | null>(null);
const sheet = ref("");
const entries = ref<BundleEntry[]>([]);
const failedCount = computed(() => entries.value.filter((entry) => entry.status === "failed").length);
const bundleFinished = computed(() =>
  entries.value.length > 0 && entries.value.every((entry) => entry.status === "done" || entry.status === "skipped"));
const canImportBundle = computed(() =>
  entries.value.some((entry) => entry.target !== "skip" && entry.status !== "done"));
const form = ref({ name: "", product_model: "", station_code: "", max_retests: "" as string | number });
const target = ref("create");
let tableFile: File | null = null;
// 锁定打开弹窗时的版本。流程库后台刷新不能替用户确认另一位工程师的新改动。
const reviewed = new Map<number, { version: number; stamp: string }>();

watch(() => props.open, (open) => {
  if (!open) return;
  reviewed.clear();
  for (const script of data.scripts) {
    reviewed.set(script.id, { version: script.version, stamp: script.draft_saved_at ?? script.draft?.saved_at ?? "" });
  }
  mode.value = "pick";
  fileName.value = "";
  jsonDefinition.value = null;
  jsonErrors.value = [];
  table.value = null;
  sheet.value = "";
  entries.value = [];
  tableFile = null;
  target.value = "create";
});

// ---------- 选择文件 ----------

function pickFile(accept: string) {
  if (!fileInput.value || busy.value) return;
  fileInput.value.accept = accept;
  // JSON 支持一次选多个文件：逐个解析后并入批量冲突表（xlsx 保持单选，一次一个表格）
  fileInput.value.multiple = accept === ".json";
  fileInput.value.click();
}

async function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files ?? []);
  input.value = ""; // 清掉已选项：同一个文件改完再选也能触发 change
  if (!files.length) return;
  busy.value = true;
  try {
    const xlsx = files.find((file) => /\.xlsx$/i.test(file.name));
    const jsonFiles = files.filter((file) => !/\.xlsx$/i.test(file.name));
    if (xlsx && !jsonFiles.length) {
      if (files.length > 1) { toast("一次只能导入一个 Excel 表格；多个流程请用 JSON 文件", "error"); return; }
      fileName.value = xlsx.name;
      await loadTable(xlsx, "");
      return;
    }
    if (jsonFiles.length === 1 && files.length === 1) {
      fileName.value = jsonFiles[0].name;
      await loadJson(jsonFiles[0]);
      return;
    }
    await loadJsonBundleMulti(jsonFiles, !!xlsx);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    busy.value = false;
  }
}

/**
 * 多个 .json 文件：逐个解析 + 编译校验后并入批量冲突表（「导出全部」的 bundle 文件同样逐条展开）。
 * 解析/校验失败的文件以失败行出现在表里（不可导入、可删除文件重选），不阻塞其余文件。
 */
async function loadJsonBundleMulti(files: File[], withXlsx: boolean) {
  const definitions: { definition: any; fileName: string }[] = [];
  const failures: { fileName: string; message: string }[] = [];
  for (const file of files) {
    let parsed: any;
    try {
      parsed = JSON.parse(await file.text());
    } catch (error) {
      failures.push({ fileName: file.name, message: `不是合法的 JSON：${(error as Error).message}` });
      continue;
    }
    if (Array.isArray(parsed?.scripts)) {
      for (const definition of parsed.scripts) definitions.push({ definition, fileName: file.name });
      continue;
    }
    if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.steps)) {
      failures.push({ fileName: file.name, message: "文件里没有流程定义" });
      continue;
    }
    try {
      const checked = await api<{ valid: boolean; errors?: string[] }>("/api/scripts/validate", {
        method: "POST", body: { definition: parsed },
      });
      if (!checked.valid) failures.push({ fileName: file.name, message: `校验未通过：${(checked.errors || []).join("；")}` });
      else definitions.push({ definition: parsed, fileName: file.name });
    } catch (error) {
      failures.push({ fileName: file.name, message: (error as Error).message });
    }
  }
  if (!definitions.length) {
    throw new Error(failures.map((item) => `${item.fileName}：${item.message}`).join("\n"));
  }
  if (withXlsx) toast("Excel 文件已忽略：多文件批量导入只支持 JSON", "error");
  fileName.value = `${files.length} 个文件`;
  prepareBundle(definitions.map((item) => item.definition), definitions.map((item) => item.fileName), failures);
}

function startForm(meta: { name?: unknown; product_model?: unknown; station_code?: unknown; max_retests?: unknown }) {
  form.value = {
    name: String(meta.name ?? ""),
    product_model: String(meta.product_model ?? ""),
    station_code: String(meta.station_code ?? ""),
    max_retests: meta.max_retests === undefined || meta.max_retests === null ? "" : String(meta.max_retests),
  };
  // 每载入一个文件都重算：不能只靠下面的 watch（型号和工站可能与上一个文件完全相同，watch 不会触发）
  target.value = defaultTarget();
}

/** 流程文件：单个流程定义先走编译校验；带 scripts 数组的是「导出全部」的文件。 */
async function loadJson(file: File) {
  let parsed: any;
  try {
    parsed = JSON.parse(await file.text());
  } catch (error) {
    throw new Error(`文件不是合法的 JSON：${(error as Error).message}`);
  }
  if (Array.isArray(parsed?.scripts)) {
    prepareBundle(parsed.scripts);
    return;
  }
  if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.steps)) {
    throw new Error("文件里没有流程定义：请选择流程库里「下载」的流程文件，或「导出全部」得到的文件");
  }
  const checked = await api<{ valid: boolean; errors?: string[] }>("/api/scripts/validate", {
    method: "POST", body: { definition: parsed },
  });
  jsonDefinition.value = parsed;
  jsonErrors.value = checked.valid ? [] : (checked.errors || []);
  startForm(parsed);
  mode.value = "single";
}

async function loadTable(file: File, sheetName: string) {
  tableFile = file;
  const query = sheetName ? `?sheet=${encodeURIComponent(sheetName)}` : "";
  table.value = await api<TableImportResult>(`/api/scripts/import-table${query}`, {
    method: "POST", body: new Blob([await file.arrayBuffer()]),
  });
  sheet.value = table.value.sheet;
  startForm(table.value.meta);
  mode.value = "table";
}

async function switchSheet() {
  if (!tableFile || busy.value) return;
  busy.value = true;
  try {
    await loadTable(tableFile, sheet.value);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    busy.value = false;
  }
}

// ---------- 预览 ----------

const singleReady = computed(() => mode.value === "single" && !!jsonDefinition.value && jsonErrors.value.length === 0);
const showForm = computed(() => (mode.value === "table" ? !!table.value?.valid : singleReady.value));
const jsonTestCount = computed(() => (jsonDefinition.value ? previewTestNodes(jsonDefinition.value).length : 0));
const jsonFormat = computed(() =>
  Number(jsonDefinition.value?.schema_version || 1) === 2 ? "控制流（v2）" : "步骤式（v1）");
const jsonCommItems = computed(() => (jsonDefinition.value ? commNames(jsonDefinition.value) : []));
const tableCommItems = computed(() => (table.value?.valid ? table.value.comm_items : []));
const replaceCandidates = computed(() =>
  data.scripts.filter((script) => (hubMode.enabled || script.enabled) && script.product_model === form.value.product_model));

/** 默认的导入目标：流程库里有同名、同型号、同工站的启用流程就替换它（存为新版本），否则新建。 */
function defaultTarget() {
  const match = findMatch(form.value.product_model, form.value.station_code, form.value.name);
  return match ? `update:${match.id}` : "create";
}

/** 型号或工站改了，替换目标跟着重选：有同名同型号同工站的启用流程就默认替换它，否则新建。 */
watch([() => form.value.product_model, () => form.value.station_code], () => {
  const match = findMatch(form.value.product_model, form.value.station_code, form.value.name);
  if (match) {
    target.value = `update:${match.id}`;
  } else if (target.value !== "create" && !replaceCandidates.value.some((script) => `update:${script.id}` === target.value)) {
    target.value = "create";
  }
});

const productOptions = computed(() => selectOptions(data.master.products, form.value.product_model, "请选择产品"));
// 工站候选只带出当前产品可用的主数据工站（通用工站 product_model 为空 + 归属当前产品的）
const stationOptions = computed(() => {
  const product = form.value.product_model || "";
  const compatible = data.master.stations.filter((item) => !product || !item.product_model || item.product_model === product);
  return selectOptions(compatible, form.value.station_code, "不限工站", data.master.stations);
});

function onImportProductChange(event?: Event) {
  const target = event?.target as HTMLSelectElement | null;
  const product = target ? target.value : form.value.product_model || "";
  const station = form.value.station_code || "";
  const known = data.master.stations.find((item) => item.code === station);
  if (station && known?.product_model && known.product_model !== product) form.value.station_code = "";
}

function selectOptions(
  items: MasterItem[],
  current: string,
  placeholder: string,
  allItems: MasterItem[] = items,
) {
  const options = [{ value: "", label: placeholder }];
  options.push(...items.filter((item) => item.enabled).map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  // 文件里的型号/工站不在主数据（或已停用/不属于当前产品）：保留并标注，让用户看见而不是悄悄变成空
  if (current && !options.some((option) => option.value === current)) {
    const known = allItems.find((item) => item.code === current);
    const reason = !known ? "不在主数据" : known.enabled ? "不适用于当前产品" : "已停用";
    options.push({ value: current, label: `${current} · ${known ? `${known.name}（${reason}）` : reason}` });
  }
  return options;
}

/**
 * 文件里的流程对应流程库里的哪一条：产品、工站、名称都相同才算同一个流程。
 * 一个工站可以绑定多个流程，光凭“同型号同工站”分不清是哪一条，所以要对上名称；
 * 没给名称时只有“该产品在该工站下恰好只有一个启用流程”才能认定是它，多个时默认新建，由用户自己选。
 */
function findMatch(productModel: string, stationCode: string, name?: string): ScriptInfo | null {
  if (!productModel) return null;
  const candidates = data.scripts.filter((script) =>
    (hubMode.enabled || script.enabled) && script.product_model === productModel && (script.station_code || "") === stationCode);
  if (!candidates.length) return null;
  if (name !== undefined) return candidates.find((script) => script.name === name.trim()) || null;
  return candidates.length === 1 ? candidates[0] : null;
}

function commNames(definition: any): string[] {
  return Array.from(new Set(previewTestNodes(definition).map((node) => node.comm).filter(Boolean) as string[]));
}

function errorText(error: { row: number | null; column: string; message: string }) {
  const place = error.row ? `第 ${error.row} 行` : "";
  return `${place}${error.column ? `「${error.column}」` : ""}：${error.message}`;
}

// ---------- 导入 ----------

function prepareBundle(definitions: unknown[], fileNames?: string[], failures?: { fileName: string; message: string }[]) {
  const list: BundleEntry[] = definitions
    .filter((definition): definition is Record<string, any> => !!definition && typeof definition === "object")
    .map((definition, index): BundleEntry => {
      const match = findMatch(definition.product_model || "", definition.station_code || "", definition.name || "");
      return {
        definition,
        name: definition.name || "（未命名）",
        fileName: fileNames?.[index],
        product_model: definition.product_model || "",
        station_code: definition.station_code || "",
        testCount: previewTestNodes(definition).length,
        match,
        target: match ? `update:${match.id}` : "create",
        status: "",
        result: "",
      };
    });
  // 解析/校验失败的文件也进表：占一行说明原因，让用户看见而不是悄悄丢掉
  for (const failure of failures ?? []) {
    list.push({
      definition: null,
      name: failure.fileName,
      fileName: failure.fileName,
      product_model: "",
      station_code: "",
      testCount: 0,
      match: null,
      target: "skip",
      status: "failed",
      result: failure.message,
    });
  }
  entries.value = list;
  mode.value = "bundle";
}

async function saveDefinition(source: any, targetValue: string, changeNote?: string): Promise<ScriptInfo> {
  const updating = targetValue.startsWith("update:");
  const id = Number(targetValue.slice("update:".length));
  const previous = updating ? reviewed.get(id) : undefined;
  if (updating && !previous) throw new Error("目标流程已变更，请刷新流程库并重新确认导入目标");
  return api<ScriptInfo>(updating ? `/api/scripts/${id}` : "/api/scripts", {
    method: updating ? "PUT" : "POST", changeNote,
    body: {
      definition: source, expected_version: previous?.version,
      expected_draft_at: hubMode.enabled ? previous?.stamp : undefined,
    },
  });
}

function onEntryTargetChange(entry: BundleEntry) {
  if (entry.target === "skip") {
    if (entry.status !== "done") { entry.status = "skipped"; entry.result = "已跳过"; }
    return;
  }
  if (entry.status === "skipped") { entry.status = ""; entry.result = ""; }
  if (entry.target.startsWith("update:")) {
    const id = Number(entry.target.slice("update:".length));
    if (!reviewed.has(id)) {
      const script = data.scripts.find((item) => item.id === id);
      if (script) reviewed.set(id, { version: script.version, stamp: script.draft_saved_at ?? script.draft?.saved_at ?? "" });
    }
  }
}

async function refreshFailedReviewedTargets(batch: BundleEntry[]): Promise<Set<number>> {
  // 失败重试前先取目标流程最新 version / draft.saved_at：不能拿弹窗打开时的 reviewed 快照去撞 409
  const staleIds = new Set<number>();
  const updateIds = Array.from(new Set(batch
    .filter((entry) => entry.status === "failed" && entry.target.startsWith("update:"))
    .map((entry) => Number(entry.target.slice("update:".length)))));
  for (const id of updateIds) {
    try {
      const full = await api<ScriptInfo>(`/api/scripts/${id}`);
      reviewed.set(id, { version: full.version, stamp: full.draft?.saved_at ?? full.draft_saved_at ?? "" });
      for (const entry of batch) {
        if (entry.target === `update:${id}` && entry.match?.id === id) entry.match = { ...entry.match, version: full.version };
      }
    } catch (error) {
      staleIds.add(id);
      for (const entry of batch) {
        if (entry.target === `update:${id}` && entry.status === "failed") {
          entry.result = `刷新目标版本失败：${(error as Error).message}`;
        }
      }
    }
  }
  return staleIds;
}

async function importBundle() {
  let succeeded = 0;
  busy.value = true;
  try {
    // 已成功落库的行（done）不重复提交；跳过行只保留跳过状态
    const batch = entries.value.filter(entry => entry.target !== "skip" && entry.status !== "done");
    if (!batch.length) { toast("没有待导入的流程", "error"); return; }
    const targets = batch.map(entry => entry.target).filter(value => value.startsWith("update:"));
    if (new Set(targets).size !== targets.length) {
      toast("同一流程被选中替换多次，请将重复行改为跳过或新建", "error");
      return;
    }
    const note = await askChangeNote("导入流程", `共 ${batch.length} 条流程，逐条登记本次批量变更说明`);
    const unrefreshedIds = await refreshFailedReviewedTargets(batch);
    for (const entry of entries.value) {
      if (entry.status === "done") continue;
      if (!entry.definition) { entry.status = "failed"; entry.result = entry.result || "文件解析失败"; continue; }
      if (entry.target === "skip") {
        entry.status = "skipped";
        entry.result = "已跳过";
        continue;
      }
      if (entry.status === "failed" && entry.target.startsWith("update:")
        && unrefreshedIds.has(Number(entry.target.slice("update:".length)))) continue;
      try {
        const saved = await saveDefinition(entry.definition, entry.target, note);
        entry.status = "done";
        entry.result = hubMode.enabled
          ? (entry.target === "create" ? "已新建草稿（待发布）" : "已保存到草稿（待发布）")
          : (entry.target === "create" ? `已新建（v${saved.version}）` : `已替换为新版本 v${saved.version}`);
        succeeded += 1;
      } catch (error) {
        entry.status = "failed";
        entry.result = (error as Error).message;
      }
    }
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  } finally {
    busy.value = false;
  }
  const doneTotal = entries.value.filter(entry => entry.status === "done").length;
  const failedTotal = entries.value.filter(entry => entry.status === "failed").length;
  toast(`导入完成：成功 ${doneTotal} 个${failedTotal ? `，失败 ${failedTotal} 个（可原地重试失败项）` : ""}`, failedTotal ? "error" : "success");
  // 弹窗留着：逐条的结果与失败重试入口都在这里；流程库由页面自己刷新
  if (succeeded) emit("changed");
}

/** 单个流程 / Excel 表格：带上弹窗里确认过的名称、型号、工站后保存。 */
async function saveOne() {
  const source = mode.value === "table" ? table.value?.definition : jsonDefinition.value;
  if (!source) return;
  if (!form.value.name.trim()) { toast("请填写流程名称", "error"); return; }
  if (!form.value.product_model) { toast("请选择产品型号", "error"); return; }
  const definition = {
    ...source,
    name: form.value.name.trim(),
    product_model: form.value.product_model,
    station_code: form.value.station_code,
  };
  if (form.value.max_retests === "") delete definition.max_retests;
  else definition.max_retests = Number(form.value.max_retests);
  saving.value = true;
  try {
    const saved = await saveDefinition(definition, target.value);
    const updating = target.value !== "create";
    toast(hubMode.enabled
      ? `已把「${saved.name}」${updating ? "保存到草稿" : "导入为草稿"}：发布后各终端生效`
      : (updating ? `已替换为「${saved.name}」的新版本 v${saved.version}` : `已导入流程「${saved.name}」（v${saved.version}）`), "success");
    emit("imported", saved);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

function requestClose() {
  if (!busy.value && !saving.value) emit("close");
}
</script>

<template>
  <AppModal :open="open" width="880px" title="导入流程" @close="requestClose">
    <input ref="fileInput" type="file" hidden @change="onFileChange">

    <!-- 第一步：选来源 -->
    <div v-if="mode === 'pick'" class="import-pick">
      <p class="import-hint">
        流程文件来自流程库里的「下载 JSON」或「导出全部」，导入后与原流程完全一致；Excel 表格按模板一行一个测试项（或使用流程编辑器里「导出 Excel」得到的表格），导入后生成步骤式（v1）流程。
      </p>
      <div class="import-sources">
        <button class="import-source" type="button" :disabled="busy" @click="pickFile('.json')">
          <NavIcon name="upload" />
          <strong>流程文件（.json）</strong>
          <span>单个流程，或「导出全部」得到的全部流程</span>
        </button>
        <button class="import-source" type="button" :disabled="busy" @click="pickFile('.xlsx')">
          <NavIcon name="layers" />
          <strong>Excel 表格（.xlsx）</strong>
          <span>按模板一行一个测试项</span>
        </button>
      </div>
      <div class="import-links">
        <a href="/api/scripts/import-table/template" download><NavIcon name="download" />下载 Excel 模板</a>
      </div>
    </div>

    <div v-else class="import-detail">
      <div class="import-file-line">
        <span class="import-file">
          <NavIcon :name="mode === 'table' ? 'layers' : 'upload'" />
          <span>{{ fileName }}</span>
        </span>
        <select
          v-if="mode === 'table' && table && table.sheets.length > 1"
          v-model="sheet"
          class="input sheet-select"
          aria-label="选择工作表"
          @change="switchSheet"
        >
          <option v-for="name in table.sheets" :key="name" :value="name">{{ name }}</option>
        </select>
        <button class="text-button" type="button" :disabled="busy" @click="mode = 'pick'">换一个文件</button>
      </div>

      <!-- Excel 表格：解析结果 -->
      <template v-if="mode === 'table' && table">
        <div v-if="table.warnings.length" class="notice import-note">
          <span v-for="warning in table.warnings" :key="warning">{{ warning }}</span>
        </div>
        <div v-if="!table.valid" class="import-issues">
          <strong>表格里有 {{ table.errors.length }} 处问题，请在 Excel 里改正后重新选择文件</strong>
          <ul><li v-for="(error, index) in table.errors" :key="index">{{ errorText(error) }}</li></ul>
        </div>
        <div class="table-wrap import-rows">
          <table class="data-table">
            <thead><tr><th>行</th><th>测试项</th><th>动作</th></tr></thead>
            <tbody>
              <tr v-for="row in table.rows" :key="row.row">
                <td class="num">{{ row.row }}</td>
                <td>{{ row.name }}</td>
                <td class="import-summary">{{ row.summary }}</td>
              </tr>
              <tr v-if="!table.rows.length"><td colspan="3" class="empty-row">没有解析出测试项</td></tr>
            </tbody>
          </table>
        </div>
        <div v-if="table.valid" class="import-facts">
          <span>工作表「{{ table.sheet }}」共 <strong>{{ table.rows.length }}</strong> 个测试项</span>
          <span v-if="tableCommItems.length">
            引用的通讯项：
            <strong v-for="item in tableCommItems" :key="item.name" :class="{ 'import-missing': !item.exists }">{{ item.name }}</strong>
          </span>
          <span v-else>使用各协议的内置通讯项</span>
        </div>
      </template>

      <!-- 单个流程文件 -->
      <template v-else-if="mode === 'single'">
        <div v-if="jsonErrors.length" class="import-issues">
          <strong>流程文件校验没通过（{{ jsonErrors.length }} 处），不能导入</strong>
          <ul><li v-for="(error, index) in jsonErrors" :key="index">{{ error }}</li></ul>
        </div>
        <div v-else class="import-facts">
          <span>格式 <strong>{{ jsonFormat }}</strong></span>
          <span>共 <strong>{{ jsonTestCount }}</strong> 个测试项</span>
          <span v-if="jsonCommItems.length">引用的通讯项：<strong v-for="name in jsonCommItems" :key="name">{{ name }}</strong></span>
          <span v-else>使用各协议的内置通讯项</span>
        </div>
      </template>

      <!-- 全部流程文件：逐条选“新建 / 替换 / 跳过” -->
      <template v-else>
        <div class="table-wrap import-bundle">
          <table class="data-table">
            <thead><tr><th>流程</th><th>型号 / 工站</th><th>测试项</th><th>导入为</th><th>结果</th></tr></thead>
            <tbody>
              <tr v-for="(entry, index) in entries" :key="index" :class="{ 'is-broken': !entry.definition }">
                <td>
                  {{ entry.name }}
                  <small v-if="entry.fileName && entry.fileName !== entry.name" class="entry-file">{{ entry.fileName }}</small>
                </td>
                <td>{{ entry.product_model }} / {{ entry.station_code || "不限工站" }}</td>
                <td class="num">{{ entry.testCount }}</td>
                <td>
                  <select v-model="entry.target" class="input" aria-label="导入为" :disabled="busy || entry.status === 'done'" @change="onEntryTargetChange(entry)">
                    <option value="create">新建流程</option>
                    <option v-if="entry.match" :value="`update:${entry.match.id}`">替换「{{ entry.match.name }}」（当前 v{{ entry.match.version }}）</option>
                    <option value="skip">跳过</option>
                  </select>
                </td>
                <td class="import-result" :class="entry.status">{{ entry.result }}</td>
              </tr>
              <tr v-if="!entries.length"><td colspan="5" class="empty-row">文件里没有流程</td></tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- 共用的确认表单：单个流程与 Excel 表格 -->
      <div v-if="showForm" class="import-form">
        <div class="field">
          <label for="import-name">流程名称</label>
          <input id="import-name" v-model="form.name" maxlength="120" placeholder="必填">
        </div>
        <div class="field">
          <label for="import-product">产品型号</label>
          <select id="import-product" v-model="form.product_model" @change="onImportProductChange">
            <option v-for="option in productOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </div>
        <div class="field">
          <label for="import-station">绑定工站</label>
          <select id="import-station" v-model="form.station_code">
            <option v-for="option in stationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </div>
        <div class="field">
          <label for="import-retests">失败复测次数</label>
          <input id="import-retests" v-model="form.max_retests" type="number" min="0" max="20" step="1" placeholder="跟随工位策略">
        </div>
        <div class="field">
          <label for="import-target">导入为</label>
          <select id="import-target" v-model="target">
            <option value="create">另存为新流程</option>
            <option v-for="script in replaceCandidates" :key="script.id" :value="`update:${script.id}`">
              替换「{{ script.name }}」并存为新版本（当前 v{{ script.version }}）
            </option>
          </select>
        </div>
      </div>
    </div>

    <template v-if="mode !== 'pick'" #footer>
      <span class="footer-note">
        {{ mode === "bundle" ? (hubMode.enabled ? "替换 = 把文件内容写入该流程的草稿（保存草稿后需「发布并下发」各终端才更新）；" : "替换 = 用文件里的内容存为新版本，历史报告不受影响；") + "导入后流程库自动刷新，这里保留每一行的结果。" : "" }}
      </span>
      <button class="btn btn-ghost" type="button" :disabled="busy || saving" @click="emit('close')">关闭</button>
      <button
        v-if="mode === 'bundle'"
        class="btn btn-primary"
        type="button"
        :disabled="busy || !canImportBundle"
        @click="importBundle"
      >{{ busy ? "正在导入…" : failedCount ? "重试失败项（" + failedCount + "）" : bundleFinished ? "已导入" : "开始导入" }}</button>
      <button v-else class="btn btn-primary" type="button" :disabled="!showForm || saving" @click="saveOne">
        {{ saving ? "正在导入…" : "导入" }}
      </button>
    </template>
  </AppModal>
</template>

<style scoped>
/* 第一步：两张来源卡片 + 模板下载 */
.import-hint { margin: 0 0 14px; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.import-sources { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.import-source {
  display: grid;
  gap: 6px;
  padding: 16px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface-2);
  color: var(--text);
  text-align: left;
  cursor: pointer;
  transition: border-color .12s, background .12s;
}
.import-source:hover:not(:disabled) { border-color: var(--primary); background: var(--surface-3); }
.import-source:disabled { opacity: .6; cursor: wait; }
.import-source svg { width: 20px; height: 20px; color: var(--primary); }
.import-source strong { font-size: 14px; }
.import-source span { color: var(--text-3); font-size: 12.5px; line-height: 1.5; }
.import-links { display: flex; gap: 14px; margin-top: 14px; font-size: 13px; }
.import-links a { display: inline-flex; align-items: center; gap: 5px; color: var(--link); }
.import-links svg { width: 15px; height: 15px; }

/* 第二步：文件名 / 工作表切换 / 换文件 */
.import-detail { display: flex; flex-direction: column; gap: 12px; }
.import-file-line { display: flex; align-items: center; gap: 12px; }
.import-file { display: inline-flex; align-items: center; gap: 6px; min-width: 0; color: var(--text-2); font-size: 13px; }
.import-file svg { width: 16px; height: 16px; flex: none; }
.import-file span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.import-file-line .text-button { margin-left: auto; }
.sheet-select { width: auto; max-width: min(240px, 100%); }

.import-note { display: grid; gap: 2px; font-size: 12.5px; }
.import-issues {
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--fail) 40%, transparent);
  border-radius: 6px;
  background: var(--fail-soft);
  font-size: 12.5px;
  line-height: 1.6;
}
.import-issues strong { display: block; color: var(--fail); }
.import-issues ul { margin: 4px 0 0; padding-left: 18px; }

.import-rows, .import-bundle { border: 1px solid var(--border); border-radius: 6px; overflow: auto; }
.import-rows { max-height: 240px; }
.import-bundle { max-height: 380px; }
.import-bundle td:first-child, .import-bundle td:nth-child(2) { white-space: nowrap; }
.import-bundle select { max-width: 280px; }
.import-summary { color: var(--text-2); font-family: var(--font-mono); font-size: 12px; }

.import-facts { display: flex; flex-wrap: wrap; gap: 6px 18px; color: var(--text-2); font-size: 12.5px; }
.import-facts strong { margin-right: 6px; color: var(--text); }
.import-missing { color: var(--fail); }
.import-form { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 2fr) minmax(0, 2fr) minmax(0, 1fr) minmax(0, 3fr); gap: 12px; }

.import-result { font-size: 12.5px; }
.import-result.done { color: var(--pass); }
.import-result.failed { color: var(--fail); }
.import-result.skipped { color: var(--text-3); }
.entry-file { display: block; color: var(--text-4); font-size: 10.5px; font-family: var(--font-mono); }
tr.is-broken td { opacity: .75; }
.footer-note { margin-right: auto; color: var(--text-3); font-size: 12.5px; }

@media (max-width: 900px) {
  .import-sources, .import-form { grid-template-columns: 1fr; }
}
</style>
