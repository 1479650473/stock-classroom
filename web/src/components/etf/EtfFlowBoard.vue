<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getEtfFlow, type EtfFlowResp } from '@/api/datahub'

/**
 * ETF 资金看板（嵌在行情页 ETF Tab 内）。
 *
 * 复刻「重点ETF资金看板」可公开复刻的部分：
 *  - 20 大宽基 ETF 成交额榜（占比 = 成交额 / Top20 合计）
 *  - 宽基分类聚合（沪深300/中证1000/中证500/科创50/中证A500/创业板指/…）
 *  - 申赎口径净流入矩阵（红=净申购 绿=净赎回），自 2026-11-06 起自建、逐日累积
 *
 * 数据：`data/etf_flow.db` ← `scripts/etf_flow_sync.py`（东财 ETF 快照 + 份额变化×净值）。
 * 交互：点击任意 ETF 行 → emit('open', code, name)，由父组件（EtfPanel）切回行情并载入 K 线。
 */
const emit = defineEmits<{ open: [code: string, name: string] }>()

const data = ref<EtfFlowResp | null>(null)
const loading = ref(true)
const errMsg = ref('')

async function load(fresh = false) {
  loading.value = !data.value
  errMsg.value = ''
  try {
    data.value = await getEtfFlow(fresh)
  } catch (e) {
    errMsg.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}
onMounted(() => load())

const summary = computed(() => data.value?.summary)
const top = computed(() => data.value?.top20 || [])
const cats = computed(() => data.value?.categories || [])
const matrix = computed(() => data.value?.flow_matrix || [])
const hasFlow = computed(() => !!summary.value?.has_flow)

function fmt(v: number | null | undefined, d = 2) {
  if (v === null || v === undefined) return '—'
  return v.toFixed(d)
}
function pct(v: number | null | undefined) {
  if (v === null || v === undefined) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(2)}%`
}
function flowCls(v: number | null | undefined) {
  if (v === null || v === undefined) return ''
  if (v > 0) return 'flow-up'
  if (v < 0) return 'flow-down'
  return ''
}
function cellTone(v: number) {
  const a = Math.min(Math.abs(v) / 200, 1)
  if (v > 0) return { background: `rgba(229, 72, 77, ${0.06 + a * 0.5})` }
  if (v < 0) return { background: `rgba(63, 185, 80, ${0.06 + a * 0.5})` }
  return {}
}
</script>

<template>
  <div class="etf-flow">
    <div v-if="errMsg" class="ef-err">加载失败：{{ errMsg }}</div>
    <div v-else-if="loading" class="ef-loading">加载中…</div>
    <template v-else-if="data && !data.available">
      <div class="ef-empty">
        暂无数据：{{ data.reason }}
        <div class="ef-empty__hint">先运行 <code>python scripts/etf_flow_sync.py --mode daily</code>。</div>
      </div>
    </template>
    <template v-else-if="data">
      <div class="ef-head">
        <div>
          <div class="ef-title">ETF 资金看板</div>
          <div class="ef-sub">
            数据日期 <b>{{ data.date }}</b> · 同步于 {{ data.synced_at || '—' }} · 来源：东财 ETF 快照（akshare）
          </div>
        </div>
        <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="load(true)">刷新</button>
      </div>

      <div class="ef-tiles">
        <div class="ef-tile">
          <div class="ef-tile__label">ETF 数量</div>
          <div class="ef-tile__value">{{ summary?.etf_count ?? 0 }}</div>
        </div>
        <div class="ef-tile">
          <div class="ef-tile__label">全市场成交额</div>
          <div class="ef-tile__value">{{ fmt(summary?.total_amount) }}<span class="ef-unit">亿</span></div>
        </div>
        <div class="ef-tile">
          <div class="ef-tile__label">宽基成交额</div>
          <div class="ef-tile__value">{{ fmt(summary?.broad_amount) }}<span class="ef-unit">亿</span></div>
        </div>
        <div class="ef-tile">
          <div class="ef-tile__label">净流入天数</div>
          <div class="ef-tile__value">{{ summary?.flow_days ?? 0 }}</div>
        </div>
      </div>

      <section class="ef-card">
        <h3 class="ef-card__title">20 大 ETF 成交额榜（宽基股票 ETF）<span class="ef-hint">点击行看 K 线</span></h3>
        <table class="ef-table">
          <thead>
            <tr>
              <th style="width: 42px">#</th>
              <th>代码</th>
              <th>名称</th>
              <th class="num">成交额(亿)</th>
              <th style="width: 220px">占比</th>
              <th class="num">涨跌幅</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(t, i) in top" :key="t.code" class="ef-row" @click="emit('open', t.code, t.name)">
              <td class="muted">{{ i + 1 }}</td>
              <td class="mono">{{ t.code }}</td>
              <td>{{ t.name }}</td>
              <td class="num strong">{{ fmt(t.amount) }}</td>
              <td>
                <div class="bar-wrap">
                  <div class="bar" :style="{ width: `${Math.min((t.ratio || 0) * 4, 100)}%` }" />
                  <span class="bar-label">{{ fmt(t.ratio) }}%</span>
                </div>
              </td>
              <td class="num" :class="flowCls(t.pct)">{{ pct(t.pct) }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <section class="ef-card">
        <h3 class="ef-card__title">宽基分类（当日成交额 / 平均涨跌幅 / 最新净流入）</h3>
        <table class="ef-table">
          <thead>
            <tr>
              <th>分类</th>
              <th class="num">ETF 数</th>
              <th class="num">当日成交额(亿)</th>
              <th class="num">平均涨跌幅</th>
              <th class="num">最新净流入(亿)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="c in cats" :key="c.category">
              <td>{{ c.category }}</td>
              <td class="num">{{ c.count }}</td>
              <td class="num">{{ fmt(c.amount) }}</td>
              <td class="num" :class="flowCls(c.pct_avg)">{{ pct(c.pct_avg) }}</td>
              <td class="num" :class="flowCls(c.net_flow)">{{ c.net_flow === null ? '待积累' : fmt(c.net_flow) }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <section class="ef-card">
        <h3 class="ef-card__title">宽基 ETF 日度净流入（申赎口径，亿元）</h3>
        <div class="ef-note">
          <b>自建序列</b>：净流入 = 份额变化 × IOPV/收盘价。免费源只提供「当日快照份额」，无历史份额，
          因此该序列自 <b>2026-11-06</b> 起逐日累积；红色 = 净申购，绿色 = 净赎回。
        </div>
        <div v-if="!hasFlow" class="ef-empty ef-empty--inline">
          还没有可用的份额变化数据（第一日只落快照，下一交易日开始出现净流入）。
        </div>
        <div v-else class="ef-matrix-wrap">
          <table class="ef-table ef-table--matrix">
            <thead>
              <tr>
                <th class="sticky-col">日期</th>
                <th v-for="c in data.flow_categories" :key="c" class="num">{{ c }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in [...matrix].reverse()" :key="row.date">
                <td class="sticky-col mono">{{ row.date }}</td>
                <td v-for="c in data.flow_categories" :key="c" class="num" :style="cellTone(row.cells[c] ?? 0)">
                  {{ row.cells[c] === undefined ? '—' : (row.cells[c] > 0 ? '+' : '') + row.cells[c] }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.etf-flow { display: flex; flex-direction: column; gap: var(--sp-4); }
.ef-head { display: flex; align-items: flex-end; justify-content: space-between; }
.ef-title { font-size: var(--fs-xl); font-weight: 650; }
.ef-sub { font-size: var(--fs-xs); color: var(--text-sub); margin-top: 4px; }
.ef-err { color: var(--down, #e5484d); font-size: var(--fs-sm); }
.ef-loading { color: var(--text-sub); font-size: var(--fs-sm); }
.ef-empty { padding: 16px; border: 1px dashed var(--border-soft); border-radius: 8px; color: var(--text-sub); font-size: var(--fs-sm); }
.ef-empty--inline { padding: 10px; }
.ef-empty__hint { margin-top: 6px; }
.ef-tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--sp-3); }
.ef-tile { padding: 10px 12px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); }
.ef-tile__label { font-size: var(--fs-xs); color: var(--text-sub); }
.ef-tile__value { font-size: var(--fs-xl); font-weight: 650; margin-top: 2px; font-variant-numeric: tabular-nums; }
.ef-unit { font-size: var(--fs-xs); font-weight: 400; color: var(--text-sub); margin-left: 2px; }
.ef-card { border: 1px solid var(--border-soft); border-radius: 8px; overflow: hidden; }
.ef-card__title { margin: 0; padding: 10px 12px; font-size: var(--fs-md); font-weight: 600; border-bottom: 1px solid var(--border-soft); }
.ef-hint { font-size: var(--fs-xs); font-weight: 400; color: var(--text-faint); margin-left: 8px; }
.ef-table { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.ef-table th, .ef-table td { padding: 6px 10px; border-bottom: 1px solid var(--border-soft); text-align: left; }
.ef-table th { color: var(--text-sub); font-weight: 500; font-size: var(--fs-xs); white-space: nowrap; }
.ef-table .num { text-align: right; font-variant-numeric: tabular-nums; }
.ef-table .strong { font-weight: 600; }
.ef-table .muted { color: var(--text-sub); }
.ef-table .mono { font-family: var(--font-mono, ui-monospace, monospace); }
.ef-row { cursor: pointer; }
.ef-row:hover { background: var(--bg-hover, rgba(127, 127, 127, 0.08)); }
.flow-up { color: #e5484d; }
.flow-down { color: #3fb950; }
.bar-wrap { position: relative; height: 16px; background: rgba(127, 127, 127, 0.12); border-radius: 3px; }
.bar { height: 100%; background: linear-gradient(90deg, rgba(122, 162, 247, 0.5), rgba(122, 162, 247, 0.9)); border-radius: 3px; }
.bar-label { position: absolute; right: 6px; top: -1px; font-size: 11px; color: var(--text-sub); }
.ef-note { font-size: var(--fs-xs); color: var(--text-sub); padding: 8px 10px 12px; line-height: 1.7; }
.ef-matrix-wrap { overflow-x: auto; }
.ef-table--matrix th, .ef-table--matrix td { padding: 5px 8px; font-size: var(--fs-xs); white-space: nowrap; }
.ef-table--matrix .sticky-col { position: sticky; left: 0; background: var(--bg-panel, var(--bg)); }
</style>
