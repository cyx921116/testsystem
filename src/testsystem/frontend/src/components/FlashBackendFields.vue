<script setup lang="ts">
/** 烧录后端的连接参数表单（烧录台行内参数弹窗、命名通道编辑器共用）。
 *
 * 字段定义来自 lib/flashBackends，表单对象由父组件持有并直接修改；
 * 串口类字段用本机串口下拉，刷新按钮抛给父组件处理。
 */
import type { BackendField } from "../lib/flashBackends";
import type { SerialPortInfo } from "../lib/types";

const props = withDefaults(
  defineProps<{
    fields: BackendField[];
    form: Record<string, any>;
    serialPorts: SerialPortInfo[];
    /** 是否展开 advanced 字段（工具路径/超时等） */
    showAdvanced?: boolean;
    /** 同一页面可能渲染多份表单，用前缀避免 id 冲突 */
    idPrefix?: string;
  }>(),
  { showAdvanced: false, idPrefix: "flash-field" },
);

defineEmits<{ refreshPorts: [] }>();

function fieldId(field: BackendField): string {
  return `${props.idPrefix}-${field.key}`;
}
</script>

<template>
  <div class="backend-fields" :class="{ 'show-advanced': showAdvanced }">
    <template v-for="field in fields" :key="field.key">
      <div v-if="field.type === 'checkbox'" class="checkbox-field" :class="{ advanced: field.advanced }">
        <input :id="fieldId(field)" v-model="form[field.key]" type="checkbox">
        <label :for="fieldId(field)">{{ field.label }}</label>
        <small v-if="field.help">{{ field.help }}</small>
      </div>
      <div v-else class="field" :class="{ advanced: field.advanced }">
        <label :for="fieldId(field)">{{ field.label }}{{ field.required ? " *" : "" }}</label>
        <select v-if="field.serialPort" :id="fieldId(field)" v-model="form[field.key]">
          <option value="" disabled>选择本机串口</option>
          <option v-if="form[field.key] && !serialPorts.some((port) => port.device === form[field.key])" :value="form[field.key]">
            {{ form[field.key] }}（当前未检测到）
          </option>
          <option v-for="port in serialPorts" :key="port.device" :value="port.device">
            {{ port.device }}{{ port.description ? ` · ${port.description}` : "" }}
          </option>
        </select>
        <select v-else-if="field.type === 'select'" :id="fieldId(field)" v-model="form[field.key]">
          <option v-for="option in field.options" :key="option.value" :value="option.value">{{ option.label }}</option>
        </select>
        <input
          v-else
          :id="fieldId(field)"
          v-model="form[field.key]"
          :type="field.type === 'number' ? 'number' : 'text'"
          :placeholder="field.placeholder || ''"
        >
        <button
          v-if="field.serialPort"
          class="btn btn-small btn-ghost serial-refresh"
          type="button"
          @click="$emit('refreshPorts')"
        >刷新串口列表（{{ serialPorts.length }} 个）</button>
        <small v-if="field.help">{{ field.help }}</small>
      </div>
    </template>
  </div>
</template>

<style scoped>
.backend-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(210px, 100%), 1fr)); gap: 12px 16px; align-items: start; }
.backend-fields .advanced { display: none; }
.backend-fields.show-advanced .advanced { display: block; }
/* 复选框：勾选框 + 标题一行，说明文字另起一行（默认的 flex 横排会把说明挤成一长条） */
.backend-fields .checkbox-field {
  display: grid;
  grid-template-columns: 16px minmax(0, 1fr);
  gap: 5px 9px;
  align-items: start;
  min-height: 34px;
  padding-top: 4px;
}
.backend-fields .checkbox-field input { width: 15px; height: 15px; margin-top: 2px; accent-color: var(--primary); }
.backend-fields .checkbox-field label { color: var(--text-2); font-size: 12.5px; font-weight: 600; line-height: 1.5; }
.backend-fields .checkbox-field small { grid-column: 1 / -1; color: var(--text-3); font-size: 12px; line-height: 1.5; }
.serial-refresh { align-self: flex-start; padding-left: 0; }
</style>
