<script setup lang="ts">
/**
 * 新建 / 修改老化任务弹窗：选流程、设老化参数（扫码模式、循环间隔、运行时长、轮次、失败处理、监控变量）。
 * 选中流程后调 flow-preview：说明它能否用于老化、用到哪些通讯项、哪些变量可以监控。
 */
import { computed, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import type { AgingFlowPreview, AgingJob, ScriptInfo } from "../lib/types";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";

const props = defineProps<{ open: boolean; job: AgingJob | null }>();
const emit = defineEmits<{ close: []; saved: [job: AgingJob] }>();

const scripts = ref<ScriptInfo[]>([]);
const preview = ref<AgingFlowPreview | null>(null);
const previewLoading = ref(false);
const submitting = ref(false);
/** 监控变量：勾选的候选变量 + 手工填写的其他变量（逗号分隔）；都不填 = 自动记录全部数值变量 */
const checkedMetrics = ref<string[]>([]);
const extraMetrics = ref("");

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
/** 流程按产品型号分组显示 */
const scriptGroups = computed(() => {
  const groups = new Map<string, ScriptInfo[]>();
  for (const script of enabledScripts.value) {
    const list = groups.get(script.product_model) ?? [];
    list.push(script);
    groups.set(script.product_model, list);
  }
  return [...groups.entries()].map(([model, list]) => ({ model, list }));
});

watch(() => props.open, async (open) => {
  if (!open) return;
  checkedMetrics.value = [];
  extraMetrics.value = "";
  preview.value = null;
  if (props.job) {
    Object.assign(form, {
      name: props.job.name, script_id: props.job.script.id, channels: props.job.channels.length,
      scan_mode: props.job.config.scan_mode, interval_s: props.job.config.interval_s,
      duration_minutes: props.job.config.duration_minutes, max_cycles: props.job.config.max_cycles,
      fail_policy: props.job.config.fail_policy, fail_limit: props.job.config.fail_limit,
    });
    checkedMetrics.value = [...props.job.config.metrics];
    return;
  }
  const now = new Date();
  const stamp = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, "0")}${String(now.getDate()).padStart(2, "0")}-${String(now.getHours()).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}`;
  Object.assign(form, {
    name: `老化-${stamp}`, script_id: 0, channels: 4, scan_mode: true, interval_s: 5, duration_minutes: 60,
    max_cycles: 0, fail_policy: "stop", fail_limit: 0,
  });
  scripts.value = await api<ScriptInfo[]>("/api/scripts");
  form.script_id = enabledScripts.value[0]?.id ?? 0;
});

// 新建时换流程 → 查它能否用于老化
watch(() => (props.open && !isEdit.value ? form.script_id : 0), async (scriptId) => {
  if (!scriptId) return;
  previewLoading.value = true;
  try {
    preview.value = await api<AgingFlowPreview>(`/api/aging/flow-preview?script_id=${scriptId}`);
  } catch (error) {
    preview.value = null;
    toast((error as Error).message, "error");
  } finally {
    previewLoading.value = false;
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

async function submit() {
  if (submitting.value) return;
  if (!form.name.trim()) { toast("请填写任务名称", "error"); return; }
  if (!isEdit.value && !form.script_id) { toast("请选择要循环执行的测试流程", "error"); return; }
  if (preview.value && !preview.value.supported) { toast(preview.value.message, "error"); return; }
  submitting.value = true;
  try {
    const config = {
      scan_mode: form.scan_mode, interval_s: form.interval_s, duration_minutes: form.duration_minutes,
      max_cycles: form.max_cycles, fail_policy: form.fail_policy, fail_limit: form.fail_limit, metrics: metricNames(),
    };
    const saved = props.job
      ? await api<AgingJob>(`/api/aging/jobs/${props.job.id}`, { method: "PATCH", body: { name: form.name.trim(), config } })
      : await api<AgingJob>("/api/aging/jobs", {
        method: "POST", body: { name: form.name.trim(), script_id: form.script_id, channels: form.channels, config },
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
      <div v-else class="field">
        <label for="aging-script">测试流程</label>
        <select id="aging-script" v-model="form.script_id">
          <option v-if="!enabledScripts.length" :value="0">没有启用中的流程</option>
          <optgroup v-for="group in scriptGroups" :key="group.model" :label="group.model">
            <option v-for="script in group.list" :key="script.id" :value="script.id">{{ script.name }} · v{{ script.version }}</option>
          </optgroup>
        </select>
        <small>在“流程编排”里编辑好测试流程，这里选它来循环执行；老化只支持按顺序执行的流程（不含条件/循环/并行/子任务）。</small>
      </div>

      <div v-if="!isEdit" class="flow-preview" :class="{ unsupported: preview && !preview.supported }">
        <template v-if="previewLoading">正在检查流程…</template>
        <template v-else-if="!preview || !preview.supported">
          <p v-if="preview?.message">{{ preview.message }}</p>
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
          <input id="aging-limit" v-model.number="form.fail_limit" type="number" min="0" max="1000000" step="1">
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

      <div class="form-actions">
        <button class="btn btn-primary" type="submit" :disabled="submitting || (!isEdit && (!form.script_id || previewLoading || (!!preview && !preview.supported)))">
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
@media (max-width: 720px) {
  .form-grid { grid-template-columns: 1fr; }
  .form-grid .span-2 { grid-column: span 1; }
}
</style>
