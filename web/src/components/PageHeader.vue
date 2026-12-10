<script setup lang="ts">
withDefaults(defineProps<{ title: string; subtitle?: string; embedded?: boolean }>(), { embedded: false })
defineSlots<{ right?: {} }>()
</script>

<template>
  <div class="page-header" :class="{ 'page-header--embedded': embedded }">
    <div v-if="!embedded">
      <h1 class="title">{{ title }}</h1>
      <p v-if="subtitle" class="sub">{{ subtitle }}</p>
    </div>
    <div v-if="$slots.right" class="right">
      <slot name="right" />
    </div>
  </div>
</template>

<style scoped>
.page-header {
  position: relative;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  /* 标题区下方留出一道"金线"的空间，形成全站统一的页首节奏 */
  margin-bottom: var(--sp-5);
  padding-bottom: var(--sp-4);
  gap: var(--sp-4);
}
/* 页首金线：从左起、向右淡出 —— 全站每页都有，是最强的统一记号。
   刻意只占 ~92% 宽并淡出，避免"横贯一条实线"的死板感。 */
.page-header::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 1px;
  background: linear-gradient(
    90deg,
    color-mix(in srgb, var(--gold) 55%, transparent),
    color-mix(in srgb, var(--gold) 18%, transparent) 42%,
    transparent 92%
  );
  pointer-events: none;
}
.title {
  margin: 0;
  font-size: var(--fs-xl);
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--text);
}
.sub {
  margin: var(--sp-1) 0 0;
  color: var(--text-sub);
  font-size: var(--fs-md);
}
/* 嵌入模式：页首线不画（父级已有卡片框，再画一条会重复） */
.page-header--embedded {
  margin-bottom: var(--sp-3);
  padding-bottom: 0;
  justify-content: flex-end;
}
.page-header--embedded::after { display: none; }
.right {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex: none;
}
</style>
