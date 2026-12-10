<script setup lang="ts">
/**
 * 指标条：一排紧凑的「键 → 值」格子，用于因子/组合的关键指标。
 *
 * 为什么不复用 StatTile：StatTile 是"大卡片"语义（工作台概览用），
 * 研究表里一行要塞 6–9 个指标，需要的是等宽、无图标、可换行、密度高的条。
 */
export interface MetricItem {
  k: string
  v: string
  /** 语气色：up=红涨 / down=绿跌 / warn / neutral / accent */
  tone?: 'up' | 'down' | 'warn' | 'neutral' | 'accent'
  /** hover 提示（说明这个指标怎么算） */
  hint?: string
}

withDefaults(defineProps<{ items: MetricItem[]; minWidth?: number }>(), { minWidth: 88 })

const TONE: Record<string, string> = {
  up: 'alp-tone-pos',
  down: 'alp-tone-neg',
  warn: 'alp-tone-warn',
  neutral: 'alp-tone-neutral',
  accent: 'alp-tone-accent',
}
</script>

<template>
  <div class="alp-metrics">
    <div
      v-for="it in items"
      :key="it.k"
      class="alp-metric"
      :style="{ flexBasis: minWidth + 'px' }"
      :title="it.hint || it.k"
    >
      <span class="alp-metric__k">{{ it.k }}</span>
      <span class="alp-metric__v" :class="TONE[it.tone || 'neutral']">{{ it.v }}</span>
    </div>
  </div>
</template>
