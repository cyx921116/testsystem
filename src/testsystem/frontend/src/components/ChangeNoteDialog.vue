<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

defineProps<{ title: string; target: string }>();
const emit = defineEmits<{ finish: [note: string | null] }>();
const dialog = ref<HTMLDialogElement>();
const note = ref("");
const valid = computed(() => /[\p{L}\p{N}]/u.test(note.value) && note.value.trim().length <= 500);
let finished = false;
function finish(value: string | null) {
  if (finished) return;
  finished = true;
  emit("finish", value);
}
onMounted(() => {
  try {
    dialog.value?.showModal();
  } catch {
    // showModal 抛异常时不能干等用户输入：按取消结束本次并释放队列
    finish(null);
  }
});
function confirm() {
  if (valid.value) finish(note.value.trim());
}
</script>

<template>
  <dialog ref="dialog" class="change-note" aria-labelledby="change-note-title" @cancel.prevent="finish(null)"
    @keydown.stop @keydown.ctrl.enter.prevent="confirm">
    <form @submit.prevent="confirm">
      <h2 id="change-note-title">{{ title }}</h2>
      <p v-if="target">{{ target }}</p>
      <label for="change-note-input">变更说明 <b>必填</b></label>
      <textarea id="change-note-input" v-model="note" required autofocus maxlength="500" rows="5"
        placeholder="例如：工单 513，将主轴电压上限改为 12.5 V，已用标准件复核。"></textarea>
      <div class="helper"><span>写入操作日志，请勿填写口令或令牌。</span><span>{{ note.length }} / 500</span></div>
      <footer>
        <button type="button" @click="finish(null)">取消</button>
        <button type="submit" :disabled="!valid">记录并{{ title }}</button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped>
.change-note { position:fixed; inset:0; margin:auto; width:min(480px,94vw); border:1px solid #cbd5e1; border-radius:14px;
  padding:24px; background:white; color:#172840; box-shadow:0 20px 90px #0f172a40; }
.change-note::backdrop { background:#0f203865; }
form { display:grid; gap:12px; }
h2 { font-size:19px; margin:0; }
p { color:#475569; margin:0 0 4px; overflow-wrap:anywhere; }
label { font-weight:600; }
b { color:#b64323; font-size:12px; }
textarea { border:1px solid #b8c6d5; padding:10px; border-radius:8px; background:white; color:#172840;
  width:100%; box-sizing:border-box; resize:vertical; font:inherit; line-height:1.6; }
textarea:focus { outline:2px solid #3376ca; }
.helper,footer { display:flex; align-items:center; justify-content:space-between; font-size:12px; color:#53687e; }
footer { gap:10px; justify-content:flex-end; margin-top:6px; }
button { background:white; color:#31435e; border:1px solid #cbd5e1; border-radius:7px; padding:9px 15px; cursor:pointer; }
button[type=submit] { background:#155dc1; color:white; border-color:#155dc1; }
button:disabled { opacity:.45; cursor:not-allowed; }
</style>
