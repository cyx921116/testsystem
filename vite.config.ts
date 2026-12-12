import { fileURLToPath, URL } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

const projectRoot = fileURLToPath(new URL(".", import.meta.url));

// 开发时接口代理到哪个服务：默认是终端（8000）；调主服务端控制台时设 TESTSYSTEM_DEV_API=http://127.0.0.1:8100
const apiProxy = process.env.TESTSYSTEM_DEV_API || "http://127.0.0.1:8000";

export default defineConfig({
  root: `${projectRoot}src/testsystem/frontend`,
  base: "/static/",
  plugins: [vue()],
  build: {
    outDir: `${projectRoot}src/testsystem/static`,
    emptyOutDir: true,
    chunkSizeWarningLimit: 1200,
    // 两个入口：index.html 是测试终端，hub.html 是主服务端 / 云端的控制台（共用组件与设计系统）
    rollupOptions: {
      input: {
        app: `${projectRoot}src/testsystem/frontend/index.html`,
        hub: `${projectRoot}src/testsystem/frontend/hub.html`,
      },
    },
  },
  server: {
    proxy: {
      "/api": apiProxy,
    },
  },
});
