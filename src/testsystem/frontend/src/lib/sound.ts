/**
 * 声音提示：用 Web Audio 现场合成短音，不依赖音频文件。
 *
 * 产线操作员经常不看屏幕：测试结果（合格/不合格）、老化报警都配一个声音。
 * 开关状态记在浏览器本地（pilot.sound），顶栏的喇叭按钮切换；
 * 浏览器要求音频上下文必须由用户的点击/按键“解锁”，所以第一次点击页面后就预热。
 */
import { reactive } from "vue";

const STORAGE_KEY = "pilot.sound";

function readSoundPreference(): string | null {
  try {
    return localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeSoundPreference(value: string): void {
  try {
    localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // 存储被禁用时只影响本次内存开关
  }
}

/** 声音开关（所有页面共用）。默认开启。 */
export const sound = reactive({ enabled: readSoundPreference() !== "off" });

export function setSoundEnabled(value: boolean) {
  sound.enabled = value;
  writeSoundPreference(value ? "on" : "off");
}

let context: AudioContext | null = null;

function getContext(): AudioContext | null {
  if (!sound.enabled) return null;
  try {
    if (!context) {
      const Constructor = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!Constructor) return null;
      context = new Constructor();
    }
    if (context.state === "suspended") void context.resume().catch(() => undefined);
    return context;
  } catch {
    return null;
  }
}

/** 预热音频上下文：在用户的第一次交互（点击/按键）时调用，之后的提示音才能立刻响。 */
export function warmUpSound() {
  getContext();
}

function tone(frequency: number, startAt: number, duration: number, options: { type?: OscillatorType; gain?: number } = {}) {
  const audio = getContext();
  if (!audio) return;
  const oscillator = audio.createOscillator();
  const amplifier = audio.createGain();
  const start = audio.currentTime + startAt;
  oscillator.type = options.type ?? "sine";
  oscillator.frequency.value = frequency;
  amplifier.gain.setValueAtTime(0.0001, start);
  amplifier.gain.exponentialRampToValueAtTime(options.gain ?? 0.14, start + 0.015);
  amplifier.gain.exponentialRampToValueAtTime(0.0001, start + duration);
  oscillator.connect(amplifier).connect(audio.destination);
  oscillator.start(start);
  oscillator.stop(start + duration + 0.02);
}

/** 合格：两声上行短音（明亮、干脆）。 */
export function playPass() {
  tone(880, 0, 0.16);
  tone(1318.5, 0.14, 0.26);
}

/** 不合格：三声下行低音（低沉、明显区别于合格音）。 */
export function playFail() {
  tone(392, 0, 0.2, { type: "square", gain: 0.07 });
  tone(329.6, 0.2, 0.2, { type: "square", gain: 0.07 });
  tone(261.6, 0.4, 0.34, { type: "square", gain: 0.07 });
}

/** 报警：急促的高—低双音（老化通道失败/异常）。 */
export function playAlarm() {
  for (let index = 0; index < 3; index += 1) {
    tone(1046.5, index * 0.24, 0.1, { type: "triangle", gain: 0.12 });
    tone(698.5, index * 0.24 + 0.11, 0.1, { type: "triangle", gain: 0.12 });
  }
}

/** 需要人工操作：两声饱满的中音（人工确认/人工输入弹窗出现时提醒，与合格、不合格、报警音都区分得开）。 */
export function playAttention() {
  tone(659.3, 0, 0.22, { type: "triangle", gain: 0.16 });
  tone(659.3, 0.3, 0.22, { type: "triangle", gain: 0.16 });
}

/** 轻提示：扫码识别到 SN 等操作的确认音。 */
export function playTick() {
  tone(1200, 0, 0.06, { gain: 0.05 });
}
