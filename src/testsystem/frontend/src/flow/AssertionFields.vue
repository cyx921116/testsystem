<script setup lang="ts">
/** 断言字段表单：配置判定操作符与期望值（单值/区间/列表），支持变量引用。 */
import { computed } from "vue";
import NumericInput from "../components/NumericInput.vue";
import { operatorLabels } from "./types";
import type { Assertion } from "./types";
import VariablePicker from "./VariablePicker.vue";

/** 断言/条件编辑字段组：按操作符切换期望值输入形态（区间双输入、数值、文本）。 */
const props = defineProps<{ value: Assertion; protocol?: string; comm?: string }>();
const emit = defineEmits<{ change: [value: Assertion] }>();

const assertion = computed<Assertion>(() => props.value || { actual: "${response}", operator: "equals", expected: "PASS" });
const bounds = computed<unknown[]>(() => (Array.isArray(assertion.value.expected) ? [...assertion.value.expected] : [0, 1]));
const numeric = computed(() => ["gt", "gte", "lt", "lte"].includes(assertion.value.operator));

function update(patch: Partial<Assertion>) {
  emit("change", { ...assertion.value, ...patch });
}

function onOperatorChange(event: Event) {
  const operator = (event.target as HTMLSelectElement).value;
  const next: Assertion = { ...assertion.value, operator };
  if (operator === "between" && !Array.isArray(next.expected)) next.expected = [0, 1];
  if (operator !== "between" && Array.isArray(next.expected)) next.expected = "";
  if (["gt", "gte", "lt", "lte"].includes(operator)) {
    const n = Number(next.expected);
    if (next.expected === "" || next.expected == null || !Number.isFinite(n)) next.expected = 0;
  }
  emit("change", next);
}

function updateBound(index: number, value: number | "") {
  const next = [...bounds.value];
  next[index] = value;
  update({ expected: next });
}

/** 输入文本智能转型：纯十进制数字转 Number，其余保持字符串。 */
function decimalOrText(text: string): unknown {
  const trimmed = text.trim();
  return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed) ? Number(trimmed) : text;
}

function onExpectedInput(event: Event) {
  update({ expected: (event.target as HTMLInputElement).value });
}

function onExpectedCommit(event: Event) {
  update({ expected: decimalOrText((event.target as HTMLInputElement).value) });
}
</script>

<template>
  <div class="pilot-assertion-fields">
    <label class="pilot-field">
      <span>实际值 / 变量</span>
      <span class="pilot-token-wrap">
        <input :value="String(assertion.actual ?? '')" @input="update({ actual: ($event.target as HTMLInputElement).value })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ actual: token })" />
      </span>
      <small class="pilot-field-hint">直接填变量路径（response、flash_result.ok），也支持 ${response} 模板写法；点「＋变量」可从流程变量和设备信号里选</small>
    </label>
    <label class="pilot-field">
      <span>判断方式</span>
      <select :value="assertion.operator" @change="onOperatorChange">
        <option v-for="(label, key) in operatorLabels" :key="key" :value="key">{{ label }}</option>
      </select>
    </label>
    <div v-if="assertion.operator === 'between'" class="pilot-field-grid">
      <label class="pilot-field"><span>十进制下限</span><NumericInput :value="(bounds[0] as number | string | undefined)" placeholder="0" @input="updateBound(0, $event)" /></label>
      <label class="pilot-field"><span>十进制上限</span><NumericInput :value="(bounds[1] as number | string | undefined)" placeholder="1" @input="updateBound(1, $event)" /></label>
    </div>
    <label v-if="!['truthy', 'exists', 'between'].includes(assertion.operator)" class="pilot-field">
      <span>{{ numeric ? "十进制期望值" : "期望值 / 变量" }}</span>
      <span class="pilot-token-wrap">
        <NumericInput v-if="numeric" :value="(assertion.expected as number | string | null | undefined)" @input="update({ expected: $event })" />
        <input v-else type="text" :value="String(assertion.expected ?? '')" @input="onExpectedInput" @change="onExpectedCommit">
        <VariablePicker v-if="!numeric" :protocol="protocol" :comm="comm" @pick="(token: string) => update({ expected: token })" />
      </span>
    </label>
  </div>
</template>
