/**
 * Alpha Lab API —— 软件内因子研究实验室。
 *
 * 与 `alphaGpt.ts` 的区别：
 *   · alphaGpt  = 只读观察 stock-ml 已冻结的研究产物（历史基线）
 *   · alphaLab  = 在本软件里**真实发起**研究：预注册 → 冻结 → 训练/搜索 → 审计
 *
 * 所有会跑很久的动作（运行 / 一键研究 / agent 自主循环）都返回 job_id，
 * 前端用全局 jobs store 订阅 SSE 进度。
 */
import { api } from './client'

// ─────────────────────────── 类型 ───────────────────────────

export interface EngineInfo {
  id: string
  name: string
  features: string[]
  n_features: number
  trading_days: number
  label: string
  benchmark: string
}

export interface AuditCheckMeta {
  id: string
  name: string
  desc: string
}

export interface EngineArchive {
  path: string
  name: string
  mtime: string
}

export interface EngineStatus {
  id: string
  name: string
  kind: 'builtin' | 'external'
  available: boolean
  trainable?: boolean
  can_archive?: boolean
  archives?: EngineArchive[]
  requirements: string[]
  missing: string[]
  how_to_fix?: string
  notes?: string
  torch?: Record<string, unknown>
  paths?: Record<string, string>
}

export interface LabMeta {
  protocol_version: string
  engine: EngineInfo
  engines: EngineStatus[]
  ranges: Record<string, [number, number]>
  default_spec: Record<string, unknown>
  default_summary: { k: string; v: string }[]
  reserved_holdout: { start: string; end: string; note: string }
  limits: { max_total_evals: number; min_seeds_for_verdict: number }
  env: {
    code: string | null
    engine_sha: Record<string, string | null>
    python: string
    numpy: string
    data_dir: string | null
  }
  registry: { total: number; by_state: Record<string, number>; by_verdict: Record<string, number> }
  audit_checks: AuditCheckMeta[]
  server_time: string
}

export type StudyState = 'proposed' | 'frozen' | 'running' | 'audited' | 'failed' | 'archived'
export type Verdict = 'pass' | 'weak' | 'fail' | 'pending'

export interface StudyListItem {
  id: number
  slug: string
  title: string
  state: StudyState
  spec_sha256: string
  verdict: Verdict
  verdict_reason: string
  created_by: string
  created_at: string
  frozen_at: string | null
  finished_at: string | null
  meta: Record<string, unknown>
}

export interface SpecShape {
  title: string
  hypothesis: string
  engine: string
  universe: {
    codes: number
    min_amount: number
    exclude_st: boolean
    include_bj: boolean
    as_of: string
  }
  window: { start: string; end: string; train_ratio: number; embargo_days: number }
  search: { pop: number; gens: number; max_nodes: number; top: number }
  evaluation: { topk: number; hold: number; cost_one_way_bp: number; sensitivity_bp: number[] }
  external?: {
    mode: 'archive' | 'train'
    archive: string
    iters: number
    batch: number
    horizon: number
    device: 'auto' | 'cpu' | 'cuda'
    timeout_sec: number
  }
  seeds: number[]
  decision: Record<string, number | boolean>
  reserved_holdout: { start: string; end: string; note: string }
  exploratory: boolean
  notes?: string
  protocol_version?: string
}

export interface AuditCheck {
  id: string
  name: string
  level: 'pass' | 'warn' | 'fail' | 'info'
  detail: string
  evidence: Record<string, unknown>
  weight: 'required' | 'advisory'
}

export interface AuditResult {
  checks: AuditCheck[]
  verdict: Verdict
  reason: string
  verdict_label: string
  n_fail: number
  n_warn: number
  audited_at: string
  disclaimer: string
}

export interface SeedResult {
  seed: number
  ga: {
    n_eval: number
    best: { formula: string; train: Record<string, number>; oos: Record<string, number> }
    top: { formula: string; train_fitness: number }[]
    combo: { formulas: { formula: string }[]; oos: Record<string, number> }
    history: number[]
  }
  random?: {
    n_eval: number
    best: { formula: string; train: Record<string, number>; oos: Record<string, number> }
    combo: { formulas: { formula: string }[]; oos: Record<string, number> }
  }
  summary?: { ga_ex_ann: number | null; random_ex_ann: number | null; diff: number | null }
}

export interface StudyRunPayload {
  study_id: number
  spec_sha256: string
  context: {
    universe_n: number
    codes: string[]
    start: string
    end: string
    split_date: string
    train_days: number
    oos_days: number
    embargo_days: number
    bench_ann_train: number
    bench_ann_oos: number
    topk: number
    hold: number
    cost_one_way_bp: number
  }
  manifest_ok: boolean
  per_seed: SeedResult[]
  aggregate: {
    n_seeds: number
    seeds: number[]
    primary_metric: string
    ga_minus_random_by_seed: number[]
    ga_minus_random_mean: number | null
    ga_minus_random_median: number | null
    ga_wins: number
    random_wins: number
    oos_days: number
    train_days: number
    split_date: string
    bench_ann_oos: number
    bench_ann_train: number
    n_eval_ga_total: number
    n_eval_random_total: number
    elapsed_sec: number
  }
  cost_sensitivity: { rows: { bp: number; ex_ann?: number; ic?: number; turnover?: number }[]; formula: string }
  causality: {
    deterministic: boolean
    ok: boolean
    n_points: number
    points: { date: string; features_ok: boolean; signal_ok: boolean }[]
    note: string
  }
  canary: {
    ic_base?: number
    ic_label_shift?: number
    ic_sig_lookahead?: number
    drop_ratio?: number
    noise_floor?: number
    formula?: string
    note?: string
  }
  elapsed_sec: number
  finished_at: string
}

export interface StudyRun {
  id: number
  kind: string
  job_id: string | null
  status: string
  error: string | null
  started_at: string
  finished_at: string | null
  // 合并进来的 result 字段
  context?: StudyRunPayload['context']
  aggregate?: StudyRunPayload['aggregate']
  per_seed?: StudyRunPayload['per_seed']
  cost_sensitivity?: StudyRunPayload['cost_sensitivity']
  causality?: StudyRunPayload['causality']
  canary?: StudyRunPayload['canary']
  elapsed_sec?: number
}

export interface StudyNote {
  id: number
  author: string
  kind: string
  text: string
  created_at: string
}

export interface StudyDetail extends StudyListItem {
  spec: SpecShape
  hypothesis: string
  manifest: Record<string, unknown>
  runs: StudyRun[]
  audits: { id: number; verdict: Verdict; created_at: string; audit: AuditResult }[]
  notes: StudyNote[]
}

// ─────────────────────────── 调用 ───────────────────────────

const P = '/api/alpha-lab'

export const getLabMeta = () => api.get<LabMeta>(`${P}/meta`, undefined, { ttl: 60_000 })

export const listStudies = (limit = 30, state?: string) =>
  api.get<{ items: StudyListItem[]; count: number }>(`${P}/studies`, { limit, state }, { ttl: 5_000 })

export const getStudy = (id: number) => api.get<StudyDetail>(`${P}/studies/${id}`, undefined, { ttl: 3_000 })

export const createStudy = (spec: Record<string, unknown>, created_by = 'human') =>
  api.post<StudyDetail>(`${P}/studies`, { spec, created_by })

export const freezeStudy = (id: number) => api.post<StudyDetail>(`${P}/studies/${id}/freeze`)

export const runStudy = (id: number) =>
  api.post<{ job: { job_id: string; status: string; kind: string }; study_id: number }>(`${P}/studies/${id}/run`)

export const reauditStudy = (id: number) => api.post<AuditResult>(`${P}/studies/${id}/reaudit`)

export const addStudyNote = (id: number, text: string, author = 'human') =>
  api.post<{ note_id: number; study_id: number }>(`${P}/studies/${id}/note`, { text, author })

/** 一键：创建 → 冻结 → 运行 → 审计（异步 job） */
export const quickStart = (spec: Record<string, unknown>, created_by = 'human') =>
  api.post<{ job: { job_id: string; status: string; kind: string }; hint: string }>(
    `${P}/quickstart`, { spec, created_by })

/** 让研究主管 agent 自主跑 N 轮（异步 job） */
export const startAgentCycle = (goal: string, cycles = 1) =>
  api.post<{ job: { job_id: string; status: string; kind: string }; cycles: number; hint: string }>(
    `${P}/agent/cycle`, { goal, cycles })

export const getLabHealth = () =>
  api.get<{ ok: boolean; checks: Record<string, unknown>; note: string }>(`${P}/health`, undefined, { ttl: 15_000 })


// ─────────────────────────── 定时研究 / 周报 ───────────────────────────

export interface ReportItem {
  name: string
  kind: 'daily' | 'weekly'
  size: number
  mtime: string
}

export interface ScheduleConfig {
  enabled: boolean
  at: string
  cycles: number
  goal: string
  weekly_enabled: boolean
  weekly_weekday: number
  weekly_at: string
  last_run_day: string
  last_weekly_week: string
  last_job_id: string
  last_report: string
  last_weekly_report: string
  next_run: string
  report_dir: string
  reports: ReportItem[]
  rules: string[]
}

export const getSchedule = () =>
  api.get<ScheduleConfig>(`${P}/schedule`, undefined, { ttl: 5_000 })

export const saveSchedule = (body: Partial<ScheduleConfig>) =>
  api.post<ScheduleConfig>(`${P}/schedule`, body)

export const runScheduleNow = () =>
  api.post<{ job: { job_id: string; status: string; kind: string }; config: ScheduleConfig }>(
    `${P}/schedule/run-now`, {})

export const runWeeklyNow = () =>
  api.post<{ job: { job_id: string; status: string; kind: string } }>(`${P}/schedule/run-weekly`, {})

export const listReports = () =>
  api.get<{ items: ReportItem[]; dir: string }>(`${P}/reports`, undefined, { ttl: 5_000 })

export const getReport = (name: string) =>
  api.get<{ name: string; text: string; mtime: string }>(`${P}/reports/${encodeURIComponent(name)}`)
