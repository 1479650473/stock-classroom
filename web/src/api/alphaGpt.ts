/**
 * Alpha-GPT 研究台 API（只读）。
 *
 * 数据源：stock-ml 的 `output/factor_gpt/` 研究产物，由后端
 * `backend/api/blueprints/alpha_gpt.py` 读取并整形。
 *
 * 与 `api/index.ts` 里的本地 alpha 引擎（/api/alpha/*）是**两套独立实现**：
 *   · 这里是 stock-ml 已冻结的 Factor-GPT 研究基线（用于查看与审计）
 *   · 那里是 stock-classroom 自带的挖掘引擎（用于发起新实验）
 * 结论不可混用，页面上也分开呈现。
 */
import { api } from './client'

// ─────────────────────────── 通用 ───────────────────────────

export interface Artifact {
  path: string
  exists: boolean
  size_kb: number
  mtime: string | null
  age_hours: number | null
}

export interface HealthResp {
  stock_ml_home: string
  factor_gpt_dir: string
  readable: boolean
  hint: string | null
  seeds: string[]
  artifacts: Record<string, Artifact | Record<string, Artifact>>
  server_time: string
}

export type EvidenceTone = 'negative' | 'warn' | 'neutral' | 'positive'

export interface ResearchStatus {
  name: string
  short: string
  owner: string
  state: string
  state_label: string
  verdict: string
  verdict_level: EvidenceTone
  since: string
  data_version: string
  one_liner: string
  next_step: string
  red_lines: string[]
}

export interface Conclusion {
  id: string
  level: string
  title: string
  detail: string
  source: string
  metric?: { label: string; value: string; tone: EvidenceTone }
}

export interface DocItem {
  key: string
  title: string
  path: string
  status: string
  summary: string
  primary: boolean
}

export interface LocalEngine {
  title: string
  note: string
  tabs: string[]
}

export interface StatusResp {
  research: ResearchStatus
  conclusions: Conclusion[]
  docs: DocItem[]
  local_engine: LocalEngine
  evidence_levels: Record<string, string>
  health: { elites_seeds: number; factor_gpt_readable: boolean }
}

// ─────────────────────────── 精英因子 ───────────────────────────

export interface EliteRow {
  id: string
  seed: string
  rank: number
  formula: string
  reward: number | null
  ic: number | null
  ic_std: number | null
  icir: number | null
  ic_raw: number | null
  icir_raw: number | null
  long: number | null
  long_win: number | null
  turnover: number | null
  coverage: number | null
  unique: number | null
  seg_min: number | null
  orient: number | null
  n_days: number | null
  status: string | null
  len: number | null
  max_sim: number | null
  tokens: number[] | null
}

export interface EliteFacets {
  seeds: Record<string, number | null>
  len: Record<string, number>
  status: Record<string, number>
  orient: Record<string, number>
}

/** 指标口径定义（后端 alpha_gpt_catalog.METRIC_DEFS） */
export interface MetricDef {
  label: string
  formula: string
  note: string
  unit: string
}

/** 样本内 → 样本外 校准条：把「因子库的漂亮指标」与「测试段真实结果」并排 */
export interface AlphaCalibration {
  search_segment: {
    n: number
    ic_median: number | null
    icir_median: number | null
    excess_z_median: number | null
    daily_win_median: number | null
    turnover_median: number | null
  } | null
  out_of_sample: {
    eval_seed: string
    n_picked: number
    validation: {
      ic_median: number | null
      icir_median: number | null
      excess_z_median: number | null
      daily_win_median: number | null
    }
    test: {
      ann_median: number | null
      excess_median: number | null
      mdd_median: number | null
      beat_bench: number | null
    }
    random_baseline: {
      validation_ic_median: number | null
      validation_daily_win_median: number | null
      test_excess_median: number | null
      beat_bench: number | null
    }
    note: string
  } | null
  warnings: string[]
}

export interface ElitesResp {
  available: boolean
  seed: string
  seeds: string[]
  calibration: AlphaCalibration | null
  metric_defs: Record<string, MetricDef>
  artifact: Artifact
  total: number
  filtered: number
  offset: number
  limit: number
  sort: string
  order: 'asc' | 'desc'
  facets: EliteFacets
  items: EliteRow[]
}

export interface EliteDetailResp {
  available: boolean
  seed: string
  record: EliteRow
  reward_rank: number
  total: number
  neighbors: { id: string; rank: number; reward: number | null; ic: number | null; formula: string }[]
  artifact: Artifact
}

// ─────────────────────────── 搜索诊断 ───────────────────────────

export interface TrainPoint {
  iter: number
  reward_mean: number | null
  reward_max: number | null
  best_reward: number | null
  best_ic: number | null
  best_icir: number | null
  n_new: number | null
  n_elite: number | null
  replay: number | null
  sec: number | null
  best_formula: string | null
}

export interface TrainLogResp {
  available: boolean
  seed: string
  /** 有训练日志的种子目录（下拉选项用） */
  seeds: string[]
  n_iters: number
  downsampled: number
  final: {
    iter: number | null
    best_reward: number | null
    best_ic: number | null
    best_icir: number | null
    best_formula: string | null
    elapsed_sec: number | null
  }
  points: TrainPoint[]
  artifact: Artifact
}

export interface SearchSeedStat {
  unique_total: number
  sampled_total: number
  unique_rate: number
  unique_rate_windows: number[]
  entropy: number
  family_kinds: number
}

export interface SearchAnalysisResp {
  available: boolean
  seeds: Record<string, SearchSeedStat>
  bh_direction: { n_significant: number; positive: number; negative: number; n_total_positive: number } | null
  artifact: Artifact
}

// ─────────────────────────── GPT vs 随机 ───────────────────────────

export interface PerfMetrics {
  ann: number | null
  bench: number | null
  excess: number | null
  sharpe: number | null
  n: number | null
}

export interface CompareBlock {
  seed: string
  gpt: PerfMetrics
  random: PerfMetrics
  gpt_formulas: string[]
  random_formulas: string[]
}

export interface PairStat {
  mean_diff: number | null
  ci_low: number | null
  ci_high: number | null
  win_rate: number | null
  n_periods: number | null
  gpt_better: boolean
  significant: boolean
}

export interface BudgetRow {
  budget: number
  ann: number
  bench: number
  excess: number
  sharpe: number
  n: number
}

export interface ByYearRow {
  year: string
  seeds: Record<string, { gpt: Record<string, number | null>; random: Record<string, number | null> }>
}

export interface H20StageSeed {
  gpt_budget: number | null
  random_budget: number | null
  costs: Record<string, unknown>
  gpt_picked: { formula: string; reward: number }[]
  random_picked: { formula: string; reward: number }[]
}

export interface CompareResp {
  available: boolean
  n_seeds: number
  blocks: CompareBlock[]
  pairs: Record<string, PairStat>
  by_year: ByYearRow[]
  budget_curve: BudgetRow[]
  budget_curve_n_max: number | null
  ml_baseline: Record<string, { ann: number; bench: number; excess: number; sharpe: number; n: number; formula: string }>
  ml_train_n: number | null
  legacy_eval: {
    summary: Record<string, unknown>
    random: Record<string, unknown>
    note: string
  }
  h20_stage1: Record<string, H20StageSeed>
  h20_stage2: Record<string, H20StageSeed>
  artifacts: { compare: Artifact; budget_curve: Artifact; ml_baseline: Artifact }
}

// ─────────────────────────── 持有期 / H20 ───────────────────────────

export interface HorizonCostRow {
  key: string
  hold: number | null
  cost: number | null
  n: number | null
  ann_net: number | null
  ann_gross: number | null
  bench: number | null
  excess_net: number | null
  excess_gross: number | null
  sharpe: number | null
  mdd: number | null
  turnover: number | null
  ann_cost: number | null
}

export interface SignalDecay {
  ic_mean: number
  icir_mean: number
  n_abs_ic_gt_002: number
  top_factors: { factor: string; ic: number; icir: number }[]
}

export interface HorizonBootstrap {
  mean: number | null
  ci_low: number | null
  ci_high: number | null
  win: number | null
  significant: boolean
}

export interface HorizonResp {
  available: boolean
  signal_decay: Record<string, SignalDecay>
  group: Record<string, Record<string, number[]>>
  backtest: Record<string, HorizonCostRow & { hold: number; cost: number }>
  cost: HorizonCostRow[]
  /** 时间区块 bootstrap（检验"正超额是否显著"） */
  bootstrap: Record<string, HorizonBootstrap>
  /** stagger 实验口径警示：该实现的年化把 h 日收益当每日复利，数值不可引用 */
  stagger_note: { valid: boolean; reason: string; source: string }
  stagger: Record<string, {
    ann_gross: number
    bench: number
    excess_gross: number
    ann_cost_est: number
    excess_net_est: number
    turnover_daily: number
  }>
  horizon_ic_rank_corr: Record<string, number>
  robustness: Record<string, {
    all: PerfMetrics & { excess?: number }
    y2024?: PerfMetrics
    y2025?: PerfMetrics
    y2026?: PerfMetrics
    unseen?: PerfMetrics
    ex_extreme?: PerfMetrics
    bootstrap?: { mean: number; ci_low: number; ci_high: number }
  }>
  artifacts: { horizon: Artifact; robustness: Artifact }
}

export interface H20Bug {
  known: boolean
  present: boolean | null
  fixed?: boolean | null
  /** 判定依据：artifact_config = 产物里的 lookahead_fixed；source_code = 代码检测 */
  evidence?: 'artifact_config' | 'source_code' | 'none'
  config?: {
    lookahead_fixed?: boolean | null
    ic_lag?: number | null
    effective_lag?: number | null
    ic_scope?: string | null
    drop_label_filter?: boolean | null
  }
  source?: Artifact
  code?: { known: boolean; fixed: boolean | null; line?: string }
  line_no?: number
  line?: string
  present_label?: string
  expected_fix: string
  doc: string
  hint?: string
  artifact: Artifact
}

export interface H20Period {
  date: number
  ret_gross: number | null
  ret_net: number | null
  bench: number | null
  turnover: number | null
  n_hold: number | null
  top_codes: string[]
}

export interface H20HoldPeriod {
  date: number
  n: number
  hhi_industry: number
  max_industry: string
  max_industry_share: number
  mv_median_yi: number
  style: Record<string, number>
}

export interface H20FixDelta {
  excess_before: number
  excess_after: number
  /** 前视 bug 制造的虚假超额 = 修复前 − 修复后 */
  lookahead_contribution: number
  note: string
}

export interface H20Resp {
  available: boolean
  config: {
    hold: number
    cost: number
    window: number
    top_k_factors: number
    top_frac: number
    data_version: string
    lookahead_fixed?: boolean
    ic_lag?: number
    effective_lag?: number
    ic_scope?: string
    drop_label_filter?: boolean
  }
  metrics: PerfMetrics
  /** 修复前（上游保留的可复现 bug 产物） */
  metrics_before_fix: { source: string; config: Record<string, unknown>; metrics: PerfMetrics } | null
  fix_delta: H20FixDelta | null
  lookahead_bug: H20Bug
  periods: H20Period[]
  nav: number[]
  bench_nav: number[]
  holdings: { periods: H20HoldPeriod[]; top_held: { code: string; periods: number }[] }
  tradability: {
    raw?: { ann: number; bench: number; excess: number; sharpe: number; n: number }
    tradable?: { ann: number; bench: number; excess: number; sharpe: number; n: number }
    turnover_raw?: number
    turnover_tradable?: number
    capacity_median_yi?: number
    capacity_min_yi?: number
    limit_up_ratio?: number
  }
  artifacts: { detail: Artifact; holdings: Artifact; tradability: Artifact }
}

// ─────────────────────────── 数据审计 / 诊断 ───────────────────────────

export interface AuditResp {
  available: boolean
  n_rows: number
  n_codes: number
  n_anomalies: number
  anomaly_rate: number
  by_flag: { flag: string; count: number }[]
  by_year: { year: string; count: number }[]
  top_codes: { code: string; count: number }[]
  n_label_anomalies: number
  artifact: Artifact
  caveat: string
}

export interface DiagnosisRow {
  factor: string
  valid_ic: number | null
  valid_icir: number | null
  valid_reward: number | null
  valid_orient: number | null
  test_ic: number | null
  test_icir: number | null
  test_ic_oriented: number | null
  test_ann: number | null
  test_excess: number | null
  test_sharpe: number | null
  test_mdd: number | null
}

export interface DiagnosisResp {
  available: boolean
  spearman_valid_test_ic: number | null
  spearman_valid_reward_test_excess: number | null
  n_factors: number
  rows: DiagnosisRow[]
  neutralize: {
    available?: boolean
    style_names?: string[]
    single_summary?: Record<string, number | null>
    gpt_summary?: Record<string, number | null>
    gpt_top20?: {
      formula: string
      raw_excess: number | null
      neu_excess: number | null
      raw_ann: number | null
      neu_ann: number | null
      neu_ic: number | null
    }[]
  }
  artifacts: { diagnosis: Artifact; neutralize: Artifact }
  caveat: string
}

export interface PortfolioResp {
  available: boolean
  n_factors: number
  best_2024: Record<string, unknown>
  rows: {
    name: string
    window: number
    ann_2024: number | null
    excess_2024: number | null
    sharpe_2024: number | null
    mdd_2024: number | null
    ann_2526: number | null
    excess_2526: number | null
    sharpe_2526: number | null
    mdd_2526: number | null
  }[]
  artifact: Artifact
  caveat: string
}

// ─────────────────────────── 调用 ───────────────────────────

const P = '/api/alpha-gpt'

/** 状态与结论：静态目录，缓存 5 分钟 */
export const getAlphaStatus = () => api.get<StatusResp>(`${P}/status`, undefined, { ttl: 300_000 })

/** 数据源健康度：产物存在性与新鲜度，30 秒缓存 */
export const getAlphaHealth = () => api.get<HealthResp>(`${P}/health`, undefined, { ttl: 30_000 })

export const getElites = (params: {
  seed?: string
  q?: string
  sort?: string
  order?: 'asc' | 'desc'
  limit?: number
  offset?: number
  min_ic?: number | string
  max_turnover?: number | string
  min_coverage?: number | string
  status?: string
  max_len?: number | string
}) => api.get<ElitesResp>(`${P}/elites`, params, { ttl: 60_000 })

export const getEliteDetail = (seed: string, id: string) =>
  api.get<EliteDetailResp>(`${P}/elite`, { seed, id }, { ttl: 120_000 })

export const getTrainLog = (seed?: string, points = 160) =>
  api.get<TrainLogResp>(`${P}/train-log`, { seed, points }, { ttl: 120_000 })

export const getSearchAnalysis = () =>
  api.get<SearchAnalysisResp>(`${P}/search-analysis`, undefined, { ttl: 120_000 })

export const getCompare = () => api.get<CompareResp>(`${P}/compare`, undefined, { ttl: 120_000 })

export const getHorizon = () => api.get<HorizonResp>(`${P}/horizon`, undefined, { ttl: 120_000 })

export const getH20 = () => api.get<H20Resp>(`${P}/h20`, undefined, { ttl: 120_000 })

export const getAudit = () => api.get<AuditResp>(`${P}/audit`, undefined, { ttl: 120_000 })

export const getDiagnosis = () => api.get<DiagnosisResp>(`${P}/diagnosis`, undefined, { ttl: 120_000 })

export const getPortfolio = () => api.get<PortfolioResp>(`${P}/portfolio`, undefined, { ttl: 120_000 })
