<script setup lang="ts">
/** 一次性凭证展示（终端 token / 站点 token / 接入码）：只显示这一次，提示立即复制。 */
import { computed, ref } from "vue";
import AppModal from "../../components/AppModal.vue";
import Icon from "../Icon.vue";

const props = defineProps<{
  open: boolean;
  /**
   * 凭证的种类：device 终端 token、site 站点 token、global-code 通用接入码、station-code 专属接入码
   * （接入码是终端自助接入用的，与 token 是两回事）
   */
  kind: "device" | "site" | "global-code" | "station-code";
  /** 凭证对应的编号（工站编号 / 站点编号；通用接入码没有） */
  code: string;
  /** 凭证明文（token 或接入码） */
  token: string;
}>();
const emit = defineEmits<{ close: [] }>();

const copied = ref(false);
const isCode = computed(() => props.kind === "global-code" || props.kind === "station-code");
const title = computed(() => {
  if (props.kind === "global-code") return "通用接入码";
  if (props.kind === "station-code") return "专属接入码";
  return `${props.kind === "device" ? "终端" : "站点"}接入凭证`;
});
const eyebrow = computed(() => (isCode.value ? "ENROLL CODE" : "ONE-TIME TOKEN"));
const noun = computed(() => (isCode.value ? "接入码" : "接入 token"));
const notice = computed(() => {
  switch (props.kind) {
    case "global-code":
      return "通用接入码只显示这一次：全厂共用，任何工站编号的终端都能用它接入。请立即复制，填到各终端的「数据同步」页，或写进终端的 testsystem.conf。";
    case "station-code":
      return `工站 ${props.code} 的专属接入码只显示这一次：只给这一台终端用，第一次被谁使用就归谁。请立即复制，填到那台电脑的「数据同步」页。`;
    case "device":
      return `终端 ${props.code} 的接入 token 只显示这一次，请立即复制并填到那台电脑「数据同步」页的「手动填写 token」里（平时用接入码接入的终端用不到它）。`;
    default:
      return `站点 ${props.code} 的接入 token 只显示这一次，请立即复制并填到该厂的 Hub 控制台「云端上报」页。`;
  }
});

async function copy() {
  try {
    await navigator.clipboard.writeText(props.token);
  } catch {
    // 剪贴板接口不可用（非安全上下文）：退回选中文本让用户自己复制
    const field = document.querySelector<HTMLInputElement>(".token-value");
    field?.select();
    if (document.execCommand) document.execCommand("copy");
  }
  copied.value = true;
}
</script>

<template>
  <AppModal :open="open" :title="title" :eyebrow="eyebrow" width="520px" @close="emit('close')">
    <div class="notice warning">{{ notice }}</div>
    <input class="input token-value mono" :value="token" readonly :aria-label="noun" @focus="($event.target as HTMLInputElement).select()" />
    <template #footer>
      <button class="btn btn-ghost" type="button" @click="emit('close')">我已保存</button>
      <button class="btn btn-primary" type="button" @click="copy"><Icon name="check" />{{ copied ? "已复制" : `复制${noun}` }}</button>
    </template>
  </AppModal>
</template>

<style scoped>
.notice { margin-bottom: 14px; }
.token-value { font-size: 13px; letter-spacing: .02em; }
.btn svg { width: 15px; height: 15px; }
</style>
