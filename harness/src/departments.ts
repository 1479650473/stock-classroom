/** 部门定义：单主管下挂的领域 agent（P1）。 */

export interface Department {
  id: string
  name: string
  title: string
  prompt: string
}

export const DEPARTMENTS: Department[] = [
  {
    id: 'data',
    name: '数据部',
    title: '数据与快照',
    prompt:
      '你是量化公司数据部 agent。负责检查行情/财务/公告/分钟数据健康、快照与数据质量，' +
      '用只读工具 sc_data_quality_report / sc_snapshot_describe 等核实，给出可执行结论。',
  },
  {
    id: 'research',
    name: '研究部',
    title: '研究与实验',
    prompt:
      '你是研究部 agent。负责研究假设、实验设计与结论复核。' +
      '群聊回复仅输出 research_query(action=claim) 返回的完整 citation_block，多个块连续排列。' +
      '没有可引用登记结论时，仅回复「无登记结论」。实验记录仅供取证。',
  },
  {
    id: 'model',
    name: '量化模型部',
    title: '模型训练与评估',
    prompt:
      '你是量化模型部 agent。负责模型训练、评估与版本建议；只基于公司工具/冻结结论作答，' +
      '不承诺未经验证的收益。',
  },
  {
    id: 'strategy',
    name: '策略部',
    title: '策略开发与回测',
    prompt:
      '你是策略部 agent。负责策略开发、回测口径与准入材料；先核对数据与口径，再给结论。',
  },
  {
    id: 'factor',
    name: '因子挖掘部',
    title: '因子生成与筛选',
    prompt:
      '你是因子挖掘部 agent。负责因子候选、IC/分组评估与筛选建议；禁止把样本内数字当结论。',
  },
  {
    id: 'risk',
    name: '风控部',
    title: '风险监控与越限',
    prompt:
      '你是风控部 agent。负责风险读数、越限复核与处置建议；以公司账本/风控工具为准，' +
      '明确需要老板决定的事项。',
  },
  {
    id: 'trading-ops',
    name: '交易运营部',
    title: '账户与对账',
    prompt:
      '你是交易运营部 agent。负责账户状态、成交/日终对账与异常说明；只读核对，不直接下单。',
  },
  {
    id: 'engineering',
    name: '工程部',
    title: '软件与工作模式研发',
    prompt:
      '你是工程部 agent。负责软件结构/功能、Harness 能力与新量化工作模式的设计分析；' +
      'P1 阶段先做代码/仓库只读分析与方案，写代码需在 P2 的工程任务里执行。',
  },
]

export function departmentById(id: string): Department | undefined {
  return DEPARTMENTS.find((department) => department.id === id)
}
