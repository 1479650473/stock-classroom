<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from '@/components/Icon.vue'
import EmptyState from '@/components/EmptyState.vue'
import Skeleton from '@/components/Skeleton.vue'
import SectionCard from '@/components/ui/SectionCard.vue'
import { useToastStore } from '@/stores/toast'
// 审批卡片（并行实现）：卡片内部自己 POST 人工作答，成功后 emit `submitted`；
// 这里只负责"待你决定"置顶区的数据联动（答复后从待决里移除）。
import CompanyApprovalCard from './CompanyApprovalCard.vue'
import AgentOps from '@/views/AgentOps.vue'
import AgentTools from '@/views/v6/AgentTools.vue'
import {
  AGENT_MODEL_APIS,
  fetchSupervisorAttachmentBlob,
  getAgentModels,
  getCompanyAlerts,
  getCompanyReplies,
  getFirstRunStatus,
  getRuntimeHealth,
  getRuntimeStatus,
  getSchedulerStatus,
  getSupervisorMessages,
  getSupervisorState,
  getSupervisorTimeline,
  getWatchdogStatus,
  interruptSupervisor,
  listCompanyHumanReplies,
  openSupervisorStream,
  saveAgentModels,
  sendSupervisorMessage,
  startRuntime,
  stopRuntime,
  supervisorAttachmentRefs,
  testAgentModel,
  uploadSupervisorAttachment,
  writeErrorDetails,
} from '@/api/company'
import type {
  AgentModelApi,
  AgentModelEntry,
  AgentModelProvider,
  AgentModelProviderInput,
  AgentModelsConfig,
  AgentModelsDefault,
  AgentModelTestResult,
  CompanyAlertList,
  CompanyHumanReply,
  CompanyReply,
  FirstRunStatus,
  RuntimeHealth,
  RuntimeStatus,
  SchedulerStatus,
  SupervisorAttachmentKind,
  SupervisorAttachmentRef,
  SupervisorMessage,
  SupervisorMessages,
  SupervisorState,
  SupervisorStatus,
  SupervisorStreamEvent,
  SupervisorTimelinePage,
  WatchdogStatus,
} from '@/api/company'
import {
  AI_SECTION_IDS,
  SCHEDULE_STATUS_LABEL,
  errCode,
  errHttp,
  errLabel,
  errText,
  fmtBytes,
  fmtLocalTime,
  fmtRelTime,
  fmtTime,
  isSupervisorHumanMessage,
  modelApiHint,
  modelApiLabel,
  modelCredentialLabel,
  modelTestEntryId,
  replyKindLabel,
  replyRoleLabel,
  replyRoleTone,
  replySourceLabel,
  replySourceTone,
  supervisorSourceLabel,
  watchdogActionLabel,
  watchdogActionTone,
  type AiSection,
  type Tone,
} from './shared'
import {
  prettySupervisorToolJson,
  supervisorToolDuration,
  supervisorToolMeta,
  supervisorToolResult,
  supervisorToolSummary,
  type SupervisorToolMeta,
} from './supervisor-tools'

/**
 * 「与主管对话」—— 公司 AI 的**对话优先主界面**（P13，2026-11 布局重做）。
 *
 * 设计原则
 * 1. AI 是软件的**实际控制者**；**主管 Agent 是公司 AI 的负责人**：用户直接和主管
 *    了解公司状态、安排/调整工作、追问决策；复杂任务由主管分派给各部门 Agent。
 * 2. 对话是**本页原生实现**：不嵌入任何外部前端页面（无 iframe），也不依赖 DSH 前端。
 * 3. **对话优先**：聊天占满可用高度（`.cq-ai` 100% 高，消息区 flex:1 + 内部滚动，
 *    输入区固定底部），页面不再是一串长区块；公司需人决定的事**以卡片内联进对话**。
 * 4. 控制面（运行状态 / 模型接入 / 决策监督 / 自动化控制 / 工具能力）默认收起，
 *    从聊天头部「控制台」打开**右侧抽屉**，原有组件与操作全部保留。
 *
 * 结构（自上而下）
 * | 区块 | 回答的问题 | 数据来源 |
 * | --- | --- | --- |
 * | 紧凑头部 | 当前会话/主管状态 + 操作（停止/刷新/导出/会话信息/跟随/通知/控制台） | supervisor state |
 * | 待你决定（置顶，默认 3 条） | 哪些待决等我授权/审批，就地回复 | `/api/company/replies?kind=attention` + `/replies/human` |
 * | 与主管对话（占满剩余高度） | 主管在做什么、我能让它做什么 | `/api/agent_runtime/supervisor/{state,timeline,messages,stream}` |
 * | 控制台抽屉（默认收起） | 运行时/模型/决策全量/自动化/工具 | 见下表 |
 *
 * 抽屉分区（`CONSOLE_SECTIONS`）
 * | 区块 | 数据来源 |
 * | --- | --- |
 * | 运行状态 | `/api/agent_runtime/{status,health,watchdog}` |
 * | 模型接入 | `/api/agent_runtime/models`（GET/PUT/test） |
 * | 决策与工单（全量，含已答复） | `/api/company/replies?kind=attention` + `/replies/human` |
 * | 自动化控制 | `/api/company/{scheduler,alerts,first-run}` |
 * | 工具能力 | AgentOps / AgentTools（识屏驱动券商） |
 *
 * 深链 `?tab=chat&sub=chat|models|decisions|automation|tools` 只做**锚点定位**
 * （由 `Company.vue` 负责 URL 归一）：`chat` 是默认值（关抽屉回聊天），
 * 旧 `runtime` 归一为 chat；其余四个 → **打开控制台抽屉 + 展开对应折叠区 + 滚到锚点**。
 *
 * 对话传输（P10，2026-11）：
 * 1. 首屏 `GET /supervisor/timeline?limit=100` 取**最新 100 条**（tail），工具/回合/思考
 *    与消息一次取齐；「加载更早」用 `before=<当前最早 seq>` 向前翻页（`has_more` 判断），
 *    前端最多保留 2000 条。后端未部署 timeline（404）时自动降级到 messages（只有消息）。
 * 2. 实时用 `GET /supervisor/stream?after=<最大 seq>`：**fetch(ReadableStream) 优先**，
 *    直接带 `X-Company-Channel: desktop`，不再先发一条注定 400 的 EventSource 首连。
 * 3. 断线由视图退避重连，并用 `timeline?after=<最大 seq>` 最多补 10 页校准；
 *    **聊天没有任何轮询**（只有运行时进程状态是 20s 一次的独立探测）。
 * 4. 真人 vs 系统：user 消息 `human === false` 是系统 relay/notice，收进可折叠
 *    「系统通知」；`human` 缺省按真人。流式 message 事件同样按 human 分流。
 * 5. 工具/回合在流式与历史共用同一套渲染（🔧 工具行、轻分隔「第 N 轮」）；assistant
 *    的 reasoning 放折叠「思考」，interrupted 标「已中断」。
 * 6. 消息正文**纯文本**渲染（`white-space: pre-wrap`），不用 v-html。
 * 7. 工具行只显示「图标 + 中文标签 + 人话摘要 + 状态」；原始 arguments/output 收进展开详情
 *    （工具名/参数/结果的映射集中在 `supervisor-tools.ts`，历史 timeline 与 SSE 共用）。
 * 8. 会话操作（2026-11）：消息 hover「复制 / 重发」；头部工具栏「刷新 / 导出 / 会话信息 /
 *    跟随 / 系统通知」；输入区上方快捷指令；「↓ 新消息」只在没跟随时出现。
 *    导出、复制、重发、会话信息全部纯前端：不发新请求、不含附件字节/base64。
 *
 * 审批内联（P13）：
 * 1. 「待你决定」是一份**派生数据**：`attention` 减去 `humanReplies` 里已有答复的（`pendingCount`
 *    同源），没有第二套请求；抽屉里的「决策与工单」用同一份 `attention` 看全量（含已答复）。
 * 2. 卡片是 `CompanyApprovalCard`（`compact`），**自己 POST** `postCompanyHumanReply`，
 *    成功后 `emit('submitted')`；本页只把结果合成为一条人工作答塞进 `humanReplies`
 *    （`reply_to` 指向原回复），于是置顶区立即移除、抽屉同步变「已答复」。
 * 3. 提交后保留一条「已答复：…」提示（最多 3 条），让"刚答复过什么"在对话里留痕。
 *
 * 附件（P11，2026-11）：
 * 1. 入口三个：输入区「附件」按钮（`<input type=file multiple>`）、**粘贴**（剪贴板 image/*）、
 *    **拖拽**到输入区；最多 20 个/条，单文件 10 MiB（前端软上限，后端 413 为权威）。
 * 2. 上传：FileReader.readAsDataURL → 去掉 `data:` 前缀 → `uploadSupervisorAttachment()`；
 *    成功后拿到 `{attachmentId,...}` ref。**消息 body 只带 ref，不带 base64**。
 * 3. 失败保留 chip（可重试/删除），上传中则发送按钮禁用（`supervisorCanSend`）。
 * 4. 历史/流式消息的附件同源渲染：图片走 `fetchSupervisorAttachmentBlob()` → objectURL
 *    缩略图（点开大图遮罩），文件走 fetch → `<a download>`。**禁止 `<img src=3082...>`**：
 *    附件端点要求桌面通道头，标签直连带不了头。
 * 5. objectURL 生命周期：待发 chip 的预览在移除/卸载时 revoke；已落库附件的字节缓存按
 *    `kind:attachmentId` 复用，重试/卸载时 revoke。
 *
 * 安全：模型 API Key 只进 password 输入框与 PUT body —— 不回显、不 console.log、
 * 不进错误文案；主管消息正文/附件内容也不写 console。列表里的 `hasKey` 只表示"可用"。
 */
const props = defineProps<{ sub?: AiSection }>()

const emit = defineEmits<{ go: [tab: string]; changed: [] }>()

const toast = useToastStore()

const MODELS_TEXT_PLACEHOLDER =
  '每行一个：id[,contextWindow]\ndeepseek-chat,128000\ndeepseek-reasoner,128000'

// ───────────────────────── 区块锚点（深链定位 → 控制台抽屉） ─────────────────────────

/**
 * 抽屉里的分区顺序：头部导航、深链定位共用这一份定义。
 *
 * 「运行状态」在抽屉里另给一个 DOM id —— `AI_SECTION_IDS.runtime` 指向聊天区
 * （旧深链 `?sub=runtime` 仍归一为 `chat`），其余四块沿用 shared.ts 的锚点 id。
 */
const CONSOLE_RUNTIME_ID = 'cq-ai-console-runtime'
const CONSOLE_SECTIONS: { key: AiSection; label: string }[] = [
  { key: 'runtime', label: '运行状态' },
  { key: 'models', label: '模型接入' },
  { key: 'decisions', label: '决策与工单' },
  { key: 'automation', label: '自动化' },
  { key: 'tools', label: '工具能力' },
]

const focusKey = ref<AiSection | ''>('')
const toolsRef = ref<HTMLDetailsElement | null>(null)
const toolsOpen = ref(false)
const agentToolsRef = ref<HTMLDetailsElement | null>(null)
const agentToolsOpen = ref(false)
let focusTimer: number | undefined

// 配置/监督区块的折叠状态：现在都在抽屉里。决策默认展开（每天要看），模型与自动化
// 默认收起（低频配置，避免一打开抽屉就是一屏表单）。
const modelsCollapsed = ref(true)
const decisionsCollapsed = ref(false)
const automationCollapsed = ref(true)

function onToolsToggle(e: Event) {
  toolsOpen.value = (e.target as HTMLDetailsElement).open
}

function onAgentToolsToggle(e: Event) {
  agentToolsOpen.value = (e.target as HTMLDetailsElement).open
}

// ── 控制台抽屉：默认收起，聊天占满主界面 ────────────────────────────────

const consoleOpen = ref(false)
const consoleBodyRef = ref<HTMLElement | null>(null)
const consolePanelRef = ref<HTMLElement | null>(null)
const consoleBtnRef = ref<HTMLButtonElement | null>(null)
let consolePrevOverflow = ''
let consoleLocked = false

function consoleAnchorId(section: AiSection): string {
  return section === 'runtime' ? CONSOLE_RUNTIME_ID : AI_SECTION_IDS[section]
}

/** 抽屉内滚动到某个分区（只做视图定位：不改 URL、不关抽屉），并高亮 2.4s */
function scrollConsoleTo(section: AiSection) {
  const el = document.getElementById(consoleAnchorId(section))
  if (!el) return
  const scroller = consoleBodyRef.value
  if (scroller && scroller.contains(el)) {
    const top =
      el.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop
    scroller.scrollTo({ top: Math.max(0, top - 8), behavior: 'smooth' })
  } else {
    el.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
  focusKey.value = section
  if (focusTimer) window.clearTimeout(focusTimer)
  focusTimer = window.setTimeout(() => {
    focusKey.value = ''
  }, 2400)
}

/** 打开抽屉；给出 section 时顺带滚到那一块（头部导航 / 深链都走这里） */
function openConsole(section?: AiSection) {
  consoleOpen.value = true
  if (section) void nextTick(() => scrollConsoleTo(section))
}

function closeConsole() {
  consoleOpen.value = false
}

function toggleConsole() {
  if (consoleOpen.value) closeConsole()
  else openConsole()
}

/** Esc：只关抽屉（监听在抽屉根节点上，不劫持页面其它 Esc） */
function onConsoleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && consoleOpen.value) {
    e.stopPropagation()
    closeConsole()
  }
}

/** 抽屉打开时锁住页面滚动（关掉即恢复原值），避免背后页面跟着滚 */
function lockConsoleScroll(lock: boolean) {
  if (lock === consoleLocked) return
  consoleLocked = lock
  if (lock) {
    consolePrevOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  } else {
    document.body.style.overflow = consolePrevOverflow
  }
}

watch(consoleOpen, (open) => {
  lockConsoleScroll(open)
  void nextTick(() => {
    if (open) consolePanelRef.value?.focus()
    else consoleBtnRef.value?.focus()
  })
})

/**
 * 深链定位：`chat` 是主界面，其余区块**打开控制台抽屉并滚到锚点**。
 *
 * - `chat`（含旧 `runtime`）：关掉抽屉、回到聊天（不强制滚动，避免进门被拉一下）；
 * - `models|decisions|automation`：打开抽屉 + 展开对应折叠区 + 滚到锚点；
 * - `tools`：打开抽屉 + 展开底部 `<details>` + 滚到锚点；
 * - 高亮 2.4s；`chat` 不做金色高亮（否则每次进 AI tab 都会闪一下）。
 */
function focusSection(target: AiSection | undefined) {
  if (!target) return
  const section: AiSection = target === 'runtime' ? 'chat' : target
  if (section === 'chat') {
    if (consoleOpen.value) closeConsole()
    focusKey.value = ''
    if (focusTimer) window.clearTimeout(focusTimer)
    void nextTick(() => {
      document
        .getElementById(AI_SECTION_IDS.chat)
        ?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    })
    return
  }
  // 先把折叠区展开；抽屉在 consoleOpen 置位后的 nextTick 才渲染出锚点，再去滚
  if (section === 'models') modelsCollapsed.value = false
  if (section === 'decisions') decisionsCollapsed.value = false
  if (section === 'automation') automationCollapsed.value = false
  consoleOpen.value = true
  void nextTick(() => {
    if (section === 'tools' && toolsRef.value) toolsRef.value.open = true
    scrollConsoleTo(section)
  })
}

watch(() => props.sub, (next) => focusSection(next), { immediate: true })

// ───────────────────────── 1. 与主管对话（主交互） ─────────────────────────

/** 文本上限（与后端 `strip` 后 1–4000 字对齐；前端只做提示与拦截） */
const SUPERVISOR_MAX_CHARS = 4000
/** timeline 每次分页条数：首屏 100（最新），「加载更早」/断线补拉同用（后端夹 1..200） */
const SUPERVISOR_TIMELINE_PAGE = 100
/** 后端未部署 timeline 时，messages 兼容分页的条数（旧接口 1..200） */
const SUPERVISOR_LEGACY_PAGE = 200
/** 兼容路径首屏最多翻几页（5 × 200 = 1000 条；更早的按需补） */
const SUPERVISOR_LEGACY_HISTORY_PAGES = 5
/** 兼容路径首屏窗口（seq 近似连续时从 last_seq - 窗口开始，取"近期"而不是从头） */
const SUPERVISOR_LEGACY_HISTORY_WINDOW =
  SUPERVISOR_LEGACY_PAGE * SUPERVISOR_LEGACY_HISTORY_PAGES
/** 前端缓存上限（消息 + 工具 + 回合总共最多 2000 条，超出停止加载更早） */
const SUPERVISOR_MAX_KEEP = 2000
/** 断线补拉最多翻 10 页（timeline after 游标） */
const SUPERVISOR_CATCHUP_PAGES = 10
/** SSE 连续失败多少次后停止自动重连，改为「重试连接」按钮 */
const SUPERVISOR_STREAM_RETRIES = 3

/**
 * 输入区上方的快捷指令（点击只回填输入框、聚焦，不自动发送）。
 *
 * 五条覆盖主管最常被问的四类事实（在做什么 / 等人决定 / 风险 / 在跑工单）
 * 加一条账户暴露；文案保持口语，用户改两个字就能发。
 */
const SUPERVISOR_PROMPTS = [
  '公司现在在做什么？',
  '有哪些事需要我决定？',
  '今天有哪些风险？',
  '最近在跑哪些工单？',
  '查看账户与暴露',
] as const

/** 单条消息最多带几个附件（与后端 `SUPERVISOR_ATTACHMENT_REFS_MAX` = 20 对齐） */
const SUPERVISOR_ATTACHMENT_MAX = 20
/**
 * 单个附件大小上限（前端软上限）。
 *
 * 后端上传按整个 JSON body 限 25 MiB，base64 会膨胀约 4/3：16 MiB 原文 ≈ 21.3 MiB，
 * 留出 JSON 余量；真正的权威判断仍是后端 413 `company_payload_too_large`。
 */
const SUPERVISOR_ATTACHMENT_MAX_BYTES = 16 * 1024 * 1024
/**
 * 后端只接受这四种图片 MIME（`SUPERVISOR_IMAGE_MEDIA_TYPES`）。
 *
 * 其它 `image/*`（svg/heic/bmp/avif…）一律按**文件**上传，避免 400 `invalid_media_type`。
 */
const SUPERVISOR_IMAGE_MEDIA_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif']
/**
 * 文件选择框的 accept：图片 + 常见文档。
 *
 * 只是给选择器一个默认过滤（拖拽/粘贴不受它限制，仍可传任意文件）。
 */
const SUPERVISOR_ATTACHMENT_ACCEPT =
  'image/png,image/jpeg,image/webp,image/gif,.pdf,.txt,.md,.csv,.json,.log,.xlsx,.xls,.doc,.docx,.zip'
/** 后端 400 的 `details.reason`（机器码）→ 可读原因；未收录的原样显示 */
const SUPERVISOR_ATTACHMENT_REASON_LABEL: Record<string, string> = {
  invalid_kind: '附件类型不合法（只支持 image / file）',
  invalid_data: '内容为空或不是合法 base64',
  invalid_media_type: '图片格式不支持（仅 png / jpeg / webp / gif）',
  invalid_name: '文件名过长或不合法',
  invalid_attachment: '后端判定附件不合法（格式 / 大小 / 类型）',
  invalid_payload: '请求体不是合法 JSON',
  invalid_attachment_id: '附件 id 格式不合法',
  too_many_attachments: '附件数量超过上限',
}

/** 本地乐观消息：`local` 表示还没被服务端回显；`baselineSeq` 用于配对回显 */
interface ChatMessage extends SupervisorMessage {
  local?: 'pending' | 'sent'
  baselineSeq?: number
}

/** 工具活动行（历史 timeline / 流式 tool_call 共用；tool_result 合并进来） */
interface ToolActivity {
  id: string
  /** 事件 seq；缺失时用"当前最大消息 seq + 小数"参与时间线排序 */
  seq: number
  turn: number | null
  name: string
  argsFull: string
  outputFull: string
  isError: boolean
  done: boolean
  startedAt: string
  /** 后端 call_id（timeline 有；流事件旧版可能没有） */
  callId?: string
  /** seq 是前端补的（事件没带 seq）：只用于排序，不参与补拉游标 */
  liveNoSeq?: boolean
  /**
   * 本行由**实时 SSE** 建立（历史 timeline 行为 false/缺省）。
   *
   * 只有实时行的 startedAt 是"工具真的开始跑"的时刻，耗时才有意义；
   * 历史行的 startedAt 是页面加载时刻，不能拿来算耗时。
   */
  live?: boolean
  /** 实时行收到 tool_result 的时刻（ISO；只用于耗时展示，<=120s 才显示） */
  finishedAt?: string
}

/** 尚未落库的助手气泡（正文 + 思考 + 流式状态） */
interface SupervisorStreamBubble {
  attemptId: string
  turn: number | null
  step: number | null
  text: string
  reasoning: string
  active: boolean
  ended: 'committed' | 'abandoned' | ''
  baselineSeq: number
  deltaCount: number
  startedAt: string
}

/** 流连接阶段：idle/connecting 首连；open 已连；reconnecting 自动重试；failed 要手动重试 */
type SupervisorStreamPhase = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'failed'

/** 待发附件的上传状态：queued 排队 / uploading 上传中 / ready 可发送 / error 可重试 */
type SupervisorAttachmentStatus = 'queued' | 'uploading' | 'ready' | 'error'

/**
 * 待发附件（本地草稿，仅在输入区出现；不是消息）。
 *
 * `previewUrl` 是**本地** objectURL（图片缩略图，不进网络）；`ref` 是上传成功后后端返回的
 * 引用，发送消息时只带它（不含 base64）。`file` 保留用于失败重试。
 */
interface SupervisorAttachmentDraft {
  /** 本地唯一 id（`att-<n>`；不用文件名，重名文件也能区分） */
  id: string
  kind: SupervisorAttachmentKind
  name: string
  mediaType: string
  bytes: number
  status: SupervisorAttachmentStatus
  /** 本地图片预览 objectURL（仅 kind=image）；移除/卸载时 revoke */
  previewUrl: string
  /** 上传成功后的后端引用（只有 ready 才有） */
  ref?: SupervisorAttachmentRef
  /** 失败原因（可读文案，不泄漏请求内容） */
  error: string
  /** 原文件（失败重试 / 重新读取 base64 用） */
  file: File
  /** 上传尝试次数（排障与重试判断） */
  attempts: number
}

/** 已落库附件的字节缓存（按 `kind:attachmentId` 去重；objectURL 由视图负责 revoke） */
interface SupervisorAttachmentBlob {
  status: 'loading' | 'ready' | 'error'
  /** objectURL（仅 ready） */
  url: string
  /** 响应 Content-Type（blob.type） */
  mediaType: string
  /** 失败原因（可读） */
  error: string
  /** 原始 Blob（下载时复用，不再重复请求） */
  blob?: Blob
}

/** 渲染用时间线条目（消息 / 工具 / 回合 / 流式气泡） */
interface SupervisorTimelineItem {
  kind: 'message' | 'tool' | 'turn' | 'stream'
  key: string
  order: number
  turn: number | null
  /** 仅 kind=turn：start=正常回合开始；end=只有结束事件时显示「第 N 轮 · 结束」 */
  turnAction?: 'start' | 'end'
  message?: ChatMessage
  activity?: ToolActivity
}

/** 历史 timeline 里的 turn 边界（渲染成「第 N 轮」轻分隔） */
interface SupervisorTurnEvent {
  seq: number
  turn: number
  action: 'start' | 'end'
}

/** API timeline 条目在视图里的归一形态（字段已收敛，渲染层不再判 unknown） */
interface TimelineRow {
  seq: number
  type: 'message' | 'tool_call' | 'tool_result' | 'turn'
  at: string
  turn: number | null
  role: 'user' | 'assistant' | ''
  text: string
  reasoning: string
  /** true=真人；false=系统 relay/notice；null=旧后端缺省（按真人） */
  human: boolean | null
  source: string
  kind: string
  interrupted: boolean
  name: string
  argsText: string
  outputText: string
  isError: boolean
  callId: string
  action: string
  /** message 行的附件（已归一为扁平 ref；其它类型恒为空数组） */
  attachments: SupervisorAttachmentRef[]
}

const supervisorMessages = ref<ChatMessage[]>([])
const supervisorNextAfter = ref(0)
const supervisorState = ref<SupervisorState | null>(null)
const supervisorStatus = ref<SupervisorStatus>('unknown')
const supervisorLoading = ref(true)
const supervisorSending = ref(false)
const supervisorStarting = ref(false)
const supervisorDown = ref(false)
const supervisorLoadError = ref('')
const supervisorSendError = ref('')
const supervisorDraft = ref('')
const supervisorUnread = ref(0)
const supervisorAtBottom = ref(true)
/** 「跟随」开关（默认开）：开启时新消息自动滚到底；关闭后只累计未读，等用户点「跳到最新」 */
const supervisorFollow = ref(true)
/** 会话信息面板（头部「会话信息」按钮切换；面板内联在聊天卡片里，不用会被卡片 overflow 裁掉的浮层） */
const supervisorInfoOpen = ref(false)
/** 系统通知：默认隐藏，由头部「通知」开关切换显示（显示后内部仍是可折叠的 `<details>`） */
const supervisorNoticesVisible = ref(false)
const supervisorNoticesOpen = ref(true)
const supervisorMessagesRef = ref<HTMLElement | null>(null)
const supervisorInputRef = ref<HTMLTextAreaElement | null>(null)

/** 历史分页：是否还有更早（timeline.has_more；兼容路径用 startAfter 推断） */
const supervisorHasOlder = ref(false)
const supervisorOlderLoading = ref(false)
/** timeline 端点是否可用；404 一次后本页生命周期内降级到 messages（旧后端） */
const supervisorTimelineAvailable = ref(true)

/** 历史 + 流式共用的工具行 / 回合边界（同一套渲染） */
const supervisorActivities = ref<ToolActivity[]>([])
const supervisorTurnEvents = ref<SupervisorTurnEvent[]>([])
const supervisorStream = ref<SupervisorStreamBubble | null>(null)
const supervisorCurrentTurn = ref<number | null>(null)
const supervisorStreamPhase = ref<SupervisorStreamPhase>('idle')
const supervisorStreamAttempts = ref(0)
const supervisorStreamError = ref('')
const supervisorInterrupting = ref(false)

/** 待发附件（输入区 chips；最多 SUPERVISOR_ATTACHMENT_MAX 个） */
const supervisorAttachments = ref<SupervisorAttachmentDraft[]>([])
const supervisorFileInputRef = ref<HTMLInputElement | null>(null)
/** 拖拽高亮（dragover 期间输入区给「松开添加」提示） */
const supervisorDragOver = ref(false)
/**
 * 已落库附件的字节缓存：`kind:attachmentId` → {status,url,...}。
 *
 * 用 `reactive` 记录而不是 Map：模板按 key 读取即可自动触发重渲染（Vue 3 支持 Map，
 * 但对象字面量在模板里读写更直观，也避免 Map 的响应式代理在模板中丢失）。
 */
const supervisorAttachmentBlobs = reactive<Record<string, SupervisorAttachmentBlob>>({})
/** 图片大图预览（objectURL 复用缓存里的 url，关闭不 revoke） */
const supervisorPreview = ref<{
  url: string
  name: string
  ref: SupervisorAttachmentRef
} | null>(null)

/** 乐观消息的 seq 用负数，排序时永远排在服务端消息之后（见 mergeSupervisorMessages） */
let localSeq = -1
/** 全量重载的世代号：在途响应回来时若世代已变，直接丢弃 */
let supervisorEpoch = 0
/** SSE 连接句柄（close()）；同一时刻只保留一条 */
let supervisorCloseStream: (() => void) | null = null
let supervisorReconnectTimer: number | undefined
/** 本次连接打开的时间：用来区分「刚连上就断」与「稳定一段时间后偶发断线」 */
let supervisorStreamOpenedAt = 0
/** 补拉互斥：onopen / state 事件 / 手动刷新可能同时触发 */
let supervisorCatchUpRunning = false
let visibilityBound = false
let supervisorDisposed = false
/** 工具行/事件去重与排序辅助 */
let activitySeq = 0
let activityMissingSeq = 0
const seenDeltaKeys = new Set<string>()
const seenReasoningKeys = new Set<string>()
/** 工具/回合/结束事件的去重键（历史与流式共用：call:/result:/turn:/end:） */
const seenStreamSeqs = new Set<string>()

const supervisorStatusText = computed(() => {
  if (supervisorDown.value) return '未启动'
  if (supervisorLoading.value) return '连接中…'
  if (supervisorStarting.value) return '启动中…'
  if (supervisorSending.value) return '发送中…'
  if (supervisorStreamPhase.value === 'connecting') return '连接中…'
  if (supervisorStreamPhase.value === 'reconnecting') return '重连中…'
  if (supervisorStreamPhase.value === 'failed') return '实时连接异常'
  if (supervisorStatus.value === 'running') return '正在处理…'
  if (supervisorStatus.value === 'idle') return '就绪'
  return '状态未知'
})

const supervisorTone = computed<Tone>(() => {
  if (supervisorDown.value) return 'bad'
  if (supervisorLoading.value) return 'muted'
  if (supervisorStreamPhase.value === 'connecting') return 'muted'
  if (supervisorStreamPhase.value === 'reconnecting') return 'warn'
  if (supervisorStreamPhase.value === 'failed') return 'warn'
  if (supervisorStatus.value === 'running') return 'warn'
  if (supervisorStatus.value === 'idle') return 'ok'
  return 'muted'
})

/** 会话提示：把 state 里的 title / session / 消息数 / 更新时间放进状态芯片 title（不占版面） */
const supervisorSessionTip = computed(() => {
  const st = supervisorState.value
  const streamText =
    supervisorStreamPhase.value === 'open'
      ? '实时通道已连接'
      : supervisorStreamPhase.value === 'reconnecting'
        ? `实时通道重连中（第 ${supervisorStreamAttempts.value} 次）`
        : supervisorStreamPhase.value === 'failed'
          ? '实时通道不可用'
          : ''
  const timelineText = supervisorTimelineAvailable.value
    ? ''
    : '历史为兼容模式：只显示消息（工具/回合/思考不补）'
  if (!st) return ['主管会话', streamText, timelineText].filter(Boolean).join(' · ')
  return [
    st.title || '主管会话',
    st.session_id ? `session ${st.session_id}` : '',
    st.message_count ? `${st.message_count} 条消息` : '',
    st.updated_at ? `更新 ${fmtTime(st.updated_at)}` : '',
    streamText,
    timelineText,
    supervisorStreamError.value,
    st.runtime?.detail || '',
  ]
    .filter(Boolean)
    .join(' · ')
})

/**
 * 实时连接状态 → 中文（会话信息面板）。
 *
 * 与头部状态芯片同源（`supervisorStreamPhase` / `supervisorDown`），但只描述"通道"，
 * 不描述主管回合状态；面板里两项分开列，避免把它们混成一个"状态"。
 */
const supervisorConnectionLabel = computed(() => {
  if (supervisorDown.value) return '未启动'
  if (supervisorLoading.value) return '连接中'
  if (supervisorStreamPhase.value === 'open') return '实时'
  if (supervisorStreamPhase.value === 'connecting') return '连接中'
  if (supervisorStreamPhase.value === 'reconnecting') return '重连中'
  if (supervisorStreamPhase.value === 'failed') return '已断开'
  return '未连接'
})

/** 头部紧凑会话标记：`会话 abc12345`（没有 session_id 时退回「主管会话」） */
const supervisorSessionShort = computed(() => {
  const id = supervisorState.value?.session_id
  return id ? `会话 ${id.slice(0, 8)}` : '主管会话'
})

const supervisorDraftLength = computed(() => supervisorDraft.value.length)

/** 已上传成功、可以随消息发送的附件引用（发送时只带这些） */
const supervisorReadyAttachments = computed<SupervisorAttachmentRef[]>(() =>
  supervisorAttachments.value
    .filter((item) => item.status === 'ready' && item.ref)
    .map((item) => item.ref as SupervisorAttachmentRef),
)

/** 是否有附件还在上传（有 → 发送按钮先等一等，避免发出"半条消息"） */
const supervisorAttachmentUploading = computed(() =>
  supervisorAttachments.value.some(
    (item) => item.status === 'queued' || item.status === 'uploading',
  ),
)

/**
 * 能否发送：不发送中 / 不加载中 / 运行时不掉线 / 附件上传完 / 字数合法，
 * 且**有文字或有已就绪附件**（纯附件消息合法，text 传空串）。
 */
const supervisorCanSend = computed(
  () =>
    !supervisorSending.value &&
    !supervisorLoading.value &&
    !supervisorDown.value &&
    !supervisorAttachmentUploading.value &&
    (supervisorDraft.value.trim().length > 0 ||
      supervisorReadyAttachments.value.length > 0) &&
    supervisorDraft.value.length <= SUPERVISOR_MAX_CHARS,
)

/**
 * 主对话消息：assistant + 真人 user。
 *
 * `human === false` 的 user 是系统 relay/notice（不是用户亲手发的），不进入主对话流；
 * 它们在 `supervisorSystemNotices` 里单独折叠展示。`human` 缺省按真人（旧后端）。
 */
const supervisorVisibleMessages = computed(() =>
  supervisorMessages.value.filter(
    (m) => Boolean(m.local) || m.role === 'assistant' || isSupervisorHumanMessage(m.human),
  ),
)

/** 系统通知（user + human === false）：默认折叠，可展开；不参与主对话排序 */
const supervisorSystemNotices = computed(() =>
  supervisorMessages.value
    .filter((m) => !m.local && m.role === 'user' && !isSupervisorHumanMessage(m.human))
    .slice()
    .sort((a, b) => a.seq - b.seq),
)

const supervisorSystemNoticeCount = computed(() => supervisorSystemNotices.value.length)

/** 聊天区是否有内容（消息 / 系统通知 / 工具行 / 回合 / 流式气泡任一） */
const supervisorHasContent = computed(
  () =>
    supervisorMessages.value.length > 0 ||
    supervisorActivities.value.length > 0 ||
    supervisorTurnEvents.value.length > 0 ||
    supervisorStream.value !== null,
)

/** 已加载的时间线条数（消息 + 工具 + 回合），用于 2000 条上限判断 */
const supervisorCacheCount = computed(
  () =>
    supervisorMessages.value.filter((m) => !m.local).length +
    supervisorActivities.value.length +
    supervisorTurnEvents.value.length,
)

/** 「加载更早」每页条数：timeline 100；降级 messages 时旧接口 200 */
const supervisorEarlierPageSize = computed(() =>
  supervisorTimelineAvailable.value ? SUPERVISOR_TIMELINE_PAGE : SUPERVISOR_LEGACY_PAGE,
)

/** 是否还有更早的消息可加载（服务端 has_more；并给下一页预留缓存空间） */
const supervisorCanShowEarlier = computed(
  () =>
    supervisorHasOlder.value &&
    supervisorCacheCount.value + supervisorEarlierPageSize.value <= SUPERVISOR_MAX_KEEP,
)

/**
 * 聊天时间线：消息按 seq、工具行按事件 seq、回合边界按 turn 事件 seq 排序；流式气泡固定最后。
 *
 * 历史 timeline 与流式事件共用同一套条目渲染：同一 turn 只在第一次出现时插一条
 * 淡淡的分隔（「第 N 轮」），不喧宾夺主；turn `end` 不再单独画线。
 */
const supervisorTimeline = computed<SupervisorTimelineItem[]>(() => {
  const visible = supervisorVisibleMessages.value
  // 乐观气泡排在**所有**已加载时间线（含工具/回合）之后，但不挡住后续服务端消息
  const maxServerSeq = maxSupervisorSeq()
  const entries: SupervisorTimelineItem[] = []

  visible.forEach((message, index) => {
    const order = message.local
      ? maxServerSeq + 0.1 + index * 0.001
      : Number.isFinite(message.seq)
        ? message.seq
        : maxServerSeq + 0.2 + index * 0.001
    entries.push({
      kind: 'message',
      key: `${message.local ? 'local' : 'srv'}-${message.seq}`,
      message,
      order,
      turn: typeof message.turn === 'number' ? message.turn : null,
    })
  })

  supervisorActivities.value.forEach((activity, index) => {
    const order =
      activity.seq > 0
        ? activity.seq + 0.0001
        : maxServerSeq + 0.2 + (activityMissingSeq + index) * 0.001
    entries.push({
      kind: 'tool',
      key: activity.id,
      activity,
      order,
      turn: activity.turn,
    })
  })

  // 历史 turn 边界：start 画在回合开始；只有 end 的回合也画一条（标「结束」）
  for (const turnEvent of supervisorTurnEvents.value) {
    entries.push({
      kind: 'turn',
      key: `turn-ev-${turnEvent.seq}-${turnEvent.action}`,
      order: turnEvent.seq - 0.000001,
      turn: turnEvent.turn,
      turnAction: turnEvent.action,
    })
  }

  if (supervisorStream.value) {
    entries.push({
      kind: 'stream',
      key: 'supervisor-stream',
      order: Number.MAX_SAFE_INTEGER - 1,
      turn: supervisorStream.value.turn,
    })
  }

  entries.sort((a, b) => a.order - b.order)
  const out: SupervisorTimelineItem[] = []
  let lastTurn: number | null = null
  for (const entry of entries) {
    const turn = entry.turn
    if (entry.kind === 'turn') {
      // 同一回合只画一条：start 优先；只有 end 事件时也会落一条（模板标「结束」）
      if (turn !== null && turn > 0 && turn !== lastTurn) {
        out.push(entry)
        lastTurn = turn
      }
      continue
    }
    if (turn !== null && turn > 0 && turn !== lastTurn) {
      out.push({
        kind: 'turn',
        key: `turn-${turn}-${out.length}`,
        turn,
        turnAction: 'start',
        order: entry.order - 0.000001,
      })
      lastTurn = turn
    }
    out.push(entry)
  }
  return out
})

/** 工具行展开前的展示字段（每行只算一次；模板里只做 Map 查找） */
interface SupervisorToolView {
  meta: SupervisorToolMeta
  summary: string
  result: string
  duration: string
  argsJson: string
  outputJson: string
}

/** 兜底视图（理论上取不到：activity.id 一定进过 Map） */
const EMPTY_SUPERVISOR_TOOL_VIEW: SupervisorToolView = {
  meta: { label: '工具', icon: '🔧', desc: '' },
  summary: '（无参数）',
  result: '',
  duration: '',
  argsJson: '',
  outputJson: '',
}

/**
 * 工具行展示字段缓存：`id → {标签/摘要/结果/耗时/格式化 JSON}`。
 *
 * 为什么不直接在模板里调 `supervisorToolSummary(item.activity)`：流式正文每个 delta
 * 都会重渲染整棵时间线，工具行可能上百条，逐次 JSON.parse 参数/结果会拖慢流式输出。
 * 这个 computed 只依赖 `supervisorActivities`（工具增删/结果回填），不依赖流式文本；
 * 活动对象是深响应式的，`outputFull` 回填同样会让它失效重算。
 */
const supervisorToolViews = computed<Map<string, SupervisorToolView>>(() => {
  const views = new Map<string, SupervisorToolView>()
  for (const activity of supervisorActivities.value) {
    const meta = supervisorToolMeta(activity.name)
    let summary = supervisorToolSummary(activity)
    // 未知工具：label 就是原始 name，摘要在行内会重复一遍同名前缀，这里去掉一份
    const prefix = `${meta.label} · `
    if (meta.label === activity.name.trim() && summary.startsWith(prefix)) {
      summary = summary.slice(prefix.length)
    }
    views.set(activity.id, {
      meta,
      summary,
      result: supervisorToolResult(activity),
      duration: supervisorToolDuration(activity),
      argsJson: prettySupervisorToolJson(activity.argsFull),
      outputJson: prettySupervisorToolJson(activity.outputFull),
    })
  }
  return views
})

/** 模板入口：Map 查找（O(1)），找不到时用空视图兜底 */
function supervisorToolView(activity: ToolActivity): SupervisorToolView {
  return supervisorToolViews.value.get(activity.id) ?? EMPTY_SUPERVISOR_TOOL_VIEW
}

/** 503 / 运行时未启动：UI 用同一个判断给「启动运行时」入口 */
function isSupervisorDown(e: unknown): boolean {
  const code = errCode(e)
  return (
    code === 'agent_runtime_unavailable' ||
    code === 'agent_runtime_not_running' ||
    errHttp(e) === 503
  )
}

/** 主管对话错误 → 可读文案（不泄漏任何 key/token） */
function supervisorProblem(e: unknown): string {
  const code = errCode(e)
  const http = errHttp(e)
  if (code === 'network') return '网络错误：连不上后端服务（确认 run_web.py 已启动）'
  if (code === 'company_human_channel_required') {
    return '缺少桌面通道头（X-Company-Channel: desktop），主管对话只能从桌面客户端提交'
  }
  if (code === 'company_local_only' || http === 403) return '主管对话只允许本机操作（后端拒绝了非本机请求）'
  if (isSupervisorDown(e)) return '主管运行未启动'
  if (http === 502) return `主管上游暂不可用（模型/会话失败），可稍后重试：${errText(e)}`
  if (http === 400 || code === 'company_invalid_argument') return `消息不合规：${errText(e)}`
  if (http === 404 || code === 'bad_response') {
    return '后端还没有主管对话端点（/api/agent_runtime/supervisor/*）—— 升级后端后重试'
  }
  return `主管对话失败：${errLabel(e)}`
}

/** 消息时间：当天只显示 HH:mm，跨天带 M-D（本地时区） */
function fmtMsgTime(iso: string | undefined | null): string {
  if (!iso) return ''
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return fmtTime(iso).slice(11, 16)
  const d = new Date(ms)
  const pad = (v: number) => String(v).padStart(2, '0')
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  const now = new Date()
  return d.toDateString() === now.toDateString() ? hm : `${d.getMonth() + 1}-${d.getDate()} ${hm}`
}

/** 宽松布尔：true/1/'true'/'1' → true；false/0/'false'/'0' → false；其它 null */
function boolOrNull(value: unknown): boolean | null {
  if (value === true || value === 1 || value === 'true' || value === '1') return true
  if (value === false || value === 0 || value === 'false' || value === '0') return false
  return null
}

/** 行时间：优先 at（ISO），兼容后端 timeline 的 time */
function rowTime(row: Record<string, unknown>): string {
  if (typeof row.at === 'string' && row.at) return row.at
  if (typeof row.time === 'string' && row.time) return row.time
  return ''
}

/** 后端 items → 可渲染消息（去重、排序、丢弃非法行；不信任 number 类型） */
function normalizeSupervisorMessages(items: unknown): ChatMessage[] {
  if (!Array.isArray(items)) return []
  const out: ChatMessage[] = []
  const seen = new Set<number>()
  for (const raw of items) {
    if (!raw || typeof raw !== 'object') continue
    const row = raw as Record<string, unknown>
    const seq = Number(row.seq)
    if (!Number.isFinite(seq) || seen.has(seq)) continue
    const role = row.role === 'user' || row.role === 'assistant' ? row.role : null
    if (!role) continue
    seen.add(seq)
    const attachments = supervisorAttachmentRefs(row.attachments)
    out.push({
      seq,
      role,
      text: typeof row.text === 'string' ? row.text : '',
      at: rowTime(row) || undefined,
      turn: typeof row.turn === 'number' ? row.turn : undefined,
      kind: typeof row.kind === 'string' ? row.kind : undefined,
      human: boolOrNull(row.human) ?? undefined,
      source: typeof row.source === 'string' ? row.source : undefined,
      reasoning: typeof row.reasoning === 'string' ? row.reasoning : undefined,
      interrupted: boolOrNull(row.interrupted) === true ? true : undefined,
      // 空数组不落字段：纯文本消息保持旧对象形状（也避免无意义的响应式开销）
      ...(attachments.length ? { attachments } : {}),
    })
  }
  return out.sort((a, b) => a.seq - b.seq)
}

const TIMELINE_TYPE_RANK: Record<TimelineRow['type'], number> = {
  turn: 0,
  message: 1,
  tool_call: 2,
  tool_result: 3,
}

/** 后端 timeline items → 视图归一形态（丢弃未知 type / 非法 seq；不信任 number/object） */
function normalizeSupervisorTimeline(items: unknown): TimelineRow[] {
  if (!Array.isArray(items)) return []
  const out: TimelineRow[] = []
  const seen = new Set<string>()
  for (const raw of items) {
    if (!raw || typeof raw !== 'object') continue
    const row = raw as Record<string, unknown>
    const seq = Number(row.seq)
    if (!Number.isFinite(seq) || seq <= 0) continue
    const type =
      row.type === 'message' ||
      row.type === 'tool_call' ||
      row.type === 'tool_result' ||
      row.type === 'turn'
        ? row.type
        : null
    if (!type) continue
    const base: TimelineRow = {
      seq,
      type,
      at: rowTime(row),
      turn: typeof row.turn === 'number' && Number.isFinite(row.turn) ? row.turn : null,
      role: row.role === 'user' || row.role === 'assistant' ? row.role : '',
      text: '',
      reasoning: '',
      human: boolOrNull(row.human),
      source: typeof row.source === 'string' ? row.source : '',
      kind: typeof row.kind === 'string' ? row.kind : '',
      interrupted: boolOrNull(row.interrupted) === true,
      name: typeof row.name === 'string' ? row.name : '',
      argsText: '',
      outputText: '',
      isError: boolOrNull(row.is_error) === true,
      callId: typeof row.call_id === 'string' ? row.call_id : '',
      action: typeof row.action === 'string' ? row.action : '',
      attachments: [],
    }
    if (type === 'message') {
      if (!base.role) continue
      base.text = typeof row.text === 'string' ? row.text : ''
      base.reasoning = typeof row.reasoning === 'string' ? row.reasoning : ''
      base.attachments = supervisorAttachmentRefs(row.attachments)
    } else if (type === 'tool_call') {
      base.name = typeof row.name === 'string' && row.name ? row.name : 'tool'
      base.argsText = clipSupervisorToolText(supervisorToolText(row.arguments))
    } else if (type === 'tool_result') {
      base.name = typeof row.name === 'string' && row.name ? row.name : 'tool'
      base.outputText = clipSupervisorToolText(supervisorToolText(row.output))
    } else {
      // turn：action 缺省按 start 处理（历史行至少能画一条「第 N 轮」分隔）
      base.action =
        row.action === 'end' || row.phase === 'end'
          ? 'end'
          : row.action === 'start' || row.phase === 'start'
            ? 'start'
            : 'start'
    }
    const key = `${type}:${seq}:${base.callId}`
    if (seen.has(key)) continue
    seen.add(key)
    out.push(base)
  }
  return out.sort((a, b) => {
    if (a.seq !== b.seq) return a.seq - b.seq
    return TIMELINE_TYPE_RANK[a.type] - TIMELINE_TYPE_RANK[b.type]
  })
}

/** timeline message 行 → 可渲染消息 */
function timelineMessageOf(row: TimelineRow): ChatMessage | null {
  if (row.type !== 'message' || !row.role) return null
  return {
    seq: row.seq,
    role: row.role,
    text: row.text,
    at: row.at || undefined,
    turn: row.turn ?? undefined,
    kind: row.kind || undefined,
    human: row.human ?? undefined,
    source: row.source || undefined,
    reasoning: row.reasoning || undefined,
    interrupted: row.interrupted || undefined,
    ...(row.attachments.length ? { attachments: row.attachments } : {}),
  }
}

/** 全局最大 seq：消息 + 工具 + 回合（乐观本地消息为负，不参与） */
function maxSupervisorSeq(list: ChatMessage[] = supervisorMessages.value): number {
  let max = 0
  for (const m of list) {
    if (m.seq > max) max = m.seq
  }
  for (const activity of supervisorActivities.value) {
    if (activity.seq > max) max = activity.seq
  }
  for (const turn of supervisorTurnEvents.value) {
    if (turn.seq > max) max = turn.seq
  }
  return max
}

/**
 * 前端缓存上限：消息 + 工具 + 回合总共最多 2000 条。
 *
 * 超限时从**最旧**的条目开始丢（跨类型比较 seq），保留最近窗口；乐观消息永不丢。
 * 达到上限后「加载更早」会自动停（见 `supervisorCanShowEarlier`）。
 */
function trimSupervisorCache() {
  const serverMessages = supervisorMessages.value
    .filter((m) => !m.local)
    .slice()
    .sort((a, b) => a.seq - b.seq)
  const activities = supervisorActivities.value.slice().sort((a, b) => a.seq - b.seq)
  const turns = supervisorTurnEvents.value.slice().sort((a, b) => a.seq - b.seq)
  let total = serverMessages.length + activities.length + turns.length
  if (total <= SUPERVISOR_MAX_KEEP) return
  while (total > SUPERVISOR_MAX_KEEP) {
    const seqMessage = serverMessages[0]?.seq ?? Number.POSITIVE_INFINITY
    const seqActivity = activities[0]?.seq ?? Number.POSITIVE_INFINITY
    const seqTurn = turns[0]?.seq ?? Number.POSITIVE_INFINITY
    const min = Math.min(seqMessage, seqActivity, seqTurn)
    if (!Number.isFinite(min)) break
    if (seqTurn === min) {
      turns.shift()
    } else if (seqActivity === min) {
      activities.shift()
    } else {
      serverMessages.shift()
    }
    total -= 1
  }
  const keep = new Set(serverMessages.map((m) => m.seq))
  supervisorMessages.value = supervisorMessages.value.filter((m) => m.local || keep.has(m.seq))
  supervisorActivities.value = activities
  supervisorTurnEvents.value = turns
}

/**
 * 附件 id 集合是否一致（乐观消息回显配对用；顺序无关）。
 *
 * 纯附件消息（text 为空）没有文本可配对，只能靠 `kind:attachmentId` 判断。
 */
function sameSupervisorAttachmentIds(
  a: SupervisorAttachmentRef[] | undefined,
  b: SupervisorAttachmentRef[] | undefined,
): boolean {
  const left = (a ?? []).map((item) => `${item.kind}:${item.attachmentId}`).sort()
  const right = (b ?? []).map((item) => `${item.kind}:${item.attachmentId}`).sort()
  if (left.length !== right.length) return false
  return left.every((value, index) => value === right[index])
}

/**
 * 服务端回显是否就是这条乐观消息。
 *
 * 有文字：文本一致即认（保持旧行为，不因后端不回显附件而重复气泡）；
 * 纯附件（text 为空）：后端回了附件就比 `kind:attachmentId` 集合，没回附件则按空文本配对
 * （旧后端不落附件时仍能消掉乐观气泡，不退化成两条）。
 */
function supervisorEchoMatches(row: ChatMessage, local: ChatMessage): boolean {
  if (row.text.trim() !== local.text.trim()) return false
  if (row.text.trim()) return true
  if (!row.attachments?.length) return true
  return sameSupervisorAttachmentIds(row.attachments, local.attachments)
}

/**
 * 增量合并：
 * 1. 服务端消息按 seq 去重；`replace=true` 时整表替换（首屏 tail）；
 * 2. 已回显的乐观 user 消息（同 text 且 seq > baselineSeq）移除，避免气泡重复；
 * 3. 本地消息永远排在服务端消息之后（seq 为负，不能直接按 seq 升序）；
 * 4. 合并后按 2000 条上限裁剪（跨消息/工具/回合）。
 *
 * 附件：timeline 历史行带 attachments，SSE durable 行可能没带 —— 两边都保留，
 * 不因一次增量覆盖把缩略图弄丢（与 reasoning 的继承规则一致）。
 */
function mergeSupervisorMessages(data: SupervisorMessages, opts: { replace?: boolean } = {}) {
  const incoming = normalizeSupervisorMessages(data.items)
  const server = new Map<number, ChatMessage>()
  if (!opts.replace) {
    for (const m of supervisorMessages.value) {
      if (!m.local) server.set(m.seq, m)
    }
  }
  for (const m of incoming) {
    const prev = server.get(m.seq)
    let next = m
    // 补拉/重放会用后端行覆盖本地行：timeline 已带 reasoning，缺省时继承本地流式思考
    if (prev?.reasoning && !m.reasoning) next = { ...next, reasoning: prev.reasoning }
    // 附件同理：历史页有、SSE 行没有时继承，避免缩略图闪没
    if (!next.attachments?.length && prev?.attachments?.length) {
      next = { ...next, attachments: prev.attachments }
    }
    server.set(m.seq, next)
  }

  const used = new Set<number>()
  const locals: ChatMessage[] = []
  const serverList = [...server.values()].sort((a, b) => a.seq - b.seq)
  for (const m of supervisorMessages.value) {
    if (!m.local) continue
    // 与**已经拿到的全部**服务端消息配对（不只是本批增量）：
    // SSE 的 durable `message` 可能先于 POST 返回到达，pending 也要能配对。
    const hit = serverList.find(
      (row) =>
        row.role === 'user' &&
        isSupervisorHumanMessage(row.human) &&
        row.seq > (m.baselineSeq ?? 0) &&
        supervisorEchoMatches(row, m) &&
        !used.has(row.seq),
    )
    if (hit) {
      used.add(hit.seq)
      // 后端回显没带附件（旧后端 / 未升级）：把本地 ref 补到服务端行上，附件不消失
      if (m.attachments?.length && !hit.attachments?.length) {
        server.set(hit.seq, { ...hit, attachments: m.attachments })
      }
      continue
    }
    locals.push(m)
  }

  // 配对阶段可能给服务端行补过附件：重建列表（否则仍用补之前的对象）
  const finalServer = [...server.values()].sort((a, b) => a.seq - b.seq)
  let merged: ChatMessage[] = [...finalServer, ...locals]
  const serverOnly = merged.filter((m) => !m.local)
  if (serverOnly.length > SUPERVISOR_MAX_KEEP) {
    const keep = new Set(serverOnly.slice(-SUPERVISOR_MAX_KEEP).map((m) => m.seq))
    merged = merged.filter((m) => m.local || keep.has(m.seq))
  }
  supervisorMessages.value = merged
  supervisorNextAfter.value = Math.max(
    supervisorNextAfter.value,
    Number(data.next_after) || 0,
    maxSupervisorSeq(incoming),
  )
  if (data.status === 'idle' || data.status === 'running') supervisorStatus.value = data.status
  trimSupervisorCache()
}

/** 是否应该自动跟随到底：既要跟随开关开着，也要用户当前就在底部 */
function supervisorShouldStick(): boolean {
  return supervisorFollow.value && supervisorAtBottom.value
}

/**
 * 滚到底部。
 *
 * - `force=true`：发消息 / 点「跳到最新」/ 首屏，必须滚；
 * - 否则只在「跟随开 + 用户在底部」时滚（正在翻历史时不抢滚动位置）。
 */
async function scrollSupervisorToBottom(force = false) {
  await nextTick()
  const el = supervisorMessagesRef.value
  if (!el) return
  if (!force && !supervisorShouldStick()) return
  el.scrollTop = el.scrollHeight
  supervisorAtBottom.value = true
  supervisorUnread.value = 0
}

function onSupervisorScroll() {
  const el = supervisorMessagesRef.value
  if (!el) return
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 72
  supervisorAtBottom.value = atBottom
  if (atBottom) supervisorUnread.value = 0
}

/** 跟随开关：打开时立即回到底部并清未读；关闭后新消息只累计「↓ N 条」 */
async function toggleSupervisorFollow() {
  supervisorFollow.value = !supervisorFollow.value
  if (supervisorFollow.value) await scrollSupervisorToBottom(true)
}

/** 「跳到最新」：回到底部、清未读，并把跟随重新打开（用户明确表示了"跟上"） */
async function jumpSupervisorToLatest() {
  supervisorFollow.value = true
  await scrollSupervisorToBottom(true)
}

/** 系统通知开关：打开时展开列表；内部 `<details>` 仍可单独折叠 */
function toggleSupervisorNotices() {
  supervisorNoticesVisible.value = !supervisorNoticesVisible.value
  if (supervisorNoticesVisible.value) supervisorNoticesOpen.value = true
}

/** `<details>` 原生折叠事件 → 同步 ref（避免 `:open` 绑定与用户点击互相打架） */
function onSupervisorNoticesToggle(event: Event) {
  const target = event.target
  if (target instanceof HTMLDetailsElement) supervisorNoticesOpen.value = target.open
}

function useSupervisorExample(text: string) {
  supervisorDraft.value = text
  void nextTick(() => supervisorInputRef.value?.focus())
}

// ── 消息操作（复制 / 重发）：纯前端，不发请求 ───────────────────────────

/**
 * 消息的可复制文本：正文 + 附件标记。
 *
 * 附件只带**类型 + 文件名**，不带 bytes/base64（复制出来要能直接贴进聊天框）。
 */
function supervisorMessageCopyText(message: ChatMessage): string {
  const lines: string[] = []
  if (message.text) lines.push(message.text)
  for (const attachment of message.attachments ?? []) {
    const name = attachment.name || (attachment.kind === 'image' ? '图片' : '附件')
    lines.push(`${attachment.kind === 'image' ? '[图片]' : '[文件]'} ${name}`)
  }
  return lines.join('\n').trim()
}

/** 写剪贴板：优先 Clipboard API；非安全上下文/权限被拒时退回 execCommand */
async function writeSupervisorClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 继续走下面的 textarea 兜底
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.top = '-1000px'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    area.remove()
    return ok
  } catch {
    return false
  }
}

async function copySupervisorMessage(message: ChatMessage) {
  const text = supervisorMessageCopyText(message)
  if (!text) {
    toast.info('这条消息没有可复制的文字')
    return
  }
  if (await writeSupervisorClipboard(text)) toast.success('已复制消息')
  else toast.error('复制失败：浏览器拒绝了剪贴板写入')
}

/** 重发：只把文本回填输入框（附件不回填）、聚焦，不自动发送 */
function resendSupervisorMessage(message: ChatMessage) {
  if (message.role !== 'user') return
  supervisorDraft.value = message.text || ''
  void nextTick(() => {
    const input = supervisorInputRef.value
    if (!input) return
    input.focus()
    const end = input.value.length
    try {
      input.setSelectionRange(end, end)
    } catch {
      // 个别输入法/浏览器组合下 setSelectionRange 会抛；聚焦成功即可
    }
  })
  if (message.text) toast.info('已回填到输入框，确认后再发送')
  else toast.info('这条消息只有附件：附件不回填，请补充一句说明')
}

// ── 导出（Markdown，纯前端） ─────────────────────────────────────────

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

/** 文件名时间戳：YYYYMMDD-HHmm（本地时区） */
function supervisorExportStamp(now: Date): string {
  return `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}-${pad2(now.getHours())}${pad2(now.getMinutes())}`
}

/**
 * 导出当前**已加载**的对话为 Markdown。
 *
 * 只包含：会话信息、消息正文、附件**文件名**、工具摘要、回合分隔、系统通知数量。
 * 不含附件字节/base64，也不再请求后端（导出的就是眼前这份）。
 */
function supervisorExportMarkdown(): string {
  const state = supervisorState.value
  const now = new Date()
  const lines: string[] = [
    '# 与主管对话',
    '',
    `- 会话标题：${state?.title || '主管会话'}`,
    `- session_id：${state?.session_id || '—'}`,
    `- 主管状态：${state?.status || supervisorStatus.value || 'unknown'}`,
    `- 实时连接：${supervisorConnectionLabel.value}`,
    `- 导出时间：${fmtLocalTime(now.toISOString())}`,
    `- 已加载：${supervisorCacheCount.value} 条（消息 ${supervisorVisibleMessages.value.length} · 工具 ${supervisorActivities.value.length} · 回合 ${supervisorTurnEvents.value.length}）`,
    `- 系统通知：${supervisorSystemNoticeCount.value} 条（只计数量，正文不导出）`,
    '',
    '---',
    '',
  ]
  for (const item of supervisorTimeline.value) {
    if (item.kind === 'turn') {
      lines.push(`## 第 ${item.turn} 轮${item.turnAction === 'end' ? ' · 结束' : ''}`, '')
      continue
    }
    if (item.kind === 'tool' && item.activity) {
      const view = supervisorToolView(item.activity)
      const stateText = item.activity.done
        ? item.activity.isError
          ? '失败'
          : '完成'
        : '执行中'
      const head = [view.meta.icon, view.meta.label, view.summary].filter(Boolean).join(' · ')
      const tail = `（${stateText}${view.duration ? ` · ${view.duration}` : ''}）`
      lines.push(`- ${head}${view.result ? ` → ${view.result}` : ''}${tail}`)
      continue
    }
    if (item.kind === 'message' && item.message) {
      const message = item.message
      const who = message.role === 'user' ? '我' : '主管'
      const at = message.at ? fmtLocalTime(message.at) : ''
      lines.push(`### ${who}${at ? ` · ${at}` : ''}`, '')
      if (message.text) lines.push(message.text, '')
      if (message.attachments?.length) {
        for (const attachment of message.attachments) {
          lines.push(
            `- ${attachment.kind === 'image' ? '[图片]' : '[文件]'} ${attachment.name || '附件'}`,
          )
        }
        lines.push('')
      }
      if (message.interrupted) lines.push('> 该回合被中断', '')
      if (message.local === 'pending') lines.push('> 发送中（尚未落库）', '')
      continue
    }
    if (item.kind === 'stream') {
      const stream = supervisorStream.value
      if (stream?.text) {
        lines.push('### 主管 · 流式输出（尚未落库）', '', stream.text, '')
      }
    }
  }
  return `${lines.join('\n').trimEnd()}\n`
}

/** 触发浏览器下载（Blob + <a download>；不产生服务端请求） */
function exportSupervisorTranscript() {
  const filename = `主管对话-${supervisorExportStamp(new Date())}.md`
  try {
    const blob = new Blob([supervisorExportMarkdown()], {
      type: 'text/markdown;charset=utf-8',
    })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.rel = 'noopener'
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    // 不能马上移除 <a> / revoke URL：部分 Chromium（含桌面 webview）会把已开始的
    // blob 下载判成 canceled；延迟清理，10s 足够下载启动并读完。
    window.setTimeout(() => {
      anchor.remove()
      URL.revokeObjectURL(url)
    }, 10_000)
    toast.success(`已导出 ${filename}`)
  } catch {
    toast.error('导出失败：浏览器不允许创建下载')
  }
}

// ── 附件：选择 / 粘贴 / 拖拽 / 上传 / 预览 / 下载 ───────────────────────
//
// 分工：
// 1. **待发**附件（chips）：File → base64 → POST /supervisor/attachments → ref，存在
//    `supervisorAttachments`；发送时只把 ref 放进消息 body，成功后清空。
// 2. **已落库**附件（气泡内）：按 `kind:attachmentId` fetch blob → objectURL，缓存复用；
//    不用 `<img src="…/attachments/…">`（端点要桌面通道头，标签带不了）。

/** 本地附件 id 计数器（`att-1`、`att-2`…；时间戳没必要，避免同批同名冲突即可） */
let supervisorAttachmentSeq = 0

/** 附件扩展名标签（文件 chip 左侧）；无扩展名/过长 → 'FILE' */
function attachmentExtLabel(name: string): string {
  const idx = name.lastIndexOf('.')
  if (idx < 0 || idx >= name.length - 1) return 'FILE'
  const ext = name.slice(idx + 1).toUpperCase()
  return ext.length > 5 ? 'FILE' : ext
}

/** 附件错误 → 可读文案（上传/读取/下载共用）。
 *
 * 只搬运后端 `error.message` / `details.reason`，**不带请求内容**（base64 绝不进文案）；
 * 413 是"太大"、400 是"内容不合规"（reason 是后端机器码，这里映射成中文）、
 * 503 是运行时没启动。
 */
function supervisorAttachmentProblem(e: unknown, action = '上传'): string {
  const http = errHttp(e)
  const code = errCode(e)
  const details = writeErrorDetails(e)
  const reason = typeof details?.reason === 'string' ? details.reason : ''
  const reasonLabel = reason ? SUPERVISOR_ATTACHMENT_REASON_LABEL[reason] || reason : ''
  const suffix = reasonLabel ? `：${reasonLabel}` : ''
  if (code === 'network') return '网络错误：连不上后端服务（确认 run_web.py 已启动）'
  if (http === 413 || code === 'company_payload_too_large') {
    return `附件太大，后端拒绝（413）${suffix}`
  }
  if (http === 400) return `附件${action}被拒绝（400）${suffix || `：${errText(e)}`}`
  if (isSupervisorDown(e)) return '主管运行未启动，附件暂时不可用'
  if (http === 502) return `附件${action}上游失败（502）`
  if (http === 404) return '附件不存在或已被清理（404）'
  return `附件${action}失败${suffix || `：${errLabel(e)}`}`
}

/** File → **去掉 `data:` 前缀**的 canonical base64（FileReader.readAsDataURL） */
function readSupervisorFileBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('读取文件失败'))
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : ''
      const comma = result.indexOf(',')
      if (comma < 0) {
        reject(new Error('读取文件失败：格式不支持'))
        return
      }
      resolve(result.slice(comma + 1))
    }
    reader.readAsDataURL(file)
  })
}

/**
 * 附件种类：只有后端白名单内的四种图片才走 `image`（缩略图/大图预览）；
 * 其它（含 svg/heic 等 `image/*` 与无 MIME 的文件）按 `file` 传，避免后端 400。
 */
function supervisorAttachmentKindOf(file: File): SupervisorAttachmentKind {
  const mediaType = supervisorNormalizeMediaType(file.type)
  return SUPERVISOR_IMAGE_MEDIA_TYPES.includes(mediaType) ? 'image' : 'file'
}

/** MIME 归一：小写、去参数、`image/jpg` → `image/jpeg`（后端只认标准四型） */
function supervisorNormalizeMediaType(raw: string): string {
  const base = (raw || '').split(';')[0].trim().toLowerCase()
  return base === 'image/jpg' ? 'image/jpeg' : base
}

/**
 * 上传一个待发附件（不阻塞调用方）：状态机 queued → uploading → ready/error。
 *
 * 失败保留 chip（可重试/删除），并在 title 与 toast 里给可读原因；成功后 chip 显示"已就绪"。
 * 上传中组件卸载 → 直接丢弃（不写回状态）。
 */
async function uploadSupervisorAttachmentDraft(target: SupervisorAttachmentDraft) {
  const cached = supervisorAttachments.value.find((item) => item.id === target.id)
  if (!cached) return
  cached.status = 'uploading'
  cached.error = ''
  cached.attempts += 1
  try {
    const data = await readSupervisorFileBase64(cached.file)
    if (supervisorDisposed) return
    const result = await uploadSupervisorAttachment({
      kind: cached.kind,
      name: cached.name || undefined,
      mediaType: cached.mediaType || undefined,
      data,
    })
    if (supervisorDisposed) return
    // 统一走 API 的归一化：后端字段名/嵌套形态变化都能吃下
    const ref = supervisorAttachmentRefs([result?.attachment])[0]
    if (!ref) throw new Error('后端没有返回附件引用')
    const current = supervisorAttachments.value.find((item) => item.id === target.id)
    if (!current) return
    current.ref = ref
    current.kind = ref.kind || current.kind
    if (typeof ref.bytes === 'number' && ref.bytes > 0) current.bytes = ref.bytes
    if (ref.mediaType) current.mediaType = ref.mediaType
    if (ref.name && !current.name) current.name = ref.name
    current.status = 'ready'
    current.error = ''
  } catch (e) {
    if (supervisorDisposed) return
    const current = supervisorAttachments.value.find((item) => item.id === target.id)
    if (!current) return
    current.status = 'error'
    current.error = supervisorAttachmentProblem(e)
    toast.error(`附件「${current.name}」上传失败：${current.error}`)
  }
}

/**
 * 上传队列：**串行**执行（一次只发一个附件）。
 *
 * 并发上传 20 个大文件会同时把 20 份 base64 读进内存，也更容易被后端/网络打断；
 * 串行时 chips 会先显示"排队中…"，正在传的那个显示"上传中…"。
 */
let supervisorUploadChain: Promise<void> = Promise.resolve()

/** 把一次上传排进串行队列（失败已在上传函数内部处理，队列本身只吞异常防中断） */
function queueSupervisorAttachmentUpload(target: SupervisorAttachmentDraft) {
  supervisorUploadChain = supervisorUploadChain
    .catch(() => undefined)
    .then(() => uploadSupervisorAttachmentDraft(target))
}

/**
 * 收文件（选择/粘贴/拖拽共用）：校验数量与大小 → 建 chip → 排队上传。
 *
 * 限额是**软**的（后端 413/400 才是权威）：超量只加前 N 个并提示；空文件/超大直接跳过。
 */
function addSupervisorFiles(files: File[] | FileList | null, source: 'picker' | 'paste' | 'drop') {
  const list = files ? Array.from(files) : []
  if (!list.length) return
  const room = SUPERVISOR_ATTACHMENT_MAX - supervisorAttachments.value.length
  if (room <= 0) {
    toast.error(`最多 ${SUPERVISOR_ATTACHMENT_MAX} 个附件，先移除一些再加`)
    return
  }
  if (list.length > room) {
    toast.info(`最多 ${SUPERVISOR_ATTACHMENT_MAX} 个附件，本次只加入前 ${room} 个`)
  }
  const accepted = list.slice(0, room)
  let added = 0
  for (const file of accepted) {
    if (file.size <= 0) {
      toast.error(`「${file.name || '空文件'}」是空文件，已跳过`)
      continue
    }
    if (file.size > SUPERVISOR_ATTACHMENT_MAX_BYTES) {
      toast.error(
        `「${file.name || '附件'}」超过 ${fmtBytes(SUPERVISOR_ATTACHMENT_MAX_BYTES)}，已跳过`,
      )
      continue
    }
    const kind = supervisorAttachmentKindOf(file)
    const mediaType = supervisorNormalizeMediaType(file.type)
    const draft: SupervisorAttachmentDraft = {
      id: `att-${++supervisorAttachmentSeq}`,
      kind,
      name: file.name || (kind === 'image' ? '粘贴图片' : '未命名文件'),
      mediaType,
      bytes: file.size,
      status: 'queued',
      // 图片本地就能预览：不用等上传完成，也不依赖后端鉴权
      previewUrl: kind === 'image' ? URL.createObjectURL(file) : '',
      error: '',
      file,
      attempts: 0,
    }
    supervisorAttachments.value.push(draft)
    queueSupervisorAttachmentUpload(draft)
    added += 1
  }
  // 粘贴没有"选中文件"的视觉反馈，给一条轻提示确认已加入附件
  if (source === 'paste' && added > 0) {
    toast.info(`已加入 ${added} 个剪贴板附件，发送前可预览 / 移除`)
  }
}

/** 移除一个待发 chip：先 revoke 本地预览 objectURL，再出列表 */
function removeSupervisorAttachment(target: SupervisorAttachmentDraft) {
  const idx = supervisorAttachments.value.findIndex((item) => item.id === target.id)
  if (idx < 0) return
  const [removed] = supervisorAttachments.value.splice(idx, 1)
  if (removed?.previewUrl) URL.revokeObjectURL(removed.previewUrl)
}

/** 失败重试（上传中不许重复触发）；没有原文件时退化为移除 */
function retrySupervisorAttachment(target: SupervisorAttachmentDraft) {
  if (target.status === 'uploading') return
  if (!target.file) {
    removeSupervisorAttachment(target)
    return
  }
  queueSupervisorAttachmentUpload(target)
}

/** 清空全部待发附件（组件卸载）：所有本地预览 objectURL 一并释放 */
function clearSupervisorAttachments() {
  for (const item of supervisorAttachments.value) {
    if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
  }
  supervisorAttachments.value = []
}

/**
 * 发送成功后：只清掉**随这条消息发出去**的 chips（并 revoke 预览）。
 *
 * 失败 / 还在排队的 chips 保留 —— 它们没进消息，直接丢掉会让用户失去重试机会。
 */
function clearSentSupervisorAttachments(sent: SupervisorAttachmentRef[]) {
  const sentKeys = new Set(sent.map((ref) => `${ref.kind}:${ref.attachmentId}`))
  const keep: SupervisorAttachmentDraft[] = []
  for (const item of supervisorAttachments.value) {
    const key = item.ref ? `${item.ref.kind}:${item.ref.attachmentId}` : ''
    if (item.status === 'ready' && key && sentKeys.has(key)) {
      if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
      continue
    }
    keep.push(item)
  }
  supervisorAttachments.value = keep
}

/** 打开系统文件选择框（已达上限时直接提示，不弹框） */
function openSupervisorFilePicker() {
  if (supervisorAttachments.value.length >= SUPERVISOR_ATTACHMENT_MAX) {
    toast.error(`最多 ${SUPERVISOR_ATTACHMENT_MAX} 个附件，先移除一些再加`)
    return
  }
  supervisorFileInputRef.value?.click()
}

/** 选择文件后：取 files 并清空 input.value（否则同一个文件第二次选不触发 change） */
function onSupervisorFilePicked(e: Event) {
  const input = e.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  if (input) input.value = ''
  addSupervisorFiles(files, 'picker')
}

/**
 * 粘贴：剪贴板里的图片（`clipboardData.items` 里 kind=file、type=image/*）→ 图片附件。
 *
 * 不 `preventDefault`：同一剪贴板同时带文字时，让 textarea 正常接收文字（图片另存附件）。
 * 从资源管理器复制文件时部分浏览器只填 `clipboardData.files`，这里两处都收。
 */
function onSupervisorPaste(e: ClipboardEvent) {
  const data = e.clipboardData
  if (!data) return
  const files: File[] = []
  const seen = new Set<string>()
  const push = (file: File | null) => {
    if (!file) return
    const key = `${file.name}:${file.size}:${file.type}`
    if (seen.has(key)) return
    seen.add(key)
    files.push(file)
  }
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind === 'file') push(item.getAsFile())
  }
  for (const file of Array.from(data.files ?? [])) push(file)
  if (!files.length) return
  addSupervisorFiles(files, 'paste')
}

/** 拖拽是否带文件（拖动选中的文字也会触发 dragenter，不能一律 preventDefault） */
function hasSupervisorFileDrag(e: DragEvent): boolean {
  const types = e.dataTransfer?.types
  if (!types) return false
  return Array.from(types).some((type) => type === 'Files')
}

/**
 * 拖拽高亮：`dragover` 在拖拽期间持续触发，用 400ms 定时器兜底清除。
 *
 * 不用 dragenter/dragleave 计数：子元素之间移动会反复 enter/leave，
 * 计数法很容易在高亮该灭的时候卡住；定时器对"拖出窗口/拖到别处"都稳。
 */
let supervisorDragTimer: number | undefined

function markSupervisorDragOver() {
  supervisorDragOver.value = true
  if (supervisorDragTimer !== undefined) window.clearTimeout(supervisorDragTimer)
  supervisorDragTimer = window.setTimeout(() => {
    supervisorDragTimer = undefined
    supervisorDragOver.value = false
  }, 400)
}

function clearSupervisorDragOver() {
  if (supervisorDragTimer !== undefined) {
    window.clearTimeout(supervisorDragTimer)
    supervisorDragTimer = undefined
  }
  supervisorDragOver.value = false
}

function onSupervisorDragEnter(e: DragEvent) {
  if (!hasSupervisorFileDrag(e)) return
  e.preventDefault()
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
  markSupervisorDragOver()
}
function onSupervisorDragOver(e: DragEvent) {
  if (!hasSupervisorFileDrag(e)) return
  e.preventDefault()
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
  markSupervisorDragOver()
}
function onSupervisorDrop(e: DragEvent) {
  if (!hasSupervisorFileDrag(e)) return
  e.preventDefault()
  clearSupervisorDragOver()
  addSupervisorFiles(e.dataTransfer?.files ?? null, 'drop')
}

/** 附件缓存 key（kind 也参与：同一 id 的 image/file 语义不同） */
function supervisorAttachmentKey(ref: SupervisorAttachmentRef): string {
  return `${ref.kind}:${ref.attachmentId}`
}

/**
 * 取附件字节（fetch + objectURL），按 `kind:attachmentId` 缓存。
 *
 * 模板渲染时直接调用：首次发起请求，之后命中缓存（loading 也复用，不重复请求）。
 * `force=true`（占位处点击重试）会重新拉，并在成功时 revoke 旧 objectURL。
 */
function ensureSupervisorAttachmentBlob(
  ref: SupervisorAttachmentRef,
  force = false,
): SupervisorAttachmentBlob {
  const key = supervisorAttachmentKey(ref)
  const cached = supervisorAttachmentBlobs[key]
  if (cached && (!force || cached.status === 'loading')) return cached
  supervisorAttachmentBlobs[key] = {
    status: 'loading',
    url: '',
    mediaType: ref.mediaType || '',
    error: '',
  }
  void (async () => {
    try {
      const blob = await fetchSupervisorAttachmentBlob(ref.attachmentId, ref.kind)
      if (supervisorDisposed) return
      const url = URL.createObjectURL(blob)
      // 先替换缓存（模板改用新 objectURL），再释放旧的，避免旧图在替换瞬间 404
      const previous = supervisorAttachmentBlobs[key]?.url
      supervisorAttachmentBlobs[key] = {
        status: 'ready',
        url,
        mediaType: blob.type || ref.mediaType || '',
        error: '',
        blob,
      }
      if (previous) URL.revokeObjectURL(previous)
    } catch (e) {
      if (supervisorDisposed) return
      supervisorAttachmentBlobs[key] = {
        status: 'error',
        url: '',
        mediaType: ref.mediaType || '',
        error: supervisorAttachmentProblem(e, '读取'),
      }
    }
  })()
  return supervisorAttachmentBlobs[key]
}

/** 模板入口：拿到缓存条目（必要时触发加载） */
function supervisorAttachmentView(ref: SupervisorAttachmentRef): SupervisorAttachmentBlob {
  return ensureSupervisorAttachmentBlob(ref)
}

/** 图片缩略图的 src（未就绪 → 空串，模板走占位） */
function supervisorImageUrl(ref: SupervisorAttachmentRef): string {
  const entry = supervisorAttachmentView(ref)
  return entry.status === 'ready' ? entry.url : ''
}

/** 图片缩略图 title：状态不同给的下一步动作不同（成功=看大图，失败=重试） */
function supervisorImageTitle(ref: SupervisorAttachmentRef): string {
  const status = supervisorAttachmentView(ref).status
  const base = `${ref.name || '图片'}${ref.bytes ? ` · ${fmtBytes(ref.bytes)}` : ''}`
  if (status === 'error') return `${base} · 加载失败，点击重试`
  if (status === 'loading') return `${base} · 加载中…`
  return `${base} · 点击查看大图`
}

/** 文件 chip title（点击下载） */
function supervisorFileTitle(ref: SupervisorAttachmentRef): string {
  return `${ref.name || '文件'}${ref.bytes ? ` · ${fmtBytes(ref.bytes)}` : ''} · 点击下载`
}

/** 打开大图预览；失败/未就绪时点击 = 重试加载（不给用户"死图"） */
function openSupervisorImagePreview(ref: SupervisorAttachmentRef) {
  const entry = supervisorAttachmentView(ref)
  if (entry.status === 'ready' && entry.url) {
    supervisorPreview.value = {
      url: entry.url,
      name: ref.name || '附件图片',
      ref,
    }
    return
  }
  if (entry.status === 'loading') return
  ensureSupervisorAttachmentBlob(ref, true)
  toast.info('图片没加载成功，正在重试…')
}

function closeSupervisorImagePreview() {
  supervisorPreview.value = null
}

/** Esc 关闭大图预览（挂在 document 上，避免焦点不在遮罩里时按 Esc 没反应） */
function onSupervisorPreviewKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape' || !supervisorPreview.value) return
  supervisorPreview.value = null
}

/**
 * 下载附件：fetch blob → 临时 `<a download>`。
 *
 * 不复用缓存 objectURL 做下载：缓存里那个正在给缩略图用，单独建/释放更干净
 * （下载是浏览器异步取流，延迟 10s 释放，避免刚点就失效）。
 */
async function downloadSupervisorAttachment(ref: SupervisorAttachmentRef) {
  const key = supervisorAttachmentKey(ref)
  try {
    const cached = supervisorAttachmentBlobs[key]
    const blob =
      cached?.blob ?? (await fetchSupervisorAttachmentBlob(ref.attachmentId, ref.kind))
    if (supervisorDisposed) return
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = ref.name || (ref.kind === 'image' ? 'image' : 'attachment')
    anchor.rel = 'noopener'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
  } catch (e) {
    toast.error(`附件下载失败：${supervisorAttachmentProblem(e, '下载')}`)
  }
}

/** 单条消息归一化（SSE `message` 事件用） */
function normalizeSupervisorMessage(raw: unknown): ChatMessage | null {
  return normalizeSupervisorMessages([raw])[0] ?? null
}

interface SupervisorHistory {
  items: ChatMessage[]
  nextAfter: number
  status: SupervisorStatus
  /** 本次历史窗口的起始 after（>0 表示还有更早的可按需补） */
  startAfter: number
}

/** 当前已加载的最早 seq（消息 + 工具 + 回合；0=空） */
function oldestSupervisorSeq(): number {
  let min = Number.POSITIVE_INFINITY
  for (const m of supervisorMessages.value) {
    if (!m.local && m.seq > 0 && m.seq < min) min = m.seq
  }
  for (const activity of supervisorActivities.value) {
    if (activity.seq > 0 && activity.seq < min) min = activity.seq
  }
  for (const turn of supervisorTurnEvents.value) {
    if (turn.seq > 0 && turn.seq < min) min = turn.seq
  }
  return Number.isFinite(min) ? min : 0
}

/**
 * 兼容路径（后端还没有 timeline 端点）：messages 只有 `after`，没有 before/tail。
 *
 * 若 state 的 seq 近似连续（last_seq ≈ message_count），直接从 `last_seq - 1000`
 * 开始，避免长会话把最早 1000 条当"近期"；否则从 0 开始。更早的历史由
 * 「加载更早」按 `after=oldest-200` 反推补一页（同样依赖 seq 连续）。
 */
async function fetchSupervisorLegacyHistory(
  lastSeq: number,
  messageCount: number,
): Promise<SupervisorHistory> {
  const denseSeq = lastSeq <= 0 || messageCount <= 0 || lastSeq <= messageCount * 2 + 32
  let cursor =
    denseSeq && lastSeq > SUPERVISOR_LEGACY_HISTORY_WINDOW
      ? lastSeq - SUPERVISOR_LEGACY_HISTORY_WINDOW
      : 0
  const startAfter = cursor
  let nextAfter = cursor
  let status: SupervisorStatus = 'unknown'
  const bySeq = new Map<number, ChatMessage>()
  for (let page = 0; page < SUPERVISOR_LEGACY_HISTORY_PAGES; page += 1) {
    const data = await getSupervisorMessages(cursor, SUPERVISOR_LEGACY_PAGE)
    if (!data || !Array.isArray(data.items)) break
    const rows = normalizeSupervisorMessages(data.items)
    for (const row of rows) bySeq.set(row.seq, row)
    const reported = Number(data.next_after)
    nextAfter = Math.max(nextAfter, Number.isFinite(reported) ? reported : 0, maxSupervisorSeq(rows))
    if (data.status) status = data.status
    if (!rows.length || nextAfter <= cursor) break
    if (lastSeq > 0 && nextAfter >= lastSeq) break
    cursor = nextAfter
  }
  const items = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
  return {
    items,
    nextAfter: Math.max(nextAfter, maxSupervisorSeq(items)),
    status,
    startAfter,
  }
}

/** 拉 timeline；本地 404 / 上游未实现（502 + details.upstream_status）→ 降级 messages */
async function fetchSupervisorTimelinePage(
  query: { after?: number; before?: number; limit?: number },
): Promise<SupervisorTimelinePage | null> {
  if (!supervisorTimelineAvailable.value) return null
  try {
    return await getSupervisorTimeline(query)
  } catch (e) {
    const http = errHttp(e)
    const details = writeErrorDetails(e)
    const upstream = Number(details?.upstream_status)
    // 本地后端没有该路由 = 404；上游运行时还没实现 timeline 时，代理会包成
    // 502 supervisor_upstream_error + details.upstream_status=404/405/501。
    const missing =
      http === 404 ||
      (http === 502 && (upstream === 404 || upstream === 405 || upstream === 501))
    if (missing) {
      supervisorTimelineAvailable.value = false
      return null
    }
    throw e
  }
}

/** has_more 兼容：契约字段缺失时按「本页满 + 还有更早」推断 */
function timelineHasMore(page: SupervisorTimelinePage, limit: number): boolean {
  if (typeof page.has_more === 'boolean') return page.has_more
  return Array.isArray(page.items) && page.items.length >= limit
}

/** 主对话流里当前可见的服务端消息数（不含系统通知与乐观消息） */
function countVisibleServerMessages(): number {
  return supervisorMessages.value.filter(
    (m) => !m.local && (m.role === 'assistant' || isSupervisorHumanMessage(m.human)),
  ).length
}

/**
 * 把一页 timeline 落进视图：
 * - message → 消息表（tail 整表替换，after/older 增量合并）；
 * - tool_call/tool_result → 同一套工具活动行（与流式渲染完全一致）；
 * - turn → 回合边界（渲染成「第 N 轮」轻分隔）。
 *
 * 返回主对话流新增的消息数（用于未读计数/滚动跟随）。
 */
function applyTimelinePage(
  page: SupervisorTimelinePage,
  mode: 'tail' | 'older' | 'after',
): number {
  const rows = normalizeSupervisorTimeline(page?.items)
  if (mode === 'tail') {
    supervisorActivities.value = []
    supervisorTurnEvents.value = []
    seenStreamSeqs.clear()
    activitySeq = 0
    activityMissingSeq = 0
  }
  const beforeVisible = countVisibleServerMessages()
  const messages = rows
    .map((row) => timelineMessageOf(row))
    .filter((m): m is ChatMessage => m !== null)
  mergeSupervisorMessages(
    {
      items: messages,
      next_after: Number(page?.next_after) || 0,
      has_more: page?.has_more,
      status: page?.status ?? 'unknown',
      session_id: page?.session_id ?? '',
    },
    { replace: mode === 'tail' },
  )
  for (const row of rows) {
    if (row.type === 'tool_call') {
      addSupervisorToolCall({
        seq: row.seq,
        turn: row.turn,
        name: row.name,
        argsText: row.argsText,
        callId: row.callId,
      })
    } else if (row.type === 'tool_result') {
      addSupervisorToolResult({
        seq: row.seq,
        turn: row.turn,
        name: row.name,
        outputText: row.outputText,
        isError: row.isError,
        callId: row.callId,
      })
    } else if (row.type === 'turn') {
      addSupervisorTurnEvent(row.seq, row.turn, row.action)
    }
  }
  trimSupervisorCache()
  return Math.max(0, countVisibleServerMessages() - beforeVisible)
}

/** 兼容路径落库：只有消息，没有工具/回合（后端未部署 timeline 时的已知缺口） */
function applyLegacyHistory(data: SupervisorHistory) {
  supervisorActivities.value = []
  supervisorTurnEvents.value = []
  seenStreamSeqs.clear()
  activitySeq = 0
  activityMissingSeq = 0
  mergeSupervisorMessages(
    {
      items: data.items,
      next_after: data.nextAfter,
      status: data.status,
      session_id: supervisorState.value?.session_id ?? '',
    },
    { replace: true },
  )
  supervisorNextAfter.value = Math.max(supervisorNextAfter.value, data.nextAfter)
  supervisorHasOlder.value = data.startAfter > 0
  if (data.status !== 'unknown') supervisorStatus.value = data.status
}

/** 重载时清掉上一轮的流式气泡与去重集合（历史已重新落库） */
function resetSupervisorLiveState() {
  supervisorStream.value = null
  supervisorCurrentTurn.value = null
  supervisorStreamError.value = ''
  supervisorStreamAttempts.value = 0
  seenDeltaKeys.clear()
  seenReasoningKeys.clear()
}

/**
 * 首屏 / 刷新 / 启动运行时之后：取 tail（100 条）→ 重开实时流。
 *
 * `stickToBottom=false` 用于"用户正在翻历史时手动刷新"：不强制滚到底，
 * 由 `refreshSupervisor()` 按刷新前的距底距离恢复阅读位置。
 */
async function loadSupervisor(full = true, stickToBottom = true) {
  if (supervisorDisposed) return
  const epoch = ++supervisorEpoch
  supervisorLoading.value = true
  supervisorLoadError.value = ''
  closeSupervisorStream()
  clearSupervisorReconnect()
  try {
    let stateRes: SupervisorState | null = null
    try {
      stateRes = await getSupervisorState()
    } catch (e) {
      // 主管消息可能仍可读：只有 503 才直接判"未启动"，其它错误降级继续
      if (isSupervisorDown(e)) throw e
    }
    if (epoch !== supervisorEpoch) return
    if (stateRes) {
      supervisorState.value = stateRes
      supervisorStatus.value = stateRes.status
      supervisorDown.value = false
    }
    resetSupervisorLiveState()
    supervisorNextAfter.value = 0
    // 每次整表刷新都重新探测 timeline（运行时升级后无需刷新页面即可恢复完整时间线）
    supervisorTimelineAvailable.value = true
    let page = await fetchSupervisorTimelinePage({ limit: SUPERVISOR_TIMELINE_PAGE })
    if (epoch !== supervisorEpoch) return
    // 会话明明有消息、timeline 却返回空页 → 视为该端点尚未回填历史，降级 messages，
    // 避免整页空白（后续本页生命周期内保持一致，避免消息/工具两套来源混排）。
    if (
      page &&
      Array.isArray(page.items) &&
      page.items.length === 0 &&
      (stateRes?.message_count ?? 0) > 0
    ) {
      supervisorTimelineAvailable.value = false
      page = null
    }
    if (page) {
      applyTimelinePage(page, 'tail')
      supervisorHasOlder.value = timelineHasMore(page, SUPERVISOR_TIMELINE_PAGE)
    } else {
      // 后端未部署 timeline：降级 messages（只有消息，工具/回合不补）
      const history = await fetchSupervisorLegacyHistory(
        stateRes?.last_seq ?? 0,
        stateRes?.message_count ?? 0,
      )
      if (epoch !== supervisorEpoch) return
      applyLegacyHistory(history)
    }
    supervisorUnread.value = 0
    supervisorDown.value = false
    supervisorLoadError.value = ''
    if (supervisorStatus.value === 'unknown' && stateRes) {
      supervisorStatus.value = stateRes.status
    }
    if (full && stickToBottom) await scrollSupervisorToBottom(true)
    connectSupervisorStream()
    if ((stateRes?.last_seq ?? 0) > maxSupervisorSeq()) {
      void catchUpSupervisor(stateRes?.last_seq)
    }
  } catch (e) {
    if (epoch !== supervisorEpoch) return
    if (isSupervisorDown(e)) {
      supervisorDown.value = true
      supervisorStatus.value = 'unknown'
      supervisorLoadError.value = ''
    } else {
      supervisorLoadError.value = supervisorProblem(e)
    }
  } finally {
    if (epoch === supervisorEpoch) supervisorLoading.value = false
  }
}

// ── SSE：连接 / 重连 / 事件处理 ─────────────────────────────────────────

function clearSupervisorReconnect() {
  if (supervisorReconnectTimer !== undefined) {
    window.clearTimeout(supervisorReconnectTimer)
    supervisorReconnectTimer = undefined
  }
}

function closeSupervisorStream() {
  if (supervisorCloseStream) {
    const close = supervisorCloseStream
    supervisorCloseStream = null
    close()
  }
  supervisorStreamPhase.value = 'idle'
}

/** 连接成功：清掉重连计时器，用 timeline 补拉一次做校准（重放事件按 seq 去重） */
function onSupervisorStreamOpen() {
  if (supervisorDisposed) return
  clearSupervisorReconnect()
  supervisorStreamPhase.value = 'open'
  supervisorStreamOpenedAt = Date.now()
  supervisorStreamError.value = ''
  void catchUpSupervisor()
}

function scheduleSupervisorReconnect() {
  clearSupervisorReconnect()
  const delay = Math.min(1_200 * Math.max(1, supervisorStreamAttempts.value), 6_000)
  supervisorReconnectTimer = window.setTimeout(() => {
    supervisorReconnectTimer = undefined
    if (supervisorDisposed || document.hidden) return
    connectSupervisorStream()
  }, delay)
}

/**
 * 打开（或重开）主管 SSE（fetch 优先，带桌面通道头）。
 *
 * `after` 始终取当前已加载最大 seq：断线重连时服务端只补新事件，配合 `onOpen` 的
 * timeline 补拉，既不丢消息也不重复气泡。fetch 不会自动重连，由这里按退避策略重开。
 */
function connectSupervisorStream() {
  if (supervisorDisposed || supervisorDown.value) return
  clearSupervisorReconnect()
  closeSupervisorStream()
  supervisorStreamOpenedAt = 0
  supervisorStreamPhase.value = 'connecting'
  supervisorCloseStream = openSupervisorStream({
    after: maxSupervisorSeq(),
    onOpen: onSupervisorStreamOpen,
    onEvent: handleSupervisorStreamEvent,
    onError: (error) => {
      if (supervisorDisposed) return
      // 稳定连接后偶发断线：重新计数；刚连上就断/从未连上：累计失败次数
      if (supervisorStreamOpenedAt > 0 && Date.now() - supervisorStreamOpenedAt > 10_000) {
        supervisorStreamAttempts.value = 0
      }
      supervisorStreamOpenedAt = 0
      supervisorStreamError.value = error.http ? `HTTP ${error.http}` : error.message
      supervisorStreamAttempts.value += 1
      if (supervisorStreamAttempts.value > SUPERVISOR_STREAM_RETRIES) {
        supervisorStreamPhase.value = 'failed'
        return
      }
      supervisorStreamPhase.value = 'reconnecting'
      scheduleSupervisorReconnect()
    },
  })
}

/** 连续失败后的手动入口；503 时复用「启动/重试运行时」流程 */
function retrySupervisorStream() {
  if (supervisorDown.value) {
    void startSupervisorFromChat()
    return
  }
  supervisorStreamAttempts.value = 0
  supervisorStreamError.value = ''
  connectSupervisorStream()
  void catchUpSupervisor()
}

/** `state` 快照合并（保留 title/runtime 等 timeline 接口不返回的字段） */
function applySupervisorStateEvent(event: SupervisorStreamEvent) {
  if (event.type !== 'state') return
  const prev = supervisorState.value
  const lastSeq = event.last_seq > 0 ? event.last_seq : prev?.last_seq ?? 0
  supervisorState.value = {
    session_id: event.session_id || prev?.session_id || '',
    title: prev?.title || '主管会话',
    status: event.status,
    message_count: event.message_count || prev?.message_count || 0,
    last_seq: lastSeq,
    updated_at: prev?.updated_at ?? null,
    runtime: prev?.runtime ?? null,
  }
  supervisorStatus.value = event.status
  supervisorDown.value = false
  if (lastSeq > maxSupervisorSeq()) void catchUpSupervisor(lastSeq)
}

function ensureSupervisorStreamBubble(turn?: number): SupervisorStreamBubble {
  const current = supervisorStream.value
  if (current) return current
  const next: SupervisorStreamBubble = {
    attemptId: '',
    turn: turn ?? supervisorCurrentTurn.value,
    step: null,
    text: '',
    reasoning: '',
    active: true,
    ended: '',
    baselineSeq: Math.floor(maxSupervisorSeq()),
    deltaCount: 0,
    startedAt: new Date().toISOString(),
  }
  supervisorStream.value = next
  return next
}

/** 工具参数/结果 → 可读文本（对象走 JSON，截断到 4000 字避免撑爆 DOM） */
function supervisorToolText(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    const text = JSON.stringify(value, null, 2)
    return text ?? String(value)
  } catch {
    return String(value)
  }
}

function clipSupervisorToolText(text: string): string {
  return text.length > 4000 ? `${text.slice(0, 4000)}…` : text
}

function nextToolOrderSeq(): number {
  activityMissingSeq += 1
  return maxSupervisorSeq() + 0.001 * activityMissingSeq
}

/** 回合结束时仍未收到 tool_result 的行收尾，避免一直显示「执行中…」 */
function finishPendingTools(reason = '回合结束，未收到工具结果') {
  for (const activity of supervisorActivities.value) {
    if (activity.done) continue
    activity.done = true
    if (!activity.outputFull) activity.outputFull = reason
  }
}

/** 把流式气泡里的思考挂到 durable 消息上（timeline 未带 reasoning 时兜底） */
function inheritSupervisorReasoning(seq: number, reasoning: string) {
  if (!reasoning.trim()) return
  const index = supervisorMessages.value.findIndex((m) => !m.local && m.seq === seq)
  if (index < 0) return
  const current = supervisorMessages.value[index]
  if (current.reasoning) return
  supervisorMessages.value[index] = { ...current, reasoning }
}

/** durable assistant 消息到达后，撤掉对应的流式气泡（按 seq/文本去重） */
function reconcileSupervisorStream(message: ChatMessage) {
  const bubble = supervisorStream.value
  if (!bubble || message.role !== 'assistant') return
  if (message.seq <= bubble.baselineSeq) return
  const streamText = bubble.text.trim()
  const durableText = message.text.trim()
  const textMatch =
    streamText.length > 0 &&
    (durableText === streamText ||
      durableText.startsWith(streamText) ||
      streamText.startsWith(durableText))
  if (bubble.ended === 'committed' || textMatch) {
    inheritSupervisorReasoning(message.seq, bubble.reasoning)
    supervisorStream.value = null
  }
}

/**
 * 补拉后校准气泡：断线期间回合可能已经 committed，durable 消息会随补拉到达，
 * 此时 active 气泡没有 assistant_end，需要按文本前缀/结束状态撤掉，避免重复气泡。
 */
function reconcileSupervisorStreamAgainstLoaded() {
  const bubble = supervisorStream.value
  if (!bubble) return
  const latest = [...supervisorMessages.value]
    .reverse()
    .find(
      (m) => !m.local && m.role === 'assistant' && m.seq > bubble.baselineSeq,
    )
  if (!latest) return
  const streamText = bubble.text.trim()
  const durableText = latest.text.trim()
  const textMatch =
    streamText.length > 0 &&
    (durableText === streamText ||
      durableText.startsWith(streamText) ||
      streamText.startsWith(durableText))
  if (bubble.ended === 'committed' || textMatch) {
    inheritSupervisorReasoning(latest.seq, bubble.reasoning)
    supervisorStream.value = null
  }
}

interface SupervisorToolCallInput {
  seq: number
  turn: number | null
  name: string
  argsText: string
  callId: string
  /** 是否来自实时 SSE（历史 timeline 翻页为 false） */
  live?: boolean
}

interface SupervisorToolResultInput {
  seq: number
  turn: number | null
  name: string
  outputText: string
  isError: boolean
  callId: string
  /** 是否来自实时 SSE（历史 timeline 翻页为 false） */
  live?: boolean
}

/** 工具行被「回合结束」补的占位结果（历史随后到达时允许重新打开） */
function isSyntheticToolEnd(text: string): boolean {
  return (
    text === '回合结束，未收到工具结果' || text === '回合已中断，未收到工具结果'
  )
}

/**
 * 建立 / 合并一条工具调用行。
 *
 * 历史 timeline 与流式 `tool_call` 共用：同一 call_id / 同一 seq / 同名同参数只建一行；
 * 若历史向前翻页先拿到 `tool_result`（result-only 行），这里把参数补回去，
 * 避免工具行重复或永远显示「执行中…」。
 */
function addSupervisorToolCall(input: SupervisorToolCallInput) {
  const name = input.name || 'tool'
  const keys: string[] = []
  if (input.seq > 0) keys.push(`call:${input.seq}`)
  if (input.callId) keys.push(`call:${input.callId}`)
  if (keys.some((key) => seenStreamSeqs.has(key))) return
  for (const key of keys) seenStreamSeqs.add(key)
  const seq = input.seq > 0 ? input.seq : nextToolOrderSeq()
  const turn = input.turn ?? supervisorCurrentTurn.value

  // 同名同参数：流式行 + 历史行（call_id 有无不定）合并成一行。
  // 只看 seq 相邻（<1）的情况，避免把同一回合里重复调用同一工具（参数相同）误并。
  if (input.argsText) {
    const same = supervisorActivities.value.find(
      (row) =>
        row.name === name &&
        row.argsFull === input.argsText &&
        (!row.callId || !input.callId || row.callId === input.callId) &&
        (input.seq <= 0 || row.liveNoSeq || Math.abs(row.seq - input.seq) < 1),
    )
    if (same) {
      if (input.callId) same.callId = input.callId
      if (input.seq > 0) {
        same.seq = Math.min(same.seq, input.seq)
        same.liveNoSeq = false
      }
      same.turn = turn ?? same.turn
      if (same.done && isSyntheticToolEnd(same.outputFull)) {
        same.outputFull = ''
        same.isError = false
        same.done = false
      }
      return
    }
  }

  const orphan = supervisorActivities.value.find(
    (row) =>
      row.done &&
      row.name === name &&
      !row.argsFull &&
      (!input.callId || !row.callId || row.callId === input.callId) &&
      (input.seq <= 0 || row.seq >= seq),
  )
  if (orphan) {
    orphan.seq = Math.min(orphan.seq, seq)
    orphan.liveNoSeq = input.seq <= 0
    orphan.argsFull = input.argsText
    orphan.callId = input.callId || orphan.callId
    orphan.turn = turn ?? orphan.turn
    // 不把历史行标成 live：它的 startedAt 是页面加载时间，算耗时会失真
    return
  }

  supervisorActivities.value.push({
    id: `tool-${++activitySeq}`,
    seq,
    turn,
    name,
    argsFull: input.argsText,
    outputFull: '',
    isError: false,
    done: false,
    startedAt: new Date().toISOString(),
    callId: input.callId || undefined,
    liveNoSeq: input.seq <= 0,
    live: input.live === true,
  })
}

/** 工具结果：按 call_id / 同名未完成行合并；先于调用到达时建 result-only 行 */
function addSupervisorToolResult(input: SupervisorToolResultInput) {
  const name = input.name || 'tool'
  const keys: string[] = []
  if (input.seq > 0) keys.push(`result:${input.seq}`)
  if (input.callId) keys.push(`result:${input.callId}`)
  if (keys.some((key) => seenStreamSeqs.has(key))) return
  for (const key of keys) seenStreamSeqs.add(key)
  const seq = input.seq > 0 ? input.seq : nextToolOrderSeq()
  const turn = input.turn ?? supervisorCurrentTurn.value

  if (input.seq <= 0) {
    const duplicate = supervisorActivities.value.find(
      (row) => row.done && row.name === name && row.outputFull === input.outputText,
    )
    if (duplicate) return
  }

  let target: ToolActivity | undefined
  if (input.callId) {
    for (let i = supervisorActivities.value.length - 1; i >= 0; i -= 1) {
      if (supervisorActivities.value[i].callId === input.callId) {
        target = supervisorActivities.value[i]
        break
      }
    }
  }
  if (!target) {
    for (let i = supervisorActivities.value.length - 1; i >= 0; i -= 1) {
      const row = supervisorActivities.value[i]
      if (!row.done && row.name === name) {
        target = row
        break
      }
    }
  }
  // 名字对不上（上游重命名/结果先到）时合并到最近一个未完成的调用
  if (!target) {
    for (let i = supervisorActivities.value.length - 1; i >= 0; i -= 1) {
      const row = supervisorActivities.value[i]
      if (!row.done) {
        target = row
        break
      }
    }
  }
  // 回合结束时被占位收尾的同名行：真实结果到达后覆盖占位文本
  if (!target) {
    for (let i = supervisorActivities.value.length - 1; i >= 0; i -= 1) {
      const row = supervisorActivities.value[i]
      if (row.name === name && isSyntheticToolEnd(row.outputFull)) {
        target = row
        break
      }
    }
  }
  if (target) {
    target.outputFull = input.outputText
    target.isError = input.isError
    target.done = true
    if (!target.callId && input.callId) target.callId = input.callId
    // 实时行补上完成时刻 → 工具行可显示耗时；历史行没有可信起点，不设 finishedAt
    if (target.live && !target.finishedAt) target.finishedAt = new Date().toISOString()
    return
  }
  supervisorActivities.value.push({
    id: `tool-${++activitySeq}`,
    seq,
    turn,
    name,
    argsFull: '',
    outputFull: input.outputText,
    isError: input.isError,
    done: true,
    startedAt: new Date().toISOString(),
    callId: input.callId || undefined,
    liveNoSeq: input.seq <= 0,
    live: input.live === true,
    ...(input.live ? { finishedAt: new Date().toISOString() } : {}),
  })
}

/** 回合边界：历史 timeline 与流式 `turn` 共用，同一 seq+action 只记一次 */
function addSupervisorTurnEvent(seq: number, turn: number | null, action: string) {
  if (turn === null || !Number.isFinite(turn) || turn <= 0) return
  const resolved: 'start' | 'end' = action === 'end' ? 'end' : 'start'
  if (seq > 0) {
    const key = `turn:${seq}:${resolved}`
    if (seenStreamSeqs.has(key)) return
    seenStreamSeqs.add(key)
  }
  const actualSeq = seq > 0 ? seq : nextToolOrderSeq()
  const duplicate = supervisorTurnEvents.value.some(
    (row) => row.seq === actualSeq && row.turn === turn && row.action === resolved,
  )
  if (duplicate) return
  supervisorTurnEvents.value.push({ seq: actualSeq, turn, action: resolved })
  supervisorTurnEvents.value.sort((a, b) => a.seq - b.seq)
  // 只在回合前进时更新：向前翻历史（older 页）不应把当前回合号拉回去
  if (resolved === 'start' && (supervisorCurrentTurn.value === null || turn >= supervisorCurrentTurn.value)) {
    supervisorCurrentTurn.value = turn
  }
}

function handleSupervisorToolCall(event: Extract<SupervisorStreamEvent, { type: 'tool_call' }>) {
  addSupervisorToolCall({
    seq: event.seq ?? 0,
    turn: event.turn ?? supervisorCurrentTurn.value,
    name: event.name || 'tool',
    argsText: clipSupervisorToolText(supervisorToolText(event.arguments)),
    callId: event.call_id || '',
    live: true,
  })
}

function handleSupervisorToolResult(
  event: Extract<SupervisorStreamEvent, { type: 'tool_result' }>,
) {
  addSupervisorToolResult({
    seq: event.seq ?? 0,
    turn: event.turn ?? supervisorCurrentTurn.value,
    name: event.name || 'tool',
    outputText: clipSupervisorToolText(supervisorToolText(event.output)),
    isError: event.is_error === true,
    callId: event.call_id || '',
    live: true,
  })
}

/** SSE 事件总入口：只处理已知 type（API 层已过滤未知事件） */
function handleSupervisorStreamEvent(event: SupervisorStreamEvent) {
  if (supervisorDisposed) return
  switch (event.type) {
    case 'state':
      applySupervisorStateEvent(event)
      break
    case 'status': {
      supervisorStatus.value = event.status
      if (event.status === 'idle') {
        finishPendingTools()
        if (supervisorStream.value?.active) {
          supervisorStream.value = {
            ...supervisorStream.value,
            active: false,
            ended: 'committed',
          }
        }
        if (
          supervisorStream.value &&
          !supervisorStream.value.text.trim() &&
          !supervisorStream.value.reasoning.trim()
        ) {
          supervisorStream.value = null
        }
        void catchUpSupervisor()
      }
      break
    }
    case 'assistant_start': {
      if (
        event.turn !== undefined &&
        Number.isFinite(event.turn) &&
        (supervisorCurrentTurn.value === null || event.turn >= supervisorCurrentTurn.value)
      ) {
        supervisorCurrentTurn.value = event.turn
      }
      const current = supervisorStream.value
      if (current && event.attempt_id && current.attemptId === event.attempt_id) {
        // 重连重放：同一个 attempt 不重建气泡，也不清 delta 去重集合
        if (event.turn !== undefined) current.turn = event.turn
        break
      }
      seenDeltaKeys.clear()
      seenReasoningKeys.clear()
      supervisorStream.value = {
        attemptId: event.attempt_id || '',
        turn: event.turn ?? supervisorCurrentTurn.value,
        step: event.step ?? null,
        text: '',
        reasoning: '',
        active: true,
        ended: '',
        baselineSeq: Math.floor(maxSupervisorSeq()),
        deltaCount: 0,
        startedAt: new Date().toISOString(),
      }
      break
    }
    case 'assistant_delta': {
      // 只对「(index,text) 完全相同」的重放去重：不能只按 index，否则后端若把
      // index 当作内容块下标（多段都是 0）会把同一段之后的所有增量都吞掉。
      if (event.index !== undefined) {
        const key = `${event.index}\u0000${event.text}`
        if (seenDeltaKeys.has(key)) break
        seenDeltaKeys.add(key)
      }
      const bubble = ensureSupervisorStreamBubble()
      bubble.text += event.text
      bubble.deltaCount += 1
      break
    }
    case 'reasoning_delta': {
      if (event.index !== undefined) {
        const key = `${event.index}\u0000${event.text}`
        if (seenReasoningKeys.has(key)) break
        seenReasoningKeys.add(key)
      }
      const bubble = ensureSupervisorStreamBubble()
      bubble.reasoning += event.text
      break
    }
    case 'assistant_end': {
      const bubble = supervisorStream.value
      if (event.seq !== undefined) {
        const key = `end:${event.seq}`
        if (seenStreamSeqs.has(key)) break
        seenStreamSeqs.add(key)
      }
      if (!bubble) {
        if (event.outcome === 'committed') void catchUpSupervisor()
        break
      }
      bubble.active = false
      bubble.ended = event.outcome
      finishPendingTools(
        event.outcome === 'abandoned' ? '回合已中断，未收到工具结果' : undefined,
      )
      if (event.outcome === 'committed') {
        // 真实事件顺序可能是 message → assistant_end：durable 消息已在列表里时立即撤气泡
        reconcileSupervisorStreamAgainstLoaded()
        void catchUpSupervisor()
      } else if (!bubble.text.trim() && !bubble.reasoning.trim()) {
        supervisorStream.value = null
      }
      break
    }
    case 'message': {
      // durable 消息必须有正 seq：0 会把所有消息挤到同一条并污染排序
      if (!Number.isFinite(event.seq) || event.seq <= 0) break
      const message = normalizeSupervisorMessage({
        seq: event.seq,
        role: event.role,
        text: event.text,
        at: event.at,
        turn: event.turn,
        kind: event.kind,
        human: event.human,
        source: event.source,
        reasoning: event.reasoning,
        interrupted: event.interrupted,
        // 流式 durable 消息也带附件（契约）；API 层已把 wire 形态归一成扁平 ref
        ...(event.attachments?.length ? { attachments: event.attachments } : {}),
      })
      if (!message) break
      if (
        typeof message.turn === 'number' &&
        (supervisorCurrentTurn.value === null || message.turn >= supervisorCurrentTurn.value)
      ) {
        supervisorCurrentTurn.value = message.turn
      }
      const beforeMax = maxSupervisorSeq()
      const stick = supervisorShouldStick()
      const beforeVisible = countVisibleServerMessages()
      mergeSupervisorMessages({
        items: [message],
        next_after: Math.max(message.seq, supervisorNextAfter.value),
        status: supervisorStatus.value,
        session_id: supervisorState.value?.session_id || '',
      })
      reconcileSupervisorStream(message)
      const addedVisible = Math.max(0, countVisibleServerMessages() - beforeVisible)
      // 系统通知（human=false）不进入主对话流，也不触发「新消息」气泡
      if (addedVisible > 0 && message.seq > beforeMax) {
        if (stick) void scrollSupervisorToBottom()
        else supervisorUnread.value += addedVisible
      }
      break
    }
    case 'tool_call':
      handleSupervisorToolCall(event)
      break
    case 'tool_result':
      handleSupervisorToolResult(event)
      break
    case 'turn':
      addSupervisorTurnEvent(event.seq ?? 0, event.turn, event.action)
      break
    case 'error':
      // 后端在流开始后掉线时会补一条 error（HTTP 状态码已发）；随后 onerror 会重连
      supervisorStreamError.value = event.message || event.code || '实时流出错'
      break
    default:
      break
  }
}

/**
 * timeline 补拉（重连校准 / state.last_seq 比本地大时）。
 *
 * 从当前最大 seq 起按 `after` 最多翻 10 页；timeline 与流式 durable 事件按 seq 去重。
 * 后端未部署 timeline 时降级 messages（只有消息，工具/回合不补）。
 * 不轮询：只在 onOpen、state 事件、assistant_end committed、running→idle 时各触发一次。
 */
async function catchUpSupervisor(targetSeq?: number) {
  if (supervisorDisposed || supervisorCatchUpRunning) return
  const epoch = supervisorEpoch
  supervisorCatchUpRunning = true
  try {
    let after = Math.floor(maxSupervisorSeq())
    let target = targetSeq ?? supervisorState.value?.last_seq ?? after
    let added = 0

    // 主路径：timeline（消息 + 工具 + 回合）
    for (let page = 0; page < SUPERVISOR_CATCHUP_PAGES; page += 1) {
      if (!supervisorTimelineAvailable.value) break
      // after=0 时不要发最早一页（会从会话开头翻），直接取 tail 最新一页
      const data = await fetchSupervisorTimelinePage(
        after > 0
          ? { after, limit: SUPERVISOR_TIMELINE_PAGE }
          : { limit: SUPERVISOR_TIMELINE_PAGE },
      )
      if (supervisorDisposed || epoch !== supervisorEpoch) return
      if (!data) break
      added += applyTimelinePage(data, 'after')
      reconcileSupervisorStreamAgainstLoaded()
      const next = Math.max(Number(data.next_after) || 0, Math.floor(maxSupervisorSeq()))
      if (!data.items?.length || next <= after) break
      after = next
      // state 事件可能在补拉期间又推进了 last_seq：没有显式目标时每轮刷新目标
      if (targetSeq === undefined) {
        target = Math.max(target, supervisorState.value?.last_seq ?? 0)
      }
      if (after >= target) break
    }

    // 兼容路径：后端没有 timeline（404）→ messages 增量
    if (!supervisorTimelineAvailable.value) {
      for (let page = 0; page < SUPERVISOR_CATCHUP_PAGES; page += 1) {
        const data = await getSupervisorMessages(after, SUPERVISOR_LEGACY_PAGE)
        if (supervisorDisposed || epoch !== supervisorEpoch) return
        if (!data || !Array.isArray(data.items)) break
        const beforeVisible = countVisibleServerMessages()
        mergeSupervisorMessages(data)
        reconcileSupervisorStreamAgainstLoaded()
        added += Math.max(0, countVisibleServerMessages() - beforeVisible)
        const next = Math.max(Number(data.next_after) || 0, Math.floor(maxSupervisorSeq()))
        if (!data.items.length || next <= after) break
        after = next
        if (targetSeq === undefined) {
          target = Math.max(target, supervisorState.value?.last_seq ?? 0)
        }
        if (after >= target) break
      }
    }

    if (added > 0) {
      if (supervisorShouldStick()) void scrollSupervisorToBottom()
      else supervisorUnread.value += added
    }
    supervisorDown.value = false
    supervisorLoadError.value = ''
  } catch (e) {
    // 静默：流本身有重连提示；手动刷新走 loadSupervisor()
    if (epoch === supervisorEpoch && isSupervisorDown(e)) supervisorStatus.value = 'unknown'
  } finally {
    supervisorCatchUpRunning = false
  }
}

/**
 * 「加载更早」：timeline 用 `before=<当前最早 seq>` 向前翻一页（`has_more` 判断）；
 * 后端未部署 timeline 时退回 messages 的 `after=oldest-200` 反推（依赖 seq 连续）。
 * 到达 2000 条缓存上限后停止加载（不再请求）。
 */
async function showEarlierSupervisor() {
  if (supervisorOlderLoading.value || !supervisorCanShowEarlier.value) return
  const epoch = supervisorEpoch
  const el = supervisorMessagesRef.value
  const distanceFromBottom = el ? el.scrollHeight - el.scrollTop : 0
  const oldest = oldestSupervisorSeq()
  if (oldest <= 1) {
    supervisorHasOlder.value = false
    return
  }
  if (supervisorCacheCount.value + supervisorEarlierPageSize.value > SUPERVISOR_MAX_KEEP) return
  supervisorOlderLoading.value = true
  try {
    const pageSize = supervisorEarlierPageSize.value
    if (supervisorTimelineAvailable.value) {
      const data = await fetchSupervisorTimelinePage({
        before: oldest,
        limit: pageSize,
      })
      if (supervisorDisposed || epoch !== supervisorEpoch) return
      if (!data) {
        supervisorHasOlder.value = false
        return
      }
      applyTimelinePage(data, 'older')
      const newOldest = oldestSupervisorSeq()
      supervisorHasOlder.value =
        timelineHasMore(data, pageSize) &&
        newOldest > 0 &&
        newOldest < oldest &&
        newOldest > 1
    } else {
      const data = await getSupervisorMessages(
        Math.max(0, oldest - pageSize),
        pageSize,
      )
      if (
        supervisorDisposed ||
        epoch !== supervisorEpoch ||
        !data ||
        !Array.isArray(data.items)
      ) {
        return
      }
      mergeSupervisorMessages(data)
      const newOldest = oldestSupervisorSeq()
      supervisorHasOlder.value = newOldest > 0 && newOldest < oldest && newOldest > 1
    }
    await nextTick()
    if (el) el.scrollTop = Math.max(0, el.scrollHeight - distanceFromBottom)
  } catch (e) {
    supervisorLoadError.value = supervisorProblem(e)
  } finally {
    supervisorOlderLoading.value = false
  }
}

const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms))

/** 启动/重启运行时后**有上限地探测** state（最多 ~8s），等主管会话端点可用；不是聊天轮询 */
async function waitSupervisorReady(attempts = 8): Promise<boolean> {
  for (let i = 0; i < attempts; i += 1) {
    await sleep(i === 0 ? 600 : 1_100)
    if (supervisorDisposed) return false
    try {
      const state = await getSupervisorState()
      supervisorState.value = state
      supervisorStatus.value = state.status
      supervisorDown.value = false
      return true
    } catch (e) {
      if (!isSupervisorDown(e)) return false
    }
  }
  return false
}

/** 503 入口：复用 startRuntime；启动后再等 state 可用并重载历史 */
async function startSupervisorFromChat() {
  if (runtimeActing.value || supervisorStarting.value) return
  supervisorStarting.value = true
  try {
    if (!runtime.value?.running) {
      const ok = await doStart()
      if (!ok || supervisorDisposed) return
    }
    await waitSupervisorReady()
    if (supervisorDisposed) return
    await loadSupervisor(true)
    if (!supervisorDown.value) supervisorSendError.value = ''
  } finally {
    supervisorStarting.value = false
    // doStart 自己维护 runtimeActing；这里只兜底刷新一次运行时徽标
    if (!supervisorDisposed) void loadStatus(true)
  }
}

/**
 * 发送：乐观插入 → POST → 等 SSE 事件；失败移除乐观气泡并保留草稿/附件（不再轮询）。
 *
 * 附件：只带**已上传成功**的 ref（`supervisorReadyAttachments`），纯附件消息（text 空）也发；
 * 成功后清空 chips，失败保留（可重试/删掉再发）。
 */
async function sendSupervisorDraft() {
  if (!supervisorCanSend.value) return
  const text = supervisorDraft.value.trim()
  const refs = supervisorReadyAttachments.value.slice()
  if (!text && !refs.length) return
  const baseline = maxSupervisorSeq()
  const localKey = localSeq--
  const pending: ChatMessage = {
    seq: localKey,
    role: 'user',
    text,
    at: new Date().toISOString(),
    human: true,
    local: 'pending',
    baselineSeq: baseline,
    ...(refs.length ? { attachments: refs } : {}),
  }
  supervisorMessages.value.push(pending)
  supervisorDraft.value = ''
  supervisorSendError.value = ''
  supervisorSending.value = true
  supervisorAtBottom.value = true
  await scrollSupervisorToBottom(true)
  try {
    const result = await sendSupervisorMessage({
      text,
      attachments: refs.length ? refs : undefined,
    })
    if (supervisorDisposed) return
    if (!result || result.accepted === false) throw new Error('主管没有接受这条消息')
    // SSE 的 durable message 可能已经先到：有回显就删掉乐观占位，避免重复气泡。
    const echoed = supervisorMessages.value.some(
      (m) =>
        !m.local &&
        m.role === 'user' &&
        isSupervisorHumanMessage(m.human) &&
        m.seq > baseline &&
        supervisorEchoMatches(m, pending),
    )
    if (echoed) {
      supervisorMessages.value = supervisorMessages.value.filter((m) => m.seq !== localKey)
    } else {
      const idx = supervisorMessages.value.findIndex((m) => m.seq === localKey)
      if (idx >= 0) {
        // 不要直接改 push 进去的原始对象：数组里的元素是响应式代理，换一个新对象才触发更新
        supervisorMessages.value[idx] = { ...supervisorMessages.value[idx], local: 'sent' }
      }
    }
    if (result.status === 'idle' || result.status === 'running') {
      supervisorStatus.value = result.status
    }
    // 附件已随消息落库：清掉这批 chips（失败/排队的保留，可重试）
    if (refs.length) clearSentSupervisorAttachments(refs)
    // 流没连上（后端未升级/网络失败）时，发完立刻重开一次，不等下一次定时重试
    if (supervisorStreamPhase.value === 'idle' || supervisorStreamPhase.value === 'failed') {
      supervisorStreamAttempts.value = 0
      connectSupervisorStream()
    }
  } catch (e) {
    supervisorMessages.value = supervisorMessages.value.filter((m) => m.seq !== localKey)
    if (!supervisorDraft.value.trim()) supervisorDraft.value = text
    const emptyTextOnly =
      refs.length > 0 &&
      !text &&
      errHttp(e) === 400 &&
      writeErrorDetails(e)?.reason === 'empty_text'
    if (emptyTextOnly) {
      // 契约允许"只有附件"的消息，但后端代理（2026-11）仍要求 text 非空：
      // 不替用户编造正文，明确告知并保留附件 chips 让其补一句再发。
      supervisorSendError.value =
        '后端暂时不接受纯附件消息（text 为空）：加一句说明再发，或让后端放开 empty_text 校验'
    } else if (isSupervisorDown(e)) {
      supervisorDown.value = true
      supervisorSendError.value = '主管运行未启动：先启动运行时，再发一次'
    } else {
      supervisorSendError.value = `发送失败：${supervisorProblem(e)}`
    }
    toast.error(supervisorSendError.value)
    await scrollSupervisorToBottom(true)
  } finally {
    supervisorSending.value = false
    void nextTick(() => supervisorInputRef.value?.focus())
  }
}

/** 中断当前回合：结果由 assistant_end(abandoned) / status(idle) 收尾，UI 不臆造 */
async function interruptSupervisorRun() {
  if (supervisorInterrupting.value) return
  supervisorInterrupting.value = true
  supervisorSendError.value = ''
  try {
    const result = await interruptSupervisor()
    if (supervisorDisposed) return
    if (result?.status === 'idle' || result?.status === 'running') {
      supervisorStatus.value = result.status
    }
    toast.info('已请求中断主管当前回合')
  } catch (e) {
    if (supervisorDisposed) return
    const http = errHttp(e)
    if (http === 501) {
      supervisorSendError.value = '当前运行时还没实现主管中断接口（501），只能等本轮结束'
    } else if (isSupervisorDown(e)) {
      supervisorDown.value = true
      supervisorSendError.value = '主管运行未启动，无法中断'
    } else {
      supervisorSendError.value = `中断失败：${supervisorProblem(e)}`
    }
    toast.error(supervisorSendError.value)
  } finally {
    supervisorInterrupting.value = false
  }
}

function onSupervisorKeydown(e: KeyboardEvent) {
  if (e.key !== 'Enter') return
  // 中文输入法选词时的 Enter 不发送
  if (e.isComposing || e.keyCode === 229) return
  // Shift+Enter 换行；Enter / Ctrl+Enter / Cmd+Enter 发送
  if (e.shiftKey && !e.ctrlKey && !e.metaKey) return
  e.preventDefault()
  void sendSupervisorDraft()
}

/**
 * 刷新：重新拉 timeline。
 *
 * 停留在底部 → 刷新后仍回到底部；正在翻历史 → 按"距底部距离"恢复阅读位置，
 * 不把用户从正在看的那条消息上弹走（tail 重取后绝对 scrollTop 已经失效）。
 */
async function refreshSupervisor() {
  if (supervisorSending.value || supervisorStarting.value) return
  const box = supervisorMessagesRef.value
  const stick = supervisorShouldStick()
  const distanceFromBottom = box
    ? Math.max(0, box.scrollHeight - box.scrollTop - box.clientHeight)
    : 0
  const beforeCount = countVisibleServerMessages()
  supervisorSendError.value = ''
  await Promise.allSettled([loadSupervisor(true, stick), loadStatus(true)])
  if (supervisorDisposed || stick) return
  await nextTick()
  const restored = supervisorMessagesRef.value
  if (!restored) return
  restored.scrollTop = Math.max(
    0,
    restored.scrollHeight - restored.clientHeight - distanceFromBottom,
  )
  const remaining = restored.scrollHeight - restored.scrollTop - restored.clientHeight
  supervisorAtBottom.value = remaining < 72
  // 刷新期间补回来的新消息仍要给出「↓ N 条」提示（loadSupervisor 会清零未读）
  const added = Math.max(0, countVisibleServerMessages() - beforeCount)
  if (added > 0 && !supervisorAtBottom.value) supervisorUnread.value += added
}

/** 回到前台：断掉的流重开、并用 timeline 校准一次（不做定时轮询） */
function onVisibilityChange() {
  if (document.hidden || supervisorDisposed) return
  if (supervisorLoading.value || supervisorDown.value) return
  if (
    supervisorStreamPhase.value === 'idle' ||
    supervisorStreamPhase.value === 'failed' ||
    supervisorStreamPhase.value === 'reconnecting'
  ) {
    supervisorStreamAttempts.value = 0
    connectSupervisorStream()
  }
  void catchUpSupervisor()
}

// 状态/流式文本/工具行变化时跟随到底部（跟随开关开 + 用户本来就在底部）
watch(supervisorStatus, () => {
  if (supervisorShouldStick()) void scrollSupervisorToBottom()
})
watch(
  () => supervisorStream.value?.text.length ?? 0,
  () => {
    if (supervisorShouldStick()) void scrollSupervisorToBottom()
  },
)
watch(
  () => supervisorMessages.value.length,
  () => {
    if (supervisorShouldStick()) void scrollSupervisorToBottom()
  },
)
watch(
  () => supervisorActivities.value.length,
  () => {
    if (supervisorShouldStick()) void scrollSupervisorToBottom()
  },
)

// ───────────────────────── 2. 运行状态（降级为一行） ─────────────────────────

const runtime = ref<RuntimeStatus | null>(null)
const health = ref<RuntimeHealth | null>(null)
const watchdog = ref<WatchdogStatus | null>(null)
const statusLoading = ref(true)
const statusError = ref('')
const statusAt = ref('')
const runtimeActing = ref(false)
let statusInFlight = false

/**
 * 运行状态四态：未运行 / paused / ready / 启动中·未就绪。
 *
 * 与页头徽标同源（都是 agent_runtime 的 status+health），这里给出"下一步做什么"的说明。
 */
const runtimeState = computed<{ label: string; tone: Tone; detail: string }>(() => {
  if (!runtime.value) {
    return {
      label: statusLoading.value ? '读取中' : '不可读',
      tone: statusLoading.value ? 'muted' : 'bad',
      detail: statusError.value || '正在读取运行时状态',
    }
  }
  if (!runtime.value.running) {
    return {
      label: '未运行',
      tone: 'muted',
      detail: 'AI 运行时未启动：公司流程暂停，但公司库、证据、审计与历史决策仍可查看',
    }
  }
  if (health.value?.paused) {
    return {
      label: 'paused',
      tone: 'warn',
      detail: '运行时已暂停（paused=true）：恢复前不会继续调度',
    }
  }
  if (runtime.value.ready && health.value?.ready) {
    return { label: 'ready', tone: 'ok', detail: '运行时就绪：AI 正在调度公司流程' }
  }
  return {
    label: '启动中 / 未就绪',
    tone: 'warn',
    detail: runtime.value.detail || health.value?.detail || '管理 API 还没返回 ready（可能正在启动）',
  }
})

/** 看门狗摘要（守护线程 + 最近一次动作） */
const watchdogSummary = computed<{ label: string; tone: Tone; detail: string }>(() => {
  const w = watchdog.value
  if (!w) return { label: '—', tone: 'muted', detail: '未读到看门狗状态' }
  if (!w.installed) {
    return {
      label: '未安装',
      tone: 'muted',
      detail: '没有守护：AI 意外退出不会自动拉起（在「设置/诊断」安装）',
    }
  }
  if (w.running === false) {
    return { label: '未运行', tone: 'warn', detail: '看门狗已安装但守护线程没跑（去「设置/诊断」检查）' }
  }
  const last = w.last_result
  const at = last?.at || last?.last_action_at
  return {
    label: last ? watchdogActionLabel(last.action) : '守护中',
    tone: last ? watchdogActionTone(last.action) : 'ok',
    detail: `${w.auto_start ? '自动拉起已开' : '自动拉起已关'}${at ? ` · 最近判定 ${fmtRelTime(at)}` : ''}`,
  }
})

/** 管理 API 负载摘要（running / queued / maxWorkers） */
const loadText = computed(() => {
  const load = health.value?.load
  if (!load) return ''
  const parts: string[] = []
  if (typeof load.running === 'number') parts.push(`运行 ${load.running}`)
  if (typeof load.queued === 'number') parts.push(`排队 ${load.queued}`)
  if (typeof load.maxWorkers === 'number') parts.push(`并发 ${load.maxWorkers}`)
  return parts.join(' · ')
})

/** 运行时一行状态（与聊天区不重复：这里只说进程/就绪，不说主管回合） */
const runtimeLineLabel = computed(() => {
  if (!runtime.value) return statusLoading.value ? '读取中…' : '不可读'
  if (!runtime.value.running) return '未启动'
  if (health.value?.paused) return '已暂停'
  if (runtime.value.ready && health.value?.ready) return '运行中'
  return '启动中 / 未就绪'
})

const runtimeDetailTitle = computed(() =>
  [runtimeState.value.detail, loadText.value, statusAt.value ? `状态更新 ${fmtTime(statusAt.value)}` : '']
    .filter(Boolean)
    .join('\n'),
)

const supervisorDownTitle = computed(() =>
  runtime.value?.running ? '主管会话还不可用' : '主管运行未启动',
)

const supervisorDownDetail = computed(() =>
  runtime.value?.running
    ? '运行时进程在，但主管会话端点暂时没就绪（可能正在启动）。稍后重试，或重启运行时。'
    : '运行时没启动，消息发不出去；公司库、证据、审计与历史决策仍可查看。',
)

/** setup 阻塞项（对象/字符串都归成一行可读文本） */
const setupProblem = computed(() => {
  const problem = health.value?.setup_problem
  if (!problem) return ''
  if (typeof problem === 'string') return problem
  if (typeof problem === 'object') {
    const row = problem as Record<string, unknown>
    const code = typeof row.code === 'string' ? row.code : ''
    const detail = typeof row.detail === 'string' ? row.detail : ''
    return [code, detail].filter(Boolean).join('：') || '存在 setup 阻塞项（详见「设置/诊断」）'
  }
  return String(problem)
})

async function loadStatus(silent = false) {
  if (statusInFlight) return
  statusInFlight = true
  if (!silent) statusLoading.value = true
  const [st, hs, wd] = await Promise.allSettled([
    getRuntimeStatus(),
    getRuntimeHealth(),
    getWatchdogStatus(),
  ])
  if (st.status === 'fulfilled') {
    runtime.value = st.value
    statusError.value = ''
  } else {
    runtime.value = null
    statusError.value = errLabel(st.reason)
  }
  health.value = hs.status === 'fulfilled' ? hs.value : null
  watchdog.value = wd.status === 'fulfilled' ? wd.value : null
  statusAt.value = new Date().toISOString()
  statusInFlight = false
  statusLoading.value = false
}

async function doStart(): Promise<boolean> {
  if (runtimeActing.value) return false
  runtimeActing.value = true
  try {
    const r = await startRuntime()
    toast.success(
      r.profile_created
        ? `AI 运行时已启动（新建 profile ${r.profile}）`
        : `AI 运行时已启动${r.pid ? `（pid ${r.pid}）` : ''}`,
    )
    emit('changed')
    await loadStatus(true)
    // start 立即返回、ready 要几秒：补一次探测，徽标不必等 20s 轮询
    window.setTimeout(() => void loadStatus(true), 2500)
    return true
  } catch (e) {
    toast.error(`启动失败：${errLabel(e)}`)
    return false
  } finally {
    runtimeActing.value = false
  }
}

async function doStop() {
  if (runtimeActing.value) return
  if (
    !window.confirm(
      '停止 AI 运行时会让公司流程暂停（研究/交易/风控不再推进，也不会有新决策/工单）。\n' +
        '公司库、证据、审计与历史决策仍可查看。确定停止？',
    )
  ) {
    return
  }
  runtimeActing.value = true
  try {
    const r = await stopRuntime()
    toast.success(r.stopped ? 'AI 运行时已停止' : 'AI 运行时本来就未在运行')
    if (r.stopped) {
      // 运行时已停：SSE 必然断开，主动收掉并停止重连，避免无意义的重试横幅
      closeSupervisorStream()
      clearSupervisorReconnect()
      supervisorStatus.value = 'unknown'
    }
    emit('changed')
    await loadStatus(true)
  } catch (e) {
    toast.error(`停止失败：${errLabel(e)}`)
  } finally {
    runtimeActing.value = false
  }
}

// ───────────────────────── 2. 模型接入（多模型 API） ─────────────────────────

const models = ref<AgentModelsConfig | null>(null)
const providers = ref<AgentModelProvider[]>([])
const modelsLoading = ref(true)
const modelsError = ref('')
const modelsSaving = ref(false)
const modelsAt = ref('')
const modelsWarnings = ref<string[]>([])
const needsRestart = ref(false)
const defaultProvider = ref('')
const defaultModel = ref('')

// 与后端 `backend/agent_runtime/model_config.py` 对齐的上限与格式：
// provider id `^[a-z][a-z0-9-]{1,31}$`、最多 12 个 provider、每个最多 200 个模型。
const MAX_PROVIDERS = 12
const MAX_MODELS_PER_PROVIDER = 200
const MAX_DISPLAY_NAME = 64
const MAX_BASE_URL_LENGTH = 2048
const PROVIDER_ID_RE = /^[a-z][a-z0-9-]{1,31}$/
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/
/** 模型 id：不能含空白/逗号（逗号是行内分隔符），长度按后端上限 */
const MODEL_ID_RE = /^[^\s,]{1,128}$/

/** 自定义 provider 可选的网关协议；内置路由（deepseek-messages）只属于 deepseek-official */
const GATEWAY_APIS: AgentModelApi[] = AGENT_MODEL_APIS.filter((api) => api !== 'deepseek-messages')

function cloneProvider(p: AgentModelProvider): AgentModelProvider {
  return { ...p, models: (p.models ?? []).map((m) => ({ ...m })) }
}

function providerById(id: string): AgentModelProvider | undefined {
  return providers.value.find((p) => p.id === id)
}

const defaultModelOptions = computed<AgentModelEntry[]>(
  () => providerById(defaultProvider.value)?.models ?? [],
)

const defaultProviderRow = computed(() => providerById(defaultProvider.value))

/** 默认模型是否已配置 key（只判断存在性，值永不回显） */
const defaultHasKey = computed(() => defaultProviderRow.value?.hasKey === true)

/** 凭据来源（如 配置文件 / 环境变量） */
const credentialsText = computed(() => modelCredentialLabel(models.value?.credentials?.source))

const modelsUpdatedText = computed(() => fmtTime(models.value?.updatedAt || modelsAt.value))

/** provider 的"可比较签名"（忽略 hasKey 这类服务端派生字段） */
function providerSignature(p: AgentModelProvider): string {
  return JSON.stringify({
    id: p.id,
    displayName: p.displayName || '',
    api: p.api || '',
    baseURL: p.baseURL || '',
    apiKeyEnv: p.apiKeyEnv || '',
    models: (p.models ?? []).map((m) => ({
      id: m.id,
      name: m.name || '',
      contextWindow: typeof m.contextWindow === 'number' ? m.contextWindow : null,
    })),
  })
}

function providersSignature(list: AgentModelProvider[]): string {
  return list.map(providerSignature).join('|')
}

/** 有未保存改动：本地 provider/default 与最近一次成功读/写不一致 */
const modelsDirty = computed(() => {
  const cfg = models.value
  if (!cfg) return false
  if ((cfg.default?.provider || '') !== defaultProvider.value) return true
  if ((cfg.default?.model || '') !== defaultModel.value) return true
  return providersSignature(cfg.providers ?? []) !== providersSignature(providers.value)
})

/**
 * 后端 400 `details.reason` → 可读文案。
 *
 * 键与 `backend/agent_runtime/model_config.py` 的 `reason=` 对齐（P7 实测），
 * 另保留旧契约里的 `invalid_baseurl` 写法做别名。
 */
const MODEL_REASON_LABEL: Record<string, string> = {
  invalid_payload: '请求体不是合法的模型配置对象',
  invalid_providers: 'providers 必须是数组',
  too_many_providers: 'provider 数量超过上限（最多 12 个）',
  duplicate_provider_id: 'provider id 重复',
  invalid_provider: 'provider 结构不合法（缺少 id / 显示名过长等）',
  invalid_provider_id: 'provider id 必须小写字母开头，只含小写字母/数字/短横线（2–32 字符）',
  builtin_not_allowed: '内置 provider 只能是 deepseek-official（不能新增/降级内置身份）',
  invalid_api: 'api 协议不合法（自定义 provider 必须用网关协议，deepseek-messages 只属于内置路由）',
  invalid_base_url: 'baseURL 不是合法的 http(s) 地址',
  invalid_baseurl: 'baseURL 不是合法的 http(s) 地址',
  missing_base_url: '自定义 provider 必须填 baseURL',
  invalid_api_key: 'API Key 格式不合法（不能含换行，长度 ≤ 8192）',
  invalid_api_key_env: 'API Key 环境变量名不合法（字母/数字/下划线）',
  invalid_model: 'models 条目结构不合法（每项必须是含 id 的对象）',
  invalid_models: 'models 不能为空，且每一项都要有 id',
  missing_models: '自定义 provider 至少需要 1 个模型',
  too_many_models: '每个 provider 最多 200 个模型',
  duplicate_model_id: '模型 id 重复',
  invalid_default: '默认模型配置不合法',
  invalid_default_provider: '默认模型指向不存在的 provider',
  invalid_default_model: '默认模型不在该 provider 的模型列表里',
  unknown_provider: '默认模型指向一个不存在的 provider',
  no_provider: '至少需要一个 provider',
  builtin_provider: '内置 provider 不允许删除或改 id',
  duplicate_provider: 'provider id 重复',
}

function modelReasonText(reason: string): string {
  return MODEL_REASON_LABEL[reason] || (reason ? `原因：${reason}` : '')
}

/** 模型接入错误 → 可读文案（不含 key、不含请求体） */
function modelsProblem(e: unknown): string {
  const code = errCode(e)
  const http = errHttp(e)
  const details = writeErrorDetails(e)
  const reason = typeof details?.reason === 'string' ? details.reason : ''
  if (code === 'network') return '网络错误：连不上后端，模型配置没有读取/提交'
  if (code === 'company_human_channel_required' || (http === 400 && reason === 'channel')) {
    return '模型配置只能从桌面客户端通道提交（缺少 X-Company-Channel: desktop）'
  }
  if (code === 'company_local_only' || http === 403) {
    return '模型接入只允许本机操作（后端拒绝了非本机请求）'
  }
  if (code === 'company_invalid_argument' || http === 400) {
    const readable = modelReasonText(reason)
    return readable ? `模型配置不合法：${readable}` : `模型配置不合法：${errLabel(e)}`
  }
  if (http === 404 || code === 'bad_response') {
    return '后端还没有模型接入端点（GET/PUT /api/agent_runtime/models）—— 升级后端后重试'
  }
  if (code === 'agent_runtime_unreachable') {
    return '运行时不可达：模型配置由运行时持有，先启动 AI 运行时再改'
  }
  if (code === 'agent_runtime_models_save_failed' || http === 503) {
    return `模型配置写盘失败（后端暂不可写），可稍后重试：${errLabel(e)}`
  }
  if (code === 'agent_runtime_models_failed' || http === 502) {
    return `运行时模型配置不可用（可能尚未启动或配置损坏）：${errLabel(e)}`
  }
  return `模型配置操作失败：${errLabel(e)}`
}

async function loadModels() {
  modelsLoading.value = true
  try {
    const cfg = await getAgentModels()
    models.value = cfg
    providers.value = (Array.isArray(cfg.providers) ? cfg.providers : []).map(cloneProvider)
    const pidCandidate = cfg.default?.provider
    const pid =
      pidCandidate && providers.value.some((p) => p.id === pidCandidate)
        ? pidCandidate
        : providers.value[0]?.id || ''
    defaultProvider.value = pid
    const pidModels = providers.value.find((p) => p.id === pid)?.models ?? []
    const modelCandidate = cfg.default?.model
    defaultModel.value =
      modelCandidate && pidModels.some((m) => m.id === modelCandidate)
        ? modelCandidate
        : pidModels[0]?.id || ''
    modelsError.value = ''
    modelsWarnings.value = []
    modelsAt.value = new Date().toISOString()
    // 注意：GET 契约不返回 needs_restart，所以**不清空**本地的「需重启生效」提示 ——
    // 只有重启成功（PUT restart:true 的返回）才把它清掉，避免刷一下就把提醒吞了。
  } catch (e) {
    modelsError.value = modelsProblem(e)
  } finally {
    modelsLoading.value = false
  }
}

/** 切换 provider 时把默认模型收敛到该 provider 的模型列表里 */
watch(defaultProvider, (pid) => {
  const p = providerById(pid)
  if (!p) return
  if (!p.models.some((m) => m.id === defaultModel.value)) {
    defaultModel.value = p.models[0]?.id || ''
  }
})

/**
 * 模型文本解析：每行 `id[,contextWindow]`（也兼容 `id,name,contextWindow`）。
 *
 * 逗号支持中英文；`#` 开头与空行忽略；重复 id 只保留第一个。
 */
function parseModelsText(text: string): { models: AgentModelEntry[]; error: string } {
  const models: AgentModelEntry[] = []
  const seen = new Set<string>()
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const tokens = line.split(/[,，]/).map((t) => t.trim())
    const id = tokens[0] || ''
    if (!MODEL_ID_RE.test(id)) {
      return {
        models: [],
        error: `模型 id 不合法：${line}（不能含空白/逗号，长度 ≤ 128）`,
      }
    }
    if (seen.has(id)) continue
    seen.add(id)
    if (models.length >= MAX_MODELS_PER_PROVIDER) {
      return { models: [], error: `每个 provider 最多 ${MAX_MODELS_PER_PROVIDER} 个模型` }
    }
    const model: AgentModelEntry = { id }
    for (const token of tokens.slice(1).filter(Boolean)) {
      if (/^\d+$/.test(token)) {
        const window = Number(token)
        // 后端 `_positive_int` 上限 10,000,000，0/负数会被拒
        if (!Number.isSafeInteger(window) || window < 1 || window > 10_000_000) {
          return { models: [], error: `contextWindow 必须是 1–10000000 的正整数：${line}` }
        }
        model.contextWindow = window
      } else {
        if (token.length > MAX_DISPLAY_NAME) {
          return { models: [], error: `模型显示名过长（>${MAX_DISPLAY_NAME}）：${token}` }
        }
        model.name = token
      }
    }
    models.push(model)
  }
  if (!models.length) {
    return { models: [], error: '至少填写一个模型 id（每行一个，可写 id,contextWindow）' }
  }
  return { models, error: '' }
}

/** provider → 多行文本（编辑表单回填） */
function modelsTextOf(p: AgentModelProvider): string {
  return (p.models ?? [])
    .map((m) => {
      const bits: string[] = [m.id]
      if (m.name) bits.push(m.name)
      if (typeof m.contextWindow === 'number') bits.push(String(m.contextWindow))
      return bits.join(',')
    })
    .join('\n')
}

/**
 * provider → PUT 入参。
 *
 * `apiKey` **只在用户本次显式输入时传**（`keys[id]`）；省略 = 后端保持原 key。
 * 因此本函数永远不会回传读到的旧 key（我们本来也拿不到）。
 */
function toProviderInput(
  p: AgentModelProvider,
  keys: Record<string, string> = {},
): AgentModelProviderInput {
  const out: AgentModelProviderInput = {
    id: p.id,
    displayName: p.displayName,
    api: p.api,
    models: (p.models ?? []).map((m) => ({ ...m })),
  }
  // 空值省略：后端按协议/provider id 补默认（自定义 provider 的 baseURL 已在前端强制必填）
  if (p.baseURL?.trim()) out.baseURL = p.baseURL.trim()
  if (p.apiKeyEnv?.trim()) out.apiKeyEnv = p.apiKeyEnv.trim()
  const key = keys[p.id]?.trim()
  if (key) out.apiKey = key
  return out
}

interface ModelsOverride {
  providers?: AgentModelProvider[]
  def?: AgentModelsDefault
  /** 本次显式输入的新 key（只在请求里用，成功后不落任何前端状态） */
  keys?: Record<string, string>
}

/** 保存成功：把本地状态对齐到"服务端已确认"的值（dirty 归零） */
function commitSavedLocally(def: AgentModelsDefault) {
  const now = new Date().toISOString()
  models.value = {
    default: { ...def },
    providers: providers.value.map(cloneProvider),
    updatedAt: now,
    credentials: models.value?.credentials ?? null,
  }
  modelsAt.value = now
}

/**
 * 保存模型接入配置（PUT，整体覆盖）。
 *
 * - `restart=true`：保存后重启运行时（「应用并重启」）；
 * - `override`：弹窗场景下用"待提交的列表/默认模型/新 key"，成功后才落到本地 state，
 *   失败时本地保持原样（用户可在弹窗里改完重试）。
 */
async function persistModels(restart = false, override: ModelsOverride = {}): Promise<boolean> {
  if (modelsSaving.value || modelsLoading.value) return false
  const nextProviders = override.providers ?? providers.value
  const def = override.def ?? {
    provider: defaultProvider.value,
    model: defaultModel.value,
  }
  if (!nextProviders.length) {
    modelsError.value = '至少需要一个模型提供方：点「新增提供方」接入 API'
    return false
  }
  if (!def.provider || !def.model) {
    modelsError.value = '请选择默认模型（provider + model）'
    return false
  }
  const target = nextProviders.find((p) => p.id === def.provider)
  if (!target) {
    modelsError.value = `默认模型指向不存在的 provider：${def.provider}`
    return false
  }
  if (!target.models.some((m) => m.id === def.model)) {
    modelsError.value = `默认模型 ${def.model} 不在 provider「${target.displayName || target.id}」的模型列表里`
    return false
  }
  modelsSaving.value = true
  modelsError.value = ''
  modelsWarnings.value = []
  try {
    const result = await saveAgentModels({
      default: { provider: def.provider, model: def.model },
      providers: nextProviders.map((p) => toProviderInput(p, override.keys)),
      restart,
    })
    // 成功后才落地本地状态：hasKey 由"本次是否输入了新 key"或原值决定
    providers.value = nextProviders.map((p) => ({
      ...cloneProvider(p),
      hasKey: p.hasKey || Boolean(override.keys?.[p.id]?.trim()),
    }))
    defaultProvider.value = def.provider
    defaultModel.value = def.model
    commitSavedLocally(def)
    modelsWarnings.value = Array.isArray(result?.warnings) ? result.warnings : []
    needsRestart.value = result?.needs_restart === true
    if (restart) {
      toast.success('模型配置已保存，运行时已重启')
      await loadStatus(true)
    } else if (result?.needs_restart) {
      toast.info('模型配置已保存：需重启运行时生效')
    } else {
      toast.success('模型配置已保存')
    }
    return true
  } catch (e) {
    modelsError.value = modelsProblem(e)
    toast.error(modelsError.value)
    return false
  } finally {
    modelsSaving.value = false
  }
}

// ── provider 编辑弹窗 ──

interface ProviderDraft {
  mode: 'create' | 'edit'
  /** 编辑时的原 id（id 在编辑态不允许改） */
  originalId: string
  id: string
  displayName: string
  api: string
  baseURL: string
  apiKeyEnv: string
  /** 只写不读：提交后即丢弃，绝不复显 */
  apiKey: string
  modelsText: string
  builtin: boolean
  hasKey: boolean
  error: string
}

const draft = ref<ProviderDraft | null>(null)
const draftTesting = ref(false)
const draftTest = ref<AgentModelTestResult | null>(null)

/** 弹窗里 apiKeyEnv 留空时后端会自动派生的环境变量名（仅提示，不写进配置） */
const draftDefaultEnv = computed(() => {
  const d = draft.value
  if (!d) return ''
  if (d.builtin) return 'DEEPSEEK_API_KEY'
  const id = d.id.trim()
  const name = id.replace(/[^a-z0-9]+/gi, '_').replace(/^_+|_+$/g, '').toUpperCase()
  return name ? `${name}_API_KEY` : '（按 provider id 自动生成）'
})

/** 探活返回的模型 id（后端是字符串数组，兼容富信息对象） */
const draftTestModelIds = computed<string[]>(() =>
  (draftTest.value?.models ?? []).map(modelTestEntryId).filter(Boolean),
)

function openCreateProvider() {
  draftTest.value = null
  draft.value = {
    mode: 'create',
    originalId: '',
    id: '',
    displayName: '',
    api: 'openai-completions',
    baseURL: '',
    apiKeyEnv: '',
    apiKey: '',
    modelsText: '',
    builtin: false,
    hasKey: false,
    error: '',
  }
}

function openEditProvider(p: AgentModelProvider) {
  draftTest.value = null
  draft.value = {
    mode: 'edit',
    originalId: p.id,
    id: p.id,
    displayName: p.displayName || p.id,
    api: p.api || 'openai-completions',
    baseURL: p.baseURL || '',
    apiKeyEnv: p.apiKeyEnv || '',
    apiKey: '',
    modelsText: modelsTextOf(p),
    builtin: p.builtin === true,
    hasKey: p.hasKey === true,
    error: '',
  }
}

function closeProviderEditor() {
  draft.value = null
  draftTest.value = null
  draftTesting.value = false
}

/** 探活当前表单（key 留空 = 用后端已保存的 key） */
async function testDraft() {
  const d = draft.value
  if (!d || draftTesting.value) return
  d.error = ''
  const id = d.id.trim()
  if (!id) {
    d.error = '先填写 provider id 再测试连接'
    return
  }
  if (!PROVIDER_ID_RE.test(id)) {
    d.error = 'provider id 必须小写字母开头，只含小写字母/数字/短横线（2–32 字符）'
    return
  }
  const baseURL = d.baseURL.trim()
  if (!d.builtin && !baseURL) {
    d.error = '自定义 provider 先填 Base URL 再测试连接'
    return
  }
  if (!d.builtin && baseURL && !/^https?:\/\/\S+$/i.test(baseURL)) {
    d.error = 'Base URL 必须是 http(s) 地址'
    return
  }
  const parsed = parseModelsText(d.modelsText)
  // 后端的 /models/test 会按 provider 校验：自定义 provider 必须至少带 1 个模型
  if (!d.builtin && parsed.error) {
    d.error = parsed.error
    return
  }
  draftTesting.value = true
  draftTest.value = null
  try {
    const typedKey = d.apiKey.trim()
    // 编辑已存 provider 且没输入新 key 时传 `"***"`：后端据此回填**已保存**的 key 再探活
    // （传空 = 显式清空，探活就会真的没 key）。新建 provider 没 key 时只能靠环境变量。
    const apiKeyField = typedKey || (d.mode === 'edit' && d.hasKey ? '***' : '')
    const result = await testAgentModel({
      provider: {
        id,
        api: d.builtin ? 'deepseek-messages' : d.api,
        ...(baseURL ? { baseURL } : {}),
        ...(apiKeyField ? { apiKey: apiKeyField } : {}),
        ...(parsed.error ? {} : { models: parsed.models }),
      },
    })
    draftTest.value = result
    if (result.ok) {
      const kind = result.kind === 'credential' ? '凭据可用（内置路由不联网探活）' : '连接正常'
      toast.success(
        `${kind}${result.status ? `（HTTP ${result.status}）` : ''}` +
          `${result.models?.length ? `，上游返回 ${result.models.length} 个模型` : ''}`,
      )
    } else {
      toast.error(`连接失败：${result.error || (result.status ? `HTTP ${result.status}` : '未知原因')}`)
    }
  } catch (e) {
    d.error = modelsProblem(e)
    toast.error(d.error)
  } finally {
    draftTesting.value = false
  }
}

/** 保存弹窗：先校验，再整表 PUT（成功才落地，失败保留弹窗） */
async function saveProviderEditor() {
  const d = draft.value
  if (!d) return
  d.error = ''
  const id = d.id.trim()
  if (!id) {
    d.error = '请填写 provider id（用于配置引用）'
    return
  }
  if (!PROVIDER_ID_RE.test(id)) {
    d.error = 'provider id 必须小写字母开头，只含小写字母/数字/短横线（2–32 字符）'
    return
  }
  if (d.mode === 'create' && providers.value.length >= MAX_PROVIDERS) {
    d.error = `最多 ${MAX_PROVIDERS} 个 provider（后端上限）`
    return
  }
  if (d.mode === 'create' && providers.value.some((p) => p.id === id)) {
    d.error = `provider id 已存在：${id}`
    return
  }
  const displayName = d.displayName.trim()
  if (!displayName) {
    d.error = '请填写显示名（默认模型与列表里会显示它）'
    return
  }
  if (displayName.length > MAX_DISPLAY_NAME) {
    d.error = `显示名最长 ${MAX_DISPLAY_NAME} 字（当前 ${displayName.length}）`
    return
  }
  if (!d.builtin && !GATEWAY_APIS.includes(d.api as AgentModelApi)) {
    d.error = '自定义 provider 必须用网关协议（openai-completions / openai-responses / anthropic-messages）'
    return
  }
  const baseURL = d.baseURL.trim()
  if (!d.builtin) {
    if (!baseURL) {
      d.error = '自定义 provider 必须填 Base URL（内置 deepseek 路由才可以留空）'
      return
    }
    if (!/^https?:\/\/\S+$/i.test(baseURL)) {
      d.error = 'Base URL 必须是 http(s) 地址'
      return
    }
    if (baseURL.length > MAX_BASE_URL_LENGTH) {
      d.error = `Base URL 过长（>${MAX_BASE_URL_LENGTH} 字符）`
      return
    }
  }
  const apiKeyEnv = d.apiKeyEnv.trim()
  if (apiKeyEnv && !ENV_NAME_RE.test(apiKeyEnv)) {
    d.error = 'API Key 环境变量名不合法（字母/数字/下划线，且不能以数字开头）'
    return
  }
  const parsed = parseModelsText(d.modelsText)
  if (parsed.error) {
    d.error = parsed.error
    return
  }

  const existing = providers.value.find((p) => p.id === d.originalId)
  const next: AgentModelProvider = {
    id,
    displayName,
    api: d.builtin ? existing?.api || 'deepseek-messages' : d.api,
    baseURL: baseURL || null,
    apiKeyEnv: apiKeyEnv || null,
    builtin: existing?.builtin === true,
    models: parsed.models,
    hasKey: Boolean(d.apiKey.trim()) || existing?.hasKey === true,
  }
  const nextProviders = existing
    ? providers.value.map((p) => (p.id === existing.id ? next : p))
    : [...providers.value, next]

  // 默认模型收敛：新增第一个 provider / 编辑的是当前默认 provider 时跟着走
  let defProvider = defaultProvider.value
  let defModel = defaultModel.value
  if (!defProvider) {
    defProvider = id
    defModel = next.models[0]?.id || ''
  }
  if (defProvider === d.originalId && d.originalId !== id) defProvider = id
  const defTarget = nextProviders.find((p) => p.id === defProvider)
  if (defTarget && !defTarget.models.some((m) => m.id === defModel)) {
    defModel = defTarget.models[0]?.id || ''
  }

  const ok = await persistModels(false, {
    providers: nextProviders,
    def: { provider: defProvider, model: defModel },
    keys: d.apiKey.trim() ? { [id]: d.apiKey.trim() } : {},
  })
  if (ok) {
    closeProviderEditor()
  } else {
    d.error = modelsError.value || '保存失败'
  }
}

/** 从配置里移除 provider（内置 / 最后一个不允许） */
async function removeProvider() {
  const d = draft.value
  if (!d || d.mode !== 'edit') return
  const target = providers.value.find((p) => p.id === d.originalId)
  if (!target) return
  if (target.builtin) {
    d.error = '内置 provider 不能移除（可以改它的 key / 模型）'
    return
  }
  if (providers.value.length <= 1) {
    d.error = '至少保留一个 provider'
    return
  }
  if (
    !window.confirm(
      `从模型接入里移除 provider「${target.displayName || target.id}」？\n` +
        '保存成功后会立即写入后端配置；默认模型若指向它会被改到第一个 provider。',
    )
  ) {
    return
  }
  const nextProviders = providers.value.filter((p) => p.id !== target.id)
  let def: AgentModelsDefault = { provider: defaultProvider.value, model: defaultModel.value }
  if (def.provider === target.id) {
    const first = nextProviders[0]
    def = { provider: first.id, model: first.models[0]?.id || '' }
  }
  const ok = await persistModels(false, { providers: nextProviders, def })
  if (ok) closeProviderEditor()
  else d.error = modelsError.value || '移除失败'
}

// ───────────────────────── 3. 决策与工单（监督，只读） ─────────────────────────

const REPLIES_LIMIT = 20
const HUMAN_REPLIES_LIMIT = 200

const attention = ref<CompanyReply[]>([])
const humanReplies = ref<CompanyHumanReply[]>([])
const decisionsLoading = ref(true)
const decisionsError = ref('')
const decisionsAnsweredError = ref('')
const decisionsAt = ref('')

function atMs(iso: string | null | undefined): number {
  const ms = iso ? Date.parse(iso) : NaN
  return Number.isFinite(ms) ? ms : 0
}

/** reply_to → 人工作答（同一 reply_to 多条时取最新）；与总览同一口径 */
const answeredByReplyTo = computed(() => {
  const map = new Map<string, CompanyHumanReply>()
  for (const item of humanReplies.value) {
    if (!item?.reply_to) continue
    const prev = map.get(item.reply_to)
    if (!prev || atMs(item.at) > atMs(prev.at)) map.set(item.reply_to, item)
  }
  return map
})

function answerOf(reply: CompanyReply): CompanyHumanReply | undefined {
  return answeredByReplyTo.value.get(reply.id)
}

const pendingCount = computed(
  () => attention.value.filter((r) => !answeredByReplyTo.value.has(r.id)).length,
)

async function loadDecisions() {
  decisionsLoading.value = true
  decisionsError.value = ''
  decisionsAnsweredError.value = ''
  const [a, h] = await Promise.allSettled([
    getCompanyReplies(REPLIES_LIMIT, 'attention'),
    listCompanyHumanReplies(HUMAN_REPLIES_LIMIT),
  ])
  if (a.status === 'fulfilled') {
    attention.value = Array.isArray(a.value.items) ? a.value.items : []
    decisionsAt.value = new Date().toISOString()
  } else {
    decisionsError.value = errLabel(a.reason)
  }
  // 答复状态读取失败只降级"已答复"徽标，不影响待决列表（与总览同一取舍）
  if (h.status === 'fulfilled') {
    humanReplies.value = Array.isArray(h.value.items) ? h.value.items : []
  } else {
    decisionsAnsweredError.value = errLabel(h.reason)
  }
  decisionsLoading.value = false
}

// ── 聊天内联「待你决定」：复用 attention/humanReplies，不另起一套数据源 ──

/**
 * 置顶区默认最多显示几条（其余折叠到「查看全部」）。
 * 首屏让对话消息占主要高度：默认只展示 1 条最需要处理的事项，其余点「查看全部」展开。
 */
const APPROVAL_PINNED_MAX = 1
/** 提交后保留的「已答复」提示条数（超出丢掉最老的） */
const APPROVAL_NOTE_KEEP = 3

interface ApprovalNote {
  replyTo: string
  text: string
  at: string
}

const approvalsExpanded = ref(false)
const approvalNotes = ref<ApprovalNote[]>([])
/** 待决抽屉：对话页默认只显示一条「N 件待你决定」提示，点开再看卡片，避免挤占对话。 */
const approvalsOpen = ref(false)

/** 未答复的 attention（与抽屉「决策与工单」同一份 attention/humanReplies） */
const pendingAttention = computed(() =>
  attention.value.filter((r) => !answeredByReplyTo.value.has(r.id)),
)

const pinnedApprovals = computed(() =>
  approvalsExpanded.value
    ? pendingAttention.value
    : pendingAttention.value.slice(0, APPROVAL_PINNED_MAX),
)

/** 「查看全部 N 条」里的 N：超出置顶条数的剩余量；0 表示没有更多 */
const approvalHiddenCount = computed(() =>
  Math.max(0, pendingAttention.value.length - APPROVAL_PINNED_MAX),
)

/**
 * 卡片提交成功后的本地联动。
 *
 * 卡片自己 POST（`postCompanyHumanReply`）；这里合成一条 `CompanyHumanReply`
 * 塞进 `humanReplies`（语义与服务器一致：`reply_to` → 原回复 id），于是：
 * 1. 置顶区（`pendingAttention`）立刻少一条；
 * 2. 抽屉里的「决策与工单」同一份数据，同步变成「已答复」。
 *
 * 不重新拉列表：避免抽屉里闪 Skeleton，也避免和卡片的错误分支互相覆盖。
 */
function onApprovalSubmitted(result: { replyTo: string; text: string }) {
  const text = (result.text || '').trim()
  const reply = attention.value.find((r) => r.id === result.replyTo)
  humanReplies.value = [
    {
      id: `local-${Date.now()}`,
      at: new Date().toISOString(),
      conversation: reply?.conversation || '',
      thread: reply?.thread,
      text,
      sender: 'desktop',
      sender_name: '公司驾驶舱',
      reply_to: result.replyTo,
      ticket_id: reply?.ticket_id,
    },
    ...humanReplies.value,
  ]
  approvalNotes.value = [
    { replyTo: result.replyTo, text: text || '（已答复）', at: new Date().toISOString() },
    ...approvalNotes.value,
  ].slice(0, APPROVAL_NOTE_KEEP)
  toast.success('已答复，已从「待你决定」移除')
  emit('changed')
}

function toggleApprovalsExpanded() {
  approvalsExpanded.value = !approvalsExpanded.value
}

// ───────────────────────── 4. 自动化控制（只导航，不重复表单） ─────────────────────────

const scheduler = ref<SchedulerStatus | null>(null)
const schedulerError = ref('')
const firstRun = ref<FirstRunStatus | null>(null)
const firstRunError = ref('')
const alertUnread = ref<number | null>(null)
const alertsError = ref('')
const automationLoading = ref(true)

interface AutomationCard {
  key: string
  title: string
  icon: string
  state: string
  tone: Tone
  detail: string
}

const schedulerCard = computed<AutomationCard>(() => {
  if (schedulerError.value) {
    return {
      key: 'scheduler',
      title: '调度器',
      icon: 'calendar',
      state: '不可读',
      tone: 'bad',
      detail: schedulerError.value,
    }
  }
  const last = scheduler.value?.recent_runs?.[0]
  const alive = scheduler.value?.thread_alive === true
  return {
    key: 'scheduler',
    title: '调度器',
    icon: 'calendar',
    state: scheduler.value ? (alive ? '运行中' : '已关闭') : '读取中',
    tone: scheduler.value ? (alive ? 'ok' : 'muted') : 'muted',
    detail: last
      ? `最近：${last.trade_date || '—'} · ${SCHEDULE_STATUS_LABEL[last.status] || last.status}`
      : '暂无运行记录',
  }
})

const watchdogCard = computed<AutomationCard>(() => ({
  key: 'watchdog',
  title: '看门狗',
  icon: 'shield',
  state: watchdogSummary.value.label,
  tone: watchdogSummary.value.tone,
  detail: watchdogSummary.value.detail,
}))

const firstRunCard = computed<AutomationCard>(() => {
  if (firstRunError.value) {
    return {
      key: 'first-run',
      title: '首启章程',
      icon: 'scroll',
      state: '不可读',
      tone: 'bad',
      detail: firstRunError.value,
    }
  }
  const st = firstRun.value
  if (!st) {
    return {
      key: 'first-run',
      title: '首启章程',
      icon: 'scroll',
      state: '读取中',
      tone: 'muted',
      detail: '正在读取章程同步状态',
    }
  }
  const missing = Array.isArray(st.missing) ? st.missing.length : 0
  return {
    key: 'first-run',
    title: '首启章程',
    icon: 'scroll',
    state: st.configured ? '已同步' : `缺失 ${missing} 项`,
    tone: st.configured ? 'ok' : 'warn',
    detail: st.runtime_ready ? '运行时可达（可一键同步）' : '运行时不可达：同步会失败',
  }
})

const alertsCard = computed<AutomationCard>(() => {
  if (alertsError.value) {
    return {
      key: 'alerts',
      title: '告警',
      icon: 'bell',
      state: '不可读',
      tone: 'bad',
      detail: alertsError.value,
    }
  }
  const unread = alertUnread.value
  return {
    key: 'alerts',
    title: '告警',
    icon: 'bell',
    state: unread === null ? '读取中' : unread > 0 ? `${unread} 条未读` : '无未读',
    tone: unread === null ? 'muted' : unread > 0 ? 'warn' : 'ok',
    detail: '公司告警：在「设置/诊断」查看与静默',
  }
})

const automationCards = computed<AutomationCard[]>(() => [
  schedulerCard.value,
  watchdogCard.value,
  firstRunCard.value,
  alertsCard.value,
])

async function loadAutomation() {
  automationLoading.value = true
  const [s, f, a] = await Promise.allSettled([
    getSchedulerStatus(),
    getFirstRunStatus(),
    getCompanyAlerts(1),
  ])
  if (s.status === 'fulfilled') {
    scheduler.value = s.value
    schedulerError.value = ''
  } else {
    scheduler.value = null
    schedulerError.value = errLabel(s.reason)
  }
  if (f.status === 'fulfilled') {
    firstRun.value = f.value
    firstRunError.value = ''
  } else {
    firstRun.value = null
    firstRunError.value = errLabel(f.reason)
  }
  if (a.status === 'fulfilled') {
    const list: CompanyAlertList = a.value
    alertUnread.value = typeof list.unread === 'number' ? list.unread : 0
    alertsError.value = ''
  } else {
    alertUnread.value = null
    alertsError.value = errLabel(a.reason)
  }
  automationLoading.value = false
}

// ───────────────────────── 生命周期 ─────────────────────────

let statusTimer: number | undefined

onMounted(() => {
  void loadStatus()
  void loadSupervisor(true)
  void loadModels()
  void loadDecisions()
  void loadAutomation()
  // 主管对话：SSE 实时流（loadSupervisor 载入历史后自动连接）；页面隐藏时保留连接，
  // 回前台由 onVisibilityChange 补拉校准。不再有聊天轮询定时器。
  document.addEventListener('visibilitychange', onVisibilityChange)
  visibilityBound = true
  // 附件大图预览：Esc 关闭（焦点不在遮罩里时也能用）
  document.addEventListener('keydown', onSupervisorPreviewKeydown)
  // 运行时进程状态单独 20s 探测：模型/决策/自动化都是配置或人工操作，刷新由各区块按钮触发
  statusTimer = window.setInterval(() => {
    if (document.hidden || statusInFlight || runtimeActing.value) return
    void loadStatus(true)
  }, 20_000)
})

onBeforeUnmount(() => {
  // 让在途的全量/补拉响应失效，避免卸载后再写状态
  supervisorDisposed = true
  supervisorEpoch += 1
  closeSupervisorStream()
  clearSupervisorReconnect()
  if (visibilityBound) document.removeEventListener('visibilitychange', onVisibilityChange)
  document.removeEventListener('keydown', onSupervisorPreviewKeydown)
  // 附件：待发 chip 的本地预览 + 已落库附件的字节缓存都要 revoke，避免内存泄漏
  clearSupervisorDragOver()
  clearSupervisorAttachments()
  for (const key of Object.keys(supervisorAttachmentBlobs)) {
    const entry = supervisorAttachmentBlobs[key]
    if (entry?.url) URL.revokeObjectURL(entry.url)
  }
  supervisorPreview.value = null
  if (statusTimer) window.clearInterval(statusTimer)
  if (focusTimer) window.clearTimeout(focusTimer)
  // 抽屉可能在打开状态下随 tab 切走：把 body 滚动锁还原，避免整页再也滚不动
  lockConsoleScroll(false)
})
</script>

<template>
  <div class="cq-ai">
    <!-- ───────── 1. 与主管对话（全高主界面；运行状态/模型/决策/自动化/工具在「控制台」抽屉） ───────── -->
    <div
      :id="AI_SECTION_IDS.chat"
      class="cq-ai-section cq-ai-section--chat cq-ai-chat"
      :class="{ 'is-focus': focusKey === 'chat' }"
    >
      <SectionCard title="与主管对话" :padded="false">
        <!-- 紧凑头部：标题 + 当前会话/状态 + 操作（停止/刷新/导出/会话信息/跟随/通知/控制台） -->
        <template #actions>
          <span class="cq-ai-chat__sid" :title="supervisorSessionTip">
            {{ supervisorSessionShort }}
          </span>
          <span
            class="cq-chip cq-supervisor-status"
            :class="`cq-chip--${supervisorTone}`"
            :title="supervisorSessionTip"
          >
            <span class="cq-supervisor-dot" :class="`cq-supervisor-dot--${supervisorTone}`" />
            {{ supervisorStatusText }}
          </span>
          <button
            v-if="supervisorStatus === 'running' || supervisorStream?.active"
            class="ui-btn ui-btn--danger ui-btn--sm"
            :disabled="supervisorInterrupting"
            title="中断主管当前回合"
            @click="interruptSupervisorRun"
          >
            <Icon
              :name="supervisorInterrupting ? 'refresh' : 'stop'"
              :size="13"
              :class="{ 'cq-spin': supervisorInterrupting }"
            />
            {{ supervisorInterrupting ? '停止中…' : '停止' }}
          </button>
          <!-- 会话操作收进「⋯」菜单：默认界面只留状态、停止、待决，减少视觉噪音 -->
          <details class="cq-chat-menu">
            <summary class="cq-chat-menu__btn" title="更多会话操作" aria-label="更多会话操作">⋯</summary>
            <div class="cq-chat-menu__list" role="menu">
              <button type="button" role="menuitem" :disabled="supervisorLoading || supervisorSending || supervisorStarting" @click="refreshSupervisor">
                <Icon name="refresh" :size="13" /> 刷新会话
              </button>
              <button type="button" role="menuitem" :disabled="!supervisorHasContent" @click="exportSupervisorTranscript">
                <Icon name="download" :size="13" /> 导出对话
              </button>
              <button type="button" role="menuitem" @click="supervisorInfoOpen = !supervisorInfoOpen">
                <Icon name="info" :size="13" /> 会话信息
              </button>
              <button type="button" role="menuitem" @click="toggleSupervisorFollow">
                <Icon name="arrow-down-right" :size="13" /> {{ supervisorFollow ? '关闭跟随' : '开启跟随' }}
              </button>
              <button type="button" role="menuitem" @click="toggleSupervisorNotices">
                <Icon name="bell" :size="13" /> 系统通知{{ supervisorSystemNoticeCount ? `（${supervisorSystemNoticeCount}）` : '' }}
              </button>
              <button ref="consoleBtnRef" type="button" role="menuitem" @click="toggleConsole">
                <Icon name="settings" :size="13" /> 控制台
              </button>
            </div>
          </details>
          <!-- 会话工具栏：紧凑按钮组（窄屏只留图标，aria-label 保底） -->
          <div class="cq-supervisor-toolbar" role="group" aria-label="会话工具栏">
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor-toolbar__btn"
              :disabled="supervisorLoading || supervisorSending || supervisorStarting"
              :title="supervisorLoading ? '正在重新拉取会话时间线' : '重新拉取会话时间线（保留阅读位置）'"
              aria-label="刷新会话"
              @click="refreshSupervisor"
            >
              <Icon name="refresh" :size="13" :class="{ 'cq-spin': supervisorLoading }" />
              <span class="cq-supervisor-toolbar__label">
                {{ supervisorLoading ? '刷新中…' : '刷新' }}
              </span>
            </button>
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor-toolbar__btn"
              :disabled="!supervisorHasContent"
              title="导出当前已加载的对话为 Markdown（不含附件字节）"
              aria-label="导出对话"
              @click="exportSupervisorTranscript"
            >
              <Icon name="download" :size="13" />
              <span class="cq-supervisor-toolbar__label">导出</span>
            </button>
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor-toolbar__btn"
              :class="{ 'is-on': supervisorInfoOpen }"
              :aria-expanded="supervisorInfoOpen"
              title="查看 session_id / 状态 / 连接 / 已加载条数"
              aria-label="会话信息"
              @click="supervisorInfoOpen = !supervisorInfoOpen"
            >
              <Icon name="info" :size="13" />
              <span class="cq-supervisor-toolbar__label">会话信息</span>
            </button>
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor-toolbar__btn cq-supervisor-toggle"
              :class="{ 'is-on': supervisorFollow }"
              :aria-pressed="supervisorFollow"
              :title="
                supervisorFollow
                  ? '跟随新消息：新内容自动滚到底（点击关闭）'
                  : '已关闭跟随：新消息只提示，点「跳到最新」回到底部'
              "
              aria-label="跟随新消息"
              @click="toggleSupervisorFollow"
            >
              <Icon name="arrow-down-right" :size="13" />
              <span class="cq-supervisor-toolbar__label">跟随</span>
            </button>
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor-toolbar__btn cq-supervisor-toggle"
              :class="{ 'is-on': supervisorNoticesVisible }"
              :aria-pressed="supervisorNoticesVisible"
              :disabled="!supervisorSystemNoticeCount"
              :title="
                supervisorSystemNoticeCount
                  ? `系统通知 ${supervisorSystemNoticeCount} 条（默认隐藏，点击显示）`
                  : '没有系统通知'
              "
              aria-label="系统通知"
              @click="toggleSupervisorNotices"
            >
              <Icon name="bell" :size="13" />
              <span class="cq-supervisor-toolbar__label">
                通知{{ supervisorSystemNoticeCount ? ` ${supervisorSystemNoticeCount}` : '' }}
              </span>
            </button>
          </div>
          <!-- 待决计数：点开抽屉里的「决策与工单」（与置顶区同一份数据） -->
          <button
            v-if="pendingCount"
            type="button"
            class="cq-chip cq-chip--warn cq-ai-chat__pend"
            :title="`${pendingCount} 条待你决定；点开控制台看全部`"
            @click="openConsole('decisions')"
          >
            待决 {{ pendingCount }}
          </button>
          <!-- 控制台入口：运行状态 / 模型接入 / 决策与工单 / 自动化 / 工具能力 -->
          <button
            type="button"
            class="ui-btn ui-btn--sm cq-ai-consolebtn"
            :class="{ 'is-on': consoleOpen }"
            :aria-expanded="consoleOpen"
            title="打开控制台抽屉：运行状态 / 模型接入 / 决策与工单 / 自动化 / 工具能力"
            @click="toggleConsole"
          >
            <Icon name="settings" :size="13" />
            控制台
          </button>
        </template>

        <!-- 运行状态已移入控制台抽屉；进程异常时下方的横幅仍会就地提示与启停 -->

        <!-- 聊天主体：待你决定（置顶）→ 消息区 → 输入区；高度靠 flex 分配，只有消息区滚动 -->
        <div class="cq-ai-chat__body">
        <div v-if="setupProblem" class="cq-banner cq-banner--warn cq-ai-gap">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">运行时 setup 有阻塞项</div>
            {{ setupProblem }}
          </div>
          <button class="ui-btn ui-btn--sm" @click="emit('go', 'settings')">去诊断</button>
        </div>

        <!-- 503：运行时没启动 / 主管会话端点不可用 -->
        <div v-if="supervisorDown" class="cq-banner cq-banner--warn cq-ai-gap">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">{{ supervisorDownTitle }}</div>
            {{ supervisorDownDetail }}
          </div>
          <button
            class="ui-btn ui-btn--sm"
            :disabled="runtimeActing || supervisorStarting"
            @click="startSupervisorFromChat"
          >
            {{ runtime?.running ? '重试连接' : '启动运行时' }}
          </button>
        </div>

        <div v-if="supervisorSendError" class="cq-banner cq-banner--bad cq-ai-gap">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">{{ supervisorSendError }}</div>
          <button class="ui-btn ui-btn--sm" @click="supervisorSendError = ''">知道了</button>
        </div>

        <div v-if="supervisorLoadError" class="cq-banner cq-banner--bad cq-ai-gap">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">主管对话读不到</div>
            {{ supervisorLoadError }}
          </div>
          <button
            class="ui-btn ui-btn--sm"
            :disabled="supervisorLoading"
            @click="refreshSupervisor"
          >
            重试
          </button>
        </div>

        <!-- ── 待你决定：只留一条窄提示，点开右侧抽屉处理；不占用对话主区 ── -->
        <button
          v-if="pendingAttention.length"
          type="button"
          class="cq-chat-approvals-bar"
          :title="`${pendingAttention.length} 件待你决定，点开处理`"
          @click="approvalsOpen = true"
        >
          <Icon name="shield" :size="13" />
          <span><b>{{ pendingAttention.length }}</b> 件待你决定</span>
          <span class="cq-chat-approvals-bar__hint">查看 →</span>
        </button>

        <Teleport to="body">
          <div
            v-if="approvalsOpen"
            class="cq-chat-panel-mask"
            role="presentation"
            @click.self="approvalsOpen = false"
          >
            <aside class="cq-chat-panel" aria-label="待你决定">
              <header class="cq-chat-panel__head">
                <span class="cq-chat-panel__title">
                  <Icon name="shield" :size="14" /> 待你决定
                  <span class="cq-chip cq-chip--warn">{{ pendingAttention.length }} 条</span>
                </span>
                <span class="cq-chat-panel__spacer" />
                <button
                  type="button"
                  class="ui-btn ui-btn--ghost ui-btn--sm"
                  :disabled="decisionsLoading"
                  title="重新读取待决"
                  aria-label="刷新待决"
                  @click="loadDecisions"
                >
                  <Icon name="refresh" :size="13" :class="{ 'cq-spin': decisionsLoading }" />
                </button>
                <button type="button" class="cq-chat-panel__close" aria-label="关闭" @click="approvalsOpen = false">
                  <Icon name="close" :size="14" />
                </button>
              </header>
              <div class="cq-chat-panel__body">
                <p v-if="decisionsError" class="cq-chat-panel__err">{{ decisionsError }}</p>
                <CompanyApprovalCard
                  v-for="reply in pendingAttention"
                  :key="reply.id"
                  :reply="reply"
                  :answered="answerOf(reply) || null"
                  compact
                  @submitted="onApprovalSubmitted"
                />
                <p v-if="!pendingAttention.length" class="cq-chat-panel__empty">
                  {{ decisionsLoading ? '正在读取待决…' : '当前没有需要你决定的事' }}
                </p>
              </div>
            </aside>
          </div>
        </Teleport>

        <div class="cq-supervisor cq-ai-gap">
          <div
            v-if="supervisorStreamPhase === 'reconnecting'"
            class="cq-supervisor-reconnect"
            role="status"
          >
            <span class="cq-supervisor-reconnect__pulse" aria-hidden="true" />
            <span class="cq-supervisor-reconnect__text">连接断开，正在重连…</span>
            <span class="cq-supervisor-reconnect__meta">
              第 {{ supervisorStreamAttempts }} 次
            </span>
          </div>
          <div
            v-else-if="supervisorStreamPhase === 'failed'"
            class="cq-supervisor-reconnect is-failed"
            role="alert"
          >
            <Icon name="alert" :size="14" />
            <span class="cq-supervisor-reconnect__text">
              实时连接不可用{{ supervisorStreamError ? `：${supervisorStreamError}` : '' }}
            </span>
            <button class="ui-btn ui-btn--sm" @click="retrySupervisorStream">重试连接</button>
          </div>

          <!-- 会话信息面板：内联（卡片 overflow:hidden 会裁掉浮层），头部按钮切换 -->
          <section v-if="supervisorInfoOpen" class="cq-supervisor__info" aria-label="会话信息">
            <header class="cq-supervisor__info-head">
              <span class="cq-supervisor__info-title">会话信息</span>
              <button
                type="button"
                class="cq-supervisor__info-close"
                aria-label="关闭会话信息"
                title="关闭"
                @click="supervisorInfoOpen = false"
              >
                <Icon name="close" :size="12" />
              </button>
            </header>
            <dl class="cq-supervisor__info-grid">
              <div class="cq-supervisor__info-item">
                <dt>session_id</dt>
                <dd class="cq-mono" :title="supervisorState?.session_id || ''">
                  {{ supervisorState?.session_id || '—' }}
                </dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>标题</dt>
                <dd>{{ supervisorState?.title || '主管会话' }}</dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>状态</dt>
                <dd>{{ supervisorState?.status || supervisorStatus }}</dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>last_seq</dt>
                <dd class="cq-num">{{ supervisorState?.last_seq ?? '—' }}</dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>message_count</dt>
                <dd class="cq-num">{{ supervisorState?.message_count ?? '—' }}</dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>连接</dt>
                <dd>{{ supervisorConnectionLabel }}</dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>已加载</dt>
                <dd>
                  {{ supervisorCacheCount }} 条 · 消息 {{ supervisorVisibleMessages.length }} /
                  工具 {{ supervisorActivities.length }} / 回合 {{ supervisorTurnEvents.length }}
                </dd>
              </div>
              <div class="cq-supervisor__info-item">
                <dt>系统通知</dt>
                <dd>{{ supervisorSystemNoticeCount }} 条</dd>
              </div>
              <div v-if="supervisorState?.updated_at" class="cq-supervisor__info-item">
                <dt>更新时间</dt>
                <dd>{{ fmtLocalTime(supervisorState.updated_at) }}</dd>
              </div>
            </dl>
          </section>

          <div class="cq-supervisor__messages-wrap">
            <div
              ref="supervisorMessagesRef"
              class="cq-supervisor__messages"
              role="log"
              aria-live="polite"
              aria-label="与主管的对话消息"
              @scroll.passive="onSupervisorScroll"
            >
              <div v-if="supervisorLoading && !supervisorHasContent" class="cq-supervisor__loading">
                <Skeleton />
              </div>

              <div
                v-else-if="!supervisorHasContent && supervisorDown"
                class="cq-supervisor-empty"
              >
                <div class="cq-supervisor-empty__title">主管暂不可用</div>
                <p class="cq-supervisor-empty__desc">
                  运行时没启动，消息发不出去。先点上方「启动运行时」，主管就绪后这里会显示历史对话。
                </p>
              </div>

              <div
                v-else-if="!supervisorHasContent && supervisorStatus !== 'running'"
                class="cq-supervisor-empty"
              >
                <div class="cq-supervisor-empty__title">
                  <Icon name="chat" :size="18" /> 直接问主管
                </div>
                <p class="cq-supervisor-empty__desc">
                  公司 AI 是软件的实际控制者，主管 Agent 是它的负责人。你可以问公司正在做什么、
                  哪些事需要你决定，也可以直接安排或调整工作；复杂任务由主管分派给各部门 Agent。
                </p>
                <div class="cq-supervisor-empty__examples">
                  <button
                    type="button"
                    class="cq-supervisor-example"
                    @click="useSupervisorExample('公司现在在做什么？哪些事需要我决定？')"
                  >
                    公司现在在做什么？哪些事需要我决定？
                  </button>
                  <button
                    type="button"
                    class="cq-supervisor-example"
                    @click="useSupervisorExample('今天的研究和交易进展到哪一步了？')"
                  >
                    今天的研究和交易进展到哪一步了？
                  </button>
                  <button
                    type="button"
                    class="cq-supervisor-example"
                    @click="useSupervisorExample('把今天的交易计划调整一下：先不要加仓。')"
                  >
                    把今天的交易计划调整一下：先不要加仓。
                  </button>
                </div>
                <p class="cq-supervisor-empty__hint">
                  消息只进入公司 AI 主管会话，不会直接下单或审批。
                </p>
              </div>

              <template v-else>
                <div v-if="supervisorCanShowEarlier" class="cq-supervisor-earlier">
                  <button
                    type="button"
                    class="cq-supervisor-earlier__btn"
                    :disabled="supervisorOlderLoading"
                    @click="showEarlierSupervisor"
                  >
                    <Icon
                      v-if="supervisorOlderLoading"
                      name="refresh"
                      :size="12"
                      class="cq-spin"
                    />
                    {{ supervisorOlderLoading ? '加载中…' : '加载更早' }}
                  </button>
                </div>
                <div
                  v-else-if="supervisorHasOlder"
                  class="cq-supervisor-earlier"
                >
                  <span class="cq-supervisor-earlier__limit">
                    已接近 {{ SUPERVISOR_MAX_KEEP }} 条上限，更早的历史不再加载
                  </span>
                </div>

                <!-- 系统 relay/notice（human === false）：默认隐藏，头部「通知」开关可显示，内部仍可折叠 -->
                <details
                  v-if="supervisorSystemNoticeCount && supervisorNoticesVisible"
                  class="cq-supervisor-system"
                  :open="supervisorNoticesOpen"
                  @toggle="onSupervisorNoticesToggle"
                >
                  <summary class="cq-supervisor-system__summary">
                    <span class="cq-supervisor-system__icon" aria-hidden="true">🔔</span>
                    <span class="cq-supervisor-system__title">
                      系统通知 {{ supervisorSystemNoticeCount }} 条
                    </span>
                    <span class="cq-supervisor-system__hint">非真人消息 · 点击展开</span>
                  </summary>
                  <div class="cq-supervisor-system__body">
                    <article
                      v-for="notice in supervisorSystemNotices"
                      :key="`sys-${notice.seq}`"
                      class="cq-supervisor-system__item"
                    >
                      <div class="cq-supervisor-system__meta">
                        <time
                          v-if="notice.at"
                          :datetime="notice.at"
                          :title="fmtTime(notice.at)"
                        >
                          {{ fmtMsgTime(notice.at) }}
                        </time>
                        <span class="cq-supervisor-system__source">
                          {{ supervisorSourceLabel(notice.source) || '系统' }}
                        </span>
                        <span class="cq-supervisor-system__seq">#{{ notice.seq }}</span>
                      </div>
                      <div class="cq-supervisor-system__text">{{ notice.text }}</div>
                    </article>
                  </div>
                </details>

                <template v-for="item in supervisorTimeline" :key="item.key">
                  <div v-if="item.kind === 'turn'" class="cq-supervisor-turn">
                    <span>
                      第 {{ item.turn }} 轮<template v-if="item.turnAction === 'end'">
                        · 结束</template>
                    </span>
                  </div>

                  <article
                    v-else-if="item.kind === 'message' && item.message"
                    class="cq-supervisor-msg"
                    :class="item.message.role === 'user' ? 'is-user' : 'is-assistant'"
                  >
                    <div
                      class="cq-supervisor-bubble"
                      :class="{
                        'is-pending': item.message.local === 'pending',
                        'has-attachments': Boolean(item.message.attachments?.length),
                      }"
                      :title="item.message.kind ? `kind: ${item.message.kind}` : undefined"
                    >
                      <!-- 附件：图片缩略图（fetch blob → objectURL，点开大图）/ 文件 chip（点击下载） -->
                      <div
                        v-if="item.message.attachments?.length"
                        class="cq-supervisor-attachments"
                      >
                        <template
                          v-for="att in item.message.attachments"
                          :key="`${att.kind}:${att.attachmentId}`"
                        >
                          <button
                            v-if="att.kind === 'image'"
                            type="button"
                            class="cq-supervisor-attachimg"
                            :class="{
                              'is-error': supervisorAttachmentView(att).status === 'error',
                              'is-loading': supervisorAttachmentView(att).status === 'loading',
                            }"
                            :title="supervisorImageTitle(att)"
                            @click="openSupervisorImagePreview(att)"
                          >
                            <img
                              v-if="supervisorImageUrl(att)"
                              :src="supervisorImageUrl(att)"
                              :alt="att.name || '附件图片'"
                              loading="lazy"
                            />
                            <span v-else class="cq-supervisor-attachimg__ph">
                              {{
                                supervisorAttachmentView(att).status === 'error'
                                  ? '加载失败 · 点击重试'
                                  : '加载中…'
                              }}
                            </span>
                          </button>
                          <button
                            v-else
                            type="button"
                            class="cq-supervisor-attachfile"
                            :title="supervisorFileTitle(att)"
                            @click="downloadSupervisorAttachment(att)"
                          >
                            <Icon name="download" :size="13" />
                            <span class="cq-supervisor-attachfile__name">
                              {{ att.name || '文件' }}
                            </span>
                            <span class="cq-supervisor-attachfile__size">
                              {{ fmtBytes(att.bytes) }}
                            </span>
                          </button>
                        </template>
                      </div>
                      <div v-if="item.message.text" class="cq-supervisor-bubble__text">
                        {{ item.message.text }}
                      </div>
                      <details v-if="item.message.reasoning" class="cq-supervisor-think">
                        <summary>思考 · {{ item.message.reasoning.length }} 字</summary>
                        <div class="cq-supervisor-think__body">{{ item.message.reasoning }}</div>
                      </details>
                      <div class="cq-supervisor-bubble__meta">
                        <span>{{ item.message.role === 'user' ? '你' : '主管' }}</span>
                        <span
                          v-if="item.message.role === 'user' && item.message.source"
                          class="cq-supervisor-bubble__source"
                        >
                          {{ supervisorSourceLabel(item.message.source) }}
                        </span>
                        <time
                          v-if="item.message.at"
                          :datetime="item.message.at"
                          :title="fmtTime(item.message.at)"
                        >
                          {{ fmtMsgTime(item.message.at) }}
                        </time>
                        <span
                          v-if="item.message.local === 'pending'"
                          class="cq-supervisor-bubble__flag"
                        >
                          发送中…
                        </span>
                        <span
                          v-if="item.message.interrupted"
                          class="cq-supervisor-bubble__flag is-interrupted"
                        >
                          已中断
                        </span>
                        <!-- 消息操作：hover/聚焦渐显，放在 meta 行里，不遮挡正文 -->
                        <span class="cq-supervisor-msg__actions">
                          <button
                            type="button"
                            class="cq-supervisor-msg__act"
                            title="复制这条消息（正文 + 附件文件名）"
                            @click="copySupervisorMessage(item.message)"
                          >
                            复制
                          </button>
                          <button
                            v-if="item.message.role === 'user'"
                            type="button"
                            class="cq-supervisor-msg__act"
                            title="把这条消息回填到输入框（附件不回填，不会自动发送）"
                            @click="resendSupervisorMessage(item.message)"
                          >
                            重发
                          </button>
                        </span>
                      </div>
                    </div>
                  </article>

                  <details
                    v-else-if="item.kind === 'tool' && item.activity"
                    class="cq-supervisor-tool"
                    :class="{
                      'is-error': item.activity.isError,
                      'is-pending': !item.activity.done,
                    }"
                  >
                    <summary class="cq-supervisor-tool__summary">
                      <span class="cq-supervisor-tool__icon" aria-hidden="true">
                        {{ supervisorToolView(item.activity).meta.icon }}
                      </span>
                      <span
                        class="cq-supervisor-tool__name"
                        :title="supervisorToolView(item.activity).meta.desc || item.activity.name"
                      >
                        {{ supervisorToolView(item.activity).meta.label }}
                      </span>
                      <span
                        class="cq-supervisor-tool__args"
                        :title="supervisorToolView(item.activity).summary"
                      >
                        {{ supervisorToolView(item.activity).summary }}
                      </span>
                      <span
                        v-if="supervisorToolView(item.activity).duration"
                        class="cq-supervisor-tool__dur"
                        :title="`耗时 ${supervisorToolView(item.activity).duration}`"
                      >
                        {{ supervisorToolView(item.activity).duration }}
                      </span>
                      <span
                        class="cq-supervisor-tool__state"
                        :title="supervisorToolView(item.activity).result"
                      >
                        {{ supervisorToolView(item.activity).result }}
                      </span>
                    </summary>
                    <div class="cq-supervisor-tool__body">
                      <template v-if="supervisorToolView(item.activity).argsJson">
                        <div class="cq-supervisor-tool__k">参数</div>
                        <pre>{{ supervisorToolView(item.activity).argsJson }}</pre>
                      </template>
                      <template v-if="supervisorToolView(item.activity).outputJson">
                        <div class="cq-supervisor-tool__k">结果</div>
                        <pre>{{ supervisorToolView(item.activity).outputJson }}</pre>
                      </template>
                      <div
                        v-if="
                          !supervisorToolView(item.activity).argsJson &&
                          !supervisorToolView(item.activity).outputJson
                        "
                        class="cq-supervisor-tool__k"
                      >
                        {{ item.activity.done ? '没有可展示的参数/输出' : '等待工具返回…' }}
                      </div>
                    </div>
                  </details>

                  <article v-else class="cq-supervisor-msg is-assistant">
                    <div
                      class="cq-supervisor-bubble cq-supervisor-bubble--stream"
                      :class="{ 'is-abandoned': supervisorStream?.ended === 'abandoned' }"
                    >
                      <div
                        v-if="supervisorStream && !supervisorStream.text && !supervisorStream.reasoning"
                        class="cq-supervisor-bubble--typing"
                      >
                        <span class="cq-supervisor-typing" aria-hidden="true"><i /><i /><i /></span>
                        <span>{{ supervisorStream.active ? '主管正在思考…' : '没有生成内容' }}</span>
                      </div>
                      <div v-else class="cq-supervisor-bubble__text">{{ supervisorStream?.text }}<span
                        v-if="supervisorStream?.active"
                        class="cq-supervisor-cursor"
                        aria-hidden="true"
                      /></div>
                      <details v-if="supervisorStream?.reasoning" class="cq-supervisor-think">
                        <summary>思考 · {{ supervisorStream.reasoning.length }} 字</summary>
                        <div class="cq-supervisor-think__body">{{ supervisorStream.reasoning }}</div>
                      </details>
                      <div class="cq-supervisor-bubble__meta">
                        <span>主管</span>
                        <span v-if="supervisorStream?.active" class="cq-supervisor-bubble__flag">
                          流式输出中…
                        </span>
                        <span
                          v-else-if="supervisorStream?.ended === 'abandoned'"
                          class="cq-supervisor-bubble__flag is-interrupted"
                        >
                          已中断
                        </span>
                      </div>
                    </div>
                  </article>
                </template>
              </template>

              <div
                v-if="supervisorStatus === 'running' && !supervisorDown && !supervisorStream"
                class="cq-supervisor-msg is-assistant"
              >
                <div class="cq-supervisor-bubble cq-supervisor-bubble--typing">
                  <span class="cq-supervisor-typing" aria-hidden="true"><i /><i /><i /></span>
                  <span>主管正在处理…</span>
                </div>
              </div>
            </div>

            <button
              v-if="supervisorUnread > 0 || !supervisorAtBottom"
              type="button"
              class="cq-supervisor__jump"
              :title="
                supervisorUnread > 0
                  ? `回到最新并清空 ${supervisorUnread} 条未读`
                  : '回到底部（跟随新消息）'
              "
              @click="jumpSupervisorToLatest"
            >
              ↓ {{ supervisorUnread > 0 ? `${supervisorUnread} 条新消息` : '跳到最新' }}
            </button>
          </div>

          <!-- 快捷指令：只在还没有任何消息（空白首屏）时出现，避免日常对话被提示挤占 -->
          <div
            v-if="!supervisorDraft.trim() && supervisorMessages.length === 0"
            class="cq-supervisor__prompts"
            role="group"
            aria-label="快捷指令"
          >
            <button
              v-for="prompt in SUPERVISOR_PROMPTS"
              :key="prompt"
              type="button"
              class="cq-supervisor-prompt"
              :title="`填入输入框：${prompt}`"
              @click="useSupervisorExample(prompt)"
            >
              {{ prompt }}
            </button>
          </div>

          <div
            class="cq-supervisor__composer"
            :class="{ 'is-dragover': supervisorDragOver }"
            @dragenter="onSupervisorDragEnter"
            @dragover="onSupervisorDragOver"
            @drop="onSupervisorDrop"
          >
            <!-- 附件工具条 + 待发 chips（粘贴/拖拽/选择三种入口都收口到 addSupervisorFiles） -->
            <div class="cq-supervisor__attachzone">
              <div class="cq-supervisor__attachbar">
                <input
                  ref="supervisorFileInputRef"
                  class="cq-supervisor__fileinput"
                  type="file"
                  multiple
                  :accept="SUPERVISOR_ATTACHMENT_ACCEPT"
                  tabindex="-1"
                  aria-hidden="true"
                  @change="onSupervisorFilePicked"
                />
                <button
                  type="button"
                  class="ui-btn ui-btn--ghost ui-btn--sm cq-supervisor__attachbtn"
                  :disabled="supervisorAttachments.length >= SUPERVISOR_ATTACHMENT_MAX"
                  :title="`添加图片或文件（单条消息最多 ${SUPERVISOR_ATTACHMENT_MAX} 个）`"
                  @click="openSupervisorFilePicker"
                >
                  <svg
                    class="cq-supervisor__attachicon"
                    width="13"
                    height="13"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.8"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <path
                      d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"
                    />
                  </svg>
                  附件
                </button>
                <span class="cq-supervisor__attachhint">
                  可粘贴图片 / 拖拽文件到输入区 · 单个 ≤
                  {{ fmtBytes(SUPERVISOR_ATTACHMENT_MAX_BYTES) }}
                </span>
                <span
                  v-if="supervisorAttachments.length"
                  class="cq-supervisor__attachcount"
                >
                  {{ supervisorAttachments.length }}/{{ SUPERVISOR_ATTACHMENT_MAX }}
                </span>
              </div>

              <div v-if="supervisorAttachments.length" class="cq-supervisor__attachlist">
                <div
                  v-for="att in supervisorAttachments"
                  :key="att.id"
                  class="cq-supervisor-chip"
                  :class="`is-${att.status}`"
                >
                  <span class="cq-supervisor-chip__thumb">
                    <img
                      v-if="att.kind === 'image' && att.previewUrl"
                      :src="att.previewUrl"
                      :alt="att.name"
                    />
                    <span v-else class="cq-supervisor-chip__ext">
                      {{ attachmentExtLabel(att.name) }}
                    </span>
                  </span>
                  <span class="cq-supervisor-chip__body">
                    <span class="cq-supervisor-chip__name" :title="att.name">{{ att.name }}</span>
                    <span class="cq-supervisor-chip__meta">
                      <span>{{ fmtBytes(att.bytes) }}</span>
                      <span v-if="att.status === 'uploading'">上传中…</span>
                      <span v-else-if="att.status === 'queued'">排队中…</span>
                      <span v-else-if="att.status === 'ready'">已就绪</span>
                      <span v-else class="cq-supervisor-chip__err" :title="att.error">
                        {{ att.error || '上传失败' }}
                      </span>
                    </span>
                  </span>
                  <button
                    v-if="att.status === 'error'"
                    type="button"
                    class="cq-supervisor-chip__act"
                    title="重试上传"
                    @click="retrySupervisorAttachment(att)"
                  >
                    <Icon name="refresh" :size="12" />
                  </button>
                  <button
                    type="button"
                    class="cq-supervisor-chip__act"
                    :title="att.status === 'uploading' ? '移除（上传会被丢弃）' : '移除附件'"
                    @click="removeSupervisorAttachment(att)"
                  >
                    <Icon name="close" :size="12" />
                  </button>
                </div>
              </div>
            </div>

            <textarea
              ref="supervisorInputRef"
              v-model="supervisorDraft"
              class="cq-supervisor__input"
              rows="2"
              :maxlength="SUPERVISOR_MAX_CHARS"
              placeholder="直接对主管说：了解公司状态、安排/调整工作、追问某个决策…"
              aria-label="发给主管的消息"
              @keydown="onSupervisorKeydown"
              @paste="onSupervisorPaste"
            />
            <div class="cq-supervisor__side">
              <span
                class="cq-supervisor__count"
                :class="{
                  'is-warn': supervisorDraftLength > 3600,
                  'is-bad': supervisorDraftLength > SUPERVISOR_MAX_CHARS,
                }"
              >
                {{ supervisorDraftLength }}/{{ SUPERVISOR_MAX_CHARS }}
              </span>
              <button
                class="ui-btn ui-btn--primary ui-btn--sm cq-supervisor__send"
                :disabled="!supervisorCanSend"
                :title="
                  supervisorAttachmentUploading
                    ? '附件上传中，完成后才能发送'
                    : supervisorDraft.trim() || supervisorReadyAttachments.length
                      ? '发送（Enter）'
                      : '输入文字或添加附件后发送'
                "
                @click="sendSupervisorDraft"
              >
                <Icon v-if="supervisorSending" name="refresh" :size="13" class="cq-spin" />
                {{ supervisorSending ? '发送中…' : '发送' }}
              </button>
            </div>
            <div class="cq-supervisor__hintbar">
              <span>
                <kbd>Enter</kbd> 发送 · <kbd>Shift</kbd>+<kbd>Enter</kbd> 换行 ·
                <kbd>Ctrl</kbd>+<kbd>Enter</kbd> 也发送
              </span>
              <span
                v-if="supervisorAttachmentUploading"
                class="cq-supervisor__hintbar-warn"
              >
                附件上传中，完成后才能发送
              </span>
              <span v-else-if="supervisorDown" class="cq-supervisor__hintbar-warn">
                运行时未启动，先点上方「启动运行时」
              </span>
              <span
                v-else-if="supervisorStreamPhase === 'failed'"
                class="cq-supervisor__hintbar-warn"
              >
                实时通道未连接，回复可能不会自动出现；点上方「重试连接」或「刷新」
              </span>
              <span v-else-if="supervisorStatus === 'running'" class="cq-supervisor__hintbar-warn">
                主管正在处理，新消息会按运行时策略排队／插话；可点右上「停止」中断
              </span>
            </div>
            <!-- 拖拽遮罩：盖住整个输入区（工具条 + chips + 文本框），提示松开添加 -->
            <div v-if="supervisorDragOver" class="cq-supervisor__dropmask" aria-hidden="true">
              松开即可添加附件
            </div>
          </div>
        </div>
        </div>
      </SectionCard>
    </div>

    <!-- ───────── 控制台抽屉：运行状态 / 模型接入 / 决策与工单 / 自动化 / 工具能力 ───────── -->
    <Teleport to="body">
      <Transition name="cq-drawer">
        <div
          v-if="consoleOpen"
          class="cq-drawer"
          role="dialog"
          aria-modal="true"
          aria-label="AI 控制台"
          @keydown="onConsoleKeydown"
        >
          <div class="cq-drawer__mask" @click="closeConsole" />
          <aside ref="consolePanelRef" class="cq-drawer__panel" tabindex="-1">
            <header class="cq-drawer__head">
              <div class="cq-drawer__titles">
                <h2 class="cq-drawer__title">控制台</h2>
                <p class="cq-drawer__desc">
                  运行状态 · 模型接入 · 决策与工单 · 自动化 · 工具能力 —— 低频操作默认收在这里，聊天始终占主界面
                </p>
              </div>
              <button
                type="button"
                class="ui-btn ui-btn--ghost ui-btn--icon ui-btn--sm cq-drawer__close"
                title="关闭（Esc）"
                aria-label="关闭控制台"
                @click="closeConsole"
              >
                <Icon name="close" :size="14" />
              </button>
            </header>

            <nav class="cq-drawer__nav" aria-label="控制台分区">
              <button
                v-for="item in CONSOLE_SECTIONS"
                :key="item.key"
                type="button"
                class="cq-drawer__navbtn"
                :title="`跳到「${item.label}」`"
                @click="scrollConsoleTo(item.key)"
              >
                {{ item.label }}
              </button>
            </nav>

            <div ref="consoleBodyRef" class="cq-drawer__body">
              <!-- 0. 运行状态（进程/就绪 + 启停） -->
              <section
                :id="CONSOLE_RUNTIME_ID"
                class="cq-ai-section cq-drawer__sec"
                :class="{ 'is-focus': focusKey === 'runtime' }"
              >
                <SectionCard
                  title="运行状态"
                  desc="AI 进程在不在跑、怎么启停；详细诊断与安装看门狗在「设置/诊断」"
                >
                  <template #actions>
                    <div class="cq-ai-actions">
                      <span v-if="statusError" class="cq-chip cq-chip--bad" :title="statusError">
                        状态读不到
                      </span>
                      <button
                        class="ui-btn ui-btn--ghost ui-btn--sm"
                        :disabled="statusLoading"
                        @click="loadStatus()"
                      >
                        <Icon name="refresh" :size="13" :class="{ 'cq-spin': statusLoading }" />
                        刷新
                      </button>
                    </div>
                  </template>

                  <div class="cq-supervisor-runtime">
                    <span
                      class="cq-supervisor-dot"
                      :class="`cq-supervisor-dot--${runtimeState.tone}`"
                    />
                    <span class="cq-supervisor-runtime__label">AI 运行时</span>
                    <span class="cq-supervisor-runtime__state" :title="runtimeDetailTitle">
                      {{ runtimeLineLabel }}
                    </span>
                    <span
                      v-if="statusError"
                      class="cq-supervisor-runtime__err"
                      :title="statusError"
                    >
                      状态读不到
                    </span>
                    <span class="cq-supervisor-runtime__spacer" />
                    <button
                      v-if="!runtime?.running"
                      class="ui-btn ui-btn--primary ui-btn--sm"
                      :disabled="runtimeActing || supervisorStarting"
                      @click="startSupervisorFromChat"
                    >
                      <Icon name="play" :size="13" />
                      {{ runtimeActing || supervisorStarting ? '启动中…' : '启动运行时' }}
                    </button>
                    <button
                      v-else
                      class="ui-btn ui-btn--danger ui-btn--sm"
                      :disabled="runtimeActing"
                      @click="doStop"
                    >
                      <Icon name="stop" :size="13" />
                      {{ runtimeActing ? '停止中…' : '停止运行时' }}
                    </button>
                  </div>

                  <dl class="cq-ai-kvlist cq-ai-gap">
                    <div class="cq-ai-kvlist__row">
                      <dt>进程</dt>
                      <dd>
                        {{ runtimeState.label }}
                        <template v-if="runtime?.pid"> · pid {{ runtime.pid }}</template>
                      </dd>
                    </div>
                    <div class="cq-ai-kvlist__row">
                      <dt>就绪</dt>
                      <dd>{{ loadText || '—' }}</dd>
                    </div>
                    <div class="cq-ai-kvlist__row">
                      <dt>看门狗</dt>
                      <dd>{{ watchdogSummary.label }} · {{ watchdogSummary.detail }}</dd>
                    </div>
                    <div class="cq-ai-kvlist__row">
                      <dt>最近探测</dt>
                      <dd>{{ statusAt ? fmtTime(statusAt) : '—' }}</dd>
                    </div>
                    <div class="cq-ai-kvlist__row">
                      <dt>主管会话</dt>
                      <dd>{{ supervisorSessionTip }}</dd>
                    </div>
                  </dl>
                </SectionCard>
              </section>

              <!-- 1. 模型接入 -->
    <div
      :id="AI_SECTION_IDS.models"
      class="cq-ai-section"
      :class="{ 'is-focus': focusKey === 'models' }"
    >
      <SectionCard
        title="模型接入（多模型 API）"
        desc="AI 用哪个模型由这里决定：provider 用 API Key 接入；完整管理（多厂商 Key / 模型目录同步 / 余额 / 用量 / 诊断）在「设置 → 模型接入」"
        :padded="!modelsCollapsed"
      >
        <template #actions>
          <div class="cq-ai-actions">
            <!-- 模型接入的唯一编辑入口在设置页；控制台只保留摘要与本链接 -->
            <RouterLink
              class="ui-btn ui-btn--ghost ui-btn--sm"
              to="/settings"
              title="到设置页管理模型接入：多厂商 API Key、模型目录同步、余额 / 用量、连接诊断"
            >
              <Icon name="settings" :size="13" /> 在设置中管理
            </RouterLink>
            <span v-if="modelsDirty" class="cq-chip cq-chip--warn">有未保存改动</span>
            <span v-if="needsRestart" class="cq-chip cq-chip--warn">需重启生效</span>
            <button
              class="ui-btn ui-btn--ghost ui-btn--sm"
              :disabled="modelsLoading || modelsSaving"
              @click="loadModels"
            >
              <Icon name="refresh" :size="13" /> 刷新
            </button>
            <button class="ui-btn ui-btn--sm" :disabled="modelsSaving" @click="openCreateProvider">
              <Icon name="plus" :size="13" /> 新增提供方
            </button>
            <button
              class="ui-btn ui-btn--primary ui-btn--sm"
              :disabled="modelsSaving || modelsLoading || !modelsDirty"
              @click="persistModels(false)"
            >
              <Icon v-if="modelsSaving" name="refresh" :size="13" class="cq-spin" />
              {{ modelsSaving ? '保存中…' : '保存配置' }}
            </button>
            <button
              class="ui-btn ui-btn--ghost ui-btn--sm"
              :aria-expanded="!modelsCollapsed"
              @click="modelsCollapsed = !modelsCollapsed"
            >
              {{ modelsCollapsed ? '▸ 展开' : '▾ 收起' }}
            </button>
          </div>
        </template>

        <div v-show="!modelsCollapsed">
        <div v-if="modelsError" class="cq-banner cq-banner--bad">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">{{ modelsError }}</div>
          <button class="ui-btn ui-btn--sm" :disabled="modelsLoading" @click="loadModels">重试</button>
        </div>

        <div v-if="needsRestart" class="cq-banner cq-banner--warn" style="margin-bottom: var(--sp-3)">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">模型配置已保存，需重启运行时生效</div>
            <div>当前运行时仍在使用旧配置；重启期间公司流程会短暂暂停。</div>
          </div>
          <button class="ui-btn ui-btn--sm" :disabled="modelsSaving" @click="persistModels(true)">
            <Icon name="refresh" :size="13" /> 应用并重启
          </button>
        </div>

        <div v-if="modelsWarnings.length" class="cq-banner cq-banner--info" style="margin-bottom: var(--sp-3)">
          <Icon name="info" :size="16" />
          <div class="cq-banner__body">
            <div class="cq-banner__title">后端提示</div>
            <ul class="cq-ai-warnlist">
              <li v-for="w in modelsWarnings" :key="w">{{ w }}</li>
            </ul>
          </div>
        </div>

        <Skeleton v-if="modelsLoading && !providers.length" />

        <template v-else>
          <!-- 默认模型：大号显示 + 直接改选 -->
          <div class="cq-ai-default">
            <div class="cq-ai-default__main">
              <div class="cq-ai-default__k">当前默认模型</div>
              <div class="cq-ai-default__model">
                <template v-if="defaultProvider && defaultModel">
                  {{ defaultProvider }}
                  <span class="cq-ai-default__sep">/</span>
                  {{ defaultModel }}
                </template>
                <template v-else>未配置</template>
              </div>
              <div class="cq-ai-default__meta">
                <span class="cq-chip" :class="defaultHasKey ? 'cq-chip--ok' : 'cq-chip--warn'">
                  {{ defaultHasKey ? 'API Key 可用' : 'API Key 缺失' }}
                </span>
                <span v-if="defaultProviderRow" class="cq-chip">
                  {{ modelApiLabel(defaultProviderRow.api) }}
                </span>
                <span v-if="credentialsText" class="cq-faint">凭据来源：{{ credentialsText }}</span>
                <span v-if="modelsUpdatedText" class="cq-faint">配置更新：{{ modelsUpdatedText }}</span>
              </div>
            </div>
            <div class="cq-ai-default__pick">
              <label class="cq-field">
                <span class="cq-label">Provider</span>
                <select v-model="defaultProvider" class="ui-select ui-select--sm">
                  <option v-for="p in providers" :key="p.id" :value="p.id">
                    {{ p.displayName || p.id }}
                  </option>
                </select>
              </label>
              <label class="cq-field">
                <span class="cq-label">Model</span>
                <select
                  v-model="defaultModel"
                  class="ui-select ui-select--sm"
                  :disabled="!defaultModelOptions.length"
                >
                  <option v-for="m in defaultModelOptions" :key="m.id" :value="m.id">
                    {{ m.id }}
                  </option>
                </select>
              </label>
            </div>
          </div>
          <p class="cq-hint cq-ai-gap">
            默认模型必须来自所选 provider 的模型列表；保存后如提示「需重启运行时生效」，点上方「应用并重启」。
          </p>

          <!-- provider 列表 -->
          <div v-if="providers.length" class="cq-table-wrap cq-ai-gap">
            <table class="tbl">
              <thead>
                <tr>
                  <th>提供方</th>
                  <th>API 协议</th>
                  <th>Base URL / 环境变量</th>
                  <th class="cq-right">模型</th>
                  <th>Key</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="p in providers" :key="p.id">
                  <td>
                    <div class="cq-ai-provider__name">{{ p.displayName || p.id }}</div>
                    <div class="cq-ai-provider__id">
                      {{ p.id }}
                      <span v-if="p.api === 'deepseek-messages'" class="cq-chip cq-chip--gold">
                        内置 API 路由
                      </span>
                      <span v-else-if="p.builtin" class="cq-chip cq-chip--gold">内置</span>
                    </div>
                  </td>
                  <td><code class="cq-mono cq-ai-code">{{ p.api }}</code></td>
                  <td class="cq-ai-provider__url">
                    <span v-if="p.baseURL" class="cq-mono" :title="p.baseURL">{{ p.baseURL }}</span>
                    <span v-else class="cq-faint">默认路由</span>
                    <div v-if="p.apiKeyEnv" class="cq-faint cq-mono">env: {{ p.apiKeyEnv }}</div>
                  </td>
                  <td class="cq-right cq-num">{{ (p.models ?? []).length }}</td>
                  <td>
                    <span
                      class="cq-chip"
                      :class="p.hasKey ? 'cq-chip--ok' : 'cq-chip--warn'"
                      :title="`hasKey=${p.hasKey}（模型配置 / 环境变量 / 运行时凭证文件任一可用）`"
                    >
                      {{ p.hasKey ? '可用' : '缺失' }}
                    </span>
                  </td>
                  <td class="cq-right">
                    <button class="ui-btn ui-btn--ghost ui-btn--sm" @click="openEditProvider(p)">
                      <Icon name="edit" :size="13" /> 编辑
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState
            v-else
            message="还没有模型提供方：点「新增提供方」接入第一个 API（内置 deepseek 路由也会在列表里）"
          />

          <p class="cq-hint cq-ai-gap">
            API Key 只在后端/运行时侧保存：这里只显示「可用 / 缺失」（hasKey），编辑时留空表示保持原 key。
            本页不会回显 key，也不会把它写进日志。
          </p>
        </template>
        </div>
      </SectionCard>
    </div>

    <!-- ───────── 3. 决策与工单（监督；全量列表，与聊天「待你决定」同一份数据） ───────── -->
    <div
      :id="AI_SECTION_IDS.decisions"
      class="cq-ai-section"
      :class="{ 'is-focus': focusKey === 'decisions' }"
    >
      <SectionCard
        title="决策与工单（监督）"
        :desc="`AI 需要人授权/审批时会写到这里（最近 ${REPLIES_LIMIT} 条待决，最新在前）；答复在聊天「待你决定」就地完成，这里看全部（含已答复）`"
        :padded="!decisionsCollapsed"
      >
        <template #actions>
          <div class="cq-ai-actions">
            <span v-if="pendingCount" class="cq-chip cq-chip--warn">待处理 {{ pendingCount }}</span>
            <span v-else-if="attention.length" class="cq-chip cq-chip--ok">已全部答复</span>
            <span v-if="attention.length" class="cq-chip cq-chip--muted">{{ attention.length }} 条</span>
            <button class="ui-btn ui-btn--ghost ui-btn--sm" :disabled="decisionsLoading" @click="loadDecisions">
              <Icon name="refresh" :size="13" /> 刷新
            </button>
            <button
              class="ui-btn ui-btn--ghost ui-btn--sm"
              :aria-expanded="!decisionsCollapsed"
              @click="decisionsCollapsed = !decisionsCollapsed"
            >
              {{ decisionsCollapsed ? '▸ 展开' : '▾ 收起' }}
            </button>
          </div>
        </template>

        <div v-show="!decisionsCollapsed">
        <div v-if="decisionsError" class="cq-banner cq-banner--bad">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            {{ decisionsError }}
            <div class="cq-faint">
              <code>replies.jsonl</code> 还没生成时后端返回空列表（不是错误）；这里失败通常是后端未启动或端点未部署。
            </div>
          </div>
          <button class="ui-btn ui-btn--sm" :disabled="decisionsLoading" @click="loadDecisions">重试</button>
        </div>

        <div v-if="decisionsAnsweredError" class="cq-banner cq-banner--warn" style="margin-bottom: var(--sp-2)">
          <Icon name="alert" :size="16" />
          <div class="cq-banner__body">
            「已答复」状态没读到（不影响待决列表）：{{ decisionsAnsweredError }}
          </div>
        </div>

        <Skeleton v-if="decisionsLoading && !attention.length" />

        <div v-if="attention.length" class="cq-replies">
          <article
            v-for="r in attention"
            :key="r.id"
            class="cq-reply cq-reply--attention"
            :class="{ 'is-answered': !!answerOf(r) }"
          >
            <div class="cq-reply__head">
              <span class="cq-reply__time" :title="fmtTime(r.at)">{{ fmtRelTime(r.at) }}</span>
              <span class="cq-chip cq-chip--warn cq-reply__kind">{{ replyKindLabel(r.kind) }}</span>
              <span
                class="cq-chip"
                :class="`cq-chip--${replySourceTone(r.source)}`"
                :title="`来源：${r.source}`"
              >
                {{ replySourceLabel(r.source) }}
              </span>
              <span class="cq-reply__conv" :title="r.thread || r.conversation">
                {{ r.conversation || '—' }}
              </span>
              <span v-if="r.ticket_id" class="cq-reply__ticket" :title="`ticket_id: ${r.ticket_id}`">
                {{ r.ticket_id }}
              </span>
              <span
                v-if="r.role"
                class="cq-chip"
                :class="`cq-chip--${replyRoleTone(r.role)}`"
                :title="`role: ${r.role}`"
              >
                {{ replyRoleLabel(r.role) }}
              </span>
              <span class="cq-chip" :class="answerOf(r) ? 'cq-chip--ok' : 'cq-chip--warn'">
                {{ answerOf(r) ? '已答复' : '待人处理' }}
              </span>
            </div>
            <div class="cq-reply__text" :title="r.text">{{ r.text }}</div>

            <div v-if="answerOf(r)" class="cq-reply__answer">
              <div class="cq-reply__answer-head">
                <span class="cq-chip cq-chip--ok">人已答复</span>
                <span class="cq-reply__time" :title="fmtTime(answerOf(r)?.at)">
                  {{ fmtRelTime(answerOf(r)?.at) }}
                </span>
                <span class="cq-faint">
                  {{ answerOf(r)?.sender_name || answerOf(r)?.sender || '—' }}
                </span>
              </div>
              <div class="cq-reply__answer-text" :title="answerOf(r)?.text">
                {{ answerOf(r)?.text }}
              </div>
            </div>
            <div v-else class="cq-reply__act">
              <button class="ui-btn ui-btn--sm" @click="emit('go', 'overview')">
                <Icon name="chat" :size="13" /> 去总览答复
              </button>
              <span class="cq-faint">也可在聊天「待你决定」直接答复；答复写回人机会话，不构成下单或审批</span>
            </div>
          </article>
        </div>
        <EmptyState
          v-else-if="!decisionsLoading && !decisionsError"
          message="当前没有待决：AI 需要人授权 / 审批时会写到这里"
        />

        <div class="cq-faint cq-ai-gap cq-ai-note">
          这里看全量（含已答复）：直接答复在聊天「待你决定」完成，或到「总览 · 最近公司回复」；
          完整决策与工单历史在「审计」，投委会决策在「风控」。
          <template v-if="decisionsAt"> · 最近读取 {{ fmtTime(decisionsAt) }}</template>
        </div>
        </div>
      </SectionCard>
    </div>

    <!-- ───────── 4. 自动化控制（只读 + 导航；默认折叠） ───────── -->
    <div
      :id="AI_SECTION_IDS.automation"
      class="cq-ai-section"
      :class="{ 'is-focus': focusKey === 'automation' }"
    >
      <SectionCard
        title="自动化控制"
        desc="谁会自己跑：调度器 / 看门狗 / 首启章程 / 告警；配置统一在「设置/诊断」，这里只读状态"
        :padded="!automationCollapsed"
      >
        <template #actions>
          <div class="cq-ai-actions">
            <span v-if="automationLoading" class="cq-chip cq-chip--muted">读取中…</span>
            <button
              class="ui-btn ui-btn--ghost ui-btn--sm"
              :aria-expanded="!automationCollapsed"
              @click="automationCollapsed = !automationCollapsed"
            >
              {{ automationCollapsed ? '▸ 展开' : '▾ 收起' }}
            </button>
          </div>
        </template>

        <div v-show="!automationCollapsed">
        <div class="cq-ai-cards">
          <button
            v-for="card in automationCards"
            :key="card.key"
            type="button"
            class="cq-ai-card"
            :title="`去「设置/诊断」查看${card.title}`"
            @click="emit('go', 'settings')"
          >
            <div class="cq-ai-card__head">
              <span class="cq-ai-card__title">
                <Icon :name="card.icon" :size="14" /> {{ card.title }}
              </span>
              <span class="cq-chip" :class="`cq-chip--${card.tone}`">{{ card.state }}</span>
            </div>
            <div class="cq-ai-card__desc">{{ card.detail }}</div>
            <div class="cq-ai-card__go">去设置/诊断 →</div>
          </button>
        </div>
        <div v-if="automationLoading && !scheduler && !firstRun" class="cq-hint cq-ai-gap">
          正在读取自动化状态…
        </div>

        <details ref="agentToolsRef" class="cq-ai-fold" @toggle="onAgentToolsToggle">
          <summary>
            <Icon name="agentops" :size="13" />
            Agent 自动化工具（识屏驱动券商客户端）
            <span class="cq-ai-fold__hint">— 给 AI 与故障排查用；人工请直接操作券商客户端</span>
          </summary>
          <div class="cq-ai-fold__body">
            <AgentTools v-if="agentToolsOpen" />
          </div>
        </details>
        </div>
      </SectionCard>
    </div>

    <!-- ───────── 底部：工具能力（只读 / 按需，折叠） ───────── -->
    <div
      :id="AI_SECTION_IDS.tools"
      class="cq-ai-section"
      :class="{ 'is-focus': focusKey === 'tools' }"
    >
      <details ref="toolsRef" class="cq-ai-fold" @toggle="onToolsToggle">
        <summary>
          <Icon name="sparkles" :size="13" />
          工具能力（只读 / 按需）
          <span class="cq-ai-fold__hint">— 信号扫描 · 个股深挖 · 组合重平衡；只做分析，不会下单</span>
        </summary>
        <div class="cq-ai-fold__body">
          <AgentOps v-if="toolsOpen" embedded />
        </div>
      </details>
    </div>
            </div>
          </aside>
        </div>
      </Transition>
    </Teleport>

    <!-- ───────── 模型 provider 编辑弹窗 ───────── -->
    <Teleport to="body">
      <Transition name="cq-dialog">
        <div v-if="draft" class="cq-dialog">
          <div class="cq-dialog__mask" @click="closeProviderEditor" />
          <div class="cq-dialog__panel" role="dialog" aria-modal="true" aria-label="模型提供方配置">
            <header class="cq-dialog__head">
              <div>
                <h3 class="cq-dialog__title">
                  {{ draft.mode === 'create' ? '新增模型提供方' : '编辑模型提供方' }}
                </h3>
                <p class="cq-dialog__desc">
                  API Key 只提交给后端，界面不回显；编辑已保存的 key 时留空即保持。
                </p>
              </div>
              <button
                type="button"
                class="ui-btn ui-btn--ghost ui-btn--icon ui-btn--sm"
                title="关闭"
                aria-label="关闭"
                @click="closeProviderEditor"
              >
                <Icon name="close" :size="15" />
              </button>
            </header>

            <div class="cq-dialog__body">
              <div class="cq-form">
                <label class="cq-field">
                  <span class="cq-label">Provider ID<span class="cq-req">*</span></span>
                  <input
                    v-model="draft.id"
                    class="ui-input ui-input--sm"
                    :disabled="draft.mode === 'edit'"
                    placeholder="deepseek-official"
                    spellcheck="false"
                    autocomplete="off"
                  />
                  <span class="cq-hint">
                    小写字母开头，2–32 位（小写字母/数字/短横线）；保存后不再修改
                  </span>
                </label>
                <label class="cq-field">
                  <span class="cq-label">显示名<span class="cq-req">*</span></span>
                  <input
                    v-model="draft.displayName"
                    class="ui-input ui-input--sm"
                    placeholder="DeepSeek 官方"
                    spellcheck="false"
                    autocomplete="off"
                  />
                </label>
                <label class="cq-field">
                  <span class="cq-label">API 协议<span class="cq-req">*</span></span>
                  <select v-model="draft.api" class="ui-select ui-select--sm" :disabled="draft.builtin">
                    <option
                      v-for="api in AGENT_MODEL_APIS"
                      :key="api"
                      :value="api"
                      :disabled="api === 'deepseek-messages' && !draft.builtin"
                    >
                      {{ api
                      }}<template v-if="api === 'deepseek-messages' && !draft.builtin">（仅内置路由可用）</template>
                    </option>
                  </select>
                  <span class="cq-hint">{{ modelApiHint(draft.api) }}</span>
                </label>
                <label class="cq-field">
                  <span class="cq-label">Base URL{{ draft.builtin ? '' : '*' }}</span>
                  <input
                    v-model="draft.baseURL"
                    class="ui-input ui-input--sm"
                    :placeholder="
                      draft.builtin
                        ? '内置路由：可留空（用运行时内置端点）'
                        : 'https://api.example.com/v1'
                    "
                    spellcheck="false"
                    autocomplete="off"
                  />
                  <span class="cq-hint">自定义 provider 必填（http/https）</span>
                </label>
                <label class="cq-field">
                  <span class="cq-label">API Key</span>
                  <input
                    v-model="draft.apiKey"
                    class="ui-input ui-input--sm"
                    type="password"
                    :placeholder="draft.hasKey ? '已有可用 Key，留空保持' : 'sk-…（只提交给后端，不会回显）'"
                    spellcheck="false"
                    autocomplete="new-password"
                  />
                  <span class="cq-hint">留空 = 保持已保存的 key；新建时需填 key 或改用环境变量</span>
                </label>
                <label class="cq-field">
                  <span class="cq-label">API Key 环境变量（可选）</span>
                  <input
                    v-model="draft.apiKeyEnv"
                    class="ui-input ui-input--sm"
                    :placeholder="draftDefaultEnv"
                    spellcheck="false"
                    autocomplete="off"
                  />
                  <span class="cq-hint">留空 = 后端自动使用 {{ draftDefaultEnv }}</span>
                </label>
              </div>

              <label class="cq-field">
                <span class="cq-label">模型<span class="cq-req">*</span></span>
                <textarea
                  v-model="draft.modelsText"
                  class="ui-textarea"
                  rows="4"
                  spellcheck="false"
                  :placeholder="MODELS_TEXT_PLACEHOLDER"
                />
                <span class="cq-hint">
                  每行 <code>id[,contextWindow]</code>；第二列是数字就当上下文窗口，否则当显示名
                </span>
              </label>

              <div v-if="draftTest" class="cq-ai-test" :class="draftTest.ok ? 'is-ok' : 'is-bad'">
                <Icon :name="draftTest.ok ? 'check' : 'alert'" :size="14" />
                <span v-if="draftTest.ok">
                  探活成功<template v-if="draftTest.kind === 'credential'">（内置路由：只校验凭据）</template>
                  <template v-if="draftTest.status">（HTTP {{ draftTest.status }}）</template>
                  <template v-if="draftTestModelIds.length">
                    · 上游返回 {{ draftTestModelIds.length }} 个模型：{{
                      draftTestModelIds.slice(0, 4).join(' / ')
                    }}<template v-if="draftTestModelIds.length > 4"> …</template>
                  </template>
                </span>
                <span v-else>
                  探活失败：{{
                    draftTest.error || (draftTest.status ? `HTTP ${draftTest.status}` : '未知原因')
                  }}
                </span>
              </div>

              <div v-if="draft.error" class="cq-dialog__error">{{ draft.error }}</div>
            </div>

            <footer class="cq-dialog__foot">
              <button
                v-if="draft.mode === 'edit' && !draft.builtin"
                type="button"
                class="ui-btn ui-btn--danger ui-btn--sm cq-dialog__danger"
                :disabled="modelsSaving"
                @click="removeProvider"
              >
                <Icon name="trash" :size="13" /> 移除
              </button>
              <button type="button" class="ui-btn ui-btn--sm" :disabled="draftTesting" @click="testDraft">
                <Icon v-if="draftTesting" name="refresh" :size="13" class="cq-spin" />
                {{ draftTesting ? '测试中…' : '测试连接' }}
              </button>
              <button
                type="button"
                class="ui-btn ui-btn--ghost ui-btn--sm"
                :disabled="draftTesting || modelsSaving"
                @click="closeProviderEditor"
              >
                取消
              </button>
              <button
                type="button"
                class="ui-btn ui-btn--primary ui-btn--sm"
                :disabled="modelsSaving"
                @click="saveProviderEditor"
              >
                <Icon v-if="modelsSaving" name="refresh" :size="13" class="cq-spin" />
                {{ modelsSaving ? '保存中…' : '保存并写入后端' }}
              </button>
            </footer>
          </div>
        </div>
      </Transition>
    </Teleport>

    <!-- 附件图片大图预览（objectURL 来自附件字节缓存，关闭不 revoke） -->
    <Teleport to="body">
      <div
        v-if="supervisorPreview"
        class="cq-attach-preview"
        role="dialog"
        aria-modal="true"
        aria-label="附件图片预览"
        @click.self="closeSupervisorImagePreview"
      >
        <div class="cq-attach-preview__panel">
          <div class="cq-attach-preview__bar">
            <span class="cq-attach-preview__name" :title="supervisorPreview.name">
              {{ supervisorPreview.name }}
            </span>
            <button
              type="button"
              class="ui-btn ui-btn--ghost ui-btn--sm"
              title="下载原图"
              @click="downloadSupervisorAttachment(supervisorPreview.ref)"
            >
              <Icon name="download" :size="13" /> 下载
            </button>
            <button
              type="button"
              class="ui-btn ui-btn--sm"
              title="关闭（Esc）"
              @click="closeSupervisorImagePreview"
            >
              <Icon name="close" :size="13" />
            </button>
          </div>
          <img
            class="cq-attach-preview__img"
            :src="supervisorPreview.url"
            :alt="supervisorPreview.name"
            @click="closeSupervisorImagePreview"
          />
          <div class="cq-attach-preview__hint">点击图片或按 Esc 关闭</div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
