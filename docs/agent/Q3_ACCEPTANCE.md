# Q3 验收报告：风控、纸面账户、证据库、审计

- 日期：2026-11-03
- 范围：Q3（risk/account/model 三个 Source / book 限额执行 / 纸面账户 / 证据库 / 审计 / MCP 写工具 / 日志脱敏）
- 提交：fork `c34a61a` + `a0a66f4`；stock-classroom `4bb560d` + `8619b03` + `2ce462d`
- 验收实例：全新 `q3-accept`（独立 DSH_HOME/state/公司库，端口 3282，MCP 子进程
  `SC_COMPANY_DB=<q3-accept>/company.db`）

---

## 1. 结论

**Q3 全部验收项通过，且在全新实例上验证**：
- 3 个监控 Source 产生 5 张工单，角色/资金簿/环境变量全部正确；
- 纸面账户可开户、建仓、日终重估，账本与费用可审计；
- 风控四限额生效：一次建仓同时触发 exposure `breach`(1.10×) 与 concentration `critical`(3.30×)；
- 风控工单推进到 **person 阶段**，输出"等唯一人审决定（降仓方案）"的结论，**未调仓、未下单、未改限额**；
- 部门 worker 通过 MCP **写入证据**（`sc_evidence_record`），落库字段完整；
- 审计链记录 13 条动作（含证据写入），日志 UI token 已脱敏。

---

## 2. 交付物

### 2.1 三个监控 Source（fork）

| kind | Thread | 事件（扁平 JSONL 顶层） | 角色（章程 ruleRoles） |
|---|---|---|---|
| `risk-monitor` | `risk:<book>:<kind>` | `seq,id,at,book,kind∈6,level,metric,value,limit` | risk-officer + book |
| `account-paper` | `account:<book>:<date>` | `seq,id,at,book,date,event∈fill/reject/eod` | reporter + book |
| `model-monitor` | `model:<strategy>:<metric>` | `seq,id,at,strategy,metric∈ic/decay/drift/live_backtest_gap,value,threshold,state` | researcher |

> **踩坑记录**：公司后端最初把事件写成嵌套 `payload`，Source 的 zod schema 判为坏行 → 永不产单。
> 已改为与 Source schema 逐字段对齐的扁平格式（`maxExposure→exposure`、`maxSingleWeight→concentration` 等映射），
> 并用 fork 真实 schema 验证种子事件 5/5、自造 7/7。

### 2.2 公司后端（`backend/company/`，52 unittest）

- `PaperAccount`：开户/意向（幂等，仅 paper/shadow）/成交/日终；金额 **整数分**，费用来自
  `backend.workbench.protocol`（佣金 max(万1.6,5)、过户 0.001%、印花 0.05% 卖出、滑点 5bp）；
- `RiskEngine`：maxDrawdown / maxExposure / maxSingleWeight / maxDailyTurnover 四限额，
  `watch ≥0.9× / breach ≥1× / critical ≥1.2×`，同 (book,kind,level) 1 小时去重；
- `EvidenceStore`：record 校验 run_id/manifest/protocol；retract 先撤后改、保留历史、幂等；
- `AuditLog`：哈希链 + BEFORE UPDATE/DELETE 触发器 ABORT，payload 只存 sha256；
- `CompanyInbox`：风险/账户/模型三类扁平 JSONL，DB counters 保证 seq 全局单调。

### 2.3 公司 HTTP API（`/api/company/*`，10 端点，26 unittest）

overview / account / risk / evidence(list,record,retract) / audit / paper(intent,fill) / health；
业务规则全在 company 层；DB 未初始化返回 503 且请求内不建库。

### 2.4 MCP 写工具（12 个工具，34 unittest）

新增 `sc_paper_account_state`、`sc_risk_report`（只读，不落库）、`sc_evidence_record`、
`sc_evidence_retract`、`sc_evidence_list`、`sc_audit_list`；写工具经 company 层幂等 + 审计，
错误体 `{"ok":false,"error":{code,message}}`。**仍无下单工具、无真实账户**。

### 2.5 运维能力

- RuntimeManager：`mcp_server_env`（默认 `SC_COMPANY_DB` 指向本安装公司库）写进 mcp-client 行；
- `tail_log` 脱敏 `token=***`；`app/execution-environment.ts` 修复 `DSH_QUANT_BOOK` 多来源重复/空值覆盖
  （executor 权威、按 key 去重）。

---

## 3. 端到端实测（16/16）

```
[PASS] setup 无问题 / 运行时 ready
[PASS] 公司宪章 v1 写入 — 7/7 校验
[PASS] Q3 ruleRoles 写入
[PASS] 3 个监控 source 已配置
[PASS] 纸面账户与风险事件已生成 — ['maxExposure:breach', 'maxSingleWeight:critical']
[PASS] 监控事件产生新工单（≥3） — fresh=5
[PASS] risk-monitor → risk-officer + 环境变量 ×2
[PASS] account-paper → reporter + 环境变量 ×2（成交核对 + 日终核对）
[PASS] model-monitor → researcher + 环境变量
[PASS] MCP 证据请求产生工单
[PASS] MCP 写入证据落库 — H-Q3-MCP-1
[PASS] 证据字段完整 — wb-proto-v0 / mdef-v1
[PASS] 证据状态 accepted
== 16/16 通过 ==
```

### 3.1 风控工单的人审证据（person 阶段）

> 风险复核完成；未调仓、未下单、未改限额或 book 状态。当前等待唯一人审决定（降仓方案），
> 决定后即可收口。
> book=alpha；maxExposure 当前 **99.0703%**（NAV 1,004,286.70；持仓市值 994,950.00）vs 限额 **90.00%**
> → **1.1008× breach**；引擎 level=breach；按风险手册……

即 Q3 的"越限 → 风控工单 → 证据 → 供人决定的建议"闭环成立，且 **agent 没有自行处置**。

### 3.2 审计与账本

```
audit_count: 13
audit_actions: [account_eod, account_opened, book_registered, event_emitted,
                evidence_recorded, intent_filled, intent_submitted, risk_event]
evidence: [{h: H-Q3-MCP-1, state: accepted, pv: wb-proto-v0, mdef: mdef-v1, manifest: sha256:q3-mcp}]
inbox: risk-monitor 2 / account-paper 2 / model-monitor 1 / human-chat 1
```

---

## 4. 测试与构建

| 套件 | 结果 |
|---|---|
| fork：monitor-sources / quant-sources / bundle-patch | 42 tests 全绿 |
| fork：roles（含 env 去重回归） | 9 tests 全绿 |
| fork typecheck / build | 0 错误 / 成功 |
| `backend/company` | 52 tests OK |
| `backend/mcp_server` | 34 tests OK |
| `backend/api`（company API + agent_runtime） | 26 + 7 tests OK |
| `backend/agent_runtime` | 62 tests OK |

---

## 5. 已知限制（进入 Q4）

1. **纸面账户只做账，不做撮合**：无 T+1/涨跌停/停牌/卖空/公司行为；撮合语义仍在工作台引擎。
2. **风控只有四类限额**（liquidity/correlation 预留未产生）；事件"先落库去重、再发件"，
   发件失败 1 小时内不重发（可巡检 `risk_event` 重放）。
3. **MCP 写面仅纸面/证据**：无 `sc_paper_order_intent`（当前纸面意向走 Flask API）；
   Q4 的 live intent 必须新增人工审批链，不能在 MCP 层直接开。
4. **错误体/只读信封不统一**（读工具沿用 `available`，写工具 `ok/error`），Q5 统一。
5. 公司层 `submit_intent` 不返回 duplicate 标记、写接口不返回 audit_id（API 侧用只读 SQL 预判/回查）；
   多写者并发前应把二者收进事务返回值。
6. 无鉴权（本地桌面信任模型）；DB 无加密；单库单写者假设；仅 Windows 实测。
7. 运行时日志的 UI token 只在 `tail_log` 读取时脱敏，磁盘文件仍含明文 token（Q5 落地日志轮转/权限时一并处理）。

---

## 6. Q4 入口

1. **live-order-intent 人审队列**：intent 只进审批队列，人批准后才允许交给券商桥；未授权实盘订单数必须为 0；
2. **投委会评估**：k 份独立评估 + 分歧留痕（E4）；
3. **影子实盘**：真实行情 + 纸面成交，长跑验收；
4. 公司层补 duplicate/audit_id 事务返回值；日志落盘脱敏与轮转；
5. 驾驶舱接入 `/api/company/*` 与运行时管理 API（Q5 原生 Vue，Q4 先可用即可）。
