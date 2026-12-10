<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Icon from '@/components/Icon.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import StatTile from '@/components/ui/StatTile.vue'
import { getInventory, getSources, getTableDetail, refreshInventory, STATUS_META } from '@/api/datahub'
import type { FreshStatus, Inventory, SourcesResp, TableDetail, TableStat } from '@/api/datahub'
import { useEChart, cssVar } from '@/composables/useEChart'
import { useToastStore } from '@/stores/toast'

/**
 * 数据资产（数据库）可视化。
 *
 * 视觉分工：
 *  - 顶部数字块：规模一眼看清（多少库/多少表/多少行/多新）
 *  - 左 treemap：体积构成（分类 → 库），面积 = 磁盘占用
 *  - 右 横条（对数轴）：行数 Top 表，跨 6 个数量级也能同屏比较
 *  - 中部：**核心数据新鲜度**（每个业务数据类型的最新日期/滞后，来自 data_registry）
 *  - 底部：可搜索/筛选的全表清单，点开抽屉看列定义 + 样本
 */
const toast = useToastStore()
const inv = ref<Inventory | null>(null)
const src = ref<SourcesResp | null>(null)
const loading = ref(true)
const errMsg = ref('')

const q = ref('')
const cat = ref('all')
const onlyStale = ref(false)
const sortKey = ref<'rows' | 'latest' | 'name'>('rows')
const sortDesc = ref(true)

const detail = ref<TableDetail | null>(null)
const detailOpen = ref(false)
const detailLoading = ref(false)

async function load(fresh = false) {
  loading.value = !inv.value
  errMsg.value = ''
  try {
    const [i, s] = await Promise.all([getInventory(fresh), getSources(fresh)])
    inv.value = i
    src.value = s
  } catch (e) {
    errMsg.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

onMounted(() => load())

const CATE_COLORS: Record<string, string> = {
  market: '#7AA2F7', derived: '#D4A574', flow: '#E5484D', fundamental: '#3FB950',
  info: '#A78BFA', fund: '#22D3EE', macro: '#9AA3B0', trade: '#D29922',
}
function cateLabel(key: string) {
  return src.value?.categories.find((c) => c.key === key)?.label || key
}
function cateColor(key: string) {
  return src.value?.categories.find((c) => c.key === key)?.color || CATE_COLORS[key] || 'var(--text-sub)'
}

const summary = computed(() => inv.value?.summary)
const tables = computed<TableStat[]>(() => inv.value?.tables || [])

const catOptions = computed(() => {
  const seen = new Map<string, string>()
  for (const t of tables.value) if (!seen.has(t.category)) seen.set(t.category, cateLabel(t.category))
  return [...seen.entries()].map(([key, label]) => ({ key, label }))
})

const filtered = computed(() => {
  const kw = q.value.trim().toLowerCase()
  let rows = tables.value.filter((t) => {
    if (cat.value !== 'all' && t.category !== cat.value) return false
    if (onlyStale.value && t.freshness.status !== 'stale' && t.freshness.status !== 'missing') return false
    if (!kw) return true
    return `${t.db || ''} ${t.name} ${t.label}`.toLowerCase().includes(kw)
  })
  rows = [...rows].sort((a, b) => {
    let r = 0
    if (sortKey.value === 'rows') r = (a.rows || 0) - (b.rows || 0)
    else if (sortKey.value === 'latest') r = String(a.latest || '').localeCompare(String(b.latest || ''))
    else r = a.name.localeCompare(b.name)
    return sortDesc.value ? -r : r
  })
  return rows
})

/** 各库体积（treemap 二级节点） */
const dbNodes = computed(() => {
  const dbs = inv.value?.databases || []
  const byCat = new Map<string, { name: string; value: number; ck: string; children: { name: string; value: number }[] }>()
  for (const d of dbs) {
    const ck = d.category
    if (!byCat.has(ck)) byCat.set(ck, { name: cateLabel(ck), value: 0, ck, children: [] })
    const node = byCat.get(ck)!
    node.value += d.size_mb
    node.children.push({ name: d.name.replace('.db', ''), value: d.size_mb })
  }
  return [...byCat.values()].map((n) => ({
    name: n.name,
    value: Math.round(n.value * 10) / 10,
    children: n.children.map((c) => ({ name: c.name, value: Math.round(c.value * 10) / 10 })),
    itemStyle: { color: cateColor(n.ck) },
  }))
})

/** 行数 Top 12（对数轴） */
const topTables = computed(() =>
  [...tables.value].filter((t) => (t.rows || 0) > 0).sort((a, b) => (b.rows || 0) - (a.rows || 0)).slice(0, 12),
)

const treemapEl = ref<HTMLElement | null>(null)
const { draw: drawTreemap } = useEChart(treemapEl, () => ({
  tooltip: {
    formatter: (p: unknown) => {
      const n = p as { name?: string; value?: number }
      return `${n.name || ''}<br/><b>${(n.value || 0).toLocaleString()}</b> MB`
    },
  },
  series: [
    {
      type: 'treemap',
      roam: false,
      nodeClick: false,
      breadcrumb: { show: false },
      width: '100%',
      height: '100%',
      top: 2,
      left: 2,
      right: 2,
      bottom: 2,
      itemStyle: { borderColor: cssVar('--bg', '#0E1116'), borderWidth: 2, gapWidth: 2 },
      label: {
        show: true,
        fontSize: 11,
        color: '#fff',
        formatter: (p: unknown) => {
          const n = p as { name?: string; value?: number }
          const total = dbNodes.value.reduce((s, x) => s + (x.value || 0), 0) || 1
          // 太小的块不写字，否则标签会互相压住（之前左下角四个小库挤成一团）
          if ((n.value || 0) / total < 0.015) return ''
          return `${n.name || ''}\n${(n.value || 0).toFixed(0)} MB`
        },
      },
      upperLabel: { show: true, height: 18, fontSize: 10, color: '#fff', backgroundColor: 'transparent' },
      levels: [
        {
          itemStyle: { borderWidth: 0, gapWidth: 3 },
          upperLabel: { show: true, height: 18, fontSize: 10 },
        },
        { itemStyle: { borderWidth: 2, gapWidth: 2 } },
      ],
      data: dbNodes.value,
    },
  ],
}))

const barEl = ref<HTMLElement | null>(null)
const { draw: drawBar } = useEChart(barEl, () => {
  const rows = [...topTables.value].reverse()
  return {
    grid: { left: 10, right: 52, top: 8, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (ps: unknown) => {
        const arr = ps as { name?: string; value?: number }[]
        const p = arr?.[0]
        return `${p?.name || ''}<br/><b>${(p?.value || 0).toLocaleString()}</b> 行`
      },
    },
    xAxis: {
      type: 'log',
      logBase: 10,
      min: 10,
      axisLabel: { fontSize: 10, color: cssVar('--text-faint', '#5C6670') },
      splitLine: { lineStyle: { opacity: 0.18 } },
    },
    yAxis: {
      type: 'category',
      data: rows.map((r) => r.label || r.name),
      axisLabel: { fontSize: 10, color: cssVar('--text-sub', '#9AA3B0'), width: 96, overflow: 'truncate' },
      axisLine: { show: false },
      axisTick: { show: false },
    },
    series: [
      {
        type: 'bar',
        data: rows.map((r) => ({
          value: r.rows || 1,
          itemStyle: {
            color: cateColor(r.category),
            opacity: 0.85,
            borderRadius: [0, 3, 3, 0],
          },
        })),
        barMaxWidth: 14,
        label: {
          show: true,
          position: 'right',
          fontSize: 10,
          color: cssVar('--text-sub', '#9AA3B0'),
          formatter: (p: unknown) => fmtRows((p as { value?: number }).value || 0),
        },
      },
    ],
  }
})

// 图表容器在数据加载完成后才渲染（v-else），默认 pre-flush watcher 在 DOM patch 之前跑，
// 此时 el 仍为 null → 画不出来。用 flush:'post' 等 DOM 更新完再画。
watch([dbNodes], () => drawTreemap(), { flush: 'post' })
watch([topTables], () => drawBar(), { flush: 'post' })

function fmtRows(n: number | null | undefined) {
  if (n == null) return '统计中…'
  if (n >= 1e8) return (n / 1e8).toFixed(2) + ' 亿'
  if (n >= 1e4) return (n / 1e4).toFixed(1) + ' 万'
  return n.toLocaleString()
}
function fmtMb(n: number | null | undefined) {
  if (n == null) return '—'
  if (n >= 1024) return (n / 1024).toFixed(2) + ' GB'
  return n.toFixed(1) + ' MB'
}
function fmtDate(d: string | null | undefined) {
  if (!d) return '—'
  if (d.length === 8) return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  return d
}
function statusTone(s: FreshStatus) {
  return STATUS_META[s]?.tone || 'faint'
}
function statusLabel(s: FreshStatus) {
  return STATUS_META[s]?.label || s
}

const lastTrade = computed(() => inv.value?.last_trade_date || '')

/** 显示的那张表必须是"状态最差"的那张，否则会出现「日期 2026-10-30 + 徽章 落后13天」的自相矛盾 */
function worstOf(dt: { table_stats: { name: string; latest: string | null; freshness: { status: FreshStatus } }[] }) {
  const rank: Record<string, number> = { fresh: 0, unknown: 1, stale: 2, missing: 3 }
  let worst = dt.table_stats[0]
  for (const t of dt.table_stats) {
    if (rank[t.freshness.status] > rank[worst?.freshness.status || 'unknown']) worst = t
  }
  return worst
}
/** 已公告但尚未除权的未来日期（如复权事件的 2026-11-06）不该显示成"最新"或"落后" */
function isFuture(latest: string | null | undefined) {
  return !!latest && !!lastTrade.value && latest > lastTrade.value
}
function chipInfo(status: FreshStatus, latest: string | null | undefined) {
  if (isFuture(latest)) return { label: '未来', tone: 'sub' }
  return { label: statusLabel(status), tone: statusTone(status) }
}

/** 核心数据（registry 里登记的业务数据类型）里落后/缺失的数量（未来日期不算落后） */
const coreStale = computed(() => {
  const list = src.value?.data_types || []
  return list.filter((d) => {
    const w = worstOf(d)
    if (isFuture(w?.latest)) return false
    return d.freshness.status === 'stale' || d.freshness.status === 'missing'
  }).length
})
const coreFresh = computed(() => {
  const list = src.value?.data_types || []
  return list.filter((d) => d.freshness.status === 'fresh' && !isFuture(worstOf(d)?.latest)).length
})

/** 核心数据新鲜度：按分类分组 */
const coreGroups = computed(() => {
  const list = src.value?.data_types || []
  const map = new Map<string, typeof list>()
  for (const d of list) {
    if (!map.has(d.category)) map.set(d.category, [])
    map.get(d.category)!.push(d)
  }
  return [...map.entries()].map(([key, items]) => ({ key, label: cateLabel(key), color: cateColor(key), items }))
})

async function toggleSort(k: 'rows' | 'latest' | 'name') {
  if (sortKey.value === k) sortDesc.value = !sortDesc.value
  else {
    sortKey.value = k
    sortDesc.value = true
  }
}

async function openTable(t: TableStat) {
  detailOpen.value = true
  detailLoading.value = true
  detail.value = null
  try {
    detail.value = await getTableDetail(t.db || '', t.name)
  } catch (e) {
    toast.error('表详情加载失败：' + (e instanceof Error ? e.message : String(e)))
    detailOpen.value = false
  } finally {
    detailLoading.value = false
  }
}

async function doRefresh() {
  try {
    await refreshInventory()
    toast.info('已请求后台重算，几秒后刷新')
    setTimeout(() => load(true), 2500)
  } catch (e) {
    toast.error('请求失败：' + (e instanceof Error ? e.message : String(e)))
  }
}
</script>

<template>
  <div class="db-page">
    <!-- 概览 -->
    <div class="tiles">
      <StatTile label="数据库" :value="summary?.db_count ?? '—'" unit="个" icon="database" />
      <StatTile label="数据表" :value="summary?.table_count ?? '—'" unit="张" icon="layers" />
      <StatTile label="磁盘占用" :value="summary ? fmtMb(summary.size_mb) : '—'" icon="datacenter" />
      <StatTile label="总行数" :value="summary ? fmtRows(summary.total_rows) : '—'" icon="columns" />
      <StatTile
        label="数据最新日"
        :value="fmtDate(summary?.data_date_max)"
        :hint="summary?.data_date_min ? `最早 ${fmtDate(summary.data_date_min)}` : ''"
        icon="calendar"
      />
      <StatTile
        label="核心数据落后"
        :value="coreStale"
        unit="类"
        :trend="coreStale > 0 ? 'up' : 'neutral'"
        :hint="`${coreFresh} 类最新 · 最新交易日 ${fmtDate(inv?.last_trade_date)}`"
        icon="alert"
      />
    </div>

    <div v-if="errMsg" class="err">
      <Icon name="alert" :size="15" /> {{ errMsg }}
      <button class="ui-btn ui-btn--sm" @click="load(true)">重试</button>
    </div>
    <div v-else-if="loading" class="loading">正在读取数据库结构…</div>

    <template v-else>
      <!-- 图表：体积构成 + 行数 Top -->
      <div class="grid-2">
        <SectionCard title="磁盘占用构成" desc="面积 = 磁盘占用；按业务分类分组，悬停看明细">
          <template #actions>
            <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="doRefresh">
              <Icon name="refresh" :size="13" /> 重算
            </button>
          </template>
          <div ref="treemapEl" class="chart chart--tree" />
        </SectionCard>

        <SectionCard title="行数 Top 12" desc="对数刻度，跨数量级可比">
          <div ref="barEl" class="chart chart--bar" />
        </SectionCard>
      </div>

      <!-- 核心数据新鲜度 -->
      <SectionCard title="核心数据新鲜度" desc="每种业务数据的最新日期与滞后（以最近交易日为基准）">
        <div class="fresh-groups">
          <div v-for="g in coreGroups" :key="g.key" class="fresh-group">
            <div class="fresh-head">
              <span class="dot" :style="{ background: g.color }" />
              <span class="fresh-title">{{ g.label }}</span>
              <span class="fresh-count">{{ g.items.length }} 类</span>
            </div>
            <div class="fresh-rows">
              <div v-for="d in g.items" :key="d.key" class="fresh-row">
                <div class="fr-main">
                  <span class="fr-label">{{ d.label }}</span>
                  <span class="fr-tables">{{ d.table_stats.map((t) => t.name).join(' · ') || d.db }}</span>
                </div>
                <div class="fr-meta">
                  <span class="fr-cadence">{{ d.cadence }}</span>
                  <span class="fr-date">{{ fmtDate(worstOf(d)?.latest) }}</span>
                  <span class="ui-chip" :class="`ui-chip--${chipInfo(d.freshness.status, worstOf(d)?.latest).tone}`">
                    {{ chipInfo(d.freshness.status, worstOf(d)?.latest).label }}
                    <template v-if="!isFuture(worstOf(d)?.latest) && d.freshness.lag && d.freshness.lag > 0"> -{{ d.freshness.lag }}</template>
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </SectionCard>

      <!-- 表清单 -->
      <SectionCard title="全部数据表" :desc="`共 ${tables.length} 张，点击行查看列定义与样本`">
        <template #actions>
          <div class="filters">
            <input v-model="q" class="ui-input ui-input--sm" placeholder="搜索表名 / 库" style="width: 180px" />
            <select v-model="cat" class="ui-select ui-select--sm">
              <option value="all">全部分类</option>
              <option v-for="o in catOptions" :key="o.key" :value="o.key">{{ o.label }}</option>
            </select>
            <label class="chk">
              <input v-model="onlyStale" type="checkbox" /> 只看落后
            </label>
          </div>
        </template>

        <div class="tbl-wrap">
          <table class="tbl">
            <thead>
              <tr>
                <th class="w-db">库</th>
                <th class="sortable" @click="toggleSort('name')">表 / 用途</th>
                <th>分类</th>
                <th class="ar sortable" @click="toggleSort('rows')">行数</th>
                <th class="ar sortable" @click="toggleSort('latest')">最新</th>
                <th class="ar">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in filtered" :key="(t.db || '') + '.' + t.name" class="row" @click="openTable(t)">
                <td class="dim">{{ (t.db || '').replace('.db', '') }}</td>
                <td>
                  <div class="tbl-name">
                    <span class="mono">{{ t.name }}</span>
                    <span class="lbl">{{ t.label }}</span>
                    <span v-if="t.kind === 'view'" class="ui-chip ui-chip--gold">视图</span>
                  </div>
                </td>
                <td>
                  <span class="cat"><span class="dot" :style="{ background: cateColor(t.category) }" />{{ cateLabel(t.category) }}</span>
                </td>
                <td class="ar num">{{ fmtRows(t.rows) }}<span v-if="t.approx" class="approx">≈</span></td>
                <td class="ar num">{{ fmtDate(t.latest) }}</td>
                <td class="ar">
                  <span class="ui-chip" :class="`ui-chip--${chipInfo(t.freshness.status, t.latest).tone}`">
                    {{ chipInfo(t.freshness.status, t.latest).label }}
                    <template v-if="!isFuture(t.latest) && t.freshness.lag && t.freshness.lag > 0"> -{{ t.freshness.lag }}</template>
                  </span>
                </td>
              </tr>
              <tr v-if="!filtered.length">
                <td colspan="6" class="empty">没有匹配的表</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="foot">
          约等号 <span class="approx">≈</span> 表示行数来自 SQLite 统计信息/估算（大表 COUNT 代价高），
          <a class="link" href="#" @click.prevent="doRefresh">点此重算</a>可拿到精确值。
        </p>
      </SectionCard>
    </template>

    <!-- 表详情抽屉 -->
    <div v-if="detailOpen" class="drawer-mask" @click.self="detailOpen = false">
      <aside class="drawer">
        <header class="drawer-hd">
          <div>
            <div class="drawer-title">{{ detail?.table || '加载中…' }}</div>
            <div class="drawer-sub">
              {{ detail?.db }} · {{ detail?.rows != null ? fmtRows(detail.rows) + ' 行' : '统计中' }}
              · 数据区间 {{ fmtDate(detail?.earliest) }} ~ {{ fmtDate(detail?.latest) }}
            </div>
          </div>
          <button class="ui-btn ui-btn--ghost ui-btn--icon ui-btn--sm" @click="detailOpen = false">
            <Icon name="close" :size="15" />
          </button>
        </header>
        <div v-if="detailLoading" class="loading">读取表结构…</div>
        <template v-else-if="detail">
          <div class="drawer-sec">
            <div class="drawer-label">列定义（{{ detail.columns.length }}）</div>
            <div class="cols">
              <span v-for="c in detail.columns" :key="c.name" class="col" :class="{ pk: c.pk }">
                {{ c.name }}<em v-if="c.type"> {{ c.type }}</em>
              </span>
            </div>
          </div>
          <div class="drawer-sec">
            <div class="drawer-label">最近 {{ detail.sample.length }} 行样本</div>
            <div class="sample-wrap">
              <table class="sample">
                <thead>
                  <tr>
                    <th v-for="c in detail.columns.slice(0, 10)" :key="c.name">{{ c.name }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, i) in detail.sample" :key="i">
                    <td v-for="(v, j) in row.slice(0, 10)" :key="j">{{ v ?? '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </template>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.db-page { display: flex; flex-direction: column; gap: var(--sp-4); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-3); }
.grid-2 { display: grid; grid-template-columns: 1.15fr 1fr; gap: var(--sp-4); }
@media (max-width: 1100px) { .grid-2 { grid-template-columns: 1fr; } }
.chart { width: 100%; }
.chart--tree { height: 260px; }
.chart--bar { height: 260px; }

.err { display: flex; align-items: center; gap: var(--sp-2); color: var(--up); font-size: var(--fs-sm); }
.loading { color: var(--text-faint); font-size: var(--fs-sm); padding: var(--sp-4) 0; }

/* 新鲜度 */
.fresh-groups { display: flex; flex-direction: column; gap: var(--sp-3); }
.fresh-group { border: 1px solid var(--border-soft); border-radius: var(--radius-md); overflow: hidden; }
.fresh-head {
  display: flex; align-items: center; gap: var(--sp-2);
  padding: 8px var(--sp-3); background: var(--bg-raised); font-size: var(--fs-sm);
}
.fresh-title { font-weight: 600; }
.fresh-count { color: var(--text-faint); font-size: var(--fs-xs); }
.fresh-rows { display: flex; flex-direction: column; }
.fresh-row {
  display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3);
  padding: 7px var(--sp-3); border-top: 1px solid var(--border-soft);
}
.fresh-row:hover { background: var(--bg-hover); }
.fr-main { display: flex; align-items: baseline; gap: var(--sp-2); min-width: 0; }
.fr-label { font-size: var(--fs-sm); color: var(--text); white-space: nowrap; }
.fr-tables { font-size: var(--fs-xs); color: var(--text-faint); font-family: var(--font-mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fr-meta { display: flex; align-items: center; gap: var(--sp-3); flex-shrink: 0; }
.fr-cadence { font-size: var(--fs-xs); color: var(--text-faint); }
.fr-date { font-size: var(--fs-xs); font-family: var(--font-mono); color: var(--text-sub); }
.dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }

/* 表清单 */
.filters { display: flex; align-items: center; gap: var(--sp-2); }
.chk { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-xs); color: var(--text-sub); cursor: pointer; }
.tbl-wrap { max-height: 520px; overflow: auto; }
.tbl { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.tbl th {
  position: sticky; top: 0; z-index: 1; background: var(--bg-panel);
  padding: 8px var(--sp-3); text-align: left; color: var(--text-sub);
  border-bottom: 1px solid var(--border); font-weight: 500; font-size: var(--fs-xs);
}
.tbl td { padding: 7px var(--sp-3); border-bottom: 1px solid var(--border-soft); }
.tbl .row { cursor: pointer; }
.tbl .row:hover { background: var(--bg-hover); }
.tbl .ar { text-align: right; }
.tbl .w-db { width: 92px; }
.sortable { cursor: pointer; user-select: none; }
.sortable:hover { color: var(--gold); }
.dim { color: var(--text-faint); font-size: var(--fs-xs); }
.mono { font-family: var(--font-mono); }
.lbl { color: var(--text-sub); font-size: var(--fs-xs); margin-left: 6px; }
.num { font-family: var(--font-num); font-variant-numeric: tabular-nums; }
.approx { color: var(--text-faint); }
.cat { display: inline-flex; align-items: center; gap: 5px; color: var(--text-sub); font-size: var(--fs-xs); }
.empty { text-align: center; color: var(--text-faint); padding: var(--sp-5) 0; }
.foot { margin: var(--sp-2) 0 0; font-size: var(--fs-xs); color: var(--text-faint); }
.link { color: var(--gold); text-decoration: none; }

/* 抽屉 */
.drawer-mask {
  position: fixed; inset: 0; z-index: 60; background: rgba(0, 0, 0, 0.42);
  display: flex; justify-content: flex-end;
}
.drawer {
  width: min(760px, 92vw); height: 100%; overflow: auto;
  background: var(--bg-panel); border-left: 1px solid var(--border);
  box-shadow: var(--shadow-pop); display: flex; flex-direction: column;
}
.drawer-hd {
  position: sticky; top: 0; background: var(--bg-panel); z-index: 1;
  display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-3);
  padding: var(--sp-4) var(--sp-5); border-bottom: 1px solid var(--border-soft);
}
.drawer-title { font-weight: 600; font-family: var(--font-mono); font-size: var(--fs-md); }
.drawer-sub { margin-top: 4px; font-size: var(--fs-xs); color: var(--text-faint); }
.drawer-sec { padding: var(--sp-4) var(--sp-5); }
.drawer-label { font-size: var(--fs-xs); color: var(--text-sub); margin-bottom: var(--sp-2); }
.cols { display: flex; flex-wrap: wrap; gap: 6px; }
.col {
  font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--text);
  background: var(--bg-raised); border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm); padding: 3px 7px;
}
.col em { color: var(--text-faint); font-style: normal; }
.col.pk { border-color: var(--gold-dim); color: var(--gold); }
.sample-wrap { overflow: auto; max-height: 46vh; border: 1px solid var(--border-soft); border-radius: var(--radius-sm); }
.sample { border-collapse: collapse; font-size: var(--fs-xs); font-family: var(--font-mono); white-space: nowrap; }
.sample th { position: sticky; top: 0; background: var(--bg-raised); padding: 6px 8px; text-align: left; color: var(--text-sub); }
.sample td { padding: 5px 8px; border-top: 1px solid var(--border-soft); color: var(--text-sub); }
</style>
