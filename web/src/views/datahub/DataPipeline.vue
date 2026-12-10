<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import StatTile from '@/components/ui/StatTile.vue'
import { getPipelineStatus, getSources, ROLE_META, STATUS_META } from '@/api/datahub'
import type { DataTypeRouteRow, FreshStatus, PipelineResp, SourcesResp, SourceRoute } from '@/api/datahub'
import { useToastStore } from '@/stores/toast'

/**
 * 数据管道可视化：每一步在拉什么 → 从哪个来源拉 → 写进哪张表 → 现在新不新。
 *
 * 三个视角互补：
 *  1. 运行状态（marker + exitcodes 日志）：这次跑成什么样
 *  2. 步骤时间线：17 个步骤各自的来源/产出/新鲜度，一眼看出卡在哪
 *  3. 数据来源矩阵：**每种数据有哪些获取途径**（主源/备选/校验/派生/停用），这是维护数据源时的总表
 */
const toast = useToastStore()
const data = ref<PipelineResp | null>(null)
const src = ref<SourcesResp | null>(null)
const loading = ref(true)
const errMsg = ref('')

async function load(fresh = false) {
  loading.value = !data.value
  errMsg.value = ''
  try {
    const [p, s] = await Promise.all([getPipelineStatus(fresh), getSources(fresh)])
    data.value = p
    src.value = s
  } catch (e) {
    errMsg.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}
onMounted(() => load())

const summary = computed(() => data.value?.summary)
const run = computed(() => data.value?.run)
const runState = computed(() => {
  const r = run.value
  if (!r || (!r.started && !r.state)) return { label: '未运行', tone: 'faint', icon: 'minus' }
  if (r.state === 'running') return { label: '运行中', tone: 'warn', icon: 'refresh' }
  if (r.state === 'error' || r.ok === false) return { label: '失败', tone: 'down', icon: 'alert' }
  if (r.ok === true) return { label: '成功', tone: 'ok', icon: 'check' }
  return { label: r.state || '未知', tone: 'faint', icon: 'dot' }
})

function fmtRows(n: number | null | undefined) {
  if (n == null) return '—'
  if (n >= 1e8) return (n / 1e8).toFixed(2) + ' 亿'
  if (n >= 1e4) return (n / 1e4).toFixed(1) + ' 万'
  return n.toLocaleString()
}
function fmtSecs(s: number | null | undefined) {
  if (s == null) return '—'
  if (s >= 3600) return (s / 3600).toFixed(1) + ' h'
  if (s >= 60) return Math.round(s / 60) + ' min'
  return Math.round(s) + ' s'
}
function fmtDate(d: string | null | undefined) {
  if (!d) return '—'
  if (d.length === 8) return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  return d
}
function fmtTime(t: string | null | undefined) {
  if (!t) return '—'
  return t.replace('T', ' ').slice(0, 19)
}
function statusTone(s: FreshStatus) {
  return STATUS_META[s]?.tone || 'faint'
}
function statusLabel(s: FreshStatus) {
  return STATUS_META[s]?.label || s
}
function roleMeta(r: string) {
  return ROLE_META[r] || { label: r, order: 9, tone: 'sub' }
}
/** 某数据类型在某个角色下的路由（可能多条） */
function routesOf(d: DataTypeRouteRow, role: string): SourceRoute[] {
  return (d.routes || []).filter((r) => r.role === role)
}
/** 角色列：主源 / 备选 / 校验 / 派生 */
const ROLE_COLS = ['primary', 'fallback', 'verify', 'derive', 'legacy'] as const
const ROWS_CACHE = ref<Record<string, string>>({})

function sourceName(key: string) {
  if (ROWS_CACHE.value[key]) return ROWS_CACHE.value[key]
  const s = data.value
  if (s) {
    // 来源清单在 pipeline 接口里没有全量，用 step.sources 与路由里的 key 直接显示 key 的中文
    const fromStep = s.steps.flatMap((x) => x.sources).find((x) => x.key === key)
    if (fromStep) return fromStep.name
  }
  return key
}

const SOURCE_NAMES: Record<string, string> = {
  akshare: 'AKShare', sina: '新浪', tencent: '腾讯', eastmoney: '东财', hithink: '同花顺API',
  tdx: '通达信', ths: '同花顺网页', cninfo: '巨潮', baostock: 'Baostock', local: '本地派生',
  manual: '人工脚本',
}
function chipName(key: string) {
  return SOURCE_NAMES[key] || sourceName(key)
}

function catColor(key: string) {
  return src.value?.categories.find((c) => c.key === key)?.color || 'var(--text-sub)'
}

const history = computed(() => (data.value?.history || []).slice(-12).reverse())
function histTone(line: string) {
  if (/FAILED|exit=-1|exit=[1-9]/.test(line)) return 'down'
  if (/exit=0/.test(line)) return 'ok'
  return 'faint'
}

const schedules = computed(() => data.value?.schedules || [])
const notifications = computed(() => (data.value?.notifications || []).slice(-5).reverse())
</script>

<template>
  <div class="pipe-page">
    <div class="tiles">
      <StatTile label="管线步骤" :value="summary?.step_count ?? '—'" unit="步" icon="pipeline" />
      <StatTile
        label="数据新鲜"
        :value="summary ? `${summary.fresh}/${summary.step_count}` : '—'"
        :hint="`落后 ${summary?.stale ?? 0} · 缺失 ${summary?.missing ?? 0} · 未知 ${summary?.unknown ?? 0}`"
        :trend="(summary?.missing ?? 0) > 0 ? 'up' : 'neutral'"
        icon="check"
      />
      <StatTile label="最新交易日" :value="fmtDate(data?.last_trade_date)" icon="calendar" />
      <StatTile
        label="最近运行"
        :value="runState.label"
        :hint="run?.started ? fmtTime(run.started) : '尚无运行记录'"
        :trend="runState.tone === 'down' ? 'up' : 'neutral'"
        icon="play"
      />
    </div>

    <div v-if="errMsg" class="err">
      <Icon name="alert" :size="15" /> {{ errMsg }}
      <button class="ui-btn ui-btn--sm" @click="load(true)">重试</button>
    </div>
    <div v-else-if="loading" class="loading">正在读取管线状态…</div>

    <template v-else-if="data">
      <!-- 上次运行 -->
      <div class="grid-run">
        <SectionCard title="最近一次运行" desc="来自 update_marker.json（进程被杀时会停在 running）">
          <template #actions>
            <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="load(true)">
              <Icon name="refresh" :size="13" /> 刷新
            </button>
          </template>
          <div class="run-line">
            <span class="ui-chip" :class="`ui-chip--${runState.tone}`">
              <Icon :name="runState.icon" :size="12" /> {{ runState.label }}
            </span>
            <span class="run-time">{{ fmtTime(run?.started) }} → {{ fmtTime(run?.finished) }}</span>
            <span class="run-elapsed" v-if="run?.elapsed">耗时 {{ fmtSecs(run.elapsed) }}</span>
          </div>
          <div class="kv-grid">
            <div class="kv"><span>进程 PID</span><b>{{ run?.pid ?? '—' }}</b></div>
            <div class="kv"><span>跳过（非交易日）</span><b>{{ run?.skipped ? '是' : '否' }}</b></div>
            <div class="kv"><span>物理内存可用</span><b>{{ run?.mem?.avail_gb ?? '—' }} GB / {{ run?.mem?.total_gb ?? '—' }} GB</b></div>
            <div class="kv"><span>提交内存可用</span><b>{{ run?.mem?.commit_avail_gb ?? '—' }} GB</b></div>
          </div>
          <p v-if="run?.error" class="run-err">{{ run.error }}</p>

          <div class="hist">
            <div class="hist-title">退出码日志（最近 {{ history.length }} 条，最新在上）</div>
            <div class="hist-list">
              <div v-for="(h, i) in history" :key="i" class="hist-item" :class="`tone-${histTone(h)}`">
                {{ h }}
              </div>
              <div v-if="!history.length" class="hist-item tone-faint">（暂无日志）</div>
            </div>
          </div>
        </SectionCard>

        <SectionCard title="告警 / 定时任务" desc="看门狗与各定时任务的安排">
          <div class="notif">
            <div class="notif-title">最近通知</div>
            <div v-for="(n, i) in notifications" :key="i" class="notif-item">
              <span class="ui-chip" :class="`ui-chip--${n.level === 'error' ? 'down' : 'warn'}`">{{ n.level || 'info' }}</span>
              <span class="notif-text">{{ n.title }}</span>
            </div>
            <div v-if="!notifications.length" class="notif-item muted">无</div>
          </div>
          <hr class="ui-divider" />
          <div class="sched">
            <div v-for="s in schedules" :key="s.id" class="sched-item">
              <div class="sched-main">
                <span class="sched-label">{{ s.label }}</span>
                <span class="sched-entry">{{ s.entry }}</span>
              </div>
              <span class="sched-time">{{ s.time }}</span>
            </div>
          </div>
        </SectionCard>
      </div>

      <!-- 步骤时间线 -->
      <SectionCard title="更新步骤" :desc="`${data.steps.length} 个步骤，按实际执行顺序；状态 = 其产出表的数据新鲜度`">
        <div class="steps">
          <div v-for="st in data.steps" :key="st.id" class="step">
            <div class="step-rail">
              <span class="step-no" :class="{ crit: st.critical }">{{ st.order }}</span>
              <span class="step-line" />
            </div>
            <div class="step-body">
              <div class="step-head">
                <span class="step-label">{{ st.label }}</span>
                <span v-if="st.critical" class="ui-chip ui-chip--gold">关键</span>
                <span class="ui-chip" :class="`ui-chip--${statusTone(st.freshness)}`">
                  {{ statusLabel(st.freshness) }}
                </span>
                <span class="step-secs">预计 {{ fmtSecs(st.expect_secs) }}</span>
              </div>
              <div class="step-meta">
                <span class="meta-k">来源</span>
                <span class="chips">
                  <span v-for="s in st.sources" :key="s.key" class="src-chip" :title="s.name">{{ chipName(s.key) }}</span>
                </span>
                <span class="meta-k">产出</span>
                <span class="chips">
                  <span v-for="t in st.tables" :key="t" class="tbl-chip">{{ t }}</span>
                  <span v-if="!st.tables.length" class="muted">—</span>
                </span>
                <span v-if="st.table_freshness.length" class="meta-k">表日期</span>
                <span v-if="st.table_freshness.length" class="chips">
                  <span v-for="f in st.table_freshness.slice(0, 4)" :key="f.table" class="tbl-chip">
                    {{ f.table }} {{ fmtDate(f.latest) }}
                  </span>
                </span>
              </div>
              <p v-if="st.note" class="step-note">{{ st.note }}</p>
            </div>
          </div>
        </div>
      </SectionCard>

      <!-- 数据来源矩阵 -->
      <SectionCard
        title="数据来源矩阵"
        desc="每种数据有哪些获取途径：主源 / 备选 / 校验 / 派生；悬停看具体接口"
      >
        <template #actions>
          <div class="legend">
            <span v-for="r in ROLE_COLS" :key="r" class="leg">
              <span class="leg-dot" :class="`tone-${roleMeta(r).tone}`" />{{ roleMeta(r).label }}
            </span>
          </div>
        </template>
        <div class="matrix-wrap">
          <table class="matrix">
            <thead>
              <tr>
                <th class="m-data">数据</th>
                <th v-for="r in ROLE_COLS" :key="r">{{ roleMeta(r).label }}源</th>
                <th class="ar">新鲜度</th>
                <th>节奏</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="dt in (src?.data_types || [])" :key="dt.key">
                <td class="m-data">
                  <span class="dot" :style="{ background: catColor(dt.category) }" />
                  <span class="m-label">{{ dt.label }}</span>
                  <span class="m-table">{{ dt.table_stats.map((t) => t.name).join(' · ') || dt.db }}</span>
                </td>
                <td v-for="r in ROLE_COLS" :key="r" class="m-cell">
                  <span
                    v-for="rt in routesOf(dt, r)"
                    :key="rt.source + rt.detail"
                    class="route"
                    :class="`role-${roleMeta(rt.role).tone}`"
                    :title="rt.detail"
                  >
                    {{ chipName(rt.source) }}
                  </span>
                  <span v-if="!routesOf(dt, r).length" class="muted">—</span>
                </td>
                <td class="ar">
                  <span class="ui-chip" :class="`ui-chip--${statusTone(dt.freshness.status)}`">
                    {{ statusLabel(dt.freshness.status) }}
                    <template v-if="dt.freshness.lag && dt.freshness.lag > 0"> -{{ dt.freshness.lag }}</template>
                  </span>
                  <div class="m-date">{{ fmtDate(dt.table_stats[0]?.latest) }}</div>
                </td>
                <td class="m-cadence">{{ dt.cadence }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="foot">
          悬停单元格可看具体接口；「停用」= 评估过但当前不可用的来源（保留记录避免重复踩坑）。
          数据来源与表结构的唯一事实源在 <code>backend/data_registry.py</code>。
        </p>
      </SectionCard>

      <!-- 数据来源清单 -->
      <SectionCard title="数据来源清单" desc="每个来源的定位、许可与负责的数据类型">
        <div class="src-grid">
          <div v-for="s in (src?.sources || [])" :key="s.key" class="src-card">
            <div class="src-head">
              <span class="src-name">{{ s.name }}</span>
              <span class="ui-chip" :class="`ui-chip--${s.status === 'active' ? 'ok' : s.status === 'degraded' ? 'warn' : 'faint'}`">
                {{ s.status === 'active' ? '在用' : s.status === 'degraded' ? '受限' : s.status }}
              </span>
            </div>
            <p class="src-desc">{{ s.desc }}</p>
            <div class="src-meta">
              <span class="src-k">许可</span><span class="src-v">{{ s.license }}</span>
              <span class="src-k">入口</span><span class="src-v mono">{{ s.entry }}</span>
              <span class="src-k">负责</span>
              <span class="src-v">
                <span v-for="k in s.data_types.slice(0, 6)" :key="k" class="tbl-chip">{{ k }}</span>
                <span v-if="s.data_types.length > 6" class="muted">+{{ s.data_types.length - 6 }}</span>
                <span v-if="!s.data_types.length" class="muted">—</span>
              </span>
            </div>
            <p v-if="s.notes" class="src-note">{{ s.notes }}</p>
          </div>
        </div>
      </SectionCard>
    </template>
  </div>
</template>

<style scoped>
.pipe-page { display: flex; flex-direction: column; gap: var(--sp-4); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: var(--sp-3); }
.grid-run { display: grid; grid-template-columns: 1.4fr 1fr; gap: var(--sp-4); }
@media (max-width: 1150px) { .grid-run { grid-template-columns: 1fr; } }
.err { display: flex; align-items: center; gap: var(--sp-2); color: var(--up); font-size: var(--fs-sm); }
.loading { color: var(--text-faint); font-size: var(--fs-sm); padding: var(--sp-4) 0; }

.run-line { display: flex; align-items: center; gap: var(--sp-3); margin-bottom: var(--sp-3); }
.run-time { font-size: var(--fs-xs); color: var(--text-sub); font-family: var(--font-mono); }
.run-elapsed { font-size: var(--fs-xs); color: var(--text-faint); }
.kv-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: var(--sp-2); }
.kv { display: flex; justify-content: space-between; gap: var(--sp-2); font-size: var(--fs-xs); padding: 5px 0; border-bottom: 1px dashed var(--border-soft); }
.kv span { color: var(--text-faint); }
.kv b { font-family: var(--font-num); font-weight: 500; color: var(--text-sub); }
.run-err { color: var(--up); font-size: var(--fs-xs); margin-top: var(--sp-2); }

.hist { margin-top: var(--sp-4); }
.hist-title { font-size: var(--fs-xs); color: var(--text-sub); margin-bottom: 6px; }
.hist-list { max-height: 180px; overflow: auto; background: var(--bg); border: 1px solid var(--border-soft); border-radius: var(--radius-sm); padding: 6px 8px; }
.hist-item { font-family: var(--font-mono); font-size: 11px; line-height: 1.7; white-space: pre-wrap; }
.tone-ok { color: var(--ok); }
.tone-down { color: var(--up); }
.tone-faint { color: var(--text-faint); }

.notif { display: flex; flex-direction: column; gap: 6px; }
.notif-title { font-size: var(--fs-xs); color: var(--text-sub); margin-bottom: 2px; }
.notif-item { display: flex; align-items: center; gap: 6px; font-size: var(--fs-xs); }
.notif-text { color: var(--text-sub); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.notif-item.muted { color: var(--text-faint); }
.sched { display: flex; flex-direction: column; gap: 6px; }
.sched-item { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); font-size: var(--fs-xs); }
.sched-main { display: flex; align-items: baseline; gap: 6px; min-width: 0; }
.sched-label { color: var(--text); }
.sched-entry { color: var(--text-faint); font-family: var(--font-mono); font-size: 10px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sched-time { color: var(--text-sub); white-space: nowrap; }

/* 时间线 */
.steps { display: flex; flex-direction: column; }
.step { display: flex; gap: var(--sp-3); }
.step-rail { display: flex; flex-direction: column; align-items: center; width: 22px; flex-shrink: 0; }
.step-no {
  width: 20px; height: 20px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
  font-size: 10px; font-family: var(--font-num); background: var(--bg-raised);
  border: 1px solid var(--border); color: var(--text-sub); flex-shrink: 0;
}
.step-no.crit { border-color: var(--gold-dim); color: var(--gold); }
.step-line { flex: 1; width: 1px; background: var(--border-soft); margin: 3px 0; }
.step:last-child .step-line { display: none; }
.step-body { padding-bottom: var(--sp-4); min-width: 0; flex: 1; }
.step-head { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.step-label { font-size: var(--fs-sm); font-weight: 600; }
.step-secs { font-size: var(--fs-xs); color: var(--text-faint); margin-left: auto; }
.step-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 5px; }
.meta-k { font-size: 10px; color: var(--text-faint); }
.chips { display: inline-flex; gap: 4px; flex-wrap: wrap; }
.src-chip {
  font-size: 10px; padding: 1px 6px; border-radius: 999px;
  background: var(--gold-dim); color: var(--gold); border: 1px solid transparent;
}
.tbl-chip {
  font-size: 10px; padding: 1px 6px; border-radius: 4px; font-family: var(--font-mono);
  background: var(--bg-raised); color: var(--text-sub); border: 1px solid var(--border-soft);
}
.step-note { margin: 5px 0 0; font-size: var(--fs-xs); color: var(--text-faint); }

.legend { display: flex; gap: var(--sp-3); }
.leg { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fs-xs); color: var(--text-sub); }
.leg-dot { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.leg-dot.tone-gold { background: var(--gold); }
.leg-dot.tone-info { background: var(--info); }
.leg-dot.tone-ok { background: var(--ok); }
.leg-dot.tone-sub { background: var(--text-sub); }
.leg-dot.tone-faint { background: var(--text-faint); }
.muted { color: var(--text-faint); }

/* 来源矩阵 */
.matrix-wrap { overflow: auto; max-height: 560px; }
.matrix { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.matrix th {
  position: sticky; top: 0; z-index: 1; background: var(--bg-panel);
  padding: 8px var(--sp-3); text-align: left; font-size: var(--fs-xs); font-weight: 500;
  color: var(--text-sub); border-bottom: 1px solid var(--border); white-space: nowrap;
}
.matrix td { padding: 7px var(--sp-3); border-bottom: 1px solid var(--border-soft); vertical-align: middle; }
.matrix tr:hover td { background: var(--bg-hover); }
.matrix .ar { text-align: right; }
.m-data { min-width: 210px; }
.m-label { font-size: var(--fs-sm); color: var(--text); }
.m-table { display: block; font-size: 10px; color: var(--text-faint); font-family: var(--font-mono);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 260px; }
.m-cell { white-space: nowrap; }
.route {
  display: inline-block; font-size: 10px; padding: 1px 6px; margin: 1px 3px 1px 0;
  border-radius: 999px; border: 1px solid transparent; cursor: help;
}
.role-gold { background: var(--gold-dim); color: var(--gold); }
.role-info { background: color-mix(in srgb, var(--info) 16%, transparent); color: var(--info); }
.role-ok { background: color-mix(in srgb, var(--ok) 16%, transparent); color: var(--ok); }
.role-sub { background: var(--bg-raised); color: var(--text-sub); border-color: var(--border-soft); }
.role-warn { background: color-mix(in srgb, var(--warn) 18%, transparent); color: var(--warn); }
.role-faint { background: transparent; color: var(--text-faint); border-color: var(--border-soft); }
.m-date { font-size: 10px; color: var(--text-faint); font-family: var(--font-mono); margin-top: 2px; }
.m-cadence { font-size: var(--fs-xs); color: var(--text-faint); white-space: nowrap; }
.foot { margin: var(--sp-3) 0 0; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.7; }
.foot code { font-family: var(--font-mono); color: var(--text-sub); }

/* 来源卡片 */
.src-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: var(--sp-3); }
.src-card {
  border: 1px solid var(--border-soft); border-radius: var(--radius-md);
  padding: var(--sp-3); background: var(--bg-raised);
}
.src-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); }
.src-name { font-weight: 600; font-size: var(--fs-sm); }
.src-desc { margin: 6px 0; font-size: var(--fs-xs); color: var(--text-sub); line-height: 1.75; }
.src-meta { display: grid; grid-template-columns: 42px 1fr; gap: 3px 6px; font-size: var(--fs-xs); }
.src-k { color: var(--text-faint); }
.src-v { color: var(--text-sub); }
.mono { font-family: var(--font-mono); font-size: 10px; word-break: break-all; }
.src-note { margin: 8px 0 0; font-size: 10px; color: var(--text-faint); line-height: 1.7; }
</style>
