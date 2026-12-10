# Q4 验收报告：实盘提案人审 / 投委会 / 影子实盘

- 日期：2026-11-03
- 范围：Q4（live-order-intent 人审状态机 / 投委会评估 / 影子实盘 / 未授权实盘订单 = 0）
- 提交：stock-classroom `d1afe42`（公司层+API+MCP）→ `3165e5d`（收尾修正）
- 验收实例：全新 `q4-accept2`（独立 DSH_HOME/state/公司库，端口 3482，MCP 子进程
  `SC_COMPANY_DB=<q4-accept2>/company.db`）

---

## 1. 结论

**Q4 全部验收项通过（20/20），且在全新实例上单次干净跑通**：
- 部门 agent 只能通过 MCP **提交 pending** 的实盘订单意向；
- system/agent 批准被代码拒绝；只有人类（`actor_kind=human` + `confirmed=true`）能批准/驳回；
- 人类登记"券商侧已执行"后才进入 `recorded_executed`；
- **未授权实盘订单数 = 0**（DB 触发器级不变量，不是提示词约定）；
- 投委会 majority 决策 + 异议留痕；未批准的委员会决策不能作为实盘提案依据；
- 影子实盘在真实 6.9GB 行情上跑出 5 天 NAV 序列，缺价日拒绝记账。

---

## 2. 端到端实测（20/20）

```
[PASS] setup 无问题 / 运行时 ready / 公司宪章 v1（7/7）
[PASS] live/shadow book 写入（live=live-alpha, shadow=shadow-alpha）
[PASS] requestRoles human-chat → portfolio-manager
[PASS] 影子实盘（真实行情）运行 — HTTP 200 ok=5 failed=0
[PASS] 影子 NAV 序列可读 — points=5
[PASS] agent 通过 MCP 提交 live intent
[PASS] 未授权实盘订单数 = 0（提交后）
[PASS] agent 收到 live 提案请求（工单可追溯）
[PASS] system 批准被拒 — HTTP 400 company_human_required
[PASS] 未 confirmed 批准被拒 — HTTP 400
[PASS] 人类批准 live intent — HTTP 200 status=approved
[PASS] 人类登记券商侧执行 — HTTP 200 ref=BROKER-Q4-1
[PASS] KPI：未授权实盘订单数 = 0
[PASS] 投委会开票
[PASS] 投委会 majority finalize + 异议留痕 — result=approve dissent=1
[PASS] 引用未批准投委会 → 拒绝 — HTTP 400
[PASS] 引用已批准投委会 → 通过 — HTTP 200
== 20/20 通过 ==
```

### 2.1 公司库事实（验收实例）

```
live counts: {pending: 3, approved: 0, rejected: 0, expired: 0,
              recorded_executed: 2, total: 5, unauthorized: 0}
unauthorized_executions: 0

li-73cfccc4c live-alpha 000001 recorded_executed
   requested_by=portfolio-manager  decided_by=pm/human  ref=BROKER-Q4-1
li-2181f417e live-alpha 600519 pending  requested_by=pm（投委会引用测试）
committee: cd-96a03dae0 majority decided approve
   dissent: risk-head(reject) “集中度风险偏高”
shadow runs: 2026-10-26..10-30 全部 ok，NAV 999260.41 → 1026834.09
audit_count: 102，actions 含 live_intent_submitted / live_intent_approved /
   live_execution_recorded / committee_opened / committee_vote_cast /
   committee_finalized / shadow_day_booked
```

### 2.2 三条安全不变量的实现（不是提示词）

| 不变量 | 代码/DB 位置 |
|---|---|
| 未授权实盘订单恒 0 | `db.py` 触发器 `live_intent_execution_requires_human`（缺人类批准记录/`decided_by_kind`/`approved_order_ref` → `RAISE(ABORT)`）+ `live.py::unauthorized_executions()` 读数；单测含"绕过 API 直接 SQL 改 status"仍被拒 |
| 只有人类能批准/驳回 | `live.py::_decide`（`human_only` + `confirmed is not True` 拒绝）；Flask 端点仅透传，提交端点忽略 `status/decided_*` |
| 投委会 chair 必须人类 | `committee.py::finalize`（`actor_kind != human` → `human_required`） |

**L5 硬门槛落实**：MCP 工具面**不存在** approve/reject/record_execution 类入口
（测试遍历工具名并断言隐藏入口返回 `-32602`）；人审只能在 Flask API 完成。

---

## 3. 交付物

### 3.1 公司层（`backend/company/`，52+37 unittest）

- `live.py`：`LiveIntentBook`。`submit` 只创建 pending（仅 `state=live` 的 book、qty 100 整数倍、
  幂等键）；`approve/reject` 要求 human+confirmed；`record_execution` 只能从 approved 进入且只登记事实；
  `expire` 仅 pending；`unauthorized_executions()` 为 DB 级读数。
- `committee.py`：`Committee`。开票/投票/finalize；`majority`（参与≥ceil(成员/2) 且赞成>反对）、
  `unanimous`、`chair`（人类签署）；票不可改；`dissent_json` 留痕；`no_quorum` 终态。
- `shadow.py`：`RealPrices` 只读打开 `data/kline.db`（空 WAL 用 `immutable=1`；非空 WAL 要求已有
  `-shm`；`PRAGMA query_only=ON`；不建 sidecar）；`ShadowRunner.run_day/run_range` 按真实收盘价
  调仓 + 重估，缺价 `MissingPriceError` 整日不落账。
- DB schema v1→v2 迁移：`live_intent` / `committee_decision` / `committee_vote` / `shadow_run`
  + 9 个触发器（状态白名单、载荷不可改、历史禁删、执行需人类批准等）。

### 3.2 Flask API（`/api/company/*` +15 端点 → 25，49 unittest）

live 提交/列表/详情/approve/reject/record-execution/kpi；committee 开票/投票/详情/列表/finalize；
shadow run/nav/runs；错误码映射与审计摘要；行情不可用 → `company_price_unavailable`(503)。

### 3.3 MCP（12 → 21 工具，49 unittest）

新增 live 提交/列表/详情/kpi、committee 开票/投票/详情/finalize、shadow 状态；只读 15 / 写 6；
submit 边界把 `book_not_live` 映射为 `company_book_not_live`；initialize instructions 写明
"没有 approve/reject/execute、chair 必须 human"。

### 3.4 脚本

`scripts/quant_company_q4_e2e.py`（本报告 20/20 的来源）：
bootstrap → Q4 配置 → 影子实盘（真实行情）→ agent MCP 提交 intent → system 拒绝 → 人类批准/登记
→ 投委会 + 异议 → 委员会引用链校验。

---

## 4. 测试与构建

| 套件 | 结果 |
|---|---|
| `backend/company`（Q3+Q4） | 52 + 37 = 89 tests OK |
| `backend/api/tests/test_company_api` | 49 tests OK（26 旧 + 23 新） |
| `backend/mcp_server` | 49 tests OK（21 工具） |
| `backend/agent_runtime` | 62 tests OK |
| fork 关键 spec（Q1–Q3） | 绿（含 env 去重回归） |

真实行情只读验证：验收前后 `data/kline.db*` sidecar 集合与大小不变。

---

## 5. 已知限制（进入 Q5）

1. **live 仍不是订单**：无券商客户端、无撤单/成交回报对账；`order_ref` 是自由文本。
2. **"人类"由 API 参数声明**（本地桌面无鉴权）：代码/触发器保证 system 无法自动批准，
   但真实身份认证需在 Q5 由桌面壳/OS 账户层提供（`actor_kind=human` 只能由 UI 通道发出）。
3. `record_execution` 的 `actor_kind` 当前允许 system（前提：已有人类批准记录 + confirmed）；
   若产品要求"登记执行也只能人"，在 company 层加 `human_only` 一行即可。
4. 投委会无强否决/催票/通知；`no_quorum` 为终态；chair 规则=人类签署+赞成≥反对（可 tie-break）。
5. 影子实盘：`weights` 是完整目标组合（不在其中的持仓清零）；无涨跌停/停牌/T+1/公司行为/
   行情质量过滤；失败日不覆盖同日成功行；WAL 非空时需要已有 `-shm` 才能只读打开。
6. `live_intent` 序列化字段含 `decided_by_kind`、金额为整数分（文档已记录）。
7. 公司 API MCP/Flask 错误码前缀不统一（`company_*` vs 层内码），MCP 边界做了映射。
8. 并发/多用户未验证；单库单写者假设。

---

## 6. Q5 入口

1. 原生 Vue 驾驶舱（公司总览/研究流水线/交易台/风控/审计/设置）+ 与 `/api/company/*`、
   `/api/agent_runtime/*` 打通；
2. 产品化交付：锁版本自建 win-x64 运行时、离线、签名、升级回滚、首启初始化；
3. 人类身份闸门（OS 账户/桌面壳签名通道）替换 `actor_kind` 的调用方声明；
4. 日志落盘脱敏与轮转；统一错误信封；Q1–Q4 已知限制逐项清理。
