<script setup lang="ts">
/** 新建通讯项弹窗：选协议类型、填显示名；创建后刷新通讯项列表并回调（如自动选进当前测试项）。 */
import { ref, watch } from "vue";
import { api } from "../lib/api";
import { protocolLabels, protocolTypes } from "../lib/constants";
import type { ProtocolInfo } from "../lib/types";
import { commItemCreator, loadCommItems } from "../stores/commItems";
import { toast } from "../stores/toast";
import AppModal from "./AppModal.vue";

const label = ref("");
const submitting = ref(false);

watch(() => commItemCreator.open, (open) => {
  if (open) label.value = "";
});

async function submit() {
  const name = label.value.trim();
  if (!name) { toast("请填写通讯项的显示名（如：串口-主板）", "error"); return; }
  if (submitting.value) return;
  submitting.value = true;
  try {
    const item = await api<ProtocolInfo>("/api/protocols", {
      method: "POST", body: { protocol: commItemCreator.protocol, label: name },
    });
    commItemCreator.open = false;
    await loadCommItems();
    toast(`已新建通讯项“${item.label}”，连接参数取默认值，可在通讯配置页修改`, "success");
    const onCreated = commItemCreator.onCreated;
    commItemCreator.onCreated = null;
    onCreated?.(item);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <AppModal :open="commItemCreator.open" width="440px" @close="commItemCreator.open = false">
    <div class="card-header">
      <div><span class="eyebrow">CONNECTION PROFILE</span><h2>新建通讯项</h2></div>
      <button class="modal-close" aria-label="关闭" @click="commItemCreator.open = false">×</button>
    </div>
    <form class="comm-item-form" @submit.prevent="submit">
      <p class="comm-item-intro">
        同一种协议可以建多个通讯项（例如“串口-主板”“串口-屏幕”各用一个串口），在流程编排的测试项里按名字选用。
      </p>
      <div class="field">
        <label for="comm-item-protocol">协议类型</label>
        <select id="comm-item-protocol" v-model="commItemCreator.protocol">
          <option v-for="protocol in protocolTypes" :key="protocol" :value="protocol">{{ protocolLabels[protocol] }}</option>
        </select>
      </div>
      <div class="field">
        <label for="comm-item-label">显示名</label>
        <input id="comm-item-label" v-model="label" maxlength="40" placeholder="如：串口-主板" required>
        <small>同一种协议下不能重名；内部名字（如 serial_2）由系统自动生成。</small>
      </div>
      <div class="form-actions">
        <button class="btn btn-primary" type="submit" :disabled="submitting">新建</button>
        <button class="btn btn-ghost" type="button" @click="commItemCreator.open = false">取消</button>
      </div>
    </form>
  </AppModal>
</template>

<style scoped>
.comm-item-form { display: flex; flex-direction: column; gap: 13px; padding: 16px 18px 18px; }
.comm-item-intro { margin: 0; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
</style>
