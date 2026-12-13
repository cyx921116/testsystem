<script setup lang="ts">
/**
 * 密码/密钥输入框：右侧内嵌一个「眼睛」按钮，点击在密文/明文间切换，方便核对刚输入的内容。
 * 除 type 外的 input 属性（id、class、placeholder、autocomplete、required、minlength、
 * maxlength、disabled、@input 等）原样透传给内部 input；值用 v-model 绑定。
 */
import { ref } from "vue";

const model = defineModel<string>({ default: "" });
const visible = ref(false);

defineOptions({ inheritAttrs: false });
</script>

<template>
  <span class="password-input-wrap">
    <input v-bind="$attrs" v-model="model" :type="visible ? 'text' : 'password'">
    <button
      class="password-toggle"
      type="button"
      tabindex="-1"
      :title="visible ? '隐藏密码' : '显示密码'"
      :aria-label="visible ? '隐藏密码' : '显示密码'"
      @click="visible = !visible"
    >
      <svg v-if="visible" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" />
        <line x1="1" y1="1" x2="23" y2="23" />
      </svg>
      <svg v-else viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
        <circle cx="12" cy="12" r="3" />
      </svg>
    </button>
  </span>
</template>

<style scoped>
.password-input-wrap { position: relative; display: block; min-width: 0; }
.password-input-wrap input { width: 100%; padding-right: 34px; }
.password-toggle {
  position: absolute;
  right: 5px;
  top: 50%;
  transform: translateY(-50%);
  display: inline-flex;
  align-items: center;
  padding: 4px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text-3);
  cursor: pointer;
  line-height: 0;
}
.password-toggle:hover { color: var(--text-2); background: var(--surface-3); }
</style>
