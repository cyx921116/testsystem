<script setup lang="ts">
/**
 * 设备信号多选（“读取设备信号”动作的字段）：按分组列出通讯项的目录（内置 + 自定义点表），
 * 支持搜索、整组全选/清空，并在已选里标出“目录里已不存在的键”（通讯项改过点表）。
 */
import { computed, ref, watch } from "vue";
import type { SignalInfo } from "../lib/types";
import { loadCommSignals } from "../stores/commSignals";
import { hubMode } from "../stores/hubMode";

const props = defineProps<{ comm: string; protocol?: string; value: string[] }>();
const emit = defineEmits<{ change: [keys: string[]] }>();

const name = computed(() => String(props.comm || props.protocol || ""));
const items = ref<SignalInfo[]>([]);
const loading = ref(false);
const error = ref("");
const filter = ref("");

const selected = computed(() => new Set(props.value || []));

async function load(force = false) {
  if (hubMode.enabled || !name.value) {
    items.value = [];
    loading.value = false;
    error.value = "";
    return;
  }
  loading.value = true;
  error.value = "";
  try {
    items.value = await loadCommSignals(name.value, force);
  } catch (err) {
    items.value = [];
    error.value = (err as Error).message;
  } finally {
    loading.value = false;
  }
}

watch(name, () => load(), { immediate: true });

const groups = computed(() => {
  const keyword = filter.value.trim().toLowerCase();
  const grouped = new Map<string, SignalInfo[]>();
  items.value.forEach((item) => {
    if (keyword && !`${item.label} ${item.key} ${item.group} ${item.unit}`.toLowerCase().includes(keyword)) return;
    const list = grouped.get(item.group || "其它") || [];
    list.push(item);
    grouped.set(item.group || "其它", list);
  });
  return [...grouped.entries()];
});

const unknownKeys = computed(() => {
  const known = new Set(items.value.map((item) => item.key));
  return (props.value || []).filter((key) => !known.has(key));
});

const total = computed(() => items.value.length);
const filtering = computed(() => Boolean(filter.value.trim()));

function emitKeys(keys: string[]) {
  emit("change", keys);
}

function toggle(key: string) {
  const next = new Set(props.value || []);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  emitKeys([...next]);
}

function allSelected(list: SignalInfo[]): boolean {
  const current = selected.value;
  return list.length > 0 && list.every((item) => current.has(item.key));
}

function toggleGroup(list: SignalInfo[]) {
  const next = new Set(props.value || []);
  if (allSelected(list)) list.forEach((item) => next.delete(item.key));
  else list.forEach((item) => next.add(item.key));
  emitKeys([...next]);
}

function clearAll() {
  emitKeys([]);
}

function removeUnknown(key: string) {
  emitKeys((props.value || []).filter((item) => item !== key));
}

function labelOf(key: string): string {
  return items.value.find((item) => item.key === key)?.label || key;
}

// Hub 控制台不保存各终端的信号点表：只维护流程里已选/手输的信号键名（键名规则与后端 SIGNAL_KEY_PATTERN 一致）
const hubKeyInput = ref("");
const hubKeyError = ref("");
const SIGNAL_KEY_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;

function addHubKey() {
  const key = hubKeyInput.value.trim();
  hubKeyError.value = "";
  if (!SIGNAL_KEY_RE.test(key)) {
    hubKeyError.value = "键名需以字母或下划线开头，只含字母、数字、下划线（最长 64 位）";
    return;
  }
  if ((props.value || []).includes(key)) {
    hubKeyError.value = `信号 ${key} 已在列表里`;
    return;
  }
  if ((props.value || []).length >= 64) {
    hubKeyError.value = "最多选择 64 个设备信号";
    return;
  }
  emitKeys([...(props.value || []), key]);
  hubKeyInput.value = "";
}
</script>

<template>
  <div class="signal-selector">
    <template v-if="hubMode.enabled">
      <div class="signal-selector-head">
        <strong>设备信号</strong><small>已选 {{ (value || []).length }} / 64</small><span />
        <button v-if="(value || []).length && !hubMode.cloud" type="button" class="signal-selector-clear" @click="clearAll">清空</button>
      </div>
      <p class="signal-selector-note">
        信号点表在各终端的「通讯配置」里维护。这里保留并编辑流程勾选的信号键名，不会把未加载目录的键误报为“已不存在”。
      </p>
      <div class="signal-hub-tags">
        <span v-for="key in (value || [])" :key="key" class="signal-hub-tag">
          <code>{{ key }}</code>
          <button type="button" :title="`移除 ${key}`" :aria-label="`移除 ${key}`" @click="removeUnknown(key)">×</button>
        </span>
        <span v-if="!(value || []).length" class="signal-selector-note">尚未选择信号</span>
      </div>
      <form v-if="!hubMode.cloud" class="signal-hub-add" @submit.prevent="addHubKey">
        <input v-model="hubKeyInput" class="signal-selector-filter" placeholder="输入信号键名后添加" spellcheck="false" aria-label="信号键名">
        <button type="submit" class="btn btn-secondary btn-small" :disabled="!hubKeyInput.trim()">添加</button>
      </form>
      <p v-if="hubKeyError" class="signal-selector-note error">{{ hubKeyError }}</p>
    </template>
    <template v-else>
    <div class="signal-selector-head">
      <strong>设备信号</strong>
      <small v-if="!loading && !error">已选 {{ (value || []).length }} / {{ total }}</small>
      <input v-model="filter" class="signal-selector-filter" placeholder="搜索：主轴 / 坐标 / mpos …" spellcheck="false" autocomplete="off">
      <button v-if="(value || []).length" type="button" class="signal-selector-clear" @click="clearAll">清空</button>
    </div>

    <div v-if="loading" class="signal-selector-note">正在加载信号目录…</div>
    <div v-else-if="error" class="signal-selector-note error">
      信号目录加载失败：{{ error }}
      <button type="button" class="text-button" @click="load(true)">重试</button>
    </div>
    <div v-else-if="!total" class="signal-selector-note">
      当前通讯项还没有可用信号。Carvera 协议自带内置信号；其它协议可到「通讯配置 → 设备信号（点表）」添加自定义信号。
    </div>

    <template v-else>
      <div v-if="unknownKeys.length" class="signal-selector-note warning">
        这些信号在通讯项目录里已不存在：<code v-for="key in unknownKeys" :key="key">{{ key }}</code>
        <button type="button" class="text-button" @click="unknownKeys.forEach(removeUnknown)">移除无效项</button>
      </div>

      <div v-if="filtering && !groups.length" class="signal-selector-note">没有匹配的信号</div>

      <div v-for="[group, list] in groups" :key="group" class="signal-selector-group">
        <label class="signal-selector-group-head">
          <input type="checkbox" :checked="allSelected(list)" @change="toggleGroup(list)">
          <strong>{{ group }}</strong>
          <small>{{ list.length }}</small>
        </label>
        <div class="signal-selector-options">
          <label v-for="item in list" :key="item.key" class="signal-selector-option">
            <input type="checkbox" :checked="selected.has(item.key)" @change="toggle(item.key)">
            <span class="signal-selector-label">{{ item.label }}</span>
            <code>{{ item.key }}</code>
            <small v-if="item.unit">{{ item.unit }}</small>
            <em v-if="item.builtin">内置</em>
          </label>
        </div>
      </div>
    </template>
    </template>

    <p v-if="(value || []).length" class="signal-selector-value">
      执行时写入：
      <code v-for="key in value" :key="key">${signals.{{ key }}}（{{ labelOf(key) }}）</code>
    </p>
  </div>
</template>

<style scoped>
.signal-selector { margin-bottom: 10px; padding: 9px 10px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); }
.signal-selector-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.signal-selector-head strong { flex: none; color: var(--text-2); font-size: 11.5px; }
.signal-selector-head small { flex: none; color: var(--text-3); font-size: 10.5px; }
.signal-selector-filter { flex: 1; min-width: 80px; padding: 5px 7px; border: 1px solid var(--border-strong); border-radius: 5px; background: var(--input-bg); color: var(--text); font-size: 11px; outline: none; }
.signal-selector-filter:focus { border-color: var(--primary); }
.signal-selector-clear { padding: 3px 6px; border: 1px solid var(--border-strong); border-radius: 5px; background: transparent; color: var(--text-3); font-size: 10px; cursor: pointer; }
.signal-selector-clear:hover { color: var(--fail); border-color: var(--fail); }
.signal-selector-note { padding: 4px 2px 7px; color: var(--text-3); font-size: 10.5px; line-height: 1.6; }
.signal-selector-note.error { color: var(--fail); }
.signal-selector-note.warning { color: var(--warning); }
.signal-hub-tags { display: flex; flex-wrap: wrap; gap: 5px; margin: 4px 0 7px; }
.signal-hub-tag { display: inline-flex; align-items: center; gap: 5px; padding: 2px 4px 2px 7px; border: 1px solid var(--border-strong); border-radius: 5px; background: var(--surface-3); font-size: 11px; }
.signal-hub-tag code { color: var(--text); font: 11px var(--mono); }
.signal-hub-tag button { color: var(--text-3); padding: 0 3px; font-size: 13px; line-height: 1; }
.signal-hub-tag button:hover { color: var(--fail); }
.signal-hub-add { display: flex; align-items: center; gap: 6px; }
.signal-hub-add .signal-selector-filter { flex: 1; }
.signal-selector-note code { margin: 0 4px; font-size: 10px; }
.signal-selector-group { margin-bottom: 7px; }
.signal-selector-group-head { display: flex; align-items: center; gap: 6px; padding: 3px 2px; color: var(--text-2); font-size: 10.5px; cursor: pointer; }
.signal-selector-group-head small { color: var(--text-3); font-weight: 400; }
.signal-selector-options { display: grid; grid-template-columns: 1fr 1fr; gap: 1px 8px; padding-left: 2px; max-height: 230px; overflow-y: auto; }
.signal-selector-option { display: flex; align-items: center; gap: 5px; padding: 2px 4px; border-radius: 4px; color: var(--text-2); font-size: 11px; cursor: pointer; }
.signal-selector-option:hover { background: var(--surface-3); }
.signal-selector-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.signal-selector-option code { color: var(--text-3); font-size: 9.5px; }
.signal-selector-option small { color: var(--text-3); font-size: 9.5px; }
.signal-selector-option em { padding: 0 3px; border-radius: 3px; color: var(--primary-strong); background: var(--primary-soft); font-size: 8.5px; font-style: normal; }
.signal-selector-value { margin: 6px 0 0; color: var(--text-3); font-size: 10.5px; line-height: 1.7; }
.signal-selector-value code { margin: 0 4px; color: var(--text-2); font-size: 10px; }
</style>
