# 工作台 · 口径决策记录（DECISIONS）

- 决策人：PM（本轮授权自主决断，用户事后审计）
- 日期：2026-11-03
- 状态：生效。任何变更必须新增条目，不得改写历史条目。

---

## D1 · 复权口径 → **A：未复权撮合 + 公司行动现金账本**

**理由**
1. 现状回测用前复权（qfq），但 qfq 会**随最新分红/送转全历史重算** →
   同一份代码在不同日期跑出不同净值，**直接违背"可复现"这个根本目标**。
2. 本项目治理文档 `KLINE_DATA_GOVERNANCE.md:41-43` 本就明令禁止用 qfq 做回测。
3. 数据已具备：`kline_unadj`（10,359,899 行未复权）+ `adj_event_best`
   （57,687 行，含 `dividend_per_share` / `per_share_bonus`）。

**落地**
- 成交价、盯市价一律取 `kline_unadj`。
- 公司行动按 `adj_event_best.ex_date` 入账：
  - 现金分红：`cash += qty × dividend_per_share`
  - 送转：`qty += floor(qty × per_share_bonus / 1) `（不足 1 股按 1 股向下取整，A 股实践）
- **不支持**：配股（`allotment_ratio > 0`）、增发、换股合并、可转债 → 该标的不参与回测并记
  `unsupported_corporate_action`；若整个运行都依赖该标的，运行标记 `partial`。
- 单位假设：`dividend_per_share` 为「元/股」，`per_share_bonus` 为「股/股」。
  **防御**：若 `dividend_per_share > 5` 或 `per_share_bonus > 5` → 视为单位异常，拒绝该事件并记诊断。

**影响的历史结论**：所有用 qfq 的回测（E1/E2/E4/E5 等）在新口径下**不可直接比较**；
需标注切换日期，历史数字不重述。

---

## D2 · 股票池 → **先 A（显式名单/wide287），后 B（全市场 point-in-time）**

**理由**
- 全市场 point-in-time 依赖"每只证券历史有效区间"，而 `stock_list.listed_date` 目前
  **每日被 `INSERT OR REPLACE` 清成 NULL**（`data_manager.py:276-279`），退市行也可能被删。
- 先把「显式名单」做成可信的，再扩全市场，避免用一个坏池子污染新引擎。

**落地**
- v0 引擎的 `universe` 必须是**显式代码列表**或已注册池 id（`wide287`）。
- `manifest` 必须记录 `pool_id` + `n_codes` + **完整代码名单哈希**（修掉 alpha_run 只存数量的缺陷）。
- `wide287` 池在报告里必须显示"研究池 ≠ 全市场"。

**升级条件**：`listed_date` 修复 + 退市行不再被删 + 有 delist_date → 再开 D2-B。

---

## D3 · 基准定义 → **A：每期全部可交易股票等权再平衡**

**理由**
- 协议 §7 要求"同一调仓日全部可交易股票等权"，现状 `_build_buyhold` 是
  **起点等权买入持有**，与协议不符，且与"策略每期换仓"不可比。
- 基准必须与策略共用同一份快照、同一套可交易判定、同一费率与滑点。

**落地**
- `benchmark()` 逐调仓期等权再平衡，标的 = 该期可交易的全池（不受策略覆盖率过滤）。
- 报告同时给：策略 nav、基准 nav、配对期收益、超额（明确声明是"年化差"还是"配对均差"）。

**影响**：切换后历史超额不可比，需标注切换点（`metrics.json` 里写 `bench_definition="equal_weight_rebalance"`）。

---

## D1.1 · 金额取整的实现澄清（实现层补充）

协议 §6 要求"金额四舍五入到 0.01 元"。实现细则：
- **费用分项**（佣金/过户费/印花税）：逐笔四舍五入到 0.01 元。
- **滑点**：`notional × bps / 1e4` **逐笔不取整**，仅在累计与展示时取整。
  理由：把 5bp 滑点逐笔取整到 0.01 元，在小额单上会被量化掉，
  与"滑点必须单列为现金成本"的初衷冲突（旧 price 口径正是栽在取整上）。
- 所有资金变量内部用 float64；日终对账容差 1e-6 元。

---

## D4 · 引擎与报告的边界（本轮固定）

- 报告层**只读** `runs/<run_id>/` 产物，禁止重建净值/重算费用。
- 每次正式运行必须产出 8 件套：`manifest.json`、`inputs/`、`orders.jsonl`（v0 合并进 fills）、
  `fills.jsonl`、`rejects.jsonl`、`ledger.csv`、`metrics.json`、`report.md`（可后补）。
- `run_id` 由服务端生成：`wb-YYYYMMDD-HHMMSS-<8hex>`；同一 `idempotency_key` 只允许一次有效运行
  （除非显式 `force`，且 `force` 必须写入 manifest 并作为新 run）。
