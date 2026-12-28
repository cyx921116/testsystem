<script setup lang="ts">
/**
 * 测试项的通讯项选择：选好通讯协议后，在这里选用该类型下的某个通讯项（内置项或自定义项），
 * 并显示它的连接 / 下发 / 响应摘要；可跳到通讯配置页修改参数，或就地新建一个通讯项。
 */
import { computed } from "vue";
import { useRouter } from "vue-router";
import { protocolLabel } from "../lib/constants";
import { commItems, commItemsFor, openCommItemCreator } from "../stores/commItems";
import { hubMode } from "../stores/hubMode";
import { hasFeature } from "../stores/session";

const props = defineProps<{ protocol: string; comm?: string }>();
const emit = defineEmits<{ change: [comm: string] }>();

/** 能否修改通讯配置：没有“通讯配置”功能的账号只看得见摘要，不显示跳转与新建。 */
const canConfigure = computed(() =>
  hubMode.enabled ? !hubMode.cloud && hasFeature("scripts") : hasFeature("protocols"));

const router = useRouter();

const items = computed(() => commItemsFor(props.protocol));
const custom = computed(() => items.value.filter((item) => !item.builtin));
const builtinItems = computed(() => items.value.filter((item) => item.builtin));
/** 默认内置项：名字就是协议类型（如 modbus）；同协议下其它内置项（如预置的“光栅尺通讯”）也列入下拉。 */
const builtin = computed(() => builtinItems.value.find((item) => item.name === props.protocol) || builtinItems.value[0]);
const extraOptions = computed(() => [
  ...builtinItems.value.filter((item) => item !== builtin.value),
  ...custom.value,
]);
const selected = computed(() => (props.comm ? items.value.find((item) => item.name === props.comm) : undefined));
/** 引用的通讯项已不在列表里（被删除，或类型不一致）：标红提示重新选择。 */
const missing = computed(() => commItems.loaded && !!props.comm && !selected.value);
/** 摘要展示对象：选中的通讯项；没选时是该协议的内置项。引用的通讯项已不存在时不展示内置项的摘要，免得张冠李戴。 */
const shown = computed(() => selected.value || (missing.value ? undefined : builtin.value));

function onChange(event: Event) {
  emit("change", (event.target as HTMLSelectElement).value);
}

/** 跳到通讯配置页修改参数；流程有未保存修改时由流程编排页的路由守卫统一确认。 */
function openConfig() {
  if (hubMode.enabled) {
    router.push({ path: "/comm-items" });
    return;
  }
  router.push({ path: "/protocols", query: { name: props.comm || props.protocol } });
}

function createItem() {
  if (hubMode.enabled) {
    router.push({ path: "/comm-items" });
    return;
  }
  openCommItemCreator({ protocol: props.protocol, onCreated: (item) => emit("change", item.name) });
}
</script>

<template>
  <div class="comm-picker">
    <label class="pilot-field">
      <span>通讯项</span>
      <select :value="comm || ''" @change="onChange">
        <option value="">{{ builtin ? `默认（${builtin.label}）` : "默认通讯项" }}</option>
        <option v-for="item in extraOptions" :key="item.name" :value="item.name">{{ item.label }}（{{ item.name }}）</option>
        <option v-if="missing" :value="comm">{{ comm }}（已不存在）</option>
      </select>
      <small class="pilot-field-hint">{{ hubMode.enabled ? "连接参数与信号点表在各终端「通讯配置」里填；这里选定流程引用的通讯项名字与协议。" : "同一种协议可以建多个通讯项（如两个串口），这里决定本测试项实际连哪一个。" }}</small>
    </label>
    <div v-if="shown" class="comm-summary">
      <span><b>连接</b>{{ shown.summary?.connection || `${protocolLabel(shown.protocol)} · 参数在终端设置` }}</span>
      <span v-if="shown.summary?.send"><b>下发</b>{{ shown.summary.send }}</span>
      <span v-if="shown.summary?.receive"><b>响应</b>{{ shown.summary.receive }}</span>
    </div>
    <p v-if="missing" class="comm-missing">通讯项 {{ comm }} 已不存在，请重新选择；保存流程时会提示校验失败。</p>
    <div v-if="canConfigure && hubMode.enabled" class="comm-links">
      <button type="button" class="text-button" @click="createItem">到「通讯项目录」新建 / 管理通讯项</button>
    </div>
    <div v-else-if="canConfigure" class="comm-links">
      <button type="button" class="text-button" @click="openConfig">修改通讯配置</button>
      <button type="button" class="text-button" @click="createItem">+ 新建通讯项（{{ protocolLabel(protocol) }}）</button>
    </div>
  </div>
</template>

<style scoped>
.comm-picker { min-width: 0; }
.comm-summary { display: grid; gap: 3px; margin: -2px 0 6px; padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-3); font-size: 11px; line-height: 1.5; overflow-wrap: anywhere; }
.comm-summary span { display: flex; gap: 8px; color: var(--text-2); }
.comm-summary b { flex: none; width: 2.5em; color: var(--text-3); font-weight: 600; }
.comm-missing { margin: 0 0 6px; padding: 7px 10px; border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11px; line-height: 1.5; }
.comm-links { display: flex; flex-wrap: wrap; gap: 4px 14px; }
</style>
