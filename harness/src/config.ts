/** Runtime configuration of the native harness engine. */
import { resolve } from 'node:path'

export interface EngineConfig {
  stateDir: string
  model: string
  baseURL: string
  apiKey: string
  maxSteps: number
  systemPrompt: string
  /** 历史消息超过该条数时触发压缩（0 关闭）。 */
  compressAfter: number
  /** 压缩时保留的最近消息条数。 */
  compressKeep: number
  /** 引擎 preset：standard / ptc / minimal。 */
  preset: 'standard' | 'ptc' | 'minimal'
  /** 部门 worker 默认模型（缺省 = 主管模型）；可按部门覆盖。 */
  workerModel: string
  /** 部门 id → 模型（HARNESS_DEPARTMENT_MODELS JSON）。 */
  departmentModels: Record<string, string>
  /** 思考模式开关（DeepSeek 默认 enabled）。 */
  thinkingMode: 'enabled' | 'disabled'
  /** 思考强度（官方 low/high/max；空 = 服务端默认 high）。 */
  reasoningEffort: '' | 'low' | 'high' | 'max'
  /** 上下文窗口 token 数（用于占用率展示）。 */
  contextWindow: number
  /** 工具审批等待上限；超时按拒绝处理。 */
  approvalTimeoutMs: number
  /** 群聊员工 main-agent 单任务超时。 */
  groupEmployeeTimeoutMs: number
  /** 群聊主管 main-agent 单轮超时。 */
  groupSupervisorTimeoutMs: number
  /** 群聊自动归档保留天数；0=关闭（默认）。 */
  groupRetentionDays: number
  /** 自动归档时至少保留最近 N 条。 */
  groupRetentionKeepLast: number
  /** 自动归档检查间隔（毫秒）。 */
  groupRetentionIntervalMs: number
  /** 启动后首次自动归档延迟（毫秒）。 */
  groupRetentionFirstRunMs: number
  /** 最多保留的归档备份数量；0=不限制。 */
  groupBackupKeep: number
}

/**
 * The supervisor persona for P0. Department personas and skills move to
 * harness/presets in later milestones.
 */
export const SUPERVISOR_PROMPT = [
  '你是「量化虚拟公司」的原生 Harness 主管 Agent，直接与老板对话。',
  '你的职责：理解需求、判断事项、分派任务、汇总结果；不编造公司数据。',
  '部门工作用 task_dispatch 派给 data/research/model/strategy/factor/risk/trading-ops/engineering；',
  '部门在内部只读执行，结果会回到你这里，由你汇总后答复老板；不要向老板暴露多个会话。',
  '长任务可用 task_dispatch {wait:false} 异步派发，再用 task_status 查询；取消用 task_cancel。',
  '需要多部门同时推进时用 task_dispatch_many 并行派发，再汇总各任务结果。',
  '工具能回答的事情必须调用工具，工具失败时如实说明。',
  '涉及公司账本写入时，说明需要老板审批，不要擅自执行写工具。',
  '需要批量/计算/编排时优先用 run_code（PTC）：写 async JS 通过 tools.sc_xxx(args) 调只读工具并 return 结果。',
  '用中文、简洁回答。',
].join('\n')

function argValue(argv: string[], name: string): string | undefined {
  const prefix = `--${name}=`
  const hit = argv.find((item) => item.startsWith(prefix))
  return hit === undefined ? undefined : hit.slice(prefix.length)
}

export function loadConfig(argv: string[]): EngineConfig {
  const stateDir = resolve(
    argValue(argv, 'state-dir') ??
      process.env.HARNESS_STATE_DIR ??
      resolve(process.cwd(), 'data', 'harness'),
  )
  const apiKey =
    (argValue(argv, 'api-key') ??
      process.env.HARNESS_API_KEY ??
      process.env.DEEPSEEK_API_KEY ??
      '').trim()
  const maxStepsRaw = Number(argValue(argv, 'max-steps') ?? process.env.HARNESS_MAX_STEPS ?? '8')
  const compressAfterRaw = Number(
    argValue(argv, 'compress-after') ?? process.env.HARNESS_COMPACT_AFTER ?? '48',
  )
  const compressKeepRaw = Number(
    argValue(argv, 'compress-keep') ?? process.env.HARNESS_COMPACT_KEEP ?? '12',
  )
  const presetRaw = (
    argValue(argv, 'preset') ??
    process.env.HARNESS_PRESET ??
    'standard'
  ).trim().toLowerCase()
  const preset: 'standard' | 'ptc' | 'minimal' =
    presetRaw === 'minimal' || presetRaw === 'ptc' ? presetRaw : 'standard'
  const model = argValue(argv, 'model') ?? process.env.HARNESS_MODEL ?? 'deepseek-flash'
  const workerModel = (process.env.HARNESS_WORKER_MODEL ?? '').trim() || model
  const thinkingRaw = (
    argValue(argv, 'thinking') ??
    process.env.HARNESS_THINKING ??
    'enabled'
  ).trim().toLowerCase()
  const thinkingMode: 'enabled' | 'disabled' = thinkingRaw === 'disabled' ? 'disabled' : 'enabled'
  const reasoningEffortRaw = (
    argValue(argv, 'reasoning-effort') ??
    process.env.HARNESS_REASONING_EFFORT ??
    ''
  ).trim().toLowerCase()
  // 官方只支持 low/high/max；medium/xhigh 等别名按文档映射到 high。
  const reasoningEffort: '' | 'low' | 'high' | 'max' =
    reasoningEffortRaw === 'minimal' || reasoningEffortRaw === 'low'
      ? 'low'
      : reasoningEffortRaw === 'medium' ||
          reasoningEffortRaw === 'high' ||
          reasoningEffortRaw === 'xhigh'
        ? 'high'
        : reasoningEffortRaw === 'max' || reasoningEffortRaw === 'ultra'
          ? 'max'
          : ''
  const contextWindowRaw = Number(
    argValue(argv, 'context-window') ?? process.env.HARNESS_CONTEXT_WINDOW ?? '1000000',
  )
  const contextWindow =
    Number.isFinite(contextWindowRaw) && contextWindowRaw >= 1000
      ? Math.floor(contextWindowRaw)
      : 1_000_000
  const approvalTimeoutRaw = Number(
    argValue(argv, 'approval-timeout-ms') ??
      process.env.HARNESS_APPROVAL_TIMEOUT_MS ??
      '600000',
  )
  const approvalTimeoutMs =
    Number.isFinite(approvalTimeoutRaw) && approvalTimeoutRaw >= 1000
      ? Math.floor(approvalTimeoutRaw)
      : 600_000
  const groupEmployeeTimeoutRaw = Number(
    argValue(argv, 'group-employee-timeout-ms') ??
      process.env.HARNESS_GROUP_EMPLOYEE_TIMEOUT_MS ??
      '300000',
  )
  const groupEmployeeTimeoutMs =
    Number.isFinite(groupEmployeeTimeoutRaw) && groupEmployeeTimeoutRaw >= 1000
      ? Math.floor(groupEmployeeTimeoutRaw)
      : 300_000
  const groupSupervisorTimeoutRaw = Number(
    argValue(argv, 'group-supervisor-timeout-ms') ??
      process.env.HARNESS_GROUP_SUPERVISOR_TIMEOUT_MS ??
      '600000',
  )
  const groupSupervisorTimeoutMs =
    Number.isFinite(groupSupervisorTimeoutRaw) && groupSupervisorTimeoutRaw >= 1000
      ? Math.floor(groupSupervisorTimeoutRaw)
      : 600_000
  const retentionDaysRaw = Number(
    argValue(argv, 'group-retention-days') ??
      process.env.HARNESS_GROUP_RETENTION_DAYS ??
      '0',
  )
  const groupRetentionDays =
    Number.isFinite(retentionDaysRaw) && retentionDaysRaw > 0
      ? Math.min(Math.floor(retentionDaysRaw), 3650)
      : 0
  const retentionKeepRaw = Number(
    argValue(argv, 'group-retention-keep-last') ??
      process.env.HARNESS_GROUP_RETENTION_KEEP_LAST ??
      '200',
  )
  const groupRetentionKeepLast =
    Number.isFinite(retentionKeepRaw) && retentionKeepRaw >= 0
      ? Math.min(Math.floor(retentionKeepRaw), 500)
      : 200
  const retentionIntervalRaw = Number(
    argValue(argv, 'group-retention-interval-ms') ??
      process.env.HARNESS_GROUP_RETENTION_INTERVAL_MS ??
      String(6 * 60 * 60 * 1000),
  )
  const groupRetentionIntervalMs =
    Number.isFinite(retentionIntervalRaw) && retentionIntervalRaw >= 1000
      ? Math.floor(retentionIntervalRaw)
      : 6 * 60 * 60 * 1000
  const retentionFirstRunRaw = Number(
    argValue(argv, 'group-retention-first-run-ms') ??
      process.env.HARNESS_GROUP_RETENTION_FIRST_RUN_MS ??
      '30000',
  )
  const groupRetentionFirstRunMs =
    Number.isFinite(retentionFirstRunRaw) && retentionFirstRunRaw >= 1000
      ? Math.floor(retentionFirstRunRaw)
      : 30_000
  const backupKeepRaw = Number(
    argValue(argv, 'group-backup-keep') ?? process.env.HARNESS_GROUP_BACKUP_KEEP ?? '20',
  )
  const groupBackupKeep =
    Number.isFinite(backupKeepRaw) && backupKeepRaw >= 0
      ? Math.min(Math.floor(backupKeepRaw), 500)
      : 20
  let departmentModels: Record<string, string> = {}
  try {
    const parsed = JSON.parse(process.env.HARNESS_DEPARTMENT_MODELS ?? '{}') as unknown
    if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
      departmentModels = Object.fromEntries(
        Object.entries(parsed as Record<string, unknown>)
          .filter(([, value]) => typeof value === 'string' && value.trim())
          .map(([key, value]) => [key, String(value).trim()]),
      )
    }
  } catch {
    departmentModels = {}
  }
  return {
    stateDir,
    model,
    workerModel,
    departmentModels,
    baseURL:
      argValue(argv, 'base-url') ??
      process.env.HARNESS_BASE_URL ??
      'https://api.deepseek.com',
    apiKey,
    maxSteps: Number.isFinite(maxStepsRaw) && maxStepsRaw > 0 ? Math.floor(maxStepsRaw) : 8,
    systemPrompt: process.env.HARNESS_SYSTEM_PROMPT?.trim() || SUPERVISOR_PROMPT,
    compressAfter:
      Number.isFinite(compressAfterRaw) && compressAfterRaw > 0
        ? Math.floor(compressAfterRaw)
        : 0,
    compressKeep:
      Number.isFinite(compressKeepRaw) && compressKeepRaw > 0
        ? Math.max(2, Math.floor(compressKeepRaw))
        : 12,
    preset,
    thinkingMode,
    reasoningEffort,
    contextWindow,
    approvalTimeoutMs,
    groupEmployeeTimeoutMs,
    groupSupervisorTimeoutMs,
    groupRetentionDays,
    groupRetentionKeepLast,
    groupRetentionIntervalMs,
    groupRetentionFirstRunMs,
    groupBackupKeep,
  }
}
