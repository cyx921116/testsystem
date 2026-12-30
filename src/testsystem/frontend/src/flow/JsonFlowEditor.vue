<script setup lang="ts">
/**
 * JSON 编辑模式：CodeMirror 6 直接编辑流程定义草稿。
 * 文档变更防抖 300ms 实时解析——合法即整引用替换草稿（实时生效，无需“应用”按钮），
 * 非法时显示错误与行号、不写回。外部替换草稿（打开流程/保存回写/导入）时同步进编辑器；
 * 同步进来的那次文档变更不是用户输入，不回写（否则刚打开的流程会被标成“未保存”）；
 * 自己 emit 出去的回写按引用短路，不会打断正在进行的输入。
 */
import { onBeforeUnmount, onMounted, ref, toRaw, watch } from "vue";
import { EditorView, basicSetup } from "codemirror";
import { json } from "@codemirror/lang-json";
import { oneDark } from "@codemirror/theme-one-dark";
import { JsonFlowBuffer, type JsonApplyHooks } from "../lib/flowChangeState";

const props = defineProps<{ draft: any; fragment?: boolean; variables?: boolean; readonly?: boolean }>();
const emit = defineEmits<{ change: [draft: any]; dirty: [value: boolean] }>();

const host = ref<HTMLDivElement | null>(null);
const parseError = ref<{ message: string; line: number | null } | null>(null);
let view: EditorView | null = null;
/** 正在把外部草稿写进文档：dispatch 是同步的，更新监听器在这期间被调用时据此跳过 */
let applyingExternal = false;

const buffer = new JsonFlowBuffer(300, {
  setTimer: (fn, ms) => window.setTimeout(fn, ms),
  clearTimer: (id) => window.clearTimeout(id as number),
});

const hooks: JsonApplyHooks = {
  parseOptions: () => ({ fragment: props.fragment, variables: props.variables }),
  isReadonly: () => props.readonly,
  onChange: (value) => emit("change", value),
  onDirty: (value) => emit("dirty", value),
  onError: (error) => { parseError.value = error; },
};

function serialize(value: any): string {
  return JSON.stringify(value ?? null, null, 2);
}

onMounted(() => {
  view = new EditorView({
    doc: serialize(props.draft),
    parent: host.value!,
    extensions: [
      basicSetup,
      EditorView.editable.of(!props.readonly),
      json(),
      oneDark,
      EditorView.lineWrapping,
      EditorView.updateListener.of((update) => {
        if (!update.docChanged || applyingExternal) return;
        buffer.onInput(update.state.doc.toString(), hooks);
      }),
    ],
  });
});

onBeforeUnmount(() => {
  buffer.dispose();
  view?.destroy();
  view = null;
});

/** 立即结算 300ms 防抖窗口内的输入：清理 timer 同步 applyDoc，成功 true / 解析失败 false。 */
function flushNow(): boolean {
  return buffer.flushNow(view ? view.state.doc.toString() : null, hooks);
}

/** 是否仍有未结算进 draft 的本地输入（防抖窗口内或非法 JSON）。 */
function isDirtyPending(): boolean {
  return buffer.isPending();
}

/** 本地用户输入版本号：每次按键递增，供保存往返判断期间是否有新输入。 */
function getEditVersion(): number {
  return buffer.editVersion;
}

defineExpose({ flushNow, isDirtyPending, getEditVersion });

/** 外部替换草稿（打开流程/保存回写/导入）时同步进编辑器；正在输入时不打断。 */
watch(() => props.draft, (next) => {
  if (!view) return;
  const action = buffer.syncExternal(next, view.state.doc.toString(), view.hasFocus, toRaw(next));
  if (action.type === "ignore" || action.type === "defer-local") return;
  parseError.value = null;
  emit("dirty", false);
  if (action.type === "settled") return;
  applyingExternal = true;
  try {
    view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: action.text } });
  } finally {
    applyingExternal = false;
  }
});
</script>

<template>
  <div class="json-flow-editor">
    <div ref="host" class="json-flow-host"></div>
    <div v-if="parseError" class="json-flow-error">
      <template v-if="parseError.line">第 {{ parseError.line }} 行：</template>{{ parseError.message }}
    </div>
    <div v-else-if="readonly" class="json-flow-hint">只读预览</div>
    <div v-else-if="fragment" class="json-flow-hint">本块修改同步到草稿。Ctrl + F 块内查找，Ctrl + S 保存整个流程。</div>
    <div v-else class="json-flow-hint">JSON 合法，编辑实时生效；保存时仍由后端编译校验。</div>
  </div>
</template>

<style scoped>
.json-flow-editor { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.json-flow-host { flex: 1; min-height: 0; overflow: hidden; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); }
.json-flow-host :deep(.cm-editor) { height: 100%; }
.json-flow-host :deep(.cm-scroller) { font-family: var(--mono); }
.json-flow-error { margin-top: 8px; padding: 8px 12px; border-radius: 6px; color: var(--fail); background: var(--fail-soft); font-size: 11.5px; overflow-wrap: anywhere; }
.json-flow-hint { padding: 6px 2px 0; color: var(--text-3); font-size: 11px; }
</style>
