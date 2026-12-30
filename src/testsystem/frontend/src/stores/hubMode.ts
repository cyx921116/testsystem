/**
 * 主服务端控制台模式：同一套页面在终端和主服务端上行为略有不同。
 * 由控制台入口（src/hub/main.ts）置为启用；终端入口不碰它，页面保持原有行为。
 */
import { reactive } from "vue";

export const hubMode = reactive({
  enabled: false,
  /** 云端汇总服务（只读）还是厂内主服务端 */
  cloud: false,
  /** 流程编排页当前打开的流程（控制台的发布条据此显示“发布 / 下发进度”） */
  flowId: null as number | null,
  /** 当前流程在编辑器里有未保存的修改：发布条提示先保存 */
  flowDirty: false,
  draftSavedAt: "",
  /** 发布 / 放弃草稿之后 +1，流程编排页据此重新取当前流程 */
  flowReload: 0,
});
