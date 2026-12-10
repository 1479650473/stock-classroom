<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import EmptyGuide from '@/components/ui/EmptyGuide.vue'
import Icon from '@/components/Icon.vue'
import { useEChart, cssVar } from '@/composables/useEChart'
import { tooltipStyle } from '@/lib/chartTheme'
import { getFactorIC, type FactorIC } from '@/api'

/**
 * 因子 IC 检验（图表曲线）
 *
 * ## 为什么要看得懂"符号"
 * 因子值取 **`-rank`**，所以：
 *   **IC > 0 → 排名越靠前，未来收益越高（rank 是正向有效因子）**
 *   **IC < 0 → 排名靠前的反而跌（短期反转）**
 * 曲线在 0 上方 = 好。这个方向必须写在图上，否则会把结论读反。
 *
 * ## 必须并排解释的两个量（否则会自相矛盾）
 * 之前的「信号对照」给过 `rank ↔ 窗口累计收益 相关系数 = +0.286`，
 * 而这里的**逐日横截面 IC** 却接近 0。两者不矛盾，因为：
 *   · 前者 = 每只股票**整段窗口累计收益** 与 rank 的相关（n=96，1 个观测/股）
 *   · 后者 = **每个决策日横截面** 上 rank 与次日收益的相关，再按日取均值（标准 IC 口径）
 * 口径不同、结论方向也不同 —— 界面必须把这点讲明，否则用户会以为数据自相矛盾。
 */
const data = ref<FactorIC | null>(null)
const loading = ref(true)
const error = ref('')
const maxH = ref(10)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await getFactorIC(maxH.value)
  } catch (e) {
    error.value = e instanceof Error ? e.message : 'IC 数据加载失败'
    data.value = null
  } finally {
    loading.value = false
  }
}
onMounted(load)

const usable = computed(() => (data.value?.horizons || []).filter((h) => h.available))
const bad = computed(() => (data.value?.horizons || []).filter((h) => !h.available && h.n_dates > 0))

const chartEl = ref<HTMLElement | null>(null)
const { draw } = useEChart(chartEl, () => {
  const hs = usable.value
  if (!hs.length) return {}
  const xs = hs.map((h) => `T+${h.h}`)
  return {
    grid: { left: 52, right: 20, top: 30, bottom: 34 },
    tooltip: {
      trigger: 'axis',
      ...tooltipStyle(),
      formatter: (ps: unknown) => {
        const arr = ps as { dataIndex: number }[]
        const i = arr?.[0]?.dataIndex ?? 0
        const h = hs[i]
        return `持有 <b>${h.h}</b> 个交易日<br/>`
          + `IC 均值 <b>${h.ic != null ? h.ic.toFixed(4) : '—'}</b><br/>`
          + `可用日期 ${h.n_dates} 天 · ICIR ${h.icir ?? '—'}<br/>`
          + `正 IC 占比 ${h.ic_pos_ratio != null ? (h.ic_pos_ratio * 100).toFixed(0) + '%' : '—'}`
      },
    },
    xAxis: {
      type: 'category', data: xs, boundaryGap: false,
      axisLabel: { color: cssVar('--text-faint') },
      axisLine: { lineStyle: { color: cssVar('--border') } },
    },
    yAxis: {
      type: 'value',
      axisLabel: { color: cssVar('--text-faint') },
      splitLine: { lineStyle: { color: cssVar('--border-soft') } },
    },
    series: [
      {
        name: 'IC',
        type: 'line',
        data: hs.map((h) => h.ic),
        smooth: true,
        symbol: 'circle',
        symbolSize: 8,
        lineStyle: { width: 2.5, color: cssVar('--gold') },
        itemStyle: { color: cssVar('--gold') },
        areaStyle: {
          color: {
            type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
            colorStops: [
              { offset: 0, color: 'rgba(212,165,116,0.28)' },
              { offset: 1, color: 'rgba(212,165,116,0.02)' },
            ],
          },
        },
        // 0 轴参考线：IC>0 在线上方 = 因子正向有效
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: cssVar('--text-faint'), type: 'dashed', width: 1 },
          data: [{ yAxis: 0, label: { formatter: 'IC=0（0 上方=正向有效）', color: cssVar('--text-faint'), fontSize: 10, position: 'insideEndTop' } }],
        },
      },
    ],
  }
})
watch(usable, () => draw(), { flush: 'post' })

/** 逐日 IC（h=1）—— 看稳定性 */
const dailyIC = computed(() => (data.value?.by_date || []).filter((x) => x.h === 1))

const verdict = computed(() => {
  const hs = usable.value
  if (!hs.length) return { tone: 'muted', text: '样本不足，无法评估' }
  const meanIc = hs.reduce((a, b) => a + (b.ic ?? 0) * (b.n_dates || 0), 0)
    / Math.max(1, hs.reduce((a, b) => a + (b.n_dates || 0), 0))
  if (Math.abs(meanIc) < 0.02) return { tone: 'muted', text: `IC 均值 ${meanIc.toFixed(4)}，接近 0 —— 本样本内几乎无预测力` }
  return meanIc > 0
    ? { tone: 'ok', text: `IC 均值 ${meanIc.toFixed(4)} > 0 —— 方向为正向有效（样本极小）` }
    : { tone: 'warn', text: `IC 均值 ${meanIc.toFixed(4)} < 0 —— 方向为短期反转（样本极小）` }
})

function num(v: number | null | undefined, nd = 4): string {
  if (v == null || Number.isNaN(v)) return '—'
  return (v >= 0 ? '+' : '') + v.toFixed(nd)
}
</script>

<template>
  <SectionCard
    title="因子 IC 检验"
    :desc="data ? `观测 ${data.precision.decision_days} 个决策日 · 最新价日 ${data.precision.last_price_date} · 因子值取 −rank（越大越好）` : '加载中'"
  >
    <template #actions>
      <select v-model.number="maxH" class="sel" @change="load">
        <option :value="5">最多 5 日</option>
        <option :value="10">最多 10 日</option>
        <option :value="20">最多 20 日</option>
      </select>
      <button class="ui-btn ui-btn--sm" @click="load"><Icon name="refresh" :size="13" /> 刷新</button>
    </template>

    <LoadingBlock v-if="loading && !data" :rows="4" />
    <EmptyGuide
      v-else-if="error || (data && !data.available)"
      icon="alert" title="IC 无法计算"
      :desc="error || data?.reason || '缺少决策文件或未来价格'"
    >
      <template #action><button class="ui-btn" @click="load">重试</button></template>
    </EmptyGuide>

    <template v-else-if="data">
      <!-- 结论条 -->
      <div class="ic__verdict" :class="`v--${verdict.tone}`">
        <span class="ic__dot" />
        <b>{{ verdict.text }}</b>
      </div>

      <!-- 曲线 -->
      <div ref="chartEl" class="ic__chart" />

      <!-- 明细表 -->
      <table class="ic__tbl">
        <thead>
          <tr>
            <th>持有期</th><th>可用日期</th><th>IC 均值</th><th>ICIR</th>
            <th>正 IC 占比</th><th>区间</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="h in data.horizons" :key="h.h" :class="{ 'is-dim': !h.available }">
            <td class="mono">T+{{ h.h }}</td>
            <td>{{ h.n_dates }} 天{{ h.available ? '' : '（不足）' }}</td>
            <td :class="h.ic != null ? (h.ic >= 0 ? 'up' : 'down') : ''">{{ num(h.ic) }}</td>
            <td class="mono">{{ h.icir ?? '—' }}</td>
            <td class="mono">{{ h.ic_pos_ratio != null ? (h.ic_pos_ratio * 100).toFixed(0) + '%' : '—' }}</td>
            <td class="mono">
              <template v-if="h.ic_min != null">[{{ num(h.ic_min, 3) }}, {{ num(h.ic_max, 3) }}]</template>
              <template v-else>—</template>
            </td>
          </tr>
        </tbody>
      </table>

      <!-- 逐日 IC（h=1）：看稳定性 -->
      <div v-if="dailyIC.length" class="ic__daily">
        <span class="ic__daily-k">逐日 IC（T+1）</span>
        <span v-for="d in dailyIC" :key="d.decision_date" class="ic__pt" :class="d.ic >= 0 ? 'up' : 'down'">
          <small>{{ d.decision_date.slice(4, 6) }}-{{ d.decision_date.slice(6, 8) }}</small>
          {{ num(d.ic, 3) }}
        </span>
      </div>

      <!-- 两个口径的说明：必须讲清，否则会以为数据自相矛盾 -->
      <div class="ic__explain">
        <Icon name="info" :size="13" />
        <div>
          <p><b>为什么这里 IC 接近 0，而「信号对照」里窗口累计收益相关性是 +0.286？</b></p>
          <p>
            两者口径不同：<b>本页</b>是「每个决策日横截面」上 rank 与<b>次日收益</b>的相关，再按日取均值（标准 IC 口径）；
            <b>信号对照</b>是每只股票<b>整段窗口累计收益</b>与 rank 的相关（n≈96，每股 1 个观测）。
            后者更受「整段时间的强弱格局」影响（本窗口呈现反转），前者衡量的是<b>逐日预测力</b>。
          </p>
          <p class="ic__warn">
            <b>样本极小</b>（最多 5 个可用日期、越长的持有期日期越少），
            IC 绝对值 &lt; 0.03 基本落在噪音范围。<b>不能据此判断 rank 作为因子的有效性</b>，
            需要更长的决策历史。
          </p>
        </div>
      </div>

      <p class="ic__foot">{{ data.note }}</p>
    </template>
  </SectionCard>
</template>

<style scoped>
.sel {
  height: 26px; padding: 0 6px; font-size: var(--fs-sm);
  background: var(--bg-raised); color: var(--text);
  border: 1px solid var(--hairline); border-radius: var(--radius-sm);
}

.ic__verdict {
  display: flex; align-items: center; gap: 8px;
  padding: 10px 14px; border-radius: var(--radius-md);
  border: 1px solid var(--hairline-soft); background: var(--bg-raised);
  font-size: var(--fs-md); box-shadow: var(--elev-1);
}
.ic__dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-faint); flex: none; }
.v--ok { color: var(--ok); }
.v--ok .ic__dot { background: var(--ok); box-shadow: 0 0 0 4px color-mix(in srgb, var(--ok) 16%, transparent); }
.v--warn { color: var(--warn); }
.v--warn .ic__dot { background: var(--warn); }
.v--muted { color: var(--text-sub); }

.ic__chart { height: 260px; margin: var(--sp-4) 0; }

.ic__tbl { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.ic__tbl th {
  padding: 7px 10px; text-align: right; font-weight: 600;
  font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase;
  color: var(--text-faint); background: var(--bg-overlay);
  border-bottom: 1px solid var(--hairline);
}
.ic__tbl th:first-child, .ic__tbl td:first-child { text-align: left; }
.ic__tbl td { padding: 8px 10px; text-align: right; border-bottom: 1px solid var(--hairline-soft); font-variant-numeric: tabular-nums; }
.ic__tbl td.up { color: var(--up); }
.ic__tbl td.down { color: var(--down); }
.ic__tbl tr.is-dim td { color: var(--text-faint); opacity: .6; }

.ic__daily { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: var(--sp-4); }
.ic__daily-k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.ic__pt {
  display: inline-flex; flex-direction: column; align-items: center; gap: 1px;
  padding: 3px 8px; border-radius: var(--radius-sm);
  background: var(--bg-raised); border: 1px solid var(--hairline-soft);
  font-size: var(--fs-sm); font-variant-numeric: tabular-nums;
}
.ic__pt small { font-size: 10px; color: var(--text-faint); }
.ic__pt.up { color: var(--up); }
.ic__pt.down { color: var(--down); }

.ic__explain {
  display: flex; align-items: flex-start; gap: 7px;
  margin-top: var(--sp-5); padding: 12px 14px;
  border-radius: var(--radius-md);
  background: var(--bg-overlay); border: 1px solid var(--hairline-soft);
  font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.75;
}
.ic__explain > svg { flex: none; margin-top: 3px; color: var(--text-faint); }
.ic__explain p { margin: 0 0 6px; }
.ic__explain p:last-child { margin-bottom: 0; }
.ic__warn { color: var(--warn); }

.ic__foot { margin: var(--sp-3) 0 0; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.6; }
</style>
