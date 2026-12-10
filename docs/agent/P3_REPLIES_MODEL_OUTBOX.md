# P3 报告：回复分类 / 模型监控生产者 / outbox 终态重放

- 日期：2026-11-04
- 背景：P2 之后三处不闭环——① 驾驶舱分不清"结论/待决/答复"；② model-monitor Source 没有数据源，
  模型衰减工单永远不会产生；③ outbox 进入 failed 终态后没有恢复入口。
- 本报告记录落地、真机验收与边界。

---

## 1. 回复分类（跨仓）

### 1.1 fork
- core 最小扩展：`ReplyPurpose = acknowledgement|answer|result|attention`；`OutboundMessage.purpose?`（可选，旧数据兼容）；
- `Replies` 构造消息时带上 purpose（acknowledgement / answer / result / attention）；
- Channel 写行时映射为 `"kind"`：**acknowledgement / answer / result / attention**；
  旧消息无 purpose → 省略 kind（ack 借用既有 kind 回退为 acknowledgement）；
- 行结构：`{at,source,conversation,thread,kind?,ticket_id?,role?,text,id}`（key 顺序固定）；
- 无 DB 迁移；去重/串行/失败语义不变；真实样例：
  `{"at":...,"source":"risk-monitor","thread":...,"kind":"attention","ticket_id":...,"text":"风控复核需你决定…","id":...}`

### 1.2 后端
`GET /api/company/replies`：
- 每行必返回 `kind`；合法枚举原样；缺省/非法 → `unknown`（旧行稳定可映射）；
- 新增 `?kind=attention|result|acknowledgement|answer|unknown` 过滤（先过滤再截 limit）；
- 非法 kind query → 400 `company_invalid_argument`（带 allowed 列表）；
- 512KB 尾窗/倒序/坏行跳过/缺文件空列表不变。

### 1.3 驾驶舱
- 每条回复加 kind chip：**结论(绿)/待决(黄)/已收到(灰)/答复(蓝)/回复(默认)**；
- 待决条目左侧黄条 + 浅黄底，卡片头显示「待决 N」；
- 筛选 chips「全部/结论/待决/答复」+ 计数（客户端过滤，加载窗口 20→50）。

### 1.4 真机验收
```
replies.jsonl 出现三类：
  kind=result    source=model-monitor  "## 复核报告 · S-REV 模型衰减…"（机器工单自动结论）
  kind=result    source=account-paper  "完成 alpha-paper 2026-10-28 日终核对…"
  kind=attention source=risk-monitor   "风控复核需你决定 gamma-paper：集中度 65.03%…"
旧行（无 kind）：
GET /api/company/replies → kind=result x1 / unknown x5（旧行）；?kind=result → count=1；
?kind=bogus → HTTP 400
```

---

## 2. 模型监控事件生产者（`backend/company/model_monitor.py`）

- **指标 feed**：默认 `<db parent>/model_metrics.jsonl`（`SC_COMPANY_MODEL_METRICS` 覆盖），一行一条：
  `{id, at, strategy, metric: ic|decay|drift|live_backtest_gap, value, threshold, state: breach|recovered, detail?}`；
  研究流水线/工作台负责产出，公司层**只消费不算指标**；
- **游标**：schema **v4→v5** 新表 `model_metric_cursor(source, offset, last_state, last_value, updated_at)`，
  按指标文件独立游标；坏行/缺字段跳过；最后半行不消费；offset 回退检测；
- **状态机/去重**（按 strategy|metric）：首次/state 变化发；breach→更差发并升级告警；recovered 变化发；
  相同 state 不重复（最近状态持久化，重启不重复）；
- **告警**：首次 breach→warn、恶化→error（`MODEL_METRIC_BREACH`）、recovered→info（`MODEL_METRIC_RECOVERED`）；
- **调度集成**：close phase 链末尾 `model_check`（detail 含 `read=N emitted=M`）；
  CLI `python -m backend.company.scheduler --check-models`；
- **真机验收**：
  ```
  写入 3 条指标（IC 0.008/0.02、decay 0.35/0.20、drift）
  --check-models → model_check: read=2 emitted=2 skipped=0 offset=374（第三条为半行未消费）
  公司告警 → [warn] 模型指标越界：S-REV/ic、S-REV/decay（MODEL_METRIC_BREACH）
  decisions → kind=accept "模型衰减复核：S-REV 20 日样本外 IC 0.008 低于阈值 0.02"
  worker 结论 → kind=result 回复回驾驶舱
  ```

---

## 3. outbox 终态重放（`--outbox-list` / `--outbox-replay`）

- `list_failed(db)` / `replay_failed(db, ids=None, dry_run=False)`：failed → pending（attempts=0、next=now）
  → 立即 flush（**原 seq/id 不变**）→ 写 `outbox_replayed` 审计；
- CLI：`--outbox-list`（failed/pending 计数 + 行摘要）、`--outbox-replay [--id N ...]`、`--dry-run` 不重置；
- **真机验收**：
  ```
  插入一条 failed（attempts=10）→ --outbox-list: pending=0 failed=1
  --outbox-replay → outbox replay: replayed=1 sent=1 pending=0
  inbox/model-monitor.jsonl 新增行：原 seq=16 / id=model-replay-demo-16（未重新编号）
  → Source 消费 → 模型监控工单
  ```

---

## 4. 测试

| 套件 | 结果 |
|---|---|
| backend/company（52+37+8+43+44+39+43） | **266 OK** |
| backend/agent_runtime | 148 OK |
| backend/api（53+11+27） | 91 OK |
| backend/mcp_server | 49 OK |
| fork：reply-outbox 15 / result-replies 11 / core-engine 113 / quant 21 / monitor 19 / bundle 2 | **181 OK** |
| fork typecheck/build、web `npm run build`、`cargo check` | 全部通过 |

---

## 5. 剩余边界

1. 模型指标仍依赖**研究流水线/工作台产出** feed（公司层不计算 IC/衰减）；feed 只追加，半行需补换行；
2. 模型告警刻意不节流（多指标同时越界会多条）；无确认/静默；
3. 回复 kind 对旧行显示 unknown；acknowledgement/unknown 不在 UI 筛选 chip；
4. 严格"每工单一次 result"未持久化；PR closed 不发结论；
5. 节假日历、产品化（签名/身份/Python 打包/离线模型）未做；
6. 驾驶舱新增交互（筛选 chips）仅构建级验收，需实际点看。

---

## 6. 文件索引

- fork：`src/core/{ports,replies}.ts`、`src/sources/reply-outbox.ts`、`tests/{reply-outbox,result-replies,core-engine}.spec.ts`
- stock-classroom：`backend/company/{model_monitor.py,tests/test_p3.py,db.py,alerts.py,outbox.py,scheduler.py}`、
  `backend/api/blueprints/company.py`、`backend/api/tests/test_p2_api.py`、
  `web/src/{api/company.ts,views/company/OverviewTab.vue,views/company/shared.ts,views/company/company.css}`
