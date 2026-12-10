<script setup lang="ts">
/**
 * ⚠️ **已弃用（P7，2026-11）—— 不再被任何视图引用。**
 *
 * 本组件原名「AI 对话面板（P6-2）」：用 iframe 把 DSH Web 面板（本机独立进程，
 * 127.0.0.1:3082）嵌进公司驾驶舱，并带「在新窗口打开」兜底。
 *
 * 为什么保留空壳而不是直接删文件：
 * 1. **产品定位变了**：公司 AI 不再是"助手/聊天"，而是软件的实际控制者 ——
 *    页面只呈现运行状态、模型接入、决策监督与自动化控制（见 `AiTab.vue` 的「AI 控制台」）；
 * 2. 旧链接 `?panel=ai`、页头「AI 对话」按钮、总览「查看对话」都已移除，
 *    本文件若被误 import，**不能**再创建 iframe（否则等于把已下线的嵌入形态带回来）。
 *
 * 保留的 props / emit 只为类型兼容（不会渲染任何 iframe）：
 * - `open` / `inline` 是旧调用的形状；
 * - `close` 事件保留给未来清理，当前不触发。
 */
withDefaults(defineProps<{ open?: boolean; inline?: boolean }>(), { open: false, inline: false })

defineEmits<{ close: [] }>()
</script>

<template>
  <div v-if="open" class="cq-deprecated-panel" role="status">
    该组件已弃用：AI 控制台不再嵌入 DSH 前端页面（P7）。
    运行时状态与模型接入请到「AI 控制台」；启停与诊断在「设置/诊断」。
  </div>
</template>

<style scoped>
.cq-deprecated-panel {
  padding: var(--sp-3) var(--sp-4);
  border: 1px dashed var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-raised);
  color: var(--text-sub);
  font-size: var(--fs-sm);
  line-height: 1.65;
}
</style>
