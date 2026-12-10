<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import DataTable from '@/components/ui/DataTable.vue'
import type { DataColumn } from '@/components/ui/DataTable.vue'
import { getSimAccounts, refreshSim } from '@/api'
import type { SimAccount, SimTrade, SimSnapshot } from '@/api'
import { useEChart, cssVar } from '@/composables/useEChart'
import { tooltipStyle } from '@/lib/chartTheme'

const accounts = ref<SimAccount[]>([])
const dataDate = ref('')
const generated = ref('')
const freshness = ref<SimSnapshot['freshness'] | undefined>()
/** 实盘超额（2026-10-26 新增）：唯一能区分「亏的是市场还是策略」的指标 */
const excess = ref<SimSnapshot['excess']>(undefined)
/** 取价告警：某只标的当日无行情、用了旧价（2026-10-26 新增，避免静默用旧价） */
const priceWarnings = ref<string[]>([])
/** 策略擂台（2026-10-27 新增）：统一起点/成本口径下的策略横向对照 */
const arena = ref<SimSnapshot['arena']>(undefined)
const loading = ref(true)
const error = ref('')
const sel = ref('')
const refreshing = ref(false)

/**
 * 快照落后最新交易日多少个**交易日**（后端按真实交易日历算，不是自然日）。
 *
 * ## 为什么加这个
 * 2026-10-19 实测：模拟盘面板**停了 20 天没人发现**（`data_date` 停在 20260928），
 * 因为页面上只平铺了一行日期文字，**看起来"正常"**。
 * 陈旧数据比缺数据更危险 —— 它会让人以为看到的是最新净值。
 *
 * ## 为什么不用自然日
 * 第一版用"今天 − data_date"的自然日差，结果 10-16 → 10-19（跨周末）显示"已停更 3 天"，
 * **把周末算成了停更**，是误报。交易日历由后端给。
 *
 * 阈值：落后 ≥ 2 个交易日才告警（落后 1 天在盘中属正常 —— 当日行情尚未落库）。
 */
const staleDays = computed<number | null>(() => freshness.value?.trading_days_behind ?? null)
const chartEl = ref<HTMLElement | null>(null)

const cur = computed(() => accounts.value.find((a) => a.name === sel.value) || accounts.value[0] || null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const d = await getSimAccounts()
    accounts.value = d.accounts || []
    dataDate.value = d.data_date
  freshness.value = d.freshness
    excess.value = d.excess || undefined
    priceWarnings.value = d.price_warnings || []
    arena.value = d.arena || undefined
    generated.value = d.generated
    if (!sel.value && accounts.value.length) sel.value = accounts.value[0].name
  } catch (e) {
    error.value = String(e)
  } finally {
    loading.value = false
    await nextTick()
    setTimeout(() => drawChart(), 50)
  }
}

async function doRefresh() {
  refreshing.value = true
  try {
    const d = await refreshSim()
    accounts.value = d.accounts || []
    dataDate.value = d.data_date
  freshness.value = d.freshness
    excess.value = d.excess || undefined
    priceWarnings.value = d.price_warnings || []
    arena.value = d.arena || undefined
    generated.value = d.generated
  } catch (e) {
    error.value = String(e)
  } finally {
    refreshing.value = false
  }
}

onMounted(load)

function fmtNum(n: number | undefined, digits = 0): string {
  if (n === undefined || n === null || !Number.isFinite(n)) return '—'
  return n.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}
function fmtPct(n: number | undefined): string {
  if (n === undefined || n === null || !Number.isFinite(n)) return '—'
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`
}
function fmtPp(n: number | undefined): string {
  if (n === undefined || n === null || !Number.isFinite(n)) return '—'
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)} pp`
}

// ---- 图表：全部账户收益率曲线（归一化到 0） ----
const { draw: drawChart } = useEChart(chartEl, () => {
  const colors = [
    cssVar('--up', '#e05252'), cssVar('--down', '#2ea36e'), cssVar('--accent', '#D4A574'),
    '#7C8CF8', '#E8A33D', '#9B7EDE', '#4FB3BF',
  ]
  const series = accounts.value
    .filter((a) => (a.nav_history || []).length >= 1)
    .map((a, i) => {
      const pts: [string, number][] = []
      for (const h of a.nav_history || []) {
        const dstr = h.date.length === 8
          ? `${h.date.slice(0, 4)}-${h.date.slice(4, 6)}-${h.date.slice(6, 8)}`
          : h.date
        pts.push([dstr, (h.nav / a.init - 1) * 100])
      }
      // 若最后一个点是当前估值，用最新 nav 追加
      const lastNavPct = (a.nav / a.init - 1) * 100
      if (pts.length && Math.abs(pts[pts.length - 1][1] - lastNavPct) > 0.001) {
        const today = new Date()
        const tstr = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`
        pts.push([tstr, lastNavPct])
      }
      return {
        name: a.label,
        type: 'line' as const,
        smooth: true,
        symbol: 'circle',
        symbolSize: 5,
        data: pts,
        itemStyle: { color: colors[i % colors.length] },
        lineStyle: { color: colors[i % colors.length], width: 2 },
      }
    })
  return {
    animation: false,
    grid: { left: 52, right: 24, top: 36, bottom: 36 },
    tooltip: {
      trigger: 'axis',
      ...tooltipStyle(),
      valueFormatter: (v: unknown) => (v === null || v === undefined ? '—' : Number(v).toFixed(2) + '%'),
    },
    legend: { top: 4, textStyle: { color: cssVar('--text-sub', '#9AA4B2'), fontSize: 11 } },
    xAxis: {
      type: 'time',
      axisLine: { lineStyle: { color: cssVar('--border', '#2A2E37') } },
      axisLabel: { color: cssVar('--text-faint', '#6B7280'), fontSize: 10, hideOverlap: true },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLabel: {
        color: cssVar('--text-faint', '#6B7280'),
        fontSize: 10,
        formatter: (v: number) => v.toFixed(1) + '%',
      },
      splitLine: { lineStyle: { color: cssVar('--border', '#2A2E37') } },
    },
    series,
  }
})
// 数据到达后重画曲线
watch(
  () => accounts.value.length,
  async () => {
    await nextTick()
    drawChart()
  },
)

// ---- 持仓表 ----
const posCols: DataColumn[] = [
  { key: 'code', title: '代码', width: '90px', sortable: true },
  { key: 'name', title: '名称', width: '110px' },
  { key: 'leg', title: '腿', width: '70px' },
  { key: 'shares', title: '数量', align: 'right', sortable: true, format: (r) => fmtNum(r.shares as number) },
  { key: 'cost', title: '成本', align: 'right', format: (r) => Number(r.cost).toFixed(3) },
  { key: 'price', title: '现价', align: 'right', format: (r) => Number(r.price).toFixed(3) },
  { key: 'value', title: '市值', align: 'right', sortable: true, format: (r) => fmtNum(r.value as number, 0) },
  {
    key: 'ret_pct', title: '盈亏', align: 'right', sortable: true,
    format: (r) => {
      const v = Number(r.ret_pct)
      return (v >= 0 ? '+' : '') + v.toFixed(2) + '%'
    },
    cellClass: (r) => (Number(r.ret_pct) >= 0 ? 'cell-up' : 'cell-down'),
  },
]

// ---- 交易流水 ----
const tradeCols: DataColumn[] = [
  { key: 'date', title: '日期', width: '95px' },
  { key: 'leg', title: '腿', width: '60px' },
  { key: 'code', title: '代码', width: '90px' },
  {
    key: 'side', title: '方向', width: '60px',
    format: (r) => (String(r.side).toUpperCase() === 'BUY' ? '买入' : '卖出'),
    cellClass: (r) => (String(r.side).toUpperCase() === 'BUY' ? 'cell-up' : 'cell-down'),
  },
  { key: 'shares', title: '数量', align: 'right', format: (r) => fmtNum(r.shares as number) },
  { key: 'price', title: '价格', align: 'right', format: (r) => Number(r.price).toFixed(3) },
  { key: 'amount', title: '金额', align: 'right', format: (r) => fmtNum(r.amount as number, 0) },
  { key: 'fee', title: '费用', align: 'right', format: (r) => Number(r.fee).toFixed(2) },
]

// 交易行加唯一 key
const tradeRows = computed(() =>
  (cur.value?.trades || []).map((t, i) => ({ ...t, idx: i })),
)
void tradeRows

// ---- 交易流水：按账户折叠 + 按调仓日分组 ----
const expanded = reactive<Record<string, boolean>>({})
function toggleTrades(name: string) {
  expanded[name] = !expanded[name]
}

function groupByDate(trades: SimTrade[]) {
  const m = new Map<string, Record<string, unknown>[]>()
  let i = 0
  for (const t of trades) {
    const d = String(t.date)
    if (!m.has(d)) m.set(d, [])
    m.get(d)!.push({ ...t, idx: i++ })
  }
  return [...m.entries()]
    .sort((a, b) => (a[0] < b[0] ? -1 : 1))
    .map(([date, items]) => ({
      date,
      label: date.length === 8 ? `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}` : date,
      items,
    }))
}
</script>

<template>
  <div class="sim-panel">
    <div class="sim-bar">
      <div class="sim-bar__meta">
        <span class="sim-bar__src">体系三 · 本地预测模型</span>
        <span class="sim-bar__sep">·</span>
        <span>数据来源 stock-ml 策略账户（快照由本地训练模型驱动）</span>
        <span class="sim-bar__sep">·</span>
        <span>数据日期 {{ dataDate || '—' }} · 快照 {{ generated || '—' }}</span>
        <!-- 陈旧告警：2026-10-19 实测该面板曾停更 20 天而无人发现（只靠肉眼看日期）。
             现在用颜色 + 文案明确提示，避免再"看起来正常其实没更新"。 -->
        <span v-if="staleDays != null" class="sim-bar__stale" :class="staleDays >= 2 ? 'is-bad' : 'is-ok'">
          {{ staleDays >= 2 ? `⚠ 落后最新交易日 ${staleDays} 天` : '✓ 数据新鲜' }}
        </span>
      </div>
      <button class="btn" :disabled="refreshing" @click="doRefresh">
        {{ refreshing ? '刷新中…' : '刷新数据' }}
      </button>
    </div>

    <!-- 实盘超额（2026-10-26 新增）
         为什么要有：账户绝对收益会被市场 beta 带着走，单看「亏了多少」分不清是市场跌的还是策略不行。
         这条超额 = 实盘累计 − 100 池等权累计，才是「策略有没有 alpha」的唯一直接证据。 -->
    <div v-if="excess?.summary" class="excess">
      <div class="excess__head">
        <span class="excess__title">实盘超额</span>
        <span class="excess__date">{{ excess.data_date }}</span>
        <span class="excess__caliber">
          口径：实盘净值 vs 100 池等权 · 起点 {{ excess.base_date }} = {{ fmtNum(excess.base_nav, 2) }}
        </span>
      </div>
      <div class="excess__body">
        <div class="excess__item">
          <div class="excess__k">实盘累计</div>
          <div class="excess__v" :class="excess.summary.ret_pct >= 0 ? 'up' : 'down'">
            {{ fmtPct(excess.summary.ret_pct) }}
          </div>
        </div>
        <div class="excess__item">
          <div class="excess__k">100 池等权</div>
          <div class="excess__v" :class="excess.summary.pool_ret_pct >= 0 ? 'up' : 'down'">
            {{ fmtPct(excess.summary.pool_ret_pct) }}
          </div>
        </div>
        <div class="excess__item excess__item--main">
          <div class="excess__k">超额</div>
          <div class="excess__v" :class="excess.summary.excess_pp >= 0 ? 'up' : 'down'">
            {{ fmtPp(excess.summary.excess_pp) }}
          </div>
        </div>
        <div class="excess__item">
          <div class="excess__k">超额区间</div>
          <div class="excess__v excess__v--sm">
            {{ fmtPp(excess.summary.excess_min_pp) }} ~ {{ fmtPp(excess.summary.excess_max_pp) }}
          </div>
        </div>
        <div class="excess__item">
          <div class="excess__k">实盘最大回撤</div>
          <div class="excess__v excess__v--sm down">{{ excess.summary.max_drawdown_pct.toFixed(2) }}%</div>
        </div>
        <div class="excess__item">
          <div class="excess__k">样本</div>
          <div class="excess__v excess__v--sm">{{ excess.summary.days }} 个交易日</div>
        </div>
      </div>
      <div class="excess__hint">
        样本不足 60 个交易日 → <b>只能看方向，不能下结论</b>。超额为负只说明「跑输同池等权」，
        不代表「策略坏了」；反过来，绝对亏损也可能纯粹是市场跌的。
      </div>
      <div v-if="excess.warnings?.length" class="excess__warn">
        ⚠ {{ excess.warnings.join('；') }}
      </div>
    </div>

    <!-- 策略擂台（2026-10-27 新增）
         为什么单独一块：现有 5 个模拟账户起点不同（9-11 / 9-18 / 10-16）、本金不同、
         combo 与 twostage 已停摆 —— 横向比没有意义。这里全部重放到同一起点、同一成本口径。 -->
    <div v-if="arena?.rows?.length" class="arena">
      <div class="arena__head">
        <span class="arena__title">策略擂台 · 统一口径</span>
        <span class="arena__meta">
          {{ arena.start }} → {{ arena.end }} · {{ arena.rows[0]?.summary?.days }} 个交易日 ·
          统一本金 {{ fmtNum(arena.init_cash, 0) }}（比较口径，非实盘本金）
        </span>
      </div>
      <table class="arena__tbl">
        <thead>
          <tr>
            <th>策略</th>
            <th>累计收益</th>
            <th>最大回撤</th>
            <th>超额 vs 池等权</th>
            <th>超额 vs 池5日</th>
            <th>成交</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in arena.rows" :key="r.name" :class="{ 'is-bench': r.name.startsWith('bench') }">
            <td class="arena__name">{{ r.label }}</td>
            <td :class="r.summary.ret_pct >= 0 ? 'up' : 'down'">{{ fmtPct(r.summary.ret_pct) }}</td>
            <td class="down">{{ r.summary.mdd_pct.toFixed(2) }}%</td>
            <td :class="r.summary.excess_vs_hold_pp >= 0 ? 'up' : 'down'">{{ fmtPp(r.summary.excess_vs_hold_pp) }}</td>
            <td :class="r.summary.excess_vs_5d_pp >= 0 ? 'up' : 'down'">{{ fmtPp(r.summary.excess_vs_5d_pp) }}</td>
            <td class="arena__num">{{ r.summary.trades }}</td>
          </tr>
        </tbody>
      </table>
      <div class="excess__hint">
        {{ arena.note }}｜回补段<b>未启用排雷与 ST 过滤</b>（无 point-in-time 公告源，避免前视偏差）；
        样本不足 60 个交易日 → 只看方向、不下结论。
      </div>
    </div>

    <div v-if="error" class="err-box">加载失败：{{ error }}</div>

    <div v-if="priceWarnings.length" class="price-warn">
      ⚠ {{ priceWarnings.length }} 条取价告警（部分标的当日无行情，按最近可得价估值）：
      {{ priceWarnings.slice(0, 4).join('；') }}{{ priceWarnings.length > 4 ? ' …' : '' }}
    </div>

    <!-- 账户卡片 -->
    <div class="acc-grid">
      <div
        v-for="a in accounts"
        :key="a.name"
        class="acc-card"
        :class="{ active: a.name === (cur?.name || ''), 'is-frozen': a.status === 'frozen' }"
        :title="a.status === 'frozen' ? (a.frozen_reason || '已停止调仓') : ''"
        @click="sel = a.name"
      >
        <div class="acc-label">
          {{ a.label }}
          <span v-if="a.status === 'frozen'" class="acc-frozen">已冻结</span>
          <span v-else-if="(a.nav_lag || 0) >= 3" class="acc-frozen acc-frozen--warn">
            台账停更 {{ a.nav_lag }} 天
          </span>
        </div>
        <div class="acc-nav">{{ fmtNum(a.nav, 0) }}</div>
        <div class="acc-ret" :class="a.ret_pct >= 0 ? 'up' : 'down'">
          {{ a.ret_pct >= 0 ? '+' : '' }}{{ a.ret_pct.toFixed(2) }}%
        </div>
        <div class="acc-sub">
          {{ a.positions.length }} 持仓 · {{ a.strategy || '—' }}
          <span v-if="a.status === 'frozen'"> · 停更 {{ a.nav_date || '—' }}</span>
        </div>
        <div v-if="a.legs" class="acc-legs">
          <span v-for="l in a.legs" :key="l.name">{{ l.name }} {{ fmtNum(l.nav, 0) }}</span>
        </div>
      </div>
    </div>

    <!-- 净值曲线 -->
    <SectionCard title="净值曲线" desc="各账户累计收益率（起点归一化）">
      <div ref="chartEl" style="height: 300px; width: 100%"></div>
    </SectionCard>

    <!-- 持仓 -->
    <SectionCard v-if="cur" :title="`持仓明细 · ${cur.label}`" :desc="`${cur.positions.length} 只 · 市值 ${fmtNum(cur.mv, 0)} · 现金 ${fmtNum(cur.cash, 0)}`">
      <DataTable :columns="posCols" :rows="cur.positions" row-key="code" :page-size="10" storage-key="sim-pos" />
    </SectionCard>

    <!-- 交易流水：按账户折叠 · 按调仓日分组 -->
    <SectionCard title="交易流水" desc="点击账户展开 · 按调仓日分组">
      <div v-for="a in accounts" :key="a.name" class="trade-acc">
        <div class="trade-acc-head" @click="toggleTrades(a.name)">
          <span class="caret">{{ expanded[a.name] ? '▾' : '▸' }}</span>
          <span class="trade-acc-name">{{ a.label }}</span>
          <span class="trade-acc-count">{{ (a.trades || []).length }} 笔</span>
        </div>
        <div v-if="expanded[a.name]" class="trade-acc-body">
          <div v-for="g in groupByDate(a.trades || [])" :key="g.date" class="trade-day">
            <div class="trade-day-head">{{ g.label }} · 调仓（{{ g.items.length }} 笔）</div>
            <DataTable :columns="tradeCols" :rows="g.items" row-key="idx" :page-size="0" />
          </div>
        </div>
      </div>
      <div v-if="!accounts.length" class="acc-empty">暂无账户数据</div>
    </SectionCard>
  </div>
</template>

<style scoped>
.sim-panel { display: flex; flex-direction: column; gap: 2px; }
.sim-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 2px 2px 12px;
  flex-wrap: wrap;
}
.sim-bar__meta { font-size: 12px; color: var(--text-faint); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.sim-bar__src { color: var(--accent); font-weight: 600; }
.sim-bar__sep { color: var(--border-strong); }

.btn {
  padding: 6px 16px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--bg-raised);
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
  transition: all 0.15s;
}
.btn:hover:not(:disabled) {
  border-color: var(--accent);
  color: var(--accent);
}
.btn:disabled { opacity: 0.5; cursor: default; }

.acc-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.acc-card {
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-soft);
  background: linear-gradient(180deg, var(--bg-raised), var(--bg-panel));
  cursor: pointer;
  transition: border-color 0.15s, transform 0.15s;
}
.acc-card:hover { transform: translateY(-2px); border-color: var(--border-strong); }
.acc-card.active { border-color: var(--accent); }
.acc-label { font-size: 12px; color: var(--text-sub); margin-bottom: 6px; }
.acc-nav { font-size: 22px; font-weight: 600; color: var(--text); font-variant-numeric: tabular-nums; }
.acc-ret { font-size: 14px; font-weight: 600; margin-top: 2px; }
.acc-ret.up { color: var(--up); }
.acc-ret.down { color: var(--down); }
.acc-sub { font-size: 11px; color: var(--text-faint); margin-top: 6px; }
.acc-legs { display: flex; gap: 8px; font-size: 10px; color: var(--text-faint); margin-top: 4px; }
.acc-card.is-frozen { opacity: 0.62; border-style: dashed; }
.acc-frozen {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 6px;
  font-size: 10px;
  line-height: 16px;
  color: var(--text-faint);
  border: 1px dashed var(--border-strong);
  vertical-align: 1px;
}

/* ---- 实盘超额条 ---- */
.excess {
  margin: 0 0 14px;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-soft);
  background: linear-gradient(180deg, var(--bg-raised), var(--bg-panel));
}
.excess__head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.excess__title { font-size: 13px; font-weight: 600; color: var(--accent); }
.excess__date { font-size: 12px; color: var(--text-sub); font-variant-numeric: tabular-nums; }
.excess__caliber { font-size: 11px; color: var(--text-faint); }
.excess__body { display: flex; gap: 26px; flex-wrap: wrap; }
.excess__item { display: flex; flex-direction: column; gap: 2px; min-width: 88px; }
.excess__k { font-size: 11px; color: var(--text-faint); }
.excess__v { font-size: 18px; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--text); }
.excess__v--sm { font-size: 13px; font-weight: 500; }
.excess__v.up { color: var(--up); }
.excess__v.down { color: var(--down); }
.excess__item--main .excess__v { font-size: 24px; }
.excess__hint { margin-top: 10px; font-size: 11px; line-height: 1.6; color: var(--text-faint); }
.excess__warn {
  margin-top: 8px;
  font-size: 11px;
  color: var(--down);
}
.acc-frozen--warn { color: var(--down); border-color: color-mix(in srgb, var(--down) 45%, transparent); }

/* ---- 策略擂台 ---- */
.arena {
  margin: 0 0 14px;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-soft);
  background: linear-gradient(180deg, var(--bg-raised), var(--bg-panel));
}
.arena__head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.arena__title { font-size: 13px; font-weight: 600; color: var(--accent); }
.arena__meta { font-size: 11px; color: var(--text-faint); }
.arena__tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
.arena__tbl th {
  text-align: right; font-weight: 500; color: var(--text-faint); font-size: 11px;
  padding: 4px 8px; border-bottom: 1px solid var(--border-soft);
}
.arena__tbl th:first-child { text-align: left; }
.arena__tbl td { padding: 6px 8px; border-bottom: 1px solid var(--border-soft); text-align: right; font-variant-numeric: tabular-nums; }
.arena__tbl td:first-child { text-align: left; }
.arena__tbl tr.is-bench td { color: var(--text-faint); }
.arena__name { color: var(--text); }
.arena__num { color: var(--text-faint); }
.price-warn {
  margin: 0 0 12px;
  padding: 8px 12px;
  border-radius: 8px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--down);
  background: color-mix(in srgb, var(--down) 8%, transparent);
  border: 1px dashed color-mix(in srgb, var(--down) 35%, transparent);
}

.err-box {
  padding: 10px 14px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--up) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--up) 35%, transparent);
  color: var(--up);
  font-size: 13px;
  margin-bottom: 14px;
}

/* ---- 交易流水折叠区（按账户） ---- */
.trade-acc {
  border: 1px solid var(--border-soft);
  border-radius: 10px;
  margin-bottom: 10px;
  overflow: hidden;
}
.trade-acc-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  cursor: pointer;
  background: var(--bg-raised);
  transition: background 0.15s;
}
.trade-acc-head:hover { background: var(--bg-hover); }
.trade-acc-head .caret { color: var(--accent); font-size: 12px; width: 14px; }
.trade-acc-name { font-size: 14px; font-weight: 600; color: var(--text); }
.trade-acc-count { font-size: 12px; color: var(--text-faint); margin-left: auto; }
.trade-acc-body { padding: 10px 12px; }
.trade-day { margin-bottom: 14px; }
.trade-day:last-child { margin-bottom: 2px; }
.trade-day-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--accent);
  padding: 4px 0 8px 2px;
  border-bottom: 1px dashed var(--border);
  margin-bottom: 8px;
}
.acc-empty { padding: 16px; text-align: center; color: var(--text-faint); font-size: 13px; }
/* 陈旧告警徽章：停更 >=3 天标红（覆盖周五→周一的正常间隔），否则淡绿 */
.sim-bar__stale {
  padding: 1px 8px; border-radius: var(--radius-pill);
  font-size: var(--fs-xs); font-weight: 600; white-space: nowrap;
}
.sim-bar__stale.is-ok { color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); }
.sim-bar__stale.is-bad {
  color: var(--up); background: color-mix(in srgb, var(--up) 14%, transparent);
  border: 1px solid color-mix(in srgb, var(--up) 32%, transparent);
}
</style>
