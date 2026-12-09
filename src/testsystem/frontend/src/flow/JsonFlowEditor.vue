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

const props = defineProps<{ draft: any }>();
const emit = defineEmits<{ change: [draft: any] }>();

const host = ref<HTMLDivElement | null>(null);
const parseError = ref<{ message: string; line: number | null } | null>(null);
let view: EditorView | null = null;
let applyTimer = 0;
/** 正在把外部草稿写进文档：dispatch 是同步的，更新监听器在这期间被调用时据此跳过 */
let applyingExternal = false;
/** 本地有未同步进草稿的输入（合法输入已 emit，草稿会追上来；非法输入停留在本编辑器） */
let localEdits = false;
/** 自己刚 emit 出去的对象：父页面原样回写时按引用认出来，不必再解析比对（大流程下每键省几次整树序列化）。 */
let lastEmitted: unknown = null;

function serialize(value: any): string {
  return JSON.stringify(value ?? null, null, 2);
}

onMounted(() => {
  view = new EditorView({
    doc: serialize(props.draft),
    parent: host.value!,
    extensions: [
      basicSetup,
      json(),
      oneDark,
      EditorView.lineWrapping,
      EditorView.updateListener.of((update) => {
        if (!update.docChanged) return;
        if (applyingExternal) return;
        localEdits = true;
        window.clearTimeout(applyTimer);
        applyTimer = window.setTimeout(applyDoc, 300);
      }),
    ],
  });
});

onBeforeUnmount(() => {
  window.clearTimeout(applyTimer);
  view?.destroy();
  view = null;
});

/** 从解析错误信息里取 position 换算行号（V8 报文形如 “… in JSON at position 125”）。 */
function lineOfError(message: string, text: string): number | null {
  const match = message.match(/position (\d+)/);
  if (!match) return null;
  return text.slice(0, Number(match[1])).split("\n").length;
}

function applyDoc() {
  if (!view) return;
  const text = view.state.doc.toString();
  try {
    const parsed = JSON.parse(text);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("流程根节点必须是 JSON 对象");
    }
    parseError.value = null;
    lastEmitted = parsed;
    emit("change", parsed);
  } catch (error) {
    parseError.value = { message: (error as Error).message, line: lineOfError((error as Error).message, text) };
  }
}

/** 外部替换草稿（打开流程/保存回写/导入）时同步进编辑器；正在输入时不打断。 */
watch(() => props.draft, (next) => {
  if (!view) return;
  if (lastEmitted && toRaw(next) === lastEmitted) {
    lastEmitted = null;
    return;
  }
  const text = serialize(next);
  if (view.state.doc.toString() === text) return;
  try {
    // 自己 emit 出去的回写（草稿就是当前文档解析出的对象）：内容相等，什么都不用做
    if (JSON.stringify(JSON.parse(view.state.doc.toString())) === JSON.stringify(next)) return;
  } catch {
    // 本地文本还不是合法 JSON：按外部替换处理
  }
  if (localEdits && view.hasFocus) return;
  localEdits = false;
  parseError.value = null;
  // 之前输入留下的待解析任务作废：它会把新文档再解析一遍回写出去，把刚打开的流程标成“未保存”
  window.clearTimeout(applyTimer);
  applyingExternal = true;
  try {
    view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text } });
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
