<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import EmptyGuide from '@/components/ui/EmptyGuide.vue'
import Icon from '@/components/Icon.vue'
import { getStrategySignalDetail, type SignalDetail, type SignalDay } from '@/api'

/**
 * 信号对照 —— 个股信号演变 + 同期收益
 *
 * ## 需求来源
 * 董事长 2026-10-19：「把连续几日名次变化加上，看看**持仓这一支**这几天信号变化怎么样，
 * **同期收益最高的那只或几只形态是什么样的**」。
 *
 * 这其实是「**信号 vs 实际收益**」对照 —— 直接检验 rank/pred 有没有预测力。
 *
 * ## 口径（界面必须显示，否则数字会被误读）
 * · 观测点 = 有决策文件的交易日（当前 6 个）
 * · 信号 = 当日决策的 rank/pred/ff20/ff_ok；价格 = 该日**收盘价**
 * · 同期收益 = 末个观测点收盘 ÷ 首个观测点收盘 − 1
 * · 取不到价格的标的**剔除**，不插值
 *
 * ## 关键：相关系数的解读方向
 * `rank_return_corr` 是**「rank 数值」与「收益」**的相关系数，
 * 而 rank 数值越**小**表示排名越**靠前**。
 * 所以：**负相关 = 排名靠前的涨得更好（因子有效）**；
 *        **正相关 = 排名靠前的反而跌得更多（短期反转）**。
 * 界面必须写清这个方向，否则会把结论读反。
 */
const data = ref<SignalDetail | null>(null)
const loading = ref(true)
const error = ref('')
const topN = ref(3)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await getStrategySignalDetail(undefined, topN.value)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '信号对照加载失败'
    data.value = null
  } finally {
    loading.value = false
  }
}
onMounted(load)

const ps = computed(() => data.value?.pool_stats)
const target = computed(() => data.value?.target)
const corr = computed(() => ps.value?.rank_return_corr ?? null)

/** 相关系数结论（方向必须说清） */
const corrVerdict = computed(() => {
  const c = corr.value
  if (c == null) return { tone: 'muted', text: '样本不足，无法计算' }
  if (c < -0.1) return { tone: 'ok', text: '负相关 → 排名靠前的涨得更好（本窗口因子有效）' }
  if (c > 0.1) return { tone: 'warn', text: '正相关 → 排名靠前的反而跌得更多（本窗口呈短期反转）' }
  return { tone: 'muted', text: '接近 0 → 本窗口 rank 与收益基本无关' }
})

function pct(v: number | null | undefined, nd = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return (v >= 0 ? '+' : '') + (v * 100).toFixed(nd) + '%'
}
function pctCls(v: number | null | undefined): string {
  if (v == null) return 'flat'
  return v >= 0 ? 'up' : 'down'
}
function fmtDate(d: string): string {
  return d.length === 8 ? `${d.slice(4, 6)}-${d.slice(6, 8)}` : d
}

/** 把 rank 序列渲染成一行小格子（越靠前越"亮"） */
function rankTone(r: number | null | undefined, threshold = 20): string {
  if (r == null) return 'chip chip--miss'
  if (r <= 5) return 'chip chip--hot'
  if (r <= threshold) return 'chip'
  return 'chip chip--out'
}
</script>

<template>
  <SectionCard
    :title="`信号对照 · 持仓 vs 同期收益最高`"
    :desc="data ? `窗口 ${fmtDate(data.window.start)} → ${fmtDate(data.window.end)}（${data.window.days} 个决策日）· 价格取当日收盘 · 取不到价格的不计` : '加载中'"
  >
    <template #actions>
      <select v-model.number="topN" class="sel" @change="load">
        <option :value="1">Top1</option>
        <option :value="3">Top3</option>
        <option :value="5">Top5</option>
      </select>
      <button class="ui-btn ui-btn--sm" @click="load"><Icon name="refresh" :size="13" /> 刷新</button>
    </template>

    <LoadingBlock v-if="loading && !data" :rows="4" />
    <EmptyGuide
      v-else-if="error || (data && !data.available)"
      icon="alert" title="读不到信号对照数据"
      :desc="error || data?.reason || ''"
    >
      <template #action><button class="ui-btn" @click="load">重试</button></template>
    </EmptyGuide>

    <template v-else-if="data && ps">
      <!-- 池内概览 + 相关系数 -->
      <div class="sig__stats">
        <div class="sig__stat">
          <span class="k">池内上涨 / 下跌</span>
          <b><span class="up">{{ ps.up }}</span> / <span class="down">{{ ps.down }}</span> 只</b>
        </div>
        <div class="sig__stat">
          <span class="k">池内中位收益</span>
          <b :class="pctCls(ps.median_return)">{{ pct(ps.median_return) }}</b>
        </div>
        <div class="sig__stat">
          <span class="k">最好 / 最差</span>
          <b><span class="up">{{ pct(ps.best) }}</span> / <span class="down">{{ pct(ps.worst) }}</span></b>
        </div>
        <div class="sig__stat sig__stat--corr">
          <span class="k">rank ↔ 收益 相关系数</span>
          <b :class="`corr corr--${corrVerdict.tone}`">{{ corr != null ? (corr >= 0 ? '+' : '') + corr.toFixed(3) : '—' }}</b>
          <span class="sig__corr-note">{{ corrVerdict.text }}</span>
        </div>
      </div>

      <p class="sig__warn">
        <Icon name="alert" :size="13" />
        <span>
          <b>样本极小（{{ data.window.days }} 个决策日）</b>，相关系数只能看方向，<b>不构成因子有效性结论</b>。
          另：rank 数值越小 = 排名越靠前，所以<b>负相关才代表因子有效</b>。
        </span>
      </p>

      <!-- 持仓信号演变 -->
      <div v-if="target && target.in_decision" class="sig__block">
        <div class="sig__block-hd">
          <span class="sig__block-k">持仓信号演变</span>
          <span class="sig__stock">
            <code class="mono">{{ target.code }}</code> <b>{{ target.name }}</b>
            <span class="sig__ret" :class="pctCls(target.window_return)">同期 {{ pct(target.window_return) }}</span>
          </span>
        </div>
        <table class="sig__tbl">
          <thead>
            <tr>
              <th>日期</th><th>池内排名</th><th>模型打分</th><th>FF20</th><th>FF 低于中位数</th><th>收盘</th><th>累计</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in target.days" :key="d.date">
              <td class="mono">{{ fmtDate(d.date) }}</td>
              <td :class="rankTone(d.rank)">{{ d.rank != null ? Math.round(d.rank) : '—' }}</td>
              <td class="mono">{{ d.pred != null ? d.pred.toFixed(5) : '—' }}</td>
              <td class="mono">{{ d.ff20 != null ? (d.ff20 / 1e6).toFixed(1) + 'M' : '—' }}</td>
              <td :class="d.ff_ok ? 'up' : 'down'">{{ d.ff_ok ? '✓' : '✗' }}</td>
              <td class="mono">{{ d.close ?? '—' }}</td>
              <td :class="pctCls(d.cum_ret)">{{ pct(d.cum_ret) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="sig__empty">当前无持仓或持仓不在决策中</p>

      <!-- 同期收益最高的几只 -->
      <div class="sig__block">
        <div class="sig__block-hd">
          <span class="sig__block-k">同期收益最高（形态对照）</span>
          <span class="sig__hint">看它们的 rank 走势 —— 与持仓对比</span>
        </div>
        <div v-for="t in data.top" :key="t.code" class="sig__perf">
          <div class="sig__perf-hd">
            <code class="mono">{{ t.code }}</code>
            <b>{{ t.name }}</b>
            <span class="sig__ret" :class="pctCls(t.window_return)">{{ pct(t.window_return) }}</span>
          </div>
          <div class="sig__chips">
            <span v-for="d in t.days" :key="d.date" class="sig__chipwrap">
              <span :class="rankTone(d.rank)">{{ d.rank != null ? Math.round(d.rank) : '—' }}</span>
              <small>{{ fmtDate(d.date) }}</small>
            </span>
          </div>
        </div>

        <div v-if="data.worst" class="sig__perf sig__perf--worst">
          <div class="sig__perf-hd">
            <span class="sig__block-k">垫底对照</span>
            <code class="mono">{{ data.worst.code }}</code>
            <b>{{ data.worst.name }}</b>
            <span class="sig__ret" :class="pctCls(data.worst.window_return)">{{ pct(data.worst.window_return) }}</span>
          </div>
          <div class="sig__chips">
            <span v-for="d in data.worst.days" :key="d.date" class="sig__chipwrap">
              <span :class="rankTone(d.rank)">{{ d.rank != null ? Math.round(d.rank) : '—' }}</span>
              <small>{{ fmtDate(d.date) }}</small>
            </span>
          </div>
        </div>
      </div>

      <p class="sig__foot">
        <Icon name="info" :size="12" />
        <span>{{ data.note }} · 信号来自 <code class="mono">{{ data.source.signal }}</code>，价格来自 <code class="mono">{{ data.source.price }}</code></span>
      </p>
    </template>
  </SectionCard>
</template>

<style scoped>
.sel {
  height: 26px; padding: 0 6px; font-size: var(--fs-sm);
  background: var(--bg-raised); color: var(--text);
  border: 1px solid var(--hairline); border-radius: var(--radius-sm);
}

.sig__stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: var(--sp-3); }
.sig__stat {
  display: flex; flex-direction: column; gap: 3px;
  padding: 11px 14px; border-radius: var(--radius-md);
  background: var(--bg-raised); border: 1px solid var(--hairline-soft);
  box-shadow: var(--elev-1);
}
.sig__stat .k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.sig__stat b { font-size: var(--fs-lg); font-variant-numeric: tabular-nums; color: var(--text); }
.sig__stat--corr { grid-column: 1 / -1; }
.sig__corr-note { font-size: var(--fs-xs); color: var(--text-sub); margin-top: 2px; }
.corr--ok { color: var(--ok); }
.corr--warn { color: var(--warn); }
.corr--muted { color: var(--text-sub); }

.sig__warn {
  display: flex; align-items: flex-start; gap: 6px;
  margin: var(--sp-3) 0 0; padding: 9px 12px;
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--warn) 9%, transparent);
  border: 1px solid color-mix(in srgb, var(--warn) 28%, transparent);
  font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.65;
}
.sig__warn > svg { flex: none; margin-top: 2px; color: var(--warn); }

.sig__block { margin-top: var(--sp-5); }
.sig__block-hd { display: flex; align-items: baseline; justify-content: space-between; gap: var(--sp-3); margin-bottom: 9px; flex-wrap: wrap; }
.sig__block-k { font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase; color: var(--text-faint); }
.sig__hint { font-size: var(--fs-xs); color: var(--text-faint); }
.sig__stock { display: inline-flex; align-items: baseline; gap: 7px; font-size: var(--fs-md); }
.sig__ret { font-variant-numeric: tabular-nums; font-weight: 600; font-size: var(--fs-sm); }

.sig__tbl { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.sig__tbl th {
  padding: 7px 10px; text-align: left; font-weight: 600;
  font-size: var(--fs-kicker); letter-spacing: var(--tracking-kicker); text-transform: uppercase;
  color: var(--text-faint); background: var(--bg-overlay);
  border-bottom: 1px solid var(--hairline);
}
.sig__tbl td { padding: 8px 10px; border-bottom: 1px solid var(--hairline-soft); font-variant-numeric: tabular-nums; }
.sig__tbl td.up { color: var(--up); }
.sig__tbl td.down { color: var(--down); }
.sig__tbl td.flat { color: var(--text-faint); }

/* rank 小格 */
.chip {
  display: inline-block; min-width: 30px; padding: 1px 6px; border-radius: var(--radius-sm);
  text-align: center; font-variant-numeric: tabular-nums;
  background: color-mix(in srgb, var(--ok) 12%, transparent); color: var(--text);
  border: 1px solid var(--hairline-soft);
}
.chip--hot { background: color-mix(in srgb, var(--gold) 20%, transparent); color: var(--gold); font-weight: 700; }
.chip--out { background: transparent; color: var(--text-faint); }
.chip--miss { background: transparent; color: var(--text-faint); opacity: .5; }

.sig__perf { padding: 10px 0; border-bottom: 1px dashed var(--hairline-soft); }
.sig__perf:last-child { border-bottom: 0; }
.sig__perf-hd { display: flex; align-items: baseline; gap: 8px; margin-bottom: 7px; font-size: var(--fs-sm); }
.sig__perf--worst { opacity: .82; margin-top: var(--sp-3); border-top: 1px solid var(--hairline-soft); padding-top: var(--sp-3); }
.sig__chips { display: flex; gap: 6px; flex-wrap: wrap; }
.sig__chipwrap { display: inline-flex; flex-direction: column; align-items: center; gap: 2px; }
.sig__chipwrap small { font-size: 10px; color: var(--text-faint); }

.sig__empty { margin: var(--sp-4) 0 0; font-size: var(--fs-sm); color: var(--text-faint); }
.sig__foot {
  display: flex; align-items: flex-start; gap: 6px;
  margin: var(--sp-4) 0 0; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.6;
}
.sig__foot > svg { flex: none; margin-top: 2px; }
</style>
