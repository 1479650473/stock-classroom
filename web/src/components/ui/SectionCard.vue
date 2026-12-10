<script setup lang="ts">
/**
 * 区块卡片：页面内的功能分区。标题/说明在左，操作在右，内容区可选内边距。
 * 用于替代各页手写的 Card + 标题结构。
 */
withDefaults(
  defineProps<{
    title?: string
    desc?: string
    /** 内容区是否加内边距（默认 true） */
    padded?: boolean
  }>(),
  { padded: true },
)
</script>

<template>
  <section class="sec-card">
    <header v-if="title || desc || $slots.actions" class="sec-card__head">
      <div class="sec-card__titles">
        <h2 v-if="title" class="sec-card__title">{{ title }}</h2>
        <p v-if="desc" class="sec-card__desc">{{ desc }}</p>
      </div>
      <div v-if="$slots.actions" class="sec-card__actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="sec-card__body" :class="{ 'sec-card__body--pad': padded }">
      <slot />
    </div>
  </section>
</template>

<style scoped>
.sec-card {
  position: relative;
  background: var(--surface-grad);
  border: 1px solid var(--hairline-soft);
  border-radius: var(--radius-lg);
  overflow: hidden;
  box-shadow: var(--elev-1);
  transition: border-color var(--dur-fast) var(--ease), box-shadow var(--dur-fast) var(--ease);
}
.sec-card:hover { border-color: color-mix(in srgb, var(--border-strong) 80%, transparent); }
/* 顶部发丝高光：1px 渐变亮边（mask 技法，来自 Uiverse 边框思路） */
.sec-card::before {
  content: '';
  position: absolute;
  inset: 0 0 auto 0;
  height: 1px;
  background: linear-gradient(90deg, transparent, color-mix(in srgb, var(--gold) 46%, transparent) 45%, transparent 75%);
  pointer-events: none;
}
.sec-card__head {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  padding: var(--sp-4) var(--sp-5);
  border-bottom: 1px solid var(--hairline-soft);
  /* 头部比卡身略亮一档：标题区与内容区有层次，不是一整块平色 */
  background: var(--sheen-top);
}
.sec-card__titles { min-width: 0; }

/* ── 视觉签名：标题前的金色竖记号 ──
   每个 SectionCard 都有，成为可识别的统一记号（对应 tokens 的 --tick）。
   用 ::before 而非额外 DOM：不污染结构；纯装饰，不干扰读屏。 */
.sec-card__title {
  position: relative;
  margin: 0;
  padding-left: 11px;
  font-size: var(--fs-lg);
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--text);
}
.sec-card__title::before {
  content: '';
  position: absolute;
  left: 0;
  top: 50%;
  transform: translateY(-50%);
  width: 3px;
  height: 0.9em;
  border-radius: 2px;
  background: var(--tick);
}

.sec-card__desc {
  margin: 3px 0 0;
  padding-left: 11px;
  font-size: var(--fs-sm);
  color: var(--text-faint);
}
.sec-card__actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex: none;
}
.sec-card__body { padding: 0; }
.sec-card__body--pad { padding: var(--sp-5); }
</style>
