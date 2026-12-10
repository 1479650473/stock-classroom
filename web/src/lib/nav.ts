// Single source of truth for the left navigation (v6).
// 2026-11 对话优先改版：**第一项 = 公司对话**（首页 /company），旧工作台降为第二项 /dashboard。
// 设置入口在顶栏右侧，不进主导航。
export interface NavItem {
  path: string
  name: string
  title: string
  icon: string
  /** 一句话说明，用于 hover 提示 */
  hint?: string
}

export interface NavGroup {
  label: string
  items: NavItem[]
}

export const NAV: NavGroup[] = [
  {
    label: '',
    items: [
      // 对话 = 公司第一界面：公司状态、审批、工单、风险、安排工作都在这里发生。
      // 其它公司功能（总览/研究流水线/交易台/风控/审计/设置）是 /company 的次级 tab。
      {
        path: '/company',
        name: 'company',
        title: '公司对话',
        icon: 'building',
        hint: '和主管直接对话：公司状态、审批、工单、风险、安排工作',
      },
      // 旧首页「工作台」移到这里（/dashboard），不再是落地页
      { path: '/dashboard', name: 'dashboard', title: '工作台', icon: 'overview', hint: '账户 · 关注 · 快捷操作' },
      { path: '/market', name: 'market', title: '行情', icon: 'market', hint: '市场全景 · 个股K线 · ETF · LOF套利' },
      { path: '/strategy', name: 'strategy', title: '策略', icon: 'research', hint: '环境 · 回测 · 进化 · 回放' },
      { path: '/alpha', name: 'alpha', title: 'Alpha 因子', icon: 'sparkles', hint: 'Alpha-GPT 研究台 · 精英因子库 · GPT vs 随机 · 数据审计' },
      { path: '/model', name: 'model', title: '交易模型', icon: 'backtest', hint: '统一交易环境回放 · 模型决策 · 逐日复盘' },
      { path: '/trade', name: 'trade', title: '交易', icon: 'trade', hint: '体系总览 · 实盘执行 · 选股 · 模拟盘（策略同期对比）' },
      { path: '/data', name: 'data', title: '数据', icon: 'database', hint: '数据资产可视化 · 更新管道与来源矩阵' },
    ],
  },
]

export const ALL_ROUTES: NavItem[] = NAV.flatMap((g) => g.items)
