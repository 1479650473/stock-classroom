<script setup lang="ts">
/**
 * 设置页 · 模型接入（多厂商 API）
 *
 * 定位：模型接入的**唯一编辑入口**（AI 控制台只保留只读摘要 + 跳转链接）。
 *
 * 硬性边界（安全）
 * 1. **只用 API Key**：没有账户登录 / OAuth / 授权回调，也没有任何「账号」概念 ——
 *    后端只按 provider 配置（key / 环境变量 / 运行时凭证文件）路由。
 * 2. **API Key 只提交、不回显**：GET 只给 `hasKey`；编辑时输入框永远是空的 password，
 *    占位文案说明"已配置，留空不修改"。key 不写 localStorage / sessionStorage，
 *    关闭弹窗即清空内存；错误文案经过 `sanitizeMessage()` 脱敏，不会带出 key。
 * 3. 所有请求走 `api/company.ts` 的桌面通道封装（读 `no-store`），不在组件里自己 fetch。
 *
 * 交互分区
 * - 顶部：默认模型（provider + model 选择）、保存、**应用并重启**、凭据/更新提示；
 * - 中部：provider 卡片列表（状态 / 能力 / 同步模型 / 测试连接 / 余额 / 用量 / 编辑 / 删除 / 设为默认）；
 * - 弹窗：添加/编辑厂商（含模型列表编辑与"采用同步结果"）、用量报表。
 *
 * 错误处理原则：每个操作只影响自己那张卡（`rowError[id]`），一条失败不会让整个面板变红；
 * 失败文案区分"key 缺失 / 401 / 429 / 网络 / 不支持 / 后端未部署"，绝不把请求体拼进文案。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import Icon from '@/components/Icon.vue'
import { ApiError } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import {
  AGENT_MODEL_APIS,
  AGENT_USAGE_SCOPES,
  EMPTY_USAGE_TOTALS,
  agentModelCapabilities,
  getAgentBalance,
  getAgentModels,
  getAgentUsage,
  runAgentDiagnostics,
  saveAgentModels,
  syncAgentModels,
  testAgentModel,
  writeErrorDetails,
} from '@/api/company'
import type {
  AgentModelApi,
  AgentModelCapabilities,
  AgentModelCatalog,
  AgentModelEntry,
  AgentModelProvider,
  AgentModelProviderInput,
  AgentModelsConfig,
  AgentModelsDefault,
  AgentModelTestResult,
  AgentModelVendor,
  BalanceInfo,
  DiagnosticsProbe,
  DiagnosticsResult,
  UsageProviderModelRow,
  UsageReport,
  UsageScope,
  UsageTotals,
} from '@/api/company'
import './model-providers.css'

const toast = useToastStore()

// ───────────────────────── 常量（与后端 model_config.py 对齐） ─────────────────────────

const MAX_PROVIDERS = 12
const MAX_MODELS_PER_PROVIDER = 200
const MAX_CONTEXT_WINDOW = 10_000_000
const MAX_DISPLAY_NAME = 64
const MAX_API_KEY_LENGTH = 8192
/** provider id：小写字母开头，2–32 位小写字母/数字/短横线 */
const PROVIDER_ID_RE = /^[a-z][a-z0-9-]{1,31}$/
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/
/** 模型 id：不能含空白/逗号（逗号是行内分隔符） */
const MODEL_ID_RE = /^[^\s,]{1,128}$/

/** 厂商预设：选中厂商时自动填 baseURL / 协议 / 默认环境变量名 */
interface VendorPreset {
  key: AgentModelVendor
  label: string
  /** 徽标里的两个字母 */
  badge: string
  /** 新接入时的默认网关协议（内置 provider 的协议由后端决定，不覆盖） */
  api: AgentModelApi
  baseURL: string
  apiKeyEnv: string
  /** 下拉下方的一行说明 */
  hint: string
}

const VENDOR_PRESETS: VendorPreset[] = [
  {
    key: 'deepseek',
    label: 'DeepSeek API',
    badge: 'DS',
    api: 'openai-completions',
    baseURL: 'https://api.deepseek.com',
    apiKeyEnv: 'DEEPSEEK_API_KEY',
    hint: 'OpenAI 协议 · https://api.deepseek.com（内置厂商由后端维护端点）',
  },
  {
    key: 'openai',
    label: 'OpenAI',
    badge: 'OA',
    api: 'openai-completions',
    baseURL: 'https://api.openai.com/v1',
    apiKeyEnv: 'OPENAI_API_KEY',
    hint: 'OpenAI 协议 · https://api.openai.com/v1',
  },
  {
    key: 'anthropic',
    label: 'Anthropic',
    badge: 'AN',
    api: 'anthropic-messages',
    baseURL: 'https://api.anthropic.com/v1',
    apiKeyEnv: 'ANTHROPIC_API_KEY',
    hint: 'Anthropic Messages · https://api.anthropic.com/v1',
  },
  {
    key: 'openai-compatible',
    label: 'OpenAI 兼容',
    badge: 'CP',
    api: 'openai-completions',
    baseURL: '',
    apiKeyEnv: '',
    hint: '自建 / 中转网关：填自己的 /v1 端点（vLLM、one-api 等）',
  },
  {
    key: 'custom',
    label: '自定义',
    badge: 'CU',
    api: 'openai-completions',
    baseURL: '',
    apiKeyEnv: '',
    hint: '完全自定义：协议与端点都自己填',
  },
]

/** 自定义 provider 可选的协议（内置 `deepseek-messages` 只能由后端指定） */
const GATEWAY_APIS: AgentModelApi[] = AGENT_MODEL_APIS.filter((api) => api !== 'deepseek-messages')

const API_LABEL: Record<string, string> = {
  'deepseek-messages': 'DeepSeek Messages',
  'openai-completions': 'OpenAI 兼容协议',
  'openai-responses': 'OpenAI Responses',
  'anthropic-messages': 'Anthropic Messages',
}

const USAGE_SCOPE_LABEL: Record<UsageScope, string> = {
  supervisor: '主管会话',
  company: '公司 · 部门 Agent',
}

/** provider id 建议值（新接入时按厂商预填，重名自动加序号） */
const ID_BASE: Record<AgentModelVendor, string> = {
  deepseek: 'deepseek-api',
  openai: 'openai-api',
  anthropic: 'anthropic-api',
  'openai-compatible': 'openai-compat',
  custom: 'custom-api',
}

/** 错误码 → 可读文案（后端已脱敏；这里只做归类，不拼请求体） */
const ERROR_LABEL: Record<string, string> = {
  balance_unsupported: '该厂商不提供余额查询（balance_unsupported）',
  provider_missing_key: '还没有为这个厂商配置 API Key',
  provider_auth_failed: 'API Key 无效或已过期（上游 401）',
  provider_unauthorized: 'API Key 无效或无权访问（401）',
  provider_invalid_key: 'API Key 缺失或格式不正确',
  provider_rate_limited: '上游限流（429），稍后重试',
  provider_timeout: '上游超时，稍后重试',
  provider_network: '连不上上游服务（网络 / DNS / 代理）',
  provider_not_found: '上游没有该模型或端点（404）',
  provider_unsupported: '该厂商不支持这个能力',
  provider_error: '上游返回错误',
  company_human_channel_required: '缺少桌面通道头（请从桌面客户端操作）',
  company_local_only: '只允许本机桌面客户端操作',
  company_invalid_argument: '参数不合法',
  agent_runtime_unavailable: 'AI 运行时未启动',
  agent_runtime_not_running: 'AI 运行时未启动',
  agent_runtime_unreachable: '运行时不可达',
  agent_runtime_models_failed: '运行时模型配置不可用',
  agent_runtime_models_save_failed: '模型配置写盘失败，稍后重试',
  network: '连不上后端服务',
}

const BUSY_LABEL: Record<string, string> = {
  sync: '正在同步模型目录…',
  diag: '正在诊断连接…',
  balance: '正在查询余额…',
  delete: '正在删除厂商…',
}

// ───────────────────────── 表单模型 ─────────────────────────

interface FormModelRow {
  id: string
  name: string
  /** 输入框里是字符串；保存时转成正整数，空 = 不设置 */
  contextWindow: string
}

interface ProviderFormState {
  mode: 'create' | 'edit'
  /** 编辑时的原 id（id 不可改，PUT 以 id 为主键） */
  originalId: string
  id: string
  vendor: AgentModelVendor
  displayName: string
  api: AgentModelApi
  baseURL: string
  apiKeyEnv: string
  /** 只存在于内存与请求体；保存成功 / 关闭弹窗即清空 */
  apiKey: string
  builtin: boolean
  hasKey: boolean
  models: FormModelRow[]
  restart: boolean
}

function emptyForm(): ProviderFormState {
  return {
    mode: 'create',
    originalId: '',
    id: '',
    vendor: 'deepseek',
    displayName: '',
    api: 'openai-completions',
    baseURL: '',
    apiKeyEnv: '',
    apiKey: '',
    builtin: false,
    hasKey: false,
    models: [],
    restart: false,
  }
}

/** 卡片视图模型（把 GET 行归一成模板直接可用的形状） */
interface ProviderRow {
  provider: AgentModelProvider
  id: string
  displayName: string
  vendor: AgentModelVendor
  vendorLabel: string
  badge: string
  baseURL: string
  hasKey: boolean
  builtin: boolean
  routable: boolean
  isDefault: boolean
  defaultModel: string
  modelCount: number
  caps: Required<AgentModelCapabilities>
}

// ───────────────────────── 状态 ─────────────────────────

const config = ref<AgentModelsConfig | null>(null)
const loading = ref(false)
const error = ref('')
const notice = ref('')
const saving = ref(false)
const needsRestart = ref(false)
const warnings = ref<string[]>([])

const defaultProvider = ref('')
const defaultModel = ref('')
const savedDefault = ref<AgentModelsDefault>({ provider: '', model: '' })

/** 每张卡的操作态 / 局部错误 / 查询结果（按 provider id 索引） */
const rowBusy = reactive<Record<string, string>>({})
const rowError = reactive<Record<string, string>>({})
const catalogs = reactive<Record<string, AgentModelCatalog>>({})
const diagnostics = reactive<Record<string, DiagnosticsResult>>({})
const balances = reactive<Record<string, BalanceInfo>>({})

// ───────────────────────── 归一 / 推断 ─────────────────────────

function isVendor(value: unknown): value is AgentModelVendor {
  return VENDOR_PRESETS.some((preset) => preset.key === value)
}

function vendorPreset(vendor: AgentModelVendor): VendorPreset {
  return VENDOR_PRESETS.find((preset) => preset.key === vendor) ?? VENDOR_PRESETS[4]
}

/**
 * provider 的厂商类型：优先用后端的 `vendor`，旧后端缺省时按 api / baseURL 推断。
 *
 * 推断只影响徽标与预设，不参与保存（PUT 不接受 vendor 字段）。
 */
function vendorOf(provider: AgentModelProvider): AgentModelVendor {
  if (isVendor(provider.vendor)) return provider.vendor
  const base = (provider.baseURL || '').toLowerCase()
  if (provider.builtin || provider.api === 'deepseek-messages' || base.includes('deepseek.com')) {
    return 'deepseek'
  }
  if (base.includes('anthropic.com') || provider.api === 'anthropic-messages') return 'anthropic'
  if (base.includes('openai.com')) return 'openai'
  return 'openai-compatible'
}

function isKnownApi(api: string): api is AgentModelApi {
  return (AGENT_MODEL_APIS as string[]).includes(api)
}

function apiLabel(api: string): string {
  return API_LABEL[api] || api || '—'
}

function usageScopeLabel(scope: UsageScope): string {
  return USAGE_SCOPE_LABEL[scope]
}

function capsOf(provider: AgentModelProvider): Required<AgentModelCapabilities> {
  return agentModelCapabilities(provider)
}

// ───────────────────────── 计算属性 ─────────────────────────

const providers = computed<AgentModelProvider[]>(() => config.value?.providers ?? [])

/** null = 后端没给这个字段（不展示路由状态） */
const routableIds = computed<string[] | null>(() => {
  const list = config.value?.routableProviders
  return Array.isArray(list) ? list : null
})

const providerRows = computed<ProviderRow[]>(() => {
  const def = config.value?.default
  const routable = routableIds.value
  return providers.value.map((provider) => {
    const vendor = vendorOf(provider)
    const preset = vendorPreset(vendor)
    return {
      provider,
      id: provider.id,
      displayName: provider.displayName || provider.id,
      vendor,
      vendorLabel: preset.label,
      badge: preset.badge,
      baseURL: provider.baseURL || '',
      hasKey: provider.hasKey === true,
      builtin: provider.builtin === true,
      routable: routable ? routable.includes(provider.id) : false,
      isDefault: def?.provider === provider.id,
      defaultModel: def?.provider === provider.id ? def.model : '',
      modelCount: provider.models?.length ?? 0,
      caps: capsOf(provider),
    }
  })
})

const defaultProviderRow = computed<AgentModelProvider | undefined>(() =>
  providers.value.find((provider) => provider.id === defaultProvider.value),
)

const defaultModelOptions = computed<AgentModelEntry[]>(() => defaultProviderRow.value?.models ?? [])

const defaultHasKey = computed(() => defaultProviderRow.value?.hasKey === true)

const defaultRoutable = computed<boolean | null>(() => {
  const list = routableIds.value
  if (!list) return null
  return list.includes(defaultProvider.value)
})

const dirtyDefault = computed(
  () =>
    savedDefault.value.provider !== defaultProvider.value ||
    savedDefault.value.model !== defaultModel.value,
)

const credentialsText = computed(() => {
  switch (config.value?.credentials?.source) {
    case 'settings':
      return '模型配置'
    case 'credentials_file':
      return '运行时凭证文件'
    case 'environment':
      return '环境变量'
    case 'none':
      return '未配置'
    default:
      return ''
  }
})

const updatedText = computed(() => fmtDateTime(config.value?.updatedAt))

// ───────────────────────── 格式化 ─────────────────────────

function fmtInt(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return Number(value).toLocaleString('zh-CN')
}

function fmtTokens(value: number): string {
  if (!Number.isFinite(value)) return '—'
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 0 : 1)}M`
  if (value >= 1000) return `${(value / 1000).toFixed(value >= 100_000 ? 0 : 1)}K`
  return String(Math.round(value))
}

function fmtLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '—'
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`
}

/** ISO → 本地时区的 YYYY-MM-DD HH:mm（解析失败就退回截断，绝不显示乱码） */
function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return iso.replace('T', ' ').slice(0, 16)
  const date = new Date(ms)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function fmtMoney(value: number, currency: string): string {
  const code = (currency || 'CNY').toUpperCase()
  const symbol = code === 'CNY' ? '¥' : code === 'USD' ? '$' : `${code} `
  const abs = Math.abs(value)
  const digits = abs > 0 && abs < 1 ? 4 : 2
  return `${symbol}${value.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`
}

/** 模型元数据（只展示后端给到的项；同步结果与表单提示共用） */
function modelMetaItems(model: AgentModelEntry): string[] {
  const items: string[] = []
  if (typeof model.contextWindow === 'number' && model.contextWindow > 0) {
    items.push(`上下文 ${fmtTokens(model.contextWindow)}`)
  }
  if (typeof model.maxOutputTokens === 'number' && model.maxOutputTokens > 0) {
    items.push(`最大输出 ${fmtTokens(model.maxOutputTokens)}`)
  }
  if (model.inputModalities?.length) items.push(`输入 ${model.inputModalities.join('/')}`)
  if (model.outputModalities?.length) items.push(`输出 ${model.outputModalities.join('/')}`)
  if (model.effortLevels?.length) items.push(`effort ${model.effortLevels.join('/')}`)
  if (model.ownedBy) items.push(`by ${model.ownedBy}`)
  return items
}

// ───────────────────────── 错误 → 文案 ─────────────────────────

/**
 * 防御性脱敏：即使网关把 key 回显进了错误文本，也不让它进入界面。
 * 只保留 300 字，避免把整段上游 HTML 错误页塞进卡片。
 */
function sanitizeMessage(text: string): string {
  return String(text || '')
    .replace(/\bsk-[A-Za-z0-9_-]{6,}/g, 'sk-***')
    .replace(/(Bearer)\s+[A-Za-z0-9._-]{8,}/gi, '$1 ***')
    .slice(0, 300)
}

/**
 * 统一错误文案。
 *
 * 判定顺序：稳定错误码 → 错误码别名（details.reason）→ HTTP 状态 → 上游状态
 * → 兜底 message。文案里只有"动作 + 原因"，没有 key、没有请求体。
 */
function readableError(err: unknown, action: string): string {
  const code = err instanceof ApiError ? err.code : ''
  const http = err instanceof ApiError ? err.http : 0
  const details = writeErrorDetails(err)
  const reason = typeof details?.reason === 'string' ? details.reason : ''
  const upstream = typeof details?.upstream_status === 'number' ? details.upstream_status : 0

  // details.reason 通常比通用错误码更具体（如 balance_unsupported），优先用它
  const known = ERROR_LABEL[reason] || ERROR_LABEL[code] || ''
  if (known) return `${action}失败：${known}`
  if (http === 404) return `${action}失败：后端还没有该端点（升级后端后重试）`
  if (http === 401 || upstream === 401) return `${action}失败：API Key 无效或未配置（401）`
  if (http === 403) return `${action}失败：只允许本机桌面客户端操作（403）`
  if (http === 429 || upstream === 429) return `${action}失败：上游限流（429），稍后重试`
  if (http === 503) return `${action}失败：AI 运行时未启动或暂不可用（503）`
  if (upstream) return `${action}失败：上游返回 ${upstream}`
  if (http === 400) {
    const text = sanitizeMessage(err instanceof Error ? err.message : '')
    return `${action}失败：${text || '参数不合法'}`
  }
  const message = sanitizeMessage(err instanceof Error ? err.message : String(err ?? ''))
  return message ? `${action}失败：${message}` : `${action}失败`
}

// ───────────────────────── 读取 / 归一配置 ─────────────────────────

function applyConfig(cfg: AgentModelsConfig): void {
  config.value = cfg
  const list = cfg.providers ?? []
  const def = cfg.default ?? { provider: '', model: '' }
  const fallbackProvider = list[0]?.id ?? ''
  const providerId = list.some((provider) => provider.id === def.provider)
    ? def.provider
    : fallbackProvider
  const provider = list.find((item) => item.id === providerId)
  const modelId = provider?.models?.some((model) => model.id === def.model)
    ? def.model
    : (provider?.models?.[0]?.id ?? '')

  defaultProvider.value = providerId
  defaultModel.value = modelId
  savedDefault.value = { provider: providerId, model: modelId }

  if (def.provider && (def.provider !== providerId || def.model !== modelId)) {
    notice.value =
      `默认模型 ${def.provider} / ${def.model || '（空）'} 不在当前配置里，` +
      `已回落到 ${providerId || '（无厂商）'} / ${modelId || '（无模型）'}；保存后会写回。`
  } else {
    notice.value = ''
  }

  // 已删除厂商的临时查询结果一并清掉，避免"卡片没了数据还在"
  const alive = new Set(list.map((provider) => provider.id))
  for (const key of Object.keys(catalogs)) if (!alive.has(key)) delete catalogs[key]
  for (const key of Object.keys(diagnostics)) if (!alive.has(key)) delete diagnostics[key]
  for (const key of Object.keys(balances)) if (!alive.has(key)) delete balances[key]
  for (const key of Object.keys(rowError)) if (!alive.has(key)) delete rowError[key]
}

async function load(showToast = false): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const cfg = await getAgentModels()
    applyConfig(cfg)
    if (showToast) toast.success('模型接入已刷新')
  } catch (err) {
    error.value = readableError(err, '读取模型配置')
    if (showToast) toast.error(error.value)
  } finally {
    loading.value = false
  }
}

// ───────────────────────── 保存（默认模型 / 整体配置） ─────────────────────────

/**
 * provider → PUT 入参：只提交后端接受的字段。
 *
 * 同步来的元数据（maxOutputTokens / 模态 / effort / ownedBy）**不参与保存**
 *（后端 models 白名单只有 id / name / contextWindow）；`vendor` 与 `capabilities`
 * 由后端推导，同样不回传。
 */
function toProviderInput(provider: AgentModelProvider): AgentModelProviderInput {
  const input: AgentModelProviderInput = {
    id: provider.id,
    displayName: provider.displayName || provider.id,
    api: provider.api,
    models: (provider.models ?? []).map((model) => ({
      id: model.id,
      name: model.name || undefined,
      contextWindow:
        typeof model.contextWindow === 'number' && model.contextWindow > 0
          ? model.contextWindow
          : undefined,
    })),
  }
  if (provider.baseURL) input.baseURL = provider.baseURL
  if (provider.apiKeyEnv) input.apiKeyEnv = provider.apiKeyEnv
  return input
}

/** 在给定 provider 列表里算一个合法 default（保持原默认，除非它指向的行没了） */
function resolveDefault(list: AgentModelProvider[]): AgentModelsDefault {
  const current = config.value?.default ?? { provider: '', model: '' }
  const providerId = list.some((provider) => provider.id === current.provider)
    ? current.provider
    : (list[0]?.id ?? '')
  const provider = list.find((item) => item.id === providerId)
  const modelId = provider?.models?.some((model) => model.id === current.model)
    ? current.model
    : (provider?.models?.[0]?.id ?? '')
  return { provider: providerId, model: modelId }
}

/**
 * 保存配置（PUT 整体覆盖）。
 *
 * `restart=true` 会先确认再让后端重启运行时（"应用并重启"按钮）；
 * `restart=false` 只落盘，返回 `needs_restart` 时面板顶部给出重启提示。
 */
async function persist(restart: boolean): Promise<void> {
  if (!config.value || saving.value) return
  if (!defaultProvider.value || !defaultModel.value) {
    toast.error('请先选择默认厂商与模型')
    return
  }
  if (
    restart &&
    !window.confirm('保存模型接入配置并重启 AI 运行时？\n重启期间公司流程会短暂暂停。')
  ) {
    return
  }
  saving.value = true
  try {
    const result = await saveAgentModels({
      default: { provider: defaultProvider.value, model: defaultModel.value },
      providers: providers.value.map(toProviderInput),
      restart,
    })
    needsRestart.value = result.needs_restart === true
    warnings.value = Array.isArray(result.warnings)
      ? result.warnings.filter((item) => typeof item === 'string')
      : []
    if (restart && !needsRestart.value) toast.success('已保存并重启运行时')
    else if (needsRestart.value) toast.info('配置已保存；重启运行时后生效')
    else toast.success('模型配置已保存')
    await load()
  } catch (err) {
    toast.error(readableError(err, restart ? '保存并重启' : '保存模型配置'))
  } finally {
    saving.value = false
  }
}

function onDefaultProviderChange(): void {
  const options = defaultModelOptions.value
  if (!options.some((model) => model.id === defaultModel.value)) {
    defaultModel.value = options[0]?.id ?? ''
  }
}

// ───────────────────────── 卡片操作：同步 / 诊断 / 余额 / 默认 / 删除 ─────────────────────────

function catalogOf(id: string): AgentModelCatalog | null {
  return catalogs[id] ?? null
}

function diagOf(id: string): DiagnosticsResult | null {
  return diagnostics[id] ?? null
}

function balanceOf(id: string): BalanceInfo | null {
  return balances[id] ?? null
}

function busyOf(id: string): string {
  return rowBusy[id] || ''
}

function errOf(id: string): string {
  return rowError[id] || ''
}

function normalizeCatalog(providerId: string, catalog: AgentModelCatalog): AgentModelCatalog {
  return {
    provider_id: catalog.provider_id || providerId,
    vendor: catalog.vendor || '',
    models: (Array.isArray(catalog.models) ? catalog.models : []).filter(
      (model) => !!model && typeof model.id === 'string' && model.id !== '',
    ),
    fetched_at: catalog.fetched_at || '',
    latency_ms: Number.isFinite(catalog.latency_ms) ? Number(catalog.latency_ms) : 0,
    capabilities: catalog.capabilities,
  }
}

function normalizeProbe(probe: DiagnosticsProbe | undefined): DiagnosticsProbe {
  return {
    ok: probe?.ok === true,
    latency_ms: Number.isFinite(probe?.latency_ms) ? Number(probe?.latency_ms) : 0,
    error: typeof probe?.error === 'string' && probe.error ? probe.error : undefined,
  }
}

interface ProbeView {
  key: string
  label: string
  ok: boolean
  latency_ms: number
  error: string
}

function probeList(result: DiagnosticsResult): ProbeView[] {
  return [
    {
      key: 'models',
      label: '模型目录',
      ok: result.models.ok,
      latency_ms: result.models.latency_ms,
      error: result.models.error || '',
    },
    {
      key: 'balance',
      label: '余额接口',
      ok: result.balance.ok,
      latency_ms: result.balance.latency_ms,
      error: result.balance.error || '',
    },
  ]
}

/** 模板里用：没有诊断结果时返回空数组（避免在模板里写非空断言） */
function probeListOf(id: string): ProbeView[] {
  const result = diagOf(id)
  return result ? probeList(result) : []
}

/** 同步模型目录（不写配置；采用与否由用户点按钮决定） */
async function syncRow(row: ProviderRow): Promise<void> {
  if (busyOf(row.id)) return
  rowBusy[row.id] = 'sync'
  delete rowError[row.id]
  try {
    const catalog = normalizeCatalog(row.id, await syncAgentModels(row.id))
    catalogs[row.id] = catalog
    if (catalog.models.length) toast.success(`已同步 ${catalog.models.length} 个模型`)
    else toast.info('同步完成，但厂商没有返回可用的模型')
  } catch (err) {
    rowError[row.id] = readableError(err, '同步模型')
  } finally {
    delete rowBusy[row.id]
  }
}

/** 旧探活端点（`/models/test`）的失败原因（诊断端点未部署时的降级路径） */
function legacyTestReason(result: AgentModelTestResult): string {
  if (result.ok) return ''
  if (result.error) return sanitizeMessage(result.error)
  if (result.status === 401) return 'API Key 无效（401）'
  if (result.status === 403) return 'API Key 无权访问（403）'
  if (result.status === 429) return '上游限流（429）'
  if (result.status) return `上游返回 ${result.status}`
  return '探活失败'
}

/**
 * 诊断降级：后端还没部署 `/models/diagnostics` 时回退到 `/models/test`。
 *
 * 只填 models 一项（旧端点不查余额），并在余额项写明"未提供"——比整块报错有用。
 */
async function runLegacyTest(row: ProviderRow): Promise<boolean> {
  try {
    const result = await testAgentModel({
      provider: {
        id: row.id,
        api: row.provider.api,
        baseURL: row.provider.baseURL || undefined,
        // "***" = 用已保存的 key（绝不把 key 从界面再传一次）
        apiKey: '***',
        models: row.provider.models,
      },
    })
    diagnostics[row.id] = {
      provider_id: row.id,
      models: {
        ok: result.ok === true,
        latency_ms: 0,
        error: legacyTestReason(result) || undefined,
      },
      balance: { ok: false, latency_ms: 0, error: '后端未提供余额诊断（旧端点）' },
    }
    return true
  } catch {
    return false
  }
}

/** 连接诊断：逐项展示模型目录 / 余额的 ok 与耗时 */
async function diagnoseRow(row: ProviderRow): Promise<void> {
  if (busyOf(row.id)) return
  rowBusy[row.id] = 'diag'
  delete rowError[row.id]
  try {
    const result = await runAgentDiagnostics(row.id)
    diagnostics[row.id] = {
      provider_id: result.provider_id || row.id,
      models: normalizeProbe(result.models),
      balance: normalizeProbe(result.balance),
    }
  } catch (err) {
    const notDeployed =
      err instanceof ApiError && (err.http === 404 || err.code === 'bad_response')
    if (notDeployed && (await runLegacyTest(row))) return
    rowError[row.id] = readableError(err, '连接诊断')
  } finally {
    delete rowBusy[row.id]
  }
}

/** 查询余额（再点一次收起）；只在 capabilities.balance 为真时开放 */
async function balanceRow(row: ProviderRow): Promise<void> {
  if (busyOf(row.id)) return
  if (balances[row.id]) {
    delete balances[row.id]
    return
  }
  rowBusy[row.id] = 'balance'
  delete rowError[row.id]
  try {
    const info = await getAgentBalance(row.id)
    balances[row.id] = {
      provider_id: info.provider_id || row.id,
      vendor: info.vendor || row.vendor,
      available: info.available !== false,
      balances: (Array.isArray(info.balances) ? info.balances : []).map((entry) => ({
        currency: entry.currency || 'CNY',
        totalBalance: Number(entry.totalBalance) || 0,
        grantedBalance: Number(entry.grantedBalance) || 0,
        toppedUpBalance: Number(entry.toppedUpBalance) || 0,
      })),
      fetched_at: info.fetched_at || '',
      latency_ms: Number.isFinite(info.latency_ms) ? Number(info.latency_ms) : 0,
    }
  } catch (err) {
    rowError[row.id] = readableError(err, '查询余额')
  } finally {
    delete rowBusy[row.id]
  }
}

/** 设为默认：写本地选择后立即保存（不重启），成功后由 `persist()` 给出重启提示 */
async function setAsDefault(row: ProviderRow): Promise<void> {
  if (saving.value) return
  const model = row.defaultModel || row.provider.models?.[0]?.id || ''
  if (!model) {
    toast.error('该厂商还没有模型：先同步模型目录或手动添加')
    return
  }
  if (
    row.isDefault &&
    defaultProvider.value === row.id &&
    defaultModel.value === model
  ) {
    toast.info('它已经是当前默认模型')
    return
  }
  defaultProvider.value = row.id
  defaultModel.value = model
  await persist(false)
}

/** 删除厂商（PUT 剩余列表；内置厂商不可删、至少保留一个） */
async function removeRow(row: ProviderRow): Promise<void> {
  if (row.builtin) {
    toast.error('内置厂商不能删除（由后端提供默认路由）')
    return
  }
  if (busyOf(row.id)) return
  if (
    !window.confirm(
      `删除厂商「${row.displayName}」（${row.id}）？\n` +
        '它保存的 API Key 会一并移除，操作不可撤销。',
    )
  ) {
    return
  }
  const remaining = providers.value.filter((provider) => provider.id !== row.id)
  if (!remaining.length) {
    toast.error('至少需要保留一个厂商')
    return
  }
  rowBusy[row.id] = 'delete'
  delete rowError[row.id]
  try {
    await saveAgentModels({
      default: resolveDefault(remaining),
      providers: remaining.map(toProviderInput),
      restart: false,
    })
    delete catalogs[row.id]
    delete diagnostics[row.id]
    delete balances[row.id]
    toast.success('已删除厂商')
    await load()
  } catch (err) {
    rowError[row.id] = readableError(err, '删除厂商')
  } finally {
    delete rowBusy[row.id]
  }
}

// ───────────────────────── 用量弹窗 ─────────────────────────

const usageOpen = ref(false)
const usageScope = ref<UsageScope>('supervisor')
const usage = ref<UsageReport | null>(null)
const usageLoading = ref(false)
const usageError = ref('')
/** 从卡片打开时带上 provider id，默认只看它 */
const usageProviderId = ref('')
const usageOnlyMine = ref(false)

const usageRows = computed<UsageProviderModelRow[]>(() => {
  const rows = usage.value?.by_provider_model ?? []
  const filtered =
    usageOnlyMine.value && usageProviderId.value
      ? rows.filter((row) => row.provider === usageProviderId.value)
      : rows
  return [...filtered].sort((a, b) => (b.total_tokens || 0) - (a.total_tokens || 0))
})

/** 只看某厂商时按行汇总，否则用后端给的全局 totals */
const usageTotals = computed<UsageTotals>(() => {
  if (!usageOnlyMine.value || !usageProviderId.value) {
    return usage.value?.totals ?? EMPTY_USAGE_TOTALS
  }
  const sum: UsageTotals = { ...EMPTY_USAGE_TOTALS }
  for (const row of usageRows.value) {
    sum.calls += row.calls || 0
    sum.input_tokens += row.input_tokens || 0
    sum.output_tokens += row.output_tokens || 0
    sum.cache_read_tokens += row.cache_read_tokens || 0
    sum.cache_write_tokens += row.cache_write_tokens || 0
    sum.reasoning_tokens += row.reasoning_tokens || 0
    sum.total_tokens += row.total_tokens || 0
  }
  return sum
})

const usageTotalItems = computed<Array<{ label: string; value: string }>>(() => {
  const totals = usageTotals.value
  return [
    { label: '调用次数', value: fmtInt(totals.calls) },
    { label: '输入 token', value: fmtInt(totals.input_tokens) },
    { label: '输出 token', value: fmtInt(totals.output_tokens) },
    { label: '缓存读', value: fmtInt(totals.cache_read_tokens) },
    { label: '缓存写', value: fmtInt(totals.cache_write_tokens) },
    { label: '推理 token', value: fmtInt(totals.reasoning_tokens) },
    { label: '总 token', value: fmtInt(totals.total_tokens) },
  ]
})

async function loadUsage(): Promise<void> {
  usageLoading.value = true
  usageError.value = ''
  try {
    usage.value = await getAgentUsage(usageScope.value)
  } catch (err) {
    usageError.value = readableError(err, '读取用量')
  } finally {
    usageLoading.value = false
  }
}

function openUsage(providerId = ''): void {
  usageProviderId.value = providerId
  usageOnlyMine.value = !!providerId
  usageOpen.value = true
  usageScope.value = 'supervisor'
  void loadUsage()
}

function pickUsageScope(scope: UsageScope): void {
  if (usageScope.value === scope) return
  usageScope.value = scope
  void loadUsage()
}

// ───────────────────────── 添加 / 编辑弹窗 ─────────────────────────

const dialogOpen = ref(false)
const dialogError = ref('')
const dialogSaving = ref(false)
const dialogSyncing = ref(false)
const form = reactive<ProviderFormState>(emptyForm())

/** 协议下拉：内置 provider 只读展示后端下发的协议；自定义 provider 只能选网关协议 */
const apiOptions = computed<AgentModelApi[]>(() => (form.builtin ? AGENT_MODEL_APIS : GATEWAY_APIS))

/** 编辑中的厂商已有的同步结果（弹窗里直接展示 + 采用） */
const dialogCatalog = computed<AgentModelCatalog | null>(() =>
  form.mode === 'edit' ? (catalogs[form.originalId] ?? null) : null,
)

function suggestProviderId(vendor: AgentModelVendor): string {
  const base = ID_BASE[vendor]
  const used = new Set(providers.value.map((provider) => provider.id))
  if (!used.has(base)) return base
  for (let index = 2; index < 100; index += 1) {
    const candidate = `${base}-${index}`.slice(0, 32)
    if (!used.has(candidate)) return candidate
  }
  return `${base}-${Date.now().toString(36).slice(-4)}`.slice(0, 32)
}

/** 应用厂商预设（内置 provider 的协议/端点由后端固定，不覆盖） */
function applyVendorPreset(vendor: AgentModelVendor): void {
  const preset = vendorPreset(vendor)
  form.vendor = vendor
  if (form.builtin) return
  form.api = preset.api
  form.baseURL = preset.baseURL
  // 预设为空时也清空 —— 让后端按新 provider id 推导默认环境变量名
  form.apiKeyEnv = preset.apiKeyEnv
  if (form.mode === 'create') {
    form.id = suggestProviderId(vendor)
    form.displayName = preset.label
  }
}

function onVendorChange(): void {
  applyVendorPreset(form.vendor)
}

function openCreate(): void {
  Object.assign(form, emptyForm())
  applyVendorPreset('deepseek')
  form.restart = false
  dialogError.value = ''
  dialogOpen.value = true
}

function openEdit(provider: AgentModelProvider, adopt?: AgentModelEntry[]): void {
  const vendor = vendorOf(provider)
  Object.assign(form, emptyForm())
  form.mode = 'edit'
  form.originalId = provider.id
  form.id = provider.id
  form.vendor = vendor
  form.displayName = provider.displayName || provider.id
  form.api = isKnownApi(provider.api) ? provider.api : vendorPreset(vendor).api
  form.baseURL = provider.baseURL || ''
  form.apiKeyEnv = provider.apiKeyEnv || ''
  form.builtin = provider.builtin === true
  form.hasKey = provider.hasKey === true
  form.models = (adopt ?? provider.models ?? []).map((model) => ({
    id: model.id,
    name: model.name || '',
    contextWindow:
      typeof model.contextWindow === 'number' && model.contextWindow > 0
        ? String(model.contextWindow)
        : '',
  }))
  form.restart = false
  dialogError.value = ''
  dialogOpen.value = true
}

function closeDialog(): void {
  if (dialogSaving.value) return
  dialogOpen.value = false
  dialogError.value = ''
  // 保险：任何关闭路径都不把 key 留在组件状态里
  form.apiKey = ''
}

/** 卡片上的「采用为厂商模型列表」：带同步结果打开编辑弹窗（保存后才落盘） */
function adoptCatalog(row: ProviderRow): void {
  const catalog = catalogOf(row.id)
  if (!catalog || !catalog.models.length) {
    toast.info('没有可采用的模型：先同步模型目录')
    return
  }
  openEdit(row.provider, catalog.models)
  toast.info('同步结果已带入表单，保存后写入配置')
}

function addModelRow(): void {
  if (form.models.length >= MAX_MODELS_PER_PROVIDER) {
    toast.error(`每个厂商最多 ${MAX_MODELS_PER_PROVIDER} 个模型`)
    return
  }
  form.models.push({ id: '', name: '', contextWindow: '' })
}

function removeModelRow(index: number): void {
  form.models.splice(index, 1)
}

/** 表单里某行的同步元数据（id 命中同步结果时展示上下文/模态等） */
function formModelMeta(id: string): string {
  const catalog = dialogCatalog.value
  const entry = catalog?.models.find((model) => model.id === id)
  return entry ? modelMetaItems(entry).join(' · ') : ''
}

/** 弹窗内同步：只对已保存的 provider 有效（后端要读它的 key 才能拉目录） */
async function syncInDialog(): Promise<void> {
  if (form.mode === 'create' || !form.originalId) {
    toast.info('先保存厂商，再同步模型目录')
    return
  }
  if (dialogSyncing.value) return
  dialogSyncing.value = true
  dialogError.value = ''
  try {
    const catalog = normalizeCatalog(form.originalId, await syncAgentModels(form.originalId))
    catalogs[form.originalId] = catalog
    if (catalog.models.length) toast.success(`已同步 ${catalog.models.length} 个模型`)
    else toast.info('同步完成，但厂商没有返回可用的模型')
  } catch (err) {
    dialogError.value = readableError(err, '同步模型目录')
  } finally {
    dialogSyncing.value = false
  }
}

/** 把同步结果写进表单（不落盘） */
function adoptCatalogIntoForm(): void {
  const catalog = dialogCatalog.value
  if (!catalog || !catalog.models.length) {
    toast.info('还没有可采用的同步结果')
    return
  }
  form.models = catalog.models.map((model) => ({
    id: model.id,
    name: model.name || '',
    contextWindow:
      typeof model.contextWindow === 'number' && model.contextWindow > 0
        ? String(model.contextWindow)
        : '',
  }))
  toast.success(`已采用 ${form.models.length} 个模型（保存后生效）`)
}

function parseContextWindow(raw: string): number | null {
  const text = raw.trim()
  if (!text) return null
  const value = Number(text)
  if (!Number.isFinite(value) || value <= 0) return null
  return Math.floor(value)
}

/** 提交前校验（错误文案都不含 key） */
function validateForm(): string {
  const id = form.id.trim()
  if (!id) return '请填写 provider id'
  if (!PROVIDER_ID_RE.test(id)) {
    return 'provider id 必须小写字母开头，2–32 位，只含小写字母 / 数字 / 短横线'
  }
  if (!form.displayName.trim()) return '请填写显示名'
  if (form.displayName.trim().length > MAX_DISPLAY_NAME) {
    return `显示名最多 ${MAX_DISPLAY_NAME} 个字符`
  }
  if (!form.builtin) {
    const baseURL = form.baseURL.trim()
    if (!baseURL) return '自定义厂商必须填写 baseURL'
    if (!/^https?:\/\/[^\s]+$/i.test(baseURL)) return 'baseURL 必须是 http(s) 地址'
    if (!form.models.length) return '自定义厂商至少需要 1 个模型'
  }
  if (form.models.length > MAX_MODELS_PER_PROVIDER) {
    return `每个厂商最多 ${MAX_MODELS_PER_PROVIDER} 个模型`
  }
  const ids: string[] = []
  for (const model of form.models) {
    const modelId = model.id.trim()
    if (!modelId) return '模型 id 不能为空'
    if (!MODEL_ID_RE.test(modelId)) return `模型 id 不能含空白或逗号：${modelId}`
    if (ids.includes(modelId)) return `模型 id 重复：${modelId}`
    ids.push(modelId)
    const window = parseContextWindow(model.contextWindow)
    if (model.contextWindow.trim() && window === null) {
      return '上下文窗口必须是正整数（token 数）'
    }
    if (window !== null && window > MAX_CONTEXT_WINDOW) {
      return `上下文窗口不能超过 ${MAX_CONTEXT_WINDOW.toLocaleString('zh-CN')}`
    }
  }
  const env = form.apiKeyEnv.trim()
  if (env && !ENV_NAME_RE.test(env)) return '环境变量名只能含字母 / 数字 / 下划线'
  if (form.apiKey.length > MAX_API_KEY_LENGTH) return 'API Key 过长'
  if (/[\r\n]/.test(form.apiKey)) return 'API Key 不能含换行'
  return ''
}

/** 表单 → provider（本地结构；不含 apiKey，key 单独注入 PUT 入参） */
function formProvider(): AgentModelProvider {
  return {
    id: form.id.trim(),
    displayName: form.displayName.trim() || form.id.trim(),
    api: form.api,
    // 内置 provider 的端点由后端决定：原样回传（空串=后端内置路由，字段会被省略）
    baseURL: form.baseURL.trim(),
    apiKeyEnv: form.apiKeyEnv.trim() || null,
    builtin: form.builtin,
    vendor: form.vendor,
    hasKey: form.hasKey || form.apiKey.trim().length > 0,
    models: form.models.map((model) => ({
      id: model.id.trim(),
      name: model.name.trim() || undefined,
      contextWindow: parseContextWindow(model.contextWindow) ?? undefined,
    })),
  }
}

async function submitDialog(): Promise<void> {
  if (dialogSaving.value) return
  const problem = validateForm()
  if (problem) {
    dialogError.value = problem
    return
  }
  const target = formProvider()
  const base = providers.value
  let next: AgentModelProvider[]
  if (form.mode === 'create') {
    if (base.length >= MAX_PROVIDERS) {
      dialogError.value = `最多 ${MAX_PROVIDERS} 个厂商`
      return
    }
    if (base.some((provider) => provider.id === target.id)) {
      dialogError.value = `provider id「${target.id}」已存在`
      return
    }
    next = [...base, target]
  } else {
    next = base.map((provider) =>
      provider.id === form.originalId ? { ...target, id: form.originalId } : provider,
    )
  }
  const keyedId = form.mode === 'create' ? target.id : form.originalId
  const apiKey = form.apiKey.trim()
  const payload = next.map(toProviderInput).map((input) =>
    input.id === keyedId && apiKey ? { ...input, apiKey } : input,
  )

  dialogSaving.value = true
  dialogError.value = ''
  try {
    const result = await saveAgentModels({
      default: resolveDefault(next),
      providers: payload,
      restart: form.restart,
    })
    needsRestart.value = result.needs_restart === true
    warnings.value = Array.isArray(result.warnings)
      ? result.warnings.filter((item) => typeof item === 'string')
      : []
    dialogOpen.value = false
    form.apiKey = ''
    toast.success(
      result.needs_restart ? '厂商配置已保存；重启运行时后生效' : '厂商配置已保存',
    )
    await load()
  } catch (err) {
    dialogError.value = readableError(err, '保存厂商')
  } finally {
    dialogSaving.value = false
  }
}

// ───────────────────────── 生命周期 ─────────────────────────

function onWindowKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Escape') return
  if (dialogOpen.value) {
    closeDialog()
    return
  }
  if (usageOpen.value) usageOpen.value = false
}

onMounted(() => {
  window.addEventListener('keydown', onWindowKeydown)
  void load()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWindowKeydown)
  // 卸载时清掉内存里的 key
  form.apiKey = ''
})
</script>

<template>
  <div class="mp">
    <!-- ───── 头部说明 ───── -->
    <header class="mp-head">
      <div class="mp-head__text">
        <h2 class="mp-title">模型接入（API）</h2>
        <p class="mp-desc">
          用各厂商自己的 API Key 接入模型：可同时配置多个厂商，同步模型目录、查看余额与用量、
          做连接诊断，并选择运行时默认使用哪一个模型。
        </p>
      </div>
      <button class="ui-btn ui-btn--sm" :disabled="loading" @click="load(true)">
        <Icon name="refresh" :size="13" :class="{ 'mp-spin': loading }" />
        刷新
      </button>
    </header>

    <div class="mp-notice">
      <Icon name="shield" :size="15" />
      <div>
        <strong>仅 API Key 接入</strong>：本页不使用任何账户登录、OAuth 授权或授权回调，
        也没有「账号」概念。API Key 只提交给本机后端，永不回显、不写入浏览器存储、不进入日志。
      </div>
    </div>

    <!-- ───── 全局状态条 ───── -->
    <div v-if="error" class="mp-banner mp-banner--bad">
      <Icon name="alert" :size="15" />
      <div class="mp-banner__body">{{ error }}</div>
      <button class="ui-btn ui-btn--sm" :disabled="loading" @click="load(true)">重试</button>
    </div>

    <div v-if="needsRestart" class="mp-banner mp-banner--warn">
      <Icon name="alert" :size="15" />
      <div class="mp-banner__body">
        <strong>配置已保存，但运行时仍在使用旧配置</strong>
        <div class="mp-banner__sub">应用并重启后生效；重启期间公司流程会短暂暂停。</div>
      </div>
      <button class="ui-btn ui-btn--sm" :disabled="saving" @click="persist(true)">
        <Icon v-if="saving" name="refresh" :size="13" class="mp-spin" />
        应用并重启
      </button>
    </div>

    <div v-if="warnings.length" class="mp-banner mp-banner--info">
      <Icon name="info" :size="15" />
      <div class="mp-banner__body">
        <strong>后端提示</strong>
        <ul class="mp-warnlist">
          <li v-for="item in warnings" :key="item">{{ item }}</li>
        </ul>
      </div>
    </div>

    <div v-if="notice" class="mp-banner mp-banner--info">
      <Icon name="info" :size="15" />
      <div class="mp-banner__body">{{ notice }}</div>
    </div>

    <!-- ───── 默认模型 ───── -->
    <section class="mp-default">
      <div class="mp-default__main">
        <div class="mp-kicker">运行时默认模型</div>
        <div class="mp-default__value">
          <Icon name="sparkles" :size="15" />
          <span class="mp-default__provider">{{ defaultProviderRow?.displayName || '未配置' }}</span>
          <span class="mp-default__sep">/</span>
          <code class="mp-default__model">{{ defaultModel || '未选择模型' }}</code>
        </div>
        <div class="mp-default__meta">
          <span class="mp-key" :class="defaultHasKey ? 'is-ok' : 'is-bad'">
            {{ defaultHasKey ? 'API Key 已配置' : 'API Key 未配置' }}
          </span>
          <span v-if="defaultProviderRow" class="mp-tag">{{ apiLabel(defaultProviderRow.api) }}</span>
          <span v-if="defaultRoutable === true" class="mp-tag mp-tag--ok">运行时可路由</span>
          <span v-else-if="defaultRoutable === false" class="mp-tag mp-tag--warn">
            运行时不可路由
          </span>
          <span v-if="credentialsText" class="mp-faint">凭据：{{ credentialsText }}</span>
          <span v-if="updatedText" class="mp-faint">更新于 {{ updatedText }}</span>
        </div>
      </div>

      <div class="mp-default__pick">
        <label class="mp-field">
          <span class="mp-label">厂商</span>
          <select
            v-model="defaultProvider"
            class="ui-select ui-select--sm"
            :disabled="loading || !providers.length"
            @change="onDefaultProviderChange"
          >
            <option v-for="row in providerRows" :key="row.id" :value="row.id">
              {{ row.displayName }}{{ routableIds && !row.routable ? '（未就绪）' : '' }}
            </option>
          </select>
        </label>
        <label class="mp-field">
          <span class="mp-label">模型</span>
          <select
            v-model="defaultModel"
            class="ui-select ui-select--sm"
            :disabled="loading || !defaultModelOptions.length"
          >
            <option v-for="model in defaultModelOptions" :key="model.id" :value="model.id">
              {{ model.name ? `${model.name}（${model.id}）` : model.id }}
            </option>
            <option v-if="!defaultModelOptions.length" value="">（该厂商还没有模型）</option>
          </select>
        </label>
        <div class="mp-default__btns">
          <button
            class="ui-btn ui-btn--sm"
            :disabled="saving || !config || !dirtyDefault"
            @click="persist(false)"
          >
            保存
          </button>
          <button
            class="ui-btn ui-btn--sm ui-btn--primary"
            :disabled="saving || !config"
            @click="persist(true)"
          >
            <Icon v-if="saving" name="refresh" :size="13" class="mp-spin" />
            应用并重启
          </button>
        </div>
      </div>
    </section>

    <!-- ───── provider 列表 ───── -->
    <div class="mp-list-head">
      <div>
        <span class="mp-kicker">厂商接入（{{ providerRows.length }} / {{ MAX_PROVIDERS }}）</span>
        <span class="mp-faint mp-list-head__hint">
          每张卡对应一个 provider；API Key 状态只看"有没有"，值不会显示。
        </span>
      </div>
      <button class="ui-btn ui-btn--sm" :disabled="loading || providerRows.length >= MAX_PROVIDERS" @click="openCreate">
        <Icon name="plus" :size="13" /> 添加厂商
      </button>
    </div>

    <div v-if="loading && !config" class="mp-loading">
      <span class="mp-spinner" /> 正在读取模型接入配置…
    </div>
    <div v-else-if="!providerRows.length" class="mp-empty">
      还没有接入任何厂商。点「添加厂商」用 API Key 接入 DeepSeek / OpenAI / Anthropic 或自建网关。
    </div>

    <div v-else class="mp-grid">
      <article
        v-for="row in providerRows"
        :key="row.id"
        class="mp-card"
        :class="{ 'is-default': row.isDefault }"
      >
        <header class="mp-card__head">
          <span class="mp-badge" :data-vendor="row.vendor" :title="row.vendorLabel">
            {{ row.badge }}
          </span>
          <div class="mp-card__title">
            <div class="mp-card__name">
              {{ row.displayName }}
              <span v-if="row.builtin" class="mp-tag">内置</span>
              <span v-if="row.isDefault" class="mp-tag mp-tag--gold">默认</span>
            </div>
            <code class="mp-card__id">{{ row.id }}</code>
          </div>
          <span class="mp-key" :class="row.hasKey ? 'is-ok' : 'is-bad'">
            {{ row.hasKey ? 'Key 已配置' : 'Key 未配置' }}
          </span>
        </header>

        <div class="mp-card__url" :title="row.baseURL || '内置路由：由运行时直连'">
          {{ row.baseURL || '内置路由（无需 baseURL）' }}
        </div>

        <dl class="mp-card__facts">
          <div>
            <dt>厂商</dt>
            <dd>{{ row.vendorLabel }}</dd>
          </div>
          <div>
            <dt>默认模型</dt>
            <dd><code>{{ row.isDefault && row.defaultModel ? row.defaultModel : '—' }}</code></dd>
          </div>
          <div>
            <dt>模型数</dt>
            <dd>{{ row.modelCount }}</dd>
          </div>
          <div v-if="routableIds">
            <dt>运行时</dt>
            <dd :class="row.routable ? 'mp-ok' : 'mp-faint'">
              {{ row.routable ? '可路由' : '不可路由' }}
            </dd>
          </div>
        </dl>

        <div class="mp-caps">
          <span class="mp-cap" :class="{ 'is-off': !row.caps.models }" title="能否拉取模型目录">
            模型目录
          </span>
          <span class="mp-cap" :class="{ 'is-off': !row.caps.balance }" title="能否查询账户余额">
            余额
          </span>
          <span class="mp-cap" :class="{ 'is-off': !row.caps.usage }" title="是否有用量统计">
            用量
          </span>
        </div>

        <div class="mp-card__actions">
          <button class="ui-btn ui-btn--sm" :disabled="!!busyOf(row.id)" @click="syncRow(row)">
            <Icon
              name="refresh"
              :size="13"
              :class="{ 'mp-spin': busyOf(row.id) === 'sync' }"
            />
            同步模型
          </button>
          <button class="ui-btn ui-btn--sm" :disabled="!!busyOf(row.id)" @click="diagnoseRow(row)">
            <Icon name="activity" :size="13" />
            测试连接
          </button>
          <button
            v-if="row.caps.balance"
            class="ui-btn ui-btn--sm"
            :disabled="!!busyOf(row.id)"
            @click="balanceRow(row)"
          >
            <Icon name="wallet" :size="13" />
            余额
          </button>
          <button
            v-if="row.caps.usage"
            class="ui-btn ui-btn--sm"
            :disabled="!!busyOf(row.id)"
            @click="openUsage(row.id)"
          >
            <Icon name="log" :size="13" />
            用量
          </button>
          <button class="ui-btn ui-btn--sm ui-btn--ghost" :disabled="!!busyOf(row.id)" @click="openEdit(row.provider)">
            <Icon name="edit" :size="13" />
            编辑
          </button>
          <button
            class="ui-btn ui-btn--sm ui-btn--ghost"
            :disabled="!!busyOf(row.id) || row.isDefault"
            @click="setAsDefault(row)"
          >
            <Icon name="check" :size="13" />
            设为默认
          </button>
          <button
            v-if="!row.builtin"
            class="ui-btn ui-btn--sm ui-btn--ghost mp-danger"
            :disabled="!!busyOf(row.id)"
            @click="removeRow(row)"
          >
            <Icon name="trash" :size="13" />
            删除
          </button>
        </div>

        <div v-if="busyOf(row.id)" class="mp-busy">
          <span class="mp-spinner" /> {{ BUSY_LABEL[busyOf(row.id)] || '处理中…' }}
        </div>
        <div v-if="errOf(row.id)" class="mp-row-err">
          <Icon name="alert" :size="14" />
          <span>{{ errOf(row.id) }}</span>
        </div>

        <!-- 同步结果 -->
        <section v-if="catalogOf(row.id)" class="mp-panel">
          <header class="mp-panel__head">
            <span>模型目录 · {{ catalogOf(row.id)?.models.length }} 个</span>
            <span class="mp-faint">
              {{ fmtLatency(catalogOf(row.id)?.latency_ms) }} ·
              {{ fmtDateTime(catalogOf(row.id)?.fetched_at) || '刚刚' }}
            </span>
          </header>
          <ul v-if="catalogOf(row.id)?.models.length" class="mp-models">
            <li v-for="model in catalogOf(row.id)?.models ?? []" :key="model.id">
              <code>{{ model.id }}</code>
              <span v-if="model.name" class="mp-faint">{{ model.name }}</span>
              <span v-if="modelMetaItems(model).length" class="mp-meta">
                {{ modelMetaItems(model).join(' · ') }}
              </span>
            </li>
          </ul>
          <div v-else class="mp-empty mp-empty--inline">厂商没有返回模型。</div>
          <button class="ui-btn ui-btn--sm" @click="adoptCatalog(row)">采用为厂商模型列表</button>
        </section>

        <!-- 连接诊断 -->
        <section v-if="diagOf(row.id)" class="mp-panel">
          <header class="mp-panel__head">
            <span>连接诊断</span>
            <span class="mp-faint">
              {{ diagOf(row.id)?.models.ok && diagOf(row.id)?.balance.ok ? '全部通过' : '有失败项' }}
            </span>
          </header>
          <div v-for="probe in probeListOf(row.id)" :key="probe.key" class="mp-probe">
            <span class="mp-dot" :class="probe.ok ? 'is-ok' : 'is-bad'" />
            <span class="mp-probe__label">{{ probe.label }}</span>
            <span class="mp-faint">{{ fmtLatency(probe.latency_ms) }}</span>
            <span v-if="!probe.ok" class="mp-probe__err">{{ probe.error || '失败' }}</span>
          </div>
        </section>

        <!-- 余额 -->
        <section v-if="balanceOf(row.id)" class="mp-panel">
          <header class="mp-panel__head">
            <span>账户余额</span>
            <span class="mp-faint">
              {{ fmtLatency(balanceOf(row.id)?.latency_ms) }} ·
              {{ fmtDateTime(balanceOf(row.id)?.fetched_at) || '刚刚' }}
            </span>
          </header>
          <div v-if="balanceOf(row.id)?.available === false" class="mp-empty mp-empty--inline">
            厂商返回了账户信息，但当前没有可展示的余额。
          </div>
          <div v-else class="mp-table-wrap">
            <table class="mp-table mp-table--compact">
              <thead>
                <tr>
                  <th>币种</th>
                  <th class="num">总额</th>
                  <th class="num">赠送</th>
                  <th class="num">充值</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="entry in balanceOf(row.id)?.balances ?? []" :key="entry.currency">
                  <td>{{ entry.currency }}</td>
                  <td class="num">{{ fmtMoney(entry.totalBalance, entry.currency) }}</td>
                  <td class="num">{{ fmtMoney(entry.grantedBalance, entry.currency) }}</td>
                  <td class="num">{{ fmtMoney(entry.toppedUpBalance, entry.currency) }}</td>
                </tr>
                <tr v-if="!(balanceOf(row.id)?.balances ?? []).length">
                  <td colspan="4" class="mp-empty-cell">没有余额行</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </article>
    </div>

    <!-- ───── 用量弹窗 ───── -->
    <Teleport to="body">
      <div v-if="usageOpen" class="mp-modal" role="presentation" @click.self="usageOpen = false">
        <div class="mp-modal__box mp-modal__box--wide" role="dialog" aria-modal="true" aria-label="模型用量">
          <header class="mp-modal__head">
            <div>
              <h3 class="mp-modal__title">模型用量</h3>
              <p class="mp-modal__sub">
                {{ usageProviderId ? `厂商：${usageProviderId}` : '全部厂商' }}
                <span v-if="usage?.generated_at" class="mp-faint">
                  · 生成于 {{ fmtDateTime(usage.generated_at) }}
                </span>
                <span v-if="usage" class="mp-faint"> · 会话 {{ fmtInt(usage.sessions) }} 个</span>
              </p>
            </div>
            <button
              class="ui-btn ui-btn--sm ui-btn--ghost ui-btn--icon"
              aria-label="关闭用量"
              @click="usageOpen = false"
            >
              <Icon name="close" :size="15" />
            </button>
          </header>

          <div class="mp-modal__body">
            <div class="mp-tabs">
              <button
                v-for="scope in AGENT_USAGE_SCOPES"
                :key="scope"
                class="mp-tab"
                :class="{ active: usageScope === scope }"
                @click="pickUsageScope(scope)"
              >
                {{ usageScopeLabel(scope) }}
              </button>
              <label v-if="usageProviderId" class="mp-check">
                <input v-model="usageOnlyMine" type="checkbox" />
                只看该厂商
              </label>
              <button class="ui-btn ui-btn--sm ui-btn--ghost" :disabled="usageLoading" @click="loadUsage">
                <Icon name="refresh" :size="13" :class="{ 'mp-spin': usageLoading }" />
                刷新
              </button>
            </div>

            <div v-if="usageError" class="mp-banner mp-banner--bad">
              <Icon name="alert" :size="15" />
              <div class="mp-banner__body">{{ usageError }}</div>
              <button class="ui-btn ui-btn--sm" :disabled="usageLoading" @click="loadUsage">重试</button>
            </div>

            <div v-if="usageLoading" class="mp-loading"><span class="mp-spinner" /> 正在读取用量…</div>

            <template v-else-if="usage">
              <div class="mp-totals">
                <div v-for="item in usageTotalItems" :key="item.label" class="mp-total">
                  <span class="mp-total__k">{{ item.label }}</span>
                  <span class="mp-total__v">{{ item.value }}</span>
                </div>
              </div>

              <div class="mp-table-wrap">
                <table class="mp-table">
                  <thead>
                    <tr>
                      <th>厂商</th>
                      <th>模型</th>
                      <th class="num">调用</th>
                      <th class="num">输入</th>
                      <th class="num">输出</th>
                      <th class="num">缓存读</th>
                      <th class="num">缓存写</th>
                      <th class="num">推理</th>
                      <th class="num">总计</th>
                      <th>最后调用</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="line in usageRows" :key="`${line.provider}:${line.model}`">
                      <td><code>{{ line.provider }}</code></td>
                      <td>{{ line.model }}</td>
                      <td class="num">{{ fmtInt(line.calls) }}</td>
                      <td class="num">{{ fmtInt(line.input_tokens) }}</td>
                      <td class="num">{{ fmtInt(line.output_tokens) }}</td>
                      <td class="num">{{ fmtInt(line.cache_read_tokens) }}</td>
                      <td class="num">{{ fmtInt(line.cache_write_tokens) }}</td>
                      <td class="num">{{ fmtInt(line.reasoning_tokens) }}</td>
                      <td class="num">{{ fmtInt(line.total_tokens) }}</td>
                      <td>{{ fmtDateTime(line.last_at) || '—' }}</td>
                    </tr>
                    <tr v-if="!usageRows.length">
                      <td colspan="10" class="mp-empty-cell">
                        {{ usageOnlyMine ? '该厂商还没有用量记录' : '还没有用量记录' }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </div>

          <footer class="mp-modal__foot">
            <span class="mp-faint">
              用量由运行时按调用累计，只读；不含 API Key、不含提示词正文。
            </span>
            <button class="ui-btn ui-btn--sm" @click="usageOpen = false">关闭</button>
          </footer>
        </div>
      </div>
    </Teleport>

    <!-- ───── 添加 / 编辑厂商 ───── -->
    <Teleport to="body">
      <div v-if="dialogOpen" class="mp-modal" role="presentation" @click.self="closeDialog">
        <div class="mp-modal__box mp-modal__box--wide" role="dialog" aria-modal="true" aria-label="编辑厂商">
          <header class="mp-modal__head">
            <div>
              <h3 class="mp-modal__title">
                {{ form.mode === 'create' ? '添加厂商' : `编辑：${form.displayName || form.id}` }}
              </h3>
              <p class="mp-modal__sub">
                仅通过 API Key 接入；Key 只提交给本机后端，保存后不再回显。
              </p>
            </div>
            <button
              class="ui-btn ui-btn--sm ui-btn--ghost ui-btn--icon"
              aria-label="关闭"
              @click="closeDialog"
            >
              <Icon name="close" :size="15" />
            </button>
          </header>

          <div class="mp-modal__body">
            <div v-if="dialogError" class="mp-banner mp-banner--bad">
              <Icon name="alert" :size="15" />
              <div class="mp-banner__body">{{ dialogError }}</div>
            </div>

            <div class="mp-form">
              <label class="mp-field">
                <span class="mp-label">厂商</span>
                <select
                  v-model="form.vendor"
                  class="ui-select"
                  :disabled="form.builtin"
                  @change="onVendorChange"
                >
                  <option v-for="preset in VENDOR_PRESETS" :key="preset.key" :value="preset.key">
                    {{ preset.label }}
                  </option>
                </select>
                <span class="mp-hint">{{ vendorPreset(form.vendor).hint }}</span>
              </label>

              <label class="mp-field">
                <span class="mp-label">provider id</span>
                <input
                  v-model="form.id"
                  class="ui-input"
                  :disabled="form.mode === 'edit'"
                  spellcheck="false"
                  placeholder="小写字母开头，如 deepseek-api"
                />
                <span class="mp-hint">保存后不可改名（id 是配置主键）</span>
              </label>

              <label class="mp-field">
                <span class="mp-label">显示名</span>
                <input
                  v-model="form.displayName"
                  class="ui-input"
                  maxlength="64"
                  placeholder="如 DeepSeek API"
                />
                <span class="mp-hint">显示在设置页与 AI 控制台</span>
              </label>

              <label class="mp-field">
                <span class="mp-label">baseURL</span>
                <input
                  v-model="form.baseURL"
                  class="ui-input"
                  :disabled="form.builtin"
                  spellcheck="false"
                  placeholder="https://api.example.com/v1"
                />
                <span class="mp-hint">
                  {{ form.builtin ? '内置厂商的端点由后端固定' : '不带凭据 / 查询串' }}
                </span>
              </label>

              <label class="mp-field">
                <span class="mp-label">协议</span>
                <select v-model="form.api" class="ui-select" :disabled="form.builtin">
                  <option v-for="api in apiOptions" :key="api" :value="api">
                    {{ apiLabel(api) }}
                  </option>
                </select>
                <span class="mp-hint">厂商预设会自动选好，特殊网关可改</span>
              </label>

              <label class="mp-field">
                <span class="mp-label">Key 环境变量</span>
                <input
                  v-model="form.apiKeyEnv"
                  class="ui-input"
                  spellcheck="false"
                  placeholder="DEEPSEEK_API_KEY"
                />
                <span class="mp-hint">留空由后端推导；也可以只从环境变量读 key</span>
              </label>

              <label class="mp-field mp-field--full">
                <span class="mp-label">API Key</span>
                <input
                  v-model="form.apiKey"
                  class="ui-input"
                  type="password"
                  autocomplete="new-password"
                  spellcheck="false"
                  :placeholder="form.hasKey ? '已配置，留空不修改' : '粘贴 API Key（保存后不回显）'"
                />
                <span class="mp-hint">
                  {{
                    form.hasKey
                      ? '已配置：留空表示保持不变；填写新值会覆盖旧值。'
                      : '尚未配置：可以先保存，但运行时无法路由到该厂商。'
                  }}
                  Key 不写入浏览器存储，也不进入错误文案。
                </span>
              </label>
            </div>

            <section class="mp-editor">
              <div class="mp-editor__head">
                <div>
                  <div class="mp-kicker">模型列表（{{ form.models.length }}）</div>
                  <p class="mp-hint">
                    同步厂商目录后「采用」可自动填充；也可手动写模型 id。上下文窗口用于运行时预算。
                  </p>
                </div>
                <div class="mp-editor__actions">
                  <button
                    class="ui-btn ui-btn--sm"
                    :disabled="dialogSyncing || form.mode === 'create'"
                    @click="syncInDialog"
                  >
                    <Icon
                      name="refresh"
                      :size="13"
                      :class="{ 'mp-spin': dialogSyncing }"
                    />
                    同步模型目录
                  </button>
                  <button class="ui-btn ui-btn--sm" :disabled="!dialogCatalog" @click="adoptCatalogIntoForm">
                    采用为厂商模型列表
                  </button>
                  <button class="ui-btn ui-btn--sm" @click="addModelRow">
                    <Icon name="plus" :size="13" /> 添加模型
                  </button>
                </div>
              </div>

              <div v-if="form.mode === 'create'" class="mp-hint mp-hint--block">
                新建的厂商还没有保存，后端无法用它的 key 拉目录 —— 先保存，再点「同步模型目录」。
              </div>

              <div v-if="dialogCatalog" class="mp-panel">
                <header class="mp-panel__head">
                  <span>同步结果 · {{ dialogCatalog.models.length }} 个模型</span>
                  <span class="mp-faint">
                    {{ fmtLatency(dialogCatalog.latency_ms) }} ·
                    {{ fmtDateTime(dialogCatalog.fetched_at) || '刚刚' }}
                  </span>
                </header>
                <ul class="mp-models">
                  <li v-for="model in dialogCatalog.models" :key="model.id">
                    <code>{{ model.id }}</code>
                    <span v-if="model.name" class="mp-faint">{{ model.name }}</span>
                    <span v-if="modelMetaItems(model).length" class="mp-meta">
                      {{ modelMetaItems(model).join(' · ') }}
                    </span>
                  </li>
                </ul>
              </div>

              <div v-if="!form.models.length" class="mp-empty mp-empty--inline">
                还没有模型：同步厂商目录，或点「添加模型」手动填写。
              </div>
              <div v-else class="mp-model-list">
                <div v-for="(model, index) in form.models" :key="index" class="mp-model-row">
                  <input
                    v-model="model.id"
                    class="ui-input ui-input--sm"
                    placeholder="模型 id（如 deepseek-chat）"
                    spellcheck="false"
                  />
                  <input v-model="model.name" class="ui-input ui-input--sm" placeholder="显示名（可选）" />
                  <input
                    v-model="model.contextWindow"
                    class="ui-input ui-input--sm"
                    inputmode="numeric"
                    placeholder="上下文窗口"
                  />
                  <button
                    class="ui-btn ui-btn--sm ui-btn--ghost mp-danger"
                    title="移除模型"
                    aria-label="移除模型"
                    @click="removeModelRow(index)"
                  >
                    <Icon name="close" :size="13" />
                  </button>
                  <div v-if="formModelMeta(model.id)" class="mp-model-row__meta">
                    {{ formModelMeta(model.id) }}
                  </div>
                </div>
              </div>
            </section>

            <label class="mp-check mp-check--block">
              <input v-model="form.restart" type="checkbox" />
              保存后重启运行时（不勾选则新配置需要重启才生效）
            </label>
          </div>

          <footer class="mp-modal__foot">
            <span class="mp-faint">
              保存会整体重写 provider 列表：当前所有厂商都会提交，留空的 Key 保持原值。
            </span>
            <div class="mp-modal__btns">
              <button class="ui-btn ui-btn--sm" :disabled="dialogSaving" @click="closeDialog">取消</button>
              <button
                class="ui-btn ui-btn--sm ui-btn--primary"
                :disabled="dialogSaving"
                @click="submitDialog"
              >
                <Icon v-if="dialogSaving" name="refresh" :size="13" class="mp-spin" />
                {{ dialogSaving ? '保存中…' : '保存厂商' }}
              </button>
            </div>
          </footer>
        </div>
      </div>
    </Teleport>
  </div>
</template>
