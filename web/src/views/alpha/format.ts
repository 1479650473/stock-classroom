/**
 * Alpha 页统一数字格式 —— 「有效信息」必须长得一样，才能被扫读。
 *
 * 约定：
 *   · 收益/超额：带符号百分比，2 位小数（+4.99%），单位在列头或标签里说明
 *   · 配对差：pp（百分点），因为比较的是两个百分比之差
 *   · 比值：2/3（分子/分母，不写 66.7%）
 *   · 天数/次数：纯数字 + 单位（194 天 / 229 次）
 *   · 缺失值一律「—」，不写 0、不写 N/A
 *   · 正负色用 A 股习惯：正=红（--up），负=绿（--down）
 */

export type Tone = 'pos' | 'neg' | 'zero' | 'na'

export function toneOf(v: number | null | undefined): Tone {
  if (v == null || !Number.isFinite(v)) return 'na'
  if (v > 0) return 'pos'
  if (v < 0) return 'neg'
  return 'zero'
}

export const toneClass = (v: number | null | undefined) => `tone-${toneOf(v)}`

/** 收益类：0.0499 → +4.99% */
export function fmtPct(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${(v * 100).toFixed(digits)}%`
}

/** 两个百分比之差：0.0499 → +4.99pp */
export function fmtPP(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${(v * 100).toFixed(digits)}pp`
}

/** 已经是「分」的量（外部引擎质量 AUC 差） */
export function fmtScore(v: number | null | undefined, digits = 3): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${v.toFixed(digits)}`
}

export function fmtRatio(a: number | null | undefined, b: number | null | undefined): string {
  if (a == null || b == null) return '—'
  return `${a}/${b}`
}

export function fmtInt(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return String(Math.round(v))
}

/** 0.0769 → 0.077（小数的紧凑写法，不加符号） */
export function fmtDec(v: number | null | undefined, digits = 3): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return v.toFixed(digits)
}

export function fmtDays(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? '—' : `${Math.round(v)} 天`
}

export function fmtSec(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? '—' : `${Math.round(v)}s`
}

/** 文本截断（用于一句话结论/理由的预览） */
export function clampText(t: string | null | undefined, n = 120): string {
  const s = (t || '').replace(/\*\*/g, '').replace(/\s+/g, ' ').trim()
  return s.length > n ? `${s.slice(0, n - 1)}…` : s
}

// ─────────────────────────── 语义标签（统一措辞） ───────────────────────────

export const VERDICT_LABEL: Record<string, string> = {
  pass: '通过 · 可进下一轮',
  weak: '证据不足',
  fail: '未通过',
  pending: '待判定',
}

export const VERDICT_ICON: Record<string, string> = {
  pass: 'check',
  weak: 'alert',
  fail: 'close',
  pending: 'dot',
}

export const STATE_LABEL: Record<string, string> = {
  proposed: '草稿',
  frozen: '已冻结',
  running: '运行中',
  audited: '已审计',
  failed: '失败',
  archived: '归档',
}

/** 审计项级别 → 中文 + 颜色语义 */
export const CHECK_LEVEL_LABEL: Record<string, string> = {
  pass: '通过',
  warn: '提示',
  fail: '未通过',
  info: '信息',
}
