<script setup lang="ts">
/** 全局确认框：常驻 App.vue，由 stores/confirm 的 confirmDialog() 触发；取消在左、确认在右。 */
import AppModal from "./AppModal.vue";
import { confirmState, settleConfirm } from "../stores/confirm";
</script>

<template>
  <AppModal :open="confirmState.open" :title="confirmState.title" width="440px" @close="settleConfirm(false)">
    <p class="confirm-message">{{ confirmState.message }}</p>
    <template #footer>
      <button class="btn btn-ghost" type="button" :autofocus="confirmState.danger" @click="settleConfirm(false)">
        {{ confirmState.cancelLabel }}
      </button>
      <button class="btn" :class="confirmState.danger ? 'btn-danger' : 'btn-primary'" type="button" :autofocus="!confirmState.danger" @click="settleConfirm(true)">
        {{ confirmState.confirmLabel }}
      </button>
    </template>
  </AppModal>
</template>

<style scoped>
.confirm-message { color: var(--text-2); font-size: 13.5px; line-height: 1.7; white-space: pre-line; }
</style>
