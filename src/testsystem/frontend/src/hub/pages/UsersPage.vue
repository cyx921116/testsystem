<script setup lang="ts">
/** Hub 账号权限页：厂内主服务端默认管理「所有生产终端共用的登录账号」，也可切到「Hub 控制台账号」；
 * 云端汇总服务没有终端账号（那组接口只注册在厂内主服务端上），只显示控制台账号页签。 */
import { ref } from "vue";
import { hubConsole } from "../stores/console";
import TerminalAccountsPanel from "../../components/TerminalAccountsPanel.vue";
import ConsoleUsersPage from "../../pages/UsersPage.vue";

const cloud = hubConsole.cloud;
const tab = ref<"terminals" | "console">(cloud ? "console" : "terminals");
</script>

<template>
  <div class="users-hub-wrap">
    <div class="seg-tabs" role="tablist" aria-label="账号类别">
      <button v-if="!cloud" type="button" role="tab" :aria-selected="tab === 'terminals'" :class="{ active: tab === 'terminals' }" @click="tab = 'terminals'">
        终端登录账号（下发到各台测试电脑）
      </button>
      <button type="button" role="tab" :aria-selected="tab === 'console'" :class="{ active: tab === 'console' }" @click="tab = 'console'">
        Hub 控制台账号
      </button>
    </div>
    <TerminalAccountsPanel v-if="tab === 'terminals'" />
    <ConsoleUsersPage v-else />
  </div>
</template>

<style scoped>
.users-hub-wrap { display: flex; flex-direction: column; gap: 14px; }
.seg-tabs {
  display: inline-flex; align-self: flex-start; gap: 4px; padding: 4px;
  border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2);
}
.seg-tabs button {
  border: 0; background: transparent; color: var(--text-3); padding: 7px 14px;
  font-size: 13px; font-weight: 600; border-radius: 7px; cursor: pointer;
}
.seg-tabs button:hover { color: var(--text-1); }
.seg-tabs button.active { background: var(--primary-soft); color: var(--primary-strong); }
</style>
