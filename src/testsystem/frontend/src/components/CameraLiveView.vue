<script setup lang="ts">
/**
 * 摄像头实时画面拉流组件：直连设备主板的摄像头 WebSocket 通道（ws://host:82/ws_video），
 * 连上后发一条 start_stream 文本，设备持续回二进制帧——每帧一张完整 JPEG，转成 objectURL 喂给 <img>。
 *
 * 协议与设备内置 Web UI 的用法一致（固件 /ws_video + vlive 通道）：同一时刻设备只服务一个观众，
 * 新连接会抢占旧连接。断线自动重连（2 秒一次，最多 3 次）；组件卸载或 host 变更时断开并释放画面内存。
 * 流程的摄像头画面弹窗（CameraLiveModal）与手动控制页的常驻画面共用本组件。
 */
import { onUnmounted, ref, watch } from "vue";

const props = defineProps<{ host: string; port?: number }>();

type StreamState = "idle" | "connecting" | "live" | "retrying" | "failed";
const state = ref<StreamState>("idle");
const stateText = ref("");
const frameUrl = ref("");

let ws: WebSocket | null = null;
let reconnectTimer = 0;
let attempts = 0;
/** 主动关闭（换地址/卸载）时置位：onclose 不再走重连 */
let closing = false;
let lastBlob: Blob | null = null;
let frameSeq = 0;
const frameTimes: number[] = [];

function getLiveInfo() {
  const now = performance.now();
  while (frameTimes.length && now - frameTimes[0] > 3000) frameTimes.shift();
  const fps = frameTimes.length >= 2 ? (frameTimes.length - 1) * 1000 / Math.max(1, frameTimes[frameTimes.length - 1] - frameTimes[0]) : 0;
  return { blob: lastBlob, seq: frameSeq, fps: Math.round(fps * 10) / 10 };
}

function closeSocket() {
  if (ws) {
    const current = ws;
    ws = null;
    current.onopen = null;
    current.onmessage = null;
    current.onclose = null;
    current.close();
  }
  if (reconnectTimer) {
    window.clearTimeout(reconnectTimer);
    reconnectTimer = 0;
  }
}

function stopStream() {
  closing = true;
  closeSocket();
  if (frameUrl.value) {
    URL.revokeObjectURL(frameUrl.value);
    frameUrl.value = "";
  }
  state.value = "idle";
  stateText.value = "";
}

defineExpose({ stopStream, getLiveInfo });

function connect() {
  closeSocket();
  closing = false;
  const host = props.host.trim();
  if (!host) {
    state.value = "idle";
    stateText.value = "未填写设备 IP";
    return;
  }
  state.value = attempts ? "retrying" : "connecting";
  stateText.value = attempts ? `画面中断，正在重连（第 ${attempts}/3 次）…` : "正在连接设备摄像头…";
  try {
    ws = new WebSocket(`ws://${host}:${props.port || 82}/ws_video`);
  } catch {
    markFailed();
    return;
  }
  ws.onopen = () => {
    // 设备要求先发 start_stream 才开始推流；文本帧回包（若有）在 onmessage 里忽略
    if (closing || !ws) return;
    ws.send("start_stream");
  };
  ws.onmessage = (event: MessageEvent) => {
    if (closing || !(event.data instanceof Blob)) return;
    lastBlob = event.data;
    frameSeq += 1;
    frameTimes.push(performance.now());
    if (frameUrl.value) URL.revokeObjectURL(frameUrl.value);
    frameUrl.value = URL.createObjectURL(event.data);
    attempts = 0;
    state.value = "live";
    stateText.value = "";
  };
  ws.onclose = () => {
    if (closing) return;
    closeSocket();
    if (attempts >= 3) {
      markFailed();
      return;
    }
    attempts += 1;
    state.value = "retrying";
    stateText.value = `画面中断，正在重连（第 ${attempts}/3 次）…`;
    reconnectTimer = window.setTimeout(connect, 2000);
  };
}

function markFailed() {
  state.value = "failed";
  stateText.value = "无法连接设备摄像头：确认设备已联网 WiFi、IP 正确，且本机与设备在同一网络";
}

/** host 变了（含首次有值）：重新连新地址。 */
watch(() => props.host, () => {
  attempts = 0;
  connect();
}, { immediate: true });

onUnmounted(() => {
  closing = true;
  closeSocket();
  if (frameUrl.value) URL.revokeObjectURL(frameUrl.value);
});
</script>

<template>
  <div class="camera-stage">
    <img v-if="frameUrl" class="camera-frame" :src="frameUrl" alt="摄像头实时画面">
    <div v-else class="camera-blank" />
    <p v-if="stateText" class="camera-status" :class="{ 'camera-status-fail': state === 'failed' }">{{ stateText }}</p>
    <span v-if="state === 'live'" class="camera-live-badge">实时</span>
  </div>
</template>

<style scoped>
.camera-stage { position: relative; background: #000; border-radius: var(--radius); overflow: hidden; min-height: 240px; display: flex; align-items: center; justify-content: center; }
.camera-frame { display: block; width: 100%; max-height: 420px; object-fit: contain; }
.camera-blank { width: 100%; height: 240px; }
.camera-status { position: absolute; inset: auto 0 0; margin: 0; padding: 8px 12px; color: var(--text-2); font-size: 12.5px; background: rgba(0, 0, 0, 0.55); }
.camera-status-fail { color: var(--fail); }
.camera-live-badge { position: absolute; top: 8px; right: 8px; padding: 2px 8px; border-radius: 999px; background: var(--pass-soft); color: var(--pass); font-size: 11px; font-weight: 700; letter-spacing: 1px; }
</style>
