<script setup lang="ts">
/**
 * 新建 / 修改老化任务弹窗：选流程、设老化参数（扫码模式、循环间隔、运行时长、轮次、失败处理、
 * 监控变量、按变量值停止的条件）。
 * 选中流程后调 flow-preview：说明它能否用于老化、用到哪些通讯项、哪些变量可以监控。
 */
import { computed, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import type { AgingFlowPreview, AgingJob, AgingStopRule, ScriptInfo } from "../lib/types";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";

const props = defineProps<{ open: boolean; job: AgingJob | null }>();
const emit = defineEmits<{ close: []; saved: [job: AgingJob] }>();

const scripts = ref<ScriptInfo[]>([]);
const preview = ref<AgingFlowPreview | null>(null);
const previewLoading = ref(false);
const previewError = ref("");
const previewScriptId = ref<number | null>(null);
const submitting = ref(false);
let openSeq = 0;
let previewSeq = 0;
/** 监控变量：勾选的候选变量 + 手工填写的其他变量（逗号分隔）；都不填 = 自动记录全部数值变量 */
const checkedMetrics = ref<string[]>([]);
const extraMetrics = ref("");
/** 按变量值停止：规则列表 + 任一/全部 + 连续轮数（防瞬时毛刺）；规则为空 = 不启用 */
const stopRules = ref<AgingStopRule[]>([]);
const stopMode = ref<"any" | "all">("any");
const stopCycles = ref(1);

const form = reactive({
  name: "",
  script_id: 0,
  channels: 4,
  scan_mode: true,
  interval_s: 5,
  duration_minutes: 60,
  max_cycles: 0,
  fail_policy: "stop" as "stop" | "continue",
  fail_limit: 0,
});

const isEdit = computed(() => props.job !== null);
const enabledScripts = computed(() => scripts.value.filter((script) => script.enabled));
/** 一级产品索引：选产品后流程下拉只显示该产品的流程；编辑时固定为任务所属产品 */
const productFilter = ref("");
/** 产品主数据（本地 + MES 云端）：产品下拉与流程里的型号合并 */
const masterProducts = ref<string[]>([]);
const productOptions = computed<string[]>(() => {
  const models = new Set<string>();
  for (const code of masterProducts.value) if (code) models.add(code);
  for (const script of enabledScripts.value) {
    const model = (script.product_model || "").trim();
    if (model) models.add(model);
  }
  return [...models].sort((a, b) => a.localeCompare(b));
});
/** 流程按产品型号分组显示（受一级产品索引过滤） */
const scriptGroups = computed(() => {
  const wanted = productFilter.value.trim();
  const groups = new Map<string, ScriptInfo[]>();
  for (const script of enabledScripts.value) {
    const model = (script.product_model || "").trim();
    if (wanted && model !== wanted) continue;
    const list = groups.get(model) ?? [];
    list.push(script);
    groups.set(model, list);
  }
  return [...groups.entries()].map(([model, list]) => ({ model, list }));
});
/** 切换产品索引后，当前流程不属于该产品就清掉，避免选错产品的流程 */
function onProductFilterChange() {
  const available = scriptGroups.value.flatMap(group => group.list);
  if (available.some(script => script.id === form.script_id)) return;
  form.script_id = available[0]?.id ?? 0;
  preview.value = null;
  previewScriptId.value = null;
}

/** 停止条件变量名的候选：流程变量候选 + 勾选/手填的监控变量 + 已填的规则变量 */
const canCreate = computed(() => Boolean(
  form.script_id && !previewLoading.value && !previewError.value
  && preview.value?.supported && previewScriptId.value === form.script_id,
));

const stopVarOptions = computed(() => {
  const names = [...(preview.value?.variables ?? []), ...checkedMetrics.value];
  for (const raw of extraMetrics.value.split(/[\s,，]+/)) {
    const name = raw.trim();
    if (name) names.push(name);
  }
  for (const rule of stopRules.value) if (rule.variable) names.push(rule.variable);
  return [...new Set(names)];
});

watch(() => props.open, async (open, _, onCleanup) => {
  const ticket = ++openSeq;
  previewSeq += 1;
  let stale = false;
  onCleanup(() => { stale = true; });
  preview.value = null;
  previewError.value = "";
  previewLoading.value = false;
  previewScriptId.value = null;
  if (!open) return;
  checkedMetrics.value = [];
  extraMetrics.value = "";
  stopRules.value = [];
  stopMode.value = "any";
  stopCycles.value = 1;
  productFilter.value = "";
  if (props.job) {
    Object.assign(form, {
      name: props.job.name, script_id: props.job.script.id, channels: props.job.channels.length,
      scan_mode: props.job.config.scan_mode, interval_s: props.job.config.interval_s,
      duration_minutes: props.job.config.duration_minutes, max_cycles: props.job.config.max_cycles,
      fail_policy: props.job.config.fail_policy, fail_limit: props.job.config.fail_limit,
    });
    checkedMetrics.value = [...props.job.config.metrics];
    const stop = props.job.config.stop_conditions;
    if (stop?.rules?.length) {
      stopRules.value = stop.rules.map((rule) => ({ ...rule }));
      stopMode.value = stop.mode;
      stopCycles.value = stop.cycles;
    }
    return;
  }
  const now = new Date();
  const stamp = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, "0")}${String(now.getDate()).padStart(2, "0")}-${String(now.getHours()).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}`;
  Object.assign(form, {
    name: `老化-${stamp}`, script_id: 0, channels: 4, scan_mode: true, interval_s: 5, duration_minutes: 60,
    max_cycles: 0, fail_policy: "stop", fail_limit: 0,
  });
  try {
    scripts.value = await api<ScriptInfo[]>("/api/scripts");
  } catch (error) {
    if (!stale && ticket === openSeq) {
      scripts.value = [];
      toast(`加载测试流程失败：${(error as Error).message}`, "error");
    }
  }
  if (stale || ticket !== openSeq || !props.open) return;
  try {
    // 产品主数据（本地 + MES 云端）作为产品索引来源；拉不到时静默，用流程里的型号兜底
    const master = await api<{ items: { code: string }[] }>("/api/mes/products");
    if (!stale && ticket === openSeq && props.open) {
      masterProducts.value = (master.items || []).map((item) => (item.code || "").trim()).filter(Boolean);
    }
  } catch {
    if (!stale && ticket === openSeq) masterProducts.value = [];
  }
  if (stale || ticket !== openSeq || !props.open) return;
  form.script_id = scriptGroups.value.flatMap((group) => group.list)[0]?.id ?? 0;
});

// 新建时换流程 → 查它能否用于老化
watch(() => (props.open && !isEdit.value ? form.script_id : 0), async (scriptId, _, onCleanup) => {
  const ticket = ++previewSeq;
  let stale = false;
  onCleanup(() => { stale = true; });
  preview.value = null;
  previewError.value = "";
  previewScriptId.value = null;
  previewLoading.value = false;
  if (!scriptId) return;
  previewLoading.value = true;
  try {
    const result = await api<AgingFlowPreview>(`/api/aging/flow-preview?script_id=${scriptId}`);
    if (stale || ticket !== previewSeq || !props.open || form.script_id !== scriptId) return;
    preview.value = result;
    previewScriptId.value = scriptId;
  } catch (error) {
    if (stale || ticket !== previewSeq || !props.open) return;
    preview.value = null;
    previewScriptId.value = null;
    previewError.value = (error as Error).message;
    toast(previewError.value, "error");
  } finally {
    if (!stale && ticket === previewSeq) previewLoading.value = false;
  }
});

function metricNames(): string[] {
  const names = [...checkedMetrics.value];
  for (const raw of extraMetrics.value.split(/[\s,，]+/)) {
    const name = raw.trim();
    if (name && !names.includes(name)) names.push(name);
  }
  return names.slice(0, 32);
}

function addStopRule() {
  stopRules.value.push({ variable: "", operator: "gte", value: 0 });
}

function isBlankInput(value: unknown): boolean {
  return value === "" || value === null || value === undefined;
}

function finiteNumber(value: unknown): number | null {
  if (isBlankInput(value) || typeof value === "boolean") return null;
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}

/** 整理停止条件：丢掉没填变量名的行；填了变量没填有效阈值的行报错。 */
function stopConditionPayload(): { mode: "any" | "all"; cycles: number; rules: AgingStopRule[] } | null {
  const rules: AgingStopRule[] = [];
  for (const rule of stopRules.value) {
    const variable = rule.variable.trim();
    if (!variable) continue;
    const threshold = finiteNumber(rule.value);
    if (threshold === null) {
      toast(`停止条件「${variable}」的阈值要填数字`, "error");
      return null;
    }
    rules.push({ variable, operator: rule.operator, value: threshold });
  }
  const cycles = finiteNumber(stopCycles.value);
  if (cycles === null || !Number.isInteger(cycles) || cycles < 1 || cycles > 10000) {
    toast("连续满足轮数须为 1~10000 的整数", "error");
    return null;
  }
  return { mode: stopMode.value, cycles, rules };
}

async function submit() {
  if (submitting.value) return;
  if (!form.name.trim()) { toast("请填写任务名称", "error"); return; }
  if (!isEdit.value && !form.script_id) { toast("请选择要循环执行的测试流程", "error"); return; }
  if (!isEdit.value && (!preview.value?.supported || previewError.value || previewScriptId.value !== form.script_id)) {
    toast(previewError.value || preview.value?.message || "请等待流程检查通过后再新建", "error");
    return;
  }
  const channels = finiteNumber(form.channels);
  const intervalS = finiteNumber(form.interval_s);
  const durationMinutes = finiteNumber(form.duration_minutes);
  const maxCycles = finiteNumber(form.max_cycles);
  const failLimit = finiteNumber(form.fail_limit);
  if (channels === null || !Number.isInteger(channels) || channels < 1 || channels > 64) {
    toast("通道数须为 1~64 的整数", "error"); return;
  }
  if (intervalS === null || intervalS < 1 || intervalS > 3600) {
    toast("循环间隔须为 1~3600 之间的数字", "error"); return;
  }
  if (durationMinutes === null || !Number.isInteger(durationMinutes) || durationMinutes < 0 || durationMinutes > 525600) {
    toast("运行时长须为 0~525600 的整数", "error"); return;
  }
  if (maxCycles === null || !Number.isInteger(maxCycles) || maxCycles < 0 || maxCycles > 100000000) {
    toast("循环次数须为 0~100000000 的整数", "error"); return;
  }
  if (failLimit !== null && (!Number.isInteger(failLimit) || failLimit < 0 || failLimit > 1000000)) {
    toast("失败次数上限须为 0~1000000 的整数", "error"); return;
  }
  if (!isBlankInput(form.fail_limit) && failLimit === null) {
    toast("失败次数上限要填数字", "error"); return;
  }
  const stop = stopConditionPayload();
  if (!stop) return;
  submitting.value = true;
  try {
    const config = {
      scan_mode: form.scan_mode, interval_s: intervalS, duration_minutes: durationMinutes,
      max_cycles: maxCycles, fail_policy: form.fail_policy, fail_limit: failLimit ?? 0, metrics: metricNames(),
      stop_conditions: stop,
    };
    const saved = props.job
      ? await api<AgingJob>(`/api/aging/jobs/${props.job.id}`, { method: "PATCH", body: { name: form.name.trim(), config } })
      : await api<AgingJob>("/api/aging/jobs", {
        method: "POST", body: { name: form.name.trim(), script_id: form.script_id, channels, config },
      });
    toast(props.job ? "任务参数已保存，对之后启动的通道生效" : `已新建老化任务“${saved.name}”，共 ${saved.channels.length} 个通道`, "success");
    emit("saved", saved);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <AppModal :open="open" width="680px" @close="emit('close')">
    <div class="card-header">
      <div><span class="eyebrow">BURN-IN</span><h2>{{ job ? "修改老化任务" : "新建老化任务" }}</h2></div>
      <button class="modal-close" aria-label="关闭" @click="emit('close')">×</button>
    </div>
    <form class="aging-form" @submit.prevent="submit">
      <div class="field">
        <label for="aging-name">任务名称</label>
        <input id="aging-name" v-model="form.name" maxlength="64" required>
      </div>
      <div v-if="job" class="field">
        <label>测试流程</label>
        <input :value="`${job.script.name} · v${job.script.version}`" disabled>
        <small>任务建立时已固化流程快照；要换流程请新建任务。</small>
      </div>
      <div v-if="!isEdit" class="field">
        <label for="aging-product">产品（索引流程）</label>
        <select id="aging-product" v-model="productFilter" @change="onProductFilterChange">
          <option value="">全部产品</option>
          <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
        </select>
        <small>先选产品再挑流程：老化任务的产品型号随所选流程固化。</small>
      </div>

      <div v-if="!isEdit" class="field">
        <label for="aging-script">测试流程</label>
        <select id="aging-script" v-model="form.script_id">
          <option v-if="!scriptGroups.length" :value="0">没有可选流程（当前产品下没有启用中的流程）</option>
          <option v-if="scriptGroups.length && !form.script_id" :value="0" disabled>请选择测试流程</option>
          <optgroup v-for="group in scriptGroups" :key="group.model" :label="group.model">
            <option v-for="script in group.list" :key="script.id" :value="script.id">{{ script.name }} · v{{ script.version }}</option>
          </optgroup>
        </select>
        <small>在“流程编排”里编辑好测试流程，这里选它来循环执行；老化只支持按顺序执行的流程（不含条件/循环/并行/子任务）。</small>
      </div>

      <div v-if="!isEdit" class="flow-preview" :class="{ unsupported: preview && !preview.supported }">
        <template v-if="previewLoading">正在检查流程…</template>
        <template v-else-if="!preview || !preview.supported">
          <p v-if="previewError">{{ previewError }}</p>
          <p v-else-if="preview?.message">{{ preview.message }}</p>
          <p v-else>正在等待流程检查…</p>
        </template>
        <template v-else-if="preview">
          <p>
            可用于老化：共 {{ preview.steps?.length ?? 0 }} 个测试项，每轮依次执行
            <span v-if="preview.comms?.length">，用到 {{ preview.comms.map((item) => item.label).join("、") }}</span>。
          </p>
          <p class="flow-steps">{{ preview.steps?.map((item) => item.name).join(" → ") }}</p>
        </template>
      </div>

      <div class="form-grid">
        <label class="toggle-row span-2">
          <span><strong>扫码模式</strong><small>每扫一个 SN 自动上第一个空闲通道并启动；关闭后用“全部启动”，通道不绑定 SN</small></span>
          <input v-model="form.scan_mode" type="checkbox"><i />
        </label>
        <div v-if="!isEdit" class="field">
          <label for="aging-channels">通道数</label>
          <input id="aging-channels" v-model.number="form.channels" type="number" min="1" max="64" required>
          <small>1~64 个，每个通道一个独立进程；之后还可以再添加</small>
        </div>
        <div class="field">
          <label for="aging-interval">循环间隔（秒）</label>
          <input id="aging-interval" v-model.number="form.interval_s" type="number" min="1" max="3600" step="1" required>
          <small>每轮结束后等待的时间</small>
        </div>
        <div class="field">
          <label for="aging-duration">运行时长（分钟）</label>
          <input id="aging-duration" v-model.number="form.duration_minutes" type="number" min="0" max="525600" step="1" required>
          <small>0 = 不限时</small>
        </div>
        <div class="field">
          <label for="aging-cycles">循环次数（轮）</label>
          <input id="aging-cycles" v-model.number="form.max_cycles" type="number" min="0" max="100000000" step="1" required>
          <small>0 = 不限；与运行时长谁先到谁结束</small>
        </div>
        <div class="field">
          <label for="aging-policy">某一轮失败时</label>
          <select id="aging-policy" v-model="form.fail_policy">
            <option value="stop">立即停止该通道</option>
            <option value="continue">记录失败并继续运行</option>
          </select>
        </div>
        <div v-if="form.fail_policy === 'continue'" class="field">
          <label for="aging-limit">失败次数上限</label>
          <input id="aging-limit" v-model.number="form.fail_limit" type="number" min="0" max="1000000" step="1" placeholder="留空按 0（不限）">
          <small>0 = 不限，一直运行到结束</small>
        </div>
      </div>
      <p class="form-note">老化期间只要出现过失败轮次，通道最终结果就是“失败”。</p>

      <div class="field">
        <label>监控变量</label>
        <div v-if="preview?.variables?.length || checkedMetrics.length" class="metric-checks">
          <label v-for="name in [...(preview?.variables ?? []), ...checkedMetrics.filter((item) => !preview?.variables?.includes(item))]" :key="name" class="metric-check">
            <input v-model="checkedMetrics" type="checkbox" :value="name">{{ name }}
          </label>
        </div>
        <input v-model="extraMetrics" placeholder="其他变量名，多个用逗号分隔（如 resp.voltage）" maxlength="200">
        <small>通道卡片显示最近值，详情里画趋势曲线。都不选 = 自动记录流程里全部数值变量（最多 32 个）。</small>
      </div>

      <div class="field">
        <label>按变量值停止（可选）</label>
        <p v-if="!stopRules.length" class="stop-empty">不启用。添加规则后，监控变量达到阈值就提前结束老化——比如电压降到截止值、电流升到上限、电量充满到目标值。</p>
        <div v-for="(rule, index) in stopRules" :key="index" class="stop-rule">
          <input v-model="rule.variable" list="aging-stop-vars" placeholder="变量名（如 voltage）" maxlength="64" spellcheck="false">
          <select v-model="rule.operator" aria-label="比较方向">
            <option value="gte">≥ 升到</option>
            <option value="lte">≤ 降到</option>
          </select>
          <input v-model.number="rule.value" type="number" step="any" placeholder="阈值" aria-label="阈值">
          <button class="text-button muted" type="button" @click="stopRules.splice(index, 1)">删除</button>
        </div>
        <div class="stop-tools">
          <button class="btn btn-ghost btn-small" type="button" :disabled="stopRules.length >= 8" @click="addStopRule">+ 添加规则（最多 8 条）</button>
          <select v-if="stopRules.length > 1" v-model="stopMode" aria-label="匹配方式">
            <option value="any">任一满足就停</option>
            <option value="all">全部满足才停</option>
          </select>
          <label v-if="stopRules.length" class="stop-cycles">连续
            <input v-model.number="stopCycles" type="number" min="1" max="10000" step="1"> 轮满足才停
          </label>
        </div>
        <datalist id="aging-stop-vars">
          <option v-for="name in stopVarOptions" :key="name" :value="name"></option>
        </datalist>
        <small>每轮结束按本轮采集的变量值判断；条件变量自动加入监控变量（趋势曲线留痕）。满足的通道正常结束，结果说明里写明触发原因与实测值。</small>
      </div>

      <div class="form-actions">
        <button class="btn btn-primary" type="submit" :disabled="submitting || (!isEdit && !canCreate)">
          {{ job ? "保存" : "新建" }}
        </button>
        <button class="btn btn-ghost" type="button" @click="emit('close')">取消</button>
      </div>
    </form>
  </AppModal>
</template>

<style scoped>
.aging-form { display: flex; flex-direction: column; gap: 13px; padding: 16px 18px 18px; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 16px; }
.form-grid .span-2 { grid-column: span 2; }
.flow-preview { padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-3); font-size: 12px; line-height: 1.6; color: var(--text-2); }
.flow-preview p { margin: 0; }
.flow-preview .flow-steps { margin-top: 4px; color: var(--text-3); font-size: 11.5px; overflow-wrap: anywhere; }
.flow-preview.unsupported { border-color: rgba(248, 113, 113, .5); background: var(--fail-soft); color: var(--fail); }
.form-note { margin: -4px 0 0; color: var(--text-3); font-size: 11.5px; }
.metric-checks { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-bottom: 8px; font-size: 12.5px; }
.metric-check { display: inline-flex; align-items: center; gap: 6px; font-family: var(--mono); cursor: pointer; }
.stop-empty { margin: 0; color: var(--text-3); font-size: 12px; }
.stop-rule { display: grid; grid-template-columns: minmax(0, 1fr) auto auto auto; gap: 8px; margin-bottom: 8px; align-items: center; }
.stop-rule input, .stop-rule select { padding: 6px 8px; font-size: 12.5px; }
.stop-rule input:first-child { font-family: var(--mono); }
.stop-rule input[type="number"] { width: 110px; font-family: var(--mono); }
.stop-rule button { padding: 4px 6px; }
.stop-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 6px; }
.stop-tools select { padding: 5px 8px; font-size: 12.5px; }
.stop-cycles { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); font-size: 12.5px; }
.stop-cycles input { width: 74px; padding: 5px 8px; font-family: var(--mono); }
@media (max-width: 720px) {
  .form-grid { grid-template-columns: 1fr; }
  .form-grid .span-2 { grid-column: span 1; }
}
@media (max-width: 520px) {
  .stop-rule { grid-template-columns: 1fr 1fr; }
  .stop-rule input[type="number"] { width: 100%; }
}
</style>
