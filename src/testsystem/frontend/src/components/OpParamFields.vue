<script setup lang="ts">
import type { CarveraParamSpec } from "../lib/constants";
import DeviceGcodeSelect from "./DeviceGcodeSelect.vue";
import NumericInput from "./NumericInput.vue";

const props = withDefaults(defineProps<{
  op: string;
  specs: CarveraParamSpec[];
  values: Record<string, any>;
  disabled?: boolean;
  pickerActive?: boolean;
}>(), { disabled: false, pickerActive: true });

const emit = defineEmits<{
  (event: "input", spec: CarveraParamSpec, ev: Event): void;
  (event: "updateValue", spec: CarveraParamSpec, value: string | number): void;
  (event: "pick", spec: CarveraParamSpec): void;
}>();

function shortLabel(spec: CarveraParamSpec): string {
  return spec.label.replace(/（[^（）]*）/g, "").trim();
}
function valueOf(spec: CarveraParamSpec, values: Record<string, any>): string {
  const value = values[spec.key];
  if (value === undefined) {
    if (spec.bool) return String(Boolean(spec.boolDefault));
    if (spec.options) return spec.options[0].value;
    return "";
  }
  return String(value);
}
function isWide(spec: CarveraParamSpec): boolean {
  return !!spec.picker || !!spec.localPicker || ["key", "value", "dst", "src", "ssid", "password", "command", "frame", "content", "expected"].includes(spec.key);
}
function isRequired(spec: CarveraParamSpec): boolean {
  if (spec.requiredWhen) return Boolean(props.values[spec.requiredWhen]);
  return Boolean(spec.required);
}
</script>

<template>
  <div class="op-params">
    <label v-for="spec in specs" :key="spec.key" class="op-param" :class="{ wide: isWide(spec) }">
      <span :title="spec.label">{{ shortLabel(spec) }}<b v-if="isRequired(spec)" class="req-star">*</b></span>
      <select v-if="spec.options" class="mk-ctl" :value="valueOf(spec, values)" :disabled="disabled" @change="emit('input', spec, $event)">
        <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
      </select>
      <select v-else-if="spec.bool" class="mk-ctl" :value="valueOf(spec, values)" :disabled="disabled" @change="emit('input', spec, $event)">
        <option value="true">是</option><option value="false">否</option>
      </select>
      <DeviceGcodeSelect
        v-else-if="spec.picker === 'file'"
        :model-value="values[spec.key] === undefined ? '' : String(values[spec.key])"
        :active="pickerActive"
        :disabled="disabled"
        @update:model-value="emit('updateValue', spec, $event)"
      />
      <span v-else-if="spec.localPicker" class="mk-pick">
        <input class="mk-ctl" type="text" :value="valueOf(spec, values)" :disabled="disabled" spellcheck="false" @input="emit('input', spec, $event)">
        <button type="button" class="btn btn-secondary btn-small" :disabled="disabled" @click="emit('pick', spec)">浏览…</button>
      </span>
      <NumericInput
        v-else-if="spec.number"
        class="mk-ctl"
        :value="values[spec.key] ?? ''"
        step="any"
        :title="spec.label"
        :aria-label="shortLabel(spec)"
        :disabled="disabled"
        @input="emit('updateValue', spec, $event)"
      />
      <input v-else class="mk-ctl" type="text" :title="spec.label" :value="valueOf(spec, values)" :disabled="disabled" @input="emit('input', spec, $event)">
    </label>
  </div>
</template>

<style scoped>
.op-params { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 8px; margin-top: 6px; width: 100%; }
.op-param { display: flex; flex-direction: column; gap: 3px; min-width: 0; color: var(--text-3); font-size: 10.5px; }
.op-param.wide { grid-column: 1 / -1; }
.op-param > span:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.req-star { color: var(--fail); font-weight: 700; }
.op-param .mk-ctl { min-width: 0; width: 100%; height: 28px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12px; font-family: inherit; color-scheme: dark; outline: none; transition: border-color .12s, box-shadow .12s; }
.op-param .mk-ctl:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }
.op-param .mk-ctl:disabled { opacity: .55; cursor: not-allowed; }
.op-param select.mk-ctl { cursor: pointer; }
.op-param .mk-pick { display: flex; align-items: center; gap: 5px; width: 100%; }
.op-param .mk-pick .mk-ctl { flex: 1; min-width: 0; }
</style>
