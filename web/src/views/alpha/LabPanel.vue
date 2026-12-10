<script setup lang="ts">
/**
 * Alpha Lab 主面板 —— 「结论优先，证据按需」。
 *
 * 布局（自上而下）：
 *   ① 研究主管：一行工具条（目标/轮数/开跑）
 *   ② 左：研究注册表（紧凑行）    ③ 右：结论卡（判定 + 4 个 KPI + 研究结论）
 *   ④ 证据：逐种子 / 成本 / 审计 / 规格 / 日志 —— 一次只显示一个
 *   ⑤ 系统状态（引擎、自动研究、简报）收进抽屉
 *
 * 做减法的原则：
 *   · 首屏必须回答「这轮研究结论是什么」，而不是「系统有哪些功能」；
 *   · 一切说明文字 > 1 行就收进 tooltip / 抽屉；
 *   · 数字格式统一走 `format.ts`，缺失一律「—」。
 */
import { computed, onMounted, ref, watch } from 'vue'
import LoadingBlock from '@/components/ui/LoadingBlock.vue'
import Icon from '@/components/Icon.vue'
import Drawer from '@/components/ui/Drawer.vue'
import { useJobsStore } from '@/stores/jobs'
import { useToastStore } from '@/stores/toast'
import {
  addStudyNote, createStudy, freezeStudy, getLabHealth, getLabMeta, getStudy, getReport,
  getSchedule, listStudies, quickStart, reauditStudy, runScheduleNow, runStudy,
  runWeeklyNow, saveSchedule, startAgentCycle,
} from '@/api/alphaLab'
import type {
  LabMeta, ReportItem, ScheduleConfig, StudyDetail, StudyListItem, StudyRun,
} from '@/api/alphaLab'
import {
  STATE_LABEL, VERDICT_ICON, VERDICT_LABEL, clampText, fmtDays, fmtDec, fmtInt, fmtPP,
  fmtPct, fmtRatio, fmtScore, toneClass,
} from './format'
import AuditChecklist from './AuditChecklist.vue'
import StudyWizard from './StudyWizard.vue'

const jobs = useJobsStore()
const toast = useToastStore()

// ─────────── 状态 ───────────
const meta = ref<LabMeta | null>(null)
const health = ref<{ ok: boolean; checks: Record<string, unknown> } | null>(null)
const studies = ref<StudyListItem[]>([])
const loading = ref(true)
const selectedId = ref<number | null>(null)
const detail = ref<StudyDetail | null>(null)
const detailLoading = ref(false)
const busy = ref(false)
const wizardOpen = ref(false)
const sysOpen = ref(false)
const reportOpen = ref(false)
const reportName = ref('')
const reportText = ref('')

// 研究主管
const goal = ref('')
const cycles = ref(1)
const agentJobId = ref<string | null>(null)
const runJobId = ref<string | null>(null)

// 证据 tab
type EviTab = 'seeds' | 'cost' | 'audit' | 'spec' | 'notes'
const eviTab = ref<EviTab>('seeds')
const showAllAudit = ref(false)
const noteDraft = ref('')
const noteExpanded = ref(false)

// 自动研究
const schedule = ref<ScheduleConfig | null>(null)
const scheduleSaving = ref(false)
const reports = ref<ReportItem[]>([])

const llmReady = computed(() => !!(health.value?.checks as { llm?: boolean })?.llm)
const jobOf = (id: string | null) => (id ? jobs.map[id] : undefined)
const agentJob = computed(() => jobOf(agentJobId.value))
const runJob = computed(() => jobOf(runJobId.value))
const activeJob = computed(() =>
  [agentJob.value, runJob.value].find((j) => j && (j.status === 'running' || j.status === 'queued')) || null)

const latestAudit = computed(() => detail.value?.audits?.[0]?.audit || null)
const latestRun = computed<StudyRun | null>(() => {
  const done = (detail.value?.runs || []).filter((r) => r.status === 'done' && r.aggregate)
  return done.length ? done[done.length - 1] : null
})
const agg = computed(() => latestRun.value?.aggregate || null)
const isExternal = computed(() => (latestRun.value?.context as { engine?: string } | undefined)?.engine === 'factor_gpt')
const isSmoke = computed(() => !!(latestRun.value?.context as { smoke?: boolean } | undefined)?.smoke)
const seedRows = computed(() => (latestRun.value?.per_seed || []).map((e) => {
  const gaEx = e.ga?.combo?.oos?.ex_ann ?? e.ga?.best?.oos?.ex_ann ?? null
  const rdEx = e.random?.combo?.oos?.ex_ann ?? e.random?.best?.oos?.ex_ann ?? null
  const gaQ = (e.ga?.best?.oos as { quality_auc?: number } | undefined)?.quality_auc ?? null
  const rdQ = (e.random?.best?.oos as { quality_auc?: number } | undefined)?.quality_auc ?? null
  return {
    seed: e.seed,
    ga: isExternal.value ? gaQ : gaEx,
    rd: isExternal.value ? rdQ : rdEx,
    diff: gaEx != null && rdEx != null ? gaEx - rdEx : (gaQ != null && rdQ != null ? gaQ - rdQ : null),
    formula: e.ga?.best?.formula || '—',
    external: isExternal.value,
  }
}))
const costRows = computed(() => latestRun.value?.cost_sensitivity?.rows || [])
const notes = computed(() => (detail.value?.notes || []).slice().reverse())
const lastNote = computed(() => notes.value[0]?.text || '')

const verdictKey = computed(() => latestAudit.value?.verdict || detail.value?.verdict || 'pending')
const verdictLabel = computed(() => VERDICT_LABEL[verdictKey.value] || verdictKey.value)
const verdictIcon = computed(() => VERDICT_ICON[verdictKey.value] || 'dot')

const auditChecks = computed(() => latestAudit.value?.checks || [])
const auditIssues = computed(() => auditChecks.value.filter((c) => c.level !== 'pass' && c.level !== 'info'))
const auditCounts = computed(() => {
  const m: Record<string, number> = { pass: 0, warn: 0, fail: 0, info: 0 }
  for (const c of auditChecks.value) m[c.level] = (m[c.level] || 0) + 1
  return m
})

// KPI：不同引擎/状态给不同口径，但永远 4 个
interface Kpi { label: string; value: string; tone?: string; hint: string }
const kpis = computed<Kpi[]>(() => {
  const a = agg.value
  const spec = detail.value?.spec
  const d = (spec?.decision || {}) as Record<string, number>
  const minRatio = Number(d.min_positive_seed_ratio ?? 0.66)
  const minOos = Number(d.min_oos_days ?? 120)

  if (!a) {
    return [
      { label: '运行状态', value: STATE_LABEL[detail.value?.state || ''] || '—', hint: '尚未产出结果' },
      { label: '种子', value: fmtInt((spec?.seeds || []).length), hint: '预注册种子数' },
      { label: '预算', value: '—', hint: '运行后显示' },
      { label: '判定', value: '待判定', hint: '需先运行并通过审计' },
    ]
  }
  const out: Kpi[] = []
  if (isExternal.value) {
    out.push({
      label: '质量 AUC 差', value: fmtScore(a.ga_minus_random_mean), tone: toneClass(a.ga_minus_random_mean),
      hint: '完整方法 − 同预算随机（验证段）',
    })
  } else {
    out.push({
      label: '配对差均值', value: fmtPP(a.ga_minus_random_mean), tone: toneClass(a.ga_minus_random_mean),
      hint: 'GA − 同预算随机',
    })
  }
  out.push({
    label: '种子胜率', value: fmtRatio(a.ga_wins, a.n_seeds),
    tone: (a.ga_wins || 0) / Math.max(1, a.n_seeds || 1) >= minRatio ? 'tone-pos' : 'tone-na',
    hint: `门槛 ≥${Math.round(minRatio * 100)}%`,
  })
  out.push({
    label: '样本外', value: fmtDays(a.oos_days),
    tone: (a.oos_days || 0) >= minOos ? 'tone-pos' : 'tone-neg',
    hint: `门槛 ≥${minOos} 天`,
  })
  const cost8 = costRows.value.find((c) => Number(c.bp) === 8)
  if (isExternal.value) {
    out.push({
      label: '求值（GA / 随机）', value: `${fmtInt(a.n_eval_ga_total)} / ${fmtInt(a.n_eval_random_total)}`,
      hint: '同预算对照',
    })
  } else if (cost8 && cost8.ex_ann != null) {
    out.push({
      label: '8bp 成本后年化', value: fmtPct(cost8.ex_ann), tone: toneClass(cost8.ex_ann),
      hint: `基准 OOS ${fmtPct(a.bench_ann_oos)}`,
    })
  } else {
    out.push({ label: '求值（GA / 随机）', value: `${fmtInt(a.n_eval_ga_total)} / ${fmtInt(a.n_eval_random_total)}`, hint: '同预算对照' })
  }
  if (isSmoke.value) out[0] = { label: 'smoke 训练预算', value: `${fmtInt(a.n_eval_ga_total)} 次`, hint: '仅验证管线，无证据结论' }
  return out
})

// 规格摘要（只放判定相关的 8 行）
const specRows = computed(() => {
  const s = detail.value?.spec
  if (!s) return []
  const ext = s.external
  const rows = [
    { k: '引擎', v: s.engine === 'factor_gpt'
        ? `Factor-GPT · ${ext?.mode === 'train' ? '真实训练' : '档案复读'}`
        : '内置 CPU 遗传搜索' },
    { k: '股票池', v: s.engine === 'factor_gpt'
        ? 'stock-ml 重启面板（见外部档案）'
        : `${s.universe.codes} 只 · 成交额≥${(s.universe.min_amount / 1e7).toFixed(0)}千万` },
    { k: '窗口', v: `${s.window.start} ~ ${s.window.end}` },
    { k: '切分', v: `训练 ${Math.round(s.window.train_ratio * 100)}% · 隔离 ${s.window.embargo_days} 天` },
    { k: '预算', v: s.engine === 'factor_gpt'
        ? `iters ${ext?.iters} × batch ${ext?.batch}（h${ext?.horizon}）`
        : `pop ${s.search.pop} × gens ${s.search.gens} · max_nodes ${s.search.max_nodes}` },
    { k: '评估', v: `topk ${s.evaluation.topk} · hold ${s.evaluation.hold}日 · 成本 ${s.evaluation.cost_one_way_bp}bp` },
    { k: '种子', v: (s.seeds || []).join(' / ') },
    { k: '判定门', v: `跑赢随机 ≥${Math.round(Number(s.decision.min_positive_seed_ratio ?? 0.66) * 100)}% 种子`
        + (Number(s.decision.min_mean_diff || 0) !== 0 ? ` · 配对差 ≥${(Number(s.decision.min_mean_diff) * 100).toFixed(2)}pp` : '') },
  ]
  return rows
})

// ─────────── 读 ───────────
async function loadMeta() {
  try { meta.value = await getLabMeta() } catch { /* health 兜底 */ }
}
async function loadHealth() {
  try { health.value = await getLabHealth() } catch { health.value = null }
}
async function loadStudies() {
  try {
    const r = await listStudies(50)
    studies.value = r.items
    if (selectedId.value == null && r.items.length) selectedId.value = r.items[0].id
  } catch (e) {
    toast.error(e instanceof Error ? e.message : '研究注册表加载失败')
  }
}
async function loadDetail(id: number) {
  detailLoading.value = true
  noteExpanded.value = false
  try { detail.value = await getStudy(id) } catch {
    detail.value = null
    toast.error('课题详情加载失败')
  } finally { detailLoading.value = false }
}
async function loadSchedule() {
  try {
    schedule.value = await getSchedule()
    reports.value = schedule.value.reports || []
  } catch { schedule.value = null }
}
async function refreshAll() {
  await Promise.all([loadStudies(), loadHealth(), loadSchedule()])
  if (selectedId.value != null) await loadDetail(selectedId.value)
}

onMounted(async () => {
  loading.value = true
  await Promise.all([loadMeta(), loadHealth(), loadStudies(), loadSchedule()])
  if (selectedId.value != null) await loadDetail(selectedId.value)
  loading.value = false
})
watch(selectedId, (v) => { if (v != null) void loadDetail(v) })

let wasActive = false
watch(activeJob, (v) => {
  if (v) wasActive = true
  else if (wasActive) { wasActive = false; void refreshAll() }
})

// ─────────── 写 ───────────
async function doFreeze() {
  if (!detail.value) return
  busy.value = true
  try { await freezeStudy(detail.value.id); toast.success('已冻结'); await refreshAll() }
  catch (e) { toast.error(e instanceof Error ? e.message : '冻结失败') }
  finally { busy.value = false }
}
async function doRun() {
  if (!detail.value) return
  const id = detail.value.id
  const jobId = await jobs.run({
    kind: 'alpha_lab', title: `课题 #${id} 运行`,
    submit: async () => ({ job_id: (await runStudy(id)).job.job_id }),
  })
  if (jobId) runJobId.value = jobId
}
async function doReaudit() {
  if (!detail.value) return
  busy.value = true
  try { const a = await reauditStudy(detail.value.id); toast.success(a.verdict_label); await refreshAll() }
  catch (e) { toast.error(e instanceof Error ? e.message : '审计失败') }
  finally { busy.value = false }
}
async function doNote() {
  if (!detail.value || !noteDraft.value.trim()) return
  busy.value = true
  try {
    await addStudyNote(detail.value.id, noteDraft.value.trim())
    noteDraft.value = ''
    await loadDetail(detail.value.id)
  } catch (e) { toast.error(e instanceof Error ? e.message : '日志写入失败') }
  finally { busy.value = false }
}
function doExport() {
  if (!detail.value) return
  const blob = new Blob([JSON.stringify(detail.value, null, 2)], { type: 'application/json' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `alpha_lab_study_${detail.value.id}.json`
  a.click()
  URL.revokeObjectURL(a.href)
}
async function runAgent() {
  const jobId = await jobs.run({
    kind: 'alpha_lab_agent', title: `研究主管 ×${cycles.value}`,
    submit: async () => ({ job_id: (await startAgentCycle(goal.value.trim(), cycles.value)).job.job_id }),
  })
  if (jobId) agentJobId.value = jobId
}
async function onQuickstart(spec: Record<string, unknown>) {
  wizardOpen.value = false
  const jobId = await jobs.run({
    kind: 'alpha_lab_quickstart', title: '预注册 → 冻结 → 运行 → 审计',
    submit: async () => ({ job_id: (await quickStart(spec, 'human')).job.job_id }),
  })
  if (jobId) runJobId.value = jobId
}
async function onDraft(spec: Record<string, unknown>) {
  wizardOpen.value = false
  busy.value = true
  try {
    const st = await createStudy(spec, 'human')
    toast.success(`草稿 #${st.id} 已保存`)
    await loadStudies()
    selectedId.value = st.id
  } catch (e) { toast.error(e instanceof Error ? e.message : '创建失败') }
  finally { busy.value = false }
}
async function saveScheduleCfg(patch: Partial<ScheduleConfig>) {
  scheduleSaving.value = true
  try { schedule.value = await saveSchedule({ ...(schedule.value || {}), ...patch } as Partial<ScheduleConfig>) }
  catch (e) { toast.error(e instanceof Error ? e.message : '保存失败') }
  finally { scheduleSaving.value = false }
}
async function doRunScheduleNow() {
  const jobId = await jobs.run({
    kind: 'alpha_lab_daily', title: '研究主管 · 今日一轮',
    submit: async () => ({ job_id: (await runScheduleNow()).job.job_id }),
  })
  if (jobId) agentJobId.value = jobId
}
async function doWeeklyNow() {
  const jobId = await jobs.run({
    kind: 'alpha_lab_weekly', title: 'Alpha Lab 周报',
    submit: async () => ({ job_id: (await runWeeklyNow()).job.job_id }),
  })
  if (jobId) runJobId.value = jobId
}
async function openReport(name: string) {
  reportName.value = name
  reportText.value = '加载中…'
  reportOpen.value = true
  try { reportText.value = (await getReport(name)).text } catch { reportText.value = '读取失败' }
}
const reportPlain = computed(() =>
  reportText.value.replace(/\*\*/g, '').replace(/^#{1,6}\s*/gm, '').replace(/^>\s?/gm, ''))

function regMeta(s: StudyListItem): string {
  return `${VERDICT_LABEL[s.verdict] || s.verdict} · ${s.created_at}`
}
</script>

<template>
  <div class="lab">
    <!-- ① 研究主管：一行 -->
    <div class="lab-bar">
      <span class="lab-bar-title">研究主管</span>
      <span class="lab-bar-hint">写规格 → 冻结 → 跑 → 审计 → 写日志；它无权宣布成功</span>
      <span class="lab-bar-llm" :class="llmReady ? 'on' : 'off'">{{ llmReady ? 'LLM 就绪' : 'LLM 未配置' }}</span>
      <div class="lab-bar-spacer" />
      <div class="lab-bar-ctrl">
        <input v-model="goal" class="ui-input ui-input--sm lab-bar-goal"
               placeholder="研究目标（可空，由 agent 自行选题）" />
        <select v-model.number="cycles" class="ui-select ui-select--sm" style="width: 70px">
          <option :value="1">1 轮</option>
          <option :value="2">2 轮</option>
          <option :value="3">3 轮</option>
        </select>
        <button class="ui-btn ui-btn--sm ui-btn--primary" :disabled="!llmReady" @click="runAgent">
          <Icon name="play" :size="13" />开跑
        </button>
        <button class="ui-btn ui-btn--sm" title="引擎、自动研究、简报" @click="sysOpen = true">
          <Icon name="settings" :size="13" />系统
          <span class="lab-dot" :class="schedule?.enabled ? 'lab-dot--on' : 'lab-dot--off'" />
        </button>
      </div>
    </div>
    <div v-if="activeJob" class="lab-bar-progress">
      <div class="lab-bar-progress-track"><span :style="{ width: Math.max(3, activeJob.pct || 0) + '%' }" /></div>
      <span class="alp-faint">{{ Math.round(activeJob.pct || 0) }}%</span>
      <span class="lab-bar-progress-msg">{{ activeJob.msg }}</span>
    </div>

    <div v-if="loading" style="padding: var(--sp-5)"><LoadingBlock :rows="6" /></div>

    <div v-else class="lab-cols">
      <!-- ② 注册表 -->
      <aside class="reg">
        <div class="reg__head">
          <span>研究注册表</span>
          <span class="reg__count">{{ studies.length }}</span>
          <div class="lab-bar-spacer" />
          <button class="reg__add" title="预注册新课题" @click="wizardOpen = true">
            <Icon name="plus" :size="13" />
          </button>
        </div>
        <div v-if="!studies.length" class="reg__empty">还没有课题。点 + 手写，或让研究主管开跑。</div>
        <button v-for="s in studies" :key="s.id" class="lab-row" :class="{ 'lab-row--on': s.id === selectedId }"
                :title="`#${s.id} ${s.title}`" @click="selectedId = s.id">
          <span class="lab-row-v" :class="`lab-row-v--${s.verdict}`">
            <Icon :name="VERDICT_ICON[s.verdict] || 'dot'" :size="11" />
          </span>
          <span class="lab-row-main">
            <span class="lab-row-title">{{ s.title }}</span>
            <span class="lab-row-meta">
              <span class="lab-row-by">{{ s.created_by === 'agent' ? 'agent' : '人' }}</span>
              {{ regMeta(s) }}
            </span>
          </span>
        </button>
      </aside>

      <!-- ③ 结论卡 + 证据 -->
      <section class="detail">
        <div v-if="detailLoading"><LoadingBlock :rows="5" /></div>

        <template v-else-if="detail">
          <article class="vc" :class="`vc--${verdictKey}`">
            <header class="vc__head">
              <span class="vc__id">#{{ detail.id }}</span>
              <span class="vc__verdict"><Icon :name="verdictIcon" :size="12" />{{ verdictLabel }}</span>
              <span class="alp-faint">{{ latestAudit ? `审计于 ${latestAudit.audited_at}` : STATE_LABEL[detail.state] }}</span>
              <div class="lab-bar-spacer" />
              <div class="vc__act">
                <button v-if="detail.state === 'proposed'" class="ui-btn ui-btn--sm" :disabled="busy" @click="doFreeze">
                  冻结
                </button>
                <button class="ui-btn ui-btn--sm ui-btn--primary"
                        :disabled="busy || !['frozen', 'audited', 'failed'].includes(detail.state)" @click="doRun">
                  <Icon name="play" :size="12" />运行
                </button>
                <button class="ui-btn ui-btn--sm" :disabled="busy || !latestRun" @click="doReaudit">重审计</button>
                <button class="ui-btn ui-btn--sm" title="导出 JSON" @click="doExport"><Icon name="download" :size="12" /></button>
              </div>
            </header>

            <h2 class="vc__title">{{ detail.title }}</h2>
            <p v-if="latestAudit" class="vc__reason">{{ latestAudit.reason }}</p>
            <p v-else class="vc__reason alp-faint">{{ detail.hypothesis }}</p>

            <div class="kpis">
              <div v-for="k in kpis" :key="k.label" class="kpi">
                <span class="kpi__label">{{ k.label }}</span>
                <b class="kpi__value" :class="k.tone">{{ k.value }}</b>
                <span class="kpi__hint">{{ k.hint }}</span>
              </div>
            </div>

            <div v-if="lastNote" class="concl">
              <div class="concl__head">
                <span>研究结论</span>
                <span>{{ notes[0]?.author === 'agent' ? 'agent 自述' : notes[0]?.author }} · {{ notes[0]?.created_at }}</span>
                <div class="lab-bar-spacer" />
                <button class="lab-link" @click="noteExpanded = !noteExpanded">{{ noteExpanded ? '收起' : '展开' }}</button>
              </div>
              <p class="concl__text" :class="{ 'concl__text--clamp': !noteExpanded }">
                {{ clampText(lastNote, noteExpanded ? 2000 : 150) }}
              </p>
            </div>
          </article>

          <!-- ④ 证据 -->
          <div class="evi">
            <nav class="evi__tabs">
              <button :class="{ on: eviTab === 'seeds' }" @click="eviTab = 'seeds'">
                逐种子 <span class="evi__n">{{ seedRows.length }}</span>
              </button>
              <button :class="{ on: eviTab === 'cost' }" @click="eviTab = 'cost'">成本</button>
              <button :class="{ on: eviTab === 'audit' }" @click="eviTab = 'audit'">
                审计
                <span v-if="auditIssues.length" class="evi__n evi__n--warn">{{ auditIssues.length }}</span>
                <span v-else class="evi__n">{{ auditChecks.length }}</span>
              </button>
              <button :class="{ on: eviTab === 'spec' }" @click="eviTab = 'spec'">规格</button>
              <button :class="{ on: eviTab === 'notes' }" @click="eviTab = 'notes'">
                日志 <span class="evi__n">{{ notes.length }}</span>
              </button>
              <div class="lab-bar-spacer" />
              <button class="lab-link" @click="eviTab = 'notes'">写日志</button>
            </nav>

            <div class="evi__body">
              <!-- 逐种子 -->
              <template v-if="eviTab === 'seeds'">
                <table v-if="seedRows.length" class="lab-tbl">
                  <thead>
                    <tr>
                      <th style="width: 64px">种子</th>
                      <th class="num">{{ isSmoke ? 'GA 训练求值' : (isExternal ? 'GA 质量 AUC' : 'GA 样本外超额') }}</th>
                      <th class="num">{{ isExternal ? '随机质量 AUC' : '随机样本外超额' }}</th>
                      <th class="num">差</th>
                      <th>冠军公式</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in seedRows" :key="r.seed">
                      <td class="mono">{{ r.seed }}</td>
                      <td class="num" :class="r.external ? '' : toneClass(r.ga)">
                        {{ r.external ? fmtDec(r.ga, 4) : fmtPct(r.ga) }}
                      </td>
                      <td class="num" :class="r.external ? '' : toneClass(r.rd)">
                        {{ r.external ? fmtDec(r.rd, 4) : fmtPct(r.rd) }}
                      </td>
                      <td class="num strong" :class="toneClass(r.diff)">
                        {{ r.external ? fmtScore(r.diff) : fmtPP(r.diff) }}
                      </td>
                      <td class="mono formula" :title="r.formula">{{ clampText(r.formula, 46) }}</td>
                    </tr>
                  </tbody>
                </table>
                <div v-else class="alp-faint" style="padding: 12px 2px">还没有运行结果。</div>
                <p class="evi__note">
                  只用训练段分数挑冠军、样本外只评一次；预算按唯一求值次数对齐（A1 检查）。
                </p>
              </template>

              <!-- 成本 -->
              <template v-else-if="eviTab === 'cost'">
                <table v-if="costRows.length" class="lab-tbl" style="max-width: 520px">
                  <thead>
                    <tr><th>单边成本</th><th class="num">年化超额</th><th>相对 5bp</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="c in costRows" :key="c.bp">
                      <td class="mono">{{ Number(c.bp).toFixed(0) }} bp</td>
                      <td class="num strong" :class="toneClass(c.ex_ann)">{{ fmtPct(c.ex_ann) }}</td>
                      <td class="alp-faint">
                        {{ c.bp === 5 ? '基准' : fmtPP((c.ex_ann ?? 0) - (costRows.find((x) => Number(x.bp) === 5)?.ex_ann ?? 0)) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
                <div v-else class="alp-faint" style="padding: 12px 2px">
                  {{ isExternal ? '外部引擎把成本内置于奖励，没有 2/5/8bp 扫描。' : '本次运行没有成本敏感性数据。' }}
                </div>
                <p v-if="latestRun?.canary?.noise_floor" class="evi__note">
                  IC 噪声底 ≈ {{ fmtDec(latestRun.canary.noise_floor) }}；成本升高后超额应单调下降，否则审计记提示。
                </p>
              </template>

              <!-- 审计 -->
              <template v-else-if="eviTab === 'audit'">
                <div v-if="auditChecks.length">
                  <div class="audit-summary">
                    <span>审计 {{ auditChecks.length }} 项</span>
                    <span class="audit-pill audit-pill--pass">{{ auditCounts.pass }} 通过</span>
                    <span v-if="auditCounts.warn" class="audit-pill audit-pill--warn">{{ auditCounts.warn }} 提示</span>
                    <span v-if="auditCounts.fail" class="audit-pill audit-pill--fail">{{ auditCounts.fail }} 未通过</span>
                    <div class="lab-bar-spacer" />
                    <button class="lab-link" @click="showAllAudit = !showAllAudit">
                      {{ showAllAudit ? '只看问题项' : '显示全部' }}
                    </button>
                  </div>
                  <AuditChecklist :checks="showAllAudit ? auditChecks : auditIssues" />
                </div>
                <div v-else class="alp-faint" style="padding: 12px 2px">还没有审计记录。</div>
              </template>

              <!-- 规格 -->
              <template v-else-if="eviTab === 'spec'">
                <div class="spec">
                  <div v-for="r in specRows" :key="r.k" class="spec__row">
                    <span>{{ r.k }}</span><b>{{ r.v }}</b>
                  </div>
                </div>
                <div class="spec__hyp">
                  <span class="alp-faint">可证伪假设</span>
                  <p>{{ detail.hypothesis }}</p>
                </div>
              </template>

              <!-- 日志 -->
              <template v-else>
                <div class="note-form">
                  <input v-model="noteDraft" class="ui-input ui-input--sm" placeholder="记录判断与下一步…"
                         @keyup.enter="doNote" />
                  <button class="ui-btn ui-btn--sm" :disabled="busy || !noteDraft.trim()" @click="doNote">写入</button>
                </div>
                <div v-if="!notes.length" class="alp-faint" style="padding: 8px 2px">还没有日志。</div>
                <div v-for="n in notes" :key="n.id" class="note" :class="{ 'note--agent': n.author === 'agent' }">
                  <div class="note__head">
                    <span class="note__by">{{ n.author === 'agent' ? 'agent' : n.author }}</span>
                    <span>{{ n.created_at }}</span>
                  </div>
                  <p class="note__text">{{ clampText(n.text, 600) }}</p>
                </div>
              </template>
            </div>
          </div>
        </template>

        <div v-else class="detail-empty">
          <Icon name="flask" :size="22" />
          <div>选择一个课题查看结论与证据</div>
        </div>
      </section>
    </div>

    <!-- ⑤ 系统状态抽屉 -->
    <Drawer v-model:open="sysOpen" title="系统状态" desc="引擎能力 · 自动研究 · 研究简报" :width="640"
            @update:open="sysOpen = $event" @close="sysOpen = false">
      <div class="sys">
        <section class="sys__sec">
          <div class="sys__title">研究引擎</div>
          <div v-for="eng in meta?.engines || []" :key="eng.id" class="eng">
            <div class="eng__head">
              <b>{{ eng.name }}</b>
              <span class="eng__tag" :class="eng.available ? 'on' : (eng.can_archive ? 'mid' : 'off')">
                {{ eng.available ? '可训练' : (eng.can_archive ? '仅档案复读' : '不可用') }}
              </span>
            </div>
            <div class="eng__desc">{{ eng.notes }}</div>
            <div v-if="eng.archives?.length" class="eng__archives">
              <span class="alp-faint">档案</span>
              <span v-for="a in eng.archives.slice(-3)" :key="a.path" class="eng__chip">{{ a.name }}</span>
            </div>
            <div v-if="eng.missing?.length" class="eng__missing">
              <div v-for="m in eng.missing" :key="m">· {{ m }}</div>
            </div>
          </div>
        </section>

        <section class="sys__sec">
          <div class="sys__title">自动研究</div>
          <div v-if="!schedule" class="alp-faint">调度器未启动</div>
          <template v-else>
            <label class="sys__row">
              <input type="checkbox" :checked="schedule.enabled" :disabled="scheduleSaving"
                     @change="saveScheduleCfg({ enabled: ($event.target as HTMLInputElement).checked })" />
              <span>每日自动跑一轮</span>
              <span class="eng__chip">{{ schedule.next_run }}</span>
            </label>
            <div class="sys__row">
              <span class="alp-faint">时间</span>
              <input :value="schedule.at" class="ui-input ui-input--sm" style="width: 80px"
                     :disabled="scheduleSaving"
                     @change="saveScheduleCfg({ at: ($event.target as HTMLInputElement).value })" />
              <select :value="String(schedule.cycles)" class="ui-select ui-select--sm" style="width: 64px"
                      :disabled="scheduleSaving"
                      @change="saveScheduleCfg({ cycles: Number(($event.target as HTMLSelectElement).value) })">
                <option value="1">1 轮</option><option value="2">2 轮</option><option value="3">3 轮</option>
              </select>
              <span class="alp-faint">周报 周{{ schedule.weekly_weekday === 7 ? '日' : schedule.weekly_weekday }} {{ schedule.weekly_at }}</span>
              <div class="lab-bar-spacer" />
              <button class="ui-btn ui-btn--sm" :disabled="scheduleSaving" @click="doRunScheduleNow">立即跑</button>
              <button class="ui-btn ui-btn--sm" @click="doWeeklyNow">出周报</button>
            </div>
            <input :value="schedule.goal" class="ui-input ui-input--sm" placeholder="每日研究目标（可空）"
                   :disabled="scheduleSaving"
                   @change="saveScheduleCfg({ goal: ($event.target as HTMLInputElement).value })" />
          </template>
        </section>

        <section class="sys__sec">
          <div class="sys__title">研究简报</div>
          <div v-if="!reports.length" class="alp-faint">还没有简报；点「立即跑」会生成。</div>
          <button v-for="r in reports.slice(0, 10)" :key="r.name" class="rep" @click="openReport(r.name)">
            <Icon :name="r.kind === 'weekly' ? 'scroll' : 'log'" :size="12" />
            <span>{{ r.name }}</span>
            <span class="alp-faint">{{ r.mtime }}</span>
          </button>
        </section>
      </div>
    </Drawer>

    <Drawer :open="reportOpen" :title="reportName" desc="自动生成的研究简报" :width="720"
            @update:open="reportOpen = $event" @close="reportOpen = false">
      <pre class="report">{{ reportPlain }}</pre>
    </Drawer>

    <StudyWizard v-model:open="wizardOpen" :meta="meta" :busy="busy"
                 @draft="onDraft" @quickstart="onQuickstart" />
  </div>
</template>

<style scoped>
.lab { display: flex; flex-direction: column; gap: var(--sp-3); }

/* ① 工具条 */
.lab-bar {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 6px 10px; border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  background: var(--bg-panel);
}
.lab-bar-title { font-size: var(--fs-sm); font-weight: 700; }
.lab-bar-hint { font-size: var(--fs-xs); color: var(--text-faint); }
.lab-bar-llm { font-size: 10px; padding: 1px 6px; border-radius: 3px; border: 1px solid var(--border); color: var(--text-sub); }
.lab-bar-llm.on { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 35%, transparent); }
.lab-bar-llm.off { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 35%, transparent); }
.lab-bar-spacer { flex: 1; }
.lab-bar-ctrl { display: flex; align-items: center; gap: 6px; }
.lab-bar-goal { width: 240px; }
.lab-bar-progress { display: flex; align-items: center; gap: 8px; padding: 0 4px; font-size: var(--fs-xs); }
.lab-bar-progress-track { flex: 1; height: 3px; border-radius: 2px; background: var(--bg); overflow: hidden; }
.lab-bar-progress-track span { display: block; height: 100%; background: linear-gradient(90deg, var(--purple), var(--gold)); transition: width 0.4s var(--ease); }
.lab-bar-progress-msg { color: var(--text-sub); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 60%; }
.lab-dot { width: 6px; height: 6px; border-radius: 50%; display: inline-block; margin-left: 4px; }
.lab-dot--on { background: var(--ok); }
.lab-dot--off { background: var(--text-faint); }

/* ② 布局 */
.lab-cols { display: grid; grid-template-columns: 300px 1fr; gap: var(--sp-3); align-items: start; }
@media (max-width: 1180px) { .lab-cols { grid-template-columns: 1fr; } }

/* 注册表 */
.reg {
  border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  background: var(--bg-panel); overflow: hidden;
}
.reg__head {
  display: flex; align-items: center; gap: 6px;
  padding: 7px 9px; border-bottom: 1px solid var(--border-soft);
  font-size: var(--fs-xs); font-weight: 650; color: var(--text-sub);
}
.reg__count { font-family: var(--font-num); color: var(--text-faint); }
.reg__add {
  width: 20px; height: 20px; display: inline-flex; align-items: center; justify-content: center;
  border-radius: 4px; border: 1px solid var(--border); background: transparent;
  color: var(--text-sub); cursor: pointer;
}
.reg__add:hover { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 40%, transparent); }
.reg__empty { padding: 12px 10px; font-size: var(--fs-xs); color: var(--text-faint); line-height: 1.6; }
.lab-row {
  width: 100%; display: flex; align-items: flex-start; gap: 7px;
  padding: 7px 9px; border: 0; border-bottom: 1px solid var(--border-soft);
  background: transparent; color: var(--text); text-align: left; cursor: pointer;
}
.lab-row:last-child { border-bottom: 0; }
.lab-row:hover { background: var(--bg-hover); }
.lab-row--on { background: var(--bg-hover); box-shadow: inset 2px 0 0 var(--gold); }
.lab-row-v {
  width: 18px; height: 18px; flex: 0 0 18px; margin-top: 1px;
  display: inline-flex; align-items: center; justify-content: center; border-radius: 4px;
}
.lab-row-v--pass { color: var(--ok); background: color-mix(in srgb, var(--ok) 14%, transparent); }
.lab-row-v--weak { color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
.lab-row-v--fail { color: var(--up); background: color-mix(in srgb, var(--up) 14%, transparent); }
.lab-row-v--pending { color: var(--text-faint); background: var(--bg-raised); }
.lab-row-main { min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.lab-row-title { font-size: var(--fs-sm); line-height: 1.4; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lab-row-meta { font-size: 10.5px; color: var(--text-faint); display: flex; gap: 6px; }
.lab-row-by { color: var(--purple); }

/* ③ 结论卡 */
.detail { display: flex; flex-direction: column; gap: var(--sp-3); min-width: 0; }
.detail-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px;
  min-height: 220px; color: var(--text-faint); font-size: var(--fs-sm);
  border: 1px dashed var(--border); border-radius: var(--radius-sm);
}
.vc {
  border: 1px solid var(--border-soft); border-left: 3px solid var(--border-strong);
  border-radius: var(--radius-sm); background: var(--bg-panel); padding: 10px 12px;
}
.vc--pass { border-left-color: var(--ok); }
.vc--weak { border-left-color: var(--warn); }
.vc--fail { border-left-color: var(--down); }
.vc__head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.vc__id { font-family: var(--font-num); font-size: var(--fs-xs); color: var(--text-faint); }
.vc__verdict {
  display: inline-flex; align-items: center; gap: 4px;
  height: 20px; padding: 0 8px; border-radius: 4px;
  font-size: var(--fs-xs); font-weight: 700; border: 1px solid transparent;
}
.vc--pass .vc__verdict { background: color-mix(in srgb, var(--ok) 14%, transparent); border-color: color-mix(in srgb, var(--ok) 35%, transparent); }
.vc--weak .vc__verdict { background: color-mix(in srgb, var(--warn) 14%, transparent); border-color: color-mix(in srgb, var(--warn) 35%, transparent); }
.vc--fail .vc__verdict { background: color-mix(in srgb, var(--up) 14%, transparent); border-color: color-mix(in srgb, var(--up) 35%, transparent); }
.vc--pass .vc__verdict { color: var(--ok); }
.vc--weak .vc__verdict { color: var(--warn); }
.vc--fail .vc__verdict { color: var(--down); }
.vc__act { display: flex; gap: 5px; }
.vc__title { margin: 6px 0 0; font-size: var(--fs-lg); font-weight: 700; line-height: 1.35; letter-spacing: -0.01em; }
.vc__reason { margin: 5px 0 0; font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.6; max-width: 100ch; }

.kpis {
  display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0; margin: 12px 0 0; border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  overflow: hidden; background: var(--bg);
}
@media (max-width: 900px) { .kpis { grid-template-columns: repeat(2, 1fr); } }
.kpi { padding: 8px 10px; border-right: 1px solid var(--border-soft); display: flex; flex-direction: column; gap: 2px; }
.kpi:last-child { border-right: 0; }
.kpi__label { font-size: 10px; letter-spacing: 0.06em; color: var(--text-faint); }
.kpi__value { font-family: var(--font-num); font-variant-numeric: tabular-nums; font-size: 19px; font-weight: 680; line-height: 1.15; }
.kpi__hint { font-size: 10px; color: var(--text-faint); }
.tone-pos { color: var(--up); }
.tone-neg { color: var(--down); }
.tone-zero { color: var(--text); }
.tone-na { color: var(--text-faint); }

.concl { margin-top: 10px; padding-top: 9px; border-top: 1px dashed var(--border-soft); }
.concl__head { display: flex; align-items: center; gap: 8px; font-size: 10.5px; color: var(--text-faint); }
.concl__head > span:first-child { color: var(--text-sub); font-weight: 650; letter-spacing: 0.04em; }
.concl__text { margin: 4px 0 0; font-size: var(--fs-sm); color: var(--text-sub); line-height: 1.7; }
.concl__text--clamp {
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
}
.lab-link { border: 0; background: transparent; color: var(--gold); font-size: 11px; cursor: pointer; padding: 0; }
.lab-link:hover { text-decoration: underline; }

/* ④ 证据 */
.evi { border: 1px solid var(--border-soft); border-radius: var(--radius-sm); background: var(--bg-panel); }
.evi__tabs { display: flex; align-items: center; gap: 2px; padding: 5px 8px; border-bottom: 1px solid var(--border-soft); }
.evi__tabs button {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 3px 9px; border-radius: 4px; border: 1px solid transparent;
  background: transparent; color: var(--text-sub); font-size: var(--fs-xs); cursor: pointer;
}
.evi__tabs button:hover { color: var(--text); background: var(--bg-hover); }
.evi__tabs button.on { color: var(--text); background: var(--bg-raised); border-color: var(--border); font-weight: 650; }
.evi__n { font-family: var(--font-num); font-size: 10px; color: var(--text-faint); }
.evi__n--warn { color: var(--warn); font-weight: 700; }
.evi__body { padding: 9px 11px 11px; }
.evi__note { margin: 8px 0 0; font-size: 10.5px; color: var(--text-faint); line-height: 1.6; }

.lab-tbl { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.lab-tbl th, .lab-tbl td { padding: 5px 8px; border-bottom: 1px solid var(--border-soft); text-align: left; }
.lab-tbl th { font-size: 10px; letter-spacing: 0.05em; color: var(--text-faint); font-weight: 600; }
.lab-tbl .num { text-align: right; font-family: var(--font-num); font-variant-numeric: tabular-nums; }
.lab-tbl tbody tr:last-child td { border-bottom: 0; }
.lab-tbl .strong { font-weight: 700; }
.lab-tbl .formula { font-size: 11px; color: var(--text-sub); max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.audit-summary { display: flex; align-items: center; gap: 8px; font-size: var(--fs-xs); color: var(--text-sub); margin-bottom: 7px; }
.audit-pill { padding: 1px 6px; border-radius: 3px; font-size: 10px; border: 1px solid transparent; }
.audit-pill--pass { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 30%, transparent); }
.audit-pill--warn { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 30%, transparent); }
.audit-pill--fail { color: var(--up); border-color: color-mix(in srgb, var(--up) 30%, transparent); }

.spec { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 2px 18px; }
.spec__row { display: flex; justify-content: space-between; gap: 10px; font-size: var(--fs-xs); padding: 2px 0; }
.spec__row span { color: var(--text-faint); }
.spec__row b { color: var(--text-sub); font-weight: 600; text-align: right; }
.spec__hyp { margin-top: 8px; padding-top: 7px; border-top: 1px dashed var(--border-soft); }
.spec__hyp p { margin: 2px 0 0; font-size: var(--fs-xs); color: var(--text-sub); line-height: 1.65; }

.note-form { display: flex; gap: 6px; margin-bottom: 7px; }
.note { border-bottom: 1px dashed var(--border-soft); padding: 6px 0; }
.note:last-child { border-bottom: 0; }
.note__head { display: flex; gap: 8px; font-size: 10.5px; color: var(--text-faint); }
.note__by { color: var(--purple); }
.note--agent .note__by { font-weight: 650; }
.note__text { margin: 2px 0 0; font-size: var(--fs-xs); color: var(--text-sub); line-height: 1.65; white-space: pre-wrap; }

/* ⑤ 系统抽屉 */
.sys { display: flex; flex-direction: column; gap: var(--sp-4); }
.sys__sec { display: flex; flex-direction: column; gap: 7px; }
.sys__title { font-size: var(--fs-sm); font-weight: 700; padding-bottom: 4px; border-bottom: 1px solid var(--border-soft); }
.sys__row { display: flex; align-items: center; gap: 7px; font-size: var(--fs-xs); flex-wrap: wrap; }
.eng { border: 1px solid var(--border-soft); border-radius: var(--radius-sm); padding: 7px 9px; background: var(--bg); }
.eng__head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.eng__head b { font-size: var(--fs-xs); }
.eng__tag { font-size: 10px; padding: 1px 6px; border-radius: 3px; border: 1px solid transparent; }
.eng__tag.on { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 30%, transparent); }
.eng__tag.mid { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 30%, transparent); }
.eng__tag.off { color: var(--down); border-color: color-mix(in srgb, var(--down) 30%, transparent); }
.eng__desc { margin-top: 3px; font-size: 10.5px; color: var(--text-sub); line-height: 1.55; }
.eng__archives { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; margin-top: 4px; }
.eng__chip { font-size: 10px; color: var(--text-sub); border: 1px solid var(--border); border-radius: 3px; padding: 0 5px; }
.eng__missing { margin-top: 4px; font-size: 10px; color: var(--warn); line-height: 1.55; }
.rep {
  display: flex; align-items: center; gap: 6px;
  padding: 5px 7px; border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  background: var(--bg); color: var(--text-sub); font-size: 11px; cursor: pointer; text-align: left;
}
.rep:hover { color: var(--gold); border-color: color-mix(in srgb, var(--gold) 35%, transparent); }
.report {
  margin: 0; font-family: var(--font-mono); font-size: 11.5px; line-height: 1.7;
  color: var(--text-sub); white-space: pre-wrap; word-break: break-word;
}
</style>
