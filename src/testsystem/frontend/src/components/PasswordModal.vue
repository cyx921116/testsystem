<script setup lang="ts">
/** 修改密码弹窗：当前用户自助改密（需验证当前密码），成功后去掉“初始密码”提醒。 */
import { reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { markPasswordChanged } from "../stores/session";
import { modals } from "../stores/modals";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";
import PasswordInput from "./PasswordInput.vue";

/** 修改自己的密码（需验证当前密码，两次输入需一致）。 */
const form = reactive({ current: "", next: "", confirm: "" });
const submitting = ref(false);

function close() {
  modals.passwordOpen = false;
}

watch(() => modals.passwordOpen, (open) => {
  if (open) { form.current = ""; form.next = ""; form.confirm = ""; }
});

async function submit() {
  if (submitting.value) return;
  if (form.next !== form.confirm) { toast("两次输入的新密码不一致", "error"); return; }
  submitting.value = true;
  try {
    await api("/api/auth/password", { method: "POST", body: { current_password: form.current, new_password: form.next } });
    markPasswordChanged();
    close();
    toast("密码已更新", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <AppModal :open="modals.passwordOpen" title="修改我的密码" eyebrow="ACCOUNT SECURITY" width="440px" @close="close">
    <form id="password-form" class="password-form" @submit.prevent="submit">
      <div class="field">
        <label for="current-password">当前密码</label>
        <PasswordInput id="current-password" v-model="form.current" autocomplete="current-password" required />
      </div>
      <div class="field">
        <label for="new-own-password">新密码</label>
        <PasswordInput id="new-own-password" v-model="form.next" autocomplete="new-password" minlength="8" maxlength="128" placeholder="8~128 位" required />
      </div>
      <div class="field">
        <label for="confirm-own-password">确认新密码</label>
        <PasswordInput id="confirm-own-password" v-model="form.confirm" autocomplete="new-password" minlength="8" required />
      </div>
      <p class="password-tip">账号在各终端与主服务端之间同步：保存后所有终端的同名账号都会改用这个新密码，其他终端上已登录的同名账号需要重新登录。</p>
    </form>
    <template #footer>
      <button class="btn btn-ghost" type="button" @click="close">取消</button>
      <button class="btn btn-primary" type="submit" form="password-form" :disabled="submitting">{{ submitting ? "保存中…" : "保存新密码" }}</button>
    </template>
  </AppModal>
</template>

<style scoped>
.password-form { display: flex; flex-direction: column; gap: 13px; }
.password-tip { margin: 0; color: var(--text-3, #9aa3b2); font-size: 12px; line-height: 1.6; }
</style>
