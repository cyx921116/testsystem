<script setup lang="ts">
/**
 * 测试项模板向导：选好模板后只填两三个关键输入（指令、变量名、期望值），
 * 点「生成测试项」按模板生成带动作的测试项并插入流程，细项再在卡片里改。
 */
import { computed, ref, watch } from "vue";
import { protocolLabels } from "../lib/constants";
import AppModal from "../components/AppModal.vue";
import { createTestFromTemplate } from "./templates";
import type { StepTemplate } from "./templates";
import type { FlowNode } from "./types";

const props = defineProps<{
  open: boolean;
  template: StepTemplate | null;
  protocol: string;
  comm?: string;
}>();
const emit = defineEmits<{ close: []; submit: [node: FlowNode] }>();

const name = ref("");
const command = ref("");
const saveAs = ref("");
const expected = ref("");
const lower = ref<string | number>("");
const upper = ref<string | number>("");
const pattern = ref("([\\d.]+)");
const valueVar = ref("value");
const message = ref("");
const variable = ref("");
const delayMs = ref<string | number>("1000");
const firmware = ref("");
const operation = ref("");
const error = ref("");

const templateId = computed(() => props.template?.id || "blank");

function reset() {
  const tpl = props.template;
  if (!tpl) return;
  name.value = tpl.nodeName;
  command.value = templateId.value === "voltage_range" || templateId.value === "extract_range" ? "AT+VOLTAGE?" : "AT+TEST?";
  saveAs.value = templateId.value === "voltage_range" ? "voltage" : "response";
  expected.value = "PASS";
  lower.value = templateId.value === "voltage_range" || templateId.value === "extract_range" ? "11.5" : "";
  upper.value = templateId.value === "voltage_range" || templateId.value === "extract_range" ? "12.5" : "";
  pattern.value = "([\\d.]+)";
  valueVar.value = "voltage";
  message.value = templateId.value === "confirm" ? "请确认后继续" : "请输入读数";
  variable.value = templateId.value === "input" ? "manual_value" : "value";
  delayMs.value = "1000";
  firmware.value = "";
  operation.value = "";
  error.value = "";
}

watch(() => [props.open, props.template?.id], ([open]) => {
  if (open) reset();
});

function numberField(raw: unknown, label: string): number {
  const text = String(raw ?? "").trim();
  const value = Number(text);
  if (text === "" || !Number.isFinite(value)) throw new Error(`请填写有效的${label}`);
  return value;
}

function submit() {
  const tpl = props.template;
  if (!tpl) return;
  error.value = "";
  try {
    const node = createTestFromTemplate(tpl.id, props.protocol, props.comm);
    node.name = name.value.trim() || tpl.nodeName;
    const actions = node.actions || [];
    if (tpl.id === "request_assert") {
      const save = saveAs.value.trim() || "response";
      actions[0] = { ...actions[0], data: command.value.trim() || "AT+TEST?", save_as: save };
      actions[1] = { ...actions[1], actual: `\${${save}}`, operator: "equals", expected: expected.value.trim() || "PASS" };
    } else if (tpl.id === "voltage_range") {
      const save = saveAs.value.trim() || "voltage";
      const low = numberField(lower.value, "下限");
      const high = numberField(upper.value, "上限");
      if (low > high) throw new Error("下限不能大于上限");
      actions[0] = { ...actions[0], data: command.value.trim() || "AT+VOLTAGE?", save_as: save };
      actions[1] = { ...actions[1], actual: `\${${save}}`, operator: "between", expected: [low, high] };
    } else if (tpl.id === "extract_range") {
      const save = saveAs.value.trim() || "response";
      const varName = valueVar.value.trim() || "voltage";
      const low = numberField(lower.value, "下限");
      const high = numberField(upper.value, "上限");
      if (low > high) throw new Error("下限不能大于上限");
      if (!pattern.value.trim()) throw new Error("请填写提取正则");
      actions[0] = { ...actions[0], data: command.value.trim() || "AT+VOLTAGE?", save_as: save };
      actions[1] = {
        type: "extract", source: `\${${save}}`, pattern: pattern.value.trim(), variable: varName,
      };
      actions[2] = { type: "assert", actual: `\${${varName}}`, operator: "between", expected: [low, high] };
    } else if (tpl.id === "delay") {
      actions[0] = { type: "sleep", duration_ms: numberField(delayMs.value, "延时毫秒数") };
    } else if (tpl.id === "confirm") {
      actions[0] = { ...actions[0], message: message.value.trim() || "请确认后继续" };
    } else if (tpl.id === "input") {
      actions[0] = {
        ...actions[0],
        message: message.value.trim() || "请输入读数",
        variable: variable.value.trim() || "manual_value",
      };
    } else if (tpl.id === "flash") {
      actions[0] = {
        ...actions[0],
        firmware: firmware.value.trim(),
        save_as: saveAs.value.trim() || "flash_result",
      };
    } else if (tpl.id === "execute") {
      actions[0] = {
        ...actions[0],
        operation: operation.value.trim() || "status",
        save_as: saveAs.value.trim() || "result",
      };
    }
    node.actions = actions;
    emit("submit", node);
  } catch (err) {
    error.value = (err as Error).message;
  }
}
</script>

<template>
  <AppModal
    :open="open && !!template"
    :title="`新建测试项 · ${template?.name || ''}`"
    eyebrow="模板向导"
    width="520px"
    @close="emit('close')"
  >
    <p class="template-hint">{{ template?.description }}。只需填写关键输入，生成后可在右侧详情面板继续调整。</p>
    <label class="pilot-field">
      <span>测试项名称</span>
      <input v-model="name" maxlength="120" placeholder="测试项名称">
    </label>
    <p class="template-protocol">
      通讯协议：<strong>{{ protocolLabels[protocol] || protocol }}</strong>
      <small>默认沿用上一项；生成后可在卡片里修改</small>
    </p>

    <template v-if="templateId === 'request_assert'">
      <label class="pilot-field">
        <span>发送指令</span>
        <input v-model="command" placeholder="如 AT+TEST?" spellcheck="false">
      </label>
      <div class="pilot-field-grid">
        <label class="pilot-field">
          <span>应答保存为变量</span>
          <input v-model="saveAs" placeholder="response" spellcheck="false">
        </label>
        <label class="pilot-field">
          <span>期望应答</span>
          <input v-model="expected" placeholder="PASS">
        </label>
      </div>
    </template>

    <template v-else-if="templateId === 'voltage_range' || templateId === 'extract_range'">
      <label class="pilot-field">
        <span>发送指令</span>
        <input v-model="command" placeholder="如 AT+VOLTAGE?" spellcheck="false">
      </label>
      <div class="pilot-field-grid">
        <label class="pilot-field">
          <span>{{ templateId === "extract_range" ? "原始应答保存为变量" : "数值保存为变量" }}</span>
          <input v-model="saveAs" placeholder="voltage" spellcheck="false">
        </label>
        <label v-if="templateId === 'extract_range'" class="pilot-field">
          <span>提取正则</span>
          <input v-model="pattern" class="mono" placeholder="([\d.]+)" spellcheck="false">
        </label>
        <label v-else class="pilot-field">
          <span>下限</span>
          <input v-model="lower" type="number" step="any" placeholder="11.5">
        </label>
      </div>
      <template v-if="templateId === 'extract_range'">
        <div class="pilot-field-grid">
          <label class="pilot-field">
            <span>提取结果保存为变量</span>
            <input v-model="valueVar" placeholder="voltage" spellcheck="false">
          </label>
          <label class="pilot-field">
            <span>下限</span>
            <input v-model="lower" type="number" step="any" placeholder="11.5">
          </label>
        </div>
      </template>
      <label class="pilot-field">
        <span>上限</span>
        <input v-model="upper" type="number" step="any" placeholder="12.5">
      </label>
    </template>

    <template v-else-if="templateId === 'delay'">
      <label class="pilot-field">
        <span>延时（毫秒）</span>
        <input v-model="delayMs" type="number" min="0" step="1" placeholder="1000">
      </label>
    </template>

    <template v-else-if="templateId === 'confirm'">
      <label class="pilot-field">
        <span>弹窗提示文字</span>
        <textarea v-model="message" rows="2" placeholder="请确认后继续" />
      </label>
    </template>

    <template v-else-if="templateId === 'input'">
      <label class="pilot-field">
        <span>弹窗提示文字</span>
        <textarea v-model="message" rows="2" placeholder="请输入读数" />
      </label>
      <label class="pilot-field">
        <span>输入值保存为变量</span>
        <input v-model="variable" placeholder="manual_value" spellcheck="false">
      </label>
    </template>

    <template v-else-if="templateId === 'flash'">
      <label class="pilot-field">
        <span>固件名称（可留空，生成后在选择框里选）</span>
        <input v-model="firmware" placeholder="如 MainBoard" spellcheck="false">
      </label>
      <label class="pilot-field">
        <span>烧录结果保存为变量</span>
        <input v-model="saveAs" placeholder="flash_result" spellcheck="false">
      </label>
    </template>

    <template v-else-if="templateId === 'execute'">
      <label class="pilot-field">
        <span>设备操作名</span>
        <input v-model="operation" placeholder="如 status / read_holding_registers" spellcheck="false">
      </label>
      <label class="pilot-field">
        <span>结果保存为变量</span>
        <input v-model="saveAs" placeholder="result" spellcheck="false">
      </label>
    </template>

    <template v-else-if="templateId === 'read_signals'">
      <p class="pilot-inspector-note">生成后在卡片里点「读取设备信号」动作，勾选要读取的信号即可。</p>
    </template>

    <p v-if="error" class="template-error" role="alert">{{ error }}</p>

    <template #footer>
      <span class="note">生成后会选中这个节点，可在右侧详情面板修改更多字段</span>
      <button class="btn btn-ghost" type="button" @click="emit('close')">取消</button>
      <button class="btn btn-primary" type="button" @click="submit">生成测试项</button>
    </template>
  </AppModal>
</template>

<style scoped>
.template-hint { margin: 0 0 12px; color: var(--text-2); font-size: 12px; line-height: 1.6; }
.template-protocol { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px; margin: -2px 0 12px; color: var(--text-2); font-size: 11.5px; }
.template-protocol small { color: var(--text-3); font-size: 10.5px; }
.template-error { margin: 8px 0 0; color: var(--fail); font-size: 12px; }
.mono { font-family: var(--mono); }
</style>
