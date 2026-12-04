<script setup lang="ts">
/**
 * 无可用功能提示页：登录成功但管理员未给当前账号分配任何功能（或功能页均不可见）时的落点，
 * 避免路由守卫在“/ → /login → /”之间无限重定向导致空白页。
 */
import { useRouter } from "vue-router";
import { logout, session } from "../stores/session";

const router = useRouter();

async function onLogout() {
  await logout();
  router.push("/login");
}
</script>

<template>
  <article class="card no-access-card">
    <div class="card-header">
      <div>
        <span class="eyebrow">NO FEATURE ASSIGNED</span>
        <h2>当前账号没有可用的功能</h2>
      </div>
    </div>
    <p>
      {{ session.user?.display_name }} 已登录，但管理员尚未分配任何功能页面。
      请联系管理员在「账号权限 → 分配功能」中为该账号勾选至少一项功能，然后刷新本页。
    </p>
    <button class="btn" type="button" @click="onLogout">退出登录</button>
  </article>
</template>
