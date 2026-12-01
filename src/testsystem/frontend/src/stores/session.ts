/**
 * 会话状态：当前登录用户、会话探测、登录/退出与功能授权判断。
 * session.user 为 null 表示未登录；features 决定非管理员可见的功能页。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { User } from "../lib/types";

/** 登录会话：user 为当前登录用户；probed 标记启动时的会话探测已完成（路由守卫等待它）。 */
export const session = reactive({
  user: null as User | null,
  probed: false,
});

/** 启动时用已有 Cookie 会话恢复登录（/api/auth/me）。 */
export async function probeSession() {
  try {
    const result = await api<{ user: User }>("/api/auth/me");
    session.user = result.user;
  } catch {
    session.user = null;
  } finally {
    session.probed = true;
  }
}

export async function login(username: string, password: string) {
  const result = await api<{ user: User }>("/api/auth/login", { method: "POST", body: { username, password } });
  session.user = result.user;
}

export async function logout() {
  try { await api("/api/auth/logout", { method: "POST" }); } catch { /* 忽略登出请求失败 */ }
  session.user = null;
}

/** 当前用户是否拥有某功能：管理员恒有；其余角色按管理员分配的功能列表（后端逐请求裁决，此处仅控制导航可见性）。 */
export function hasFeature(feature: string): boolean {
  if (!session.user) return false;
  if (session.user.role === "admin") return true;
  return (session.user.features ?? []).includes(feature);
}
