/** 登录回跳地址校验：只允许应用内已知的导航路径，拒绝外部 URL / 协议相对地址 / 未知路由，防开放跳转。 */
export function resolveSafeLanding(
  from: string,
  options: {
    resolve: (target: string) => { path: string };
    isAllowedPath: (path: string) => boolean;
    fallback: string;
  },
): string {
  if (typeof from !== "string" || !from.startsWith("/") || from.startsWith("//") || from.includes("\\") || /[\u0000-\u001f]/.test(from)) {
    return options.fallback;
  }
  let path = "";
  try {
    path = options.resolve(from).path;
  } catch {
    return options.fallback;
  }
  return path && options.isAllowedPath(path) ? from : options.fallback;
}
