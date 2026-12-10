<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppPage from '@/components/ui/AppPage.vue'
import SegmentedControl from '@/components/ui/SegmentedControl.vue'
import EnvReplay from '@/views/v6/EnvReplay.vue'
import StrategyReplay from '@/views/StrategyReplay.vue'

/**
 * 一级页面「交易模型」= 两种回放模式的统一入口（2026-10-30 合并）：
 *   · 环境回放（env-v2）：手动/模型逐日决策，权威执行器实时撮合
 *   · 策略回放：对已有固定策略的历史表现逐日重放（原「策略」页里的 tab）
 * 两者的数据来源与交互不同，但都属于"回放复盘"，所以放在同一页用模式切换。
 */
type Mode = 'env' | 'strategy'

const MODES = [
  { value: 'env', label: '环境回放 · 逐日决策', icon: 'backtest' },
  { value: 'strategy', label: '策略回放 · 固定策略', icon: 'play' },
]

const route = useRoute()
const router = useRouter()

function normalize(v: unknown): Mode {
  return String(v || '') === 'strategy' ? 'strategy' : 'env'
}

const mode = ref<Mode>(normalize(route.query.mode))

watch(mode, (v) => {
  if (route.query.mode !== v) router.replace({ query: { ...route.query, mode: v } })
})
watch(
  () => route.query.mode,
  (v) => {
    const n = normalize(v)
    if (n !== mode.value) mode.value = n
  },
)
</script>

<template>
  <AppPage title="交易模型" subtitle="逐日回放 · 决策复盘 · 策略验证">
    <div class="mode-bar">
      <SegmentedControl
        :model-value="mode"
        :options="MODES"
        @update:model-value="(v) => (mode = v as Mode)"
      />
      <span class="mode-hint">
        <template v-if="mode === 'env'">
          <b>环境回放</b>：由执行器逐日撮合你的 Buy / Wait / Hold / Sell，成本与规则不可绕过
        </template>
        <template v-else>
          <b>策略回放</b>：选择已注册策略，按历史信号逐日播放买卖点与账户权益
        </template>
      </span>
    </div>

    <EnvReplay v-if="mode === 'env'" />
    <StrategyReplay v-else embedded />
  </AppPage>
</template>

<style scoped>
.mode-bar {
  display: flex; align-items: center; gap: var(--sp-4); flex-wrap: wrap;
  margin-bottom: var(--gap-sec);
}
.mode-hint { font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.7; }
.mode-hint b { color: var(--text-sub); font-weight: 600; }
</style>
