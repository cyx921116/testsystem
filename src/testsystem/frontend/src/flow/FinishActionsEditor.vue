<script setup lang="ts">
/**
 * 流程级运行收尾动作（finish_actions）编辑器：整场运行结束（通过 / 失败 / 终止）后、关闭连接之前执行的动作。
 * 行内编辑样式与测试项的收尾清理动作一致（复用 Inspector 里的全局 pilot-* 样式），区别在：
 * - 运行收尾属于整个流程：通讯项默认取流程里第一个 Carvera 测试项所用的，也可以给单个动作指定 comm；
 * - 禁交互弹窗 / 固件烧录 / 蓝牙配网（整场结束时自动执行，没人守着弹窗）。
 */
import { computed, ref, watch } from "vue";
import { commItems } from "../stores/commItems";
import type { Action } from "./types";
import { actionLabels } from "./types";
import { clone, createAction } from "./model";
import { actionSummary, actionTitle } from "./actionText";
import ActionFields from "./ActionFields.vue";
import TypeAdder from "./TypeAdder.vue";

const props = defineProps<{
  actions: Action[];
  /** 没单独指定 comm 的动作用的通讯项（流程里第一个 Carvera 测试项的通讯项；没有就退回内置项 carvera） */
  defaultComm: string;
  simple?: boolean;
}>();
const emit = defineEmits<{ change: [actions: Action[]] }>();

const FINISH_PROTOCOL = "carvera";
const finishActionLabels = Object.fromEntries(
  Object.entries(actionLabels).filter(([key]) => !["confirm", "input", "camera_view", "flash", "ble_provision"].includes(key)),
);

const active = ref<number | null>(null);
const customComms = computed(() => commItems.items.filter((item) => item.protocol === FINISH_PROTOCOL && !item.builtin));
const defaultCommLabel = computed(() => {
  if (props.defaultComm && props.defaultComm !== FINISH_PROTOCOL) return props.defaultComm;
  const builtin = commItems.items.find((item) => item.protocol === FINISH_PROTOCOL && item.builtin);
  return builtin ? `内置项 ${builtin.name}` : "内置项 carvera";
});

function replace(index: number, updated: Action) {
  const list = props.actions.slice();
  list[index] = updated;
  emit("change", list);
}

function insertAt(index: number, type: string) {
  const list = props.actions.slice();
  list.splice(index, 0, createAction(type, FINISH_PROTOCOL));
  emit("change", list);
  active.value = index;
}

function removeAt(index: number) {
  const list = props.actions.slice();
  list.splice(index, 1);
  emit("change", list);
  if (active.value !== null && active.value >= index) {
    active.value = active.value > 0 ? active.value - 1 : null;
  }
}

function move(index: number, direction: -1 | 1) {
  const target = index + direction;
  if (target < 0 || target >= props.actions.length) return;
  const list = props.actions.slice();
  [list[index], list[target]] = [list[target], list[index]];
  emit("change", list);
  active.value = target;
}

function duplicateAt(index: number) {
  const source = props.actions[index];
  if (!source) return;
  const list = props.actions.slice();
  list.splice(index + 1, 0, clone(source));
  emit("change", list);
  active.value = index + 1;
}

function toggleDisabled(index: number) {
  const item = clone(props.actions[index]);
  if (!item) return;
  if (item.disabled === true) delete item.disabled;
  else item.disabled = true;
  replace(index, item);
}

/** 单个动作的通讯项：留空 = 跟随流程（defaultComm）。 */
function setComm(index: number, comm: string) {
  const item = clone(props.actions[index]);
  if (!item) return;
  if (comm) item.comm = comm;
  else delete item.comm;
  replace(index, item);
}

watch(() => props.actions.length, (count) => {
  if (active.value !== null && active.value >= count) active.value = null;
});
</script>

<template>
  <div class="pilot-inspector-section finish-editor">
    <div class="pilot-section-title"><strong>运行收尾动作</strong><span>整场运行结束（通过 / 失败 / 终止）后执行</span></div>
    <p class="pilot-inspector-note">
      测试项自己的收尾清理漏写、被设备忙拦住或没生效时，整场运行结束前再执行这里的动作把关。
      执行前先等设备把在执行的指令做完（等满仍不停先发 abort，操作员终止时可升级急停）；每条单独限时 10 秒、单条失败不影响其余，结果记在最后一个测试项的打印里；不支持交互弹窗动作。
    </p>
    <div v-if="!actions.length" class="pilot-action-empty">没有动作：整场运行结束后什么都不做。</div>
    <template v-for="(action, index) in actions" :key="`finish-${index}`">
      <div class="pilot-action-editor" :class="{ expanded: active === index, masked: action.disabled === true }">
        <div class="pilot-action-toolbar" :title="active === index ? '收起字段' : '展开字段'" @click="active = active === index ? null : index">
          <span class="pilot-action-summary">
            <i>{{ index + 1 }}</i>
            <span class="pilot-action-caret">{{ active === index ? "▾" : "▸" }}</span>
            <strong>{{ actionTitle(action) }}</strong>
            <small>{{ actionSummary(action) }}</small>
            <span v-if="action.disabled === true" class="pilot-action-masked-chip" title="执行时跳过这个动作；点右侧 ⊘ 恢复">已屏蔽</span>
          </span>
          <div @click.stop>
            <button type="button" class="pilot-action-mask" :class="{ on: action.disabled === true }" :title="action.disabled === true ? '恢复执行这个动作' : '屏蔽这个动作（执行时跳过）'" @click="toggleDisabled(index)">⊘</button>
            <button type="button" title="上移" :disabled="index === 0" @click="move(index, -1)">↑</button>
            <button type="button" title="下移" :disabled="index === actions.length - 1" @click="move(index, 1)">↓</button>
            <button type="button" title="复制" @click="duplicateAt(index)">⧉</button>
            <button type="button" title="删除" @click="removeAt(index)">×</button>
          </div>
        </div>
        <template v-if="active === index">
          <ActionFields
            :action="action"
            :protocol="FINISH_PROTOCOL"
            :comm="String(action.comm || '') || defaultComm"
            :simple="simple"
            @change="(updated) => replace(index, updated)"
          />
          <label class="pilot-field finish-comm">
            <span>通讯项</span>
            <select :value="String(action.comm || '')" @change="setComm(index, ($event.target as HTMLSelectElement).value)">
              <option value="">跟随流程（{{ defaultCommLabel }}）</option>
              <option v-for="item in customComms" :key="item.name" :value="item.name">{{ item.label }}（{{ item.name }}）</option>
              <option v-if="action.comm && !customComms.some((item) => item.name === action.comm)" :value="String(action.comm)">{{ action.comm }}（已不存在）</option>
            </select>
          </label>
        </template>
      </div>
    </template>
    <div class="pilot-action-insert end">
      <TypeAdder :options="finishActionLabels" label="＋ 添加运行收尾动作" @add="(type) => insertAt(actions.length, type)" />
    </div>
  </div>
</template>

<style scoped>
.finish-editor { max-width: 860px; }
.finish-comm { max-width: 380px; margin-top: 2px; }
</style>
