// DataHub API：数据资产（数据库）/ 数据来源 / 管线状态。
// 后端：backend/api/blueprints/datahub.py
import { api } from './client'

export type FreshStatus = 'fresh' | 'stale' | 'missing' | 'unknown'

export interface Freshness {
  status: FreshStatus
  lag: number | null
  lag_unit?: string
  table?: string
}

export interface TableStat {
  name: string
  label: string
  kind: 'table' | 'view'
  category: string
  rows: number | null
  approx: boolean
  rows_pending: boolean
  date_col: string | null
  earliest: string | null
  latest: string | null
  freshness: Freshness
  db?: string
  codes?: number | null
}

export interface DbStat {
  name: string
  label: string
  category: string
  desc: string
  size_mb: number
  rows: number
  rows_pending: number
  tables: TableStat[]
  error?: string
}

export interface InventorySummary {
  db_count: number
  size_mb: number
  table_count: number
  total_rows: number
  stale_count: number
  rows_pending: number
  data_date_min: string | null
  data_date_max: string | null
  /** 复权事件里已公告但尚未除权的未来日期（如 2026-11-06），不是行情最新日 */
  future_event_max?: string | null
}

export interface Inventory {
  generated_at: string
  build_ms: number
  last_trade_date: string | null
  cache_age_s?: number
  refreshing?: boolean
  summary: InventorySummary
  databases: DbStat[]
  tables: TableStat[]
  recent_trade_dates: string[]
}

export interface SourceRoute {
  source: string
  role: 'primary' | 'fallback' | 'verify' | 'derive' | 'legacy' | 'planned' | string
  detail: string
}

export interface Source {
  key: string
  name: string
  kind: string
  desc: string
  entry: string
  license: string
  status: 'active' | 'degraded' | 'disabled' | 'planned' | string
  notes: string
  data_types: string[]
}

export interface DataTypeRouteRow {
  key: string
  label: string
  category: string
  db: string
  cadence: string
  sla: string
  routes: SourceRoute[]
  table_stats: {
    name: string
    label: string
    rows: number | null
    latest: string | null
    codes?: number | null
    freshness: Freshness
  }[]
  freshness: Freshness
}

export interface SourcesResp {
  generated_at: string
  last_trade_date: string | null
  categories: { key: string; label: string; color: string }[]
  sources: Source[]
  data_types: DataTypeRouteRow[]
}

export interface PipelineStep {
  id: string
  order: number
  label: string
  sources: { key: string; name: string }[]
  data_types: { key: string; label: string; category: string }[]
  tables: string[]
  expect_secs: number | null
  critical: boolean
  note: string
  freshness: FreshStatus
  table_freshness: { data_type: string; table: string; latest: string | null; status: FreshStatus; lag: number | null }[]
  last_run: string | null
}

export interface PipelineRun {
  started: string | null
  finished: string | null
  elapsed: number | null
  ok: boolean | null
  state: string | null
  pid: number | null
  skipped: boolean | null
  error: string | null
  mem: {
    total_gb?: number
    avail_gb?: number
    load_pct?: number
    commit_avail_gb?: number
    rss_mb?: number
  } | null
}

export interface Schedule {
  id: string
  label: string
  time: string
  entry: string
  covers: string[]
}

export interface PipelineResp {
  generated_at: string
  last_trade_date: string | null
  categories: { key: string; label: string; color: string }[]
  steps: PipelineStep[]
  run: PipelineRun
  history: string[]
  schedules: Schedule[]
  notifications: { level?: string; title?: string; time?: string }[]
  summary: { step_count: number; fresh: number; stale: number; missing: number; unknown: number }
}

export interface TableDetail {
  db: string
  table: string
  columns: { name: string; type: string; pk: boolean }[]
  rows: number | null
  approx: boolean
  rows_pending: boolean
  date_col: string | null
  earliest: string | null
  latest: string | null
  sample: (string | null)[][]
}

const T_HUB = 120_000

export const getInventory = (fresh = false) =>
  api.get<Inventory>('/api/datahub/inventory', undefined, { ttl: T_HUB, fresh })

export const getSources = (fresh = false) =>
  api.get<SourcesResp>('/api/datahub/sources', undefined, { ttl: T_HUB, fresh })

export const getPipelineStatus = (fresh = false) =>
  api.get<PipelineResp>('/api/datahub/pipeline', undefined, { ttl: T_HUB, fresh })

export const getTableDetail = (db: string, table: string) =>
  api.get<TableDetail>(`/api/datahub/table/${encodeURIComponent(db)}/${encodeURIComponent(table)}`)

export const refreshInventory = () => api.post<{ queued: boolean }>('/api/datahub/refresh')

/** 角色 → 中文 + 次序（主源在前） */
export const ROLE_META: Record<string, { label: string; order: number; tone: string }> = {
  primary: { label: '主源', order: 0, tone: 'gold' },
  fallback: { label: '备选', order: 1, tone: 'info' },
  verify: { label: '校验', order: 2, tone: 'ok' },
  derive: { label: '派生', order: 3, tone: 'sub' },
  planned: { label: '待接', order: 4, tone: 'warn' },
  legacy: { label: '停用', order: 5, tone: 'faint' },
}

export const STATUS_META: Record<FreshStatus, { label: string; tone: string }> = {
  fresh: { label: '最新', tone: 'ok' },
  stale: { label: '落后', tone: 'warn' },
  missing: { label: '缺失', tone: 'down' },
  unknown: { label: '未知', tone: 'faint' },
}


// ── ETF 资金看板（/api/datahub/etf_flow，2026-11-07 新增）──────────────────
export interface EtfFlowTop {
  code: string
  name: string
  price: number | null
  pct: number | null
  amount: number
  ratio: number | null
  shares: number | null
}

export interface EtfFlowCat {
  category: string
  count: number
  amount: number
  pct_avg: number | null
  net_flow: number | null
}

export interface EtfFlowMatrixRow {
  date: string
  cells: Record<string, number>
}

export interface EtfFlowResp {
  available: boolean
  reason?: string
  date?: string
  synced_at?: string | null
  note?: string | null
  summary?: {
    etf_count: number
    total_amount: number
    broad_amount?: number
    has_flow: boolean
    flow_days: number
  }
  top20?: EtfFlowTop[]
  categories?: EtfFlowCat[]
  flow_matrix?: EtfFlowMatrixRow[]
  flow_categories?: string[]
}

export const getEtfFlow = (fresh = false) =>
  api.get<EtfFlowResp>('/api/datahub/etf_flow', undefined, { ttl: T_HUB, fresh })
