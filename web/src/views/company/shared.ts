// 公司驾驶舱展示层小工具：格式化 / 状态→色调 / 错误码提取。
// 纯函数，不持状态；样式钩子在 company.css（`cq-` 前缀）。
import { ApiError } from '@/api/client'
import type { CompanyReplyKind, RiskLimits } from '@/api/company'

/** 语义色调（对应 company.css 的 `.cq-chip--*`） */
export type Tone = 'ok' | 'warn' | 'bad' | 'critical' | 'info' | 'muted' | 'gold'

/** 人类操作人（写入审计 actor 列）；localStorage 键，记住上次输入 */
export const ACTOR_KEY = 'company.actor'
export const DEFAULT_ACTOR = 'desktop-user'

// ───────────────────────── 数字 / 时间 ─────────────────────────

/** 金额：¥1,234,567.89（null/undefined/NaN → '—'） */
export function fmtMoney(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  const sign = v < 0 ? '-' : ''
  const body = Math.abs(v).toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
  return `${sign}¥${body}`
}

/** 金额简写：≥1 亿 → 亿，≥1 万 → 万（KPI / 卡片用） */
export function fmtMoneyShort(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  const sign = v < 0 ? '-' : ''
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${sign}¥${(abs / 1e8).toFixed(2)} 亿`
  if (abs >= 1e4) return `${sign}¥${(abs / 1e4).toFixed(2)} 万`
  return fmtMoney(v)
}

/** 比例 → 百分比：0.2 → '20.0%' */
export function fmtPct(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(digits)}%`
}

/** 倍数：1.1008 → '1.10×' */
export function fmtRatio(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  return `${v.toFixed(digits)}×`
}

/** 带符号百分比（收益/涨跌）：0.0123 → '+1.23%' */
export function fmtSignedPct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  const pct = v * 100
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(digits)}%`
}

/** ISO 时间 → 'YYYY-MM-DD HH:mm:ss'（后端都是带时区的 ISO 串） */
export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  return iso.replace('T', ' ').slice(0, 19)
}

/**
 * ISO 时间 → **本地时区**的 'YYYY-MM-DD HH:mm:ss'。
 *
 * 用于 `human-chat.jsonl` 的 `at`（后端写的是 UTC，带 +00:00）：`fmtTime()` 只是切字符串，
 * 直接拿它当"几点"会显示 UTC 墙上时间（与本地差 8 小时）。解析失败时退回 `fmtTime()`。
 */
export function fmtLocalTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return fmtTime(iso)
  const d = new Date(ms)
  const pad = (v: number) => String(v).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/** 交易日：'20261103' / '2026-11-03T...' 都归一到 '2026-11-03' */
export function fmtDate(d: string | null | undefined): string {
  if (!d) return '—'
  if (d.length === 8 && /^\d{8}$/.test(d)) return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  return d.slice(0, 10)
}

/** 长 id / 哈希截断（完整值放 title） */
export function shortId(s: string | null | undefined, n = 12): string {
  if (!s) return '—'
  return s.length <= n ? s : `${s.slice(0, n)}…`
}

/**
 * ISO 时间 → 相对时间（列表用；绝对时间放 title）。
 *
 * 只做展示层换算：`刚刚` / `N 分钟前` / `N 小时前` / `N 天前`，
 * 超过 30 天回退成日期（"823 天前"没有信息量）；未来时间（时钟偏差）按"刚刚"处理，
 * 不显示"负 N 分钟前"。
 */
export function fmtRelTime(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return '—'
  const ts = Date.parse(iso)
  if (!Number.isFinite(ts)) return fmtTime(iso)
  const diff = now - ts
  if (diff < 0) return Math.abs(diff) < 60_000 ? '刚刚' : fmtTime(iso)
  const minutes = Math.floor(diff / 60_000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  const days = Math.floor(hours / 24)
  if (days < 30) return `${days} 天前`
  return fmtTime(iso).slice(0, 10)
}

// ───────────────────────── 错误 ─────────────────────────

/** 后端 error.code（非 ApiError → 空串） */
export function errCode(e: unknown): string {
  return e instanceof ApiError ? e.code : ''
}

/** 用户可读的错误文案 */
export function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

/** 错误文案 + 错误码（页内提示用；没有码时只显示文案） */
export function errLabel(e: unknown): string {
  const code = errCode(e)
  const text = errText(e)
  return code ? `${text}（${code}）` : text
}

/** 后端 HTTP 状态码（非 ApiError / 网络错误(0) → 0），用于展示 502/503 这类口径 */
export function errHttp(e: unknown): number {
  return e instanceof ApiError ? e.http : 0
}

/** 公司库不可用（未初始化 / schema 版本不符 / 打开失败） */
export function isCompanyUnavailable(e: unknown): boolean {
  return errCode(e) === 'company_unavailable'
}

/** 运行时管理 API 不可达（未启动 / 端口不通） */
export function isRuntimeUnreachable(e: unknown): boolean {
  const code = errCode(e)
  return code === 'agent_runtime_unreachable' || code === 'agent_runtime_status_failed' ||
    code === 'agent_runtime_health_failed'
}

// ───────────────────────── 状态 → 文案 / 色调 ─────────────────────────

export const COMPANY_NAME = '量化虚拟公司'

// ───────────────────────── 公司 & AI：AI 控制台区块 ─────────────────────────

/**
 * 「AI 控制台」的区块锚点（深链 `?tab=ai&sub=...`）。
 *
 * 为什么放在 shared：`Company.vue` 负责 URL 归一（含旧 `/ai?tab=` 值），
 * `AiTab.vue` 负责渲染与滚动定位，两端必须查同一份取值表，否则归一与渲染会各说各话。
 *
 * 与旧版控制台的关键差别：现在**主交互是与主管 Agent 对话**（chat，默认区块）；
 * `sub` 只决定进门时滚到哪一块，页面本身没有子 tab。`tools` 是底部折叠区。
 * `runtime` 是旧深链值，只作为**兼容别名**保留，统一归一为 `chat`。
 */
export type AiSection = 'chat' | 'runtime' | 'models' | 'decisions' | 'automation' | 'tools'

/** 区块 DOM id（AiTab 的锚点滚动与深链定位共用；runtime 旧链接复用聊天区） */
export const AI_SECTION_IDS: Record<AiSection, string> = {
  chat: 'cq-ai-chat',
  runtime: 'cq-ai-chat',
  models: 'cq-ai-models',
  decisions: 'cq-ai-decisions',
  automation: 'cq-ai-automation',
  tools: 'cq-ai-tools',
}

/** 区块中文名（深链提示/无障碍标签；区块正文标题在 AiTab 里） */
export const AI_SECTION_LABEL: Record<AiSection, string> = {
  chat: '与主管对话',
  runtime: '与主管对话',
  models: '模型接入',
  decisions: '决策与工单',
  automation: '自动化控制',
  tools: '工具能力',
}

export function isAiSection(v: unknown): v is AiSection {
  return typeof v === 'string' && Object.prototype.hasOwnProperty.call(AI_SECTION_LABEL, v)
}

/** `?sub=` 归一：旧 runtime / 未知 / 缺失 → `chat`（主管对话是默认视图） */
export function normalizeAiSub(v: unknown): AiSection {
  if (v === 'runtime') return 'chat'
  return isAiSection(v) ? v : 'chat'
}

/**
 * 旧 AI 页的 `?tab=` 值 → 控制台区块（`/ai?tab=chat|tools|auto|trader` 的书签不失效）。
 *
 * - `chat`（旧「AI 操盘台」对话）：现在就是**与主管对话**（默认区块）
 * - `tools`（旧「AI 工具台」）→ 工具能力折叠区
 * - `auto`（更早的旧别名，旧页归一到 tools）→ 自动化控制（语义更贴近）
 * - `trader`（自主交易员，已停用）→ 主管对话：职责由公司 AI 接管
 */
export const LEGACY_AI_TAB_SUB: Record<string, AiSection> = {
  chat: 'chat',
  tools: 'tools',
  auto: 'automation',
  trader: 'chat',
}

// ───────────────────────── 公司 & AI：模型接入文案 ─────────────────────────

/** 模型 API 协议 → 中文标签（枚举值见 `api/company.ts` 的 AGENT_MODEL_APIS） */
export const MODEL_API_LABEL: Record<string, string> = {
  'deepseek-messages': 'deepseek-messages（内置 Messages 路由）',
  'openai-completions': 'openai-completions',
  'openai-responses': 'openai-responses',
  'anthropic-messages': 'anthropic-messages',
}

export function modelApiLabel(api: string | null | undefined): string {
  if (!api) return '—'
  return MODEL_API_LABEL[api] || api
}

/** API 协议的用途提示（模型接入表单的下拉说明） */
export const MODEL_API_HINT: Record<string, string> = {
  'deepseek-messages': '内置路由：DeepSeek / Messages 兼容网关，baseURL 可留空',
  'openai-completions': '/chat/completions 兼容（OpenAI、DeepSeek、vLLM、中转站…）',
  'openai-responses': 'OpenAI Responses 协议（/responses）',
  'anthropic-messages': 'Anthropic Messages API（/v1/messages）',
}

export function modelApiHint(api: string | null | undefined): string {
  return (api && MODEL_API_HINT[api]) || '按提供方文档选择协议'
}

/** 凭据来源 → 中文（后端字符串，未收录原样显示） */
export const MODEL_CREDENTIAL_LABEL: Record<string, string> = {
  // 后端 `credentials_source()` 的取值
  settings: '模型配置里存的 key',
  credentials_file: '运行时凭证文件',
  environment: '环境变量',
  none: '未配置',
  // 兼容旧/别名字符串
  file: '配置文件',
  env: '环境变量',
  builtin: '内置',
  keychain: '系统凭据',
}

export function modelCredentialLabel(source: string | null | undefined): string {
  if (!source) return ''
  return MODEL_CREDENTIAL_LABEL[source] || source
}

/** 探活返回的模型项 → 展示用 id（后端是字符串数组，也兼容 `{id}` 对象） */
export function modelTestEntryId(item: string | { id?: string } | null | undefined): string {
  if (typeof item === 'string') return item
  return item && typeof item.id === 'string' ? item.id : ''
}

export const BOOK_STATE_LABEL: Record<string, string> = {
  paper: '纸面',
  shadow: '影子',
  live: '实盘（人审）',
  research: '研究',
  retired: '退役',
}

export function bookStateTone(state: string): Tone {
  if (state === 'live') return 'gold'
  if (state === 'shadow') return 'info'
  if (state === 'paper') return 'muted'
  return 'muted'
}

export const EVIDENCE_STATE_LABEL: Record<string, string> = {
  accepted: '已接受',
  rejected: '已否定',
  pending: '待评估',
  retracted: '已撤回',
}

export function evidenceStateTone(state: string): Tone {
  if (state === 'accepted') return 'ok'
  if (state === 'rejected') return 'bad'
  if (state === 'pending') return 'warn'
  return 'muted'
}

export const INTENT_STATUS_LABEL: Record<string, string> = {
  pending: '待审',
  approved: '已批准',
  rejected: '已驳回',
  expired: '已过期',
  recorded_executed: '已登记执行',
}

export function intentStatusTone(status: string): Tone {
  if (status === 'pending') return 'warn'
  if (status === 'approved') return 'ok'
  if (status === 'rejected') return 'bad'
  if (status === 'recorded_executed') return 'info'
  return 'muted'
}

export const SIDE_LABEL: Record<string, string> = { buy: '买入', sell: '卖出' }

export function sideTone(side: string): Tone {
  // A 股惯例：买红卖绿；这里的红绿只作方向提示，不代表盈亏
  return side === 'sell' ? 'ok' : 'bad'
}

export const RISK_LEVEL_LABEL: Record<string, string> = {
  watch: '关注',
  breach: '越限',
  critical: '严重',
}

export function riskLevelTone(level: string): Tone {
  if (level === 'critical') return 'critical'
  if (level === 'breach') return 'bad'
  return 'warn'
}

export const LIMIT_KEYS: (keyof RiskLimits)[] = [
  'maxDrawdown',
  'maxExposure',
  'maxSingleWeight',
  'maxDailyTurnover',
]

export const LIMIT_LABEL: Record<string, string> = {
  maxDrawdown: '最大回撤',
  maxExposure: '最大暴露',
  maxSingleWeight: '单票上限',
  maxDailyTurnover: '日换手',
}

/** 限额 → 展示文本（回撤/暴露/集中度是比例，换手是倍数） */
export function fmtLimit(key: string, value: number): string {
  if (key === 'maxDailyTurnover') return `${value.toFixed(2)}×`
  return fmtPct(value)
}

/** 风险事件指标键 → 文案（未知键原样显示） */
export function riskKindLabel(kind: string): string {
  return LIMIT_LABEL[kind] || kind
}

export const ACTION_LABEL: Record<string, string> = {
  book_registered: '登记资金簿',
  book_updated: '更新资金簿',
  book_state_changed: '变更簿状态',
  book_limits_set: '设置限额',
  account_opened: '开立账户',
  account_eod: '日终重估',
  intent_submitted: '纸面意向',
  intent_filled: '纸面成交',
  risk_event: '风控事件',
  event_emitted: '发出事件',
  evidence_recorded: '登记证据',
  evidence_retracted: '撤回证据',
  live_intent_submitted: '提交实盘意向',
  live_intent_approved: '人类批准意向',
  live_intent_rejected: '人类驳回意向',
  live_intent_expired: '意向过期',
  live_execution_recorded: '登记券商执行',
  committee_opened: '投委会开票',
  committee_vote_cast: '投委会投票',
  committee_finalized: '投委会收口',
  shadow_day_booked: '影子实盘记账',
  shadow_day_failed: '影子实盘失败',
}

export function actionLabel(action: string): string {
  return ACTION_LABEL[action] || action
}

export const COMMITTEE_RESULT_LABEL: Record<string, string> = {
  approve: '通过',
  reject: '否决',
  no_quorum: '不足法定人数',
}

export const COMMITTEE_RULE_LABEL: Record<string, string> = {
  majority: '多数决',
  unanimous: '全体一致',
  chair: '主席签署',
}

export function committeeStatusTone(status: string, result: string | null): Tone {
  if (status === 'open') return 'info'
  if (result === 'approve') return 'ok'
  if (result === 'reject') return 'bad'
  return 'warn'
}

// ───────────────────────── P1 自动化 / 告警 ─────────────────────────

/** 经营调度 run.status → 文案（ok 绿 / partial 黄 / failed 红 / skipped 灰） */
export const SCHEDULE_STATUS_LABEL: Record<string, string> = {
  ok: '成功',
  partial: '部分成功',
  failed: '失败',
  skipped: '跳过',
}

export function scheduleStatusTone(status: string): Tone {
  if (status === 'ok') return 'ok'
  if (status === 'partial') return 'warn'
  if (status === 'failed') return 'bad'
  return 'muted'
}

export const SCHEDULE_PHASE_LABEL: Record<string, string> = {
  pre_open: '盘前',
  open: '盘中',
  close: '收盘',
  weekly: '周报',
  monthly: '月报',
}

export function schedulePhaseLabel(phase: string): string {
  return SCHEDULE_PHASE_LABEL[phase] || phase
}

/** 看门狗 last_result.action → 文案 */
export const WATCHDOG_ACTION_LABEL: Record<string, string> = {
  none: '正常',
  start: '自动启动',
  restart: '自动重启',
  skip: '未动作',
}

export function watchdogActionLabel(action: string | null | undefined): string {
  if (!action) return '—'
  return WATCHDOG_ACTION_LABEL[action] || action
}

/** 看门狗动作 → 色调（restart 需注意 → 黄；normal 绿；skip 灰） */
export function watchdogActionTone(action: string | null | undefined): Tone {
  if (action === 'restart') return 'warn'
  if (action === 'start') return 'info'
  if (action === 'skip') return 'muted'
  if (action === 'none') return 'ok'
  return 'muted'
}

/** 通知 level → 文案/色调（error 红 / warn 黄 / info 蓝） */
export const ALERT_LEVEL_LABEL: Record<string, string> = {
  error: '错误',
  warn: '警告',
  info: '提示',
}

export function alertLevelTone(level: string): Tone {
  if (level === 'error') return 'bad'
  if (level === 'warn') return 'warn'
  return 'info'
}

/** 告警 `extra.code`（非字符串 → 空串），用于列表里显示来源 */
export function alertCode(alert: { extra?: Record<string, unknown> }): string {
  const code = alert.extra?.code
  return typeof code === 'string' ? code : ''
}

/** 秒 → 人类可读：30 → '30s'，90 → '1m30s'，3600 → '60m' */
export function fmtSeconds(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  const total = Math.max(0, Math.round(v))
  if (total < 60) return `${total}s`
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return seconds ? `${minutes}m${seconds}s` : `${minutes}m`
}

/**
 * 字节数 → 人类可读（附件大小）：512 → '512 B'，2048 → '2.0 KB'，5MiB → '5.0 MB'。
 *
 * 只做展示（后端 `bytes` 才是权威）；非法/负数 → '—'，不抛错。
 */
export function fmtBytes(v: number | null | undefined): string {
  const n = Number(v)
  if (v === null || v === undefined || !Number.isFinite(n) || n < 0) return '—'
  if (n < 1024) return `${Math.round(n)} B`
  const kb = n / 1024
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : String(Math.round(kb))} KB`
  const mb = kb / 1024
  return `${mb < 10 ? mb.toFixed(1) : String(Math.round(mb))} MB`
}

// ───────────────────────── P4 告警已读 / 静默 ─────────────────────────

/** UI 上「静默 1 小时」的默认时长（分钟）；后端上限是 7 天，见 MAX_SILENCE_MINUTES */
export const ALERT_SILENCE_DEFAULT_MINUTES = 60

/** ISO → 'HH:mm'（浏览器本地时区；无法解析时退回字符串里的时间部分） */
export function fmtClock(iso: string | null | undefined): string {
  if (!iso) return '—'
  const ms = Date.parse(iso)
  if (Number.isFinite(ms)) {
    const d = new Date(ms)
    const hh = String(d.getHours()).padStart(2, '0')
    const mm = String(d.getMinutes()).padStart(2, '0')
    return `${hh}:${mm}`
  }
  const idx = iso.indexOf('T')
  if (idx >= 0 && iso.length >= idx + 6) return iso.slice(idx + 1, idx + 6)
  return iso
}

/**
 * 静默截止 → 展示文本。
 *
 * 当天只显示 `HH:mm`；跨天补 `MM-DD ` 前缀（静默 7 天时"至 09:00"会让人误以为是今天）。
 */
export function fmtSilenceUntil(
  iso: string | null | undefined,
  now: Date = new Date(),
): string {
  if (!iso) return '—'
  const clock = fmtClock(iso)
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return clock
  const d = new Date(ms)
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  if (sameDay) return clock
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  return `${mm}-${dd} ${clock}`
}

/** 静默范围：`null`/空数组 → 全部告警码；否则列出码（超过 2 个只给数量） */
export function silenceScopeLabel(codes: string[] | null | undefined): string {
  if (!codes || !codes.length) return '全部告警'
  if (codes.length <= 2) return codes.join(' / ')
  return `${codes.length} 类告警`
}

/** 静默剩余：'剩余 59 分钟' / '剩余 30 秒' / ''（已过期/无值） */
export function silenceRemainingLabel(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return ''
  if (seconds <= 0) return ''
  if (seconds < 60) return `剩余 ${Math.round(seconds)} 秒`
  const minutes = Math.ceil(seconds / 60)
  if (minutes < 60) return `剩余 ${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest ? `剩余 ${hours} 小时 ${rest} 分钟` : `剩余 ${hours} 小时`
}

// ───────────────────────── 主管对话（真人 / 系统来源） ─────────────────────────

/**
 * 主管对话的来源通道 → 中文（后端是开放字符串，未收录的原样显示）。
 *
 * 只用于 user 消息：`human === false` 的是系统 relay/notice，展示来源便于区分
 * "谁在说话"；assistant 消息没有 source 语义。
 */
export const SUPERVISOR_SOURCE_LABEL: Record<string, string> = {
  human: '真人',
  'human-chat': '真人',
  desktop: '桌面',
  relay: '系统转发',
  notice: '系统通知',
  system: '系统',
  supervisor: '主管系统',
  agent: 'Agent',
  worker: '部门 Agent',
}

export function supervisorSourceLabel(source: string | null | undefined): string {
  if (!source) return ''
  return SUPERVISOR_SOURCE_LABEL[source] || source
}

/** user 消息是否按真人展示：只有显式 `human === false` 才是系统消息（缺省=旧后端，按真人） */
export function isSupervisorHumanMessage(human: boolean | null | undefined): boolean {
  return human !== false
}

// ───────────────────────── 公司回复（worker 结论回流） ─────────────────────────

/** 回复来源通道 → 中文（后端是开放字符串，未收录的原样显示） */
export const REPLY_SOURCE_LABEL: Record<string, string> = {
  'human-chat': '人机对话',
  chat: '对话',
  system: '系统',
  scheduler: '调度',
  worker: 'worker',
}

export function replySourceLabel(source: string): string {
  if (!source) return '未知来源'
  return REPLY_SOURCE_LABEL[source] || source
}

/** 来源色调（通道只是来源提示，不代表结论好坏） */
export function replySourceTone(source: string): Tone {
  if (source === 'human-chat' || source === 'chat') return 'info'
  if (source === 'scheduler') return 'gold'
  return 'muted'
}

/**
 * 部门角色 → 中文。
 *
 * 契约只给了示例值（researcher），没有枚举 role 词表：未收录的角色**原样显示**，
 * 不做猜测性映射；`pm` 按公司语境取"组合经理"（会话键也形如 pm-123）。
 */
export const REPLY_ROLE_LABEL: Record<string, string> = {
  pm: '组合经理',
  researcher: '研究员',
  trader: '交易员',
  risk: '风控',
  'risk-manager': '风控',
  auditor: '审计',
  chair: '主席',
  system: '系统',
}

export function replyRoleLabel(role: string): string {
  return REPLY_ROLE_LABEL[role] || role
}

export function replyRoleTone(role: string): Tone {
  if (role === 'pm' || role === 'chair') return 'gold'
  if (role === 'risk' || role === 'risk-manager') return 'warn'
  if (role === 'researcher') return 'info'
  return 'muted'
}

/**
 * 回复类型（kind）→ 文案。
 *
 * 契约：`attention / result / acknowledgement / answer`，缺省或非法值由后端
 * 归一成 `unknown`。这里只做展示映射，**不猜测类型语义**：
 * `attention`（待决）需要人处理，是唯一会在卡片里做视觉突出的类型。
 */
export const REPLY_KIND_LABEL: Record<CompanyReplyKind, string> = {
  attention: '待决',
  result: '结论',
  acknowledgement: '已收到',
  answer: '答复',
  unknown: '回复',
}

export function replyKindLabel(kind: string): string {
  return REPLY_KIND_LABEL[kind as CompanyReplyKind] || REPLY_KIND_LABEL.unknown
}

/**
 * 回复类型 → 芯片色调。
 *
 * result 绿 / attention 黄 / answer 蓝 / acknowledgement 灰；
 * `unknown` 返回 null = 用 `.cq-chip` 基础样式（"默认「回复」"）。
 */
export function replyKindTone(kind: string): Tone | null {
  if (kind === 'result') return 'ok'
  if (kind === 'attention') return 'warn'
  if (kind === 'answer') return 'info'
  if (kind === 'acknowledgement') return 'muted'
  return null
}

/** kind 芯片的 class（unknown → 空串，走基础 `.cq-chip`） */
export function replyKindClass(kind: string): string {
  const tone = replyKindTone(kind)
  return tone ? `cq-chip--${tone}` : ''
}

/** 回复卡片头部筛选项：全部 / 结论 / 待决 / 答复（acknowledgement 不单列） */
export type ReplyKindFilter = 'all' | 'result' | 'attention' | 'answer'

export const REPLY_FILTERS: { value: ReplyKindFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'result', label: '结论' },
  { value: 'attention', label: '待决' },
  { value: 'answer', label: '答复' },
]

// ───────────────────────── 首启配置（DSH 章程同步） ─────────────────────────

/** apply 步骤状态 → 文案（ok 绿 / skipped 灰 / failed 红） */
export const FIRST_RUN_STEP_LABEL: Record<string, string> = {
  ok: '成功',
  skipped: '跳过',
  failed: '失败',
  error: '失败',
}

export function firstRunStepLabel(status: string): string {
  if (!status) return '—'
  return FIRST_RUN_STEP_LABEL[status] || status
}

export function firstRunStepTone(status: string): Tone {
  if (status === 'ok') return 'ok'
  if (status === 'failed' || status === 'error') return 'bad'
  if (status === 'skipped') return 'muted'
  return 'muted'
}

/** 首启缺失项形如 `rules:risk-breach`：分组名给中文提示，后半段保持原文 */
export const FIRST_RUN_GROUP_LABEL: Record<string, string> = {
  rules: '规则',
  books: '资金簿',
  sources: 'Source Channel',
}

export function firstRunGroupLabel(key: string): string {
  return FIRST_RUN_GROUP_LABEL[key] || key
}
