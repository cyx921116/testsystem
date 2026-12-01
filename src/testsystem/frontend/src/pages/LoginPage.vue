<script setup lang="ts">
/**
 * 登录页：左右分栏布局 —— 左侧品牌视觉区（产品标语 / 特性列点 / 氛围光斑），
 * 右侧玻璃质感登录卡（账号密码 + 初始账号快捷填充）。
 * 登录成功后跳转生产测试页；身份会写入测试运行与报告，配置操作由后端按角色授权。
 */
import { ref } from "vue";
import { useRouter } from "vue-router";
import { login, session } from "../stores/session";

const router = useRouter();
const username = ref("");
const password = ref("");
const error = ref("");
const submitting = ref(false);

/** 初始账号快捷填充：点击即填入预置的管理员/操作工凭据。 */
function fillAccount(account: string) {
  username.value = account;
  password.value = account === "admin" ? "admin123" : "operator123";
}

/** 提交登录：成功后回首页；失败在表单下方展示后端返回的原因。 */
async function submit() {
  submitting.value = true;
  error.value = "";
  try {
    await login(username.value.trim(), password.value);
    router.push("/");
  } catch (err) {
    error.value = session.user ? "" : (err as Error).message;
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="auth-screen">
    <!-- 左侧品牌视觉区：标语 + 特性列点（窄屏时隐藏，仅保留登录卡） -->
    <section class="auth-hero">
      <div class="auth-hero-brand">
        <div class="brand-mark"><span /><span /><span /></div>
        <div><strong>PILOT</strong><small>PRODUCTION TEST OS</small></div>
      </div>
      <h1>生产测试，<br>一屏掌控。</h1>
      <p class="hero-sub">低代码流程编排 · 扫码即测 · 报告全程追溯 · MES 无缝集成</p>
      <ul class="hero-points">
        <li><i class="dot dot-cyan" />图形化流程画布，步骤逻辑一目了然</li>
        <li><i class="dot dot-violet" />SN 与报告一对一绑定，失败复测受控</li>
        <li><i class="dot dot-blue" />Carvera 全指令手动控制与通讯日志</li>
      </ul>
    </section>

    <!-- 右侧登录卡：毛玻璃面板 + 表单 + 初始账号快捷键 -->
    <section class="auth-card" aria-labelledby="login-title">
      <span class="eyebrow">WORKSTATION ACCESS</span>
      <h2 id="login-title">登录生产工作站</h2>
      <p class="auth-desc">身份将写入测试运行与报告，所有配置操作由后端按角色授权。</p>
      <form class="login-form" @submit.prevent="submit">
        <div class="field">
          <label for="login-username">用户名</label>
          <input id="login-username" v-model="username" autocomplete="username" placeholder="请输入用户名" required autofocus>
        </div>
        <div class="field">
          <label for="login-password">密码</label>
          <input id="login-password" v-model="password" type="password" autocomplete="current-password" placeholder="请输入密码" required>
        </div>
        <p class="login-error" role="alert">{{ error }}</p>
        <button class="btn btn-primary btn-large btn-block" type="submit" :disabled="submitting">登录工作站</button>
      </form>
      <!-- 初始账号快捷填充：便于演示与首次使用 -->
      <div class="account-shortcuts">
        <button type="button" @click="fillAccount('admin')"><span>管理员</span><small>流程、协议、MES、账号与测试</small></button>
        <button type="button" @click="fillAccount('operator')"><span>操作工</span><small>扫码、测试与结果追溯</small></button>
      </div>
      <p class="auth-note">初始账号 admin / admin123，operator / operator123<br>首次登录后请通过“修改密码”更新凭据。</p>
    </section>
    <div class="auth-footnote">PILOT · 安全、清晰、可追溯的生产测试</div>
  </div>
</template>

<style scoped>
/* 整屏布局：左右两栏居中；背景叠琥珀金/暖橙/冰青三束氛围光 + 暖灰网格纹理 */
.auth-screen {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 72px;
  min-height: 100vh;
  padding: 32px 48px;
  background:
    radial-gradient(720px 420px at 24% 30%, rgba(240, 182, 74, .13), transparent 62%),
    radial-gradient(640px 460px at 82% 70%, rgba(232, 131, 63, .11), transparent 60%),
    radial-gradient(520px 380px at 60% 8%, rgba(76, 201, 240, .08), transparent 60%),
    linear-gradient(rgba(240, 182, 74, .03) 1px, transparent 1px),
    linear-gradient(90deg, rgba(240, 182, 74, .03) 1px, transparent 1px),
    var(--bg);
  background-size: auto, auto, auto, 36px 36px, 36px 36px, auto;
}

/* 左侧品牌区：大号标语 + 白→金→橙渐变文字强调 */
.auth-hero { max-width: 460px; animation: rise-in .4s ease-out; }
.auth-hero-brand { display: flex; align-items: center; gap: 11px; margin-bottom: 34px; }
.auth-hero-brand strong { display: block; font-size: 18px; letter-spacing: 3px; }
.auth-hero-brand small { display: block; color: var(--text-3); font-size: 9.5px; letter-spacing: 1.6px; }
.brand-mark { display: flex; gap: 3px; }
.brand-mark span {
  width: 6px;
  height: 24px;
  border-radius: 2px;
  background: var(--grad-primary);
  box-shadow: 0 0 12px rgba(240, 182, 74, .55);
}
.brand-mark span:nth-child(2) { height: 17px; margin-top: 7px; opacity: .75; }
.brand-mark span:nth-child(3) { height: 11px; margin-top: 13px; opacity: .5; }
.auth-hero h1 {
  font-size: 46px;
  line-height: 1.18;
  letter-spacing: 1px;
  background: linear-gradient(120deg, #f7f3ea 30%, var(--primary-strong) 70%, var(--accent));
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.hero-sub { margin-top: 14px; color: var(--text-2); font-size: 14.5px; letter-spacing: .5px; }
.hero-points { margin: 30px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 13px; }
.hero-points li { display: flex; align-items: center; gap: 11px; color: var(--text-2); font-size: 13px; }
.dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
/* 特性列点三色：金（主色）/ 橙（辅色）/ 冰青（运行态） */
.dot-cyan { background: var(--primary); box-shadow: 0 0 9px var(--primary); }
.dot-violet { background: var(--accent); box-shadow: 0 0 9px var(--accent); }
.dot-blue { background: var(--running); box-shadow: 0 0 9px var(--running); }

/* 右侧登录卡：毛玻璃 + 金色描边辉光 */
.auth-card {
  width: 100%;
  max-width: 400px;
  padding: 30px 32px 24px;
  background: var(--surface-glass);
  border: 1px solid var(--primary-border);
  border-radius: 18px;
  box-shadow: var(--shadow-lg), 0 0 54px rgba(240, 182, 74, .1);
  backdrop-filter: blur(14px);
  animation: rise-in .35s ease-out;
}
.auth-card h2 { margin: 5px 0 7px; font-size: 21px; }
.auth-desc { color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.login-form { display: flex; flex-direction: column; gap: 13px; margin-top: 20px; }
.login-error { min-height: 18px; color: var(--fail); font-size: 12.5px; }

/* 初始账号快捷键：双列卡片按钮 */
.account-shortcuts { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 16px; }
.account-shortcuts button {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--input-bg);
  text-align: left;
  transition: border-color .15s, background .15s, box-shadow .15s;
}
.account-shortcuts button:hover { border-color: var(--primary); background: var(--primary-soft); box-shadow: 0 0 14px color-mix(in srgb, var(--primary) 15%, transparent); }
.account-shortcuts span { display: block; font-size: 13px; font-weight: 700; }
.account-shortcuts small { display: block; margin-top: 2px; color: var(--text-3); font-size: 11px; }
.auth-note { margin-top: 16px; color: var(--text-3); font-size: 11.5px; line-height: 1.7; text-align: center; }

/* 页脚标语：固定在整屏底部居中 */
.auth-footnote { position: absolute; bottom: 22px; left: 0; right: 0; text-align: center; color: var(--text-3); font-size: 11.5px; letter-spacing: 1px; }

/* 窄屏：隐藏品牌区，登录卡居中 */
@media (max-width: 960px) {
  .auth-hero { display: none; }
  .auth-screen { gap: 0; padding: 24px; }
}
</style>
