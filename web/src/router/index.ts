import { createRouter, createWebHashHistory } from 'vue-router'
import type { RouteRecordRaw } from 'vue-router'

// explicit import map (Vite needs statically-analyzable paths)
const viewModules: Record<string, () => Promise<{ default: unknown }>> = {
  dashboard: () => import('@/views/v6/Dashboard.vue'),
  market: () => import('@/views/v6/Market.vue'),
  strategy: () => import('@/views/v6/Strategy.vue'),
  alpha: () => import('@/views/Alpha.vue'),
  model: () => import('@/views/v6/TradingModel.vue'),
  // 「实盘」已并入「交易」页的页内 tab，不再是一级路由（旧 /live 保留为重定向）
  trade: () => import('@/views/v6/Trade.vue'),
  // 量化虚拟公司驾驶舱：**首页 = 公司对话**（2026-11 对话优先改版）
  // chat 是默认 tab；总览/研究流水线/交易台/风控/审计/设置降级为页内次级入口
  company: () => import('@/views/Company.vue'),
  employee: () => import('@/views/EmployeeWorkbench.vue'),
  // 原生 Harness 引擎（P16）：独立验证页；引擎稳定后再并入主管对话
  harness: () => import('@/views/HarnessChat.vue'),
  data: () => import('@/views/v6/Data.vue'),
  settings: () => import('@/views/Settings.vue'),
}

const ALL_ROUTES: RouteRecordRaw[] = [
  // 首页 = 公司对话（对话是第一版面）。旧工作台移到 /dashboard。
  { path: '/', redirect: () => ({ path: '/company' }) },
  { path: '/dashboard', name: 'dashboard', component: viewModules.dashboard, meta: { title: '工作台' } },
  { path: '/market', name: 'market', component: viewModules.market, meta: { title: '行情' } },
  { path: '/strategy', name: 'strategy', component: viewModules.strategy, meta: { title: '策略' } },
  // 「Alpha 因子」原为策略页的「因子挖掘」tab，2026-10 提升为一级页
  { path: '/alpha', name: 'alpha', component: viewModules.alpha, meta: { title: 'Alpha 因子' } },
  { path: '/model', name: 'model', component: viewModules.model, meta: { title: '交易模型' } },
  { path: '/trade', name: 'trade', component: viewModules.trade, meta: { title: '交易' } },
  // 公司驾驶舱：对话优先（tab=chat 默认，URL 里省略）；其它公司功能是次级 tab
  { path: '/company', name: 'company', component: viewModules.company, meta: { title: '公司驾驶舱' } },
  // 员工独立 main-agent 会话工作台（自己的 session + 子 agent 任务）
  { path: '/employee/:id', name: 'employee', component: viewModules.employee, meta: { title: '员工工作台' } },
  // 原生 Harness 引擎验证页（P16；暂不占导航，稳定后并入主管对话）
  { path: '/harness', name: 'harness', component: viewModules.harness, meta: { title: '原生引擎（P0）' } },
  { path: '/data', name: 'data', component: viewModules.data, meta: { title: '数据' } },

  { path: '/settings', name: 'settings', component: viewModules.settings, meta: { title: '设置' } },

  // ---- 旧路由兼容重定向（书签/习惯不失效） ----
  // 原独立 DSH 页已并入「公司对话」，旧书签跳回公司对话
  { path: '/dsh', redirect: () => ({ path: '/company', query: { tab: 'chat' } }) },
  { path: '/sim', redirect: () => ({ path: '/trade', query: { tab: 'sim' } }) },
  // 「实盘」已并入「交易」的页内 tab
  { path: '/live', redirect: () => ({ path: '/trade', query: { tab: 'live' } }) },
  { path: '/realtime', redirect: () => ({ path: '/trade', query: { tab: 'live' } }) },
  // 被移除的三个模拟账户操作 tab：其信息现在在「模拟盘」（持仓明细 + 交易流水）
  { path: '/orders', redirect: () => ({ path: '/trade', query: { tab: 'sim' } }) },
  { path: '/order', redirect: () => ({ path: '/trade', query: { tab: 'sim' } }) },
  // 旧工作台深链 → /dashboard（工作台不再是首页）
  { path: '/overview', redirect: () => ({ path: '/dashboard' }) },
  { path: '/flow', redirect: () => ({ path: '/dashboard' }) },
  { path: '/kline', redirect: () => ({ path: '/market', query: { tab: 'stock' } }) },
  // 「套利」已降级为「行情」的页内分支：旧书签/侧边导航习惯不失效
  { path: '/arb', redirect: () => ({ path: '/market', query: { tab: 'arb' } }) },
  { path: '/picks', redirect: () => ({ path: '/trade', query: { tab: 'picks' } }) },
  // 旧「持仓」入口 → 模拟盘（持仓明细在那里）
  { path: '/holdings', redirect: () => ({ path: '/trade', query: { tab: 'sim' } }) },
  // ---- 旧「AI」入口 → 公司对话（2026-11 对话优先改版） ----
  // 对话现在就是第一版面：`/ai`、`/agent`、`/agentops` 一律落到 /company 的 chat 默认页。
  // 旧 `?tab=chat|tools|auto|trader|ai` 也由 Company.vue 归一到 chat；`?sub=` 一律丢弃。
  { path: '/ai', redirect: () => ({ path: '/company' }) },
  { path: '/agent', redirect: () => ({ path: '/company' }) },
  { path: '/agentops', redirect: () => ({ path: '/company' }) },
  // 「量化公司」提权为一级页 /company（驾驶舱）；旧别名保留，书签不失效
  { path: '/quantcompany', redirect: () => ({ path: '/company' }) },
  { path: '/optimize', redirect: () => ({ path: '/strategy', query: { tab: 'optimize' } }) },
  // 因子挖掘已独立成页：旧的策略页 tab 链接与可能的别名都指过去
  { path: '/factor', redirect: () => ({ path: '/alpha' }) },
  { path: '/alphamine', redirect: () => ({ path: '/alpha', query: { tab: 'lab' } }) },
  // 策略回放已合并进「交易模型」页（/model?mode=strategy）
  { path: '/replay', redirect: () => ({ path: '/model', query: { mode: 'strategy' } }) },
  { path: '/research', redirect: () => ({ path: '/strategy', query: { tab: 'research' } }) },
  { path: '/datacenter', redirect: () => ({ path: '/data', query: { tab: 'db' } }) },
  // ETF 资金看板已并入「行情 → ETF → 资金看板」（2026-11-07）
  { path: '/etfflow', redirect: () => ({ path: '/market', query: { tab: 'etf', view: 'flow' } }) },
  { path: '/pipeline', redirect: () => ({ path: '/data', query: { tab: 'pipeline' } }) },
  // 旧的 K 线训练页已下线；交易环境已提升为一级页 /model
  { path: '/trainer', redirect: () => ({ path: '/model' }) },
  { path: '/env', redirect: () => ({ path: '/model' }) },

  { path: '/:pathMatch(.*)*', redirect: () => ({ path: '/company' }) },
]

const router = createRouter({
  history: createWebHashHistory(),
  routes: ALL_ROUTES,
})

router.afterEach((to) => {
  document.title = to.meta?.title ? `${to.meta.title} · 股票教室` : '股票教室'
})

export default router
