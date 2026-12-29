<script setup lang="ts">
import { ref, watch } from "vue";
import { formatNumericValue, isCompleteNumericText } from "../lib/numericInput";

const props = defineProps<{
  value?: number | string | null;
  integer?: boolean;
  disabled?: boolean;
  placeholder?: string;
  ariaLabel?: string;
}>();
const emit = defineEmits<{ input: [value: number | ""] }>();

const text = ref(formatNumericValue(props.value, props.integer));
const focused = ref(false);

const NO_EMIT = Symbol("no-emit");
let lastEmitted: number | "" | typeof NO_EMIT = NO_EMIT;

function comparable(value: unknown): number | "" | null {
  if (value === null || value === undefined || value === "") return "";
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function localComparable(): number | "" | null {
  if (!text.value.trim()) return "";
  if (!isCompleteNumericText(text.value, props.integer)) return null;
  return Number(text.value);
}

watch(() => props.value, (next) => {
  if (!focused.value) {
    text.value = formatNumericValue(next, props.integer);
    return;
  }
  const incoming = comparable(next);
  const local = localComparable();
  const echoOfEmitted = lastEmitted !== NO_EMIT && incoming !== null && incoming === lastEmitted;
  const echoOfLocal = local !== null && incoming === local;
  if (!echoOfEmitted && !echoOfLocal) text.value = formatNumericValue(next, props.integer);
});

function onInput(event: Event) {
  const raw = (event.target as HTMLInputElement).value;
  text.value = raw;
  if (!raw.trim()) {
    lastEmitted = "";
    emit("input", "");
  } else if (isCompleteNumericText(raw, props.integer)) {
    const value = Number(raw.trim());
    lastEmitted = value;
    emit("input", value);
  }
}

function onFocus() {
  focused.value = true;
}

function onBlur() {
  focused.value = false;
  if (!text.value.trim()) {
    text.value = "";
    if (props.value !== "") {
      lastEmitted = "";
      emit("input", "");
    }
  } else if (isCompleteNumericText(text.value, props.integer)) {
    const value = Number(text.value.trim());
    text.value = Object.is(value, -0) ? "-0" : String(value);
  } else {
    text.value = formatNumericValue(props.value, props.integer);
  }
}
</script>

<template>
  <input
    type="text"
    :inputmode="integer ? 'numeric' : 'decimal'"
    :value="text"
    :disabled="disabled"
    :placeholder="placeholder"
    :aria-label="ariaLabel"
    @input="onInput"
    @focus="onFocus"
    @blur="onBlur"
  >
</template>
